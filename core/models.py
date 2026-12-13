from django.db import models
from django.conf import settings
from django.utils import timezone
from django.db.models import Sum
from decimal import Decimal
from datetime import timedelta
import uuid


def date_fin_essai_par_defaut():
    return timezone.now() + timedelta(days=14)


def chemin_justificatif_transaction(instance, filename):
    extension = filename.rsplit(".", 1)[-1].lower() if "." in filename else ""
    extension = extension if extension in {"pdf", "jpg", "jpeg", "png"} else "dat"
    return (
        f"justificatifs/organisation_{instance.organization_id}/"
        f"{uuid.uuid4().hex}.{extension}"
    )


def chemin_justificatif_facture_fournisseur(instance, filename):
    return chemin_justificatif_transaction(instance, filename)

class Transaction(models.Model):
    class Type(models.TextChoices):
        RECETTE = "RECETTE", "Recette"
        DEPENSE = "DEPENSE", "Dépense"

    class ModePaiement(models.TextChoices):
        ESPECES = "ESPECES", "Espèces"
        VIREMENT = "VIREMENT", "Virement bancaire"
        WAVE = "WAVE", "Wave"
        ORANGE_MONEY = "ORANGE_MONEY", "Orange Money"
        CARTE = "CARTE", "Carte bancaire"
        CHEQUE = "CHEQUE", "Chèque"
        AUTRE = "AUTRE", "Autre"
        NON_PRECISE = "NON_PRECISE", "Non précisé"

    type = models.CharField(max_length=10, choices=Type.choices)
    mode_paiement = models.CharField(
        max_length=16,
        choices=ModePaiement.choices,
        default=ModePaiement.NON_PRECISE,
    )
    description = models.CharField(max_length=200)
    categorie = models.CharField(max_length=100)
    montant = models.DecimalField(max_digits=14, decimal_places=2)
    date = models.DateField()
    justificatif = models.FileField(
        upload_to=chemin_justificatif_transaction,
        null=True,
        blank=True,
    )
    cree_le = models.DateTimeField(auto_now_add=True)

    organization = models.ForeignKey(
        "Organization",
        on_delete=models.PROTECT,
        related_name="transactions",
    )
    customer = models.ForeignKey(
        "Customer",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="transactions",
    )

    recurring_rule = models.ForeignKey(
        "RecurringTransaction",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="generated_transactions",
    )
    recurrence_date = models.DateField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["recurring_rule", "recurrence_date"],
                condition=models.Q(recurring_rule__isnull=False),
                name="unique_recurring_transaction_date",
            )
        ]

    def __str__(self):
        return f"{self.get_type_display()} — {self.description}"


class Customer(models.Model):
    organization = models.ForeignKey(
        "Organization", on_delete=models.CASCADE, related_name="customers"
    )
    name = models.CharField(max_length=160)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(
            fields=["organization", "name"], name="uniq_customer_name_per_org"
        )]

    def __str__(self):
        return self.name


class Invoice(models.Model):
    organization = models.ForeignKey(
        "Organization", on_delete=models.CASCADE, related_name="invoices"
    )
    customer = models.ForeignKey(
        Customer, on_delete=models.PROTECT, related_name="invoices"
    )
    number = models.CharField(max_length=40)
    description = models.CharField(max_length=200)
    issued_at = models.DateField(default=timezone.localdate)
    due_at = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-issued_at", "-id"]
        constraints = [models.UniqueConstraint(
            fields=["organization", "number"], name="uniq_invoice_number_per_org"
        )]

    @property
    def paid_amount(self):
        return self.payments.aggregate(total=Sum("amount"))["total"] or Decimal("0")

    @property
    def balance_due(self):
        return max(self.amount - self.paid_amount, Decimal("0"))

    @property
    def status_label(self):
        if self.balance_due <= 0:
            return "Payée"
        if self.paid_amount:
            return "Partiellement payée"
        if self.due_at < timezone.localdate():
            return "En retard"
        return "À encaisser"


class InvoicePayment(models.Model):
    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="payments"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    paid_at = models.DateField(default=timezone.localdate)
    mode_paiement = models.CharField(
        max_length=16,
        choices=Transaction.ModePaiement.choices,
        default=Transaction.ModePaiement.NON_PRECISE,
    )
    transaction = models.OneToOneField(
        Transaction, on_delete=models.PROTECT, related_name="invoice_payment"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_at", "-id"]

    def __str__(self):
        return f"{self.invoice.number} — {self.amount} FCFA"


class InvoiceReminder(models.Model):
    class Channel(models.TextChoices):
        EMAIL = "email", "E-mail"
        WHATSAPP = "whatsapp", "WhatsApp"
        PHONE = "phone", "Téléphone"
        OTHER = "other", "Autre"

    invoice = models.ForeignKey(
        Invoice, on_delete=models.CASCADE, related_name="reminders"
    )
    channel = models.CharField(max_length=16, choices=Channel.choices)
    sent_at = models.DateTimeField(default=timezone.now)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
        null=True, blank=True, related_name="invoice_reminders",
    )
    note = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-sent_at", "-id"]

    def __str__(self):
        return f"Relance {self.invoice.number} · {self.get_channel_display()}"


class Supplier(models.Model):
    organization = models.ForeignKey(
        "Organization", on_delete=models.CASCADE, related_name="suppliers"
    )
    name = models.CharField(max_length=160)
    email = models.EmailField(blank=True)
    phone = models.CharField(max_length=40, blank=True)
    notes = models.CharField(max_length=255, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["name"]
        constraints = [models.UniqueConstraint(
            fields=["organization", "name"], name="uniq_supplier_name_per_org"
        )]

    def __str__(self):
        return self.name


class SupplierBill(models.Model):
    organization = models.ForeignKey(
        "Organization", on_delete=models.CASCADE, related_name="supplier_bills"
    )
    supplier = models.ForeignKey(
        Supplier, on_delete=models.PROTECT, related_name="bills"
    )
    customer = models.ForeignKey(
        Customer,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="supplier_costs",
    )
    number = models.CharField(max_length=40)
    description = models.CharField(max_length=200)
    issued_at = models.DateField(default=timezone.localdate)
    due_at = models.DateField()
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    justificatif = models.FileField(
        upload_to=chemin_justificatif_facture_fournisseur,
        null=True,
        blank=True,
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["due_at", "-issued_at", "-id"]
        constraints = [models.UniqueConstraint(
            fields=["organization", "number"], name="uniq_supplier_bill_number_org"
        )]

    def __str__(self):
        return f"{self.number} — {self.supplier.name}"


class SupplierPayment(models.Model):
    bill = models.ForeignKey(
        SupplierBill, on_delete=models.CASCADE, related_name="payments"
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    paid_at = models.DateField(default=timezone.localdate)
    mode_paiement = models.CharField(
        max_length=16,
        choices=Transaction.ModePaiement.choices,
        default=Transaction.ModePaiement.NON_PRECISE,
    )
    transaction = models.OneToOneField(
        Transaction, on_delete=models.PROTECT, related_name="supplier_payment"
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_at", "-id"]

    def __str__(self):
        return f"{self.bill.number} — {self.amount} FCFA"


class RecurringTransaction(models.Model):
    class Type(models.TextChoices):
        RECETTE = "RECETTE", "Recette"
        DEPENSE = "DEPENSE", "Dépense"

    organization = models.ForeignKey(
        "Organization",
        on_delete=models.CASCADE,
        related_name="recurring_transactions",
    )
    type = models.CharField(max_length=10, choices=Type.choices)
    description = models.CharField(max_length=200)
    categorie = models.CharField(max_length=100)
    montant = models.DecimalField(max_digits=14, decimal_places=2)
    prochaine_date = models.DateField()
    jour_du_mois = models.PositiveSmallIntegerField()
    date_fin = models.DateField(null=True, blank=True)
    active = models.BooleanField(default=True)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-active", "prochaine_date", "description"]

    def __str__(self):
        return f"{self.get_type_display()} — {self.description} — {self.prochaine_date:%m/%Y}"


class AnomalyAlert(models.Model):
    class Status(models.TextChoices):
        A_VERIFIER = "A_VERIFIER", "À vérifier"
        EN_COURS = "EN_COURS", "En cours"
        TRAITEE = "TRAITEE", "Traitée"
        ECARTEE = "ECARTEE", "Écartée"

    class Risk(models.TextChoices):
        FAIBLE = "FAIBLE", "Faible"
        MOYEN = "MOYEN", "Moyen"
        ELEVE = "ELEVE", "Élevé"

    rule_code = models.CharField(max_length=40)
    fingerprint = models.CharField(max_length=64, unique=True)
    title = models.CharField(max_length=120)
    operation_date = models.DateField()
    transaction_type = models.CharField(max_length=10)
    description = models.CharField(max_length=200)
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    occurrences = models.PositiveSmallIntegerField(default=2)
    explanation = models.TextField()
    recommendation = models.TextField()

    risk = models.CharField(
        max_length=10,
        choices=Risk.choices,
        default=Risk.MOYEN,
    )
    status = models.CharField(
        max_length=15,
        choices=Status.choices,
        default=Status.A_VERIFIER,
    )

    transactions = models.ManyToManyField(
        Transaction,
        related_name="anomaly_alerts",
    )
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    organization = models.ForeignKey(
        "Organization",
        on_delete=models.PROTECT,
        related_name="anomaly_alerts",
        
    )

    def __str__(self):
        return f"{self.title} — {self.get_status_display()}"


class ConnexionEchouee(models.Model):
    identifiant = models.CharField(max_length=254, db_index=True)
    adresse_ip = models.GenericIPAddressField(null=True, blank=True, db_index=True)
    cree_le = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-cree_le"]

    def __str__(self):
        return f"{self.identifiant} — {self.cree_le:%Y-%m-%d %H:%M}"


class InscriptionRecente(models.Model):
    adresse_ip = models.GenericIPAddressField(db_index=True)
    cree_le = models.DateTimeField(default=timezone.now, db_index=True)

    class Meta:
        ordering = ["-cree_le"]


class Budget(models.Model):
    categorie = models.CharField(max_length=100)
    periode_debut = models.DateField()
    montant_prevu = models.DecimalField(max_digits=14, decimal_places=2)
    cree_le = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "categorie", "periode_debut"],
                name="uniq_budget_categorie_periode",
            )
        ]
        ordering = ["-periode_debut", "categorie"]

    organization = models.ForeignKey(
        "Organization",
        on_delete=models.PROTECT,
        related_name="budgets",
        
    )
    def __str__(self):
        return f"{self.categorie} — {self.periode_debut:%m/%Y}"    


class FinancialObjective(models.Model):
    organization = models.ForeignKey(
        "Organization", on_delete=models.CASCADE, related_name="financial_objectives"
    )
    period_start = models.DateField()
    revenue_target = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    expense_limit = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    net_result_target = models.DecimalField(max_digits=14, decimal_places=2, null=True, blank=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="updated_financial_objectives",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-period_start"]
        constraints = [models.UniqueConstraint(
            fields=["organization", "period_start"], name="uniq_financial_objective_period_org"
        )]

    def __str__(self):
        return f"Objectifs {self.period_start:%m/%Y} — {self.organization.name}"

class Organization(models.Model):
    name = models.CharField(max_length=150)
    solde_reference = models.DecimalField(
        max_digits=14,
        decimal_places=2,
        null=True,
        blank=True,
    )
    date_solde_reference = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


class Subscription(models.Model):
    class Status(models.TextChoices):
        TRIAL = "TRIAL", "Essai gratuit"
        ACTIVE = "ACTIVE", "Actif"
        EXPIRED = "EXPIRED", "Expiré"
        CANCELED = "CANCELED", "Résilié"
        PAST_DUE = "PAST_DUE", "Paiement en retard"

    class Plan(models.TextChoices):
        STANDARD = "STANDARD", "Offre FINPILOT"

    organization = models.OneToOneField(
        Organization,
        on_delete=models.CASCADE,
        related_name="subscription",
    )
    plan = models.CharField(
        max_length=20,
        choices=Plan.choices,
        default=Plan.STANDARD,
    )
    status = models.CharField(
        max_length=12,
        choices=Status.choices,
        default=Status.TRIAL,
    )
    trial_started_at = models.DateTimeField(auto_now_add=True)
    trial_ends_at = models.DateTimeField(default=date_fin_essai_par_defaut)
    current_period_ends_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    @property
    def effective_status(self):
        if self.status == self.Status.TRIAL and timezone.now() >= self.trial_ends_at:
            return self.Status.EXPIRED
        return self.status

    def refresh_status(self):
        if self.status == self.Status.TRIAL and timezone.now() >= self.trial_ends_at:
            self.status = self.Status.EXPIRED
            self.save(update_fields=["status", "updated_at"])
        return self.status

    def __str__(self):
        return f"{self.organization} — {self.get_status_display()}"


class SubscriptionPayment(models.Model):
    class Method(models.TextChoices):
        WAVE = "WAVE", "Wave"
        ORANGE_MONEY = "ORANGE_MONEY", "Orange Money"
        BANK_TRANSFER = "BANK_TRANSFER", "Virement bancaire"
        CASH = "CASH", "Espèces"
        OTHER = "OTHER", "Autre"

    organization = models.ForeignKey(
        Organization,
        on_delete=models.PROTECT,
        related_name="subscription_payments",
    )
    amount = models.DecimalField(max_digits=14, decimal_places=2)
    paid_at = models.DateField(default=timezone.localdate)
    method = models.CharField(max_length=20, choices=Method.choices)
    reference = models.CharField(max_length=120, blank=True)
    period_start = models.DateField(null=True, blank=True)
    period_end = models.DateField(null=True, blank=True)
    note = models.CharField(max_length=255, blank=True)
    recorded_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="recorded_subscription_payments",
    )
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-paid_at", "-created_at"]
        indexes = [
            models.Index(fields=["paid_at", "organization"]),
        ]

    def __str__(self):
        return f"{self.organization} — {self.amount} FCFA — {self.paid_at:%d/%m/%Y}"


class Membership(models.Model):
    class Role(models.TextChoices):
        OWNER = "OWNER", "Propriétaire"
        ADMIN = "ADMIN", "Administrateur"
        TREASURER = "TREASURER", "Trésorier / Trésorière"
        MEMBER = "MEMBER", "Membre"

    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="memberships",
    )
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="organization_memberships",
    )
    role = models.CharField(
        max_length=10,
        choices=Role.choices,
        default=Role.MEMBER,
    )

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["organization", "user"],
                name="unique_organization_member",
            )
        ]

    def __str__(self):
        return f"{self.user} — {self.organization}"


def date_expiration_invitation():
    return timezone.now() + timedelta(days=7)


class OrganizationInvitation(models.Model):
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="invitations",
    )
    email = models.EmailField(max_length=254)
    role = models.CharField(
        max_length=10,
        choices=[
            (Membership.Role.ADMIN, "Administrateur"),
            (Membership.Role.TREASURER, "Trésorier / Trésorière"),
            (Membership.Role.MEMBER, "Membre"),
        ],
        default=Membership.Role.MEMBER,
    )
    token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        related_name="sent_organization_invitations",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(default=date_expiration_invitation)
    accepted_at = models.DateTimeField(null=True, blank=True)

    def __str__(self):
        return f"{self.email} — {self.organization}"


class ActivityLog(models.Model):
    organization = models.ForeignKey(
        Organization,
        on_delete=models.CASCADE,
        related_name="activity_logs",
    )
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="organization_activity_logs",
    )
    action = models.CharField(max_length=40)
    message = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.action} — {self.organization} — {self.created_at:%Y-%m-%d %H:%M}"


class SupportTicket(models.Model):
    class Category(models.TextChoices):
        TECHNICAL = "technical", "Problème technique"
        BILLING = "billing", "Abonnement et facturation"
        DATA = "data", "Données et import"
        QUESTION = "question", "Question sur FINPILOT"
        SUGGESTION = "suggestion", "Suggestion d’amélioration"

    class Status(models.TextChoices):
        OPEN = "open", "Ouvert"
        IN_PROGRESS = "in_progress", "En cours"
        RESOLVED = "resolved", "Résolu"

    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="support_tickets"
    )
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="support_tickets",
    )
    category = models.CharField(max_length=20, choices=Category.choices)
    subject = models.CharField(max_length=160)
    status = models.CharField(
        max_length=16, choices=Status.choices, default=Status.OPEN
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at", "-id"]

    def __str__(self):
        return f"{self.subject} — {self.organization.name}"


class SupportTicketMessage(models.Model):
    class Sender(models.TextChoices):
        USER = "user", "Utilisateur"
        SUPPORT = "support", "Assistance FINPILOT"

    ticket = models.ForeignKey(
        SupportTicket, on_delete=models.CASCADE, related_name="messages"
    )
    author = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="support_ticket_messages",
    )
    sender = models.CharField(max_length=10, choices=Sender.choices)
    body = models.TextField(max_length=5000)
    read_by_user = models.BooleanField(default=False)
    read_by_support = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["created_at", "id"]

    def __str__(self):
        return f"Message {self.ticket_id} — {self.get_sender_display()}"


class BankStatement(models.Model):
    organization = models.ForeignKey(
        Organization, on_delete=models.CASCADE, related_name="bank_statements"
    )
    file_name = models.CharField(max_length=255)
    file_hash = models.CharField(max_length=64)
    imported_at = models.DateTimeField(auto_now_add=True)
    line_count = models.PositiveIntegerField(default=0)

    class Meta:
        ordering = ["-imported_at", "-id"]
        constraints = [models.UniqueConstraint(
            fields=["organization", "file_hash"], name="uniq_statement_file_per_org"
        )]

    def __str__(self):
        return f"{self.file_name} — {self.organization.name}"


class BankStatementLine(models.Model):
    statement = models.ForeignKey(
        BankStatement, on_delete=models.CASCADE, related_name="lines"
    )
    row_number = models.PositiveIntegerField()
    operation_date = models.DateField()
    description = models.CharField(max_length=255)
    reference = models.CharField(max_length=120, blank=True)
    amount_signed = models.DecimalField(max_digits=14, decimal_places=2)
    transaction = models.OneToOneField(
        Transaction,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="reconciled_statement_line",
    )
    ignored = models.BooleanField(default=False)

    class Meta:
        ordering = ["operation_date", "row_number"]
        constraints = [models.UniqueConstraint(
            fields=["statement", "row_number"], name="uniq_statement_row_number"
        )]

    @property
    def operation_type(self):
        return Transaction.Type.RECETTE if self.amount_signed >= 0 else Transaction.Type.DEPENSE

    @property
    def absolute_amount(self):
        return abs(self.amount_signed)

    @property
    def status_label(self):
        if self.transaction_id:
            return "Rapprochée"
        if self.ignored:
            return "Ignorée"
        return "À rapprocher"

    def __str__(self):
        return f"{self.operation_date:%d/%m/%Y} — {self.description} — {self.amount_signed}"
