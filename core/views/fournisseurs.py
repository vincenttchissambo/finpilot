"""Fournisseurs, factures et règlements."""

from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction as db_transaction
from django.db.models import Sum
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from .commun import (
    journaliser_activite,
    rendre_facture_a_imprimer, rendre_recu_a_imprimer,
)
from ..exports import reponse_csv, statut_facture
from ..acces import abonnement_requis, acces_refuse, peut_modifier_les_donnees, reponse_fichier
from ..forms import SupplierBillForm, SupplierForm, SupplierPaymentForm
from ..models import Membership, Supplier, SupplierBill, SupplierPayment, Transaction


@login_required
@abonnement_requis
def fiche_fournisseur(request, pk):
    organisation = request.organisation
    fournisseur = get_object_or_404(Supplier, pk=pk, organization=organisation)
    factures = list(
        SupplierBill.objects.filter(organization=organisation, supplier=fournisseur)
        .prefetch_related("payments")
    )
    for facture in factures:
        facture.total_paye = sum(
            (paiement.amount for paiement in facture.payments.all()), Decimal("0")
        )
        facture.reste_a_payer = max(facture.amount - facture.total_paye, Decimal("0"))
        facture.statut_affiche = statut_facture(
            facture.reste_a_payer,
            facture.total_paye,
            facture.due_at,
            timezone.localdate(),
            "À payer",
        )
    paiements = SupplierPayment.objects.filter(
        bill__organization=organisation, bill__supplier=fournisseur
    ).select_related("bill").order_by("-paid_at", "-id")
    return render(request, "core/fiche_fournisseur.html", {
        "organisation": organisation,
        "fournisseur": fournisseur,
        "factures": factures,
        "paiements": paiements,
        "total_facture": sum((f.amount for f in factures), Decimal("0")),
        "total_paye": sum((f.total_paye for f in factures), Decimal("0")),
        "solde_fournisseur": sum((f.reste_a_payer for f in factures), Decimal("0")),
    })


@login_required
@abonnement_requis
def imprimer_facture_fournisseur(request, pk):
    organisation = request.organisation
    facture = get_object_or_404(
        SupplierBill.objects.select_related("supplier", "organization")
        .prefetch_related("payments"),
        pk=pk,
        organization=organisation,
    )
    return rendre_facture_a_imprimer(
        request, organisation, facture, "core/facture_fournisseur_imprimer.html",
        "total_regle", "reste_a_payer",
    )


@login_required
@abonnement_requis
def telecharger_justificatif_facture_fournisseur(request, pk):
    organisation = request.organisation
    facture = get_object_or_404(
        SupplierBill,
        pk=pk,
        organization=organisation,
    )
    return reponse_fichier(facture.justificatif)


@login_required
@abonnement_requis
def imprimer_preuve_reglement_fournisseur(request, pk):
    organisation = request.organisation
    paiement = get_object_or_404(
        SupplierPayment.objects.select_related(
            "bill__supplier", "bill__organization", "transaction",
        ),
        pk=pk,
        bill__organization=organisation,
    )
    return rendre_recu_a_imprimer(
        request, organisation, paiement, SupplierPayment, "bill",
        "core/preuve_reglement_fournisseur_imprimer.html", "total_regle_apres",
    )


@login_required
@abonnement_requis
def exporter_factures_fournisseurs(request):
    organisation = request.organisation
    aujourd_hui = timezone.localdate()
    factures = SupplierBill.objects.filter(organization=organisation).select_related(
        "supplier",
    ).annotate(total_regle=Sum("payments__amount")).order_by(
        "-issued_at", "-id",
    )
    lignes = []
    for facture in factures:
        regle = facture.total_regle or Decimal("0")
        reste = max(facture.amount - regle, Decimal("0"))
        lignes.append([
            facture.number,
            facture.supplier.name,
            facture.description,
            facture.issued_at.strftime("%d/%m/%Y"),
            facture.due_at.strftime("%d/%m/%Y"),
            facture.amount,
            regle,
            reste,
            statut_facture(reste, regle, facture.due_at, aujourd_hui, "À payer"),
        ])
    return reponse_csv(
        "factures_fournisseurs_finpilot.csv",
        [
            "Numéro", "Fournisseur", "Description", "Date d’émission", "Échéance",
            "Montant facture (FCFA)", "Montant réglé (FCFA)",
            "Solde restant (FCFA)", "Statut",
        ],
        lignes,
    )


@login_required
@abonnement_requis
def fournisseurs(request):
    organisation = request.organisation
    peut_modifier = peut_modifier_les_donnees(request.user)
    membership = get_object_or_404(Membership, user=request.user, organization=organisation)
    supplier_form = SupplierForm(organization=organisation)
    bill_form = SupplierBillForm(organization=organisation)
    payment_form = SupplierPaymentForm(organization=organisation)

    if request.method == "POST":
        if not peut_modifier:
            return acces_refuse(request)
        action = request.POST.get("action")
        if action == "fournisseur":
            supplier_form = SupplierForm(request.POST, organization=organisation)
            if supplier_form.is_valid():
                fournisseur = supplier_form.save(commit=False)
                fournisseur.organization = organisation
                fournisseur.save()
                journaliser_activite(
                    organisation, request.user, "fournisseur_cree",
                    f"A ajouté le fournisseur « {fournisseur.name} ».",
                )
                return redirect("fournisseurs")
        elif action == "facture":
            bill_form = SupplierBillForm(request.POST, request.FILES, organization=organisation)
            if bill_form.is_valid():
                facture = bill_form.save(commit=False)
                facture.organization = organisation
                facture.save()
                journaliser_activite(
                    organisation, request.user, "facture_fournisseur_creee",
                    f"A enregistré la facture fournisseur {facture.number} de {facture.supplier.name}, montant {facture.amount} FCFA.",
                )
                return redirect("fournisseurs")
        elif action == "paiement":
            payment_form = SupplierPaymentForm(request.POST, organization=organisation)
            if payment_form.is_valid():
                with db_transaction.atomic():
                    facture = SupplierBill.objects.select_for_update().get(
                        pk=payment_form.cleaned_data["bill"].pk,
                        organization=organisation,
                    )
                    montant = payment_form.cleaned_data["amount"]
                    deja_paye = facture.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")
                    if montant <= 0 or montant > facture.amount - deja_paye:
                        payment_form.add_error(
                            "amount", "Le solde de la facture a changé. Vérifie le montant restant."
                        )
                    else:
                        date_paiement = payment_form.cleaned_data["paid_at"]
                        mode = payment_form.cleaned_data["mode_paiement"]
                        operation = Transaction.objects.create(
                            organization=organisation,
                            customer=facture.customer,
                            type=Transaction.Type.DEPENSE,
                            mode_paiement=mode,
                            description=f"Facture fournisseur {facture.number} — {facture.supplier.name}",
                            categorie="Achats fournisseurs",
                            montant=montant,
                            date=date_paiement,
                        )
                        SupplierPayment.objects.create(
                            bill=facture,
                            amount=montant,
                            paid_at=date_paiement,
                            mode_paiement=mode,
                            transaction=operation,
                        )
                        journaliser_activite(
                            organisation, request.user, "facture_fournisseur_payee",
                            f"A payé {montant} FCFA sur la facture fournisseur {facture.number}.",
                        )
                        return redirect("fournisseurs")
        else:
            return HttpResponseForbidden("Action inconnue.")

    factures = list(
        SupplierBill.objects.filter(organization=organisation)
        .select_related("supplier").prefetch_related("payments")
    )
    for facture in factures:
        facture.total_paye = sum(
            (paiement.amount for paiement in facture.payments.all()), Decimal("0")
        )
        facture.reste_a_payer = max(facture.amount - facture.total_paye, Decimal("0"))
        facture.statut_affiche = statut_facture(
            facture.reste_a_payer,
            facture.total_paye,
            facture.due_at,
            timezone.localdate(),
            "À payer",
        )

    paiements = SupplierPayment.objects.filter(
        bill__organization=organisation
    ).select_related("bill", "bill__supplier").order_by("-paid_at", "-id")[:10]
    solde_factures = sum(
        (facture.reste_a_payer for facture in factures), Decimal("0")
    )
    factures_en_retard = sum(
        1 for facture in factures
        if facture.reste_a_payer > 0 and facture.due_at < timezone.localdate()
    )
    anciennete_dettes = {
        "a_echeance": Decimal("0"),
        "retard_1_30": Decimal("0"),
        "retard_31_60": Decimal("0"),
        "retard_plus_60": Decimal("0"),
    }
    aujourd_hui = timezone.localdate()
    for facture in factures:
        reste = facture.reste_a_payer
        if reste <= 0:
            continue
        jours_retard = (aujourd_hui - facture.due_at).days
        if jours_retard <= 0:
            anciennete_dettes["a_echeance"] += reste
        elif jours_retard <= 30:
            anciennete_dettes["retard_1_30"] += reste
        elif jours_retard <= 60:
            anciennete_dettes["retard_31_60"] += reste
        else:
            anciennete_dettes["retard_plus_60"] += reste
    payment_form.fields["bill"].queryset = SupplierBill.objects.filter(
        organization=organisation,
        pk__in=[facture.pk for facture in factures if facture.reste_a_payer > 0],
    ).select_related("supplier")
    recherche_factures = request.GET.get("q", "").strip()
    statut_facture_filtre = request.GET.get("statut", "").strip()
    factures_filtrees = factures
    if recherche_factures:
        terme = recherche_factures.casefold()
        factures_filtrees = [
            facture for facture in factures_filtrees
            if terme in f"{facture.number} {facture.description} {facture.supplier.name}".casefold()
        ]
    statuts_factures = ("À payer", "Partiellement payée", "En retard", "Payée")
    if statut_facture_filtre in statuts_factures:
        factures_filtrees = [
            facture for facture in factures_filtrees
            if facture.statut_affiche == statut_facture_filtre
        ]
    page_obj = Paginator(factures_filtrees, 25).get_page(request.GET.get("page"))
    return render(request, "core/fournisseurs.html", {
        "organisation": organisation,
        "peut_modifier": peut_modifier,
        "peut_modifier_factures_fournisseurs": membership.role in (
            Membership.Role.OWNER, Membership.Role.TREASURER,
        ),
        "factures": page_obj.object_list,
        "page_obj": page_obj,
        "factures_trouvees": len(factures_filtrees),
        "recherche_factures": recherche_factures,
        "statut_facture_filtre": statut_facture_filtre,
        "paiements": paiements,
        "nombre_fournisseurs": Supplier.objects.filter(organization=organisation).count(),
        "nombre_factures": len(factures),
        "solde_factures": solde_factures,
        "factures_en_retard": factures_en_retard,
        "anciennete_dettes": anciennete_dettes,
        "supplier_form": supplier_form,
        "bill_form": bill_form,
        "payment_form": payment_form,
    })


@login_required
@abonnement_requis
def modifier_facture_fournisseur(request, pk):
    organisation = request.organisation
    membership = get_object_or_404(Membership, user=request.user, organization=organisation)
    if membership.role not in (Membership.Role.OWNER, Membership.Role.TREASURER):
        return acces_refuse(request)

    facture = get_object_or_404(
        SupplierBill.objects.select_related("supplier"),
        pk=pk,
        organization=organisation,
    )
    deja_paye = facture.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    if deja_paye >= facture.amount:
        return redirect("fournisseurs")

    if request.method == "POST":
        with db_transaction.atomic():
            facture = SupplierBill.objects.select_for_update().select_related("supplier").get(
                pk=pk, organization=organisation,
            )
            deja_paye = facture.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")
            if deja_paye >= facture.amount:
                return redirect("fournisseurs")
            form = SupplierBillForm(
                request.POST, request.FILES, instance=facture, organization=organisation
            )
            if form.is_valid():
                montant_avant = facture.amount
                fournisseur_avant = facture.supplier.name
                facture = form.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "facture_fournisseur_modifiee",
                    f"A corrigé la facture fournisseur {facture.number} de {fournisseur_avant} : montant {montant_avant} → {facture.amount} FCFA.",
                )
                return redirect("fournisseurs")
    else:
        form = SupplierBillForm(instance=facture, organization=organisation)

    return render(request, "core/fournisseur_facture_modifier.html", {
        "facture": facture,
        "form": form,
        "deja_paye": deja_paye,
        "peut_modifier": True,
    })
