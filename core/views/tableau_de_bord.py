"""Page d’accueil / tableau de bord."""

from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.db.models import F, Q, Sum
from django.shortcuts import render
from django.urls import reverse
from django.utils import timezone
from .analyses import suivre_rythme_objectif
from ..acces import abonnement_requis
from ..models import AnomalyAlert, Budget, FinancialObjective, Invoice, RecurringTransaction, SupplierBill, Transaction


@login_required
@abonnement_requis
def accueil(request):
    organisation = request.organisation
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
