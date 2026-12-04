"""Filtres d'affichage partagés par les gabarits FINPILOT."""
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from django import template

register = template.Library()

# Espace insécable : séparateur de milliers français (l'espace fine U+202F
# est presque invisible avec la police DM Sans).
SEPARATEUR_MILLIERS = chr(0xA0)


@register.filter
def montant(valeur):
    """Arrondit à l'unité et groupe les milliers : 2100000 -> « 2 100 000 »."""
    if valeur is None or valeur == "":
        return ""
    try:
        nombre = Decimal(str(valeur)).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError, TypeError):
        return ""
    if not nombre.is_finite():
        return ""
    if nombre == 0:
        nombre = Decimal("0")  # évite l'affichage « -0 »
    return f"{nombre:,.0f}".replace(",", SEPARATEUR_MILLIERS)
