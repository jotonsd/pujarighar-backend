"""API partner commission.

A partner earns `commission_percent` of an order's PRODUCT subtotal (after
discounts, excluding the delivery charge) once the order is delivered.

`sync_commission(order, user)` is idempotent: it works out what SHOULD be
booked for the order right now and posts only the difference as a journal
entry, so it is safe to call after any status change:

    PENDING … ON_THE_WAY   → 0 (not earned yet)
    DELIVERED / EXCHANGED  → subtotal × %
    PARTIALLY_DELIVERED    → (subtotal − value of returned items) × %
    RETURNED / CANCELLED   → 0 (anything booked is reversed)

Accrual:  Dr 6360 Partner Commission Expense / Cr 2270 Partner Commission Payable
Reversal: the mirror image.
Payout:   Dr 2270 / Cr 1000 Cash (or 1050 Bank) — see post_payout_journal().
"""
import logging
from decimal import ROUND_HALF_UP, Decimal

from django.db.models import Sum
from django.utils import timezone

from api.models import (
    Account, ApiPartnerOrder, ApiPartnerPayout, JournalEntry, JournalLine, SalesOrder, StockMovement,
)
from api.utils.journal_number import next_entry_number

logger = logging.getLogger(__name__)

EXPENSE_ACCOUNT = '6360'
PAYABLE_ACCOUNT = '2270'
EARNED_STATUSES = ('DELIVERED', 'PARTIALLY_DELIVERED', 'EXCHANGED')
PENDING_STATUSES = ('PENDING', 'CONFIRMED', 'PACKED', 'ASSIGNED', 'PICKED', 'RIDER_ASSIGNED', 'ON_THE_WAY')
_CENT = Decimal('0.01')


def _q(v) -> Decimal:
    return Decimal(str(v or 0)).quantize(_CENT, rounding=ROUND_HALF_UP)


def _returned_value(order: SalesOrder) -> Decimal:
    """Value of items returned on a partially delivered order, priced at the
    order line's unit price (same as OrderService.partial_deliver uses)."""
    prices = {(i.product_id, i.variant_id): i.unit_price for i in order.items.all()}
    total = Decimal('0')
    for m in StockMovement.objects.filter(reference_id=order.id, movement_type='RETURN'):
        total += prices.get((m.product_id, m.variant_id), Decimal('0')) * Decimal(str(m.quantity))
    return total


def commission_base(order: SalesOrder) -> Decimal:
    base = Decimal(str(order.subtotal or 0))
    if order.status == 'PARTIALLY_DELIVERED':
        base -= _returned_value(order)
    return max(Decimal('0'), base)


def expected_commission(link: ApiPartnerOrder) -> Decimal:
    if link.order.status not in EARNED_STATUSES:
        return Decimal('0.00')
    return _q(commission_base(link.order) * Decimal(str(link.commission_percent)) / 100)


def estimated_commission(link: ApiPartnerOrder) -> Decimal:
    """What the partner will earn if a still-open order is delivered."""
    return _q(Decimal(str(link.order.subtotal or 0)) * Decimal(str(link.commission_percent)) / 100)


def _acct(code):
    return Account.objects.filter(code=code).first()


def _post(reference_type, reference_id, desc_bn, desc_en, lines, user):
    entry = JournalEntry.objects.create(
        entry_number=next_entry_number(), reference_type=reference_type, reference_id=str(reference_id),
        description_bn=desc_bn, description_en=desc_en, created_by=user, is_posted=True,
    )
    for code, debit, credit in lines:
        acct = _acct(code)
        if acct and (debit or credit):
            JournalLine.objects.create(journal_entry=entry, account=acct, debit=debit, credit=credit)
    return entry


def sync_commission(order: SalesOrder, user) -> None:
    """Bring the booked commission for a partner order in line with its
    current status. No-op for non-partner orders."""
    if order.source != 'PARTNER':
        return
    link = ApiPartnerOrder.objects.select_related('partner', 'order').filter(order_id=order.id).first()
    if not link:
        return
    link.order = order
    target = expected_commission(link)
    booked = _q(link.commission_amount)
    delta = target - booked
    if delta == 0:
        return
    name = link.partner.name
    if delta > 0:
        _post('PARTNER_COMMISSION', order.id,
              f'API পার্টনার কমিশন — {name} — {order.order_number}',
              f'API partner commission — {name} — {order.order_number}',
              [(EXPENSE_ACCOUNT, delta, Decimal('0')), (PAYABLE_ACCOUNT, Decimal('0'), delta)], user)
    else:
        amt = -delta
        _post('PARTNER_COMMISSION', order.id,
              f'API পার্টনার কমিশন বাতিল — {name} — {order.order_number}',
              f'API partner commission reversed — {name} — {order.order_number}',
              [(PAYABLE_ACCOUNT, amt, Decimal('0')), (EXPENSE_ACCOUNT, Decimal('0'), amt)], user)
    link.commission_amount = target
    link.commission_earned_at = timezone.now() if target > 0 else None
    link.save(update_fields=['commission_amount', 'commission_earned_at', 'updated_at'])
    logger.info(f'Partner commission {order.order_number}: {booked} → {target} ({name})')


def post_payout_journal(payout: ApiPartnerPayout, user, reverse: bool = False) -> None:
    cash_acct = '1000' if payout.method == 'CASH' else '1050'
    amt = _q(payout.amount)
    name = payout.partner.name
    if not reverse:
        lines = [(PAYABLE_ACCOUNT, amt, Decimal('0')), (cash_acct, Decimal('0'), amt)]
        bn, en = f'API পার্টনার কমিশন পরিশোধ — {name}', f'API partner commission payout — {name}'
    else:
        lines = [(cash_acct, amt, Decimal('0')), (PAYABLE_ACCOUNT, Decimal('0'), amt)]
        bn, en = f'API পার্টনার কমিশন পরিশোধ বাতিল — {name}', f'API partner commission payout reversed — {name}'
    _post('PARTNER_PAYOUT', payout.id, bn, en, lines, user)


def partner_summary(partner) -> dict:
    """Totals for one partner: earned (booked), paid, due, and pending
    (estimated on orders not delivered yet)."""
    links = ApiPartnerOrder.objects.filter(partner=partner).select_related('order')
    earned = _q(links.aggregate(s=Sum('commission_amount'))['s'])
    paid = _q(ApiPartnerPayout.objects.filter(partner=partner).aggregate(s=Sum('amount'))['s'])
    pending = sum((estimated_commission(l) for l in links if l.order.status in PENDING_STATUSES), Decimal('0.00'))
    return {
        'commission_percent': str(partner.commission_percent),
        'earned': str(earned),
        'paid': str(paid),
        'due': str(_q(earned - paid)),
        'pending': str(_q(pending)),
    }
