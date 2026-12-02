# PostgreSQL et sauvegardes FINPILOT

## État actuel

Le poste de développement continue d’utiliser `db.sqlite3`. En production,
FINPILOT refuse SQLite afin d’éviter qu’un lancement public utilise par erreur
la base locale. PostgreSQL est configurable par variables d’environnement.
Django 6.1 demande PostgreSQL 15 ou plus récent et Psycopg 3.1.12 ou plus
récent.

Le fournisseur d’hébergement et la base de production ne sont pas encore
choisis. Aucune migration de la base locale vers une base distante n’a donc été
effectuée.

L’URL `/health/` renvoie `{"status":"ok"}` si l’application et sa base de
données répondent. Elle renvoie un statut HTTP 503 et `{"status":"unavailable"}`
si la base ne répond pas. Cette URL ne donne aucun détail interne et pourra être
utilisée comme contrôle de disponibilité par l’hébergeur.

## Installer les dépendances

Dans PowerShell, depuis le dossier du projet :

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements.txt
```

Le fichier installe Django et le pilote PostgreSQL Psycopg 3.

## Variables à configurer sur l’hébergement

Définis ces variables dans le panneau de l’hébergeur. Ne les inscris pas dans
Git ni dans un fichier public :

```text
DJANGO_DEBUG=False
DJANGO_SECRET_KEY=<clé aléatoire longue>
DJANGO_ALLOWED_HOSTS=<domaine exact, sans https://>
DJANGO_CSRF_TRUSTED_ORIGINS=https://<domaine exact>
DJANGO_DB_ENGINE=postgresql
DJANGO_DB_NAME=<nom de la base>
DJANGO_DB_USER=<utilisateur de la base>
DJANGO_DB_PASSWORD=<mot de passe de la base>
DJANGO_DB_HOST=<hôte de la base>
DJANGO_DB_PORT=5432
DJANGO_DB_SSLMODE=require
```

Pour générer une clé locale, la commande suivante affiche une valeur aléatoire à
copier directement dans le gestionnaire de secrets de l’hébergeur :

```powershell
.\.venv\Scripts\python.exe -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"
```

La connexion PostgreSQL de production exige SSL par défaut. Les cookies de
session et CSRF ainsi que la redirection HTTPS sont activés quand
`DJANGO_DEBUG=False`. Le HSTS reste à configurer seulement après validation du
domaine, du HTTPS et de ses sous-domaines.

Après avoir créé la base PostgreSQL et configuré les variables, installe les
tables avec :

```powershell
.\.venv\Scripts\python.exe manage.py migrate
```

La migration de `db.sqlite3` vers PostgreSQL est une opération séparée. Elle
devra être préparée à partir d’une sauvegarde et vérifiée sur une base de
préproduction avant toute bascule.

## Créer une sauvegarde

Depuis PowerShell, avec le serveur arrêté ou en fonctionnement :

```powershell
.\.venv\Scripts\python.exe manage.py backup_finpilot
```

La commande crée un dossier horodaté dans `backups/` contenant :

- une copie SQLite cohérente (`database.sqlite3`) ou un export PostgreSQL
  (`database.dump`) ;
- une archive `media.zip` des justificatifs téléversés, si le dossier `media/`
  existe ;
- un manifeste qui indique le moteur et le contenu de la sauvegarde.

L’option `--sans-fichiers` exclut les justificatifs :

```powershell
.\.venv\Scripts\python.exe manage.py backup_finpilot --sans-fichiers
```

Pour PostgreSQL, `pg_dump` doit être installé sur la machine et accessible dans
`PATH`. La commande utilise les identifiants PostgreSQL configurés pour Django.

## Restaurer une sauvegarde

Commence toujours par une restauration de contrôle dans une copie de
préproduction.

Pour SQLite, arrête le serveur, conserve une copie du fichier actuel, puis
remplace `db.sqlite3` par le fichier de la sauvegarde :

```powershell
Copy-Item .\db.sqlite3 .\db-avant-restauration.sqlite3
Copy-Item .\backups\<dossier-horodate>\database.sqlite3 .\db.sqlite3 -Force
```

Si `media.zip` existe, conserve d’abord une copie du dossier `media/`, puis
extrais l’archive dans ce dossier :

```powershell
Copy-Item .\media .\media-avant-restauration -Recurse
Expand-Archive -LiteralPath .\backups\<dossier-horodate>\media.zip -DestinationPath .\media -Force
```

Pour PostgreSQL, sélectionne d’abord la base de préproduction et vérifie les
variables de connexion. `pg_restore --clean` remplace les objets correspondants
dans la base ciblée : ne l’exécute pas sur la base active pendant un essai.
Après une restauration de contrôle, vérifie les comptes, organisations,
transactions, factures et justificatifs avant d’autoriser la reprise.

Exemple de restauration PostgreSQL vers la base de préproduction configurée :

```powershell
$env:PGPASSWORD = $env:DJANGO_DB_PASSWORD
pg_restore --clean --if-exists --no-owner --no-privileges --host $env:DJANGO_DB_HOST --port $env:DJANGO_DB_PORT --username $env:DJANGO_DB_USER --dbname $env:DJANGO_DB_NAME .\backups\<dossier-horodate>\database.dump
Remove-Item Env:PGPASSWORD
```

## Stratégie recommandée avant lancement

1. Activer les sauvegardes automatiques quotidiennes et la récupération à un
   instant précis proposées par l’hébergeur PostgreSQL.
2. Conserver une copie chiffrée hors de la machine qui héberge FINPILOT. Les
   archives contiennent des données financières et des justificatifs sensibles.
3. Définir une durée de conservation, par exemple 30 jours, puis vérifier que la
   rotation ne supprime jamais la seule copie récente.
4. Restaurer régulièrement une sauvegarde dans une base de préproduction et
   contrôler les organisations, utilisateurs, transactions, factures et
   justificatifs.
5. Sauvegarder la base et le stockage des fichiers au même moment ou avec un
   décalage maîtrisé pour que les factures et leurs justificatifs restent liés.

`backup_finpilot` crée une copie locale et non chiffrée. Elle ne remplace pas
les sauvegardes gérées par l’hébergeur, le chiffrement hors site ni un exercice
de restauration.
