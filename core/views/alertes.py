"""Alertes SmartAudit et actualisation."""

import hashlib
import json
from collections import defaultdict
from core.templatetags.finpilot_format import montant as format_montant
from datetime import date, timedelta
from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.db.models import F, Q, Sum
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from ..acces import abonnement_requis, acces_refuse, objet_ou_404, peut_modifier_les_donnees
from ..models import AnomalyAlert, Budget, Invoice, SupplierBill, Transaction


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
    organisation = request.organisation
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
        alerte = objet_ou_404(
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
    ).update(active=False)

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
