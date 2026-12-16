"""Rapports, rentabilité, prévisions et suivi de rythme."""

import calendar
import csv
from collections import defaultdict
from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.db.models import Count, F, Q, Sum
from django.http import HttpResponse, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.http import urlencode
from ..acces import abonnement_requis, acces_refuse
from ..forms import FinancialObjectiveForm
from ..models import AnomalyAlert, Budget, FinancialObjective, Invoice, Membership, RecurringTransaction, SupplierBill, Transaction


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


@login_required
@abonnement_requis
def rapports(request):
    organisation = request.organisation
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
    organisation = request.organisation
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
    organisation = request.organisation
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
