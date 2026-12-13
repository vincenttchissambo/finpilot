from django.apps import AppConfig
from django.db.models.signals import post_migrate


class CoreConfig(AppConfig):
    name = 'core'

    def ready(self):
        # Enregistre les vérifications système finpilot.W001 / W002.
        from . import checks, signals  # noqa: F401
        from .base_de_donnees import activer_rls_apres_migration

        post_migrate.connect(activer_rls_apres_migration, sender=self, weak=False)
