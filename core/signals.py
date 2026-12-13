"""Branchement des signaux Django pour la limitation de connexion."""
from django.contrib.auth.signals import user_logged_in, user_login_failed

from .limitation import adresse_ip, effacer_echecs, enregistrer_echec


def echec_connexion(sender, credentials, request=None, **kwargs):
    enregistrer_echec(credentials.get("username", ""), adresse_ip(request))


def connexion_reussie(sender, request=None, user=None, **kwargs):
    effacer_echecs(getattr(user, "username", ""))


user_login_failed.connect(echec_connexion, weak=False)
user_logged_in.connect(connexion_reussie, weak=False)
