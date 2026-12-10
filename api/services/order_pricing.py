"""Itemised, hand-checkable price breakdown for a sales order.

Same rules as the website's ``orderPriceBreakdown`` (frontend/src/lib/
orderPricing.ts) and the mobile app's ``OrderPriceBreakdown``
(order_model.dart), so the challan/invoice, website, admin and app always
show identical rows:

    regular price - product discount = subtotal (sum of the item lines)
    subtotal - first-order - promo - special discount
        + delivery + tax + gateway - cashback (+/- adjustment) = grand total

Every amount is whole taka, rounded UP (no paisa anywhere). Rounding each row
on its own could leave the rows ৳1 off the rounded-up total, so a leftover of
up to ৳2 is taken out of the largest extra discount (else the gateway charge,
then delivery); anything larger, or with nowhere to go, is shown as an
explicit adjustment row. The rows printed always add up exactly.

``order.discount_amount`` lumps every discount together and ``order.subtotal``
is already net of the extra (non-product) discounts, so they are not used
directly; the staff/special discount is recovered as the gap.
"""
from dataclasses import dataclass
from decimal import ROUND_CEILING, ROUND_HALF_UP, Decimal


def _d(value) -> Decimal:
    try:
        return Decimal(str(value if value is not None else 0))
    except Exception:
        return Decimal('0')


def ceil_taka(value) -> int:
    """Round up to whole taka, via paisa so float noise can't add a taka."""
    paisa = _d(value).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    return int(paisa.quantize(Decimal('1'), rounding=ROUND_CEILING))


def unit_regular(item) -> Decimal:
    """The snapshotted pre-discount unit price, never below what was charged."""
    unit = _d(item.unit_price)
    orig = _d(item.original_unit_price) if item.original_unit_price else unit
    return max(orig, unit)


def line_charged(item) -> int:
    return ceil_taka(item.line_total)


def line_regular(item) -> int:
    return max(ceil_taka(unit_regular(item) * _d(item.quantity)), line_charged(item))


@dataclass
class OrderPriceBreakdown:
    regular_total: int
    product_discount: int
    items_total: int
    first_order_discount: int
    promo_discount: int
    promo_code: str
    special_discount: int
    delivery: int
    tax: int
    gateway_charge: int
    cashback_used: int
    adjustment: int
    grand_total: int

    @property
    def total_savings(self) -> int:
        return self.product_discount + self.first_order_discount + self.promo_discount + self.special_discount


def order_price_breakdown(order, items=None) -> OrderPriceBreakdown:
    items = list(items if items is not None else order.items.all())
    regular = sum(line_regular(i) for i in items)
    charged = sum(line_charged(i) for i in items)
    raw_items = sum((_d(i.line_total) for i in items), Decimal('0'))

    first_raw = _d(getattr(order, 'first_order_discount_amount', 0))
    promo_raw = _d(getattr(order, 'mobile_app_discount_amount', 0))
    first = ceil_taka(first_raw)
    promo = ceil_taka(promo_raw)
    special_raw = raw_items - first_raw - promo_raw - _d(order.subtotal)
    special = ceil_taka(special_raw) if special_raw > Decimal('0.004') else 0
    delivery = ceil_taka(order.delivery_charge)
    tax = ceil_taka(getattr(order, 'tax_amount', 0))
    gateway = ceil_taka(getattr(order, 'gateway_charge_amount', 0))
    cashback = ceil_taka(getattr(order, 'cashback_used', 0))
    grand = ceil_taka(order.grand_total)

    diff = grand - (charged - first - promo - special + delivery + tax + gateway - cashback)
    adjustment = 0
    # Only a rounding leftover (a taka or two) is folded into a row; a real
    # mismatch in stored figures is always shown as its own adjustment row.
    if abs(diff) > 2:
        adjustment = diff
    elif diff:
        if special > 0 and special >= first and special >= promo and special - diff >= 0:
            special -= diff
        elif first > 0 and first >= promo and first - diff >= 0:
            first -= diff
        elif promo > 0 and promo - diff >= 0:
            promo -= diff
        elif gateway > 0 and gateway + diff >= 0:
            gateway += diff
        elif delivery > 0 and delivery + diff >= 0:
            delivery += diff
        else:
            adjustment = diff

    return OrderPriceBreakdown(
        regular_total=regular,
        product_discount=regular - charged,
        items_total=charged,
        first_order_discount=first,
        promo_discount=promo,
        promo_code=getattr(order, 'promo_code_used', '') or '',
        special_discount=special,
        delivery=delivery,
        tax=tax,
        gateway_charge=gateway,
        cashback_used=cashback,
        adjustment=adjustment,
        grand_total=grand,
    )
