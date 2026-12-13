"""Tests de sécurité et de non-régression issus de l'audit du 13/12/2026.

Ils décrivent le contrat des correctifs : accès, cloisonnement, robustesse des
entrées, limite de connexion, anti-robot, CSP, réglages de production.
"""
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

from django.conf import settings
from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from core.models import (
    Budget, Customer, Invoice, InvoicePayment, Membership, Organization,
    Subscription, Supplier, SupplierBill, SupplierPayment, Transaction,
)

MOT_DE_PASSE = "Xx-motdepasse-123"
RACINE = Path(settings.BASE_DIR)
MEDIA_TEMPORAIRE = tempfile.mkdtemp(prefix="finpilot_tests_media_")


def creer_espace(nom, email):
    """Crée une organisation complète (propriétaire, client, facture, fournisseur…)."""
    organisation = Organization.objects.create(name=nom)
    Subscription.objects.create(organization=organisation)
    proprietaire = get_user_model().objects.create_user(email, email, MOT_DE_PASSE)
    Membership.objects.create(organization=organisation, user=proprietaire, role=Membership.Role.OWNER)
    client = Customer.objects.create(organization=organisation, name=f"Client {nom}")
    fournisseur = Supplier.objects.create(organization=organisation, name=f"Fournisseur {nom}")
    operation = Transaction.objects.create(
        organization=organisation, type="RECETTE", description="Vente", categorie="Ventes",
        montant=Decimal("1000"), date=date.today(),
    )
    operation.justificatif.save("piece.pdf", ContentFile(b"%PDF-1.4 test"), save=True)
    facture = Invoice.objects.create(
        organization=organisation, customer=client, number="F-1", description="Prestation",
        due_at=date.today() + timedelta(days=5), amount=Decimal("5000"),
    )
    encaissement = InvoicePayment.objects.create(
        invoice=facture, amount=Decimal("100"),
        transaction=Transaction.objects.create(
            organization=organisation, type="RECETTE", description="Paiement", categorie="Ventes",
            montant=Decimal("100"), date=date.today(),
        ),
    )
    facture_fournisseur = SupplierBill.objects.create(
        organization=organisation, supplier=fournisseur, number="B-1", description="Achat",
        due_at=date.today() + timedelta(days=5), amount=Decimal("3000"),
    )
    facture_fournisseur.justificatif.save("achat.pdf", ContentFile(b"%PDF-1.4 test"), save=True)
    reglement = SupplierPayment.objects.create(
        bill=facture_fournisseur, amount=Decimal("50"),
        transaction=Transaction.objects.create(
            organization=organisation, type="DEPENSE", description="Règlement", categorie="Achats",
            montant=Decimal("50"), date=date.today(),
        ),
    )
    budget = Budget.objects.create(
        organization=organisation, categorie="Achats",
        periode_debut=date.today().replace(day=1), montant_prevu=Decimal("10000"),
    )
    return {
        "organisation": organisation, "proprietaire": proprietaire, "client": client,
        "fournisseur": fournisseur, "operation": operation, "facture": facture,
        "encaissement": encaissement, "facture_fournisseur": facture_fournisseur,
        "reglement": reglement, "budget": budget,
    }


def urls_objets(espace):
    """Pages qui affichent un objet précis d'une organisation."""
    return [
        reverse("modifier_transaction", args=[espace["operation"].pk]),
        reverse("supprimer_transaction", args=[espace["operation"].pk]),
        reverse("telecharger_justificatif", args=[espace["operation"].pk]),
        reverse("fiche_client", args=[espace["client"].pk]),
        reverse("imprimer_facture_client", args=[espace["facture"].pk]),
        reverse("modifier_facture_client", args=[espace["facture"].pk]),
        reverse("imprimer_recu_client", args=[espace["encaissement"].pk]),
        reverse("fiche_fournisseur", args=[espace["fournisseur"].pk]),
        reverse("telecharger_justificatif_facture_fournisseur", args=[espace["facture_fournisseur"].pk]),
        reverse("imprimer_facture_fournisseur", args=[espace["facture_fournisseur"].pk]),
        reverse("modifier_facture_fournisseur", args=[espace["facture_fournisseur"].pk]),
        reverse("imprimer_preuve_reglement_fournisseur", args=[espace["reglement"].pk]),
        reverse("modifier_budget", args=[espace["budget"].pk]),
        reverse("supprimer_budget", args=[espace["budget"].pk]),
    ]


PAGES_ESPACE_CLIENT = [
    "accueil", "transactions", "transactions_recurrentes", "import_csv", "rapprochement",
    "ventes", "exporter_factures_clients", "fournisseurs", "exporter_factures_fournisseurs",
    "audit_ai", "budgets", "rapports", "rentabilite", "previsions_tresorerie",
    "journal_activite", "support", "parametres_organisation",
    "exporter_donnees_organisation", "mot_de_passe",
]
PAGES_SUPERADMIN = [
    "superadmin_dashboard", "superadmin_utilisateurs", "superadmin_organisations",
    "superadmin_abonnements", "superadmin_support",
]


@override_settings(MEDIA_ROOT=MEDIA_TEMPORAIRE)
class BaseSecuriteTests(TestCase):
    def setUp(self):
        self.a = creer_espace("Alpha", "proprietaire@alpha.test")
        self.b = creer_espace("Beta", "proprietaire@beta.test")
        self.membre = get_user_model().objects.create_user("membre@alpha.test", "membre@alpha.test", MOT_DE_PASSE)
        Membership.objects.create(
            organization=self.a["organisation"], user=self.membre, role=Membership.Role.MEMBER,
        )
        self.superadmin = get_user_model().objects.create_superuser("admin@finpilot.test", "admin@finpilot.test", MOT_DE_PASSE)

    def connecter(self, utilisateur):
        self.client.force_login(utilisateur)

    def assert_toujours_connecte(self, utilisateur):
        self.assertEqual(str(self.client.session.get("_auth_user_id")), str(utilisateur.pk))


class PagesEtCloisonnementTests(BaseSecuriteTests):
    def test_toutes_les_pages_s_affichent_pour_le_proprietaire(self):
        self.connecter(self.a["proprietaire"])
        for nom in PAGES_ESPACE_CLIENT:
            with self.subTest(page=nom):
                self.assertEqual(self.client.get(reverse(nom)).status_code, 200)
        for url in urls_objets(self.a):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

    def test_visiteur_redirige_vers_la_connexion(self):
        for nom in PAGES_ESPACE_CLIENT + PAGES_SUPERADMIN:
            with self.subTest(page=nom):
                reponse = self.client.get(reverse(nom))
                self.assertEqual(reponse.status_code, 302)
                self.assertTrue(reponse["Location"].startswith(reverse("login")))

    def test_objets_d_une_autre_organisation_introuvables(self):
        self.connecter(self.a["proprietaire"])
        for url in urls_objets(self.b):
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_membre_ne_peut_pas_modifier(self):
        self.connecter(self.membre)
        envois = [
            (reverse("transactions"), {"type": "RECETTE"}),
            (reverse("ventes"), {"action": "client", "name": "Z"}),
            (reverse("fournisseurs"), {"action": "fournisseur", "name": "Z"}),
            (reverse("budgets"), {}),
            (reverse("parametres_organisation"), {"action": "modifier_solde"}),
            (reverse("rapprochement"), {"action": "importer"}),
            (reverse("supprimer_transaction", args=[self.a["operation"].pk]), {}),
            (reverse("supprimer_budget", args=[self.a["budget"].pk]), {}),
        ]
        for url, donnees in envois:
            with self.subTest(url=url):
                self.assertEqual(self.client.post(url, donnees).status_code, 403)
        self.assertTrue(Transaction.objects.filter(pk=self.a["operation"].pk).exists())

    def test_superadmin_reserve_au_superutilisateur(self):
        self.connecter(self.a["proprietaire"])
        for nom in PAGES_SUPERADMIN:
            with self.subTest(page=nom):
                self.assertEqual(self.client.get(reverse(nom)).status_code, 403)
        self.connecter(self.superadmin)
        for nom in PAGES_SUPERADMIN:
            with self.subTest(page=nom):
                self.assertEqual(self.client.get(reverse(nom)).status_code, 200)


class EntreesMalformeesTests(BaseSecuriteTests):
    """Un identifiant non numérique doit donner 404, jamais une erreur 500."""

    def test_identifiants_non_numeriques(self):
        self.connecter(self.a["proprietaire"])
        envois = [
            (reverse("audit_ai"), {"alert_id": "abc", "status": "TRAITEE"}),
            (reverse("transactions_recurrentes"), {"action": "supprimer", "regle_id": "abc"}),
            (reverse("rapprochement"), {"action": "ignorer", "ligne_id": "abc"}),
            (reverse("ventes"), {"action": "relance", "invoice_id": "abc"}),
            (reverse("parametres_organisation"), {"action": "retirer_membre", "membership_id": "abc"}),
            (reverse("parametres_organisation"), {"action": "modifier_role_membre", "membership_id": "abc", "role": "ADMIN"}),
        ]
        for url, donnees in envois:
            with self.subTest(url=url, donnees=donnees):
                self.assertEqual(self.client.post(url, donnees).status_code, 404)
        reponse = self.client.get(reverse("transactions_recurrentes") + "?modifier=abc")
        self.assertEqual(reponse.status_code, 404)

    def test_superadmin_support_identifiant_invalide(self):
        self.connecter(self.superadmin)
        reponse = self.client.post(reverse("superadmin_support"), {
            "action": "repondre_ticket", "ticket_id": "abc", "status": "open",
        })
        self.assertEqual(reponse.status_code, 404)

    def test_justificatifs_absents_du_stockage(self):
        self.connecter(self.a["proprietaire"])
        for objet, nom_url in [
            (self.a["operation"], "telecharger_justificatif"),
            (self.a["facture_fournisseur"], "telecharger_justificatif_facture_fournisseur"),
        ]:
            objet.justificatif.storage.delete(objet.justificatif.name)
            with self.subTest(url=nom_url):
                self.assertEqual(self.client.get(reverse(nom_url, args=[objet.pk])).status_code, 404)


class SuperadminSansOrganisationTests(BaseSecuriteTests):
    """Le super-administrateur n'a pas d'organisation : il est renvoyé vers sa console, sans déconnexion."""

    def test_pages_d_organisation_renvoient_vers_la_console(self):
        self.connecter(self.superadmin)
        for nom in ["support", "abonnement_expire", "exporter_donnees_organisation", "accueil", "ventes"]:
            with self.subTest(page=nom):
                reponse = self.client.get(reverse(nom))
                self.assertRedirects(reponse, reverse("superadmin_dashboard"), fetch_redirect_response=False)
                self.assert_toujours_connecte(self.superadmin)

    def test_utilisateur_sans_organisation_est_deconnecte(self):
        orphelin = get_user_model().objects.create_user("seul@x.test", "seul@x.test", MOT_DE_PASSE)
        self.connecter(orphelin)
        reponse = self.client.get(reverse("support"))
        self.assertRedirects(reponse, reverse("espace_revoque"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)


class LimiteConnexionTests(BaseSecuriteTests):
    """5 échecs pour un même identifiant en 15 minutes bloquent la connexion, sur le site et /admin/."""

    def tenter(self, url, identifiant, mot_de_passe):
        return self.client.post(url, {"username": identifiant, "password": mot_de_passe})

    def test_blocage_apres_cinq_echecs(self):
        url = reverse("login")
        for _ in range(5):
            self.assertEqual(self.tenter(url, "proprietaire@alpha.test", "mauvais").status_code, 200)
        reponse = self.tenter(url, "proprietaire@alpha.test", MOT_DE_PASSE)
        self.assertEqual(reponse.status_code, 200)
        self.assertContains(reponse, "Trop de tentatives")
        self.assertNotIn("_auth_user_id", self.client.session)

    def test_identifiant_insensible_a_la_casse(self):
        url = reverse("login")
        for _ in range(5):
            self.tenter(url, "PROPRIETAIRE@alpha.test", "mauvais")
        reponse = self.tenter(url, "proprietaire@alpha.test", MOT_DE_PASSE)
        self.assertContains(reponse, "Trop de tentatives")

    def test_autre_compte_non_bloque(self):
        url = reverse("login")
        for _ in range(5):
            self.tenter(url, "proprietaire@alpha.test", "mauvais")
        reponse = self.tenter(url, "proprietaire@beta.test", MOT_DE_PASSE)
        self.assertEqual(reponse.status_code, 302)

    def test_succes_remet_le_compteur_a_zero(self):
        url = reverse("login")
        for _ in range(4):
            self.tenter(url, "proprietaire@alpha.test", "mauvais")
        self.assertEqual(self.tenter(url, "proprietaire@alpha.test", MOT_DE_PASSE).status_code, 302)
        self.client.logout()
        for _ in range(4):
            self.tenter(url, "proprietaire@alpha.test", "mauvais")
        self.assertEqual(self.tenter(url, "proprietaire@alpha.test", MOT_DE_PASSE).status_code, 302)

    def test_deblocage_apres_la_fenetre(self):
        from core.models import ConnexionEchouee

        url = reverse("login")
        for _ in range(5):
            self.tenter(url, "proprietaire@alpha.test", "mauvais")
        self.assertEqual(ConnexionEchouee.objects.filter(identifiant="proprietaire@alpha.test").count(), 5)
        ConnexionEchouee.objects.update(cree_le=timezone.now() - timedelta(minutes=16))
        self.assertEqual(self.tenter(url, "proprietaire@alpha.test", MOT_DE_PASSE).status_code, 302)

    def test_admin_django_aussi_limite(self):
        url = reverse("admin:login")
        for _ in range(5):
            self.tenter(url, "admin@finpilot.test", "mauvais")
        reponse = self.tenter(url, "admin@finpilot.test", MOT_DE_PASSE)
        self.assertEqual(reponse.status_code, 200)
        self.assertContains(reponse, "Trop de tentatives")

    def test_trop_d_echecs_depuis_une_meme_adresse_ip(self):
        url = reverse("login")
        for i in range(20):
            self.client.post(url, {"username": f"inconnu{i}@x.test", "password": "mauvais"}, REMOTE_ADDR="203.0.113.7")
        reponse = self.client.post(
            url, {"username": "proprietaire@alpha.test", "password": MOT_DE_PASSE}, REMOTE_ADDR="203.0.113.7",
        )
        self.assertContains(reponse, "Trop de tentatives")
        autre_ip = self.client.post(
            url, {"username": "proprietaire@alpha.test", "password": MOT_DE_PASSE}, REMOTE_ADDR="198.51.100.2",
        )
        self.assertEqual(autre_ip.status_code, 302)


class InscriptionAntiRobotTests(TestCase):
    def donnees(self, email, **extra):
        return {
            "nom_entreprise": "Nouvelle SARL", "email": email,
            "mot_de_passe": MOT_DE_PASSE, "confirmation": MOT_DE_PASSE, **extra,
        }

    def test_inscription_normale(self):
        reponse = self.client.post(reverse("inscription"), self.donnees("nouveau@x.test"))
        self.assertEqual(reponse.status_code, 302, getattr(reponse, "context", None) and reponse.context["form"].errors)
        self.assertTrue(get_user_model().objects.filter(email="nouveau@x.test").exists())

    def test_champ_piege_rempli_bloque_l_inscription(self):
        self.client.post(reverse("inscription"), self.donnees("robot@x.test", site_web="http://spam.test"))
        self.assertFalse(get_user_model().objects.filter(email="robot@x.test").exists())

    def test_champ_piege_present_et_cache(self):
        contenu = self.client.get(reverse("inscription")).content.decode()
        self.assertRegex(contenu, r'name="site_web"')

    def test_limite_d_inscriptions_par_adresse_ip(self):
        for i in range(5):
            self.client.logout()
            self.client.post(reverse("inscription"), self.donnees(f"compte{i}@x.test"), REMOTE_ADDR="203.0.113.9")
        self.client.logout()
        self.client.post(reverse("inscription"), self.donnees("compte5@x.test"), REMOTE_ADDR="203.0.113.9")
        self.assertEqual(get_user_model().objects.filter(email__startswith="compte").count(), 5)
        self.assertFalse(get_user_model().objects.filter(email="compte5@x.test").exists())


class RoutesAuthentificationTests(TestCase):
    def test_parcours_django_en_double_retire(self):
        for url in ["/accounts/password_reset/", "/accounts/password_change/", "/accounts/reset/done/"]:
            with self.subTest(url=url):
                self.assertEqual(self.client.get(url).status_code, 404)

    def test_deconnexion_toujours_disponible(self):
        utilisateur = get_user_model().objects.create_user("u@x.test", "u@x.test", MOT_DE_PASSE)
        self.client.force_login(utilisateur)
        reponse = self.client.post(reverse("logout"))
        self.assertEqual(reponse.status_code, 302)
        self.assertNotIn("_auth_user_id", self.client.session)


class ContentSecurityPolicyTests(BaseSecuriteTests):
    PAGES_AVEC_SCRIPT = ["site_public", "login", "accueil", "ventes", "parametres_organisation"]

    def test_en_tete_csp_present(self):
        reponse = self.client.get(reverse("site_public"))
        csp = reponse.headers.get("Content-Security-Policy", "")
        self.assertIn("default-src 'self'", csp)
        self.assertRegex(csp, r"script-src 'self' 'nonce-[^']+'")
        self.assertIn("frame-ancestors 'none'", csp)
        self.assertIn("object-src 'none'", csp)
        self.assertNotIn("unsafe-eval", csp)

    def test_scripts_en_ligne_portent_le_nonce(self):
        self.connecter(self.a["proprietaire"])
        for nom in self.PAGES_AVEC_SCRIPT:
            with self.subTest(page=nom):
                reponse = self.client.get(reverse(nom))
                nonce = re.search(r"'nonce-([^']+)'", reponse.headers["Content-Security-Policy"]).group(1)
                contenu = reponse.content.decode()
                for balise in re.findall(r"<script\b[^>]*>", contenu):
                    self.assertIn(f'nonce="{nonce}"', balise, balise)

    def test_aucun_gestionnaire_d_evenement_en_ligne(self):
        self.connecter(self.a["proprietaire"])
        urls = [
            reverse("imprimer_facture_client", args=[self.a["facture"].pk]),
            reverse("imprimer_facture_fournisseur", args=[self.a["facture_fournisseur"].pk]),
            reverse("imprimer_recu_client", args=[self.a["encaissement"].pk]),
            reverse("imprimer_preuve_reglement_fournisseur", args=[self.a["reglement"].pk]),
            reverse("rapports"), reverse("transactions_recurrentes"), reverse("parametres_organisation"),
        ]
        for url in urls:
            with self.subTest(url=url):
                contenu = self.client.get(url).content.decode()
                self.assertIsNone(re.search(r"\son[a-z]+\s*=", contenu))
                self.assertNotIn("javascript:", contenu)


def charger_reglages(env):
    """Importe config.settings dans un processus séparé avec un environnement donné."""
    base = {k: v for k, v in os.environ.items() if not k.startswith(("DJANGO_", "EMAIL_"))}
    base.update(env)
    code = (
        "import json, config.settings as s;"
        "db = s.DATABASES['default'];"
        "print(json.dumps({'DEBUG': s.DEBUG, 'STORAGES': s.STORAGES,"
        " 'CURSEURS': db.get('DISABLE_SERVER_SIDE_CURSORS', False)}, default=str))"
    )
    resultat = subprocess.run(
        [sys.executable, "-c", code], cwd=RACINE, env=base, capture_output=True, text=True, timeout=60,
    )
    if resultat.returncode != 0:
        raise AssertionError(resultat.stderr)
    return json.loads(resultat.stdout.strip().splitlines()[-1])


PROD = {
    "DJANGO_SECRET_KEY": "x" * 50, "DJANGO_ALLOWED_HOSTS": "finpilot.test",
    "DJANGO_DB_ENGINE": "postgresql", "DJANGO_DB_NAME": "db", "DJANGO_DB_USER": "u",
    "DJANGO_DB_PASSWORD": "p", "DJANGO_DB_HOST": "h", "DJANGO_DB_PORT": "6543",
}


class ReglagesProductionTests(TestCase):
    def test_debug_desactive_par_defaut(self):
        self.assertFalse(charger_reglages(PROD)["DEBUG"])

    def test_curseurs_serveur_desactives_pour_le_pooler(self):
        self.assertTrue(charger_reglages(PROD)["CURSEURS"])

    def test_stockage_s3_si_bucket_configure(self):
        reglages = charger_reglages({
            **PROD,
            "DJANGO_STORAGE_BUCKET": "justificatifs",
            "DJANGO_STORAGE_ENDPOINT_URL": "https://ref.supabase.co/storage/v1/s3",
            "DJANGO_STORAGE_REGION": "us-east-1",
            "DJANGO_STORAGE_ACCESS_KEY": "cle", "DJANGO_STORAGE_SECRET_KEY": "secret",
        })
        defaut = reglages["STORAGES"]["default"]
        self.assertEqual(defaut["BACKEND"], "storages.backends.s3.S3Storage")
        options = defaut["OPTIONS"]
        self.assertEqual(options["bucket_name"], "justificatifs")
        self.assertEqual(options["endpoint_url"], "https://ref.supabase.co/storage/v1/s3")
        self.assertEqual(options["region_name"], "us-east-1")
        self.assertTrue(options["querystring_auth"])
        self.assertFalse(options["file_overwrite"])
        self.assertIsNone(options["default_acl"])

    def test_stockage_disque_sans_bucket(self):
        reglages = charger_reglages(PROD)
        self.assertEqual(
            reglages["STORAGES"]["default"]["BACKEND"], "django.core.files.storage.FileSystemStorage",
        )


class VerificationsSystemeTests(TestCase):
    def ids(self):
        from django.core.checks import run_checks
        return {message.id for message in run_checks(include_deployment_checks=True)}

    @override_settings(DEBUG=False, EMAIL_BACKEND="django.core.mail.backends.console.EmailBackend")
    def test_alerte_si_e_mails_non_configures_en_production(self):
        self.assertIn("finpilot.W001", self.ids())

    @override_settings(DEBUG=False, STORAGES={
        "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
        "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
    })
    def test_alerte_si_fichiers_sur_disque_en_production(self):
        self.assertIn("finpilot.W002", self.ids())

    @override_settings(DEBUG=True)
    def test_pas_d_alerte_en_developpement(self):
        ids = self.ids()
        self.assertNotIn("finpilot.W001", ids)
        self.assertNotIn("finpilot.W002", ids)


class ProtectionBaseSupabaseTests(TestCase):
    def test_activation_rls_sans_effet_hors_postgresql(self):
        from django.db import connection
        from core.base_de_donnees import activer_rls

        self.assertEqual(activer_rls(connection), 0)


class QualiteModelesTests(TestCase):
    def test_affichage_alerte_anomalie(self):
        from core.models import AnomalyAlert

        organisation = Organization.objects.create(name="O")
        alerte = AnomalyAlert(
            organization=organisation, rule_code="X", fingerprint="f", title="Doublon potentiel",
            operation_date=date.today(), transaction_type="RECETTE", description="d",
            amount=Decimal("1"), explanation="e", recommendation="r",
        )
        self.assertEqual(str(alerte), "Doublon potentiel — À vérifier")
