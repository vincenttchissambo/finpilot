from .models import SupportTicketMessage


def support_notifications(request):
    unread_support_messages = 0
    unread_user_messages = 0
    user = getattr(request, "user", None)
    if user is not None and user.is_authenticated:
        unread_support_messages = SupportTicketMessage.objects.filter(
            ticket__created_by=user,
            sender=SupportTicketMessage.Sender.SUPPORT,
            read_by_user=False,
        ).count()
        if user.is_superuser:
            unread_user_messages = SupportTicketMessage.objects.filter(
                sender=SupportTicketMessage.Sender.USER,
                read_by_support=False,
            ).count()
    return {
        "support_unread_count": unread_support_messages,
        "support_incoming_count": unread_user_messages,
    }
