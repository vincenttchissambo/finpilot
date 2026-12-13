"""Activation de la sécurité au niveau des lignes (RLS) sur PostgreSQL."""
from django.db import connections


def activer_rls(connection):
    """Active RLS sur les tables publiques qui ne le sont pas encore.

    Sans effet sur les autres moteurs (développement local en SQLite). On ne
    touche jamais au niveau session : le pooler Supabase partage ses sessions.
    """
    if connection.vendor != "postgresql":
        return 0

    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT tablename FROM pg_tables "
            "WHERE schemaname = 'public' AND NOT rowsecurity"
        )
        tables = [ligne[0] for ligne in cursor.fetchall()]
        for table in tables:
            nom_echappe = table.replace('"', '""')
            cursor.execute(f'ALTER TABLE public."{nom_echappe}" ENABLE ROW LEVEL SECURITY')
    return len(tables)


def activer_rls_apres_migration(sender, **kwargs):
    """Protège les tables créées par les futures migrations."""
    for alias in connections:
        activer_rls(connections[alias])
