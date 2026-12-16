"""Paramètres, export et invitations de l’organisation."""

import csv
import io
import math
import zipfile
from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.db import transaction as db_transaction
from django.db.models import Q
from django.http import FileResponse, HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from pathlib import Path
from tempfile import SpooledTemporaryFile
from .budgets import budgets
from .commun import email_est_en_mode_console, envoyer_courriel_modele, journaliser_activite, organisation_du_membre
from .fournisseurs import fournisseurs
from .transactions import transactions
from ..acces import abonnement_requis, acces_refuse, membre_requis, objet_ou_404
from ..forms import InvitationSignupForm, OrganizationInvitationForm, OrganizationSettingsForm, SoldeReferenceForm
from ..models import ActivityLog, AnomalyAlert, BankStatementLine, Budget, Customer, Invoice, InvoicePayment, InvoiceReminder, Membership, OrganizationInvitation, RecurringTransaction, Subscription, Supplier, SupplierBill, SupplierPayment, Transaction


@login_required
@membre_requis
def abonnement_expire(request):
    organisation = organisation_du_membre(request.user)
    abonnement = organisation.subscription
    if abonnement.status in (Subscription.Status.TRIAL, Subscription.Status.ACTIVE):
        return redirect("accueil")

    return render(request, "core/abonnement_expire.html", {
        "organisation": organisation,
        "abonnement": abonnement,
        "peut_exporter": Membership.objects.filter(
            user=request.user,
            organization=organisation,
            role=Membership.Role.OWNER,
        ).exists(),
    })


@login_required
@abonnement_requis
def parametres_organisation(request):
    membership = get_object_or_404(
        Membership.objects.select_related("organization", "user"),
        user=request.user,
    )
    organisation = membership.organization
    abonnement = organisation.subscription
    abonnement.refresh_status()
    invite_form = OrganizationInvitationForm()
    form = OrganizationSettingsForm(instance=organisation)
    solde_form = SoldeReferenceForm(instance=organisation)

    if request.method == "POST":
        action = request.POST.get("action", "modifier_organisation")
        if membership.role != Membership.Role.OWNER:
            return acces_refuse(request)

        if action == "creer_invitation":
            invite_form = OrganizationInvitationForm(request.POST)
            if invite_form.is_valid():
                email = invite_form.cleaned_data["email"]
                utilisateur = get_user_model().objects.filter(
                    email__iexact=email
                ).first()
                if utilisateur is None:
                    utilisateur = get_user_model().objects.filter(
                        username__iexact=email
                    ).first()

                if utilisateur and Membership.objects.filter(
                    user=utilisateur,
                    organization=organisation,
                ).exists():
                    invite_form.add_error(
                        "email",
                        "Cette personne est déjà membre de l’espace.",
                    )
                elif utilisateur and Membership.objects.filter(
                    user=utilisateur,
                ).exclude(organization=organisation).exists():
                    invite_form.add_error(
                        "email",
                        "Cette adresse appartient déjà à un autre espace FINPILOT.",
                    )
                else:
                    invitation = OrganizationInvitation.objects.filter(
                        organization=organisation,
                        email__iexact=email,
                        accepted_at__isnull=True,
                        expires_at__gt=timezone.now(),
                    ).first()
                    if invitation:
                        invitation.role = invite_form.cleaned_data["role"]
                        invitation.invited_by = request.user
                        invitation.expires_at = timezone.now() + timedelta(days=7)
                        invitation.save(
                            update_fields=["role", "invited_by", "expires_at"]
                        )
                    else:
                        invitation = OrganizationInvitation.objects.create(
                            organization=organisation,
                            email=email,
                            role=invite_form.cleaned_data["role"],
                            invited_by=request.user,
                        )
                    journaliser_activite(
                        organisation,
                        request.user,
                        "invitation_creee",
                        f"A créé une invitation pour {email} avec le rôle {invitation.get_role_display()}.",
                    )
                    invitation_url = request.build_absolute_uri(
                        reverse(
                            "accepter_invitation",
                            kwargs={"token": invitation.token},
                        )
                    )
                    courriel_envoye = envoyer_courriel_modele(
                        f"Invitation à rejoindre {organisation.name} sur FINPILOT",
                        "invitation",
                        {
                            "invitation": invitation,
                            "invitation_url": invitation_url,
                        },
                        invitation.email,
                    )
                    if courriel_envoye:
                        statut_email = "console" if email_est_en_mode_console() else "envoye"
                    else:
                        statut_email = "echec"
                    return redirect(
                        f"{reverse('parametres_organisation')}?invitation={invitation.id}&invitation_email={statut_email}"
                    )
        elif action == "annuler_invitation":
            invitation = objet_ou_404(
                OrganizationInvitation.objects.filter(
                    organization=organisation,
                    accepted_at__isnull=True,
                ),
                pk=request.POST.get("invitation_id"),
            )
            if invitation:
                email_invite = invitation.email
                invitation.delete()
                journaliser_activite(
                    organisation,
                    request.user,
                    "invitation_revoquee",
                    f"A révoqué l’invitation destinée à {email_invite}.",
                )
            return redirect(
                f"{reverse('parametres_organisation')}?invitation_retiree=1"
            )
        elif action == "modifier_role_membre":
            membre = objet_ou_404(
                Membership,
                pk=request.POST.get("membership_id"),
                organization=organisation,
            )
            nouveau_role = request.POST.get("role")
            roles_autorises = {
                Membership.Role.ADMIN,
                Membership.Role.TREASURER,
                Membership.Role.MEMBER,
            }
            if (
                membre.user_id == request.user.id
                or membre.role == Membership.Role.OWNER
                or nouveau_role not in roles_autorises
            ):
                return redirect(
                    f"{reverse('parametres_organisation')}?gestion_equipe=refusee"
                )
            membre.role = nouveau_role
            membre.save(update_fields=["role"])
            journaliser_activite(
                organisation,
                request.user,
                "role_membre_modifie",
                f"A modifié le rôle de {membre.user.email or membre.user.username} vers {membre.get_role_display()}.",
            )
            return redirect(
                f"{reverse('parametres_organisation')}?membre_modifie=1"
            )
        elif action == "retirer_membre":
            membre = objet_ou_404(
                Membership,
                pk=request.POST.get("membership_id"),
                organization=organisation,
            )
            if membre.user_id == request.user.id or membre.role == Membership.Role.OWNER:
                return redirect(
                    f"{reverse('parametres_organisation')}?gestion_equipe=refusee"
                )
            adresse_membre = membre.user.email or membre.user.username
            membre.delete()
            journaliser_activite(
                organisation,
                request.user,
                "membre_retire",
                f"A retiré {adresse_membre} de l’espace.",
            )
            return redirect(
                f"{reverse('parametres_organisation')}?membre_retire=1"
            )
        elif action == "modifier_solde":
            solde_form = SoldeReferenceForm(request.POST, instance=organisation)
            if solde_form.is_valid():
                solde_form.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "solde_reference_modifie",
                    "A mis à jour le solde de référence de l’organisation.",
                )
                return redirect(
                    f"{reverse('parametres_organisation')}?solde_enregistre=1"
                )
        else:
            form = OrganizationSettingsForm(request.POST, instance=organisation)
            if form.is_valid():
                form.save()
                return redirect(
                    f"{reverse('parametres_organisation')}?enregistre=1"
                )
    else:
        form = OrganizationSettingsForm(instance=organisation)

    if request.method == "POST" and request.POST.get("action") == "creer_invitation":
        form = OrganizationSettingsForm(instance=organisation)
    elif request.method == "POST" and request.POST.get("action") == "annuler_invitation":
        form = OrganizationSettingsForm(instance=organisation)
    elif request.method == "POST" and request.POST.get("action") in {
        "modifier_role_membre",
        "retirer_membre",
    }:
        form = OrganizationSettingsForm(instance=organisation)
    elif request.method == "POST" and request.POST.get("action") == "modifier_solde":
        form = OrganizationSettingsForm(instance=organisation)
    elif request.method == "GET":
        form = OrganizationSettingsForm(instance=organisation)

    membres = Membership.objects.filter(
        organization=organisation,
    ).select_related("user").order_by("role", "user__email")

    invitations = OrganizationInvitation.objects.filter(
        organization=organisation,
        accepted_at__isnull=True,
        expires_at__gt=timezone.now(),
    ).select_related("invited_by").order_by("-created_at")
    for invitation in invitations:
        invitation.url = request.build_absolute_uri(
            reverse("accepter_invitation", kwargs={"token": invitation.token})
        )

    invitation_creee = None
    invitation_id = request.GET.get("invitation", "")
    if invitation_id.isdigit():
        invitation_creee = OrganizationInvitation.objects.filter(
            pk=int(invitation_id),
            organization=organisation,
            accepted_at__isnull=True,
            expires_at__gt=timezone.now(),
        ).first()
        if invitation_creee:
            invitation_creee.url = request.build_absolute_uri(
                reverse(
                    "accepter_invitation",
                    kwargs={"token": invitation_creee.token},
                )
            )

    jours_essai_restants = None
    progression_essai = 100
    if abonnement.status == Subscription.Status.TRIAL:
        secondes_restantes = (
            abonnement.trial_ends_at - timezone.now()
        ).total_seconds()
        jours_essai_restants = max(0, math.ceil(secondes_restantes / 86400))
        progression_essai = max(
            0,
            min(100, int((14 - jours_essai_restants) / 14 * 100)),
        )

    return render(request, "core/parametres_organisation.html", {
        "organisation": organisation,
        "membership": membership,
        "abonnement": abonnement,
        "membres": membres,
        "form": form,
        "solde_form": solde_form,
        "invite_form": invite_form,
        "invitations": invitations,
        "invitation_creee": invitation_creee,
        "invitation_email_status": request.GET.get("invitation_email", ""),
        "invitation_retiree": request.GET.get("invitation_retiree") == "1",
        "membre_modifie": request.GET.get("membre_modifie") == "1",
        "membre_retire": request.GET.get("membre_retire") == "1",
        "gestion_equipe_refusee": request.GET.get("gestion_equipe") == "refusee",
        "peut_modifier": membership.role == Membership.Role.OWNER,
        "jours_essai_restants": jours_essai_restants,
        "progression_essai": progression_essai,
        "modification_enregistree": request.GET.get("enregistre") == "1",
        "solde_enregistre": request.GET.get("solde_enregistre") == "1",
    })


@login_required
@membre_requis
def exporter_donnees_organisation(request):
    membership = get_object_or_404(
        Membership.objects.select_related("organization"),
        user=request.user,
    )
    if membership.role != Membership.Role.OWNER:
        return acces_refuse(request)

    organisation = membership.organization
    archive = SpooledTemporaryFile(max_size=8 * 1024 * 1024, mode="w+b")

    def csv_content(headers, rows):
        texte = io.StringIO(newline="")
        writer = csv.writer(texte, delimiter=";")
        writer.writerow(headers)
        for row in rows:
            cellules = []
            for value in row:
                value = "" if value is None else str(value)
                premiere_lettre = value.lstrip()[:1]
                if premiere_lettre in ("=", "+", "-", "@", "\t", "\r"):
                    value = "'" + value
                cellules.append(value)
            writer.writerow(cellules)
        return "\ufeff" + texte.getvalue()

    transactions = Transaction.objects.filter(
        organization=organisation,
    ).select_related("customer").order_by("date", "id")
    budgets = Budget.objects.filter(
        organization=organisation,
    ).order_by("periode_debut", "categorie")
    alertes = AnomalyAlert.objects.filter(
        organization=organisation,
    ).order_by("operation_date", "created_at")
    clients = Customer.objects.filter(organization=organisation).order_by("name")
    factures_clients = Invoice.objects.filter(
        organization=organisation,
    ).select_related("customer").prefetch_related("payments").order_by("issued_at", "id")
    paiements_clients = InvoicePayment.objects.filter(
        invoice__organization=organisation,
    ).select_related("invoice", "invoice__customer").order_by("paid_at", "id")
    relances_clients = InvoiceReminder.objects.filter(
        invoice__organization=organisation,
    ).select_related("invoice", "invoice__customer", "created_by").order_by("sent_at", "id")
    fournisseurs = Supplier.objects.filter(organization=organisation).order_by("name")
    factures_fournisseurs = SupplierBill.objects.filter(
        organization=organisation,
    ).select_related("supplier", "customer").prefetch_related("payments").order_by("issued_at", "id")
    reglements_fournisseurs = SupplierPayment.objects.filter(
        bill__organization=organisation,
    ).select_related("bill", "bill__supplier").order_by("paid_at", "id")
    operations_recurrentes = RecurringTransaction.objects.filter(
        organization=organisation,
    ).order_by("prochaine_date", "id")
    lignes_releve = BankStatementLine.objects.filter(
        statement__organization=organisation,
    ).select_related("statement", "transaction").order_by("statement_id", "row_number")
    membres = Membership.objects.filter(
        organization=organisation,
    ).select_related("user").order_by("user__email", "user__username")
    journal = ActivityLog.objects.filter(
        organization=organisation,
    ).select_related("actor").order_by("created_at", "id")

    def ajouter_justificatif(fichier_zip, fichier, dossier, identifiant):
        if not fichier:
            return ""
        chemin_archive = f"pieces_justificatives/{dossier}/{identifiant}_{Path(fichier.name).name}"
        with fichier.open("rb") as contenu:
            fichier_zip.writestr(chemin_archive, contenu.read())
        return chemin_archive

    with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as fichier_zip:
        fichier_zip.writestr(
            "transactions.csv",
            csv_content(
                [
                    "Date", "Type", "Mode de paiement", "Description", "Catégorie", "Client associé",
                    "Montant (FCFA)", "Justificatif dans l’archive", "Règle récurrente liée",
                ],
                (
                    [
                        operation.date.isoformat(),
                        operation.get_type_display(),
                        operation.get_mode_paiement_display(),
                        operation.description,
                        operation.categorie,
                        operation.customer.name if operation.customer else "",
                        operation.montant,
                        (
                            f"pieces_justificatives/transactions/{operation.pk}_{Path(operation.justificatif.name).name}"
                            if operation.justificatif else ""
                        ),
                        str(operation.recurring_rule) if operation.recurring_rule else "",
                    ]
                    for operation in transactions
                ),
            ),
        )
        for operation in transactions:
            if operation.justificatif:
                ajouter_justificatif(fichier_zip, operation.justificatif, "transactions", operation.pk)
        fichier_zip.writestr(
            "budgets.csv",
            csv_content(
                ["Mois", "Catégorie", "Montant prévu (FCFA)"],
                (
                    [budget.periode_debut.isoformat(), budget.categorie, budget.montant_prevu]
                    for budget in budgets
                ),
            ),
        )
        fichier_zip.writestr(
            "clients.csv",
            csv_content(
                ["Nom", "E-mail", "Téléphone", "Notes", "Ajouté le"],
                ([client.name, client.email, client.phone, client.notes, client.created_at.isoformat()]
                 for client in clients),
            ),
        )
        fichier_zip.writestr(
            "factures_clients.csv",
            csv_content(
                ["Client", "Numéro", "Objet", "Émise le", "Échéance", "Total (FCFA)", "Encaissé (FCFA)", "Reste (FCFA)", "Statut"],
                (
                    [
                        facture.customer.name, facture.number, facture.description,
                        facture.issued_at.isoformat(), facture.due_at.isoformat(), facture.amount,
                        sum((paiement.amount for paiement in facture.payments.all()), Decimal("0")),
                        max(facture.amount - sum((paiement.amount for paiement in facture.payments.all()), Decimal("0")), Decimal("0")),
                        facture.status_label,
                    ]
                    for facture in factures_clients
                ),
            ),
        )
        fichier_zip.writestr(
            "encaissements_clients.csv",
            csv_content(
                ["Date", "Facture", "Client", "Mode", "Montant (FCFA)"],
                ([p.paid_at.isoformat(), p.invoice.number, p.invoice.customer.name,
                  p.get_mode_paiement_display(), p.amount] for p in paiements_clients),
            ),
        )
        fichier_zip.writestr(
            "relances_clients.csv",
            csv_content(
                ["Date", "Facture", "Client", "Mode", "Enregistrée par", "Note"],
                ([r.sent_at.isoformat(), r.invoice.number, r.invoice.customer.name,
                  r.get_channel_display(), (r.created_by.email or r.created_by.username) if r.created_by else "",
                  r.note] for r in relances_clients),
            ),
        )
        fichier_zip.writestr(
            "fournisseurs.csv",
            csv_content(
                ["Nom", "E-mail", "Téléphone", "Notes", "Ajouté le"],
                ([f.name, f.email, f.phone, f.notes, f.created_at.isoformat()] for f in fournisseurs),
            ),
        )
        fichier_zip.writestr(
            "factures_fournisseurs.csv",
            csv_content(
                ["Fournisseur", "Client / dossier", "Numéro", "Objet", "Émise le", "Échéance", "Total (FCFA)", "Payé (FCFA)", "Reste (FCFA)", "Justificatif dans l’archive"],
                (
                    [
                        facture.supplier.name, facture.customer.name if facture.customer else "",
                        facture.number, facture.description, facture.issued_at.isoformat(),
                        facture.due_at.isoformat(), facture.amount,
                        sum((paiement.amount for paiement in facture.payments.all()), Decimal("0")),
                        max(facture.amount - sum((paiement.amount for paiement in facture.payments.all()), Decimal("0")), Decimal("0")),
                        (f"pieces_justificatives/factures_fournisseurs/{facture.pk}_{Path(facture.justificatif.name).name}"
                         if facture.justificatif else ""),
                    ]
                    for facture in factures_fournisseurs
                ),
            ),
        )
        for facture in factures_fournisseurs:
            if facture.justificatif:
                ajouter_justificatif(fichier_zip, facture.justificatif, "factures_fournisseurs", facture.pk)
        fichier_zip.writestr(
            "reglements_fournisseurs.csv",
            csv_content(
                ["Date", "Facture", "Fournisseur", "Mode", "Montant (FCFA)"],
                ([p.paid_at.isoformat(), p.bill.number, p.bill.supplier.name,
                  p.get_mode_paiement_display(), p.amount] for p in reglements_fournisseurs),
            ),
        )
        fichier_zip.writestr(
            "operations_recurrentes.csv",
            csv_content(
                ["Type", "Description", "Catégorie", "Montant (FCFA)", "Prochaine date", "Jour du mois", "Date de fin", "Active"],
                ([o.get_type_display(), o.description, o.categorie, o.montant,
                  o.prochaine_date.isoformat(), o.jour_du_mois,
                  o.date_fin.isoformat() if o.date_fin else "", "Oui" if o.active else "Non"]
                 for o in operations_recurrentes),
            ),
        )
        fichier_zip.writestr(
            "rapprochement_bancaire.csv",
            csv_content(
                ["Relevé", "Ligne", "Date", "Description", "Référence", "Montant signé (FCFA)", "Transaction liée", "Statut"],
                ([ligne.statement.file_name, ligne.row_number, ligne.operation_date.isoformat(),
                  ligne.description, ligne.reference, ligne.amount_signed,
                  ligne.transaction_id or "", ligne.status_label] for ligne in lignes_releve),
            ),
        )
        fichier_zip.writestr(
            "membres.csv",
            csv_content(
                ["E-mail", "Identifiant", "Rôle"],
                ([m.user.email, m.user.username, m.get_role_display()] for m in membres),
            ),
        )
        fichier_zip.writestr(
            "journal_activite.csv",
            csv_content(
                ["Date", "Utilisateur", "Action", "Détail"],
                ([log.created_at.isoformat(),
                  (log.actor.email or log.actor.username) if log.actor else "",
                  log.action, log.message] for log in journal),
            ),
        )
        fichier_zip.writestr(
            "alertes_smartaudit.csv",
            csv_content(
                ["Date", "Règle", "Alerte", "Description", "Montant (FCFA)", "Risque", "Statut", "Active"],
                (
                    [
                        alerte.operation_date.isoformat(),
                        alerte.rule_code,
                        alerte.title,
                        alerte.description,
                        alerte.amount,
                        alerte.get_risk_display(),
                        alerte.get_status_display(),
                        "Oui" if alerte.active else "Non",
                    ]
                    for alerte in alertes
                ),
            ),
        )
        fichier_zip.writestr(
            "organisation.txt",
            f"Organisation : {organisation.name}\n"
            f"Export réalisé le : {timezone.localtime():%d/%m/%Y à %H:%M}\n",
        )
        fichier_zip.writestr(
            "LISEZ-MOI.txt",
            "Archive d’export FINPILOT. Les fichiers CSV utilisent le point-virgule comme séparateur et l’encodage UTF-8 avec BOM.\n"
            "Les justificatifs présents dans l’archive sont référencés par leur chemin dans les CSV concernés.\n"
            "Cette archive est une copie de vos données ; elle ne restaure pas automatiquement un espace FINPILOT.\n",
        )

    archive.seek(0)
    nom_fichier = f"finpilot-export-{timezone.localdate():%Y%m%d}.zip"
    return FileResponse(
        archive,
        as_attachment=True,
        filename=nom_fichier,
        content_type="application/zip",
    )


def accepter_invitation(request, token):
    invitation = get_object_or_404(
        OrganizationInvitation.objects.select_related("organization"),
        token=token,
    )
    if invitation.accepted_at or invitation.expires_at <= timezone.now():
        return render(
            request,
            "core/invitation_indisponible.html",
            {"organisation": invitation.organization},
            status=410,
        )

    User = get_user_model()
    utilisateur_existant = User.objects.filter(
        email__iexact=invitation.email
    ).first()
    if utilisateur_existant is None:
        utilisateur_existant = User.objects.filter(
            username__iexact=invitation.email
        ).first()

    if request.user.is_authenticated:
        adresse_connectee = (request.user.email or request.user.username).strip().lower()
        if adresse_connectee != invitation.email.strip().lower():
            return render(
                request,
                "core/permission_refusee.html",
                {
                    "message": "Connecte-toi avec l’adresse e-mail visée par cette invitation.",
                    "changer_de_compte": True,
                    "invitation": invitation,
                },
                status=403,
            )
        utilisateur = request.user
    elif utilisateur_existant:
        return redirect(
            f"{reverse('login')}?{urlencode({'next': request.path})}"
        )
    else:
        form = InvitationSignupForm(request.POST or None)
        if request.method == "POST" and form.is_valid():
            with db_transaction.atomic():
                utilisateur = User.objects.create_user(
                    username=invitation.email,
                    email=invitation.email,
                    password=form.cleaned_data["mot_de_passe"],
                )
                Membership.objects.get_or_create(
                    organization=invitation.organization,
                    user=utilisateur,
                    defaults={"role": invitation.role},
                )
                invitation.accepted_at = timezone.now()
                invitation.save(update_fields=["accepted_at"])
                journaliser_activite(
                    invitation.organization,
                    utilisateur,
                    "invitation_acceptee",
                    f"A rejoint l’espace avec le rôle {invitation.get_role_display()}.",
                )
            login(request, utilisateur)
            return redirect("accueil")

        return render(request, "core/invitation_accepter.html", {
            "form": form,
            "invitation": invitation,
        })

    if Membership.objects.filter(user=utilisateur).exclude(
        organization=invitation.organization
    ).exists():
        return render(
            request,
            "core/invitation_indisponible.html",
            {
                "organisation": invitation.organization,
                "message": (
                    "Ce compte est déjà rattaché à un autre espace FINPILOT. "
                    "La sélection de plusieurs espaces n’est pas encore disponible."
                ),
            },
            status=409,
        )

    with db_transaction.atomic():
        Membership.objects.get_or_create(
            organization=invitation.organization,
            user=utilisateur,
            defaults={"role": invitation.role},
        )
        invitation.accepted_at = timezone.now()
        invitation.save(update_fields=["accepted_at"])
        journaliser_activite(
            invitation.organization,
            utilisateur,
            "invitation_acceptee",
            f"A rejoint l’espace avec le rôle {invitation.get_role_display()}.",
        )
    login(request, utilisateur)
    return redirect("accueil")


def changer_compte_pour_invitation(request, token):
    if request.method != "POST" or not request.user.is_authenticated:
        return redirect("accepter_invitation", token=token)

    invitation = get_object_or_404(OrganizationInvitation, token=token)
    if invitation.accepted_at or invitation.expires_at <= timezone.now():
        return redirect("accepter_invitation", token=token)

    logout(request)
    chemin_invitation = reverse("accepter_invitation", kwargs={"token": token})
    return redirect(f"{reverse('login')}?{urlencode({'next': chemin_invitation})}")


@login_required
@abonnement_requis
def journal_activite(request):
    organisation = request.organisation
    activites = ActivityLog.objects.filter(
        organization=organisation,
    ).select_related("actor")
    recherche = request.GET.get("q", "").strip()
    action_filtre = request.GET.get("action", "").strip()
    date_debut = request.GET.get("date_debut", "").strip()
    date_fin = request.GET.get("date_fin", "").strip()
    erreur_periode = False

    actions_disponibles = list(
        activites.order_by().values_list("action", flat=True).distinct()
    )
    libelles_actions = {
        "releve_bancaire_importe": "Relevé bancaire importé",
        "transaction_rapprochee": "Transaction rapprochée",
        "transaction_dissociee": "Rapprochement annulé",
        "client_cree": "Client créé",
        "facture_creee": "Facture client créée",
        "facture_client_modifiee": "Facture client corrigée",
        "facture_encaissee": "Facture client encaissée",
        "fournisseur_cree": "Fournisseur créé",
        "facture_fournisseur_creee": "Facture fournisseur enregistrée",
        "facture_fournisseur_modifiee": "Facture fournisseur corrigée",
        "facture_fournisseur_payee": "Facture fournisseur réglée",
        "transaction_creee": "Transaction créée",
        "transaction_modifiee": "Transaction modifiée",
        "transaction_supprimee": "Transaction supprimée",
        "supprimer_justificatif": "Justificatif supprimé",
        "import_csv": "Import CSV",
        "recurrence_creee": "Récurrence créée",
        "recurrence_modifiee": "Récurrence modifiée",
        "recurrence_supprimee": "Récurrence supprimée",
        "recurrences_generees": "Récurrences générées",
        "budget_cree": "Budget créé",
        "budget_modifie": "Budget modifié",
        "budget_supprime": "Budget supprimé",
        "budgets_copies": "Budgets copiés",
        "invitation_creee": "Invitation créée",
        "invitation_revoquee": "Invitation révoquée",
        "role_membre_modifie": "Rôle d’un membre modifié",
        "membre_retire": "Membre retiré",
        "solde_reference_modifie": "Solde de référence modifié",
        "invitation_acceptee": "Invitation acceptée",
        "organisation_creee": "Espace créé",
    }
    if action_filtre not in actions_disponibles:
        action_filtre = ""
    if action_filtre:
        activites = activites.filter(action=action_filtre)
    if recherche:
        activites = activites.filter(
            Q(message__icontains=recherche)
            | Q(actor__email__icontains=recherche)
            | Q(actor__username__icontains=recherche)
        )
    if date_debut:
        try:
            activites = activites.filter(
                created_at__date__gte=date.fromisoformat(date_debut)
            )
        except ValueError:
            date_debut = ""
            erreur_periode = True
    if date_fin:
        try:
            activites = activites.filter(
                created_at__date__lte=date.fromisoformat(date_fin)
            )
        except ValueError:
            date_fin = ""
            erreur_periode = True
    if date_debut and date_fin and date_debut > date_fin:
        date_debut = ""
        date_fin = ""
        erreur_periode = True
        activites = ActivityLog.objects.filter(
            organization=organisation,
        ).select_related("actor")
        if action_filtre:
            activites = activites.filter(action=action_filtre)
        if recherche:
            activites = activites.filter(
                Q(message__icontains=recherche)
                | Q(actor__email__icontains=recherche)
                | Q(actor__username__icontains=recherche)
            )

    activites = activites.order_by("-created_at", "-id")
    if request.GET.get("export") == "csv":
        reponse = HttpResponse(content_type="text/csv; charset=utf-8")
        reponse["Content-Disposition"] = 'attachment; filename="journal-activite-finpilot.csv"'
        reponse.write("\ufeff")
        writer = csv.writer(reponse, delimiter=";")
        writer.writerow(["Date", "Membre", "Action", "Détail"])
        for activite in activites:
            ligne = [
                timezone.localtime(activite.created_at).strftime("%d/%m/%Y %H:%M"),
                (activite.actor.email or activite.actor.username)
                if activite.actor else "Compte supprimé",
                libelles_actions.get(
                    activite.action,
                    activite.action.replace("_", " ").capitalize(),
                ),
                activite.message,
            ]
            writer.writerow([
                "'" + valeur if isinstance(valeur, str) and valeur.lstrip()[:1] in ("=", "+", "-", "@", "\t", "\r") else valeur
                for valeur in ligne
            ])
        return reponse

    filtres_url = request.GET.copy()
    filtres_url.pop("page", None)
    filtres_url.pop("export", None)
    query_string = filtres_url.urlencode()
    page = Paginator(activites, 50).get_page(request.GET.get("page"))
    for activite in page.object_list:
        activite.action_libelle = libelles_actions.get(
            activite.action,
            activite.action.replace("_", " ").capitalize(),
        )
    return render(request, "core/journal_activite.html", {
        "activites": page,
        "recherche": recherche,
        "action_filtre": action_filtre,
        "actions": [
            (action, libelles_actions.get(action, action.replace("_", " ").capitalize()))
            for action in sorted(actions_disponibles)
        ],
        "date_debut": date_debut,
        "date_fin": date_fin,
        "erreur_periode": erreur_periode,
        "query_string": query_string,
        "nombre_resultats": page.paginator.count,
    })
