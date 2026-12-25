import logging
import math
import uuid
from decimal import Decimal
from django.db import transaction
from rest_framework.exceptions import ValidationError
from api.models import (
    DeliveryCharge, SalesOrder, SalesOrderItem, OrderStatusLog,
    StockMovement, ProductPackageItem, Product, ProductVariant,
    Account, JournalEntry, JournalLine,
    User, Notification, PaymentMethod, SiteSetting, PendingCheckout,
)
from api.services.notification_recipients import get_notified_users
from api.services.notification_ws import broadcast_notifications
from api.services.system_users import get_system_user
from api.utils.order_number import generate_order_number
from api.utils.journal_number import next_entry_number

from api.utils.delivery_zone import zone_of

def _delivery_charge(district: str, zone: str | None = None, weight: Decimal | None = None, address: str = '') -> Decimal:
    # The zone the customer picked wins; otherwise only Dhaka city is inside.
    resolved_zone = zone if zone in ('inside', 'outside') else zone_of(district, address)
    return DeliveryCharge.get().charge_for(resolved_zone, weight)


def _cart_weight(items) -> Decimal:
    """Sum of product.weight_kg * quantity across cart items — see the
    identical helper in checkout_service.py (this one takes dict items,
    that one CartItem model instances, otherwise the same logic). This is
    the REAL physical weight (estimated_weight_kg / what a courier is
    told) — see _chargeable_weight for what delivery is actually priced
    against."""
    return sum(
        ((i['product'].weight_kg or Decimal('0')) * i['quantity'] for i in items),
        Decimal('0'),
    )


def _all_free_delivery(items) -> bool:
    """True when every item in the cart currently has an active
    free_delivery Discount — see the identical helper in
    checkout_service.py for why this needs to be an explicit ৳0 override
    rather than relying on a 0kg _chargeable_weight lookup."""
    return bool(items) and all(i['product'].has_free_delivery() for i in items)


def _chargeable_weight(items) -> Decimal:
    """Same as _cart_weight, but an item whose product currently has an
    active free_delivery Discount has its weight excluded — see the
    identical helper in checkout_service.py for why. Relies on the caller
    having already set item['product']._channel (see checkout()/
    initiate_online_checkout() below), same as effective_price does."""
    return sum(
        (
            (i['product'].weight_kg or Decimal('0')) * i['quantity']
            for i in items if not i['product'].has_free_delivery()
        ),
        Decimal('0'),
    )

logger = logging.getLogger(__name__)


class GuestCheckoutService:

    @transaction.atomic
    def checkout(self, validated_data: dict, customer: User | None = None,
                 discount_type: str = 'NONE', discount_value: Decimal = Decimal('0'),
                 is_pos: bool = False, is_mobile_app: bool = False,
                 payment_status: str = 'UNPAID', partner_name: str = '') -> SalesOrder:
        items          = validated_data['items']
        shipping       = validated_data
        payment_method = validated_data.get('payment_method', 'COD')
        # is_pos identifies a staff POS sale unambiguously (passed by the
        # caller, never by request data); placed_via_ai is the AI chatbot's
        # own signal on the same public endpoint a real guest also uses;
        # is_mobile_app is the same idea for a guest checkout placed from
        # the Flutter app (view reads it off the X-Client-Platform header).
        # partner_name is passed only by PartnerApiService (never read off
        # request data) — an order placed by an external API partner.
        if partner_name:
            source = 'PARTNER'
        elif is_pos:
            source = 'POS'
        elif validated_data.get('placed_via_ai'):
            source = 'AI_CHATBOT'
        elif is_mobile_app:
            source = 'MOBILE_APP'
        else:
            source = 'WEBSITE'

        # Validate stock for all items. Partner orders are priced like the
        # website (same discounts) — PARTNER itself is not a discount scope.
        price_channel = 'WEBSITE' if source == 'PARTNER' else source
        for item in items:
            item['product']._channel = price_channel
            self._validate_stock(item['product'], item['quantity'], variant=item.get('variant'))

        order_number = generate_order_number()

        original_subtotal = sum((i['variant'].original_price if i.get('variant') else i['product'].original_price) * i['quantity'] for i in items)
        subtotal          = sum((i['variant'].effective_price if i.get('variant') else i['product'].effective_price) * i['quantity'] for i in items)

        # Optional staff-applied order discount (POS only) — layered on top of
        # any product-level discount, clamped so revenue can't go negative.
        # Not booked as its own ledger line: it just lowers the subtotal that
        # gets credited to Sales Revenue, same as product-level discounts do.
        extra_discount = Decimal('0')
        if discount_type == 'PERCENTAGE' and discount_value > 0:
            extra_discount = (subtotal * discount_value / 100).quantize(Decimal('0.01'))
        elif discount_type == 'FLAT' and discount_value > 0:
            extra_discount = discount_value
        extra_discount = min(extra_discount, subtotal)
        subtotal -= extra_discount

        # Promo codes are registered-customer only (see CheckoutService's
        # own checkout/_price_cart) — a guest checkout, whatever its
        # source, never gets this discount.
        mobile_app_discount_amount = Decimal('0')
        promo_code_used = ''

        discount_amount   = original_subtotal - subtotal
        apply_deliv       = validated_data.get('apply_delivery', True)
        zone              = validated_data.get('delivery_zone')
        total_weight      = _cart_weight(items)
        delivery          = Decimal('0') if (apply_deliv and _all_free_delivery(items)) else (
            _delivery_charge(shipping.get('district', ''), zone, _chargeable_weight(items), f"{shipping.get('address_bn', '')} {shipping.get('thana', '')}") if apply_deliv else Decimal('0')
        )
        free_delivery_min = SiteSetting.get().free_delivery_min_subtotal
        if apply_deliv and free_delivery_min > 0 and subtotal >= free_delivery_min:
            delivery = Decimal('0')
        grand_total       = subtotal + delivery

        # Gateway charge — public guest checkout only (POS's own in-person
        # card/mobile-money payments aren't run through an online gateway,
        # so they never carry this charge). payment_method is the specific
        # gateway code itself (e.g. 'SSLCOMMERZ'), not a generic bucket.
        gateway_charge = Decimal('0')
        if payment_method != 'COD' and not is_pos:
            method = PaymentMethod.objects.filter(code=payment_method).first()
            if method:
                gateway_charge = method.charge_for(grand_total)
        grand_total += gateway_charge
        # Round up to a whole Taka — see CheckoutService.checkout's
        # identical block for why (this domain never charges poisha).
        if payment_method != 'COD' and not is_pos:
            ceiled = Decimal(math.ceil(grand_total))
            gateway_charge += ceiled - grand_total
            grand_total = ceiled

        order = SalesOrder.objects.create(
            order_number        = order_number,
            customer            = customer,
            is_guest            = customer is None,
            guest_email         = shipping.get('email', ''),
            payment_method      = payment_method,
            payment_status      = payment_status,
            status              = 'PENDING',
            shipping_name_bn    = shipping['name_bn'],
            shipping_name_en    = shipping.get('name_en', ''),
            shipping_phone      = shipping['phone'],
            shipping_address_bn = shipping['address_bn'],
            shipping_address_en = shipping.get('address_en', ''),
            shipping_district   = shipping['district'],
            shipping_thana      = shipping['thana'],
            shipping_post_code  = shipping['post_code'],
            notes_bn            = shipping.get('notes_bn', ''),
            source                = source,
            subtotal              = subtotal,
            discount_amount       = discount_amount,
            staff_discount_amount = extra_discount,
            mobile_app_discount_amount = mobile_app_discount_amount,
            promo_code_used       = promo_code_used,
            delivery_charge       = delivery,
            estimated_weight_kg   = total_weight,
            gateway_charge_amount = gateway_charge,
            grand_total           = grand_total,
        )

        for item in items:
            variant = item.get('variant')
            unit_price = variant.effective_price if variant else item['product'].effective_price
            SalesOrderItem.objects.create(
                order                = order,
                product              = item['product'],
                product_name_bn      = item['product'].name_bn,
                product_name_en      = item['product'].name_en,
                original_unit_price  = variant.original_price if variant else item['product'].original_price,
                unit_price           = unit_price,
                quantity             = item['quantity'],
                line_total           = unit_price * item['quantity'],
                variant              = variant,
                variant_label_bn     = variant.label(True) if variant else '',
                variant_label_en     = variant.label(False) if variant else '',
            )
            # Same deferral as CheckoutService.checkout — COD (and POS,
            # which has already collected payment in person regardless of
            # payment_method) commits stock now; a public ONLINE guest
            # checkout defers to SSLCommerzService.confirm_payment so an
            # abandoned/failed payment never holds real inventory hostage.
            if payment_method in ('COD', 'MANUAL_QR') or is_pos:
                self._deduct_stock(item['product'], item['quantity'], order.id, variant=variant)

        system_user = self._get_system_user()
        OrderStatusLog.objects.create(
            order=order, from_status='', to_status='PENDING',
            changed_by=system_user,
        )

        # POS: staff already collected the payment in person before hitting
        # submit — there's no separate gateway/confirmation step coming
        # later, so this IS the moment payment is confirmed; post now.
        # Public guest checkout: an ONLINE order redirects to SSLCommerz and
        # isn't actually paid yet — deferred to SSLCommerzService.confirm_payment,
        # same reasoning as the logged-in checkout flow.
        if payment_method != 'COD' and is_pos:
            self._create_sale_journal(order)
        self._notify_admins(order, partner_name=partner_name)
        logger.info(f"Guest order created: {order.order_number} phone={order.shipping_phone}")
        return order

    @transaction.atomic
    def initiate_online_checkout(self, validated_data: dict, is_mobile_app: bool = False) -> PendingCheckout:
        """Public guest checkout's online-payment path only (never POS/AI —
        those already collect payment differently, see checkout() above).
        Mirrors CheckoutService.initiate_online_checkout: prices the cart
        and snapshots it, but creates no SalesOrder, deducts no stock, until
        SSLCommerzService.confirm_payment sees the payment actually
        succeed — so backing out of the gateway page leaves nothing
        abandoned behind."""
        items    = validated_data['items']
        shipping = validated_data
        payment_method = validated_data.get('payment_method', 'COD')
        source = 'MOBILE_APP' if is_mobile_app else 'WEBSITE'

        for item in items:
            item['product']._channel = source
            self._validate_stock(item['product'], item['quantity'], variant=item.get('variant'))

        original_subtotal = sum((i['variant'].original_price if i.get('variant') else i['product'].original_price) * i['quantity'] for i in items)
        subtotal          = sum((i['variant'].effective_price if i.get('variant') else i['product'].effective_price) * i['quantity'] for i in items)

        # Promo codes are registered-customer only — see checkout() above.
        mobile_app_discount_amount = Decimal('0')
        promo_code_used = ''

        discount_amount   = original_subtotal - subtotal
        apply_deliv       = validated_data.get('apply_delivery', True)
        zone              = validated_data.get('delivery_zone')
        total_weight      = _cart_weight(items)
        delivery          = Decimal('0') if (apply_deliv and _all_free_delivery(items)) else (
            _delivery_charge(shipping.get('district', ''), zone, _chargeable_weight(items), f"{shipping.get('address_bn', '')} {shipping.get('thana', '')}") if apply_deliv else Decimal('0')
        )
        free_delivery_min = SiteSetting.get().free_delivery_min_subtotal
        if apply_deliv and free_delivery_min > 0 and subtotal >= free_delivery_min:
            delivery = Decimal('0')
        grand_total = subtotal + delivery

        gateway_charge = Decimal('0')
        method = PaymentMethod.objects.filter(code=payment_method).first()
        if method:
            gateway_charge = method.charge_for(grand_total)
        grand_total += gateway_charge
        ceiled = Decimal(math.ceil(grand_total))
        gateway_charge += ceiled - grand_total
        grand_total = ceiled

        items_snapshot = [
            {
                'product_id':          str(item['product'].id),
                'product_name_bn':     item['product'].name_bn,
                'product_name_en':     item['product'].name_en,
                'quantity':            str(item['quantity']),
                'unit_price':          str(item['variant'].effective_price if item.get('variant') else item['product'].effective_price),
                'original_unit_price': str(item['variant'].original_price if item.get('variant') else item['product'].original_price),
                'line_total':          str((item['variant'].effective_price if item.get('variant') else item['product'].effective_price) * item['quantity']),
                'variant_id':          str(item['variant'].id) if item.get('variant') else None,
                'variant_label_bn':    item['variant'].label(True) if item.get('variant') else '',
                'variant_label_en':    item['variant'].label(False) if item.get('variant') else '',
            }
            for item in items
        ]

        pending = PendingCheckout.objects.create(
            tran_id      = f'PG-{uuid.uuid4().hex[:20].upper()}',
            user         = None,
            is_guest     = True,
            guest_email  = shipping.get('email', ''),
            payment_method = payment_method,
            source       = source,
            notes_bn     = shipping.get('notes_bn', ''),
            items_snapshot = items_snapshot,
            shipping_name_bn    = shipping['name_bn'],
            shipping_name_en    = shipping.get('name_en', ''),
            shipping_phone      = shipping['phone'],
            shipping_address_bn = shipping['address_bn'],
            shipping_address_en = shipping.get('address_en', ''),
            shipping_district   = shipping['district'],
            shipping_thana      = shipping['thana'],
            shipping_post_code  = shipping['post_code'],
            subtotal                    = subtotal,
            discount_amount             = discount_amount,
            mobile_app_discount_amount  = mobile_app_discount_amount,
            promo_code_used             = promo_code_used,
            delivery_charge             = delivery,
            estimated_weight_kg         = total_weight,
            gateway_charge_amount       = gateway_charge,
            grand_total                 = grand_total,
        )
        logger.info(f"Guest pending checkout created: {pending.tran_id} phone={shipping['phone']}")
        return pending

    # ── helpers ───────────────────────────────────────────────────────────────

    def _get_system_user(self):
        return get_system_user()

    def _validate_stock(self, product, quantity: Decimal, variant=None) -> None:
        # select_for_update() locks the Product/ProductVariant ROW itself
        # (stock_on_hand is an aggregate over StockMovement rows, not a
        # column on this row — locking it doesn't lock those movements
        # directly). That's enough to serialize concurrent checkouts ONLY
        # because every writer for this product/variant goes through this
        # same method, in the same @transaction.atomic block, before ever
        # creating a StockMovement (see checkout()/initiate_online_checkout()
        # above) — a second concurrent transaction's own select_for_update()
        # here blocks until the first commits (releasing the lock), so its
        # subsequent stock_on_hand read correctly sees the first
        # transaction's already-committed deduction instead of a stale
        # pre-deduction count. Without this, two checkouts for the last unit
        # could both read "1 in stock" and both pass.
        if product.is_package:
            for pi in ProductPackageItem.objects.filter(package=product).select_related('component', 'component_variant'):
                if pi.component_variant_id:
                    ProductVariant.objects.select_for_update().get(pk=pi.component_variant_id)
                else:
                    Product.objects.select_for_update().get(pk=pi.component_id)
                target = pi.component_variant if pi.component_variant else pi.component
                if target.stock_on_hand < pi.quantity * quantity:
                    raise ValidationError({
                        'message_bn': f'{pi.component.name_bn}: পর্যাপ্ত স্টক নেই',
                        'message_en': f'{pi.component.name_en}: Insufficient stock',
                    })
        else:
            if variant:
                ProductVariant.objects.select_for_update().get(pk=variant.pk)
            else:
                Product.objects.select_for_update().get(pk=product.pk)
            target = variant if variant else product
            if target.stock_on_hand < quantity:
                raise ValidationError({
                    'message_bn': 'পর্যাপ্ত স্টক নেই',
                    'message_en': 'Insufficient stock',
                })

    def _deduct_stock(self, product, quantity: Decimal, order_id, variant=None) -> None:
        user = self._get_system_user()
        if product.is_package:
            for pi in ProductPackageItem.objects.filter(package=product).select_related('component', 'component_variant'):
                StockMovement.objects.create(
                    product=pi.component, variant=pi.component_variant, movement_type='SALE',
                    quantity=-(pi.quantity * quantity),
                    reference_id=order_id, created_by=user,
                )
        else:
            StockMovement.objects.create(
                product=product, variant=variant, movement_type='SALE',
                quantity=-quantity, reference_id=order_id, created_by=user,
            )

    def _create_sale_journal(self, order: SalesOrder) -> None:
        user = self._get_system_user()
        if not user:
            return

        entry_number = next_entry_number()

        cogs = sum(
            item.product.cost_price * item.quantity
            for item in order.items.select_related('product')
        )

        entry = JournalEntry.objects.create(
            entry_number=entry_number, reference_type='SALE', reference_id=order.id,
            description_bn=f'গেস্ট বিক্রয় — {order.order_number}',
            description_en=f'Guest Sale — {order.order_number}',
            created_by=user, is_posted=True,
        )

        def _acct(code):
            try:
                return Account.objects.get(code=code)
            except Account.DoesNotExist:
                return None

        for code, debit, credit in [
            ('1100', order.grand_total,        Decimal('0')),
            ('4000', Decimal('0'),             order.subtotal),
            ('4200', Decimal('0'),             Decimal(str(order.delivery_charge))),
            ('2100', Decimal('0'),             order.tax_amount),
            ('5000', cogs,                     Decimal('0')),
            ('1300', Decimal('0'),             cogs),
        ]:
            acct = _acct(code)
            if acct and (debit or credit):
                JournalLine.objects.create(
                    journal_entry=entry, account=acct, debit=debit, credit=credit,
                )

    def _notify_admins(self, order: SalesOrder, partner_name: str = '') -> None:
        admins  = get_notified_users()
        amount  = f'৳{math.ceil(order.grand_total):,}'
        name_bn = order.shipping_name_bn or order.shipping_name_en or '—'
        name_en = order.shipping_name_en or order.shipping_name_bn or '—'
        is_guest = order.is_guest
        notifications = [
            Notification(
                user=admin,
                title_bn=(f'নতুন পার্টনার অর্ডার ({partner_name}) — {order.order_number}' if partner_name
                          else f'নতুন অর্ডার {"(গেস্ট) " if is_guest else ""}— {order.order_number}'),
                title_en=(f'New Partner Order ({partner_name}) — {order.order_number}' if partner_name
                          else f'New {"Guest " if is_guest else ""}Order — {order.order_number}'),
                body_bn=f'{name_bn} থেকে **{amount}** মূল্যের অর্ডার।',
                body_en=f'Order of **{amount}** from {name_en}.',
                reference_type='ORDER_CREATED',
                reference_id=str(order.legacy_uuid),
            )
            for admin in admins
        ]
        Notification.objects.bulk_create(notifications)
        broadcast_notifications(notifications)
