from django.contrib import admin
from django.contrib.admin.forms import AdminAuthenticationForm

from .limitation import LimiteConnexionMixin
from .models import (
    ActivityLog,
    AnomalyAlert,
    Budget,
    Membership,
    Organization,
    OrganizationInvitation,
    Subscription,
    SubscriptionPayment,
    Transaction,
)


@admin.register(Organization)
class OrganizationAdmin(admin.ModelAdmin):
    list_display = ("name", "created_at", "solde_reference")
    search_fields = ("name",)
    ordering = ("-created_at",)


@admin.register(Membership)
class MembershipAdmin(admin.ModelAdmin):
    list_display = ("user", "organization", "role")
    list_filter = ("role", "organization")
    search_fields = ("user__email", "user__username", "organization__name")


@admin.register(ActivityLog)
class ActivityLogAdmin(admin.ModelAdmin):
    list_display = ("created_at", "organization", "actor", "action", "message")
    list_filter = ("action", "organization", "created_at")
    search_fields = ("message", "actor__email", "actor__username", "organization__name")
    readonly_fields = ("organization", "actor", "action", "message", "created_at")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_view_permission(self, request, obj=None):
        return request.user.is_staff


@admin.register(Transaction)
class TransactionAdmin(admin.ModelAdmin):
    list_display = ("date", "type", "description", "categorie", "montant")
    list_filter = ("type", "categorie", "date")
    search_fields = ("description", "categorie")
    ordering = ("-date",)


@admin.register(AnomalyAlert)
class AnomalyAlertAdmin(admin.ModelAdmin):
    list_display = (
        "title",
        "operation_date",
        "amount",
        "occurrences",
        "risk",
        "status",
        "active",
    )
    list_filter = ("status", "risk", "active")
    search_fields = ("title", "description", "rule_code")
@admin.register(Budget)
class BudgetAdmin(admin.ModelAdmin):
    list_display = ("categorie", "periode_debut", "montant_prevu")
    list_filter = ("periode_debut", "categorie")


@admin.register(Subscription)
class SubscriptionAdmin(admin.ModelAdmin):
    list_display = (
        "organization",
        "plan",
        "status",
        "trial_started_at",
        "trial_ends_at",
        "current_period_ends_at",
    )
    list_editable = ("status",)
    list_filter = ("status", "plan")
    search_fields = ("organization__name",)
    ordering = ("trial_ends_at",)


@admin.register(SubscriptionPayment)
class SubscriptionPaymentAdmin(admin.ModelAdmin):
    list_display = (
        "paid_at",
        "organization",
        "amount",
        "method",
        "reference",
        "recorded_by",
    )
    list_filter = ("method", "paid_at", "organization")
    search_fields = ("organization__name", "reference", "note")
    date_hierarchy = "paid_at"


@admin.register(OrganizationInvitation)
class OrganizationInvitationAdmin(admin.ModelAdmin):
    list_display = (
        "email",
        "organization",
        "role",
        "invited_by",
        "created_at",
        "expires_at",
        "accepted_at",
    )
    list_filter = ("role", "organization")
    search_fields = ("email", "organization__name")
    readonly_fields = ("token", "created_at", "accepted_at")


class FinpilotAdminLoginForm(LimiteConnexionMixin, AdminAuthenticationForm):
    """Formulaire de connexion /admin/ soumis à la même limite que le site."""


admin.site.login_form = FinpilotAdminLoginForm
