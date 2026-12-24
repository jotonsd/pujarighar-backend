"""When a booked parcel's amount to collect goes stale.

Pathao / Carrybee / Steadfast give no API to change a parcel after it's
booked. So when an order's amount to collect changes before pickup (items
added/removed/changed, a discount, an advance payment …), the new amount is
stored on the consignment, admins get a notification + a courier-group Telegram message, and
the order page shows a banner until staff set it in the courier's merchant
panel and tick "updated" (mark_cod_updated).
"""
import logging
from decimal import ROUND_CEILING, Decimal

from django.db import transaction
from django.utils import timezone

from api.models import CourierConsignment, SalesOrder

logger = logging.getLogger(__name__)

# Before pickup only: later changes (partial delivery, returns) are settled
# with the courier their own way.
_OPEN = ('PACKED', 'ASSIGNED')


def amount_to_collect(order: SalesOrder) -> Decimal:
    # Ceiled, exactly as the courier services book it.
    return order.cod_collect_amount.quantize(Decimal('1'), rounding=ROUND_CEILING)


def flag_cod_change(order: SalesOrder) -> None:
    if order.status not in _OPEN:
        return
    c = CourierConsignment.objects.select_related('provider').filter(order_id=order.pk).first()
    if not c:
        return
    due = amount_to_collect(order)
    if due == c.cod_amount:
        if c.cod_update_amount is not None:  # edited back to what the courier has
            c.cod_update_amount = None
            c.cod_update_since = None
            c.save(update_fields=['cod_update_amount', 'cod_update_since', 'updated_at'])
        return
    if c.cod_update_amount == due:
        return
    c.cod_update_amount = due
    c.cod_update_since = c.cod_update_since or timezone.now()
    c.save(update_fields=['cod_update_amount', 'cod_update_since', 'updated_at'])
    logger.info(f'Order {order.order_number}: courier COD now stale ({c.cod_amount} -> {due})')
    transaction.on_commit(lambda: _notify(order, c, due))


def _notify(order: SalesOrder, c: CourierConsignment, due: Decimal) -> None:
    """In-app notification for admins + the courier Telegram group (not the
    main order-alerts group)."""
    from api.models import Notification
    from api.services.notification_recipients import get_notified_users
    from api.services.notification_ws import broadcast_notifications
    from api.services.telegram_service import send_courier_telegram_message
    old = f'{c.cod_amount:.0f}'
    new = f'{due:.0f}'
    courier = c.provider.name
    ref = c.tracking_code or c.consignment_id
    try:
        notifications = [
            Notification(
                user=admin,
                title_bn=f'কুরিয়ারে COD আপডেট করুন — {order.order_number}',
                title_en=f'Update COD at the courier — {order.order_number}',
                body_bn=f'{courier} এখনো ৳{old} নেবে। মার্চেন্ট প্যানেলে ({ref}) ৳{new} করুন।',
                body_en=f'{courier} will still collect ৳{old}. Change it to ৳{new} in the merchant panel ({ref}).',
                reference_type='ORDER_EDITED', reference_id=str(order.legacy_uuid),
            )
            for admin in get_notified_users()
        ]
        Notification.objects.bulk_create(notifications)
        broadcast_notifications(notifications)
        send_courier_telegram_message(
            f'⚠️ COD update needed at {courier}\n'
            f'Order: {order.order_number}\nConsignment: {ref}\n'
            f'Courier has: ৳{old}\nShould collect: ৳{new}\n'
            f'Change it in the {courier} merchant panel, then tick "Updated" on the order.'
        )
    except Exception as e:  # noqa: BLE001 — a failed ping must not break the edit
        logger.warning(f'COD update notification failed for {order.order_number}: {e}')


@transaction.atomic
def mark_cod_updated(c: CourierConsignment, user) -> CourierConsignment:
    """Staff changed it in the courier's panel: that is now what it collects."""
    c = CourierConsignment.objects.select_for_update().get(pk=c.pk)
    if c.cod_update_amount is None:
        return c
    c.cod_amount = c.cod_update_amount
    c.cod_update_amount = None
    c.cod_update_since = None
    c.save(update_fields=['cod_amount', 'cod_update_amount', 'cod_update_since', 'updated_at'])
    logger.info(f'Order {c.order.order_number}: courier COD set to {c.cod_amount} by {user.email}')
    return c
