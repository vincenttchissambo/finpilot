"""Support utilisateur et console support superadmin."""

from django.contrib import messages
from django.contrib.auth.decorators import login_required
from django.core.paginator import Paginator
from django.http import HttpResponseForbidden
from django.shortcuts import redirect, render
from django.urls import reverse
from ..acces import membre_requis, objet_ou_404, superadmin_requis
from ..forms import SupportReplyForm, SupportTicketForm
from ..models import Membership, SupportTicket, SupportTicketMessage


@login_required
@membre_requis
def support(request):
    membership = Membership.objects.select_related("organization").get(user=request.user)

    if request.method == "GET":
        SupportTicketMessage.objects.filter(
            ticket__organization=membership.organization,
            ticket__created_by=request.user,
            sender=SupportTicketMessage.Sender.SUPPORT,
            read_by_user=False,
        ).update(read_by_user=True)

    form = SupportTicketForm()
    if request.method == "POST":
        action = request.POST.get("action")
        if action == "nouvelle_demande":
            form = SupportTicketForm(request.POST)
            if form.is_valid():
                ticket = SupportTicket.objects.create(
                    organization=membership.organization,
                    created_by=request.user,
                    category=form.cleaned_data["category"],
                    subject=form.cleaned_data["subject"],
                )
                SupportTicketMessage.objects.create(
                    ticket=ticket,
                    author=request.user,
                    sender=SupportTicketMessage.Sender.USER,
                    body=form.cleaned_data["message"],
                )
                messages.success(request, "Ta demande a été envoyée à l’assistance FINPILOT.")
                return redirect("support")
        elif action == "repondre_demande":
            ticket = objet_ou_404(
                SupportTicket,
                pk=request.POST.get("ticket_id"),
                organization=membership.organization,
                created_by=request.user,
                status__in=(SupportTicket.Status.OPEN, SupportTicket.Status.IN_PROGRESS),
            )
            reply_form = SupportReplyForm(request.POST)
            if reply_form.is_valid():
                SupportTicketMessage.objects.create(
                    ticket=ticket,
                    author=request.user,
                    sender=SupportTicketMessage.Sender.USER,
                    body=reply_form.cleaned_data["message"],
                )
                messages.success(request, "Ton message a été ajouté à la demande.")
                return redirect(f"{reverse('support')}#demande-{ticket.id}")
        else:
            return HttpResponseForbidden("Action inconnue.")

    tickets = SupportTicket.objects.filter(
        organization=membership.organization,
        created_by=request.user,
    ).prefetch_related("messages", "messages__author")
    return render(request, "core/support.html", {
        "organisation": membership.organization,
        "form": form,
        "reply_form": SupportReplyForm(),
        "tickets": tickets,
        "active_menu": "support",
    })


@superadmin_requis
def superadmin_support(request):
    if request.method == "GET":
        SupportTicketMessage.objects.filter(
            sender=SupportTicketMessage.Sender.USER,
            read_by_support=False,
        ).update(read_by_support=True)

    if request.method == "POST" and request.POST.get("action") == "repondre_ticket":
        ticket = objet_ou_404(SupportTicket, pk=request.POST.get("ticket_id"))
        nouveau_statut = request.POST.get("status", "")
        texte_reponse = request.POST.get("response", "").strip()
        if nouveau_statut not in SupportTicket.Status.values:
            messages.error(request, "Choisis un statut valide pour la demande.")
        elif len(texte_reponse) > 5000:
            messages.error(request, "La réponse ne peut pas dépasser 5 000 caractères.")
        else:
            ticket.status = nouveau_statut
            ticket.save(update_fields=["status", "updated_at"])
            if texte_reponse:
                SupportTicketMessage.objects.create(
                    ticket=ticket,
                    author=request.user,
                    sender=SupportTicketMessage.Sender.SUPPORT,
                    body=texte_reponse,
                )
                messages.success(request, "Ta réponse a été ajoutée à la conversation.")
            else:
                messages.success(request, "Le statut de la demande a été mis à jour.")
        filtre = request.POST.get("filtre_statut", "")
        url_retour = reverse("superadmin_support")
        return redirect(f"{url_retour}?statut={filtre}" if filtre else url_retour)

    statut = request.GET.get("statut", "")
    tickets = SupportTicket.objects.select_related(
        "organization", "created_by"
    ).prefetch_related("messages", "messages__author")
    if statut in SupportTicket.Status.values:
        tickets = tickets.filter(status=statut)
    page = Paginator(tickets, 20).get_page(request.GET.get("page"))
    return render(request, "core/superadmin_support.html", {
        "active_nav": "support",
        "page_obj": page,
        "statut": statut,
        "choix_statuts": SupportTicket.Status.choices,
        "demandes_ouvertes": SupportTicket.objects.exclude(
            status=SupportTicket.Status.RESOLVED
        ).count(),
        "demandes_total": SupportTicket.objects.count(),
    })
