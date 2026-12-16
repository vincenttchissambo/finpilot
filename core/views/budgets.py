"""Budgets et plafonds."""

from core.templatetags.finpilot_format import montant as format_montant
from datetime import date
from decimal import Decimal
from django.contrib.auth.decorators import login_required
from django.db.models import Sum
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from .alertes import actualiser_alertes_budget
from .commun import journaliser_activite
from ..acces import abonnement_requis, acces_refuse, peut_modifier_les_donnees
from ..forms import BudgetForm
from ..models import Budget, Transaction


@login_required
@abonnement_requis
def budgets(request):
    organisation = request.organisation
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
    organisation = request.organisation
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
    organisation = request.organisation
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
