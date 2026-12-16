"""Ventes, factures clients et encaissements."""

from decimal import Decimal
from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction as db_transaction
from django.db.models import Sum
from django.http import HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.utils import timezone
from .commun import (
    email_est_en_mode_console, envoyer_courriel_modele, journaliser_activite,
    rendre_facture_a_imprimer, rendre_recu_a_imprimer,
)
from ..exports import reponse_csv, statut_facture
from ..acces import abonnement_requis, acces_refuse, objet_ou_404, peut_modifier_les_donnees
from ..forms import CustomerForm, InvoiceForm, InvoicePaymentForm
from ..models import Customer, Invoice, InvoicePayment, InvoiceReminder, Membership, Transaction


@login_required
@abonnement_requis
def fiche_client(request, pk):
    organisation = request.organisation
    client = get_object_or_404(Customer, pk=pk, organization=organisation)
    factures = list(
        Invoice.objects.filter(organization=organisation, customer=client)
        .prefetch_related("payments")
    )
    for facture in factures:
        facture.total_encaisse = sum(
            (paiement.amount for paiement in facture.payments.all()), Decimal("0")
        )
        facture.reste_a_encaisser = max(facture.amount - facture.total_encaisse, Decimal("0"))
        facture.statut_affiche = statut_facture(
            facture.reste_a_encaisser,
            facture.total_encaisse,
            facture.due_at,
            timezone.localdate(),
        )
    paiements = InvoicePayment.objects.filter(
        invoice__organization=organisation, invoice__customer=client
    ).select_related("invoice").order_by("-paid_at", "-id")
    return render(request, "core/fiche_client.html", {
        "organisation": organisation,
        "client": client,
        "factures": factures,
        "paiements": paiements,
        "total_facture": sum((f.amount for f in factures), Decimal("0")),
        "total_encaisse": sum((f.total_encaisse for f in factures), Decimal("0")),
        "solde_client": sum((f.reste_a_encaisser for f in factures), Decimal("0")),
    })


@login_required
@abonnement_requis
def ventes(request):
    organisation = request.organisation
    peut_modifier = peut_modifier_les_donnees(request.user)
    membership = get_object_or_404(Membership, user=request.user, organization=organisation)
    customer_form = CustomerForm(organization=organisation)
    invoice_form = InvoiceForm(organization=organisation)
    payment_form = InvoicePaymentForm(organization=organisation)

    if request.method == "POST":
        if not peut_modifier:
            return acces_refuse(request)
        action = request.POST.get("action")
        if action == "client":
            customer_form = CustomerForm(request.POST, organization=organisation)
            if customer_form.is_valid():
                client = customer_form.save(commit=False)
                client.organization = organisation
                client.save()
                journaliser_activite(
                    organisation, request.user, "client_cree",
                    f"A ajouté le client « {client.name} ».",
                )
                return redirect("ventes")
        elif action == "facture":
            invoice_form = InvoiceForm(request.POST, organization=organisation)
            if invoice_form.is_valid():
                facture = invoice_form.save(commit=False)
                facture.organization = organisation
                facture.save()
                journaliser_activite(
                    organisation, request.user, "facture_creee",
                    f"A créé la facture {facture.number} pour {facture.customer.name}, montant {facture.amount} FCFA.",
                )
                return redirect("ventes")
        elif action == "encaissement":
            payment_form = InvoicePaymentForm(request.POST, organization=organisation)
            if payment_form.is_valid():
                with db_transaction.atomic():
                    facture = Invoice.objects.select_for_update().get(
                        pk=payment_form.cleaned_data["invoice"].pk,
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
                            type=Transaction.Type.RECETTE,
                            mode_paiement=mode,
                            description=f"Facture {facture.number} — {facture.customer.name}",
                            categorie="Ventes",
                            montant=montant,
                            date=date_paiement,
                        )
                        InvoicePayment.objects.create(
                            invoice=facture,
                            amount=montant,
                            paid_at=date_paiement,
                            mode_paiement=mode,
                            transaction=operation,
                        )
                        journaliser_activite(
                            organisation, request.user, "facture_encaissee",
                            f"A encaissé {montant} FCFA sur la facture {facture.number}.",
                        )
                        return redirect("ventes")
        elif action == "relance":
            if membership.role not in (Membership.Role.OWNER, Membership.Role.TREASURER):
                return acces_refuse(request)
            facture = objet_ou_404(
                Invoice.objects.filter(organization=organisation),
                pk=request.POST.get("invoice_id"),
            )
            canal = request.POST.get("mode_relance", "")
            reste = facture.balance_due
            if reste <= 0:
                messages.error(request, "Cette facture est déjà entièrement payée.")
            elif canal not in InvoiceReminder.Channel.values:
                messages.error(request, "Choisis un mode de relance valide.")
            else:
                note_relance = ""
                libelle_canal = dict(InvoiceReminder.Channel.choices).get(canal, canal)
                if canal == InvoiceReminder.Channel.EMAIL:
                    email_client = (facture.customer.email or "").strip()
                    if not email_client:
                        messages.error(
                            request,
                            "Aucune adresse e-mail n’est renseignée pour ce client. Ajoute-la à sa fiche avant l’envoi.",
                        )
                        return redirect("ventes")

                    jours_retard = max(
                        (timezone.localdate() - facture.due_at).days, 0
                    ) if facture.due_at else 0
                    courriel_envoye = envoyer_courriel_modele(
                        f"Rappel de règlement — facture {facture.number}",
                        "invoice_reminder",
                        {
                            "invoice": facture,
                            "organization": organisation,
                            "amount_due": reste,
                            "days_late": jours_retard,
                        },
                        email_client,
                    )
                    if not courriel_envoye:
                        messages.error(
                            request,
                            "Le rappel n’a pas pu être envoyé. Vérifie la configuration e-mail et réessaie ; aucune relance n’a été enregistrée.",
                        )
                        return redirect("ventes")
                    if email_est_en_mode_console():
                        note_relance = "Message affiché dans la console locale ; non transmis au client."

                relance = InvoiceReminder.objects.create(
                    invoice=facture,
                    channel=canal,
                    created_by=request.user,
                    note=note_relance,
                )
                libelle_canal = relance.get_channel_display()
                if canal == InvoiceReminder.Channel.EMAIL and email_est_en_mode_console():
                    action_relance = "a généré en console un rappel non transmis"
                elif canal == InvoiceReminder.Channel.EMAIL:
                    action_relance = "a envoyé un rappel par e-mail"
                else:
                    action_relance = f"a enregistré une relance par {libelle_canal}"
                journaliser_activite(
                    organisation, request.user, "facture_relancee",
                    f"{action_relance.capitalize()} pour la facture {facture.number}.",
                )
                if canal == InvoiceReminder.Channel.EMAIL and email_est_en_mode_console():
                    messages.success(request, f"Le rappel de la facture {facture.number} a été généré. Il apparaît dans le terminal du serveur et n’a pas été envoyé au client.")
                elif canal == InvoiceReminder.Channel.EMAIL:
                    messages.success(request, f"Le rappel de la facture {facture.number} a été transmis au service e-mail pour {email_client}.")
                else:
                    messages.success(request, f"Relance de la facture {facture.number} enregistrée ({libelle_canal}).")
            return redirect("ventes")
        else:
            return HttpResponseForbidden("Action inconnue.")

    factures = list(
        Invoice.objects.filter(organization=organisation)
        .select_related("customer").prefetch_related("payments", "reminders", "reminders__created_by")
    )
    for facture in factures:
        facture.total_encaisse = sum(
            (paiement.amount for paiement in facture.payments.all()), Decimal("0")
        )
        facture.reste_a_encaisser = max(facture.amount - facture.total_encaisse, Decimal("0"))
        facture.statut_affiche = statut_facture(
            facture.reste_a_encaisser,
            facture.total_encaisse,
            facture.due_at,
            timezone.localdate(),
        )
        facture.derniere_relance = facture.reminders.first()

    encaissements = InvoicePayment.objects.filter(
        invoice__organization=organisation
    ).select_related("invoice", "invoice__customer").order_by("-paid_at", "-id")[:10]
    relances_recentes = InvoiceReminder.objects.filter(
        invoice__organization=organisation
    ).select_related("invoice", "invoice__customer", "created_by").order_by("-sent_at", "-id")[:20]
    solde_factures = sum(
        (facture.reste_a_encaisser for facture in factures), Decimal("0")
    )
    factures_en_retard = sum(
        1 for facture in factures
        if facture.reste_a_encaisser > 0 and facture.due_at < timezone.localdate()
    )
    anciennete_creances = {
        "a_echeance": Decimal("0"),
        "retard_1_30": Decimal("0"),
        "retard_31_60": Decimal("0"),
        "retard_plus_60": Decimal("0"),
    }
    aujourd_hui = timezone.localdate()
    for facture in factures:
        reste = facture.reste_a_encaisser
        if reste <= 0:
            continue
        jours_retard = (aujourd_hui - facture.due_at).days
        if jours_retard <= 0:
            anciennete_creances["a_echeance"] += reste
        elif jours_retard <= 30:
            anciennete_creances["retard_1_30"] += reste
        elif jours_retard <= 60:
            anciennete_creances["retard_31_60"] += reste
        else:
            anciennete_creances["retard_plus_60"] += reste
    payment_form.fields["invoice"].queryset = Invoice.objects.filter(
        organization=organisation,
        pk__in=[facture.pk for facture in factures if facture.reste_a_encaisser > 0],
    ).select_related("customer")
    payment_form.fields["invoice"].label_from_instance = lambda facture: (
        f"{facture.number} · {facture.customer.name} · reste {facture.balance_due:.0f} FCFA"
    )
    recherche_factures = request.GET.get("q", "").strip()
    statut_facture_filtre = request.GET.get("statut", "").strip()
    factures_filtrees = factures
    if recherche_factures:
        terme = recherche_factures.casefold()
        factures_filtrees = [
            facture for facture in factures_filtrees
            if terme in f"{facture.number} {facture.description} {facture.customer.name}".casefold()
        ]
    statuts_factures = ("À encaisser", "Partiellement payée", "En retard", "Payée")
    if statut_facture_filtre in statuts_factures:
        factures_filtrees = [
            facture for facture in factures_filtrees
            if facture.statut_affiche == statut_facture_filtre
        ]
    page_obj = Paginator(factures_filtrees, 25).get_page(request.GET.get("page"))
    return render(request, "core/ventes.html", {
        "organisation": organisation,
        "peut_modifier": peut_modifier,
        "peut_modifier_factures_clients": membership.role in (
            Membership.Role.OWNER, Membership.Role.TREASURER,
        ),
        "clients": Customer.objects.filter(organization=organisation),
        "factures": page_obj.object_list,
        "page_obj": page_obj,
        "factures_trouvees": len(factures_filtrees),
        "recherche_factures": recherche_factures,
        "statut_facture_filtre": statut_facture_filtre,
        "encaissements": encaissements,
        "relances_recentes": relances_recentes,
        "nombre_clients": Customer.objects.filter(organization=organisation).count(),
        "nombre_factures": len(factures),
        "solde_factures": solde_factures,
        "factures_en_retard": factures_en_retard,
        "aujourd_hui": aujourd_hui,
        "anciennete_creances": anciennete_creances,
        "customer_form": customer_form,
        "invoice_form": invoice_form,
        "payment_form": payment_form,
        "section_erreur": request.POST.get("action", "") if request.method == "POST" else "",
    })


@login_required
@abonnement_requis
def modifier_facture_client(request, pk):
    organisation = request.organisation
    membership = get_object_or_404(Membership, user=request.user, organization=organisation)
    if membership.role not in (Membership.Role.OWNER, Membership.Role.TREASURER):
        return acces_refuse(request)

    facture = get_object_or_404(
        Invoice.objects.select_related("customer"),
        pk=pk,
        organization=organisation,
    )
    deja_encaisse = facture.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    if deja_encaisse >= facture.amount:
        return redirect("ventes")

    if request.method == "POST":
        with db_transaction.atomic():
            facture = Invoice.objects.select_for_update().select_related("customer").get(
                pk=pk, organization=organisation,
            )
            deja_encaisse = facture.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")
            if deja_encaisse >= facture.amount:
                return redirect("ventes")
            form = InvoiceForm(request.POST, instance=facture, organization=organisation)
            if form.is_valid():
                montant_avant = facture.amount
                client_avant = facture.customer.name
                facture = form.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "facture_client_modifiee",
                    f"A corrigé la facture client {facture.number} de {client_avant} : montant {montant_avant} → {facture.amount} FCFA.",
                )
                return redirect("ventes")
    else:
        form = InvoiceForm(instance=facture, organization=organisation)

    return render(request, "core/client_facture_modifier.html", {
        "facture": facture,
        "form": form,
        "deja_encaisse": deja_encaisse,
    })


@login_required
@abonnement_requis
def imprimer_facture_client(request, pk):
    organisation = request.organisation
    facture = get_object_or_404(
        Invoice.objects.select_related("customer", "organization")
        .prefetch_related("payments"),
        pk=pk,
        organization=organisation,
    )
    return rendre_facture_a_imprimer(
        request, organisation, facture, "core/facture_client_imprimer.html",
        "total_encaisse", "reste_a_encaisser",
    )


@login_required
@abonnement_requis
def imprimer_recu_client(request, pk):
    organisation = request.organisation
    paiement = get_object_or_404(
        InvoicePayment.objects.select_related(
            "invoice__customer", "invoice__organization", "transaction",
        ),
        pk=pk,
        invoice__organization=organisation,
    )
    return rendre_recu_a_imprimer(
        request, organisation, paiement, InvoicePayment, "invoice",
        "core/recu_encaissement_imprimer.html", "total_encaisse_apres",
    )


@login_required
@abonnement_requis
def exporter_factures_clients(request):
    organisation = request.organisation
    aujourd_hui = timezone.localdate()
    factures = Invoice.objects.filter(organization=organisation).select_related(
        "customer",
    ).annotate(total_encaisse=Sum("payments__amount")).order_by(
        "-issued_at", "-id",
    )
    lignes = []
    for facture in factures:
        encaisse = facture.total_encaisse or Decimal("0")
        reste = max(facture.amount - encaisse, Decimal("0"))
        lignes.append([
            facture.number,
            facture.customer.name,
            facture.description,
            facture.issued_at.strftime("%d/%m/%Y"),
            facture.due_at.strftime("%d/%m/%Y"),
            facture.amount,
            encaisse,
            reste,
            statut_facture(reste, encaisse, facture.due_at, aujourd_hui),
        ])
    return reponse_csv(
        "factures_clients_finpilot.csv",
        [
            "Numéro", "Client", "Description", "Date d’émission", "Échéance",
            "Montant facturé (FCFA)", "Montant encaissé (FCFA)",
            "Solde restant (FCFA)", "Statut",
        ],
        lignes,
    )
