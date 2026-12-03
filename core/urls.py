from django.contrib.auth import views as auth_views
from . import views
from django.urls import include, path, re_path, reverse_lazy
from core import views as core_views

urlpatterns = [
    path("health/", views.health_check, name="health_check"),
    path("superadmin/", views.superadmin_dashboard, name="superadmin_dashboard"),
    path("superadmin/utilisateurs/", views.superadmin_utilisateurs, name="superadmin_utilisateurs"),
    path("superadmin/organisations/", views.superadmin_organisations, name="superadmin_organisations"),
    path("superadmin/abonnements/", views.superadmin_abonnements, name="superadmin_abonnements"),
    path("superadmin/support/", views.superadmin_support, name="superadmin_support"),
    path("inscription/", views.inscription, name="inscription"),
    path("abonnement/expire/", views.abonnement_expire, name="abonnement_expire"),
    path("acces-revoque/", views.espace_revoque, name="espace_revoque"),
    path(
    "politique-confidentialite/",
    views.politique_confidentialite,
    name="confidentialite",
),
    path(
        "compte/mot-de-passe/",
        auth_views.PasswordChangeView.as_view(
            template_name="core/password_change_form.html",
            success_url=reverse_lazy("mot_de_passe_modifie"),
        ),
        name="mot_de_passe",
    ),
    path(
        "compte/mot-de-passe/modifie/",
        auth_views.PasswordChangeDoneView.as_view(
            template_name="core/password_change_done.html",
        ),
        name="mot_de_passe_modifie",
    ),
    path(
        "compte/mot-de-passe-oublie/",
        auth_views.PasswordResetView.as_view(
            template_name="core/password_reset_form.html",
            email_template_name="core/password_reset_email.html",
            html_email_template_name="core/emails/password_reset.html",
            subject_template_name="core/password_reset_subject.txt",
            success_url=reverse_lazy("lien_reinitialisation_envoye"),
            from_email=None,
        ),
        name="mot_de_passe_oublie",
    ),
    path(
        "compte/reinitialisation-envoyee/",
        auth_views.PasswordResetDoneView.as_view(
            template_name="core/password_reset_done.html",
        ),
        name="lien_reinitialisation_envoye",
    ),
    path(
        "compte/reinitialiser/<uidb64>/<token>/",
        auth_views.PasswordResetConfirmView.as_view(
            template_name="core/password_reset_confirm.html",
            success_url=reverse_lazy("mot_de_passe_reinitialise"),
        ),
        name="reinitialiser_mot_de_passe",
    ),
    path(
        "compte/mot-de-passe-reinitialise/",
        auth_views.PasswordResetCompleteView.as_view(
            template_name="core/password_reset_complete.html",
        ),
        name="mot_de_passe_reinitialise",
    ),
    path("parametres/", views.parametres_organisation, name="parametres_organisation"),
    path("organisation/exporter-donnees/", views.exporter_donnees_organisation, name="exporter_donnees_organisation"),
    path("invitation/<uuid:token>/", views.accepter_invitation, name="accepter_invitation"),
    path(
        "invitation/<uuid:token>/changer-de-compte/",
        views.changer_compte_pour_invitation,
        name="changer_compte_invitation",
    ),
    path("tableau-de-bord/", views.accueil, name="accueil"),
    path("transactions/", views.transactions, name="transactions"),
    path("rapprochement/", views.rapprochement, name="rapprochement"),
    path("ventes/", views.ventes, name="ventes"),
    path("ventes/clients/<int:pk>/", views.fiche_client, name="fiche_client"),
    path("ventes/exporter-csv/", views.exporter_factures_clients, name="exporter_factures_clients"),
    path("ventes/factures/<int:pk>/imprimer/", views.imprimer_facture_client, name="imprimer_facture_client"),
    path("ventes/factures/<int:pk>/modifier/", views.modifier_facture_client, name="modifier_facture_client"),
    path("fournisseurs/", views.fournisseurs, name="fournisseurs"),
    path("fournisseurs/<int:pk>/", views.fiche_fournisseur, name="fiche_fournisseur"),
    path("fournisseurs/exporter-csv/", views.exporter_factures_fournisseurs, name="exporter_factures_fournisseurs"),
    path("fournisseurs/factures/<int:pk>/justificatif/", views.telecharger_justificatif_facture_fournisseur, name="telecharger_justificatif_facture_fournisseur"),
    path("fournisseurs/factures/<int:pk>/imprimer/", views.imprimer_facture_fournisseur, name="imprimer_facture_fournisseur"),
    path("ventes/encaissements/<int:pk>/imprimer/", views.imprimer_recu_client, name="imprimer_recu_client"),
    path("fournisseurs/reglements/<int:pk>/imprimer/", views.imprimer_preuve_reglement_fournisseur, name="imprimer_preuve_reglement_fournisseur"),
    path("fournisseurs/factures/<int:pk>/modifier/", views.modifier_facture_fournisseur, name="modifier_facture_fournisseur"),
    path("transactions/recurrentes/", views.transactions_recurrentes, name="transactions_recurrentes"),
    path("transactions/<int:pk>/justificatif/", views.telecharger_justificatif, name="telecharger_justificatif"),
    path("audit-ai/", views.audit_ai, name="audit_ai"),
    path("budgets/", views.budgets, name="budgets"),
    path("budgets/<int:pk>/modifier/", views.modifier_budget, name="modifier_budget"),
    path("budgets/<int:pk>/supprimer/", views.supprimer_budget, name="supprimer_budget"),
    path("rapports/", views.rapports, name="rapports"),
    path("rentabilite/", views.rentabilite, name="rentabilite"),
    path("previsions/", views.previsions_tresorerie, name="previsions_tresorerie"),
    path("activite/", views.journal_activite, name="journal_activite"),
    path("aide-support/", views.support, name="support"),
    path(
    "transactions/import-csv/",
    views.import_csv,
    name="import_csv",
),
path(
    "transactions/<int:pk>/modifier/",
    views.modifier_transaction,
    name="modifier_transaction",
),
path(
    "transactions/<int:pk>/supprimer/",
    views.supprimer_transaction,
    name="supprimer_transaction",
),
]
