"""Contrôle d'accès centralisé pour FINPILOT.

Tous les helpers de cette page sont réutilisables depuis les vues : ils évitent
de répéter les vérifications d'appartenance, de rôle et de super-administrateur.
"""
from functools import wraps

from django.contrib.auth.decorators import login_required
from django.core.exceptions import ValidationError
from django.http import FileResponse, Http404, HttpResponseForbidden
from django.shortcuts import get_object_or_404, redirect, render
from django.contrib.auth import logout

from .models import Membership, Subscription


def objet_ou_404(modele_ou_queryset, pk, **filtres):
    """get_object_or_404 qui renvoie 404 pour un identifiant vide ou non numérique.

    Les identifiants proviennent souvent de GET/POST non fiables : une valeur
    comme « abc » doit produire une erreur 404 et jamais une erreur 500.
    """
    if pk is None or pk == "":
        raise Http404("Identifiant manquant.")
    try:
        int(pk)
    except (TypeError, ValueError, ValidationError):
        raise Http404("Identifiant invalide.")
    return get_object_or_404(modele_ou_queryset, pk=pk, **filtres)


def reponse_fichier(champ_fichier):
    """Renvoie un champ de fichier en pièce jointe, ou 404 s'il est absent."""
    if not champ_fichier:
        raise Http404("Fichier introuvable.")
    try:
        fichier = champ_fichier.open("rb")
    except (OSError, FileNotFoundError):
        raise Http404("Fichier introuvable.")
    return FileResponse(
        fichier,
        as_attachment=True,
        filename=champ_fichier.name.rsplit("/", 1)[-1],
    )


def membre_requis(view_func):
    """Exige une organisation.

    Un super-administrateur n'a pas d'organisation : il rejoint sa console sans
    être déconnecté. Tout autre utilisateur sans organisation est déconnecté.
    """

    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not Membership.objects.filter(user=request.user).exists():
            if request.user.is_superuser:
                return redirect("superadmin_dashboard")
            logout(request)
            return redirect("espace_revoque")
        return view_func(request, *args, **kwargs)

    return wrapper


def _membership_de(user):
    return Membership.objects.select_related("organization").get(user=user)


def abonnement_requis(view_func):
    """Applique membre_requis puis vérifie que l'abonnement est actif.

    L'organisation et le membership déjà chargés sont posés sur ``request``
    pour éviter aux vues de recharger l'organisation après le décorateur.
    """

    @membre_requis
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        membership = _membership_de(request.user)
        organisation = membership.organization
        request.membership = membership
        request.organisation = organisation
        statut = organisation.subscription.refresh_status()
        if statut not in (Subscription.Status.TRIAL, Subscription.Status.ACTIVE):
            return redirect("abonnement_expire")
        return view_func(request, *args, **kwargs)

    return wrapper


def superadmin_requis(view_func):
    """Login requis + réservé au super-administrateur (403 sinon)."""

    @login_required
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_superuser:
            return HttpResponseForbidden("Accès réservé au super-administrateur.")
        return view_func(request, *args, **kwargs)

    return wrapper


def peut_modifier_les_donnees(user):
    return Membership.objects.filter(
        user=user,
        role__in=(Membership.Role.OWNER, Membership.Role.ADMIN, Membership.Role.TREASURER),
    ).exists()


def acces_refuse(request):
    return render(request, "core/permission_refusee.html", status=403)
