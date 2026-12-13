"""Vérifications système FINPILOT pour le déploiement de production."""
from django.conf import settings
from django.core.checks import Tags, Warning, register


@register(Tags.security, deploy=True)
def verifier_reglages_production(app_configs, **kwargs):
    """Alerte quand des réglages de développement sont actifs en production."""
    if settings.DEBUG:
        return []

    messages = []
    if settings.EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend":
        messages.append(
            Warning(
                "Les courriels sont affichés dans la console en production.",
                hint=(
                    "Définis EMAIL_BACKEND avec un backend SMTP et renseigne "
                    "EMAIL_HOST, EMAIL_HOST_USER et EMAIL_HOST_PASSWORD."
                ),
                id="finpilot.W001",
                obj=settings,
            )
        )
    if (
        settings.STORAGES.get("default", {}).get("BACKEND")
        == "django.core.files.storage.FileSystemStorage"
    ):
        messages.append(
            Warning(
                "Les fichiers envoyés sont stockés sur le disque en production.",
                hint=(
                    "Définis DJANGO_STORAGE_BUCKET, DJANGO_STORAGE_ENDPOINT_URL, "
                    "DJANGO_STORAGE_REGION, DJANGO_STORAGE_ACCESS_KEY et "
                    "DJANGO_STORAGE_SECRET_KEY pour activer le stockage S3."
                ),
                id="finpilot.W002",
                obj=settings,
            )
        )
    return messages
