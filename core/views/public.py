"""Pages publiques et endpoints sans session utilisateur."""

from django.contrib.auth import get_user_model, login, logout
from django.db import DatabaseError, connection, transaction as db_transaction
from django.http import JsonResponse
from django.shortcuts import redirect, render
from django.views.decorators.http import require_GET
from .commun import journaliser_activite
from ..forms import InscriptionForm
from ..limitation import adresse_ip, enregistrer_inscription
from ..models import Membership, Organization, Subscription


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


def espace_revoque(request):
    if request.user.is_authenticated:
        logout(request)
    return render(request, "core/espace_revoque.html", status=403)


def inscription(request):
    if request.user.is_authenticated:
        return redirect("accueil")

    form = InscriptionForm(request.POST or None, request=request)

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
            enregistrer_inscription(adresse_ip(request))

        login(request, utilisateur)
        return redirect("accueil")

    return render(request, "registration/signup.html", {
        "form": form,
    })


def site_public(request):
    return render(request, "registration/site_public.html")


def politique_confidentialite(request):
    return render(request, "registration/privacy_policy.html")
