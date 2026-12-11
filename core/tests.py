from datetime import date
from decimal import Decimal

from django.template import Context, Template
from django.test import SimpleTestCase, TestCase
from django.urls import reverse

from core.templatetags.finpilot_format import montant

NBSP = chr(0xA0)  # espace insécable


class MontantFilterTests(SimpleTestCase):
    def test_groupe_les_milliers_avec_espace_insecable(self):
        self.assertEqual(montant(Decimal("2100000")), f"2{NBSP}100{NBSP}000")

    def test_arrondit_a_l_entier_le_plus_proche(self):
        self.assertEqual(montant(Decimal("1234.5")), f"1{NBSP}235")
        self.assertEqual(montant(Decimal("999.49")), "999")

    def test_montant_negatif(self):
        self.assertEqual(montant(Decimal("-1080000")), f"-1{NBSP}080{NBSP}000")

    def test_zero_et_petits_montants(self):
        self.assertEqual(montant(0), "0")
        self.assertEqual(montant(Decimal("-0.4")), "0")
        self.assertEqual(montant(850), "850")

    def test_accepte_float_et_chaine(self):
        self.assertEqual(montant(15000.0), f"15{NBSP}000")
        self.assertEqual(montant("42000"), f"42{NBSP}000")

    def test_valeur_vide_ou_invalide(self):
        self.assertEqual(montant(None), "")
        self.assertEqual(montant(""), "")
        self.assertEqual(montant("abc"), "")
        self.assertEqual(montant(float("nan")), "")
        self.assertEqual(montant(Decimal("Infinity")), "")

    def test_disponible_dans_les_templates_sans_load(self):
        rendu = Template("{{ x|montant }} FCFA").render(Context({"x": Decimal("350000")}))
        self.assertEqual(rendu, f"350{NBSP}000 FCFA")


class PagesEspaceClientTests(TestCase):
    """Chaque page de l'espace client s'affiche avec la nouvelle barre latérale."""

    PAGES = [
        "accueil", "transactions", "ventes", "fournisseurs",
        "transactions_recurrentes", "import_csv", "rapprochement", "budgets",
        "audit_ai", "rapports", "rentabilite", "previsions_tresorerie",
        "journal_activite", "support", "parametres_organisation",
    ]

    def setUp(self):
        from django.contrib.auth import get_user_model
        from core.models import Membership, Organization, Subscription, Transaction

        utilisateur = get_user_model().objects.create_user(
            "test@finpilot.test", "test@finpilot.test", "Mot-de-passe-test-1",
        )
        organisation = Organization.objects.create(name="Test SARL")
        Subscription.objects.create(organization=organisation)
        Membership.objects.create(
            organization=organisation, user=utilisateur, role=Membership.Role.OWNER,
        )
        Transaction.objects.create(
            organization=organisation, type="RECETTE", description="Vente",
            categorie="Ventes", montant=Decimal("1250000"), date=date.today(),
        )
        self.client.force_login(utilisateur)

    def test_pages_s_affichent(self):
        for nom in self.PAGES:
            with self.subTest(page=nom):
                reponse = self.client.get(reverse(nom))
                self.assertEqual(reponse.status_code, 200)
                self.assertContains(reponse, 'class="nav-group-label"')

    def test_montants_groupes_dans_les_transactions(self):
        reponse = self.client.get(reverse("transactions"))
        self.assertContains(reponse, f"1{NBSP}250{NBSP}000 FCFA")


class SitePublicTests(TestCase):
    def test_landing_s_affiche_avec_ses_sections(self):
        reponse = self.client.get(reverse("site_public"))
        self.assertEqual(reponse.status_code, 200)
        for ancre in ('id="fonctionnement"', 'id="outils"', 'id="securite"', 'id="faq"'):
            self.assertContains(reponse, ancre)
        self.assertContains(reponse, reverse("inscription"))

    def test_pages_publiques_commencent_par_le_doctype(self):
        for nom in ("site_public", "login", "inscription", "confidentialite"):
            with self.subTest(page=nom):
                contenu = self.client.get(reverse(nom)).content.decode().lstrip()
                self.assertTrue(contenu.lower().startswith("<!doctype html>"))


class OeilMotDePasseTests(TestCase):
    def test_pages_avec_mot_de_passe_chargent_le_bouton_oeil(self):
        for nom in ("login", "inscription"):
            with self.subTest(page=nom):
                self.assertContains(self.client.get(reverse(nom)), "core/password_toggle.js")


class LibelleChoixVideTests(TestCase):
    def test_listes_deroulantes_en_francais(self):
        from core.forms import TransactionForm
        from core.models import Organization

        organisation = Organization.objects.create(name="Test SARL")
        rendu = str(TransactionForm(organization=organisation))
        self.assertNotIn("Select an option", rendu)
        self.assertIn("Choisir…", rendu)


class MontantsSmartAuditTests(PagesEspaceClientTests):
    def test_explication_facture_en_retard_avec_montant_groupe(self):
        from datetime import timedelta
        from core.models import Customer, Invoice, Organization

        organisation = Organization.objects.get(name="Test SARL")
        client = Customer.objects.create(organization=organisation, name="Hôtel Teranga")
        Invoice.objects.create(
            organization=organisation, customer=client, number="F-TEST-1",
            description="Prestation", due_at=date.today() - timedelta(days=5),
            amount=Decimal("700000.00"),
        )
        reponse = self.client.get(reverse("audit_ai"))
        self.assertContains(reponse, f"Le solde restant est de 700{NBSP}000 FCFA.")
        self.assertNotContains(reponse, "700000.00")


class RedirectionSuperAdminTests(TestCase):
    MOT_DE_PASSE = "Mot-de-passe-test-1"

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.superadmin = get_user_model().objects.create_superuser(
            "admin@finpilot.test", "admin@finpilot.test", self.MOT_DE_PASSE,
        )

    def test_connexion_envoie_le_superadmin_sur_son_tableau_de_bord(self):
        reponse = self.client.post(
            reverse("login"),
            {"username": "admin@finpilot.test", "password": self.MOT_DE_PASSE},
            follow=True,
        )
        self.assertEqual(reponse.redirect_chain[-1][0], reverse("superadmin_dashboard"))
        self.assertEqual(reponse.status_code, 200)

    def test_page_client_redirige_le_superadmin_sans_le_deconnecter(self):
        self.client.force_login(self.superadmin)
        reponse = self.client.get(reverse("accueil"))
        self.assertRedirects(reponse, reverse("superadmin_dashboard"))
        self.assertIn("_auth_user_id", self.client.session)

    def test_utilisateur_sans_organisation_toujours_deconnecte(self):
        from django.contrib.auth import get_user_model
        utilisateur = get_user_model().objects.create_user("seul@finpilot.test", "seul@finpilot.test", self.MOT_DE_PASSE)
        self.client.force_login(utilisateur)
        reponse = self.client.get(reverse("accueil"))
        self.assertRedirects(reponse, reverse("espace_revoque"), fetch_redirect_response=False)
        self.assertNotIn("_auth_user_id", self.client.session)
