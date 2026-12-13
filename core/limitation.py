"""Limitation des tentatives de connexion et des inscriptions.

Les compteurs sont stockés en base : ils survivent aux redémarrages et sont
partagés entre toutes les instances de l'application.
"""
import os
from datetime import timedelta

from django.conf import settings
from django.core.exceptions import ValidationError
from django.utils import timezone

from .models import ConnexionEchouee, InscriptionRecente


class LimiteConnexionMixin:
    """Bloque la soumission d'un formulaire d'authentification trop tenté.

    À placer en premier dans les bases du formulaire afin que le contrôle ait
    lieu avant l'authentification (et donc avant tout nouveau signal d'échec).
    """

    def clean(self):
        identifiant = self.data.get("username", "")
        request = getattr(self, "request", None)
        ip = adresse_ip(request) if request is not None else None
        if connexion_bloquee(identifiant, ip):
            raise ValidationError(
                "Trop de tentatives de connexion. Réessaie dans 15 minutes.",
                code="trop_de_tentatives",
            )
        return super().clean()


def adresse_ip(request):
    """Adresse IP du client, en tenant compte du proxy de Vercel."""
    if request is None:
        return None
    if os.environ.get("VERCEL"):
        transmis = request.META.get("HTTP_X_FORWARDED_FOR", "")
        if transmis:
            return transmis.split(",")[0].strip() or None
    return request.META.get("REMOTE_ADDR") or None


def _identifiant_normalise(identifiant):
    return (identifiant or "").strip().lower()


def connexion_bloquee(identifiant, ip):
    """Vrai si l'identifiant ou l'IP a dépassé son quota dans la fenêtre."""
    identifiant = _identifiant_normalise(identifiant)
    depuis = timezone.now() - timedelta(
        minutes=settings.FINPILOT_CONNEXION_FENETRE_MINUTES
    )
    if identifiant and ConnexionEchouee.objects.filter(
        identifiant=identifiant, cree_le__gte=depuis
    ).count() >= settings.FINPILOT_CONNEXION_MAX_ECHECS:
        return True
    if ip and ConnexionEchouee.objects.filter(
        adresse_ip=ip, cree_le__gte=depuis
    ).count() >= settings.FINPILOT_CONNEXION_MAX_ECHECS_IP:
        return True
    return False


def enregistrer_echec(identifiant, ip):
    """Enregistre un échec et purge les anciennes lignes (un jour)."""
    identifiant = _identifiant_normalise(identifiant)
    if identifiant:
        ConnexionEchouee.objects.create(identifiant=identifiant, adresse_ip=ip or None)
    ConnexionEchouee.objects.filter(
        cree_le__lt=timezone.now() - timedelta(days=1)
    ).delete()


def effacer_echecs(identifiant):
    """Remet le compteur d'un identifiant à zéro après une connexion réussie."""
    ConnexionEchouee.objects.filter(
        identifiant=_identifiant_normalise(identifiant)
    ).delete()


def inscription_bloquee(ip):
    """Vrai si cette IP a déjà créé trop de comptes récemment."""
    if not ip:
        return False
    depuis = timezone.now() - timedelta(
        minutes=settings.FINPILOT_INSCRIPTIONS_FENETRE_MINUTES
    )
    return InscriptionRecente.objects.filter(
        adresse_ip=ip, cree_le__gte=depuis
    ).count() >= settings.FINPILOT_INSCRIPTIONS_MAX_PAR_IP


def enregistrer_inscription(ip):
    """Comptabilise une inscription réussie et purge les anciennes lignes."""
    if ip:
        InscriptionRecente.objects.create(adresse_ip=ip)
    InscriptionRecente.objects.filter(
        cree_le__lt=timezone.now() - timedelta(days=1)
    ).delete()
