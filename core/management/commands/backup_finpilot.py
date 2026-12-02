import os
import shutil
import sqlite3
import subprocess
import zipfile
from datetime import datetime, timezone
from pathlib import Path

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError


class Command(BaseCommand):
    help = "Sauvegarde la base FINPILOT et les justificatifs téléversés."

    def add_arguments(self, parser):
        parser.add_argument(
            "--sans-fichiers",
            action="store_true",
            help="Ne sauvegarde pas les justificatifs du dossier media.",
        )

    def handle(self, *args, **options):
        horodatage = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S_UTC")
        racine_sauvegarde = Path(
            os.environ.get("DJANGO_BACKUP_DIR", settings.BASE_DIR / "backups")
        ).expanduser()
        dossier = racine_sauvegarde / horodatage
        try:
            dossier.mkdir(parents=True, exist_ok=False)
        except OSError as exc:
            raise CommandError(f"Impossible de créer le dossier de sauvegarde : {exc}") from exc

        configuration = settings.DATABASES["default"]
        moteur = configuration["ENGINE"]
        if moteur.endswith("sqlite3"):
            self._sauvegarder_sqlite(Path(configuration["NAME"]), dossier)
            fichier_base = "database.sqlite3"
        elif moteur.endswith("postgresql"):
            self._sauvegarder_postgresql(configuration, dossier)
            fichier_base = "database.dump"
        else:
            raise CommandError(f"Moteur de base non pris en charge : {moteur}")

        fichiers_media_sauvegardes = 0
        archive_media = None
        if not options["sans_fichiers"]:
            fichiers_media_sauvegardes, archive_media = self._sauvegarder_media(dossier)

        manifeste = [
            f"Créée le : {datetime.now(timezone.utc).isoformat()}",
            f"Moteur : {moteur}",
            f"Base : {fichier_base}",
            f"Fichiers media : {archive_media or 'non inclus'}",
            f"Nombre de fichiers media : {fichiers_media_sauvegardes}",
        ]
        (dossier / "manifest.txt").write_text("\n".join(manifeste) + "\n", encoding="utf-8")
        self.stdout.write(self.style.SUCCESS(f"Sauvegarde créée : {dossier}"))

    def _sauvegarder_sqlite(self, fichier_source, dossier):
        if not fichier_source.is_file():
            raise CommandError(f"Base SQLite introuvable : {fichier_source}")
        fichier_destination = dossier / "database.sqlite3"
        try:
            connexion_source = sqlite3.connect(
                f"file:{fichier_source.resolve().as_posix()}?mode=ro", uri=True
            )
            try:
                with sqlite3.connect(fichier_destination) as connexion_destination:
                    connexion_source.backup(connexion_destination)
            finally:
                connexion_source.close()
        except sqlite3.Error as exc:
            raise CommandError(f"Échec de la sauvegarde SQLite : {exc}") from exc

    def _sauvegarder_postgresql(self, configuration, dossier):
        executable = shutil.which("pg_dump")
        if not executable:
            raise CommandError(
                "pg_dump est introuvable. Installe les outils client PostgreSQL et ajoute-les au PATH du serveur."
            )

        fichier_destination = dossier / "database.dump"
        commande = [
            executable,
            "--format=custom",
            "--no-owner",
            "--no-privileges",
            "--file",
            str(fichier_destination),
            "--host",
            configuration["HOST"],
            "--port",
            str(configuration["PORT"] or "5432"),
            "--username",
            configuration["USER"],
            "--dbname",
            configuration["NAME"],
        ]
        environnement = os.environ.copy()
        if configuration.get("PASSWORD"):
            environnement["PGPASSWORD"] = configuration["PASSWORD"]
        sslmode = configuration.get("OPTIONS", {}).get("sslmode")
        if sslmode:
            environnement["PGSSLMODE"] = sslmode

        resultat = subprocess.run(
            commande,
            capture_output=True,
            text=True,
            env=environnement,
            check=False,
        )
        if resultat.returncode:
            fichier_destination.unlink(missing_ok=True)
            detail = resultat.stderr.strip() or "pg_dump a échoué sans détail."
            raise CommandError(f"Échec de la sauvegarde PostgreSQL : {detail}")

    def _sauvegarder_media(self, dossier):
        racine_media = Path(settings.MEDIA_ROOT)
        if not racine_media.is_dir():
            return 0, None

        archive = dossier / "media.zip"
        nombre = 0
        try:
            with zipfile.ZipFile(
                archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6
            ) as contenu:
                for fichier in racine_media.rglob("*"):
                    if fichier.is_file() and not fichier.is_symlink():
                        contenu.write(fichier, fichier.relative_to(racine_media))
                        nombre += 1
        except OSError as exc:
            raise CommandError(f"Échec de la sauvegarde des fichiers media : {exc}") from exc
        return nombre, archive.name
