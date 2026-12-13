from decimal import Decimal

from django import forms
from django.core.files.uploadedfile import UploadedFile
from django.db.models import Sum

from .models import Budget, Customer, FinancialObjective, Invoice, InvoicePayment, Membership, Organization, RecurringTransaction, SubscriptionPayment, SupportTicket, Supplier, SupplierBill, SupplierPayment, Transaction
from django.contrib.auth import get_user_model, password_validation
from django.contrib.auth.forms import AuthenticationForm
from django.core.exceptions import ValidationError
from django.utils import timezone
from core.templatetags.finpilot_format import montant as format_montant
from core.limitation import LimiteConnexionMixin, adresse_ip, inscription_bloquee


LIBELLE_CHOIX_VIDE = "Choisir…"


def traduire_choix_vide(field):
    """Remplace « - Select an option - » (libellé anglais de Django) par un libellé français."""
    if isinstance(field, forms.ModelChoiceField):
        if field.empty_label is not None:
            field.empty_label = LIBELLE_CHOIX_VIDE
    elif isinstance(field, forms.ChoiceField):
        field.choices = [
            (valeur, LIBELLE_CHOIX_VIDE if valeur == "" else libelle)
            for valeur, libelle in field.choices
        ]


class NoBrowserAutocompleteMixin:
    """Prevent a shared browser from suggesting values entered in another workspace."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        for field in self.fields.values():
            traduire_choix_vide(field)
            if isinstance(field.widget, forms.PasswordInput):
                continue
            if not isinstance(field.widget, forms.HiddenInput):
                field.widget.attrs.setdefault("autocomplete", "off")


class SupportTicketForm(NoBrowserAutocompleteMixin, forms.Form):
    category = forms.ChoiceField(
        choices=SupportTicket.Category.choices,
        label="Sujet de la demande",
    )
    subject = forms.CharField(max_length=160, label="Titre")
    message = forms.CharField(
        max_length=5000,
        label="Décris le problème ou ta question",
        widget=forms.Textarea(attrs={"rows": 6, "maxlength": 5000}),
    )


class SupportReplyForm(NoBrowserAutocompleteMixin, forms.Form):
    message = forms.CharField(
        max_length=5000,
        label="Ton message",
        widget=forms.Textarea(attrs={"rows": 3, "maxlength": 5000}),
    )


class CustomerForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = Customer
        fields = ["name", "email", "phone", "notes"]
        labels = {
            "name": "Nom du client / de l’entreprise",
            "email": "Adresse e-mail (facultatif)",
            "phone": "Téléphone (facultatif)",
            "notes": "Note (facultatif)",
        }

    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if self.organization and Customer.objects.filter(
            organization=self.organization, name__iexact=name
        ).exists():
            raise forms.ValidationError("Ce client existe déjà dans cet espace.")
        return name


class InvoiceForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = Invoice
        fields = ["customer", "number", "description", "issued_at", "due_at", "amount"]
        labels = {
            "customer": "Client", "number": "Numéro de facture",
            "description": "Objet de la facture", "issued_at": "Date d’émission",
            "due_at": "Date d’échéance", "amount": "Montant total (FCFA)",
        }
        widgets = {
            "issued_at": forms.DateInput(attrs={"type": "date"}),
            "due_at": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"min": "1", "step": "1"}),
        }

    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)
        self.fields["customer"].queryset = Customer.objects.filter(
            organization=organization
        ) if organization else Customer.objects.none()
        if self.instance.pk and self.instance.payments.exists():
            self.fields.pop("customer")
            self.fields.pop("number")

    def clean_number(self):
        number = self.cleaned_data["number"].strip()
        doublon = Invoice.objects.filter(organization=self.organization, number__iexact=number)
        if self.instance.pk:
            doublon = doublon.exclude(pk=self.instance.pk)
        if self.organization and doublon.exists():
            raise forms.ValidationError("Ce numéro de facture est déjà utilisé.")
        return number

    def clean(self):
        data = super().clean()
        if data.get("amount") is not None and data["amount"] <= 0:
            self.add_error("amount", "Le montant de la facture doit être supérieur à zéro.")
        if self.instance.pk and data.get("amount") is not None:
            deja_encaisse = self.instance.payments.aggregate(total=Sum("amount"))["total"] or 0
            if data["amount"] < deja_encaisse:
                self.add_error(
                    "amount", f"Le montant ne peut pas être inférieur aux encaissements déjà reçus ({format_montant(deja_encaisse)} FCFA)."
                )
        if data.get("issued_at") and data.get("due_at") and data["due_at"] < data["issued_at"]:
            self.add_error("due_at", "L’échéance ne peut pas précéder la date d’émission.")
        customer = data.get("customer")
        if customer and self.organization and customer.organization_id != self.organization.id:
            self.add_error("customer", "Choisis un client de cet espace.")
        return data


class InvoicePaymentForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = InvoicePayment
        fields = ["invoice", "amount", "paid_at", "mode_paiement"]
        labels = {
            "invoice": "Facture à encaisser", "amount": "Montant reçu (FCFA)",
            "paid_at": "Date d’encaissement", "mode_paiement": "Mode de paiement",
        }
        widgets = {
            "paid_at": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"min": "1", "step": "1"}),
        }

    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)
        self.fields["invoice"].queryset = (
            Invoice.objects.filter(organization=organization)
            .select_related("customer")
            .annotate(total_paye=Sum("payments__amount"))
            if organization else Invoice.objects.none()
        )
        self.fields["invoice"].label_from_instance = lambda invoice: (
            f"{invoice.number} · {invoice.customer.name} · reste "
            f"{format_montant(max(invoice.amount - (invoice.total_paye or Decimal('0')), Decimal('0')))} FCFA"
        )

    def clean(self):
        data = super().clean()
        invoice, amount = data.get("invoice"), data.get("amount")
        paid_at = data.get("paid_at")
        if paid_at and paid_at > timezone.localdate():
            self.add_error("paid_at", "La date d’encaissement ne peut pas être dans le futur.")
        if invoice and amount:
            if self.organization and invoice.organization_id != self.organization.id:
                self.add_error("invoice", "Choisis une facture de cet espace.")
            elif amount <= 0:
                self.add_error("amount", "Le montant doit être supérieur à zéro.")
            elif amount > invoice.balance_due:
                self.add_error("amount", "Le montant dépasse le solde restant de cette facture.")
        return data


class SupplierForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = Supplier
        fields = ["name", "email", "phone", "notes"]
        labels = {
            "name": "Nom du fournisseur / de l’entreprise",
            "email": "Adresse e-mail (facultatif)",
            "phone": "Téléphone (facultatif)",
            "notes": "Note (facultatif)",
        }

    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)

    def clean_name(self):
        name = " ".join(self.cleaned_data["name"].split())
        if self.organization and Supplier.objects.filter(
            organization=self.organization, name__iexact=name
        ).exists():
            raise forms.ValidationError("Ce fournisseur existe déjà dans cet espace.")
        return name


class SupplierBillForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = SupplierBill
        fields = ["supplier", "customer", "number", "description", "issued_at", "due_at", "amount", "justificatif"]
        labels = {
            "supplier": "Fournisseur", "number": "Numéro de facture fournisseur",
            "customer": "Client / dossier associé (facultatif)",
            "description": "Objet de la facture", "issued_at": "Date de facture",
            "due_at": "Date d’échéance", "amount": "Montant total (FCFA)",
            "justificatif": "Facture originale (PDF, JPG ou PNG — 5 Mo maximum)",
        }
        widgets = {
            "issued_at": forms.DateInput(attrs={"type": "date"}),
            "due_at": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"min": "1", "step": "1"}),
            "justificatif": forms.FileInput(
                attrs={"accept": ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"}
            ),
        }

    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)
        self.fields["supplier"].queryset = Supplier.objects.filter(
            organization=organization
        ) if organization else Supplier.objects.none()
        self.fields["customer"].queryset = Customer.objects.filter(
            organization=organization
        ) if organization else Customer.objects.none()
        if self.instance.pk and self.instance.payments.exists():
            self.fields.pop("supplier")
            self.fields.pop("number")
            self.fields.pop("customer")

    def clean_number(self):
        number = self.cleaned_data["number"].strip()
        doublon = SupplierBill.objects.filter(organization=self.organization, number__iexact=number)
        if self.instance.pk:
            doublon = doublon.exclude(pk=self.instance.pk)
        if self.organization and doublon.exists():
            raise forms.ValidationError("Ce numéro de facture fournisseur est déjà utilisé.")
        return number

    def clean_justificatif(self):
        fichier = self.cleaned_data.get("justificatif")
        if not isinstance(fichier, UploadedFile):
            return fichier
        if fichier.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Le justificatif ne doit pas dépasser 5 Mo.")
        extension = fichier.name.rsplit(".", 1)[-1].lower() if "." in fichier.name else ""
        signatures = {
            "pdf": lambda contenu: contenu.startswith(b"%PDF-"),
            "jpg": lambda contenu: contenu.startswith(b"\xff\xd8\xff"),
            "jpeg": lambda contenu: contenu.startswith(b"\xff\xd8\xff"),
            "png": lambda contenu: contenu.startswith(b"\x89PNG\r\n\x1a\n"),
        }
        if extension not in signatures:
            raise forms.ValidationError("Utilise un fichier PDF, JPG ou PNG.")
        signature = fichier.read(8)
        fichier.seek(0)
        if not signatures[extension](signature):
            raise forms.ValidationError("Le contenu du fichier ne correspond pas à son extension.")
        return fichier

    def clean(self):
        data = super().clean()
        if data.get("amount") is not None and data["amount"] <= 0:
            self.add_error("amount", "Le montant doit être supérieur à zéro.")
        if self.instance.pk and data.get("amount") is not None:
            deja_paye = self.instance.payments.aggregate(total=Sum("amount"))["total"] or 0
            if data["amount"] < deja_paye:
                self.add_error(
                    "amount", f"Le montant ne peut pas être inférieur aux règlements déjà faits ({format_montant(deja_paye)} FCFA)."
                )
        if data.get("issued_at") and data.get("due_at") and data["due_at"] < data["issued_at"]:
            self.add_error("due_at", "L’échéance ne peut pas précéder la date de la facture.")
        supplier = data.get("supplier")
        if supplier and self.organization and supplier.organization_id != self.organization.id:
            self.add_error("supplier", "Choisis un fournisseur de cet espace.")
        customer = data.get("customer")
        if customer and self.organization and customer.organization_id != self.organization.id:
            self.add_error("customer", "Choisis un client de cet espace.")
        return data


class SupplierPaymentForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = SupplierPayment
        fields = ["bill", "amount", "paid_at", "mode_paiement"]
        labels = {
            "bill": "Facture à régler", "amount": "Montant payé (FCFA)",
            "paid_at": "Date de paiement", "mode_paiement": "Mode de paiement",
        }
        widgets = {
            "paid_at": forms.DateInput(attrs={"type": "date"}),
            "amount": forms.NumberInput(attrs={"min": "1", "step": "1"}),
        }

    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)
        self.fields["bill"].queryset = SupplierBill.objects.filter(
            organization=organization
        ).select_related("supplier") if organization else SupplierBill.objects.none()
        self.fields["bill"].label_from_instance = lambda bill: (
            f"{bill.number} · {bill.supplier.name} · solde {format_montant(bill.amount - (bill.payments.aggregate(total=Sum('amount'))['total'] or 0))} FCFA"
        )

    def clean(self):
        data = super().clean()
        bill, amount = data.get("bill"), data.get("amount")
        paid_at = data.get("paid_at")
        if paid_at and paid_at > timezone.localdate():
            self.add_error("paid_at", "La date de paiement ne peut pas être dans le futur.")
        if bill and amount:
            paid = bill.payments.aggregate(total=Sum("amount"))["total"] or 0
            if self.organization and bill.organization_id != self.organization.id:
                self.add_error("bill", "Choisis une facture de cet espace.")
            elif amount <= 0:
                self.add_error("amount", "Le montant doit être supérieur à zéro.")
            elif amount > bill.amount - paid:
                self.add_error("amount", "Le montant dépasse le solde restant de cette facture.")
        return data


class SubscriptionPaymentForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = SubscriptionPayment
        fields = [
            "organization", "amount", "paid_at", "method", "reference",
            "period_start", "period_end", "note",
        ]
        labels = {
            "organization": "Organisation concernée",
            "amount": "Montant encaissé (FCFA)",
            "paid_at": "Date d’encaissement",
            "method": "Moyen de paiement",
            "reference": "Référence de paiement",
            "period_start": "Début de la période couverte (facultatif)",
            "period_end": "Fin de la période couverte (facultatif)",
            "note": "Note interne (facultatif)",
        }
        widgets = {
            "paid_at": forms.DateInput(attrs={"type": "date"}),
            "period_start": forms.DateInput(attrs={"type": "date"}),
            "period_end": forms.DateInput(attrs={"type": "date"}),
            "note": forms.TextInput(attrs={"placeholder": "Ex. renouvellement mensuel"}),
        }

    def clean(self):
        cleaned_data = super().clean()
        period_start = cleaned_data.get("period_start")
        period_end = cleaned_data.get("period_end")
        if period_start and period_end and period_end < period_start:
            self.add_error("period_end", "La fin de période doit être postérieure au début.")
        return cleaned_data

class TransactionForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = Transaction
        fields = [
            "type", "mode_paiement", "description", "categorie", "customer",
            "montant", "date", "justificatif",
        ]
        labels = {
            "mode_paiement": "Mode de paiement",
            "customer": "Client / dossier associé (facultatif)",
            "justificatif": "Justificatif (PDF, JPG ou PNG — 5 Mo maximum)",
        }
        widgets = {
            "date": forms.DateInput(attrs={"type": "date"}),
            "categorie": forms.TextInput(
                attrs={"list": "transaction-categories", "autocomplete": "off"}
            ),
            "justificatif": forms.FileInput(
                attrs={"accept": ".pdf,.jpg,.jpeg,.png,application/pdf,image/jpeg,image/png"}
            ),
        }

    def __init__(self, *args, organization=None, **kwargs):
        super().__init__(*args, **kwargs)
        self.organization = organization or getattr(self.instance, "organization", None)
        self.fields["customer"].required = False
        self.fields["customer"].queryset = Customer.objects.filter(
            organization=self.organization
        ) if self.organization else Customer.objects.none()
        if self.instance.pk and self.instance.justificatif:
            self.fields["supprimer_justificatif"] = forms.BooleanField(
                required=False,
                label="Supprimer le justificatif actuel",
            )

    def clean_customer(self):
        customer = self.cleaned_data.get("customer")
        if customer and self.organization and customer.organization_id != self.organization.id:
            raise forms.ValidationError("Choisis un client de cet espace.")
        return customer

    def clean_justificatif(self):
        fichier = self.cleaned_data.get("justificatif")
        if not isinstance(fichier, UploadedFile):
            return fichier

        if fichier.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Le justificatif ne doit pas dépasser 5 Mo.")

        extension = fichier.name.rsplit(".", 1)[-1].lower() if "." in fichier.name else ""
        signatures = {
            "pdf": lambda contenu: contenu.startswith(b"%PDF-"),
            "jpg": lambda contenu: contenu.startswith(b"\xff\xd8\xff"),
            "jpeg": lambda contenu: contenu.startswith(b"\xff\xd8\xff"),
            "png": lambda contenu: contenu.startswith(b"\x89PNG\r\n\x1a\n"),
        }
        if extension not in signatures:
            raise forms.ValidationError("Utilise un fichier PDF, JPG ou PNG.")

        signature = fichier.read(8)
        fichier.seek(0)
        if not signatures[extension](signature):
            raise forms.ValidationError("Le contenu du fichier ne correspond pas à son extension.")
        return fichier


class RecurringTransactionForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = RecurringTransaction
        fields = ["type", "description", "categorie", "montant", "prochaine_date", "date_fin"]
        labels = {
            "type": "Type d’opération",
            "description": "Description",
            "categorie": "Catégorie",
            "montant": "Montant en FCFA",
            "prochaine_date": "Première échéance",
            "date_fin": "Dernière échéance (facultatif)",
        }
        widgets = {
            "prochaine_date": forms.DateInput(attrs={"type": "date"}),
            "date_fin": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        if self.instance.pk:
            self.fields["prochaine_date"].label = "Prochaine échéance"

    def clean_description(self):
        return " ".join(self.cleaned_data["description"].split())

    def clean_categorie(self):
        return " ".join(self.cleaned_data["categorie"].split())

    def clean_montant(self):
        montant = self.cleaned_data["montant"]
        if montant <= 0:
            raise forms.ValidationError("Le montant doit être supérieur à zéro.")
        return montant

    def clean(self):
        cleaned_data = super().clean()
        prochaine_date = cleaned_data.get("prochaine_date")
        date_fin = cleaned_data.get("date_fin")
        date_deja_enregistree = (
            self.instance.pk
            and prochaine_date == self.instance.prochaine_date
        )
        if (
            prochaine_date
            and prochaine_date < timezone.localdate()
            and not date_deja_enregistree
        ):
            self.add_error(
                "prochaine_date",
                "La date d’échéance doit être aujourd’hui ou à une date future.",
            )
        if prochaine_date and date_fin and date_fin < prochaine_date:
            self.add_error("date_fin", "La dernière échéance doit suivre la première.")
        return cleaned_data

    def save(self, commit=True):
        recurrence = super().save(commit=False)
        recurrence.jour_du_mois = recurrence.prochaine_date.day
        if commit:
            recurrence.save()
            self.save_m2m()
        return recurrence
from datetime import date


class BudgetForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    def __init__(self, *args, organization=None, **kwargs):
        self.organization = organization
        super().__init__(*args, **kwargs)
        if self.organization is None and self.instance.pk:
            self.organization = self.instance.organization

    class Meta:
        model = Budget
        fields = ["categorie", "periode_debut", "montant_prevu"]
        labels = {
            "categorie": "Catégorie de dépense",
            "periode_debut": "Mois concerné",
            "montant_prevu": "Budget prévu en FCFA",
        }
        widgets = {
            "periode_debut": forms.DateInput(attrs={"type": "date"}),
        }

    def clean_categorie(self):
        return " ".join(self.cleaned_data["categorie"].split())

    def clean_periode_debut(self):
        valeur = self.cleaned_data["periode_debut"]
        return date(valeur.year, valeur.month, 1)

    def clean_montant_prevu(self):
        montant = self.cleaned_data["montant_prevu"]
        if montant <= 0:
            raise forms.ValidationError("Le budget doit être supérieur à zéro.")
        return montant

    def clean(self):
        cleaned_data = super().clean()
        categorie = cleaned_data.get("categorie")
        periode_debut = cleaned_data.get("periode_debut")
        if self.organization and categorie and periode_debut:
            doublon = Budget.objects.filter(
                organization=self.organization,
                categorie__iexact=categorie,
                periode_debut=periode_debut,
            )
            if self.instance.pk:
                doublon = doublon.exclude(pk=self.instance.pk)
            if doublon.exists():
                self.add_error(
                    "periode_debut",
                    "Un budget existe déjà pour cette catégorie et ce mois.",
                )
        return cleaned_data


class FinancialObjectiveForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = FinancialObjective
        fields = ["revenue_target", "expense_limit", "net_result_target"]
        labels = {
            "revenue_target": "Objectif de recettes (FCFA)",
            "expense_limit": "Plafond de dépenses (FCFA)",
            "net_result_target": "Résultat net visé (FCFA)",
        }
        help_texts = {
            "revenue_target": "Le montant de recettes que tu souhaites atteindre.",
            "expense_limit": "Le montant maximum de dépenses à ne pas dépasser.",
            "net_result_target": "Le résultat recettes moins dépenses que tu vises.",
        }
        widgets = {
            "revenue_target": forms.NumberInput(attrs={"min": "0", "step": "1", "placeholder": "Facultatif"}),
            "expense_limit": forms.NumberInput(attrs={"min": "0", "step": "1", "placeholder": "Facultatif"}),
            "net_result_target": forms.NumberInput(attrs={"min": "0", "step": "1", "placeholder": "Facultatif"}),
        }

    def clean(self):
        donnees = super().clean()
        for champ in ("revenue_target", "expense_limit", "net_result_target"):
            valeur = donnees.get(champ)
            if valeur is not None and valeur <= 0:
                self.add_error(champ, "Saisis un montant supérieur à zéro ou laisse le champ vide.")
        return donnees

class OrganizationSettingsForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = Organization
        fields = ["name"]
        labels = {"name": "Nom de l’entreprise"}
        widgets = {
            "name": forms.TextInput(attrs={"autocomplete": "organization"}),
        }

    def clean_name(self):
        return " ".join(self.cleaned_data["name"].split())


class SoldeReferenceForm(NoBrowserAutocompleteMixin, forms.ModelForm):
    class Meta:
        model = Organization
        fields = ["solde_reference", "date_solde_reference"]
        labels = {
            "solde_reference": "Solde disponible (FCFA)",
            "date_solde_reference": "Solde constaté au",
        }
        widgets = {
            "date_solde_reference": forms.DateInput(attrs={"type": "date"}),
        }

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["solde_reference"].required = False
        self.fields["date_solde_reference"].required = False
        self.fields["solde_reference"].widget.attrs.update({
            "placeholder": "Ex. 500000",
            "step": "0.01",
        })

    def clean(self):
        cleaned_data = super().clean()
        solde = cleaned_data.get("solde_reference")
        date_solde = cleaned_data.get("date_solde_reference")
        if (solde is None) != (date_solde is None):
            raise forms.ValidationError(
                "Renseigne le montant et sa date, ou laisse les deux champs vides."
            )
        if date_solde and date_solde > timezone.localdate():
            self.add_error(
                "date_solde_reference",
                "La date du solde ne peut pas être dans le futur.",
            )
        return cleaned_data


class OrganizationInvitationForm(NoBrowserAutocompleteMixin, forms.Form):
    email = forms.EmailField(label="Adresse e-mail du membre")
    role = forms.ChoiceField(
        label="Rôle dans l’espace",
        choices=[
            (Membership.Role.ADMIN, "Administrateur — peut modifier les données"),
            (Membership.Role.TREASURER, "Trésorier / Trésorière — suivi financier et factures fournisseurs"),
            (Membership.Role.MEMBER, "Membre — consultation uniquement"),
        ],
    )

    def clean_email(self):
        return self.cleaned_data["email"].strip().lower()


class InvitationSignupForm(NoBrowserAutocompleteMixin, forms.Form):
    mot_de_passe = forms.CharField(
        label="Créer un mot de passe",
        widget=forms.PasswordInput,
    )
    confirmation = forms.CharField(
        label="Confirmer le mot de passe",
        widget=forms.PasswordInput,
    )

    def clean(self):
        donnees = super().clean()
        mot_de_passe = donnees.get("mot_de_passe")
        confirmation = donnees.get("confirmation")
        if mot_de_passe and confirmation and mot_de_passe != confirmation:
            self.add_error("confirmation", "Les deux mots de passe ne correspondent pas.")
        if mot_de_passe:
            try:
                password_validation.validate_password(mot_de_passe)
            except ValidationError as erreur:
                self.add_error("mot_de_passe", erreur)
        return donnees


class CSVImportForm(NoBrowserAutocompleteMixin, forms.Form):
    fichier = forms.FileField(
        label="Fichier CSV",
        widget=forms.ClearableFileInput(
            attrs={"accept": ".csv,text/csv"}
        ),
    )

    def clean_fichier(self):
        fichier = self.cleaned_data["fichier"]

        if not fichier.name.lower().endswith(".csv"):
            raise forms.ValidationError(
                "Sélectionne un fichier au format CSV."
            )

        if fichier.size > 5 * 1024 * 1024:
            raise forms.ValidationError(
                "Le fichier ne doit pas dépasser 5 Mo."
            )

        return fichier


class StatementUploadForm(NoBrowserAutocompleteMixin, forms.Form):
    fichier = forms.FileField(
        label="Relevé bancaire au format CSV",
        widget=forms.ClearableFileInput(attrs={"accept": ".csv,text/csv"}),
    )

    def clean_fichier(self):
        fichier = self.cleaned_data["fichier"]
        if not fichier.name.lower().endswith(".csv"):
            raise forms.ValidationError("Sélectionne un fichier au format CSV.")
        if fichier.size > 5 * 1024 * 1024:
            raise forms.ValidationError("Le fichier ne doit pas dépasser 5 Mo.")
        return fichier


class InscriptionForm(NoBrowserAutocompleteMixin, forms.Form):
    nom_entreprise = forms.CharField(
        max_length=150,
        label="Nom de l’entreprise",
    )
    email = forms.EmailField(
        max_length=150,
        label="Adresse e-mail",
    )
    mot_de_passe = forms.CharField(
        label="Mot de passe",
        widget=forms.PasswordInput,
    )
    confirmation = forms.CharField(
        label="Confirmer le mot de passe",
        widget=forms.PasswordInput,
    )
    # Piège à robots : un humain ne remplit jamais ce champ, masqué par CSS.
    site_web = forms.CharField(
        required=False,
        label="Site web",
        widget=forms.TextInput(attrs={
            "class": "champ-piege",
            "tabindex": "-1",
            "autocomplete": "off",
            "aria-hidden": "true",
        }),
    )

    def __init__(self, *args, request=None, **kwargs):
        self.request = request
        super().__init__(*args, **kwargs)

    def clean_email(self):
        email = self.cleaned_data["email"].strip().lower()
        User = get_user_model()

        deja_utilise = (
            User.objects.filter(username__iexact=email).exists()
            or User.objects.filter(email__iexact=email).exists()
        )
        if deja_utilise:
            raise ValidationError(
                "Un compte utilise déjà cette adresse e-mail."
            )

        return email

    def clean(self):
        donnees = super().clean()
        if self.cleaned_data.get("site_web"):
            raise ValidationError("Inscription impossible.")

        ip = adresse_ip(self.request)
        if inscription_bloquee(ip):
            raise ValidationError(
                "Trop d’inscriptions depuis cette connexion. Réessaie plus tard."
            )

        mot_de_passe = donnees.get("mot_de_passe")
        confirmation = donnees.get("confirmation")

        if mot_de_passe and confirmation and mot_de_passe != confirmation:
            self.add_error(
                "confirmation",
                "Les deux mots de passe ne correspondent pas.",
            )

        if mot_de_passe:
            try:
                password_validation.validate_password(mot_de_passe)
            except ValidationError as erreur:
                self.add_error("mot_de_passe", erreur)

        return donnees


class FinpilotLoginForm(LimiteConnexionMixin, AuthenticationForm):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.fields["username"].widget.attrs.pop("autofocus", None)