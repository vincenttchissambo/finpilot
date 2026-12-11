import csv
import calendar
import hashlib
import io
import json
import logging
import math
import smtplib
import unicodedata
import zipfile
from functools import wraps
from collections import defaultdict
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from pathlib import Path
from tempfile import SpooledTemporaryFile

from django.contrib import messages
from django.contrib.auth import get_user_model, login, logout
from django.contrib.auth.decorators import login_required
from django.conf import settings
from django.core.mail import BadHeaderError, send_mail
from django.core.paginator import Paginator
from django.db import DatabaseError, IntegrityError, connection, transaction as db_transaction
from django.db.models import Count, F, Q, Sum
from django.http import FileResponse, HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode

from core.templatetags.finpilot_format import montant as format_montant
from django.views.decorators.http import require_GET

from .forms import (
    BudgetForm,
    CSVImportForm,
    CustomerForm,
    FinancialObjectiveForm,
    InvoiceForm,
    InvoicePaymentForm,
    InvitationSignupForm,
    InscriptionForm,
    OrganizationInvitationForm,
    OrganizationSettingsForm,
    RecurringTransactionForm,
    SoldeReferenceForm,
    StatementUploadForm,
    SubscriptionPaymentForm,
    SupportReplyForm,
    SupportTicketForm,
    SupplierBillForm,
    SupplierForm,
    SupplierPaymentForm,
    TransactionForm,
)
from .models import (
    ActivityLog,
    AnomalyAlert,
    Budget,
    BankStatement,
    BankStatementLine,
    Customer,
    FinancialObjective,
    Invoice,
    InvoicePayment,
    InvoiceReminder,
    Membership,
    Organization,
    OrganizationInvitation,
    RecurringTransaction,
    Subscription,
    SubscriptionPayment,
    SupportTicket,
    SupportTicketMessage,
    Supplier,
    SupplierBill,
    SupplierPayment,
    Transaction,
)

logger = logging.getLogger(__name__)


def envoyer_courriel_modele(sujet, modele, contexte, destinataire):
    texte = render_to_string(f"core/emails/{modele}.txt", contexte)
    html = render_to_string(f"core/emails/{modele}.html", contexte)
    try:
        return send_mail(
            sujet,
            texte,
            settings.DEFAULT_FROM_EMAIL,
            [destinataire],
            html_message=html,
            fail_silently=False,
        ) > 0
    except (BadHeaderError, smtplib.SMTPException, OSError):
        logger.exception("Échec d’envoi du courriel FINPILOT (%s).", modele)
        return False


def email_est_en_mode_console():
    return settings.EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend"


@require_GET
def health_check(request):
    """Small readiness endpoint for the app server and its database."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
    except DatabaseError:
        return JsonResponse({"status": "unavailable"}, status=503)
    return JsonResponse({"status": "ok"})


def abonnement_requis(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not Membership.objects.filter(user=request.user).exists():
            # Le super-administrateur n'appartient à aucune organisation : il garde
            # sa session et rejoint son propre tableau de bord.
            if request.user.is_superuser:
                return redirect("superadmin_dashboard")
            logout(request)
            return redirect("espace_revoque")
        organisation = organisation_du_membre(request.user)
        statut = organisation.subscription.refresh_status()
        if statut not in (Subscription.Status.TRIAL, Subscription.Status.ACTIVE):
            return redirect("abonnement_expire")
        return view_func(request, *args, **kwargs)

    return wrapper


def peut_modifier_les_donnees(user):
    return Membership.objects.filter(
        user=user,
        role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.TREASURER),
    ).exists()


def acces_refuse(request):
    return render(request, "core/permission_refusee.html", status=403)


def suivre_rythme_objectif(debut, fin, aujourd_hui, cible, reel, est_plafond=False):
    jours_periode = (fin - debut).days
    en_cours = debut <= aujourd_hui < fin
    termine = aujourd_hui >= fin
    if en_cours:
        jours_ecoules = min((aujourd_hui - debut).days + 1, jours_periode)
        jours_restants = max((fin - aujourd_hui).days - 1, 0)
        cible_a_date = cible * Decimal(jours_ecoules) / Decimal(jours_periode)
        rythme_conforme = reel <= cible_a_date if est_plafond else reel >= cible_a_date
        if est_plafond:
            statut = "Plafond dépassé" if reel > cible else ("Dans l’enveloppe" if rythme_conforme else "Dépenses en avance")
            restant = max(cible - reel, Decimal("0"))
        else:
            statut = "Objectif atteint" if reel >= cible else ("Dans le rythme" if rythme_conforme else "En retard sur le rythme")
            restant = max(cible - reel, Decimal("0"))
        projection = reel * Decimal(jours_periode) / Decimal(jours_ecoules)
        par_jour = restant / Decimal(jours_restants) if jours_restants and restant > 0 else Decimal("0")
    elif termine:
        jours_restants = 0
        rythme_conforme = reel <= cible if est_plafond else reel >= cible
        statut = ("Sous le plafond" if rythme_conforme else "Plafond dépassé") if est_plafond else ("Objectif atteint" if rythme_conforme else "Non atteint")
        projection = None
        par_jour = Decimal("0")
    else:
        jours_restants = jours_periode
        rythme_conforme = None
        statut = "À venir"
        projection = None
        par_jour = Decimal("0")
    taux = int(reel / cible * 100) if cible else 0
    return {
        "taux": taux,
        "barre": max(0, min(taux, 100)),
        "atteint": reel <= cible if est_plafond else reel >= cible,
        "rythme_conforme": rythme_conforme,
        "en_cours": en_cours,
        "projection": projection,
        "restant": max(cible - reel, Decimal("0")),
        "par_jour": par_jour,
        "jours_restants": jours_restants,
        "etat": statut,
    }


def journaliser_activite(organisation, acteur, action, message):
    ActivityLog.objects.create(
        organization=organisation,
        actor=acteur,
        action=action,
        message=message[:255],
    )

@login_required
@abonnement_requis
def accueil(request):
    organisation = organisation_du_membre(request.user)
    aujourd_hui = timezone.localdate()
    mois_francais = [
        "Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin",
        "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc.",
    ]
    mois_options = [
        (1, "Janvier"), (2, "Février"), (3, "Mars"), (4, "Avril"),
        (5, "Mai"), (6, "Juin"), (7, "Juillet"), (8, "Août"),
        (9, "Septembre"), (10, "Octobre"), (11, "Novembre"), (12, "Décembre"),
    ]
    periode_invalide = False
    try:
        mois_selectionne = int(request.GET.get("month", aujourd_hui.month))
        if not 1 <= mois_selectionne <= 12:
            raise ValueError
    except (TypeError, ValueError):
        mois_selectionne = aujourd_hui.month
        periode_invalide = True

    annees_enregistrees = {
        jour.year
        for jour in Transaction.objects.filter(organization=organisation)
        .dates("date", "year")
    }
    annees_enregistrees.add(aujourd_hui.year)
    try:
        annee_selectionnee = int(request.GET.get("year", aujourd_hui.year))
        if not 1900 <= annee_selectionnee <= aujourd_hui.year + 5:
            raise ValueError
    except (TypeError, ValueError):
        annee_selectionnee = aujourd_hui.year
        periode_invalide = True
    if periode_invalide:
        mois_selectionne = aujourd_hui.month
        annee_selectionnee = aujourd_hui.year
    annees_enregistrees.update(
        jour.year
        for jour in Budget.objects.filter(organization=organisation)
        .dates("periode_debut", "year")
    )
    annees_enregistrees.add(annee_selectionnee)
    annees_options = sorted(annees_enregistrees, reverse=True)
    nom_mois_selectionne = mois_options[mois_selectionne - 1][1]
    periode_selectionnee = f"{nom_mois_selectionne} {annee_selectionnee}"
    debut_periode = date(annee_selectionnee, mois_selectionne, 1)
    fin_periode = (
        date(annee_selectionnee + 1, 1, 1)
        if mois_selectionne == 12
        else date(annee_selectionnee, mois_selectionne + 1, 1)
    )

    mois_a_afficher = []

    for decalage in range(-5, 1):
        index_mois = annee_selectionnee * 12 + mois_selectionne - 1 + decalage
        annee = index_mois // 12
        mois = index_mois % 12 + 1

        debut = date(annee, mois, 1)

        if mois == 12:
            fin = date(annee + 1, 1, 1)
        else:
            fin = date(annee, mois + 1, 1)

        totaux = {
            Transaction.Type.RECETTE: Decimal("0"),
            Transaction.Type.DEPENSE: Decimal("0"),
        }

        lignes = (
            Transaction.objects.filter(
                organization=organisation,
                date__gte=debut,
                date__lt=fin,
            )
            .values("type")
            .annotate(total=Sum("montant"))
        )

        for ligne in lignes:
            totaux[ligne["type"]] = ligne["total"] or Decimal("0")

        mois_a_afficher.append({
            "label": mois_francais[mois - 1],
            "numero": mois,
            "annee": annee,
            "recettes": totaux[Transaction.Type.RECETTE],
            "depenses": totaux[Transaction.Type.DEPENSE],
        })

    montant_max = max(
        [
            montant
            for mois in mois_a_afficher
            for montant in (mois["recettes"], mois["depenses"])
        ],
        default=Decimal("0"),
    )

    for mois in mois_a_afficher:
        if montant_max > 0:
            mois["recettes_pct"] = int(
                mois["recettes"] / montant_max * 100
            )
            mois["depenses_pct"] = int(
                mois["depenses"] / montant_max * 100
            )
        else:
            mois["recettes_pct"] = 0
            mois["depenses_pct"] = 0

    recettes = mois_a_afficher[-1]["recettes"]
    depenses = mois_a_afficher[-1]["depenses"]
    resultat = recettes - depenses
    objectif_mois = FinancialObjective.objects.filter(
        organization=organisation, period_start=debut_periode,
    ).first()
    objectifs_dashboard = []
    if objectif_mois:
        for libelle, cible, reel, limite in (
            ("Recettes", objectif_mois.revenue_target, recettes, False),
            ("Plafond de dépenses", objectif_mois.expense_limit, depenses, True),
            ("Résultat net", objectif_mois.net_result_target, resultat, False),
        ):
            if cible is None:
                continue
            objectifs_dashboard.append({
                "libelle": libelle,
                "cible": cible,
                "reel": reel,
                "limite": limite,
                **suivre_rythme_objectif(
                    debut_periode, fin_periode, aujourd_hui, cible, reel,
                    est_plafond=limite,
                ),
            })
    marge = resultat / recettes * 100 if recettes > 0 else Decimal("0")
    date_limite_echeances = aujourd_hui + timedelta(days=30)
    prochaines_echeances = list(
        RecurringTransaction.objects.filter(
            organization=organisation,
            active=True,
            prochaine_date__lte=date_limite_echeances,
        ).filter(
            Q(date_fin__isnull=True) | Q(date_fin__gte=F("prochaine_date"))
        ).order_by("prochaine_date", "description")[:8]
    )
    for echeance in prochaines_echeances:
        echeance.jours_restants = (echeance.prochaine_date - aujourd_hui).days

    factures_retard_qs = Invoice.objects.filter(
        organization=organisation,
        due_at__lt=aujourd_hui,
    ).select_related("customer").annotate(
        total_encaisse=Sum("payments__amount")
    ).filter(
        Q(total_encaisse__isnull=True) | Q(amount__gt=F("total_encaisse"))
    ).order_by("due_at", "id")
    nombre_factures_en_retard = factures_retard_qs.count()
    total_factures_en_retard = sum(
        (
            montant - (encaisse or Decimal("0"))
            for montant, encaisse in factures_retard_qs.values_list(
                "amount", "total_encaisse"
            )
        ),
        Decimal("0"),
    )
    factures_en_retard = list(factures_retard_qs[:8])
    for facture in factures_en_retard:
        facture.solde_a_encaisser = facture.amount - (
            facture.total_encaisse or Decimal("0")
        )
        facture.jours_retard = (aujourd_hui - facture.due_at).days

    factures_fournisseurs_retard_qs = SupplierBill.objects.filter(
        organization=organisation,
        due_at__lt=aujourd_hui,
    ).select_related("supplier").annotate(
        total_regle=Sum("payments__amount")
    ).filter(
        Q(total_regle__isnull=True) | Q(amount__gt=F("total_regle"))
    ).order_by("due_at", "id")
    nombre_factures_fournisseurs_retard = factures_fournisseurs_retard_qs.count()
    total_factures_fournisseurs_retard = sum(
        (
            montant - (regle or Decimal("0"))
            for montant, regle in factures_fournisseurs_retard_qs.values_list(
                "amount", "total_regle"
            )
        ),
        Decimal("0"),
    )
    factures_fournisseurs_en_retard = list(factures_fournisseurs_retard_qs[:8])
    for facture in factures_fournisseurs_en_retard:
        facture.solde_a_payer = facture.amount - (
            facture.total_regle or Decimal("0")
        )
        facture.jours_retard = (aujourd_hui - facture.due_at).days

    date_limite_factures = aujourd_hui + timedelta(days=7)
    factures_clients_a_echeance_qs = Invoice.objects.filter(
        organization=organisation,
        due_at__gte=aujourd_hui,
        due_at__lte=date_limite_factures,
    ).select_related("customer").annotate(
        total_encaisse=Sum("payments__amount")
    ).filter(
        Q(total_encaisse__isnull=True) | Q(amount__gt=F("total_encaisse"))
    ).order_by("due_at", "id")
    factures_fournisseurs_a_echeance_qs = SupplierBill.objects.filter(
        organization=organisation,
        due_at__gte=aujourd_hui,
        due_at__lte=date_limite_factures,
    ).select_related("supplier").annotate(
        total_regle=Sum("payments__amount")
    ).filter(
        Q(total_regle__isnull=True) | Q(amount__gt=F("total_regle"))
    ).order_by("due_at", "id")
    total_clients_a_encaisser = sum(
        (
            montant - (encaisse or Decimal("0"))
            for montant, encaisse in factures_clients_a_echeance_qs.values_list(
                "amount", "total_encaisse"
            )
        ),
        Decimal("0"),
    )
    total_fournisseurs_a_regler = sum(
        (
            montant - (regle or Decimal("0"))
            for montant, regle in factures_fournisseurs_a_echeance_qs.values_list(
                "amount", "total_regle"
            )
        ),
        Decimal("0"),
    )
    echeances_factures = []
    for facture in factures_clients_a_echeance_qs[:10]:
        echeances_factures.append({
            "sens": "client",
            "nom": facture.customer.name,
            "numero": facture.number,
            "date": facture.due_at,
            "jours": (facture.due_at - aujourd_hui).days,
            "montant": facture.amount - (facture.total_encaisse or Decimal("0")),
            "url": reverse("ventes"),
        })
    for facture in factures_fournisseurs_a_echeance_qs[:10]:
        echeances_factures.append({
            "sens": "fournisseur",
            "nom": facture.supplier.name,
            "numero": facture.number,
            "date": facture.due_at,
            "jours": (facture.due_at - aujourd_hui).days,
            "montant": facture.amount - (facture.total_regle or Decimal("0")),
            "url": reverse("fournisseurs"),
        })
    echeances_factures.sort(key=lambda ligne: (ligne["date"], ligne["sens"]))
    nombre_echeances_factures = (
        factures_clients_a_echeance_qs.count()
        + factures_fournisseurs_a_echeance_qs.count()
    )

    debut_mois = debut_periode
    budgets_du_mois = list(
        Budget.objects.filter(
            organization=organisation,
            periode_debut=debut_mois,
        )
    )
    budget_total = sum(
        (budget.montant_prevu for budget in budgets_du_mois),
        Decimal("0"),
    )
    depenses_par_categorie = {
        ligne["categorie"].casefold(): ligne["total"] or Decimal("0")
        for ligne in Transaction.objects.filter(
            organization=organisation,
            date__gte=debut_mois,
            date__lt=fin_periode,
            type=Transaction.Type.DEPENSE,
        ).values("categorie").annotate(total=Sum("montant"))
    }
    budget_projection_active = debut_mois <= aujourd_hui < fin_periode
    projection_depenses_budgetees = None
    jours_ecoules_budget = max((aujourd_hui - debut_mois).days + 1, 1)
    jours_periode_budget = (fin_periode - debut_mois).days
    depenses_budgetees_a_date = {}
    if budget_projection_active and jours_periode_budget:
        depenses_budgetees_a_date = {
            ligne["categorie"].casefold(): ligne["total"] or Decimal("0")
            for ligne in Transaction.objects.filter(
                organization=organisation,
                date__gte=debut_mois,
                date__lte=aujourd_hui,
                type=Transaction.Type.DEPENSE,
            ).values("categorie").annotate(total=Sum("montant"))
        }
        projection_depenses_budgetees = Decimal("0")
        for budget in budgets_du_mois:
            depense_a_date = depenses_budgetees_a_date.get(
                budget.categorie.casefold(), Decimal("0")
            )
            projection_depenses_budgetees += (
                depense_a_date * jours_periode_budget / jours_ecoules_budget
            )
    depenses_budgetees = sum(
        (
            depenses_par_categorie.get(budget.categorie.casefold(), Decimal("0"))
            for budget in budgets_du_mois
        ),
        Decimal("0"),
    )
    lignes_budget = []
    for budget in budgets_du_mois:
        depense_categorie = depenses_par_categorie.get(
            budget.categorie.casefold(), Decimal("0")
        )
        taux_categorie = (
            int(depense_categorie / budget.montant_prevu * 100)
            if budget.montant_prevu > 0 else 0
        )
        depense_a_date = depenses_budgetees_a_date.get(
            budget.categorie.casefold(), Decimal("0")
        )
        projection_ligne = (
            depense_a_date * jours_periode_budget / jours_ecoules_budget
            if budget_projection_active and jours_periode_budget else None
        )
        lignes_budget.append({
            "categorie": budget.categorie,
            "prevu": budget.montant_prevu,
            "depense": depense_categorie,
            "reste": budget.montant_prevu - depense_categorie,
            "depassement": max(
                depense_categorie - budget.montant_prevu, Decimal("0")
            ),
            "taux": taux_categorie,
            "taux_affiche": min(taux_categorie, 100),
            "depasse": depense_categorie > budget.montant_prevu,
            "projection": projection_ligne,
            "projection_depasse": (
                projection_ligne is not None
                and projection_ligne > budget.montant_prevu
            ),
        })
    lignes_budget.sort(
        key=lambda ligne: (-ligne["depasse"], -ligne["taux"], ligne["categorie"].casefold())
    )
    budget_taux = (
        int(depenses_budgetees / budget_total * 100)
        if budget_total > 0 else 0
    )
    a_enregistre_transaction = Transaction.objects.filter(
        organization=organisation
    ).exists()
    a_cree_budget = Budget.objects.filter(
        organization=organisation
    ).exists()
    a_configure_solde = (
        organisation.solde_reference is not None
        and organisation.date_solde_reference is not None
    )

    return render(request, "core/dashboard.html", {
        "organisation": organisation,
        "mois_courant": periode_selectionnee,
        "mois_options": mois_options,
        "mois_selectionne": mois_selectionne,
        "annees_options": annees_options,
        "annee_selectionnee": annee_selectionnee,
        "periode_invalide": periode_invalide,
        "recettes": recettes,
        "depenses": depenses,
        "resultat": resultat,
        "objectifs_dashboard": objectifs_dashboard,
        "marge": marge,
        "mois_a_afficher": mois_a_afficher,
        "alertes_actives": AnomalyAlert.objects.filter(
            organization=organisation,
            active=True,
        ).count(),
        "transactions_recentes": Transaction.objects.filter(
            organization=organisation,
            date__gte=debut_periode,
            date__lt=fin_periode,
        ).order_by("-date", "-cree_le")[:5],
        "prochaines_echeances": prochaines_echeances,
        "factures_en_retard": factures_en_retard,
        "nombre_factures_en_retard": nombre_factures_en_retard,
        "total_factures_en_retard": total_factures_en_retard,
        "factures_fournisseurs_en_retard": factures_fournisseurs_en_retard,
        "nombre_factures_fournisseurs_retard": nombre_factures_fournisseurs_retard,
        "total_factures_fournisseurs_retard": total_factures_fournisseurs_retard,
        "date_limite_factures": date_limite_factures,
        "echeances_factures": echeances_factures[:12],
        "nombre_echeances_factures": nombre_echeances_factures,
        "total_clients_a_encaisser": total_clients_a_encaisser,
        "total_fournisseurs_a_regler": total_fournisseurs_a_regler,
        "budgets_du_mois": budgets_du_mois,
        "budget_total": budget_total,
        "depenses_budgetees": depenses_budgetees,
        "budget_restant": budget_total - depenses_budgetees,
        "budget_taux": budget_taux,
        "budget_taux_affiche": min(budget_taux, 100),
        "budget_projection_active": budget_projection_active,
        "projection_depenses_budgetees": projection_depenses_budgetees,
        "lignes_budget": lignes_budget,
        "a_enregistre_transaction": a_enregistre_transaction,
        "a_cree_budget": a_cree_budget,
        "a_configure_solde": a_configure_solde,
        "etapes_demarrage_terminees": int(a_enregistre_transaction) + int(a_cree_budget),
        "afficher_parcours_demarrage": not (
            a_enregistre_transaction and a_cree_budget
        ),
    })

@login_required
@abonnement_requis
def transactions(request):
    organisation = organisation_du_membre(request.user)

    if request.method == "POST":
        if not peut_modifier_les_donnees(request.user):
            return acces_refuse(request)
        form = TransactionForm(request.POST, request.FILES, organization=organisation)

        if form.is_valid():
            operation = form.save(commit=False)
            operation.organization = organisation
            operation.save()
            journaliser_activite(
                organisation,
                request.user,
                "transaction_creee",
                f"A ajouté {operation.get_type_display().lower()} « {operation.description} » de {format_montant(operation.montant)} FCFA.",
            )
            return redirect("transactions")
    else:
        form = TransactionForm(organization=organisation)

    base_transactions = Transaction.objects.filter(organization=organisation)
    filtre_periode_invalide = False
    date_debut = request.GET.get("date_debut", "").strip()
    date_fin = request.GET.get("date_fin", "").strip()
    type_filtre = request.GET.get("type", "").strip()
    mode_paiement_filtre = request.GET.get("mode_paiement", "").strip()
    categorie_filtre = request.GET.get("categorie", "").strip()
    recherche = request.GET.get("q", "").strip()

    if type_filtre in Transaction.Type.values:
        base_transactions = base_transactions.filter(type=type_filtre)
    else:
        type_filtre = ""

    if mode_paiement_filtre in Transaction.ModePaiement.values:
        base_transactions = base_transactions.filter(
            mode_paiement=mode_paiement_filtre
        )
    else:
        mode_paiement_filtre = ""

    categories = list(
        Transaction.objects.filter(organization=organisation)
        .values_list("categorie", flat=True)
        .distinct()
        .order_by("categorie")
    )
    if categorie_filtre not in categories:
        categorie_filtre = ""
    if categorie_filtre:
        base_transactions = base_transactions.filter(categorie=categorie_filtre)

    if date_debut:
        try:
            base_transactions = base_transactions.filter(
                date__gte=date.fromisoformat(date_debut)
            )
        except ValueError:
            filtre_periode_invalide = True
            date_debut = ""
    if date_fin:
        try:
            base_transactions = base_transactions.filter(
                date__lte=date.fromisoformat(date_fin)
            )
        except ValueError:
            filtre_periode_invalide = True
            date_fin = ""
    if date_debut and date_fin and date_debut > date_fin:
        filtre_periode_invalide = True
        date_debut = ""
        date_fin = ""
        base_transactions = Transaction.objects.filter(organization=organisation)
        if type_filtre:
            base_transactions = base_transactions.filter(type=type_filtre)
        if mode_paiement_filtre:
            base_transactions = base_transactions.filter(
                mode_paiement=mode_paiement_filtre
            )
        if categorie_filtre:
            base_transactions = base_transactions.filter(categorie=categorie_filtre)
    if recherche:
        base_transactions = base_transactions.filter(
            Q(description__icontains=recherche)
            | Q(categorie__icontains=recherche)
        )

    totaux_transactions = base_transactions.aggregate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
    )
    total_recettes_filtrees = totaux_transactions["recettes"] or Decimal("0")
    total_depenses_filtrees = totaux_transactions["depenses"] or Decimal("0")
    liste_transactions = base_transactions.order_by("-date", "-cree_le")
    nombre_transactions = liste_transactions.count()
    export_url_params = request.GET.copy()
    export_url_params.pop("page", None)
    export_url_params["export"] = "csv"
    export_url = f"{reverse('transactions')}?{export_url_params.urlencode()}"

    if request.GET.get("export") == "csv":
        reponse = HttpResponse(content_type="text/csv; charset=utf-8")
        reponse["Content-Disposition"] = 'attachment; filename="transactions-finpilot.csv"'
        reponse.write("\ufeff")
        writer = csv.writer(reponse)
        writer.writerow([
            "Date", "Type", "Mode de paiement", "Description", "Catégorie",
            "Montant (FCFA)", "Justificatif URL",
        ])
        for operation in liste_transactions:
            writer.writerow([
                operation.date.strftime("%d/%m/%Y"),
                operation.get_type_display(),
                operation.get_mode_paiement_display(),
                operation.description,
                operation.categorie,
                operation.montant,
                request.build_absolute_uri(
                    reverse("telecharger_justificatif", kwargs={"pk": operation.pk})
                ) if operation.justificatif else "",
            ])
        return reponse

    filtres_page = request.GET.copy()
    filtres_page.pop("page", None)
    filtres_page.pop("export", None)
    page_transactions = Paginator(liste_transactions, 50).get_page(
        request.GET.get("page")
    )

    return render(request, "core/transactions.html", {
        "form": form,
        "transactions": page_transactions,
        "peut_modifier": peut_modifier_les_donnees(request.user),
        "categories": categories,
        "categories_suggerees": categories,
        "date_debut": date_debut,
        "date_fin": date_fin,
        "type_filtre": type_filtre,
        "mode_paiement_filtre": mode_paiement_filtre,
        "modes_paiement": Transaction.ModePaiement.choices,
        "categorie_filtre": categorie_filtre,
        "recherche": recherche,
        "filtre_periode_invalide": filtre_periode_invalide,
        "nombre_transactions": nombre_transactions,
        "filtres_page": filtres_page.urlencode(),
        "total_recettes_filtrees": total_recettes_filtrees,
        "total_depenses_filtrees": total_depenses_filtrees,
        "resultat_filtre": total_recettes_filtrees - total_depenses_filtrees,
        "export_url": export_url,
    })


@login_required
@abonnement_requis
def transactions_recurrentes(request):
    organisation = organisation_du_membre(request.user)
    peut_modifier = peut_modifier_les_donnees(request.user)
    form = RecurringTransactionForm(
        initial={"prochaine_date": timezone.localdate()}
    )
    regle_a_modifier = None

    if request.method == "GET" and request.GET.get("modifier"):
        if not peut_modifier:
            return acces_refuse(request)
        regle_a_modifier = get_object_or_404(
            RecurringTransaction,
            pk=request.GET.get("modifier"),
            organization=organisation,
        )
        form = RecurringTransactionForm(instance=regle_a_modifier)

    if request.method == "POST":
        if not peut_modifier:
            return acces_refuse(request)

        action = request.POST.get("action")
        if action == "creer":
            form = RecurringTransactionForm(request.POST)
            if form.is_valid():
                regle = form.save(commit=False)
                regle.organization = organisation
                regle.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_creee",
                    f"A créé la récurrence « {regle.description} ».",
                )
                return redirect("transactions_recurrentes")

        elif action == "modifier":
            regle_a_modifier = get_object_or_404(
                RecurringTransaction,
                pk=request.POST.get("regle_id"),
                organization=organisation,
            )
            form = RecurringTransactionForm(
                request.POST,
                instance=regle_a_modifier,
            )
            if form.is_valid():
                regle = form.save()
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_modifiee",
                    f"A modifié la règle récurrente « {regle.description} ». Les transactions déjà créées n’ont pas été modifiées.",
                )
                return redirect(
                    f"{reverse('transactions_recurrentes')}?modifie=1"
                )

        elif action == "generer":
            aujourd_hui = timezone.localdate()
            nombre_cree = 0
            regles = RecurringTransaction.objects.filter(
                organization=organisation,
                active=True,
            )
            for regle in regles:
                with db_transaction.atomic():
                    while regle.prochaine_date <= aujourd_hui:
                        echeance = regle.prochaine_date
                        if regle.date_fin and echeance > regle.date_fin:
                            regle.active = False
                            break
                        _, cree = Transaction.objects.get_or_create(
                            recurring_rule=regle,
                            recurrence_date=echeance,
                            defaults={
                                "organization": organisation,
                                "type": regle.type,
                                "description": regle.description,
                                "categorie": regle.categorie,
                                "montant": regle.montant,
                                "date": echeance,
                            },
                        )
                        nombre_cree += int(cree)
                        index_mois = echeance.year * 12 + echeance.month
                        annee, mois_zero = divmod(index_mois, 12)
                        mois = mois_zero + 1
                        jour = min(
                            regle.jour_du_mois,
                            calendar.monthrange(annee, mois)[1],
                        )
                        regle.prochaine_date = date(annee, mois, jour)

                    if regle.date_fin and regle.prochaine_date > regle.date_fin:
                        regle.active = False
                    regle.save(update_fields=["prochaine_date", "active"])

            if nombre_cree:
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrences_generees",
                    f"A généré {nombre_cree} transaction(s) récurrente(s).",
                )
            return redirect(
                f"{reverse('transactions_recurrentes')}?genere={nombre_cree}"
            )

        elif action in {"basculer", "supprimer"}:
            regle = get_object_or_404(
                RecurringTransaction,
                pk=request.POST.get("regle_id"),
                organization=organisation,
            )
            description = regle.description
            if action == "basculer":
                regle.active = not regle.active
                regle.save(update_fields=["active"])
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_modifiee",
                    f"A {'réactivé' if regle.active else 'mis en pause'} la récurrence « {description} ».",
                )
            else:
                regle.delete()
                journaliser_activite(
                    organisation,
                    request.user,
                    "recurrence_supprimee",
                    f"A supprimé la règle récurrente « {description} ». Les transactions déjà créées sont conservées.",
                )
            return redirect("transactions_recurrentes")

    regles = RecurringTransaction.objects.filter(
        organization=organisation,
    )
    return render(request, "core/transactions_recurrentes.html", {
        "form": form,
        "regle_a_modifier": regle_a_modifier,
        "regles": regles,
        "peut_modifier": peut_modifier,
        "nombre_genere": request.GET.get("genere"),
        "regle_modifiee": request.GET.get("modifie") == "1",
        "regles_actives": regles.filter(active=True).exists(),
    })


@login_required
@abonnement_requis
def modifier_transaction(request, pk):
    if not peut_modifier_les_donnees(request.user):
        return acces_refuse(request)
    organisation = organisation_du_membre(request.user)
    operation = get_object_or_404(
        Transaction,
        pk=pk,
        organization=organisation,
    )
    if (InvoicePayment.objects.filter(transaction=operation).exists()
            or SupplierPayment.objects.filter(transaction=operation).exists()
            or BankStatementLine.objects.filter(transaction=operation).exists()):
        return redirect("ventes")
    categories_suggerees = list(
        Transaction.objects.filter(organization=organisation)
        .values_list("categorie", flat=True)
        .distinct()
        .order_by("categorie")
    )

    if request.method == "POST":
        ancien_justificatif = operation.justificatif.name if operation.justificatif else None
        form = TransactionForm(request.POST, request.FILES, instance=operation, organization=organisation)

        if form.is_valid():
            supprimer_justificatif = form.cleaned_data.get(
                "supprimer_justificatif",
                False,
            )
            form.save()
            nouveau_justificatif = operation.justificatif.name if operation.justificatif else None
            if ancien_justificatif and ancien_justificatif != nouveau_justificatif:
                operation.justificatif.storage.delete(ancien_justificatif)
            elif ancien_justificatif and supprimer_justificatif:
                operation.justificatif.delete(save=False)
                operation.save(update_fields=["justificatif"])
            journaliser_activite(
                organisation,
                request.user,
                "transaction_modifiee",
                f"A modifié la transaction « {operation.description} ».",
            )
            return redirect("transactions")
    else:
        form = TransactionForm(instance=operation, organization=organisation)

    return render(request, "core/transaction_edit.html", {
        "form": form,
        "operation": operation,
        "categories_suggerees": categories_suggerees,
    })


@login_required
@abonnement_requis
def supprimer_transaction(request, pk):
    if not peut_modifier_les_donnees(request.user):
        return acces_refuse(request)
    organisation = organisation_du_membre(request.user)
    operation = get_object_or_404(
        Transaction,
        pk=pk,
        organization=organisation,
    )
    if (InvoicePayment.objects.filter(transaction=operation).exists()
            or SupplierPayment.objects.filter(transaction=operation).exists()
            or BankStatementLine.objects.filter(transaction=operation).exists()):
        return redirect("ventes")

    if request.method == "POST":
        description = operation.description
        montant = operation.montant
        justificatif = operation.justificatif
        operation.delete()
        if justificatif:
            justificatif.delete(save=False)
        journaliser_activite(
            organisation,
            request.user,
            "transaction_supprimee",
            f"A supprimé la transaction « {description} » de {format_montant(montant)} FCFA.",
        )
        return redirect("transactions")

    return render(request, "core/transaction_delete.html", {
        "operation": operation,
    })


@login_required
@abonnement_requis
def telecharger_justificatif(request, pk):
    organisation = organisation_du_membre(request.user)
    operation = get_object_or_404(
        Transaction,
        pk=pk,
        organization=organisation,
    )
    if not operation.justificatif:
        return HttpResponse(status=404)
    try:
        fichier = operation.justificatif.open("rb")
    except OSError:
        return HttpResponse(status=404)
    return FileResponse(
        fichier,
        as_attachment=True,
        filename=Path(operation.justificatif.name).name,
    )
def actualiser_alertes_budget(organisation):
    codes_regles_budget = ("DEPASSEMENT_BUDGET", "BUDGET_PROCHE_PLAFOND")

    AnomalyAlert.objects.filter(
        rule_code__in=codes_regles_budget,
        organization=organisation,
    ).update(active=False)

    for budget in Budget.objects.filter(organization=organisation):
        debut = budget.periode_debut

        if debut.month == 12:
            fin = date(debut.year + 1, 1, 1)
        else:
            fin = date(debut.year, debut.month + 1, 1)

        operations = Transaction.objects.filter(
            organization=organisation,
            type=Transaction.Type.DEPENSE,
            categorie__iexact=budget.categorie,
            date__gte=debut,
            date__lt=fin,
        )

        total_depense = (
            operations.aggregate(total=Sum("montant"))["total"]
            or Decimal("0")
        )

        if total_depense > budget.montant_prevu:
            code_regle = "DEPASSEMENT_BUDGET"
            titre = "Dépassement budgétaire"
            niveau_risque = (
                AnomalyAlert.Risk.ELEVE
                if total_depense >= budget.montant_prevu * Decimal("1.5")
                else AnomalyAlert.Risk.MOYEN
            )
            explication = (
                f"Les dépenses atteignent {format_montant(total_depense)} FCFA "
                f"pour un budget de {format_montant(budget.montant_prevu)} FCFA "
                "sur cette catégorie et ce mois."
            )
            recommandation = (
                "Examiner les opérations et décider si le budget "
                "doit être révisé ou si les dépenses doivent être limitées."
            )
        elif (
            budget.periode_debut.year == timezone.localdate().year
            and budget.periode_debut.month == timezone.localdate().month
            and total_depense >= budget.montant_prevu * Decimal("0.8")
        ):
            code_regle = "BUDGET_PROCHE_PLAFOND"
            if total_depense >= budget.montant_prevu:
                titre = "Budget atteint"
                niveau_risque = AnomalyAlert.Risk.MOYEN
                explication = (
                    f"Les dépenses ont atteint {format_montant(total_depense)} FCFA, soit 100 % "
                    f"du budget de {format_montant(budget.montant_prevu)} FCFA pour ce mois."
                )
                recommandation = (
                    "Éviter de nouvelles dépenses dans cette catégorie ou "
                    "réviser le budget si une dépense supplémentaire est prévue."
                )
            else:
                titre = "Budget bientôt atteint"
                niveau_risque = AnomalyAlert.Risk.FAIBLE
                explication = (
                    f"Les dépenses ont atteint {format_montant(total_depense)} FCFA, soit au moins "
                    f"80 % du budget de {format_montant(budget.montant_prevu)} FCFA pour ce mois."
                )
                recommandation = (
                    "Surveiller les prochaines dépenses de cette catégorie afin "
                    "d’éviter un dépassement en fin de mois."
                )
        else:
            continue

        empreinte = hashlib.sha256(
            f"{code_regle}:{budget.id}:{debut.isoformat()}".encode("utf-8")
        ).hexdigest()

        alerte, _ = AnomalyAlert.objects.update_or_create(
            fingerprint=empreinte,
            defaults={
                "organization": organisation,
                "rule_code": code_regle,
                "title": titre,
                "operation_date": debut,
                "transaction_type": Transaction.Type.DEPENSE,
                "description": budget.categorie,
                "amount": total_depense,
                "occurrences": operations.count(),
                "explanation": explication,
                "recommendation": recommandation,
                "risk": niveau_risque,
                "active": True,
            },
        )
        alerte.transactions.set(operations)


def actualiser_alertes_echeances(organisation):
    codes_echeances = (
        "FACTURE_CLIENT_RETARD",
        "FACTURE_CLIENT_ECHEANCE",
        "FACTURE_FOURNISSEUR_RETARD",
        "FACTURE_FOURNISSEUR_ECHEANCE",
    )
    AnomalyAlert.objects.filter(
        organization=organisation,
        rule_code__in=codes_echeances,
    ).update(active=False)

    aujourd_hui = timezone.localdate()
    limite = aujourd_hui + timedelta(days=7)
    factures_clients = Invoice.objects.filter(
        organization=organisation,
        due_at__lte=limite,
    ).annotate(
        encaisse=Sum("payments__amount"),
    ).filter(
        Q(encaisse__isnull=True) | Q(encaisse__lt=F("amount"))
    ).select_related("customer")

    factures_fournisseurs = SupplierBill.objects.filter(
        organization=organisation,
        due_at__lte=limite,
    ).annotate(
        regle=Sum("payments__amount"),
    ).filter(
        Q(regle__isnull=True) | Q(regle__lt=F("amount"))
    ).select_related("supplier")

    for facture, total, code_retard, code_echeance, type_operation, nom in [
        *[(facture, facture.encaisse, "FACTURE_CLIENT_RETARD", "FACTURE_CLIENT_ECHEANCE", Transaction.Type.RECETTE, facture.customer.name) for facture in factures_clients],
        *[(facture, facture.regle, "FACTURE_FOURNISSEUR_RETARD", "FACTURE_FOURNISSEUR_ECHEANCE", Transaction.Type.DEPENSE, facture.supplier.name) for facture in factures_fournisseurs],
    ]:
        reste = facture.amount - (total or Decimal("0"))
        if reste <= 0:
            continue
        en_retard = facture.due_at < aujourd_hui
        code = code_retard if en_retard else code_echeance
        jours = (aujourd_hui - facture.due_at).days if en_retard else (facture.due_at - aujourd_hui).days
        if en_retard:
            titre = "Facture client en retard" if type_operation == Transaction.Type.RECETTE else "Facture fournisseur en retard"
            recommandation = (
                "Relancer le client, confirmer la date de paiement et enregistrer chaque encaissement dans Clients et factures."
                if type_operation == Transaction.Type.RECETTE
                else "Vérifier le règlement avec le fournisseur et prévoir la sortie de trésorerie dans Fournisseurs."
            )
            risque = AnomalyAlert.Risk.ELEVE if jours >= 30 else AnomalyAlert.Risk.MOYEN
            explication = f"La facture {facture.number} de {nom} est échue depuis {jours} jour(s). Le solde restant est de {format_montant(reste)} FCFA."
        else:
            titre = "Échéance client dans 7 jours" if type_operation == Transaction.Type.RECETTE else "Facture fournisseur à régler sous 7 jours"
            recommandation = (
                "Confirmer l’encaissement attendu avec le client et suivre le paiement à la date prévue."
                if type_operation == Transaction.Type.RECETTE
                else "Vérifier que le solde disponible permettra le règlement à l’échéance."
            )
            risque = AnomalyAlert.Risk.FAIBLE
            explication = f"La facture {facture.number} de {nom} arrive à échéance le {facture.due_at:%d/%m/%Y}. Le solde restant est de {format_montant(reste)} FCFA."

        empreinte = hashlib.sha256(f"{code}:{facture.pk}".encode("utf-8")).hexdigest()
        AnomalyAlert.objects.update_or_create(
            fingerprint=empreinte,
            defaults={
                "organization": organisation,
                "rule_code": code,
                "title": titre,
                "operation_date": facture.due_at,
                "transaction_type": type_operation,
                "description": f"{facture.number} — {nom}",
                "amount": reste,
                "occurrences": 1,
                "explanation": explication,
                "recommendation": recommandation,
                "risk": risque,
                "active": True,
            },
        )


@login_required
@abonnement_requis
def audit_ai(request):
    organisation = organisation_du_membre(request.user)
    codes_regles = (
        "DOUBLON_TRANSACTION",
        "DEPENSE_INHABITUELLE",
        "DEPASSEMENT_BUDGET",
        "BUDGET_PROCHE_PLAFOND",
        "FACTURE_CLIENT_RETARD",
        "FACTURE_CLIENT_ECHEANCE",
        "FACTURE_FOURNISSEUR_RETARD",
        "FACTURE_FOURNISSEUR_ECHEANCE",
    )

    if request.method == "POST":
        if not peut_modifier_les_donnees(request.user):
            return acces_refuse(request)
        alerte = get_object_or_404(
            AnomalyAlert,
            pk=request.POST.get("alert_id"),
            rule_code__in=codes_regles,
            active=True,
            organization=organisation,
        )
        nouveau_statut = request.POST.get("status")

        if nouveau_statut in AnomalyAlert.Status.values:
            alerte.status = nouveau_statut
            alerte.save(update_fields=["status", "updated_at"])

        return redirect("audit_ai")

    AnomalyAlert.objects.filter(
        rule_code__in=codes_regles,
        organization=organisation,
    ).update(active=False),

    # Contrôle 1 : transactions potentiellement en double
    groupes = defaultdict(list)

    for operation in Transaction.objects.filter(
        organization=organisation,
    ).order_by("date", "id"):
        description_normalisee = " ".join(
            operation.description.casefold().split()
        )
        cle = (
            organisation.id,
            operation.date.isoformat(),
            operation.type,
            str(operation.montant),
            description_normalisee,
        )
        groupes[cle].append(operation)

    for cle, operations_similaires in groupes.items():
        if len(operations_similaires) < 2:
            continue

        premiere = operations_similaires[0]
        empreinte = hashlib.sha256(
            json.dumps(cle, ensure_ascii=False).encode("utf-8")
        ).hexdigest()

        alerte, _ = AnomalyAlert.objects.update_or_create(
            fingerprint=empreinte,
            defaults={
                "organization": organisation,
                "rule_code": "DOUBLON_TRANSACTION",
                "title": "Doublon potentiel",
                "operation_date": premiere.date,
                "transaction_type": premiere.type,
                "description": premiere.description,
                "amount": premiere.montant,
                "occurrences": len(operations_similaires),
                "explanation": (
                    "Même date, type, montant et description normalisée."
                ),
                "recommendation": (
                    "Comparer les pièces justificatives avant de conclure."
                ),
                "risk": AnomalyAlert.Risk.MOYEN,
                "active": True,
            },
        )
        alerte.transactions.set(operations_similaires)

    # Calcul de la médiane des montants d'une liste
    def calculer_mediane(montants):
        montants_tries = sorted(montants)
        milieu = len(montants_tries) // 2

        if len(montants_tries) % 2 == 1:
            return montants_tries[milieu]

        return (
            montants_tries[milieu - 1] + montants_tries[milieu]
        ) / Decimal("2")

    # Contrôle 2 : dépense inhabituelle pour sa catégorie
    depenses_par_categorie = defaultdict(list)

    depenses = Transaction.objects.filter(
        organization=organisation,
        type=Transaction.Type.DEPENSE
    ).order_by("date", "id")

    for depense in depenses:
        categorie_normalisee = " ".join(
            depense.categorie.casefold().split()
        )
        depenses_par_categorie[categorie_normalisee].append(depense)

    for categorie, depenses_similaires in depenses_par_categorie.items():
        if len(depenses_similaires) < 3:
            continue

        montant_typique = calculer_mediane([
            depense.montant for depense in depenses_similaires
        ])

        if montant_typique <= 0:
            continue

        for depense in depenses_similaires:
            if depense.montant <= montant_typique * Decimal("3"):
                continue

            empreinte = hashlib.sha256(
                f"DEPENSE_INHABITUELLE:{depense.id}".encode("utf-8")
            ).hexdigest()

            risque = (
                AnomalyAlert.Risk.ELEVE
                if depense.montant >= montant_typique * Decimal("5")
                else AnomalyAlert.Risk.MOYEN
            )

            alerte, _ = AnomalyAlert.objects.update_or_create(
                fingerprint=empreinte,
                defaults={
                    "organization": organisation,
                    "rule_code": "DEPENSE_INHABITUELLE",
                    "title": "Dépense inhabituellement élevée",
                    "operation_date": depense.date,
                    "transaction_type": depense.type,
                    "description": depense.description,
                    "amount": depense.montant,
                    "occurrences": 1,
                    "explanation": (
                        f"Cette dépense dépasse trois fois le montant "
                        f"médian de la catégorie « {categorie} »."
                    ),
                    "recommendation": (
                        "Vérifier la pièce justificative et le budget "
                        "autorisé, s’il existe."
                    ),
                    "risk": risque,
                    "active": True,
                },
            )
            alerte.transactions.set([depense])
    actualiser_alertes_budget(organisation)
    actualiser_alertes_echeances(organisation)
    alertes = AnomalyAlert.objects.filter(
        rule_code__in=codes_regles,
        active=True,
        organization=organisation,
    ).order_by("-operation_date", "-created_at")
    alertes = list(alertes)
    for alerte in alertes:
        if alerte.rule_code.startswith("FACTURE_CLIENT_"):
            alerte.action_url = reverse("ventes")
            alerte.action_label = "Ouvrir les factures clients →"
        elif alerte.rule_code.startswith("FACTURE_FOURNISSEUR_"):
            alerte.action_url = reverse("fournisseurs")
            alerte.action_label = "Ouvrir les factures fournisseurs →"

    return render(request, "core/audit_ai.html", {
        "alertes": alertes,
        "nombre_alertes": len(alertes),
        "peut_modifier": peut_modifier_les_donnees(request.user),
    })
@login_required
@abonnement_requis
def budgets(request):
    organisation = organisation_du_membre(request.user)
    aujourd_hui = timezone.localdate()
    debut_mois_courant = date(aujourd_hui.year, aujourd_hui.month, 1)
    index_mois_precedent = aujourd_hui.year * 12 + aujourd_hui.month - 2
    annee_precedente, mois_precedent_zero = divmod(index_mois_precedent, 12)
    debut_mois_precedent = date(annee_precedente, mois_precedent_zero + 1, 1)

    if request.method == "POST":
        if not peut_modifier_les_donnees(request.user):
            return acces_refuse(request)
        if request.POST.get("action") == "copier_mois_precedent":
            budgets_precedents = Budget.objects.filter(
                organization=organisation,
                periode_debut=debut_mois_precedent,
            )
            categories_courantes = {
                categorie.casefold()
                for categorie in Budget.objects.filter(
                    organization=organisation,
                    periode_debut=debut_mois_courant,
                ).values_list("categorie", flat=True)
            }
            nombres_copies = 0
            nombres_deja_presents = 0
            for budget_precedent in budgets_precedents:
                if budget_precedent.categorie.casefold() in categories_courantes:
                    nombres_deja_presents += 1
                    continue
                Budget.objects.create(
                    organization=organisation,
                    categorie=budget_precedent.categorie,
                    periode_debut=debut_mois_courant,
                    montant_prevu=budget_precedent.montant_prevu,
                )
                categories_courantes.add(budget_precedent.categorie.casefold())
                nombres_copies += 1
            if nombres_copies:
                journaliser_activite(
                    organisation,
                    request.user,
                    "budgets_copies",
                    f"A copié {nombres_copies} budget(s) du mois précédent vers {debut_mois_courant:%m/%Y}.",
                )
            return redirect(
                f"{reverse('budgets')}?copie={nombres_copies}&deja_presents={nombres_deja_presents}"
            )
        form = BudgetForm(request.POST, organization=organisation)

        if form.is_valid():
            budget = form.save(commit=False)
            budget.organization = organisation
            budget.save()
            journaliser_activite(
                organisation,
                request.user,
                "budget_cree",
                f"A créé le budget « {budget.categorie} » de {format_montant(budget.montant_prevu)} FCFA pour {budget.periode_debut:%m/%Y}.",
            )
            return redirect("budgets")
    else:
        form = BudgetForm(organization=organisation)

    actualiser_alertes_budget(organisation)

    liste_budgets = Budget.objects.filter(
        organization=organisation,
    )

    for budget in liste_budgets:
        debut = budget.periode_debut

        if debut.month == 12:
            fin = date(debut.year + 1, 1, 1)
        else:
            fin = date(debut.year, debut.month + 1, 1)

        depenses = Transaction.objects.filter(
            organization=organisation,
            type=Transaction.Type.DEPENSE,
            categorie__iexact=budget.categorie,
            date__gte=debut,
            date__lt=fin,
        )

        budget.depense_reelle = (
            depenses.aggregate(total=Sum("montant"))["total"]
            or Decimal("0")
        )
        budget.reste = budget.montant_prevu - budget.depense_reelle
        budget.est_depasse = budget.depense_reelle > budget.montant_prevu

    return render(request, "core/budgets.html", {
        "form": form,
        "budgets": liste_budgets,
        "peut_modifier": peut_modifier_les_donnees(request.user),
        "budgets_precedents_count": Budget.objects.filter(
            organization=organisation,
            periode_debut=debut_mois_precedent,
        ).count(),
        "mois_precedent_budget": debut_mois_precedent,
        "mois_courant_budget": debut_mois_courant,
        "nombre_budgets_copies": request.GET.get("copie"),
        "nombre_budgets_deja_presents": request.GET.get("deja_presents"),
    })


@login_required
@abonnement_requis
def modifier_budget(request, pk):
    if not peut_modifier_les_donnees(request.user):
        return acces_refuse(request)
    organisation = organisation_du_membre(request.user)
    budget = get_object_or_404(Budget, pk=pk, organization=organisation)

    if request.method == "POST":
        form = BudgetForm(request.POST, instance=budget, organization=organisation)
        if form.is_valid():
            form.save()
            journaliser_activite(
                organisation,
                request.user,
                "budget_modifie",
                f"A modifié le budget « {budget.categorie} » pour {budget.periode_debut:%m/%Y}.",
            )
            return redirect("budgets")
    else:
        form = BudgetForm(instance=budget, organization=organisation)

    return render(request, "core/budget_edit.html", {
        "form": form,
        "budget": budget,
    })


@login_required
@abonnement_requis
def supprimer_budget(request, pk):
    if not peut_modifier_les_donnees(request.user):
        return acces_refuse(request)
    organisation = organisation_du_membre(request.user)
    budget = get_object_or_404(Budget, pk=pk, organization=organisation)

    if request.method == "POST":
        categorie = budget.categorie
        periode = budget.periode_debut
        budget.delete()
        journaliser_activite(
            organisation,
            request.user,
            "budget_supprime",
            f"A supprimé le budget « {categorie} » de {periode:%m/%Y}.",
        )
        actualiser_alertes_budget(organisation)
        return redirect("budgets")

    return render(request, "core/budget_delete.html", {"budget": budget})


@login_required
@abonnement_requis
def rapports(request):
    organisation = organisation_du_membre(request.user)
    membership = get_object_or_404(
        Membership, user=request.user, organization=organisation,
    )
    aujourd_hui = timezone.localdate()
    donnees_periode = request.POST if request.method == "POST" else request.GET
    try:
        annee = int(donnees_periode.get("year", aujourd_hui.year))
        mois_numero = int(donnees_periode.get("month", aujourd_hui.month))
        debut = date(annee, mois_numero, 1)
    except (TypeError, ValueError):
        annee, mois_numero = aujourd_hui.year, aujourd_hui.month
        debut = date(annee, mois_numero, 1)
        periode_invalide = True
    else:
        periode_invalide = False

    fin = (
        date(annee + 1, 1, 1)
        if mois_numero == 12
        else date(annee, mois_numero + 1, 1)
    )
    objectif_existant = FinancialObjective.objects.filter(
        organization=organisation, period_start=debut,
    ).first()
    objectif_form = FinancialObjectiveForm(instance=objectif_existant)
    if request.method == "POST":
        if request.POST.get("action") != "objectifs":
            return HttpResponseForbidden("Action inconnue.")
        if membership.role not in (
            Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.TREASURER,
        ):
            return acces_refuse(request)
        objectif_form = FinancialObjectiveForm(
            request.POST, instance=objectif_existant,
        )
        if objectif_form.is_valid():
            objectifs = objectif_form.save(commit=False)
            montants_objectifs = (
                objectifs.revenue_target,
                objectifs.expense_limit,
                objectifs.net_result_target,
            )
            if any(montant is not None for montant in montants_objectifs):
                objectifs.organization = organisation
                objectifs.period_start = debut
                objectifs.updated_by = request.user
                objectifs.save()
            elif objectif_existant:
                objectif_existant.delete()
            return redirect(
                f"{reverse('rapports')}?{urlencode({'month': mois_numero, 'year': annee, 'objectifs_enregistres': 1})}"
            )

    transactions_periode = Transaction.objects.filter(
        organization=organisation,
        date__gte=debut,
        date__lt=fin,
    )
    totaux = transactions_periode.aggregate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
    )
    recettes = totaux["recettes"] or Decimal("0")
    depenses = totaux["depenses"] or Decimal("0")
    resultat = recettes - depenses
    objectifs_comparaisons = []
    if objectif_existant:
        donnees_objectifs = (
            ("Recettes", objectif_existant.revenue_target, recettes, "atteindre"),
            ("Plafond de dépenses", objectif_existant.expense_limit, depenses, "limiter"),
            ("Résultat net", objectif_existant.net_result_target, resultat, "atteindre"),
        )
        for libelle, cible, reel, type_objectif in donnees_objectifs:
            if cible is None:
                continue
            objectifs_comparaisons.append({
                "libelle": libelle,
                "cible": cible,
                "reel": reel,
                "type": type_objectif,
                **suivre_rythme_objectif(
                    debut, fin, aujourd_hui, cible, reel,
                    est_plafond=type_objectif == "limiter",
                ),
            })
    dernier_jour_precedent = debut - timedelta(days=1)
    debut_precedent = date(
        dernier_jour_precedent.year,
        dernier_jour_precedent.month,
        1,
    )
    totaux_precedents = Transaction.objects.filter(
        organization=organisation,
        date__gte=debut_precedent,
        date__lt=debut,
    ).aggregate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
    )
    recettes_precedentes = totaux_precedents["recettes"] or Decimal("0")
    depenses_precedentes = totaux_precedents["depenses"] or Decimal("0")
    resultat_precedent = recettes_precedentes - depenses_precedentes
    categories = list(
        transactions_periode.values("type", "categorie")
        .annotate(total=Sum("montant"))
        .order_by("type", "categorie")
    )
    libelles_modes_paiement = dict(Transaction.ModePaiement.choices)
    repartition_modes = [
        {
            **ligne,
            "mode_libelle": libelles_modes_paiement.get(
                ligne["mode_paiement"], ligne["mode_paiement"]
            ),
            "type_libelle": (
                "Recette"
                if ligne["type"] == Transaction.Type.RECETTE
                else "Dépense"
            ),
        }
        for ligne in transactions_periode.values("type", "mode_paiement")
        .annotate(total=Sum("montant"), nombre=Count("id"))
        .order_by("mode_paiement", "type")
    ]
    depenses_reelles = {}
    for ligne in transactions_periode.filter(
        type=Transaction.Type.DEPENSE,
    ).values("categorie").annotate(total=Sum("montant")):
        cle_categorie = ligne["categorie"].casefold()
        if cle_categorie not in depenses_reelles:
            depenses_reelles[cle_categorie] = {
                "categorie": ligne["categorie"],
                "total": Decimal("0"),
            }
        depenses_reelles[cle_categorie]["total"] += (
            ligne["total"] or Decimal("0")
        )
    suivi_budget = []
    categories_budgetees = set()
    for budget in Budget.objects.filter(
        organization=organisation,
        periode_debut=debut,
    ):
        cle_categorie = budget.categorie.casefold()
        categories_budgetees.add(cle_categorie)
        reel = depenses_reelles.get(
            cle_categorie,
            {"total": Decimal("0")},
        )["total"]
        taux = int(reel / budget.montant_prevu * 100) if budget.montant_prevu else 0
        suivi_budget.append({
            "categorie": budget.categorie,
            "prevu": budget.montant_prevu,
            "reel": reel,
            "reste": budget.montant_prevu - reel,
            "depassement": max(reel - budget.montant_prevu, Decimal("0")),
            "taux_brut": taux,
            "taux": min(taux, 100),
            "depasse": reel > budget.montant_prevu,
            "sans_budget": False,
        })
    for categorie, donnees in depenses_reelles.items():
        if categorie not in categories_budgetees:
            suivi_budget.append({
                "categorie": donnees["categorie"],
                "prevu": None,
                "reel": donnees["total"],
                "reste": None,
                "depassement": None,
                "taux_brut": None,
                "taux": 0,
                "depasse": False,
                "sans_budget": True,
            })
    suivi_budget.sort(key=lambda ligne: ligne["categorie"].casefold())

    depenses_sans_justificatif = list(
        transactions_periode.filter(type=Transaction.Type.DEPENSE)
        .filter(Q(justificatif="") | Q(justificatif__isnull=True))
        .order_by("date", "id")
    )
    factures_clients_ouvertes = []
    for facture in Invoice.objects.filter(
        organization=organisation, issued_at__lt=fin,
    ).select_related("customer").prefetch_related("payments"):
        encaisse_a_cloture = sum(
            (paiement.amount for paiement in facture.payments.all() if paiement.paid_at < fin),
            Decimal("0"),
        )
        reste = max(facture.amount - encaisse_a_cloture, Decimal("0"))
        if reste > 0:
            factures_clients_ouvertes.append({
                "number": facture.number,
                "party": facture.customer.name,
                "due_at": facture.due_at,
                "amount": facture.amount,
                "paid": encaisse_a_cloture,
                "remaining": reste,
                "late": facture.due_at < fin,
            })
    factures_fournisseurs_ouvertes = []
    factures_fournisseurs_sans_justificatif = []
    for facture in SupplierBill.objects.filter(
        organization=organisation, issued_at__lt=fin,
    ).select_related("supplier").prefetch_related("payments"):
        if not facture.justificatif:
            factures_fournisseurs_sans_justificatif.append(facture)
        paye_a_cloture = sum(
            (paiement.amount for paiement in facture.payments.all() if paiement.paid_at < fin),
            Decimal("0"),
        )
        reste = max(facture.amount - paye_a_cloture, Decimal("0"))
        if reste > 0:
            factures_fournisseurs_ouvertes.append({
                "number": facture.number,
                "party": facture.supplier.name,
                "due_at": facture.due_at,
                "amount": facture.amount,
                "paid": paye_a_cloture,
                "remaining": reste,
                "late": facture.due_at < fin,
            })
    alertes_a_verifier = list(
        AnomalyAlert.objects.filter(
            organization=organisation,
            operation_date__gte=debut,
            operation_date__lt=fin,
            status__in=(AnomalyAlert.Status.A_VERIFIER, AnomalyAlert.Status.EN_COURS),
        ).order_by("-risk", "operation_date")
    )
    solde_clients_a_cloture = sum(
        (facture["remaining"] for facture in factures_clients_ouvertes), Decimal("0")
    )
    solde_fournisseurs_a_cloture = sum(
        (facture["remaining"] for facture in factures_fournisseurs_ouvertes), Decimal("0")
    )
    date_cloture = fin - timedelta(days=1)
    mois_francais = [
        "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
        "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
    ]
    indicateurs_comparaison = [
        ("Recettes", recettes, recettes_precedentes, True),
        ("Dépenses", depenses, depenses_precedentes, False),
        ("Résultat net", resultat, resultat_precedent, True),
    ]
    comparaisons = []
    for libelle, actuel, precedent, hausse_favorable in indicateurs_comparaison:
        ecart = actuel - precedent
        pourcentage = (
            ecart / abs(precedent) * 100
            if precedent != 0
            else None
        )
        if ecart == 0:
            tendance = "stable"
        elif (ecart > 0) == hausse_favorable:
            tendance = "favorable"
        else:
            tendance = "defavorable"
        comparaisons.append({
            "libelle": libelle,
            "actuel": actuel,
            "precedent": precedent,
            "ecart": ecart,
            "pourcentage": pourcentage,
            "nouveau": precedent == 0 and actuel != 0,
            "tendance": tendance,
        })
    mois_precedent_libelle = (
        f"{mois_francais[debut_precedent.month - 1]} {debut_precedent.year}"
    )

    if request.GET.get("export") == "csv":
        reponse = HttpResponse(content_type="text/csv; charset=utf-8")
        reponse["Content-Disposition"] = (
            f'attachment; filename="rapport-financier-{annee}-{mois_numero:02}.csv"'
        )
        reponse.write("\ufeff")
        writer = csv.writer(reponse)
        writer.writerow(["Rapport financier", f"{mois_francais[mois_numero - 1]} {annee}"])
        writer.writerow(["Recettes", recettes])
        writer.writerow(["Dépenses", depenses])
        writer.writerow(["Résultat net", resultat])
        writer.writerow([])
        writer.writerow(["Objectifs mensuels"])
        writer.writerow([
            "Indicateur", "Cible (FCFA)", "Réel (FCFA)", "Avancement (%)",
            "État", "Reste (FCFA)", "Repère par jour (FCFA)",
            "Projection à rythme constant (FCFA)",
        ])
        for ligne in objectifs_comparaisons:
            writer.writerow([
                ligne["libelle"], ligne["cible"], ligne["reel"], ligne["taux"],
                ligne["etat"], ligne["restant"], ligne["par_jour"],
                ligne["projection"] if ligne["en_cours"] else "",
            ])
        writer.writerow([])
        writer.writerow(["Comparaison", mois_precedent_libelle])
        writer.writerow([
            "Indicateur", "Mois sélectionné (FCFA)",
            "Mois précédent (FCFA)", "Écart (FCFA)", "Évolution (%)",
        ])
        for ligne in comparaisons:
            writer.writerow([
                ligne["libelle"],
                ligne["actuel"],
                ligne["precedent"],
                ligne["ecart"],
                ligne["pourcentage"] if ligne["pourcentage"] is not None else "Base précédente nulle",
            ])
        writer.writerow([])
        writer.writerow(["Type", "Catégorie", "Montant (FCFA)"])
        libelles_types = {
            Transaction.Type.RECETTE: "Recette",
            Transaction.Type.DEPENSE: "Dépense",
        }
        for ligne in categories:
            writer.writerow([
                libelles_types.get(ligne["type"], ligne["type"]),
                ligne["categorie"],
                ligne["total"],
            ])
        writer.writerow([])
        writer.writerow(["Répartition par mode de paiement"])
        writer.writerow(["Type", "Mode de paiement", "Nombre d’opérations", "Montant (FCFA)"])
        for ligne in repartition_modes:
            writer.writerow([
                ligne["type_libelle"], ligne["mode_libelle"],
                ligne["nombre"], ligne["total"],
            ])
        writer.writerow([])
        writer.writerow(["Suivi des budgets"])
        writer.writerow([
            "Catégorie", "Budget prévu (FCFA)",
            "Dépense réelle (FCFA)", "Reste / dépassement (FCFA)",
        ])
        for ligne in suivi_budget:
            writer.writerow([
                ligne["categorie"],
                ligne["prevu"] if ligne["prevu"] is not None else "Non budgété",
                ligne["reel"],
                ligne["reste"] if ligne["reste"] is not None else "",
            ])
        writer.writerow([])
        writer.writerow(["Clôture mensuelle", f"Au {date_cloture:%d/%m/%Y}"])
        writer.writerow(["Créances clients ouvertes à la clôture (FCFA)", solde_clients_a_cloture])
        writer.writerow(["Dettes fournisseurs ouvertes à la clôture (FCFA)", solde_fournisseurs_a_cloture])
        writer.writerow(["Dépenses sans justificatif", len(depenses_sans_justificatif)])
        writer.writerow(["Factures fournisseurs sans justificatif", len(factures_fournisseurs_sans_justificatif)])
        writer.writerow(["Alertes SmartAudit à vérifier", len(alertes_a_verifier)])
        writer.writerow([])
        writer.writerow(["Créances clients ouvertes", "Client", "Facture", "Échéance", "Reste (FCFA)", "En retard à la clôture"])
        for facture in factures_clients_ouvertes:
            writer.writerow(["Client", facture["party"], facture["number"], facture["due_at"], facture["remaining"], "Oui" if facture["late"] else "Non"])
        writer.writerow([])
        writer.writerow(["Dettes fournisseurs ouvertes", "Fournisseur", "Facture", "Échéance", "Reste (FCFA)", "En retard à la clôture"])
        for facture in factures_fournisseurs_ouvertes:
            writer.writerow(["Fournisseur", facture["party"], facture["number"], facture["due_at"], facture["remaining"], "Oui" if facture["late"] else "Non"])
        writer.writerow([])
        writer.writerow(["Dépenses sans justificatif", "Date", "Description", "Catégorie", "Montant (FCFA)"])
        for operation in depenses_sans_justificatif:
            writer.writerow(["Dépense", operation.date, operation.description, operation.categorie, operation.montant])
        writer.writerow([])
        writer.writerow(["Factures fournisseurs sans justificatif", "Fournisseur", "Facture", "Date", "Montant (FCFA)"])
        for facture in factures_fournisseurs_sans_justificatif:
            writer.writerow(["Facture fournisseur", facture.supplier.name, facture.number, facture.issued_at, facture.amount])
        writer.writerow([])
        writer.writerow(["Alertes SmartAudit à vérifier", "Date", "Alerte", "Description", "Montant (FCFA)", "Statut"])
        for alerte in alertes_a_verifier:
            writer.writerow(["Alerte", alerte.operation_date, alerte.title, alerte.description, alerte.amount, alerte.get_status_display()])
        return reponse

    return render(request, "core/rapports.html", {
        "organisation": organisation,
        "annee": annee,
        "mois_numero": mois_numero,
        "mois_libelle": mois_francais[mois_numero - 1],
        "mois_options": enumerate(mois_francais, start=1),
        "recettes": recettes,
        "depenses": depenses,
        "resultat": resultat,
        "comparaisons": comparaisons,
        "mois_precedent_libelle": mois_precedent_libelle,
        "categories": categories,
        "repartition_modes": repartition_modes,
        "suivi_budget": suivi_budget,
        "date_cloture": date_cloture,
        "solde_clients_a_cloture": solde_clients_a_cloture,
        "solde_fournisseurs_a_cloture": solde_fournisseurs_a_cloture,
        "factures_clients_ouvertes": factures_clients_ouvertes,
        "factures_fournisseurs_ouvertes": factures_fournisseurs_ouvertes,
        "depenses_sans_justificatif": depenses_sans_justificatif,
        "factures_fournisseurs_sans_justificatif": factures_fournisseurs_sans_justificatif,
        "alertes_a_verifier": alertes_a_verifier,
        "transactions_count": transactions_periode.count(),
        "objectif_form": objectif_form,
        "objectifs_comparaisons": objectifs_comparaisons,
        "objectifs_enregistres": request.GET.get("objectifs_enregistres") == "1",
        "peut_modifier_objectifs": membership.role in (
            Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.TREASURER,
        ),
        "periode_invalide": periode_invalide,
        "annees": range(aujourd_hui.year - 5, aujourd_hui.year + 2),
    })


@login_required
@abonnement_requis
def rentabilite(request):
    organisation = organisation_du_membre(request.user)
    aujourd_hui = timezone.localdate()
    noms_mois = [
        "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
        "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
    ]
    try:
        mois = int(request.GET.get("month", aujourd_hui.month))
        annee = int(request.GET.get("year", aujourd_hui.year))
        if mois < 1 or mois > 12 or annee < 2000 or annee > aujourd_hui.year + 5:
            raise ValueError
        periode_invalide = False
    except (TypeError, ValueError):
        mois, annee = aujourd_hui.month, aujourd_hui.year
        periode_invalide = True

    debut = date(annee, mois, 1)
    fin = date(annee + 1, 1, 1) if mois == 12 else date(annee, mois + 1, 1)
    transactions_periode = Transaction.objects.filter(
        organization=organisation, date__gte=debut, date__lt=fin
    )
    totaux = transactions_periode.aggregate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
        recettes_attribuees=Sum(
            "montant", filter=Q(type=Transaction.Type.RECETTE, customer__isnull=False)
        ),
        depenses_attribuees=Sum(
            "montant", filter=Q(type=Transaction.Type.DEPENSE, customer__isnull=False)
        ),
    )
    recettes = totaux["recettes"] or Decimal("0")
    depenses = totaux["depenses"] or Decimal("0")
    resultat = recettes - depenses
    marge = resultat / recettes * 100 if recettes > 0 else Decimal("0")
    recettes_attribuees = totaux["recettes_attribuees"] or Decimal("0")
    depenses_attribuees = totaux["depenses_attribuees"] or Decimal("0")
    charges_non_attribuees = depenses - depenses_attribuees

    lignes_clients = transactions_periode.filter(customer__isnull=False).values(
        "customer_id", "customer__name"
    ).annotate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
    )
    rentabilite_clients = []
    for ligne in lignes_clients:
        recettes_client = ligne["recettes"] or Decimal("0")
        depenses_client = ligne["depenses"] or Decimal("0")
        rentabilite_clients.append({
            "nom": ligne["customer__name"],
            "recettes": recettes_client,
            "depenses": depenses_client,
            "resultat": recettes_client - depenses_client,
            "marge": (
                (recettes_client - depenses_client) / recettes_client * 100
                if recettes_client > 0 else Decimal("0")
            ),
        })
    rentabilite_clients.sort(key=lambda ligne: ligne["resultat"], reverse=True)

    lignes_categories = transactions_periode.values("categorie").annotate(
        recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
        depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
    )
    rentabilite_categories = []
    for ligne in lignes_categories:
        recettes_categorie = ligne["recettes"] or Decimal("0")
        depenses_categorie = ligne["depenses"] or Decimal("0")
        rentabilite_categories.append({
            "nom": ligne["categorie"],
            "recettes": recettes_categorie,
            "depenses": depenses_categorie,
            "resultat": recettes_categorie - depenses_categorie,
        })
    rentabilite_categories.sort(key=lambda ligne: abs(ligne["resultat"]), reverse=True)

    evolution = []
    for decalage in range(-5, 1):
        index_mois = annee * 12 + mois - 1 + decalage
        annee_ligne, mois_zero = divmod(index_mois, 12)
        mois_ligne = mois_zero + 1
        debut_ligne = date(annee_ligne, mois_ligne, 1)
        fin_ligne = date(annee_ligne + 1, 1, 1) if mois_ligne == 12 else date(annee_ligne, mois_ligne + 1, 1)
        montants = Transaction.objects.filter(
            organization=organisation, date__gte=debut_ligne, date__lt=fin_ligne
        ).aggregate(
            recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
            depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
        )
        evolution.append({
            "label": f"{noms_mois[mois_ligne - 1][:3]} {annee_ligne}",
            "recettes": montants["recettes"] or Decimal("0"),
            "depenses": montants["depenses"] or Decimal("0"),
        })
    montant_max = max(
        (montant for ligne in evolution for montant in (ligne["recettes"], ligne["depenses"])),
        default=Decimal("0"),
    )
    for ligne in evolution:
        ligne["recettes_pct"] = int(ligne["recettes"] / montant_max * 100) if montant_max else 0
        ligne["depenses_pct"] = int(ligne["depenses"] / montant_max * 100) if montant_max else 0

    return render(request, "core/rentabilite.html", {
        "organisation": organisation,
        "mois": mois,
        "annee": annee,
        "mois_libelle": noms_mois[mois - 1],
        "mois_options": enumerate(noms_mois, start=1),
        "annees": range(aujourd_hui.year - 5, aujourd_hui.year + 2),
        "periode_invalide": periode_invalide,
        "recettes": recettes,
        "depenses": depenses,
        "resultat": resultat,
        "marge": marge,
        "recettes_attribuees": recettes_attribuees,
        "depenses_attribuees": depenses_attribuees,
        "charges_non_attribuees": charges_non_attribuees,
        "rentabilite_clients": rentabilite_clients,
        "rentabilite_categories": rentabilite_categories,
        "evolution": evolution,
        "nombre_transactions": transactions_periode.count(),
    })


@login_required
@abonnement_requis
def previsions_tresorerie(request):
    organisation = organisation_du_membre(request.user)
    aujourd_hui = timezone.localdate()
    premier_mois = date(aujourd_hui.year, aujourd_hui.month, 1)
    mois_francais = [
        "Janvier", "Février", "Mars", "Avril", "Mai", "Juin",
        "Juillet", "Août", "Septembre", "Octobre", "Novembre", "Décembre",
    ]

    periodes = []
    for decalage in range(6):
        index = premier_mois.year * 12 + premier_mois.month - 1 + decalage
        annee, mois_zero = divmod(index, 12)
        mois = mois_zero + 1
        debut = date(annee, mois, 1)
        fin = (
            date(annee + 1, 1, 1)
            if mois == 12
            else date(annee, mois + 1, 1)
        )
        periodes.append({
            "debut": debut,
            "fin": fin,
            "label": f"{mois_francais[mois - 1]} {annee}",
            "recettes": Decimal("0"),
            "depenses": Decimal("0"),
            "factures_clients": Decimal("0"),
            "factures_fournisseurs": Decimal("0"),
            "nombre_factures_clients": 0,
            "nombre_factures_fournisseurs": 0,
        })

    debut_prevision = aujourd_hui
    fin_prevision = periodes[-1]["fin"]
    index_historique = premier_mois.year * 12 + premier_mois.month - 1 - 2
    annee_historique, mois_zero_historique = divmod(index_historique, 12)
    debut_historique = date(annee_historique, mois_zero_historique + 1, 1)
    index_par_mois = {
        (periode["debut"].year, periode["debut"].month): position
        for position, periode in enumerate(periodes)
    }

    solde_actuel = None
    if organisation.solde_reference is not None and organisation.date_solde_reference:
        transactions_depuis_solde = Transaction.objects.filter(
            organization=organisation,
            date__gt=organisation.date_solde_reference,
            date__lte=aujourd_hui,
        ).aggregate(
            recettes=Sum("montant", filter=Q(type=Transaction.Type.RECETTE)),
            depenses=Sum("montant", filter=Q(type=Transaction.Type.DEPENSE)),
        )
        solde_actuel = (
            organisation.solde_reference
            + (transactions_depuis_solde["recettes"] or Decimal("0"))
            - (transactions_depuis_solde["depenses"] or Decimal("0"))
        )

    operations_futures = list(
        Transaction.objects.filter(
            organization=organisation,
            date__gt=aujourd_hui,
            date__lt=fin_prevision,
        ).values("date", "type", "montant", "recurring_rule_id", "recurrence_date")
    )
    occurrences_existantes = set()
    for operation in operations_futures:
        index = index_par_mois.get((operation["date"].year, operation["date"].month))
        if index is None:
            continue
        cle = "recettes" if operation["type"] == Transaction.Type.RECETTE else "depenses"
        periodes[index][cle] += operation["montant"]
        if operation["recurring_rule_id"] and operation["recurrence_date"]:
            occurrences_existantes.add(
                (operation["recurring_rule_id"], operation["recurrence_date"])
            )

    regles_actives = list(RecurringTransaction.objects.filter(
        organization=organisation,
        active=True,
    ))

    categories_recurrentes = {
        (regle.type, regle.categorie.casefold())
        for regle in regles_actives
    }
    totaux_historique = defaultdict(lambda: Decimal("0"))
    mois_avec_activite = set()
    for operation in Transaction.objects.filter(
        organization=organisation,
        date__gte=debut_historique,
        date__lte=aujourd_hui,
        recurring_rule__isnull=True,
    ).values("date", "type", "categorie", "montant"):
        if (operation["type"], operation["categorie"].casefold()) in categories_recurrentes:
            continue
        cle_mois = (operation["date"].year, operation["date"].month)
        mois_avec_activite.add(cle_mois)
        totaux_historique[(cle_mois, operation["type"])] += operation["montant"]

    nombre_mois_actifs = len(mois_avec_activite)
    moyenne_recettes = Decimal("0")
    moyenne_depenses = Decimal("0")
    if nombre_mois_actifs:
        moyenne_recettes = sum(
            (
                total
                for ((_, _), type_operation), total in totaux_historique.items()
                if type_operation == Transaction.Type.RECETTE
            ),
            Decimal("0"),
        ) / nombre_mois_actifs
        moyenne_depenses = sum(
            (
                total
                for ((_, _), type_operation), total in totaux_historique.items()
                if type_operation == Transaction.Type.DEPENSE
            ),
            Decimal("0"),
        ) / nombre_mois_actifs

    for regle in regles_actives:
        prochaine = regle.prochaine_date
        while prochaine <= debut_prevision:
            index = prochaine.year * 12 + prochaine.month
            annee, mois_zero = divmod(index, 12)
            mois = mois_zero + 1
            prochaine = date(
                annee,
                mois,
                min(regle.jour_du_mois, calendar.monthrange(annee, mois)[1]),
            )

        while prochaine < fin_prevision:
            if regle.date_fin and prochaine > regle.date_fin:
                break
            index = index_par_mois.get((prochaine.year, prochaine.month))
            cle = "recettes" if regle.type == Transaction.Type.RECETTE else "depenses"
            if (
                index is not None
                and prochaine > debut_prevision
                and (regle.id, prochaine) not in occurrences_existantes
            ):
                periodes[index][cle] += regle.montant

            index = prochaine.year * 12 + prochaine.month
            annee, mois_zero = divmod(index, 12)
            mois = mois_zero + 1
            prochaine = date(
                annee,
                mois,
                min(regle.jour_du_mois, calendar.monthrange(annee, mois)[1]),
            )

    echeances_clients = []
    factures_clients_ouvertes = Invoice.objects.filter(
        organization=organisation,
        due_at__lt=fin_prevision,
    ).annotate(
        total_encaisse=Sum("payments__amount"),
    ).filter(
        Q(total_encaisse__isnull=True) | Q(total_encaisse__lt=F("amount"))
    ).select_related("customer").order_by("due_at", "id")
    for facture in factures_clients_ouvertes:
        reste = facture.amount - (facture.total_encaisse or Decimal("0"))
        if reste <= 0:
            continue
        date_attendue = max(facture.due_at, aujourd_hui)
        index = index_par_mois.get((date_attendue.year, date_attendue.month))
        if index is None:
            continue
        periodes[index]["recettes"] += reste
        periodes[index]["factures_clients"] += reste
        periodes[index]["nombre_factures_clients"] += 1
        echeances_clients.append({
            "numero": facture.number,
            "nom": facture.customer.name,
            "date": facture.due_at,
            "montant": reste,
            "en_retard": facture.due_at < aujourd_hui,
        })

    echeances_fournisseurs = []
    factures_fournisseurs_ouvertes = SupplierBill.objects.filter(
        organization=organisation,
        due_at__lt=fin_prevision,
    ).annotate(
        total_regle=Sum("payments__amount"),
    ).filter(
        Q(total_regle__isnull=True) | Q(total_regle__lt=F("amount"))
    ).select_related("supplier").order_by("due_at", "id")
    for facture in factures_fournisseurs_ouvertes:
        reste = facture.amount - (facture.total_regle or Decimal("0"))
        if reste <= 0:
            continue
        date_attendue = max(facture.due_at, aujourd_hui)
        index = index_par_mois.get((date_attendue.year, date_attendue.month))
        if index is None:
            continue
        periodes[index]["depenses"] += reste
        periodes[index]["factures_fournisseurs"] += reste
        periodes[index]["nombre_factures_fournisseurs"] += 1
        echeances_fournisseurs.append({
            "numero": facture.number,
            "nom": facture.supplier.name,
            "date": facture.due_at,
            "montant": reste,
            "en_retard": facture.due_at < aujourd_hui,
        })

    total_factures_clients = sum(
        (periode["factures_clients"] for periode in periodes), Decimal("0")
    )
    total_factures_fournisseurs = sum(
        (periode["factures_fournisseurs"] for periode in periodes), Decimal("0")
    )
    clients_en_retard = [echeance for echeance in echeances_clients if echeance["en_retard"]]
    fournisseurs_en_retard = [echeance for echeance in echeances_fournisseurs if echeance["en_retard"]]

    for periode in periodes:
        if periode["debut"] > premier_mois and nombre_mois_actifs:
            periode["recettes"] += moyenne_recettes
            periode["depenses"] += moyenne_depenses

    montant_max = max(
        (
            montant
            for periode in periodes
            for montant in (periode["recettes"], periode["depenses"])
        ),
        default=Decimal("0"),
    )
    solde_projete = solde_actuel
    for periode in periodes:
        periode["resultat"] = periode["recettes"] - periode["depenses"]
        if solde_projete is not None:
            solde_projete += periode["resultat"]
            periode["solde_fin"] = solde_projete
        periode["recettes_pct"] = (
            int(periode["recettes"] / montant_max * 100) if montant_max else 0
        )
        periode["depenses_pct"] = (
            int(periode["depenses"] / montant_max * 100) if montant_max else 0
        )

    mois_solde_negatif = next(
        (periode for periode in periodes if periode.get("solde_fin", Decimal("0")) < 0),
        None,
    )
    mois_flux_negatif = next(
        (periode for periode in periodes if periode["resultat"] < 0),
        None,
    )
    if mois_solde_negatif:
        alerte_prevision = {
            "niveau": "danger",
            "titre": f"Solde estimé négatif en {mois_solde_negatif['label']}",
            "texte": (
                "Selon les opérations saisies et la tendance récente, le solde "
                "pourrait passer sous zéro. Vérifie les dépenses prévues et les recettes attendues."
            ),
        }
    elif mois_flux_negatif and solde_actuel is not None:
        alerte_prevision = {
            "niveau": "warning",
            "titre": f"Dépenses estimées supérieures aux recettes en {mois_flux_negatif['label']}",
            "texte": (
                "Le flux net de ce mois est négatif, mais le solde estimé reste "
                "positif sur la période affichée."
            ),
        }
    elif mois_flux_negatif:
        alerte_prevision = {
            "niveau": "warning",
            "titre": f"Flux net estimé négatif en {mois_flux_negatif['label']}",
            "texte": (
                "Renseigne un solde de départ dans les paramètres pour savoir "
                "si ce déficit pourrait entraîner un solde négatif."
            ),
        }
    elif solde_actuel is not None:
        alerte_prevision = {
            "niveau": "ok",
            "titre": "Aucun déficit de trésorerie estimé sur six mois",
            "texte": "Le solde projeté reste positif selon les opérations et tendances actuellement enregistrées.",
        }
    else:
        alerte_prevision = {
            "niveau": "info",
            "titre": "Aucun flux net négatif estimé sur six mois",
            "texte": "Ajoute un solde de départ pour vérifier le risque de solde négatif.",
        }

    return render(request, "core/previsions_tresorerie.html", {
        "periodes": periodes,
        "date_aujourd_hui": aujourd_hui,
        "solde_actuel": solde_actuel,
        "date_solde_reference": organisation.date_solde_reference,
        "moyenne_recettes": moyenne_recettes,
        "moyenne_depenses": moyenne_depenses,
        "nombre_mois_actifs": nombre_mois_actifs,
        "total_factures_clients": total_factures_clients,
        "total_factures_fournisseurs": total_factures_fournisseurs,
        "echeances_clients": echeances_clients[:10],
        "echeances_fournisseurs": echeances_fournisseurs[:10],
        "clients_en_retard": clients_en_retard,
        "fournisseurs_en_retard": fournisseurs_en_retard,
        "alerte_prevision": alerte_prevision,
    })


def signature_transaction(
    date_valeur, type_valeur, description, categorie, montant,
    mode_paiement=Transaction.ModePaiement.NON_PRECISE,
):
    date_iso = (
        date_valeur.isoformat()
        if hasattr(date_valeur, "isoformat")
        else str(date_valeur)
    )

    description_normalisee = " ".join(
        (description or "").casefold().split()
    )
    categorie_normalisee = " ".join(
        (categorie or "").casefold().split()
    )
    montant_normalise = Decimal(str(montant)).quantize(Decimal("0.01"))

    return (
        date_iso,
        type_valeur,
        description_normalisee,
        categorie_normalisee,
        montant_normalise,
        mode_paiement,
    )


def normaliser_entete_releve(valeur):
    cle = unicodedata.normalize("NFKD", (valeur or "").strip())
    cle = cle.encode("ascii", "ignore").decode("ascii").lower()
    return "_".join(cle.replace("(", " ").replace(")", " ").replace("-", " ").split())


def lire_montant_releve(valeur):
    texte = (valeur or "").strip().replace("\u00a0", "").replace(" ", "")
    texte = texte.replace("FCFA", "").replace("XOF", "").replace("CFA", "")
    negatif = texte.startswith("(") and texte.endswith(")")
    texte = texte.strip("()")
    if texte.upper().endswith(("D", "DR", "-")):
        negatif = True
        texte = texte[:-2] if texte.upper().endswith("DR") else texte[:-1]
    elif texte.upper().endswith(("C", "CR")):
        texte = texte[:-2] if texte.upper().endswith("CR") else texte[:-1]
    if texte.startswith("-"):
        negatif = True
        texte = texte[1:]
    texte = texte.replace("+", "")
    if not texte:
        raise ValueError("montant vide")
    if "," in texte and "." in texte:
        separateur_decimal = "," if texte.rfind(",") > texte.rfind(".") else "."
        separateur_milliers = "." if separateur_decimal == "," else ","
        texte = texte.replace(separateur_milliers, "").replace(separateur_decimal, ".")
    elif "," in texte:
        partie_apres = texte.rsplit(",", 1)[1]
        texte = texte.replace(",", "" if len(partie_apres) == 3 else ".")
    elif "." in texte:
        partie_apres = texte.rsplit(".", 1)[1]
        texte = texte.replace(".", "" if len(partie_apres) == 3 else ".")
    montant = Decimal(texte)
    if negatif:
        montant = -montant
    return montant.quantize(Decimal("0.01"))


def lire_date_releve(valeur):
    valeur = (valeur or "").strip()
    for format_date in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%d.%m.%Y", "%Y/%m/%d"):
        try:
            return datetime.strptime(valeur[:10], format_date).date()
        except ValueError:
            continue
    raise ValueError("date illisible")


def parser_lignes_releve(contenu):
    try:
        delimiteur = csv.Sniffer().sniff(contenu[:4096], delimiters=",;\t|").delimiter
    except csv.Error:
        delimiteur = ";" if contenu.count(";") > contenu.count(",") else ","

    lecteur = csv.DictReader(io.StringIO(contenu), delimiter=delimiteur)
    entetes = {normaliser_entete_releve(entete): entete for entete in (lecteur.fieldnames or [])}
    aliases = {
        "date": ("date", "date_operation", "date_valeur", "operation_date", "date_comptabilisation"),
        "description": ("description", "libelle", "libelle_operation", "operation", "motif", "detail", "transaction"),
        "reference": ("reference", "ref", "numero_reference", "reference_operation"),
        "amount": ("montant", "amount", "montant_fcfa", "amount_xof", "valeur"),
        "debit": ("debit", "debits", "montant_debit", "debit_fcfa", "montant_debit_fcfa"),
        "credit": ("credit", "credits", "montant_credit", "credit_fcfa", "montant_credit_fcfa"),
        "direction": ("sens", "type", "nature", "debit_credit"),
    }
    colonnes = {
        cle: next((entetes[nom] for nom in noms if nom in entetes), None)
        for cle, noms in aliases.items()
    }
    if not colonnes["date"] or not colonnes["description"]:
        raise ValueError("Le CSV doit comporter une colonne date et une colonne description ou libellé.")
    if not colonnes["amount"] and not (colonnes["debit"] or colonnes["credit"]):
        raise ValueError("Le CSV doit comporter un montant, ou des colonnes débit et crédit.")

    resultat, erreurs = [], []
    for numero, ligne in enumerate(lecteur, start=2):
        if not any((valeur or "").strip() for valeur in ligne.values() if valeur is not None):
            continue
        try:
            operation_date = lire_date_releve(ligne.get(colonnes["date"]))
            description = (ligne.get(colonnes["description"]) or "").strip()
            if not description:
                raise ValueError("libellé vide")
            if colonnes["debit"] or colonnes["credit"]:
                debit = lire_montant_releve(ligne.get(colonnes["debit"])) if colonnes["debit"] and (ligne.get(colonnes["debit"]) or "").strip() else Decimal("0")
                credit = lire_montant_releve(ligne.get(colonnes["credit"])) if colonnes["credit"] and (ligne.get(colonnes["credit"]) or "").strip() else Decimal("0")
                if debit and credit:
                    raise ValueError("débit et crédit sont tous les deux renseignés")
                montant = -abs(debit) if debit else abs(credit)
            else:
                montant = lire_montant_releve(ligne.get(colonnes["amount"]))
                direction = normaliser_entete_releve(ligne.get(colonnes["direction"], "")) if colonnes["direction"] else ""
                if montant > 0 and direction in {"debit", "sortie", "depense", "d"}:
                    montant = -montant
                elif montant < 0 and direction in {"credit", "entree", "recette", "c"}:
                    montant = abs(montant)
            if montant == 0:
                raise ValueError("le montant est nul")
            reference = (ligne.get(colonnes["reference"]) or "").strip() if colonnes["reference"] else ""
            resultat.append({
                "row_number": numero,
                "operation_date": operation_date,
                "description": description[:255],
                "reference": reference[:120],
                "amount_signed": montant,
            })
            if len(resultat) > 5000:
                raise ValueError("Le relevé dépasse la limite de 5 000 opérations par import.")
        except (ValueError, InvalidOperation) as erreur:
            erreurs.append(f"Ligne {numero} : {erreur}.")
            if len(erreurs) >= 10:
                break
    if erreurs:
        raise ValueError(" ".join(erreurs))
    if not resultat:
        raise ValueError("Aucune opération exploitable n’a été trouvée dans le fichier.")
    return resultat


@login_required
@abonnement_requis
def rapprochement(request):
    organisation = organisation_du_membre(request.user)
    peut_modifier = peut_modifier_les_donnees(request.user)
    formulaire = StatementUploadForm()
    erreurs = []
    ligne_action = None

    if request.method == "POST":
        if not peut_modifier:
            return acces_refuse(request)
        action = request.POST.get("action")
        if action == "importer":
            formulaire = StatementUploadForm(request.POST, request.FILES)
            if formulaire.is_valid():
                fichier = formulaire.cleaned_data["fichier"]
                contenu_bytes = fichier.read()
                file_hash = hashlib.sha256(contenu_bytes).hexdigest()
                try:
                    try:
                        contenu = contenu_bytes.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        contenu = contenu_bytes.decode("cp1252")
                    lignes = parser_lignes_releve(contenu)
                except (ValueError, UnicodeDecodeError) as erreur:
                    erreurs.append(str(erreur))
                else:
                    if BankStatement.objects.filter(organization=organisation, file_hash=file_hash).exists():
                        erreurs.append("Ce fichier a déjà été importé dans cet espace.")
                    else:
                        try:
                            with db_transaction.atomic():
                                releve = BankStatement.objects.create(
                                    organization=organisation,
                                    file_name=fichier.name[:255],
                                    file_hash=file_hash,
                                    line_count=len(lignes),
                                )
                                BankStatementLine.objects.bulk_create([
                                    BankStatementLine(statement=releve, **ligne)
                                    for ligne in lignes
                                ])
                                journaliser_activite(
                                    organisation, request.user, "releve_bancaire_importe",
                                    f"A importé le relevé « {fichier.name} » avec {len(lignes)} opération(s).",
                                )
                        except IntegrityError:
                            erreurs.append("Ce fichier a déjà été importé dans cet espace.")
                        else:
                            return redirect(f"{reverse('rapprochement')}?releve={releve.id}")
        elif action in {"rapprocher", "ignorer", "reactiver", "dissocier"}:
            ligne_action = get_object_or_404(
                BankStatementLine.objects.select_related("statement", "transaction"),
                pk=request.POST.get("ligne_id"),
                statement__organization=organisation,
            )
            if action == "rapprocher":
                transaction_id = request.POST.get("transaction_id")
                operation = get_object_or_404(
                    Transaction, pk=transaction_id, organization=organisation,
                )
                if operation.type != ligne_action.operation_type or operation.montant != ligne_action.absolute_amount:
                    erreurs.append("La transaction choisie n’a pas le même sens ou le même montant que la ligne du relevé.")
                elif BankStatementLine.objects.filter(transaction=operation).exclude(pk=ligne_action.pk).exists():
                    erreurs.append("Cette transaction est déjà rapprochée d’une autre ligne.")
                else:
                    ligne_action.transaction = operation
                    ligne_action.ignored = False
                    ligne_action.save(update_fields=["transaction", "ignored"])
                    journaliser_activite(
                        organisation, request.user, "transaction_rapprochee",
                        f"A rapproché « {ligne_action.description} » avec « {operation.description} ».",
                    )
                    return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            elif action == "ignorer" and not ligne_action.transaction_id:
                ligne_action.ignored = True
                ligne_action.save(update_fields=["ignored"])
                return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            elif action == "reactiver" and not ligne_action.transaction_id:
                ligne_action.ignored = False
                ligne_action.save(update_fields=["ignored"])
                return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            elif action == "dissocier" and ligne_action.transaction_id:
                operation_description = ligne_action.transaction.description
                ligne_action.transaction = None
                ligne_action.save(update_fields=["transaction"])
                journaliser_activite(
                    organisation, request.user, "transaction_dissociee",
                    f"A annulé le rapprochement entre « {ligne_action.description} » et « {operation_description} ».",
                )
                return redirect(f"{reverse('rapprochement')}?releve={ligne_action.statement_id}")
            else:
                erreurs.append("Cette action ne s’applique pas à l’état actuel de la ligne.")
        else:
            return HttpResponseForbidden("Action inconnue.")

    releves = BankStatement.objects.filter(organization=organisation)[:12]
    try:
        releve_id = int(request.GET.get("releve", ""))
    except (TypeError, ValueError):
        releve_id = None
    releve = get_object_or_404(BankStatement, pk=releve_id, organization=organisation) if releve_id else releves.first()
    lignes = []
    page_obj = None
    compteurs = {"total": 0, "rapprochees": 0, "a_rapprocher": 0, "ignorees": 0}
    if releve:
        lignes_qs = BankStatementLine.objects.filter(statement=releve).select_related("transaction")
        compteurs = {
            "total": lignes_qs.count(),
            "rapprochees": lignes_qs.filter(transaction__isnull=False).count(),
            "a_rapprocher": lignes_qs.filter(transaction__isnull=True, ignored=False).count(),
            "ignorees": lignes_qs.filter(transaction__isnull=True, ignored=True).count(),
        }
        page_obj = Paginator(lignes_qs, 40).get_page(request.GET.get("page"))
        lignes = list(page_obj.object_list)
        for ligne in lignes:
            if ligne.transaction_id or ligne.ignored:
                ligne.suggestions = []
                continue
            candidats = Transaction.objects.filter(
                organization=organisation,
                type=ligne.operation_type,
                montant=ligne.absolute_amount,
                date__gte=ligne.operation_date - timedelta(days=30),
                date__lte=ligne.operation_date + timedelta(days=30),
                reconciled_statement_line__isnull=True,
            )
            ligne.suggestions = sorted(
                candidats,
                key=lambda operation: (
                    abs((operation.date - ligne.operation_date).days),
                    operation.description.casefold(),
                ),
            )[:8]

    return render(request, "core/rapprochement.html", {
        "formulaire": formulaire,
        "erreurs": erreurs,
        "releves": releves,
        "releve": releve,
        "lignes": lignes,
        "page_obj": page_obj,
        "compteurs": compteurs,
        "peut_modifier": peut_modifier,
    })

@login_required
@abonnement_requis
def import_csv(request):
    organisation = organisation_du_membre(request.user)
    if request.GET.get("telecharger_modele") == "1":
        reponse = HttpResponse(content_type="text/csv; charset=utf-8")
        reponse["Content-Disposition"] = 'attachment; filename="modele-import-finpilot.csv"'
        reponse.write("\ufeff")
        writer = csv.writer(reponse, delimiter=";")
        writer.writerow([
            "date", "type", "description", "categorie", "montant",
            "mode_paiement",
        ])
        return reponse

    form = CSVImportForm()
    erreurs = []
    apercu = []
    import_count = None
    duplicate_count = 0
    import_done = False

    if request.method == "POST":
        if not peut_modifier_les_donnees(request.user):
            return acces_refuse(request)
        if request.POST.get("action") == "confirmer":
            lignes = request.session.pop("csv_import_preview", [])
            organisation_import_id = request.session.pop(
                "csv_import_organization_id", None
            )
            duplicate_count = request.session.pop(
                "csv_import_duplicate_count", 0
            )

            if not lignes or organisation_import_id != organisation.id:
                erreurs.append(
                    "Aucun aperçu disponible. Sélectionne à nouveau le fichier."
                )
            else:
                signatures_existantes = {
                    signature_transaction(
                        operation.date,
                        operation.type,
                        operation.description,
                        operation.categorie,
                        operation.montant,
                        operation.mode_paiement,
                    )
                    for operation in Transaction.objects.filter(organization=organisation)
                }

                operations_a_importer = []

                for ligne in lignes:
                    signature = signature_transaction(
                        ligne["date"],
                        ligne["type"],
                        ligne["description"],
                        ligne["categorie"],
                        ligne["montant"],
                        ligne.get(
                            "mode_paiement",
                            Transaction.ModePaiement.NON_PRECISE,
                        ),
                    )

                    if signature in signatures_existantes:
                        duplicate_count += 1
                        continue

                    operations_a_importer.append(
                        Transaction(
                            organization=organisation,
                            date=datetime.strptime(
                                ligne["date"], "%Y-%m-%d"
                            ).date(),
                            type=ligne["type"],
                            description=ligne["description"],
                            categorie=ligne["categorie"],
                            montant=Decimal(ligne["montant"]),
                            mode_paiement=ligne.get(
                                "mode_paiement",
                                Transaction.ModePaiement.NON_PRECISE,
                            ),
                        )
                    )
                    signatures_existantes.add(signature)

                if operations_a_importer:
                    Transaction.objects.bulk_create(operations_a_importer)
                    journaliser_activite(
                        organisation,
                        request.user,
                        "import_csv",
                        f"A importé {len(operations_a_importer)} transaction(s) depuis un fichier CSV.",
                    )

                import_count = len(operations_a_importer)
                import_done = True

        else:
            request.session.pop("csv_import_preview", None)
            request.session.pop("csv_import_duplicate_count", None)

            form = CSVImportForm(request.POST, request.FILES)

            if form.is_valid():
                fichier = form.cleaned_data["fichier"]

                try:
                    contenu = fichier.read().decode("utf-8-sig")
                except UnicodeDecodeError:
                    erreurs.append("Le fichier doit être enregistré en UTF-8.")
                else:
                    try:
                        delimiteur = csv.Sniffer().sniff(
                            contenu[:2048],
                            delimiters=",;",
                        ).delimiter
                    except csv.Error:
                        delimiteur = ","

                    lecteur = csv.DictReader(
                        io.StringIO(contenu),
                        delimiter=delimiteur,
                    )

                    entetes = {}
                    for entete in lecteur.fieldnames or []:
                        cle = unicodedata.normalize("NFKD", entete.strip())
                        cle = cle.encode("ascii", "ignore").decode("ascii").lower()
                        cle = "_".join(cle.replace("(", " ").replace(")", " ").split())
                        entetes[cle] = entete
                    if "montant" not in entetes and "montant_fcfa" in entetes:
                        entetes["montant"] = entetes["montant_fcfa"]
                    if "mode_paiement" not in entetes and "mode_de_paiement" in entetes:
                        entetes["mode_paiement"] = entetes["mode_de_paiement"]
                    obligatoires = {
                        "date", "type", "description", "categorie", "montant"
                    }
                    manquantes = obligatoires - entetes.keys()

                    if manquantes:
                        erreurs.append(
                            "Colonnes manquantes : "
                            + ", ".join(sorted(manquantes))
                        )
                    else:
                        signatures_existantes = {
                            signature_transaction(
                                operation.date,
                                operation.type,
                                operation.description,
                                operation.categorie,
                                operation.montant,
                                operation.mode_paiement,
                            )
                            for operation in Transaction.objects.filter(organization=organisation)
                        }
                        signatures_du_fichier = set()
                        lignes_valides = []

                        for numero, ligne in enumerate(lecteur, start=2):
                            erreurs_ligne = []

                            try:
                                valeur_date = ligne[entetes["date"]].strip()
                                date_ligne = None

                                for format_date in ("%Y-%m-%d", "%d/%m/%Y"):
                                    try:
                                        date_ligne = datetime.strptime(
                                            valeur_date,
                                            format_date,
                                        ).date()
                                        break
                                    except ValueError:
                                        pass

                                if date_ligne is None:
                                    erreurs_ligne.append("date invalide")

                                type_brut = ligne[entetes["type"]].strip()
                                type_normalise = (
                                    unicodedata.normalize("NFKD", type_brut)
                                    .encode("ascii", "ignore")
                                    .decode("ascii")
                                    .upper()
                                )

                                if type_normalise not in {
                                    "RECETTE",
                                    "DEPENSE",
                                }:
                                    erreurs_ligne.append(
                                        "type attendu : RECETTE ou DEPENSE"
                                    )

                                description = ligne[
                                    entetes["description"]
                                ].strip()
                                categorie = ligne[
                                    entetes["categorie"]
                                ].strip()
                                mode_brut = (
                                    ligne.get(entetes.get("mode_paiement", ""), "")
                                    or ""
                                ).strip()
                                mode_normalise = unicodedata.normalize(
                                    "NFKD", mode_brut
                                ).encode("ascii", "ignore").decode("ascii").upper()
                                mode_normalise = " ".join(
                                    mode_normalise.replace("_", " ").split()
                                )
                                modes_alias = {
                                    "": Transaction.ModePaiement.NON_PRECISE,
                                    "ESPECE": Transaction.ModePaiement.ESPECES,
                                    "ESPECES": Transaction.ModePaiement.ESPECES,
                                    "CASH": Transaction.ModePaiement.ESPECES,
                                    "VIREMENT": Transaction.ModePaiement.VIREMENT,
                                    "VIREMENT BANCAIRE": Transaction.ModePaiement.VIREMENT,
                                    "BANK TRANSFER": Transaction.ModePaiement.VIREMENT,
                                    "WAVE": Transaction.ModePaiement.WAVE,
                                    "ORANGE MONEY": Transaction.ModePaiement.ORANGE_MONEY,
                                    "ORANGEMONEY": Transaction.ModePaiement.ORANGE_MONEY,
                                    "CARTE": Transaction.ModePaiement.CARTE,
                                    "CARTE BANCAIRE": Transaction.ModePaiement.CARTE,
                                    "CARD": Transaction.ModePaiement.CARTE,
                                    "CHEQUE": Transaction.ModePaiement.CHEQUE,
                                    "AUTRE": Transaction.ModePaiement.AUTRE,
                                    "OTHER": Transaction.ModePaiement.AUTRE,
                                    "NON PRECISE": Transaction.ModePaiement.NON_PRECISE,
                                }
                                mode_paiement = modes_alias.get(mode_normalise)
                                if mode_paiement is None:
                                    erreurs_ligne.append("mode de paiement invalide")

                                montant_brut = (
                                    ligne[entetes["montant"]]
                                    .replace("\u00a0", "")
                                    .replace(" ", "")
                                    .replace(",", ".")
                                    .strip()
                                )
                                montant = Decimal(montant_brut)

                                if not description:
                                    erreurs_ligne.append("description vide")
                                if not categorie:
                                    erreurs_ligne.append("catégorie vide")
                                if montant <= 0:
                                    erreurs_ligne.append(
                                        "montant supérieur à zéro requis"
                                    )

                                if erreurs_ligne:
                                    erreurs.append(
                                        f"Ligne {numero} : "
                                        + ", ".join(erreurs_ligne)
                                    )
                                    continue

                                signature = signature_transaction(
                                    date_ligne,
                                    type_normalise,
                                    description,
                                    categorie,
                                    montant,
                                    mode_paiement,
                                )

                                if (
                                    signature in signatures_existantes
                                    or signature in signatures_du_fichier
                                ):
                                    duplicate_count += 1
                                    continue

                                signatures_du_fichier.add(signature)

                                lignes_valides.append({
                                    "date": date_ligne.isoformat(),
                                    "type": type_normalise,
                                    "type_libelle": type_brut,
                                    "description": description,
                                    "categorie": categorie,
                                    "montant": str(montant),
                                    "mode_paiement": mode_paiement,
                                    "mode_paiement_libelle": dict(Transaction.ModePaiement.choices).get(
                                        mode_paiement, mode_paiement
                                    ),
                                })

                            except (
                                AttributeError,
                                InvalidOperation,
                                TypeError,
                            ):
                                erreurs.append(
                                    f"Ligne {numero} : valeur manquante "
                                    "ou montant invalide."
                                )

                        if len(lignes_valides) + duplicate_count > 500:
                            erreurs.append(
                                "Limite de 500 lignes par import."
                            )

                        if (
                            not lignes_valides
                            and duplicate_count == 0
                            and not erreurs
                        ):
                            erreurs.append(
                                "Le fichier ne contient aucune transaction."
                            )

                        if not erreurs and lignes_valides:
                            request.session["csv_import_preview"] = lignes_valides
                            request.session["csv_import_duplicate_count"] = (
                                duplicate_count
                            )
                            apercu = lignes_valides
                            request.session["csv_import_organization_id"] = organisation.id

            if apercu or duplicate_count:
                form = CSVImportForm()

    return render(request, "core/import_csv.html", {
        "form": form,
        "erreurs": erreurs,
        "apercu": apercu,
        "import_count": import_count,
        "duplicate_count": duplicate_count,
        "import_done": import_done,
        "peut_modifier": peut_modifier_les_donnees(request.user),
    })
@login_required
@abonnement_requis
def fiche_client(request, pk):
    organisation = organisation_du_membre(request.user)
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
        facture.statut_affiche = (
            "Payée" if facture.reste_a_encaisser <= 0 else
            "Partiellement payée" if facture.total_encaisse else
            "En retard" if facture.due_at < timezone.localdate() else "À encaisser"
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
def fiche_fournisseur(request, pk):
    organisation = organisation_du_membre(request.user)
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
        facture.statut_affiche = (
            "Payée" if facture.reste_a_payer <= 0 else
            "Partiellement payée" if facture.total_paye else
            "En retard" if facture.due_at < timezone.localdate() else "À payer"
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
def ventes(request):
    organisation = organisation_du_membre(request.user)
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
            facture = get_object_or_404(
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
        if facture.reste_a_encaisser <= 0:
            facture.statut_affiche = "Payée"
        elif facture.total_encaisse:
            facture.statut_affiche = "Partiellement payée"
        elif facture.due_at < timezone.localdate():
            facture.statut_affiche = "En retard"
        else:
            facture.statut_affiche = "À encaisser"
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
    organisation = organisation_du_membre(request.user)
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
    organisation = organisation_du_membre(request.user)
    facture = get_object_or_404(
        Invoice.objects.select_related("customer", "organization")
        .prefetch_related("payments"),
        pk=pk,
        organization=organisation,
    )
    paiements = list(facture.payments.all())
    total_encaisse = sum(
        (paiement.amount for paiement in paiements), Decimal("0")
    )
    return render(request, "core/facture_client_imprimer.html", {
        "organisation": organisation,
        "facture": facture,
        "paiements": paiements,
        "total_encaisse": total_encaisse,
        "reste_a_encaisser": max(facture.amount - total_encaisse, Decimal("0")),
    })


@login_required
@abonnement_requis
def imprimer_facture_fournisseur(request, pk):
    organisation = organisation_du_membre(request.user)
    facture = get_object_or_404(
        SupplierBill.objects.select_related("supplier", "organization")
        .prefetch_related("payments"),
        pk=pk,
        organization=organisation,
    )
    paiements = list(facture.payments.all())
    total_regle = sum(
        (paiement.amount for paiement in paiements), Decimal("0")
    )
    return render(request, "core/facture_fournisseur_imprimer.html", {
        "organisation": organisation,
        "facture": facture,
        "paiements": paiements,
        "total_regle": total_regle,
        "reste_a_payer": max(facture.amount - total_regle, Decimal("0")),
    })


@login_required
@abonnement_requis
def telecharger_justificatif_facture_fournisseur(request, pk):
    organisation = organisation_du_membre(request.user)
    facture = get_object_or_404(
        SupplierBill.objects.filter(organization=organisation).exclude(justificatif=""),
        pk=pk,
    )
    return FileResponse(
        facture.justificatif.open("rb"),
        as_attachment=True,
        filename=Path(facture.justificatif.name).name,
    )


@login_required
@abonnement_requis
def imprimer_recu_client(request, pk):
    organisation = organisation_du_membre(request.user)
    paiement = get_object_or_404(
        InvoicePayment.objects.select_related(
            "invoice__customer", "invoice__organization", "transaction",
        ),
        pk=pk,
        invoice__organization=organisation,
    )
    total_encaisse_apres = (
        InvoicePayment.objects.filter(invoice=paiement.invoice)
        .filter(
            Q(paid_at__lt=paiement.paid_at)
            | Q(paid_at=paiement.paid_at, id__lte=paiement.id)
        )
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )
    return render(request, "core/recu_encaissement_imprimer.html", {
        "organisation": organisation,
        "paiement": paiement,
        "total_encaisse_apres": total_encaisse_apres,
        "reste_apres": max(paiement.invoice.amount - total_encaisse_apres, Decimal("0")),
    })


@login_required
@abonnement_requis
def imprimer_preuve_reglement_fournisseur(request, pk):
    organisation = organisation_du_membre(request.user)
    paiement = get_object_or_404(
        SupplierPayment.objects.select_related(
            "bill__supplier", "bill__organization", "transaction",
        ),
        pk=pk,
        bill__organization=organisation,
    )
    total_regle_apres = (
        SupplierPayment.objects.filter(bill=paiement.bill)
        .filter(
            Q(paid_at__lt=paiement.paid_at)
            | Q(paid_at=paiement.paid_at, id__lte=paiement.id)
        )
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )
    return render(request, "core/preuve_reglement_fournisseur_imprimer.html", {
        "organisation": organisation,
        "paiement": paiement,
        "total_regle_apres": total_regle_apres,
        "reste_apres": max(paiement.bill.amount - total_regle_apres, Decimal("0")),
    })


def cellule_csv_texte(valeur):
    texte = "" if valeur is None else str(valeur)
    if texte.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + texte
    return texte


@login_required
@abonnement_requis
def exporter_factures_clients(request):
    organisation = organisation_du_membre(request.user)
    aujourd_hui = timezone.localdate()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="factures_clients_finpilot.csv"'
    response.write("\ufeff")
    writer = csv.writer(response, delimiter=";", lineterminator="\r\n")
    writer.writerow([
        "Numéro", "Client", "Description", "Date d’émission", "Échéance",
        "Montant facturé (FCFA)", "Montant encaissé (FCFA)",
        "Solde restant (FCFA)", "Statut",
    ])
    factures = Invoice.objects.filter(organization=organisation).select_related(
        "customer",
    ).annotate(total_encaisse=Sum("payments__amount")).order_by(
        "-issued_at", "-id",
    )
    for facture in factures:
        encaisse = facture.total_encaisse or Decimal("0")
        reste = max(facture.amount - encaisse, Decimal("0"))
        if reste <= 0:
            statut = "Payée"
        elif encaisse > 0:
            statut = "Partiellement payée"
        elif facture.due_at < aujourd_hui:
            statut = "En retard"
        else:
            statut = "À encaisser"
        writer.writerow([
            cellule_csv_texte(facture.number),
            cellule_csv_texte(facture.customer.name),
            cellule_csv_texte(facture.description),
            facture.issued_at.strftime("%d/%m/%Y"),
            facture.due_at.strftime("%d/%m/%Y"),
            facture.amount,
            encaisse,
            reste,
            statut,
        ])
    return response


@login_required
@abonnement_requis
def exporter_factures_fournisseurs(request):
    organisation = organisation_du_membre(request.user)
    aujourd_hui = timezone.localdate()
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = 'attachment; filename="factures_fournisseurs_finpilot.csv"'
    response.write("\ufeff")
    writer = csv.writer(response, delimiter=";", lineterminator="\r\n")
    writer.writerow([
        "Numéro", "Fournisseur", "Description", "Date d’émission", "Échéance",
        "Montant facture (FCFA)", "Montant réglé (FCFA)",
        "Solde restant (FCFA)", "Statut",
    ])
    factures = SupplierBill.objects.filter(organization=organisation).select_related(
        "supplier",
    ).annotate(total_regle=Sum("payments__amount")).order_by(
        "-issued_at", "-id",
    )
    for facture in factures:
        regle = facture.total_regle or Decimal("0")
        reste = max(facture.amount - regle, Decimal("0"))
        if reste <= 0:
            statut = "Payée"
        elif regle > 0:
            statut = "Partiellement payée"
        elif facture.due_at < aujourd_hui:
            statut = "En retard"
        else:
            statut = "À payer"
        writer.writerow([
            cellule_csv_texte(facture.number),
            cellule_csv_texte(facture.supplier.name),
            cellule_csv_texte(facture.description),
            facture.issued_at.strftime("%d/%m/%Y"),
            facture.due_at.strftime("%d/%m/%Y"),
            facture.amount,
            regle,
            reste,
            statut,
        ])
    return response


@login_required
@abonnement_requis
def fournisseurs(request):
    organisation = organisation_du_membre(request.user)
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
        if facture.reste_a_payer <= 0:
            facture.statut_affiche = "Payée"
        elif facture.total_paye:
            facture.statut_affiche = "Partiellement payée"
        elif facture.due_at < timezone.localdate():
            facture.statut_affiche = "En retard"
        else:
            facture.statut_affiche = "À payer"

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
    organisation = organisation_du_membre(request.user)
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


def organisation_du_membre(user):
    membership = get_object_or_404(
        Membership.objects.select_related("organization"),
        user=user,
    )
    organisation = membership.organization
    organisation.subscription.refresh_status()
    return organisation


@login_required
def abonnement_expire(request):
    if not Membership.objects.filter(user=request.user).exists():
        logout(request)
        return redirect("espace_revoque")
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


def espace_revoque(request):
    if request.user.is_authenticated:
        logout(request)
    return render(request, "core/espace_revoque.html", status=403)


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
            invitation = OrganizationInvitation.objects.filter(
                pk=request.POST.get("invitation_id"),
                organization=organisation,
                accepted_at__isnull=True,
            ).first()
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
            membre = get_object_or_404(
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
            membre = get_object_or_404(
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


def inscription(request):
    if request.user.is_authenticated:
        return redirect("accueil")

    form = InscriptionForm(request.POST or None)

    if form.is_valid():
        donnees = form.cleaned_data
        User = get_user_model()

        with db_transaction.atomic():
            utilisateur = User.objects.create_user(
                username=donnees["email"],
                email=donnees["email"],
                password=donnees["mot_de_passe"],
            )
            organisation = Organization.objects.create(
                name=donnees["nom_entreprise"],
            )
            Subscription.objects.create(organization=organisation)
            Membership.objects.create(
                organization=organisation,
                user=utilisateur,
                role=Membership.Role.OWNER,
            )
            journaliser_activite(
                organisation,
                utilisateur,
                "organisation_creee",
                f"A créé l’espace « {organisation.name} ».",
            )

        login(request, utilisateur)
        return redirect("accueil")

    return render(request, "registration/signup.html", {
        "form": form,
    })


@login_required
@abonnement_requis
def journal_activite(request):
    organisation = organisation_du_membre(request.user)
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


@login_required
def support(request):
    membership = Membership.objects.select_related("organization").filter(
        user=request.user
    ).first()
    if membership is None:
        return redirect("espace_revoque")

    if request.method == "GET":
        SupportTicketMessage.objects.filter(
            ticket__organization=membership.organization,
            ticket__created_by=request.user,
            sender=SupportTicketMessage.Sender.SUPPORT,
            read_by_user=False,
        ).update(read_by_user=True)

    form = SupportTicketForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "nouvelle_demande":
            form = SupportTicketForm(request.POST)
            if form.is_valid():
                ticket = SupportTicket.objects.create(
                    organization=membership.organization,
                    created_by=request.user,
                    category=form.cleaned_data["category"],
                    subject=form.cleaned_data["subject"],
                )
                SupportTicketMessage.objects.create(
                    ticket=ticket,
                    author=request.user,
                    sender=SupportTicketMessage.Sender.USER,
                    body=form.cleaned_data["message"],
                )
                messages.success(request, "Ta demande a été envoyée à l’assistance FINPILOT.")
                return redirect("support")
        elif action == "repondre_demande":
            ticket = get_object_or_404(
                SupportTicket,
                pk=request.POST.get("ticket_id"),
                organization=membership.organization,
                created_by=request.user,
                status__in=(SupportTicket.Status.OPEN, SupportTicket.Status.IN_PROGRESS),
            )
            reply_form = SupportReplyForm(request.POST)
            if reply_form.is_valid():
                SupportTicketMessage.objects.create(
                    ticket=ticket,
                    author=request.user,
                    sender=SupportTicketMessage.Sender.USER,
                    body=reply_form.cleaned_data["message"],
                )
                messages.success(request, "Ton message a été ajouté à la demande.")
                return redirect(f"{reverse('support')}#demande-{ticket.id}")
        else:
            return HttpResponseForbidden("Action inconnue.")

    tickets = SupportTicket.objects.filter(
        organization=membership.organization,
        created_by=request.user,
    ).prefetch_related("messages", "messages__author")
    return render(request, "core/support.html", {
        "organisation": membership.organization,
        "form": form,
        "reply_form": SupportReplyForm(),
        "tickets": tickets,
        "active_menu": "support",
    })


@login_required
def superadmin_support(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Accès réservé au super-administrateur.")

    if request.method == "GET":
        SupportTicketMessage.objects.filter(
            sender=SupportTicketMessage.Sender.USER,
            read_by_support=False,
        ).update(read_by_support=True)

    if request.method == "POST" and request.POST.get("action") == "repondre_ticket":
        ticket = get_object_or_404(SupportTicket, pk=request.POST.get("ticket_id"))
        nouveau_statut = request.POST.get("status", "")
        texte_reponse = request.POST.get("response", "").strip()
        if nouveau_statut not in SupportTicket.Status.values:
            messages.error(request, "Choisis un statut valide pour la demande.")
        elif len(texte_reponse) > 5000:
            messages.error(request, "La réponse ne peut pas dépasser 5 000 caractères.")
        else:
            ticket.status = nouveau_statut
            ticket.save(update_fields=["status", "updated_at"])
            if texte_reponse:
                SupportTicketMessage.objects.create(
                    ticket=ticket,
                    author=request.user,
                    sender=SupportTicketMessage.Sender.SUPPORT,
                    body=texte_reponse,
                )
                messages.success(request, "Ta réponse a été ajoutée à la conversation.")
            else:
                messages.success(request, "Le statut de la demande a été mis à jour.")
        filtre = request.POST.get("filtre_statut", "")
        url_retour = reverse("superadmin_support")
        return redirect(f"{url_retour}?statut={filtre}" if filtre else url_retour)

    statut = request.GET.get("statut", "")
    tickets = SupportTicket.objects.select_related(
        "organization", "created_by"
    ).prefetch_related("messages", "messages__author")
    if statut in SupportTicket.Status.values:
        tickets = tickets.filter(status=statut)
    page = Paginator(tickets, 20).get_page(request.GET.get("page"))
    return render(request, "core/superadmin_support.html", {
        "active_nav": "support",
        "page_obj": page,
        "statut": statut,
        "choix_statuts": SupportTicket.Status.choices,
        "demandes_ouvertes": SupportTicket.objects.exclude(
            status=SupportTicket.Status.RESOLVED
        ).count(),
        "demandes_total": SupportTicket.objects.count(),
    })


@login_required
def superadmin_dashboard(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Accès réservé au super-administrateur.")

    utilisateur_model = get_user_model()
    maintenant = timezone.now()
    aujourd_hui = timezone.localdate()
    date_30_jours = maintenant - timedelta(days=30)
    date_7_jours = maintenant + timedelta(days=7)

    formulaire_encaissement = SubscriptionPaymentForm()
    if request.method == "POST" and request.POST.get("action") == "enregistrer_encaissement":
        formulaire_encaissement = SubscriptionPaymentForm(request.POST)
        if formulaire_encaissement.is_valid():
            encaissement = formulaire_encaissement.save(commit=False)
            encaissement.recorded_by = request.user
            encaissement.save()
            return redirect(
                f"{reverse('superadmin_dashboard')}?encaissement_enregistre=1"
            )

    paiements = SubscriptionPayment.objects.select_related(
        "organization", "recorded_by"
    )
    total_encaisse = (
        paiements.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    encaisse_ce_mois = (
        paiements.filter(
            paid_at__year=aujourd_hui.year,
            paid_at__month=aujourd_hui.month,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    encaisse_cette_annee = (
        paiements.filter(paid_at__year=aujourd_hui.year)
        .aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    encaissements_recents = paiements.order_by("-paid_at", "-created_at")[:10]

    nombre_utilisateurs = utilisateur_model.objects.count()
    utilisateurs_actifs = utilisateur_model.objects.filter(is_active=True).count()
    nouveaux_utilisateurs = utilisateur_model.objects.filter(
        date_joined__gte=date_30_jours
    ).count()
    nombre_organisations = Organization.objects.count()
    nouvelles_organisations = Organization.objects.filter(
        created_at__gte=date_30_jours
    ).count()
    abonnements = Subscription.objects.select_related("organization")
    essais_actifs = abonnements.filter(
        status=Subscription.Status.TRIAL,
        trial_ends_at__gt=maintenant,
    ).count()
    abonnements_actifs = abonnements.filter(
        status=Subscription.Status.ACTIVE
    ).count()
    essais_expires = abonnements.filter(
        status=Subscription.Status.TRIAL,
        trial_ends_at__lte=maintenant,
    ).count()
    abonnements_expires = abonnements.filter(
        status=Subscription.Status.EXPIRED
    ).count() + essais_expires
    abonnements_resilies = abonnements.filter(
        status=Subscription.Status.CANCELED
    ).count()
    paiements_en_retard = abonnements.filter(
        status=Subscription.Status.PAST_DUE
    ).count()
    essais_a_terminer = abonnements.filter(
        status=Subscription.Status.TRIAL,
        trial_ends_at__gt=maintenant,
        trial_ends_at__lte=date_7_jours,
    )
    essais_bientot_termines_count = essais_a_terminer.count()
    essais_bientot_termines = list(
        essais_a_terminer.order_by("trial_ends_at")[:8]
    )
    for abonnement in essais_bientot_termines:
        abonnement.jours_restants = max(
            (abonnement.trial_ends_at.date() - timezone.localdate()).days,
            0,
        )

    mois_francais = [
        "Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin",
        "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc.",
    ]
    encaissements_par_mois = []
    for decalage in range(-5, 1):
        index = aujourd_hui.year * 12 + aujourd_hui.month - 1 + decalage
        annee, mois_zero = divmod(index, 12)
        mois = mois_zero + 1
        total_mois = (
            paiements.filter(paid_at__year=annee, paid_at__month=mois)
            .aggregate(total=Sum("amount"))["total"] or Decimal("0")
        )
        encaissements_par_mois.append({
            "label": mois_francais[mois - 1],
            "annee": annee,
            "total": total_mois,
        })
    maximum_encaissement_mois = max(
        (ligne["total"] for ligne in encaissements_par_mois),
        default=Decimal("0"),
    )
    for ligne in encaissements_par_mois:
        ligne["hauteur"] = (
            max(int(ligne["total"] / maximum_encaissement_mois * 100), 2)
            if maximum_encaissement_mois else 0
        )
    croissance = []
    for decalage in range(-5, 1):
        index = maintenant.year * 12 + maintenant.month - 1 + decalage
        annee, mois_zero = divmod(index, 12)
        mois = mois_zero + 1
        croissance.append({
            "label": f"{mois_francais[mois - 1]} {annee}",
            "utilisateurs": utilisateur_model.objects.filter(
                date_joined__year=annee,
                date_joined__month=mois,
            ).count(),
            "organisations": Organization.objects.filter(
                created_at__year=annee,
                created_at__month=mois,
            ).count(),
        })
    maximum_croissance = max(
        [
            valeur
            for mois in croissance
            for valeur in (mois["utilisateurs"], mois["organisations"])
        ],
        default=0,
    )
    for mois in croissance:
        mois["utilisateurs_pct"] = (
            int(mois["utilisateurs"] / maximum_croissance * 100)
            if maximum_croissance else 0
        )
        mois["organisations_pct"] = (
            int(mois["organisations"] / maximum_croissance * 100)
            if maximum_croissance else 0
        )

    organisations_recentes = []
    for organisation in Organization.objects.order_by("-created_at")[:8]:
        abonnement = Subscription.objects.filter(
            organization=organisation
        ).first()
        if abonnement:
            abonnement.dashboard_status_label = (
                "Expiré"
                if (
                    abonnement.status == Subscription.Status.TRIAL
                    and abonnement.trial_ends_at <= maintenant
                )
                else abonnement.get_status_display()
            )
            abonnement.dashboard_status_slug = (
                "expired"
                if abonnement.dashboard_status_label == "Expiré"
                else abonnement.status.lower()
            )
        proprietaire = Membership.objects.filter(
            organization=organisation,
            role=Membership.Role.OWNER,
        ).select_related("user").first()
        organisations_recentes.append({
            "organisation": organisation,
            "abonnement": abonnement,
            "proprietaire": proprietaire.user if proprietaire else None,
            "membres": Membership.objects.filter(
                organization=organisation
            ).count(),
        })

    repartition_abonnements = [
        {"label": "Essai en cours", "nombre": essais_actifs, "classe": "trial"},
        {"label": "Actif", "nombre": abonnements_actifs, "classe": "active"},
        {"label": "Paiement en retard", "nombre": paiements_en_retard, "classe": "past-due"},
        {"label": "Expiré", "nombre": abonnements_expires, "classe": "expired"},
        {"label": "Résilié", "nombre": abonnements_resilies, "classe": "canceled"},
    ]
    nombre_abonnements = abonnements.count()

    return render(request, "core/superadmin_dashboard.html", {
        "date_actuelle": aujourd_hui,
        "formulaire_encaissement": formulaire_encaissement,
        "encaissement_enregistre": request.GET.get("encaissement_enregistre") == "1",
        "total_encaisse": total_encaisse,
        "encaisse_ce_mois": encaisse_ce_mois,
        "encaisse_cette_annee": encaisse_cette_annee,
        "encaissements_recents": encaissements_recents,
        "encaissements_par_mois": encaissements_par_mois,
        "nombre_utilisateurs": nombre_utilisateurs,
        "utilisateurs_actifs": utilisateurs_actifs,
        "nouveaux_utilisateurs": nouveaux_utilisateurs,
        "nombre_organisations": nombre_organisations,
        "nouvelles_organisations": nouvelles_organisations,
        "essais_actifs": essais_actifs,
        "abonnements_actifs": abonnements_actifs,
        "paiements_en_retard": paiements_en_retard,
        "abonnements_expires": abonnements_expires,
        "abonnements_resilies": abonnements_resilies,
        "nombre_abonnements": nombre_abonnements,
        "abonnements_sans_organisation": max(
            nombre_organisations - nombre_abonnements, 0
        ),
        "invitations_en_attente": OrganizationInvitation.objects.filter(
            accepted_at__isnull=True,
            expires_at__gt=maintenant,
        ).count(),
        "nombre_transactions": Transaction.objects.count(),
        "nombre_budgets": Budget.objects.count(),
        "nombre_alertes_actives": AnomalyAlert.objects.filter(active=True).count(),
        "essais_bientot_termines": essais_bientot_termines,
        "essais_bientot_termines_count": essais_bientot_termines_count,
        "croissance": croissance,
        "organisations_recentes": organisations_recentes,
        "utilisateurs_recents": utilisateur_model.objects.order_by(
            "-date_joined"
        )[:8],
        "activites_recentes": ActivityLog.objects.select_related(
            "organization", "actor"
        ).order_by("-created_at")[:8],
        "repartition_abonnements": repartition_abonnements,
        "admin_users_url": reverse("superadmin_utilisateurs"),
        "admin_organisations_url": reverse("superadmin_organisations"),
        "admin_abonnements_url": reverse("superadmin_abonnements"),
        "active_nav": "dashboard",
    })


@login_required
def superadmin_utilisateurs(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Accès réservé au super-administrateur.")

    utilisateur_model = get_user_model()
    recherche = request.GET.get("q", "").strip()
    statut = request.GET.get("statut", "")
    utilisateurs = utilisateur_model.objects.annotate(
        nombre_organisations=Count("organization_memberships", distinct=True)
    ).order_by("-date_joined")
    if recherche:
        utilisateurs = utilisateurs.filter(
            Q(username__icontains=recherche)
            | Q(email__icontains=recherche)
            | Q(first_name__icontains=recherche)
            | Q(last_name__icontains=recherche)
        )
    if statut == "actif":
        utilisateurs = utilisateurs.filter(is_active=True)
    elif statut == "inactif":
        utilisateurs = utilisateurs.filter(is_active=False)
    page = Paginator(utilisateurs, 20).get_page(request.GET.get("page"))
    return render(request, "core/superadmin_utilisateurs.html", {
        "active_nav": "users",
        "page_obj": page,
        "recherche": recherche,
        "statut": statut,
        "total_utilisateurs": utilisateur_model.objects.count(),
        "utilisateurs_actifs": utilisateur_model.objects.filter(is_active=True).count(),
    })


@login_required
def superadmin_organisations(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Accès réservé au super-administrateur.")

    recherche = request.GET.get("q", "").strip()
    organisations = Organization.objects.annotate(
        nombre_membres=Count("memberships", distinct=True)
    ).select_related("subscription").prefetch_related("memberships__user").order_by("-created_at")
    if recherche:
        organisations = organisations.filter(
            Q(name__icontains=recherche)
            | Q(memberships__user__email__icontains=recherche)
            | Q(memberships__user__username__icontains=recherche)
        ).distinct()
    page = Paginator(organisations, 20).get_page(request.GET.get("page"))
    for organisation in page.object_list:
        proprietaire = next(
            (membre.user for membre in organisation.memberships.all()
             if membre.role == Membership.Role.OWNER),
            None,
        )
        organisation.proprietaire = proprietaire
        organisation.abonnement_espace = getattr(organisation, "subscription", None)
        if organisation.abonnement_espace:
            abonnement_org = organisation.abonnement_espace
            abonnement_org.dashboard_status_label = (
                "Expiré"
                if abonnement_org.status == Subscription.Status.TRIAL
                and abonnement_org.trial_ends_at <= timezone.now()
                else abonnement_org.get_status_display()
            )
            abonnement_org.dashboard_status_slug = (
                "expired"
                if abonnement_org.dashboard_status_label == "Expiré"
                else abonnement_org.status.lower()
            )
    return render(request, "core/superadmin_organisations.html", {
        "active_nav": "organisations",
        "page_obj": page,
        "recherche": recherche,
        "total_organisations": Organization.objects.count(),
        "organisations_avec_abonnement": Subscription.objects.count(),
    })


@login_required
def superadmin_abonnements(request):
    if not request.user.is_superuser:
        return HttpResponseForbidden("Accès réservé au super-administrateur.")

    recherche = request.GET.get("q", "").strip()
    statut = request.GET.get("statut", "")
    abonnements = Subscription.objects.select_related("organization").order_by("-created_at")
    if recherche:
        abonnements = abonnements.filter(organization__name__icontains=recherche)
    valid_statuses = {choice[0] for choice in Subscription.Status.choices}
    if statut == Subscription.Status.TRIAL:
        abonnements = abonnements.filter(
            status=Subscription.Status.TRIAL,
            trial_ends_at__gt=timezone.now(),
        )
    elif statut == Subscription.Status.EXPIRED:
        abonnements = abonnements.filter(
            Q(status=Subscription.Status.EXPIRED)
            | Q(status=Subscription.Status.TRIAL, trial_ends_at__lte=timezone.now())
        )
    elif statut in valid_statuses:
        abonnements = abonnements.filter(status=statut)
    page = Paginator(abonnements, 20).get_page(request.GET.get("page"))
    for abonnement in page.object_list:
        abonnement.dashboard_status_label = (
            "Expiré"
            if abonnement.status == Subscription.Status.TRIAL
            and abonnement.trial_ends_at <= timezone.now()
            else abonnement.get_status_display()
        )
        abonnement.dashboard_status_slug = (
            "expired"
            if abonnement.dashboard_status_label == "Expiré"
            else abonnement.status.lower()
        )
    return render(request, "core/superadmin_abonnements.html", {
        "active_nav": "subscriptions",
        "page_obj": page,
        "recherche": recherche,
        "statut": statut,
        "choix_statuts": Subscription.Status.choices,
        "total_abonnements": Subscription.objects.count(),
        "abonnements_actifs_liste": Subscription.objects.filter(status=Subscription.Status.ACTIVE).count(),
        "essais_actifs_liste": Subscription.objects.filter(
            status=Subscription.Status.TRIAL,
            trial_ends_at__gt=timezone.now(),
        ).count(),
    })
def site_public(request):
    return render(request, "registration/site_public.html")
def politique_confidentialite(request):
    return render(request, "registration/privacy_policy.html")