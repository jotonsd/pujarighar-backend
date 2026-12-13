import logging
import math

from django.db import IntegrityError, transaction
from rest_framework.exceptions import ValidationError

from api.models import ApiPartner, ApiPartnerOrder, Notification, OrderStatusLog
from api.partner_api.serializers import CANCELLABLE_STATUSES
from api.services.guest_service import GuestCheckoutService
from api.services.notification_recipients import get_notified_users
from api.services.notification_ws import broadcast_notifications
from api.services.order_service import OrderService
from api.services.system_users import _get_or_create_bot_user

logger = logging.getLogger(__name__)


def partner_bot_user(partner: ApiPartner):
    """Audit actor for this partner's own actions (order placed / cancelled),
    so the admin order timeline shows the partner's name, not "System"."""
    return _get_or_create_bot_user(f'partner-{partner.pk.hex[:12]}', partner.name, partner.name)


class PartnerApiService:

    def find_existing(self, partner: ApiPartner, reference: str | None) -> ApiPartnerOrder | None:
        if not reference:
            return None
        return ApiPartnerOrder.objects.filter(partner=partner, partner_reference=reference).select_related('order').first()

    def create_order(self, partner: ApiPartner, checkout_data: dict, reference: str | None) -> tuple[ApiPartnerOrder, bool]:
        """Returns (link, created). A repeated partner_reference returns the
        order already placed for it (created=False) — safe retries."""
        existing = self.find_existing(partner, reference)
        if existing:
            return existing, False
        try:
            with transaction.atomic():
                order = GuestCheckoutService().checkout(checkout_data, partner_name=partner.name)
                link = ApiPartnerOrder.objects.create(
                    partner=partner, order=order, partner_reference=reference,
                    commission_percent=partner.commission_percent,
                )
                OrderStatusLog.objects.filter(order=order, to_status='PENDING').update(
                    changed_by=partner_bot_user(partner),
                    note_bn=f'API পার্টনার {partner.name} এর মাধ্যমে অর্ডার',
                    note_en=f'Placed via API partner {partner.name}',
                )
        except IntegrityError:
            # Two concurrent requests with the same reference — the other won.
            existing = self.find_existing(partner, reference)
            if existing:
                return existing, False
            raise
        logger.info(f'Partner order created: {order.order_number} partner={partner.name} ref={reference}')
        return link, True

    def cancel_order(self, partner: ApiPartner, link: ApiPartnerOrder, reason: str = '') -> ApiPartnerOrder:
        order = link.order
        if order.status == 'CANCELLED':
            return link
        if order.status not in CANCELLABLE_STATUSES:
            raise ValidationError({
                'message_bn': 'অর্ডারটি প্যাক/পাঠানো হয়ে গেছে, এখন বাতিল করা যাবে না। পূজারীঘরের সাথে যোগাযোগ করুন।',
                'message_en': f'Order is already {order.status.lower()} and can no longer be cancelled. Please contact PujariGhar.',
            })
        reason = (reason or '').strip()[:300]
        with transaction.atomic():
            OrderService().cancel(
                order, partner_bot_user(partner),
                note_bn=f'API পার্টনার বাতিল করেছে{": " + reason if reason else ""}',
                note_en=f'Cancelled by API partner{": " + reason if reason else ""}',
            )
        self._notify_cancel(partner, order, reason)
        link.order.refresh_from_db()
        return link

    def _notify_cancel(self, partner, order, reason):
        amount = f'৳{math.ceil(order.grand_total):,}'
        notes = [
            Notification(
                user=u,
                title_bn=f'পার্টনার অর্ডার বাতিল ({partner.name}) — {order.order_number}',
                title_en=f'Partner Order Cancelled ({partner.name}) — {order.order_number}',
                body_bn=f'**{amount}** মূল্যের অর্ডার বাতিল করা হয়েছে।' + (f' কারণ: {reason}' if reason else ''),
                body_en=f'Order of **{amount}** was cancelled.' + (f' Reason: {reason}' if reason else ''),
                reference_type='STATUS_CHANGED',
                reference_id=str(order.legacy_uuid),
            )
            for u in get_notified_users()
        ]
        Notification.objects.bulk_create(notes)
        broadcast_notifications(notes)
