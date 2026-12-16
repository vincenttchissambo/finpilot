"""Helpers partagés entre les vues (courriels, journal, accès, impressions)."""
import logging
import smtplib
from decimal import Decimal

from django.conf import settings
from django.core.mail import BadHeaderError, send_mail
from django.db.models import Q, Sum
from django.shortcuts import get_object_or_404, render
from django.template.loader import render_to_string

from ..exports import cellule_csv_texte  # ré-exporté pour les imports existants
from ..models import ActivityLog, Membership

logger = logging.getLogger(__name__)


def envoyer_courriel_modele(sujet, modele, contexte, destinataire):
    texte = render_to_string(f"core/emails/{modele}.txt", contexte)
    html = render_to_string(f"core/emails/{modele}.html", contexte)
    try:
        return send_mail(
            sujet,
            texte,
            settings.DEFAULT_FROM_EMAIL,
            [destinataire],
            html_message=html,
            fail_silently=False,
        ) > 0
    except (BadHeaderError, smtplib.SMTPException, OSError):
        logger.exception("Échec d’envoi du courriel FINPILOT (%s).", modele)
        return False


def email_est_en_mode_console():
    return settings.EMAIL_BACKEND == "django.core.mail.backends.console.EmailBackend"


def journaliser_activite(organisation, acteur, action, message):
    ActivityLog.objects.create(
        organization=organisation,
        actor=acteur,
        action=action,
        message=message[:255],
    )


def organisation_du_membre(user):
    """Accès à l'organisation hors décorateur (les vues utilisent plutôt
    `request.organisation`, posée par `abonnement_requis`)."""
    membership = get_object_or_404(
        Membership.objects.select_related("organization"),
        user=user,
    )
    organisation = membership.organization
    organisation.subscription.refresh_status()
    return organisation


def rendre_facture_a_imprimer(request, organisation, facture, gabarit, cle_total, cle_reste):
    """Contexte commun aux impressions de factures clients et fournisseurs."""
    paiements = list(facture.payments.all())
    total = sum((paiement.amount for paiement in paiements), Decimal("0"))
    return render(request, gabarit, {
        "organisation": organisation,
        "facture": facture,
        "paiements": paiements,
        cle_total: total,
        cle_reste: max(facture.amount - total, Decimal("0")),
    })


def rendre_recu_a_imprimer(
    request, organisation, paiement, modele_paiement, champ_facture, gabarit, cle_total,
):
    """Contexte commun aux reçus d'encaissement et preuves de règlement."""
    facture = getattr(paiement, champ_facture)
    total = (
        modele_paiement.objects.filter(**{champ_facture: facture})
        .filter(
            Q(paid_at__lt=paiement.paid_at)
            | Q(paid_at=paiement.paid_at, id__lte=paiement.id)
        )
        .aggregate(total=Sum("amount"))["total"]
        or Decimal("0")
    )
    return render(request, gabarit, {
        "organisation": organisation,
        "paiement": paiement,
        cle_total: total,
        "reste_apres": max(facture.amount - total, Decimal("0")),
    })
