"""Utilitaires partagés pour les exports CSV et les libellés de factures."""
import csv

from django.http import HttpResponse


def cellule_csv_texte(valeur):
    """Protège une cellule texte contre son interprétation comme formule CSV."""
    texte = "" if valeur is None else str(valeur)
    if texte.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return "'" + texte
    return texte


def reponse_csv(nom_fichier, entetes, lignes):
    """Construit une réponse CSV UTF-8 avec BOM, séparateur `;` et CRLF.

    Les cellules texte passent par :func:`cellule_csv_texte`; les montants et
    dates sont laissés tels quels par les appelants.
    """
    response = HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="{nom_fichier}"'
    response.write("\ufeff")
    writer = csv.writer(response, delimiter=";", lineterminator="\r\n")
    writer.writerow(entetes)
    for ligne in lignes:
        writer.writerow([
            cellule_csv_texte(valeur) if isinstance(valeur, str) else valeur
            for valeur in ligne
        ])
    return response


def statut_facture(reste, encaisse, due_at, aujourd_hui, libelle_a_encaisser="À encaisser"):
    """Libellé commun du statut d'une facture client ou fournisseur."""
    if reste <= 0:
        return "Payée"
    if encaisse:
        return "Partiellement payée"
    if due_at < aujourd_hui:
        return "En retard"
    return libelle_a_encaisser
