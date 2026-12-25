import logging
import math
import uuid
from decimal import Decimal
from django.db import transaction
from rest_framework.exceptions import ValidationError
from api.models import (
    Cart, CashbackTier, DeliveryCharge, Product, ProductVariant, SalesOrder, SalesOrderItem, OrderStatusLog,
    StockMovement, ProductPackageItem,
    ShippingAddress, Notification, SiteSetting, PaymentMethod, PendingCheckout,
)
from api.services.promo_service import validate_promo_code, redeem_promo_code
from api.services.notification_recipients import get_notified_users
from api.services.notification_ws import broadcast_notification, broadcast_notifications
from api.services.push_service import send_push_to_user
from api.utils.order_number import generate_order_number

from api.utils.delivery_zone import zone_of

def _delivery_charge(district: str, zone: str | None = None, weight: Decimal | None = None, address: str = '') -> Decimal:
    # The zone the customer picked wins; otherwise only Dhaka city is inside.
    resolved_zone = zone if zone in ('inside', 'outside') else zone_of(district, address)
    return DeliveryCharge.get().charge_for(resolved_zone, weight)


def _cart_weight(items) -> Decimal:
    """Sum of product.weight_kg * quantity across cart items — items without
    a weight set contribute 0, so this only affects pricing once weight
    brackets are actually configured (DeliveryCharge.charge_for falls back
    to the flat zone rate when none are). This is the REAL physical weight
    — used for estimated_weight_kg and whatever we tell a courier — not
    what the customer is actually charged delivery for; see
    _chargeable_weight for that."""
    return sum(((i.product.weight_kg or Decimal('0')) * i.quantity for i in items), Decimal('0'))


def _all_free_delivery(items) -> bool:
    """True when every item in the cart currently has an active
    free_delivery Discount — the weight-exclusion _chargeable_weight does
    isn't enough on its own to make this genuinely free: DeliveryCharge's
    configured tiers can have a nonzero base bracket (e.g. ৳70 for
    0–0.2kg), so a 0kg lookup doesn't necessarily return ৳0. This is the
    explicit override for "nothing in this cart costs anything to ship" —
    _delivery_charge is skipped entirely rather than looked up at 0kg.
    Relies on the caller having already set item.product._channel."""
    return bool(items) and all(i.product.has_free_delivery() for i in items)


def _chargeable_weight(items) -> Decimal:
    """Same as _cart_weight, but an item whose product currently has an
    active free_delivery Discount (see Product.has_free_delivery — scope/
    channel and date-range aware, same discount effective_price reads)
    has its weight excluded — its own weight shouldn't inflate the
    bracket that DeliveryCharge.charge_for() looks up, since the whole
    point of that flag is that it doesn't cost the customer anything to
    ship. Other, non-free items in the same cart are unaffected and still
    charged normally for their own weight. See _all_free_delivery for the
    case where EVERY item is free — that needs an explicit ৳0 override,
    not just a 0kg lookup here. Relies on the caller having already set
    item.product._channel (see checkout()/initiate_online_checkout()
    above), same as effective_price does."""
    return sum(
        (
            (i.product.weight_kg or Decimal('0')) * i.quantity
            for i in items if not i.product.has_free_delivery()
        ),
        Decimal('0'),
    )

logger = logging.getLogger(__name__)


def notify_admins_manual_payment(order: SalesOrder) -> None:
    """Separate from CheckoutService._notify_admins'/GuestCheckoutService's
    generic "New Order" notification (every order gets that one) — this
    specifically flags a MANUAL_QR order's receipt as awaiting review, so
    it doesn't get lost in the ordinary new-order stream. Called from
    cart_views.checkout and guest_views.guest_checkout right after the
    ManualPaymentProof is created."""
    admins  = get_notified_users()
    amount  = f'৳{math.ceil(order.grand_total):,}'
    name_bn = order.shipping_name_bn or order.shipping_name_en or '—'
    name_en = order.shipping_name_en or order.shipping_name_bn or '—'
    notifications = [
        Notification(
            user=admin,
            title_bn=f'পেমেন্ট যাচাই প্রয়োজন — {order.order_number}',
            title_en=f'Payment Verification Needed — {order.order_number}',
            body_bn=f'{name_bn} থেকে **{amount}** টাকার QR পেমেন্ট রিসিট যাচাই বাকি।',
            body_en=f'{name_en} uploaded a QR payment receipt of **{amount}** — needs review.',
            reference_type='MANUAL_PAYMENT_PENDING',
            reference_id=str(order.legacy_uuid),
        )
        for admin in admins
    ]
    Notification.objects.bulk_create(notifications)
    broadcast_notifications(notifications)


def notify_customer_manual_payment_pending(order: SalesOrder) -> None:
    """In-app + push notification to the customer that their MANUAL_QR
    receipt is submitted and awaiting admin review — separate from
    PAYMENT_CONFIRMED (which only fires once admin actually verifies it),
    so the customer isn't left wondering whether their upload went
    through. No-ops for a guest order (no account to notify)."""
    if order.is_guest or not order.customer_id:
        return
    amount = f'৳{math.ceil(order.grand_total):,}'
    notification = Notification.objects.create(
        user=order.customer,
        title_bn=f'পেমেন্ট যাচাই হচ্ছে — {order.order_number}',
        title_en=f'Payment Under Review — {order.order_number}',
        body_bn=f'আপনার অর্ডার #{order.order_number}-এর **{amount}** টাকার QR পেমেন্ট রিসিট পাওয়া গেছে। অ্যাডমিন যাচাই করার পর অর্ডার নিশ্চিত হবে।',
        body_en=f'We received your **{amount}** QR payment receipt for order #{order.order_number}. Your order will be confirmed once admin reviews it.',
        reference_type='MANUAL_PAYMENT_PENDING',
        reference_id=str(order.legacy_uuid),
    )
    broadcast_notification(notification)
    send_push_to_user(
        order.customer,
        title_bn=notification.title_bn, title_en=notification.title_en,
        body_bn=notification.body_bn, body_en=notification.body_en,
        data={'reference_type': 'MANUAL_PAYMENT_PENDING', 'reference_id': str(order.legacy_uuid)},
    )


class CheckoutService:

    @transaction.atomic
    def checkout(self, user, payment_method: str = 'COD', shipping_address_id: str | None = None,
                 delivery_zone: str | None = None, source: str = 'WEBSITE', notes_bn: str = '',
                 promo_code: str = '', payment_status: str = 'UNPAID') -> SalesOrder:
        """COD and MANUAL_QR only — an online gateway method never reaches
        this method (see cart_views.checkout, which routes those to
        initiate_online_checkout instead). Both COD and MANUAL_QR are "paid"
        (on delivery, or already sent outside the site) by the time the
        order exists, so there's nothing to defer: the order, its stock
        deduction and its cart-clear all happen immediately. MANUAL_QR
        passes payment_status='PENDING_VERIFICATION' (see cart_views.checkout)
        so an admin reviews the uploaded receipt before it counts as PAID."""
        cart  = Cart.objects.select_for_update().get(user=user)
        items = list(cart.items.select_related('product').select_for_update())

        if not items:
            raise ValidationError({'message_bn': 'কার্ট খালি', 'message_en': 'Cart is empty'})

        for item in items:
            item.product._channel = source
            self._validate_stock(item.product, item.quantity, variant=item.variant)

        shipping = self._resolve_shipping(user, shipping_address_id)
        pricing  = self._price_cart(items, user, source, payment_method, shipping['shipping_district'], delivery_zone, promo_code)

        order = SalesOrder.objects.create(
            order_number        = generate_order_number(),
            customer            = user,
            payment_method      = payment_method,
            payment_status      = payment_status,
            status              = 'PENDING',
            notes_bn            = notes_bn,
            source              = source,
            **shipping,
            **pricing['order_fields'],
        )

        if pricing['cashback_used'] > 0:
            profile = user.profile
            profile.cashback_balance -= pricing['cashback_used']
            profile.save(update_fields=['cashback_balance'])

        for item in items:
            unit_price = item.variant.effective_price if item.variant_id else item.product.effective_price
            SalesOrderItem.objects.create(
                order                = order,
                product              = item.product,
                product_name_bn      = item.product.name_bn,
                product_name_en      = item.product.name_en,
                original_unit_price  = item.variant.original_price if item.variant_id else item.product.original_price,
                unit_price           = unit_price,
                quantity             = item.quantity,
                line_total           = unit_price * item.quantity,
                variant              = item.variant,
                variant_label_bn     = item.variant_label_bn,
                variant_label_en     = item.variant_label_en,
            )
            self._deduct_stock(item.product, item.quantity, order.id, user, variant=item.variant)

        OrderStatusLog.objects.create(
            order=order, from_status='', to_status='PENDING', changed_by=user,
        )

        cashback = CashbackTier.calculate(order.grand_total)
        if cashback > 0:
            order.cashback_amount = cashback
            order.save(update_fields=['cashback_amount'])

        cart.items.all().delete()
        redeem_promo_code(order.promo_code_used)
        self._notify_admins(order)
        self._notify_customer_created(order, user)

        logger.info(f"Order created: {order.order_number} customer={user.email} payment={payment_method}")
        return order

    @transaction.atomic
    def initiate_online_checkout(self, user, payment_method: str, shipping_address_id: str | None = None,
                                  delivery_zone: str | None = None, source: str = 'WEBSITE',
                                  notes_bn: str = '', promo_code: str = '') -> PendingCheckout:
        """Prices the cart and snapshots everything needed to build the real
        order later, but does NOT create a SalesOrder, deduct stock, spend
        cashback or touch the cart — SSLCommerzService.confirm_payment does
        all of that, only once payment actually succeeds. Backing out of
        the gateway page this way leaves no abandoned order and the cart
        intact, unlike creating a PENDING/UNPAID order upfront."""
        cart  = Cart.objects.select_for_update().get(user=user)
        items = list(cart.items.select_related('product').select_for_update())

        if not items:
            raise ValidationError({'message_bn': 'কার্ট খালি', 'message_en': 'Cart is empty'})

        for item in items:
            item.product._channel = source
            self._validate_stock(item.product, item.quantity, variant=item.variant)

        shipping = self._resolve_shipping(user, shipping_address_id)
        pricing  = self._price_cart(items, user, source, payment_method, shipping['shipping_district'], delivery_zone, promo_code)
        of       = pricing['order_fields']

        items_snapshot = [
            {
                'product_id':          str(item.product.id),
                'product_name_bn':     item.product.name_bn,
                'product_name_en':     item.product.name_en,
                'quantity':            str(item.quantity),
                'unit_price':          str(item.variant.effective_price if item.variant_id else item.product.effective_price),
                'original_unit_price': str(item.variant.original_price if item.variant_id else item.product.original_price),
                'line_total':          str((item.variant.effective_price if item.variant_id else item.product.effective_price) * item.quantity),
                'variant_id':          str(item.variant_id) if item.variant_id else None,
                'variant_label_bn':    item.variant_label_bn,
                'variant_label_en':    item.variant_label_en,
            }
            for item in items
        ]

        pending = PendingCheckout.objects.create(
            tran_id      = f'PG-{uuid.uuid4().hex[:20].upper()}',
            user         = user,
            is_guest     = False,
            payment_method = payment_method,
            source       = source,
            notes_bn     = notes_bn,
            items_snapshot = items_snapshot,
            shipping_name_bn    = shipping['shipping_name_bn'],
            shipping_name_en    = shipping['shipping_name_en'],
            shipping_phone      = shipping['shipping_phone'],
            shipping_address_bn = shipping['shipping_address_bn'],
            shipping_address_en = shipping['shipping_address_en'],
            shipping_district   = shipping['shipping_district'],
            shipping_thana      = shipping['shipping_thana'],
            shipping_post_code  = shipping['shipping_post_code'],
            subtotal                    = of['subtotal'],
            discount_amount             = of['discount_amount'],
            first_order_discount_amount = of['first_order_discount_amount'],
            mobile_app_discount_amount  = of['mobile_app_discount_amount'],
            promo_code_used             = of['promo_code_used'],
            delivery_charge             = of['delivery_charge'],
            estimated_weight_kg         = of['estimated_weight_kg'],
            gateway_charge_amount       = of['gateway_charge_amount'],
            grand_total                 = of['grand_total'],
            cashback_used_estimate      = of['cashback_used'],
        )
        logger.info(f"Pending checkout created: {pending.tran_id} customer={user.email} payment={payment_method}")
        return pending

    # ── helpers ───────────────────────────────────────────────────────────────

    def _resolve_shipping(self, user, shipping_address_id: str | None) -> dict:
        addr = None
        if shipping_address_id:
            addr = ShippingAddress.objects.filter(id=shipping_address_id, user=user).first()
        if addr is None:
            addr = ShippingAddress.objects.filter(user=user, is_default=True).first()

        if addr:
            return {
                'shipping_name_bn': addr.full_name_bn, 'shipping_name_en': addr.full_name_en,
                'shipping_phone': addr.phone,
                'shipping_address_bn': addr.address_bn, 'shipping_address_en': addr.address_en,
                'shipping_district': addr.district, 'shipping_thana': addr.thana,
                'shipping_post_code': addr.post_code,
            }
        profile = user.profile
        return {
            'shipping_name_bn': profile.full_name_bn, 'shipping_name_en': profile.full_name_en,
            'shipping_phone': user.phone,
            'shipping_address_bn': profile.address_bn, 'shipping_address_en': profile.address_en,
            'shipping_district': profile.district, 'shipping_thana': profile.thana,
            'shipping_post_code': profile.post_code,
        }

    def _price_cart(self, items, user, source: str, payment_method: str,
                     district: str, delivery_zone: str | None, promo_code: str = '') -> dict:
        """Shared by checkout() and initiate_online_checkout() — everything
        needed to price a registered customer's cart, identically either
        way. Returns {'order_fields': {...SalesOrder-ready kwargs...},
        'cashback_used': Decimal}. Raises ValidationError if promo_code is
        given but isn't usable (see promo_service.validate_promo_code) —
        the caller should let that propagate as a checkout error rather
        than silently drop the code."""
        original_subtotal = sum((i.variant.original_price if i.variant_id else i.product.original_price) * i.quantity for i in items)
        subtotal          = sum((i.variant.effective_price if i.variant_id else i.product.effective_price) * i.quantity for i in items)
        product_discount  = original_subtotal - subtotal

        # Welcome discount — a registered customer's very first order only.
        # "First" means no prior SalesOrder at all, regardless of its
        # status, so cancel-and-reorder can't be used to re-earn it.
        first_order_discount_amount = Decimal('0')
        is_first_order = not SalesOrder.objects.filter(customer=user).exists()
        if is_first_order:
            pct = SiteSetting.get().first_order_discount_percent
            if pct > 0:
                first_order_discount_amount = min(
                    (subtotal * pct / Decimal('100')).quantize(Decimal('0.01')),
                    subtotal,
                )
        subtotal -= first_order_discount_amount

        # Promo code — replaces the old always-on, no-code mobile-app
        # discount (see PromoCode's docstring). Only ever entered/validated
        # when the customer actually typed one in; no code means no discount.
        mobile_app_discount_amount = Decimal('0')
        promo_code_used = ''
        if promo_code:
            promo = validate_promo_code(promo_code, source, user=user)
            mobile_app_discount_amount = promo.discount_for(subtotal)
            promo_code_used = promo.code
        subtotal -= mobile_app_discount_amount

        discount_amount = product_discount + first_order_discount_amount + mobile_app_discount_amount
        total_weight     = _cart_weight(items)
        delivery         = Decimal('0') if _all_free_delivery(items) else _delivery_charge(district or '', delivery_zone, _chargeable_weight(items))
        free_delivery_min = SiteSetting.get().free_delivery_min_subtotal
        if free_delivery_min > 0 and subtotal >= free_delivery_min:
            delivery = Decimal('0')
        grand_total = subtotal + delivery

        profile       = user.profile
        cashback_used = min(profile.cashback_balance, grand_total)
        grand_total  -= cashback_used

        gateway_charge = Decimal('0')
        if payment_method != 'COD':
            method = PaymentMethod.objects.filter(code=payment_method).first()
            if method:
                gateway_charge = method.charge_for(grand_total)
        grand_total += gateway_charge
        if payment_method != 'COD':
            ceiled = Decimal(math.ceil(grand_total))
            gateway_charge += ceiled - grand_total
            grand_total = ceiled

        return {
            'order_fields': {
                'subtotal': subtotal,
                'discount_amount': discount_amount,
                'first_order_discount_amount': first_order_discount_amount,
                'mobile_app_discount_amount': mobile_app_discount_amount,
                'promo_code_used': promo_code_used,
                'delivery_charge': delivery,
                'estimated_weight_kg': total_weight,
                'gateway_charge_amount': gateway_charge,
                'grand_total': grand_total,
                'cashback_used': cashback_used,
            },
            'cashback_used': cashback_used,
        }

    def _validate_stock(self, product, quantity: Decimal, variant=None) -> None:
        # select_for_update() locks the Product/ProductVariant ROW itself —
        # see guest_service.py's own _validate_stock (same fix, same
        # reasoning) for why this is what actually serializes concurrent
        # checkouts for the last unit of stock, instead of two transactions
        # both reading the same stale pre-deduction aggregate.
        if product.is_package:
            for pi in ProductPackageItem.objects.filter(package=product).select_related('component', 'component_variant'):
                if pi.component_variant_id:
                    ProductVariant.objects.select_for_update().get(pk=pi.component_variant_id)
                else:
                    Product.objects.select_for_update().get(pk=pi.component_id)
                needed = pi.quantity * quantity
                target = pi.component_variant if pi.component_variant else pi.component
                if target.stock_on_hand < needed:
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
                    'message_bn': f'{product.name_bn}: পর্যাপ্ত স্টক নেই',
                    'message_en': f'{product.name_en}: Insufficient stock',
                })

    def _deduct_stock(self, product, quantity: Decimal, order_id, user, variant=None) -> None:
        if product.is_package:
            for pi in ProductPackageItem.objects.filter(package=product).select_related('component', 'component_variant'):
                StockMovement.objects.create(
                    product=pi.component, variant=pi.component_variant, movement_type='SALE',
                    quantity=-(pi.quantity * quantity), reference_id=order_id, created_by=user,
                )
        else:
            StockMovement.objects.create(
                product=product, variant=variant, movement_type='SALE',
                quantity=-quantity, reference_id=order_id, created_by=user,
            )

    def _notify_admins(self, order: SalesOrder) -> None:
        admins  = get_notified_users()
        amount  = f'৳{math.ceil(order.grand_total):,}'
        name_bn = order.shipping_name_bn or order.shipping_name_en or '—'
        name_en = order.shipping_name_en or order.shipping_name_bn or '—'
        notifications = [
            Notification(
                user=admin,
                title_bn=f'নতুন অর্ডার — {order.order_number}',
                title_en=f'New Order — {order.order_number}',
                body_bn=f'{name_bn} থেকে **{amount}** মূল্যের অর্ডার।',
                body_en=f'Order of **{amount}** from {name_en}.',
                reference_type='ORDER_CREATED',
                reference_id=str(order.legacy_uuid),
            )
            for admin in admins
        ]
        Notification.objects.bulk_create(notifications)
        broadcast_notifications(notifications)

    def _notify_customer_created(self, order: SalesOrder, user) -> None:
        # This checkout() path is only ever reached by a logged-in customer
        # (guest checkout is the separate GuestCheckoutService) — every
        # subsequent status change already pushes to them via
        # OrderService._notify_customer; this is just the missing first one,
        # confirming the order itself was placed.
        notification = Notification.objects.create(
            user=user,
            title_bn=f'অর্ডার সফল হয়েছে — {order.order_number}',
            title_en=f'Order Placed — {order.order_number}',
            body_bn=f'আপনার অর্ডার #{order.order_number} সফলভাবে গৃহীত হয়েছে।',
            body_en=f'Your order #{order.order_number} has been placed successfully.',
            reference_type='ORDER_CREATED',
            reference_id=str(order.legacy_uuid),
        )
        broadcast_notification(notification)
        send_push_to_user(
            user,
            title_bn=notification.title_bn, title_en=notification.title_en,
            body_bn=notification.body_bn, body_en=notification.body_en,
            data={'reference_type': 'ORDER_CREATED', 'reference_id': str(order.legacy_uuid)},
        )
