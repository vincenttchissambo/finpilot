"""Console d’administration globale."""

from datetime import timedelta
from decimal import Decimal
from django.contrib.auth import get_user_model
from django.core.paginator import Paginator
from django.db.models import Count, Q, Sum
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from ..acces import superadmin_requis
from ..forms import SubscriptionPaymentForm
from ..models import ActivityLog, AnomalyAlert, Budget, Membership, Organization, OrganizationInvitation, Subscription, SubscriptionPayment, Transaction


@superadmin_requis
def superadmin_dashboard(request):
    utilisateur_model = get_user_model()
    maintenant = timezone.now()
    aujourd_hui = timezone.localdate()
    date_30_jours = maintenant - timedelta(days=30)
    date_7_jours = maintenant + timedelta(days=7)

    formulaire_encaissement = SubscriptionPaymentForm()
    if request.method == "POST" and request.POST.get("action") == "enregistrer_encaissement":
        formulaire_encaissement = SubscriptionPaymentForm(request.POST)
        if formulaire_encaissement.is_valid():
            encaissement = formulaire_encaissement.save(commit=False)
            encaissement.recorded_by = request.user
            encaissement.save()
            return redirect(
                f"{reverse('superadmin_dashboard')}?encaissement_enregistre=1"
            )

    paiements = SubscriptionPayment.objects.select_related(
        "organization", "recorded_by"
    )
    total_encaisse = (
        paiements.aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    encaisse_ce_mois = (
        paiements.filter(
            paid_at__year=aujourd_hui.year,
            paid_at__month=aujourd_hui.month,
        ).aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    encaisse_cette_annee = (
        paiements.filter(paid_at__year=aujourd_hui.year)
        .aggregate(total=Sum("amount"))["total"] or Decimal("0")
    )
    encaissements_recents = paiements.order_by("-paid_at", "-created_at")[:10]

    nombre_utilisateurs = utilisateur_model.objects.count()
    utilisateurs_actifs = utilisateur_model.objects.filter(is_active=True).count()
    nouveaux_utilisateurs = utilisateur_model.objects.filter(
        date_joined__gte=date_30_jours
    ).count()
    nombre_organisations = Organization.objects.count()
    nouvelles_organisations = Organization.objects.filter(
        created_at__gte=date_30_jours
    ).count()
    abonnements = Subscription.objects.select_related("organization")
    essais_actifs = abonnements.filter(
        status=Subscription.Status.TRIAL,
        trial_ends_at__gt=maintenant,
    ).count()
    abonnements_actifs = abonnements.filter(
        status=Subscription.Status.ACTIVE
    ).count()
    essais_expires = abonnements.filter(
        status=Subscription.Status.TRIAL,
        trial_ends_at__lte=maintenant,
    ).count()
    abonnements_expires = abonnements.filter(
        status=Subscription.Status.EXPIRED
    ).count() + essais_expires
    abonnements_resilies = abonnements.filter(
        status=Subscription.Status.CANCELED
    ).count()
    paiements_en_retard = abonnements.filter(
        status=Subscription.Status.PAST_DUE
    ).count()
    essais_a_terminer = abonnements.filter(
        status=Subscription.Status.TRIAL,
        trial_ends_at__gt=maintenant,
        trial_ends_at__lte=date_7_jours,
    )
    essais_bientot_termines_count = essais_a_terminer.count()
    essais_bientot_termines = list(
        essais_a_terminer.order_by("trial_ends_at")[:8]
    )
    for abonnement in essais_bientot_termines:
        abonnement.jours_restants = max(
            (abonnement.trial_ends_at.date() - timezone.localdate()).days,
            0,
        )

    mois_francais = [
        "Janv.", "Févr.", "Mars", "Avr.", "Mai", "Juin",
        "Juil.", "Août", "Sept.", "Oct.", "Nov.", "Déc.",
    ]
    encaissements_par_mois = []
    for decalage in range(-5, 1):
        index = aujourd_hui.year * 12 + aujourd_hui.month - 1 + decalage
        annee, mois_zero = divmod(index, 12)
        mois = mois_zero + 1
        total_mois = (
            paiements.filter(paid_at__year=annee, paid_at__month=mois)
            .aggregate(total=Sum("amount"))["total"] or Decimal("0")
        )
        encaissements_par_mois.append({
            "label": mois_francais[mois - 1],
            "annee": annee,
            "total": total_mois,
        })
    maximum_encaissement_mois = max(
        (ligne["total"] for ligne in encaissements_par_mois),
        default=Decimal("0"),
    )
    for ligne in encaissements_par_mois:
        ligne["hauteur"] = (
            max(int(ligne["total"] / maximum_encaissement_mois * 100), 2)
            if maximum_encaissement_mois else 0
        )
    croissance = []
    for decalage in range(-5, 1):
        index = maintenant.year * 12 + maintenant.month - 1 + decalage
        annee, mois_zero = divmod(index, 12)
        mois = mois_zero + 1
        croissance.append({
            "label": f"{mois_francais[mois - 1]} {annee}",
            "utilisateurs": utilisateur_model.objects.filter(
                date_joined__year=annee,
                date_joined__month=mois,
            ).count(),
            "organisations": Organization.objects.filter(
                created_at__year=annee,
                created_at__month=mois,
            ).count(),
        })
    maximum_croissance = max(
        [
            valeur
            for mois in croissance
            for valeur in (mois["utilisateurs"], mois["organisations"])
        ],
        default=0,
    )
    for mois in croissance:
        mois["utilisateurs_pct"] = (
            int(mois["utilisateurs"] / maximum_croissance * 100)
            if maximum_croissance else 0
        )
        mois["organisations_pct"] = (
            int(mois["organisations"] / maximum_croissance * 100)
            if maximum_croissance else 0
        )

    organisations_recentes = []
    for organisation in Organization.objects.order_by("-created_at")[:8]:
        abonnement = Subscription.objects.filter(
            organization=organisation
        ).first()
        if abonnement:
            abonnement.dashboard_status_label = (
                "Expiré"
                if (
                    abonnement.status == Subscription.Status.TRIAL
                    and abonnement.trial_ends_at <= maintenant
                )
                else abonnement.get_status_display()
            )
            abonnement.dashboard_status_slug = (
                "expired"
                if abonnement.dashboard_status_label == "Expiré"
                else abonnement.status.lower()
            )
        proprietaire = Membership.objects.filter(
            organization=organisation,
            role=Membership.Role.OWNER,
        ).select_related("user").first()
        organisations_recentes.append({
            "organisation": organisation,
            "abonnement": abonnement,
            "proprietaire": proprietaire.user if proprietaire else None,
            "membres": Membership.objects.filter(
                organization=organisation
            ).count(),
        })

    repartition_abonnements = [
        {"label": "Essai en cours", "nombre": essais_actifs, "classe": "trial"},
        {"label": "Actif", "nombre": abonnements_actifs, "classe": "active"},
        {"label": "Paiement en retard", "nombre": paiements_en_retard, "classe": "past-due"},
        {"label": "Expiré", "nombre": abonnements_expires, "classe": "expired"},
        {"label": "Résilié", "nombre": abonnements_resilies, "classe": "canceled"},
    ]
    nombre_abonnements = abonnements.count()

    return render(request, "core/superadmin_dashboard.html", {
        "date_actuelle": aujourd_hui,
        "formulaire_encaissement": formulaire_encaissement,
        "encaissement_enregistre": request.GET.get("encaissement_enregistre") == "1",
        "total_encaisse": total_encaisse,
        "encaisse_ce_mois": encaisse_ce_mois,
        "encaisse_cette_annee": encaisse_cette_annee,
        "encaissements_recents": encaissements_recents,
        "encaissements_par_mois": encaissements_par_mois,
        "nombre_utilisateurs": nombre_utilisateurs,
        "utilisateurs_actifs": utilisateurs_actifs,
        "nouveaux_utilisateurs": nouveaux_utilisateurs,
        "nombre_organisations": nombre_organisations,
        "nouvelles_organisations": nouvelles_organisations,
        "essais_actifs": essais_actifs,
        "abonnements_actifs": abonnements_actifs,
        "paiements_en_retard": paiements_en_retard,
        "abonnements_expires": abonnements_expires,
        "abonnements_resilies": abonnements_resilies,
        "nombre_abonnements": nombre_abonnements,
        "abonnements_sans_organisation": max(
            nombre_organisations - nombre_abonnements, 0
        ),
        "invitations_en_attente": OrganizationInvitation.objects.filter(
            accepted_at__isnull=True,
            expires_at__gt=maintenant,
        ).count(),
        "nombre_transactions": Transaction.objects.count(),
        "nombre_budgets": Budget.objects.count(),
        "nombre_alertes_actives": AnomalyAlert.objects.filter(active=True).count(),
        "essais_bientot_termines": essais_bientot_termines,
        "essais_bientot_termines_count": essais_bientot_termines_count,
        "croissance": croissance,
        "organisations_recentes": organisations_recentes,
        "utilisateurs_recents": utilisateur_model.objects.order_by(
            "-date_joined"
        )[:8],
        "activites_recentes": ActivityLog.objects.select_related(
            "organization", "actor"
        ).order_by("-created_at")[:8],
        "repartition_abonnements": repartition_abonnements,
        "admin_users_url": reverse("superadmin_utilisateurs"),
        "admin_organisations_url": reverse("superadmin_organisations"),
        "admin_abonnements_url": reverse("superadmin_abonnements"),
        "active_nav": "dashboard",
    })


@superadmin_requis
def superadmin_utilisateurs(request):
    utilisateur_model = get_user_model()
    recherche = request.GET.get("q", "").strip()
    statut = request.GET.get("statut", "")
    utilisateurs = utilisateur_model.objects.annotate(
        nombre_organisations=Count("organization_memberships", distinct=True)
    ).order_by("-date_joined")
    if recherche:
        utilisateurs = utilisateurs.filter(
            Q(username__icontains=recherche)
            | Q(email__icontains=recherche)
            | Q(first_name__icontains=recherche)
            | Q(last_name__icontains=recherche)
        )
    if statut == "actif":
        utilisateurs = utilisateurs.filter(is_active=True)
    elif statut == "inactif":
        utilisateurs = utilisateurs.filter(is_active=False)
    page = Paginator(utilisateurs, 20).get_page(request.GET.get("page"))
    return render(request, "core/superadmin_utilisateurs.html", {
        "active_nav": "users",
        "page_obj": page,
        "recherche": recherche,
        "statut": statut,
        "total_utilisateurs": utilisateur_model.objects.count(),
        "utilisateurs_actifs": utilisateur_model.objects.filter(is_active=True).count(),
    })


@superadmin_requis
def superadmin_organisations(request):
    recherche = request.GET.get("q", "").strip()
    organisations = Organization.objects.annotate(
        nombre_membres=Count("memberships", distinct=True)
    ).select_related("subscription").prefetch_related("memberships__user").order_by("-created_at")
    if recherche:
        organisations = organisations.filter(
            Q(name__icontains=recherche)
            | Q(memberships__user__email__icontains=recherche)
            | Q(memberships__user__username__icontains=recherche)
        ).distinct()
    page = Paginator(organisations, 20).get_page(request.GET.get("page"))
    for organisation in page.object_list:
        proprietaire = next(
            (membre.user for membre in organisation.memberships.all()
             if membre.role == Membership.Role.OWNER),
            None,
        )
        organisation.proprietaire = proprietaire
        organisation.abonnement_espace = getattr(organisation, "subscription", None)
        if organisation.abonnement_espace:
            abonnement_org = organisation.abonnement_espace
            abonnement_org.dashboard_status_label = (
                "Expiré"
                if abonnement_org.status == Subscription.Status.TRIAL
                and abonnement_org.trial_ends_at <= timezone.now()
                else abonnement_org.get_status_display()
            )
            abonnement_org.dashboard_status_slug = (
                "expired"
                if abonnement_org.dashboard_status_label == "Expiré"
                else abonnement_org.status.lower()
            )
    return render(request, "core/superadmin_organisations.html", {
        "active_nav": "organisations",
        "page_obj": page,
        "recherche": recherche,
        "total_organisations": Organization.objects.count(),
        "organisations_avec_abonnement": Subscription.objects.count(),
    })


@superadmin_requis
def superadmin_abonnements(request):
    recherche = request.GET.get("q", "").strip()
    statut = request.GET.get("statut", "")
    abonnements = Subscription.objects.select_related("organization").order_by("-created_at")
    if recherche:
        abonnements = abonnements.filter(organization__name__icontains=recherche)
    valid_statuses = {choice[0] for choice in Subscription.Status.choices}
    if statut == Subscription.Status.TRIAL:
        abonnements = abonnements.filter(
            status=Subscription.Status.TRIAL,
            trial_ends_at__gt=timezone.now(),
        )
    elif statut == Subscription.Status.EXPIRED:
        abonnements = abonnements.filter(
            Q(status=Subscription.Status.EXPIRED)
            | Q(status=Subscription.Status.TRIAL, trial_ends_at__lte=timezone.now())
        )
    elif statut in valid_statuses:
        abonnements = abonnements.filter(status=statut)
    page = Paginator(abonnements, 20).get_page(request.GET.get("page"))
    for abonnement in page.object_list:
        abonnement.dashboard_status_label = (
            "Expiré"
            if abonnement.status == Subscription.Status.TRIAL
            and abonnement.trial_ends_at <= timezone.now()
            else abonnement.get_status_display()
        )
        abonnement.dashboard_status_slug = (
            "expired"
            if abonnement.dashboard_status_label == "Expiré"
            else abonnement.status.lower()
        )
    return render(request, "core/superadmin_abonnements.html", {
        "active_nav": "subscriptions",
        "page_obj": page,
        "recherche": recherche,
        "statut": statut,
        "choix_statuts": Subscription.Status.choices,
        "total_abonnements": Subscription.objects.count(),
        "abonnements_actifs_liste": Subscription.objects.filter(status=Subscription.Status.ACTIVE).count(),
        "essais_actifs_liste": Subscription.objects.filter(
            status=Subscription.Status.TRIAL,
            trial_ends_at__gt=timezone.now(),
        ).count(),
    })
