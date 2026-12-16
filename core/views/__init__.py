"""Vues FINPILOT réparties en modules thématiques.

Tous les noms sont ré-exportés ici pour que `core.urls`, `config.urls` et
les imports existants depuis `core.views` continuent de fonctionner à l’identique.
"""

from .commun import (
    cellule_csv_texte,
    email_est_en_mode_console,
    envoyer_courriel_modele,
    journaliser_activite,
    organisation_du_membre,
)

from .public import (
    espace_revoque,
    health_check,
    inscription,
    politique_confidentialite,
    site_public,
)

from .tableau_de_bord import (
    accueil,
)

from .transactions import (
    import_csv,
    modifier_transaction,
    supprimer_transaction,
    telecharger_justificatif,
    transactions,
    transactions_recurrentes,
)

from .rapprochement import (
    lire_date_releve,
    lire_montant_releve,
    normaliser_entete_releve,
    parser_lignes_releve,
    rapprochement,
    signature_transaction,
)

from .alertes import (
    actualiser_alertes_budget,
    actualiser_alertes_echeances,
    audit_ai,
)

from .budgets import (
    budgets,
    modifier_budget,
    supprimer_budget,
)

from .analyses import (
    previsions_tresorerie,
    rapports,
    rentabilite,
    suivre_rythme_objectif,
)

from .ventes import (
    exporter_factures_clients,
    fiche_client,
    imprimer_facture_client,
    imprimer_recu_client,
    modifier_facture_client,
    ventes,
)

from .fournisseurs import (
    exporter_factures_fournisseurs,
    fiche_fournisseur,
    fournisseurs,
    imprimer_facture_fournisseur,
    imprimer_preuve_reglement_fournisseur,
    modifier_facture_fournisseur,
    telecharger_justificatif_facture_fournisseur,
)

from .organisation import (
    abonnement_expire,
    accepter_invitation,
    changer_compte_pour_invitation,
    exporter_donnees_organisation,
    journal_activite,
    parametres_organisation,
)

from .support import (
    superadmin_support,
    support,
)

from .superadmin import (
    superadmin_abonnements,
    superadmin_dashboard,
    superadmin_organisations,
    superadmin_utilisateurs,
)
