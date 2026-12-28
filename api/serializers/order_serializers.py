from decimal import ROUND_CEILING, Decimal
from django.conf import settings
from django.db.models import Sum
from rest_framework import serializers
from api.models import SalesOrder, SalesOrderItem, OrderStatusLog, DeliveryAssignment, User, Product


class SalesOrderItemSerializer(serializers.ModelSerializer):
    is_package    = serializers.BooleanField(source='product.is_package', read_only=True)
    package_items = serializers.SerializerMethodField()
    product_image = serializers.SerializerMethodField()

    class Meta:
        model  = SalesOrderItem
        fields = ['id', 'product', 'product_name_bn', 'product_name_en', 'product_image', 'variant', 'variant_label_bn', 'variant_label_en',
                  'original_unit_price', 'unit_price', 'quantity', 'line_total',
                  'is_package', 'package_items']

    def get_product_image(self, obj):
        img = None
        if obj.variant_id and obj.product.visual_attribute_type_id:
            # Find this order line's variant's value for whichever attribute
            # type the product's photos are organized by (almost always
            # Color) — plain .all() so this reads from the
            # prefetch_related('items__variant__attribute_values__attribute_value')
            # cache instead of re-querying per item.
            value_id = next(
                (
                    av.attribute_value_id for av in obj.variant.attribute_values.all()
                    if av.attribute_value.attribute_type_id == obj.product.visual_attribute_type_id
                ),
                None,
            )
            if value_id:
                img = next((i for i in obj.product.images.all() if i.visual_value_id == value_id), None)
        if not img:
            img = obj.product.images.all()[0] if obj.product.images.all() else None
        if not img:
            return None
        request = self.context.get('request')
        url = img.image.url
        return request.build_absolute_uri(url) if request else url

    def get_package_items(self, obj):
        if not obj.product.is_package:
            return []
        # Plain .all() (not .select_related(...).all()) so this actually
        # reads from the prefetch_related('items__product__package_items__component')
        # cache instead of silently re-querying — calling select_related() or
        # any other filter on a prefetched related manager bypasses the
        # prefetch cache and always hits the DB fresh.
        return [
            {
                'component_name_bn': pi.component.name_bn,
                'component_name_en': pi.component.name_en,
                'component_sku':     pi.component.sku,
                'quantity':          str(pi.quantity),
            }
            for pi in obj.product.package_items.all()
        ]


def _courier_status_label(order, is_bn: bool) -> str | None:
    """An order sent to a courier is fulfilled by the provider, not an
    internal delivery person — order.status still just says 'ASSIGNED' (the
    courier flow reuses that same transition), so the generic "delivery
    person assigned" label would be misleading/wrong here. Swap in the
    courier's name whenever a consignment exists for this order."""
    consignment = getattr(order, 'courier_consignment', None)
    if not consignment:
        return None
    name = consignment.provider.name
    return f'{name}-এ এসাইন করা হয়েছে' if is_bn else f'Sent to {name}'


class OrderStatusLogSerializer(serializers.ModelSerializer):
    changed_by_email  = serializers.EmailField(source='changed_by.email', read_only=True)
    to_status_label   = serializers.SerializerMethodField()
    to_status_label_en = serializers.SerializerMethodField()

    class Meta:
        model  = OrderStatusLog
        fields = ['id', 'from_status', 'to_status', 'to_status_label', 'to_status_label_en',
                  'changed_by', 'changed_by_email', 'changed_at', 'note_bn', 'note_en']

    def get_to_status_label(self, obj):
        labels = {
            'PENDING': 'পেন্ডিং', 'CONFIRMED': 'নিশ্চিত',
            'PACKED': 'প্যাক হয়েছে', 'ASSIGNED': 'এসাইন্ড',
            'PICKED': 'পিকড', 'ON_THE_WAY': 'পথে আছে', 'DELIVERED': 'ডেলিভারড',
            'PARTIALLY_DELIVERED': 'আংশিক ডেলিভারি হয়েছে',
            'RETURNING': 'ফেরত আসছে', 'RETURNED': 'ফেরত', 'CANCELLED': 'বাতিল',
            'RIDER_ASSIGNED': 'রাইডার নির্ধারিত হয়েছে',
        }
        if obj.to_status == 'ASSIGNED':
            courier_label = _courier_status_label(obj.order, is_bn=True)
            if courier_label:
                return courier_label
        return labels.get(obj.to_status, obj.to_status)

    def get_to_status_label_en(self, obj):
        labels = {
            'PENDING': 'Pending', 'CONFIRMED': 'Confirmed',
            'PACKED': 'Packed', 'ASSIGNED': 'Assigned',
            'PICKED': 'Picked', 'ON_THE_WAY': 'Transit', 'DELIVERED': 'Delivered',
            'PARTIALLY_DELIVERED': 'Partially Delivered',
            'RETURNING': 'Returning', 'RETURNED': 'Returned', 'CANCELLED': 'Cancelled',
            'RIDER_ASSIGNED': 'Rider Assigned',
        }
        if obj.to_status == 'ASSIGNED':
            courier_label = _courier_status_label(obj.order, is_bn=False)
            if courier_label:
                return courier_label
        return labels.get(obj.to_status, obj.to_status)


class DeliveryAssignmentSerializer(serializers.ModelSerializer):
    delivery_person_email   = serializers.SerializerMethodField()
    delivery_person_phone   = serializers.SerializerMethodField()
    delivery_person_name    = serializers.SerializerMethodField()
    delivery_person_name_bn = serializers.SerializerMethodField()
    delivery_person_name_en = serializers.SerializerMethodField()
    delivery_person_avatar  = serializers.SerializerMethodField()

    class Meta:
        model  = DeliveryAssignment
        fields = ['id', 'delivery_person', 'delivery_person_email', 'delivery_person_phone',
                  'delivery_person_name', 'delivery_person_name_bn', 'delivery_person_name_en',
                  'delivery_person_avatar', 'assigned_at', 'picked_up_at', 'delivered_at', 'tracking_note']

    def get_delivery_person_email(self, obj):
        return obj.delivery_person.email if obj.delivery_person else ''

    def get_delivery_person_phone(self, obj):
        return obj.delivery_person.phone if obj.delivery_person else ''

    def get_delivery_person_name(self, obj):
        p = getattr(obj.delivery_person, 'profile', None)
        return (p.full_name_bn or p.full_name_en) if p else ''

    def get_delivery_person_name_bn(self, obj):
        p = getattr(obj.delivery_person, 'profile', None)
        return p.full_name_bn if p else ''

    def get_delivery_person_name_en(self, obj):
        p = getattr(obj.delivery_person, 'profile', None)
        return p.full_name_en if p else ''

    def get_delivery_person_avatar(self, obj):
        p = getattr(obj.delivery_person, 'profile', None)
        if not p or not p.avatar:
            return None
        avatar = p.avatar
        if avatar.startswith('http'):
            return avatar
        return f"{settings.BACKEND_URL}{settings.MEDIA_URL}{avatar}"


class SalesOrderSerializer(serializers.ModelSerializer):
    # Exposed as the public id instead of the real bigint pk, so order
    # detail/tracking/pay-qr links can't be enumerated by guessing nearby
    # sequential numbers — every pk-keyed order endpoint accepts this value
    # interchangeably with the bigint id (see order_pk_filter).
    id                  = serializers.UUIDField(source='legacy_uuid', read_only=True)
    items               = SalesOrderItemSerializer(many=True, read_only=True)
    delivery            = DeliveryAssignmentSerializer(read_only=True)
    customer_email      = serializers.EmailField(source='customer.email', read_only=True)
    status_label        = serializers.SerializerMethodField()
    status_label_en     = serializers.SerializerMethodField()
    courier_consignment = serializers.SerializerMethodField()
    exchanges           = serializers.SerializerMethodField()
    exchanged_from       = serializers.SerializerMethodField()
    net_profit          = serializers.SerializerMethodField()
    manual_payment_proof = serializers.SerializerMethodField()
    amount_due          = serializers.DecimalField(max_digits=12, decimal_places=2, read_only=True)
    transactions        = serializers.SerializerMethodField()

    class Meta:
        model  = SalesOrder
        fields = [
            'id', 'order_number', 'customer', 'customer_email', 'is_guest', 'status', 'status_label', 'status_label_en',
            'source',
            'payment_method', 'payment_status', 'manual_payment_proof', 'amount_paid', 'amount_due', 'transactions',
            'ad_source', 'ad_campaign_id',
            'shipping_name_bn', 'shipping_name_en', 'shipping_phone',
            'shipping_address_bn', 'shipping_address_en',
            'shipping_district', 'shipping_thana', 'shipping_post_code',
            'subtotal', 'discount_amount', 'tax_amount', 'delivery_charge', 'estimated_weight_kg', 'gateway_charge_amount', 'grand_total', 'cashback_amount', 'cashback_used',
            'promo_code_used', 'mobile_app_discount_amount', 'first_order_discount_amount',
            'notes_bn', 'notes_en',
            'items', 'delivery', 'courier_consignment', 'exchanges', 'exchanged_from', 'net_profit',
            'created_at', 'updated_at',
        ]
        read_only_fields = ['id', 'order_number', 'created_at', 'updated_at']

    def get_transactions(self, obj):
        """All money in on this order (recorded payments, QR, online, COD) —
        staff only: it carries staff names and receipts."""
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated or user.role.code in ('CUSTOMER', 'DELIVERY'):
            return []
        from api.services.order_payment_service import transactions
        return transactions(obj, request)

    def get_manual_payment_proof(self, obj):
        proof = getattr(obj, 'manual_payment_proof', None)
        if not proof:
            return None
        request = self.context.get('request')
        url = proof.receipt_image.url if proof.receipt_image else None
        if url and request:
            url = request.build_absolute_uri(url)
        return {
            'receipt_image': url,
            'sender_number': proof.sender_number,
            'status': proof.status,
            'admin_note': proof.admin_note,
            'reviewed_at': proof.reviewed_at,
        }

    def get_net_profit(self, obj):
        # Admin-only figure — this is this one order's own margin: what's
        # left of the actual cash collected (grand_total — already net of
        # any cashback used) after what it actually cost us: COGS + the
        # real delivery expense we paid out + tax owed + any payment-gateway
        # fee. Deliberately grand_total, NOT subtotal — subtotal excludes
        # the delivery charge the customer paid, so using it here while
        # still subtracting the real delivery expense double-penalized
        # delivery: it subtracted the cost without ever crediting the
        # matching revenue (caught via a real order: ৳780 grand_total vs
        # ৳650 subtotal made an actual ৳140 profit look like ৳10).
        # Never exposed to the customer themselves or to WAREHOUSE/DELIVERY
        # staff who can also reach this same serializer for their own
        # scoped order views.
        request = self.context.get('request')
        user = getattr(request, 'user', None)
        if not user or not user.is_authenticated or user.role.code != 'ADMIN':
            return None

        from api.models import JournalLine

        cogs = sum(
            (item.product.cost_price * item.quantity for item in obj.items.select_related('product')),
            Decimal('0'),
        )
        # Real cost paid out for this order's delivery (courier fee, or the
        # self-delivery pass-through to a rider) — posted as its own EXPENSE
        # journal entry against this order, separate from delivery_charge
        # (what the CUSTOMER was charged) — see courier_service.py's
        # _post_delivery_expense_if_needed and order_service.py's
        # _create_self_delivery_expense_journal. That journal only exists
        # once the order is actually assigned/delivered — for anything
        # still PENDING/CONFIRMED/PACKED there's nothing posted yet, so
        # without a fallback here the delivery charge the customer paid
        # would show up as pure profit (it isn't — it's meant to just cover
        # the courier, not pad the margin). Estimate it as the order's own
        # delivery_charge until the real cost is known, since the common
        # case (self-delivery, or a courier fee close to what's charged) is
        # roughly a wash either way.
        expense_lines = JournalLine.objects.filter(
            journal_entry__reference_type='EXPENSE',
            journal_entry__reference_id=obj.id,
            account__code__in=('6500', '6550'),
        )
        if expense_lines.exists():
            # Already includes the real COD handling fee too (account 6550
            # — see courier_service.py's _post_delivery_expense_if_needed),
            # so there's nothing left to separately estimate below.
            delivery_expense = expense_lines.aggregate(d=Sum('debit'))['d'] or Decimal('0')
        else:
            delivery_expense = obj.delivery_charge or Decimal('0')
            # Mirror that same real COD fee here as an estimate — which
            # provider actually ends up handling it isn't decided yet for
            # an order not yet assigned to a courier, so average whichever
            # providers are currently active as the best available guess
            # (most shops only run one at a time, in which case this is
            # just that one provider's own rate).
            if obj.payment_method == 'COD' and obj.payment_status in ('UNPAID', 'PARTIAL'):
                from api.models import CourierProvider
                rates = list(CourierProvider.objects.filter(is_active=True).values_list('cod_fee_percent', flat=True))
                if rates:
                    avg_cod_fee_percent = sum(rates, Decimal('0')) / len(rates)
                    delivery_expense += (obj.cod_collect_amount * avg_cod_fee_percent / 100).quantize(Decimal('0.01'))

        gateway_charge = obj.gateway_charge_amount or Decimal('0')
        tax = obj.tax_amount or Decimal('0')
        net_profit = obj.grand_total - cogs - delivery_expense - gateway_charge - tax
        # Same "always ceil, never show a decimal" rule as invoices — see
        # invoice_views.py's own _fmt — applied here too, consistently.
        return str(net_profit.quantize(Decimal('1'), rounding=ROUND_CEILING))

    def get_status_label(self, obj):
        if obj.status == 'ASSIGNED':
            courier_label = _courier_status_label(obj, is_bn=True)
            if courier_label:
                return courier_label
        return STATUS_LABELS_BN.get(obj.status, obj.status)

    def get_status_label_en(self, obj):
        if obj.status == 'ASSIGNED':
            courier_label = _courier_status_label(obj, is_bn=False)
            if courier_label:
                return courier_label
        return STATUS_LABELS_EN.get(obj.status, obj.status)

    def get_courier_consignment(self, obj):
        from api.serializers.courier_serializers import CourierConsignmentSerializer
        consignment = getattr(obj, 'courier_consignment', None)
        return CourierConsignmentSerializer(consignment).data if consignment else None

    def get_exchanges(self, obj):
        return [
            {
                'id': str(ex.id), 'new_order_id': str(ex.new_order.legacy_uuid),
                'new_order_number': ex.new_order.order_number,
                'returned_value': str(ex.returned_value), 'created_at': ex.created_at.isoformat(),
            }
            for ex in obj.exchanges.select_related('new_order').all()
        ]

    def get_exchanged_from(self, obj):
        if not obj.exchanged_from_id:
            return None
        return {'id': str(obj.exchanged_from.legacy_uuid), 'order_number': obj.exchanged_from.order_number}


STATUS_LABELS_BN = {
    'PENDING':'পেন্ডিং', 'CONFIRMED':'নিশ্চিত', 'PACKED':'প্যাক হয়েছে',
    'ASSIGNED':'এসাইন্ড', 'PICKED':'পিকড',
    'RIDER_ASSIGNED':'রাইডার নির্ধারিত', 'ON_THE_WAY':'পথে আছে',
    'DELIVERED':'ডেলিভারড', 'PARTIALLY_DELIVERED':'আংশিক ডেলিভারি হয়েছে',
    'RETURNING':'ফেরত আসছে', 'RETURNED':'ফেরত', 'EXCHANGED':'বিনিময় হয়েছে', 'CANCELLED':'বাতিল',
}
STATUS_LABELS_EN = {
    'PENDING':'Pending', 'CONFIRMED':'Confirmed', 'PACKED':'Packed',
    'ASSIGNED':'Assigned', 'PICKED':'Picked',
    'RIDER_ASSIGNED':'Rider Assigned', 'ON_THE_WAY':'Transit',
    'DELIVERED':'Delivered', 'PARTIALLY_DELIVERED':'Partially Delivered',
    'RETURNING':'Returning', 'RETURNED':'Returned', 'EXCHANGED':'Exchanged', 'CANCELLED':'Cancelled',
}


def _mask_phone(phone: str) -> str:
    """Keeps the edges, masks exactly the middle 6 characters — for a
    standard 11-digit BD number ("01712345678") that's "017******78"."""
    if not phone:
        return phone
    n = len(phone)
    if n <= 6:
        return '*' * n
    keep_total = n - 6
    keep_start = (keep_total + 1) // 2
    keep_end = keep_total - keep_start
    return phone[:keep_start] + '*' * 6 + phone[n - keep_end:]


def _mask_name(name: str) -> str:
    """Keeps the first word as-is, masks only the last word — a middle
    word (if any) is left alone too, only the surname is hidden."""
    if not name:
        return name
    words = name.split()
    if len(words) <= 1:
        return name
    words[-1] = '*' * len(words[-1])
    return ' '.join(words)


def _user_display(user) -> dict | None:
    """Staff attribution for the admin-only activity feed (get_order_activity
    below) — never used by anything a customer or delivery rider can reach,
    unlike OrderStatusLogSerializer's changed_by_email (that one's also
    returned by the shared get_order_status_log/OrderTrackingSerializer
    endpoints a logged-in customer or rider can hit for their own order, so
    it deliberately stays limited to just an email, no name/role)."""
    if not user:
        return None
    profile = getattr(user, 'profile', None)
    name = (profile.full_name_bn or profile.full_name_en) if profile else ''
    return {
        'id':        user.id,
        'name':      name or user.email or user.phone or '',
        'email':     user.email,
        'role_bn':   user.role.name_bn if user.role else '',
        'role_en':   user.role.name_en if user.role else '',
    }


def build_order_activity(order) -> list[dict]:
    """Admin-only consolidated activity feed for one order — who created it,
    who moved it through each status, who created its courier consignment —
    distinct from the customer/rider-visible status timeline (StatusTimeline
    on the frontend), which only ever shows status + timestamp, never staff
    identity. Newest first, like a typical activity log."""
    events = []

    if order.is_guest:
        creator_note_bn, creator_note_en = 'গেস্ট চেকআউট', 'Guest checkout'
    elif order.source == 'POS':
        creator_note_bn, creator_note_en = 'POS থেকে তৈরি', 'Created via POS'
    else:
        creator_note_bn, creator_note_en = 'গ্রাহক নিজে অর্ডার করেছেন', 'Customer self-checkout'
    events.append({
        'type':      'CREATED',
        'label_bn':  'অর্ডার তৈরি হয়েছে',
        'label_en':  'Order created',
        'note_bn':   creator_note_bn,
        'note_en':   creator_note_en,
        'actor':     _user_display(order.created_by),
        'at':        order.created_at.isoformat(),
    })

    consignment = getattr(order, 'courier_consignment', None)
    # The hand-off to the courier is recorded twice: as the ASSIGNED status
    # log (relabelled "Sent to <courier>" below) and as the consignment row.
    # Show it once — the status log, marked as the courier hand-off.
    courier_handoff_logged = False

    for log in order.status_logs.all():
        label_bn = _courier_status_label(order, is_bn=True) if log.to_status == 'ASSIGNED' else None
        label_en = _courier_status_label(order, is_bn=False) if log.to_status == 'ASSIGNED' else None
        is_courier_handoff = bool(consignment and log.to_status == 'ASSIGNED')
        courier_handoff_logged = courier_handoff_logged or is_courier_handoff
        events.append({
            'type':      'COURIER_CONSIGNMENT_CREATED' if is_courier_handoff else 'STATUS_CHANGE',
            'status':    log.to_status,
            'label_bn':  label_bn or STATUS_LABELS_BN.get(log.to_status, log.to_status),
            'label_en':  label_en or STATUS_LABELS_EN.get(log.to_status, log.to_status),
            'note_bn':   log.note_bn,
            'note_en':   log.note_en,
            'actor':     _user_display(log.changed_by),
            'at':        log.changed_at.isoformat(),
        })

    if consignment and not courier_handoff_logged:
        events.append({
            'type':      'COURIER_CONSIGNMENT_CREATED',
            'label_bn':  f'{consignment.provider.name}-এ এসাইন করা হয়েছে',
            'label_en':  f'Sent to {consignment.provider.name}',
            'note_bn':   '',
            'note_en':   '',
            'actor':     _user_display(consignment.created_by),
            'at':        consignment.created_at.isoformat(),
        })

    events.sort(key=lambda e: e['at'], reverse=True)
    return events


class OrderTrackingSerializer(serializers.ModelSerializer):
    status_label_bn         = serializers.SerializerMethodField()
    status_label_en         = serializers.SerializerMethodField()
    timeline                = serializers.SerializerMethodField()
    payment_method_label_bn = serializers.SerializerMethodField()
    payment_method_label_en = serializers.SerializerMethodField()
    delivery_info           = serializers.SerializerMethodField()
    courier_tracking_url    = serializers.SerializerMethodField()
    is_courier              = serializers.SerializerMethodField()
    courier_rider           = serializers.SerializerMethodField()
    # Publicly reachable with no login (by order id, or by order number +
    # phone) — mask the customer's PII before it ever leaves the server,
    # rather than just hiding it in the UI while still shipping it over
    # the wire.
    shipping_name_bn        = serializers.SerializerMethodField()
    shipping_name_en        = serializers.SerializerMethodField()
    shipping_phone          = serializers.SerializerMethodField()
    exchanged_to            = serializers.SerializerMethodField()

    class Meta:
        model  = SalesOrder
        fields = [
            'order_number', 'status', 'status_label_bn', 'status_label_en',
            'payment_method', 'payment_status',
            'payment_method_label_bn', 'payment_method_label_en',
            'shipping_name_bn', 'shipping_name_en', 'shipping_phone',
            'shipping_address_bn', 'shipping_district', 'shipping_thana',
            'grand_total', 'created_at',
            'delivery_info', 'courier_tracking_url', 'is_courier', 'courier_rider',
            'timeline', 'exchanged_to',
        ]

    def get_courier_rider(self, obj):
        # The courier's rider, so the customer can call them — only while the
        # parcel is on its way to them (not once delivered/returned).
        if obj.status not in ('RIDER_ASSIGNED', 'ON_THE_WAY'):
            return None
        from api.services.courier_service import courier_rider
        return courier_rider(getattr(obj, 'courier_consignment', None))

    def get_exchanged_to(self, obj):
        # Public-safe — same sensitivity as order_number/id already exposed
        # here, just for the replacement order instead of this one, so a
        # customer whose order shows "Exchanged" has somewhere to click
        # through to for the replacement's own tracking. Must be the
        # opaque legacy_uuid, not the bigint pk — this id ends up in a
        # public, clickable tracking link.
        ex = obj.exchanges.select_related('new_order').first()
        if not ex:
            return None
        return {'id': str(ex.new_order.legacy_uuid), 'order_number': ex.new_order.order_number}

    def get_is_courier(self, obj):
        # NOT the same as courier_tracking_url being non-null — Steadfast
        # has no public tracking page (build_courier_tracking_url returns
        # None for it), so that field alone can't tell "no courier" apart
        # from "courier with no public tracker".
        return bool(getattr(obj, 'courier_consignment', None))

    def get_shipping_name_bn(self, obj):
        return _mask_name(obj.shipping_name_bn)

    def get_shipping_name_en(self, obj):
        return _mask_name(obj.shipping_name_en)

    def get_shipping_phone(self, obj):
        return _mask_phone(obj.shipping_phone)

    def get_status_label_bn(self, obj):
        if obj.status == 'ASSIGNED':
            courier_label = _courier_status_label(obj, is_bn=True)
            if courier_label:
                return courier_label
        return STATUS_LABELS_BN.get(obj.status, obj.status)

    def get_status_label_en(self, obj):
        if obj.status == 'ASSIGNED':
            courier_label = _courier_status_label(obj, is_bn=False)
            if courier_label:
                return courier_label
        return STATUS_LABELS_EN.get(obj.status, obj.status)

    def get_courier_tracking_url(self, obj):
        from api.serializers.courier_serializers import build_courier_tracking_url
        consignment = getattr(obj, 'courier_consignment', None)
        return build_courier_tracking_url(consignment) if consignment else None

    def get_payment_method_label_bn(self, obj):
        return 'ক্যাশ অন ডেলিভারি' if obj.payment_method == 'COD' else 'অনলাইন পেমেন্ট'

    def get_payment_method_label_en(self, obj):
        return 'Cash on Delivery' if obj.payment_method == 'COD' else 'Online Payment'

    def get_delivery_info(self, obj):
        d = getattr(obj, 'delivery', None)
        if not d:
            return None
        p = getattr(d.delivery_person, 'profile', None)
        return {
            'name_bn':      p.full_name_bn if p else '',
            'name_en':      p.full_name_en if p else '',
            'phone':        d.delivery_person.phone if d.delivery_person else '',
            'assigned_at':  d.assigned_at.isoformat() if d.assigned_at else None,
            'picked_up_at': d.picked_up_at.isoformat() if d.picked_up_at else None,
            'delivered_at': d.delivered_at.isoformat() if d.delivered_at else None,
        }

    def get_timeline(self, obj):
        logs = obj.status_logs.select_related('order__courier_consignment__provider').all()
        return OrderStatusLogSerializer(logs, many=True).data


class AssignDeliverySerializer(serializers.Serializer):
    delivery_person_id = serializers.IntegerField(required=False, allow_null=True)
    weight = serializers.DecimalField(max_digits=6, decimal_places=2, required=False, allow_null=True, default=None)
    note = serializers.CharField(required=False, allow_blank=True, default='')

    def validate_delivery_person_id(self, value):
        if value is None:
            return value
        if not User.objects.filter(id=value, role__code='DELIVERY', is_active=True).exists():
            raise serializers.ValidationError({
                'message_bn': 'ডেলিভারিম্যান পাওয়া যায়নি',
                'message_en': 'Delivery person not found',
            })
        return value


class OrderCancelSerializer(serializers.Serializer):
    note_bn = serializers.CharField(required=False, allow_blank=True, default='')
    note_en = serializers.CharField(required=False, allow_blank=True, default='')


class PartialDeliverItemSerializer(serializers.Serializer):
    item_id  = serializers.IntegerField()
    quantity = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal('0.001'))


class PartialDeliverSerializer(serializers.Serializer):
    items   = PartialDeliverItemSerializer(many=True)
    note_bn = serializers.CharField(required=False, allow_blank=True, default='')
    note_en = serializers.CharField(required=False, allow_blank=True, default='')

    def validate_items(self, value):
        if not value:
            raise serializers.ValidationError('At least one returned item is required')
        return value


class AddOrderItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    quantity   = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal('0.001'))
    variant_id = serializers.IntegerField(required=False, allow_null=True, default=None)

    def validate_product_id(self, value):
        if not Product.objects.filter(id=value, is_active=True).exists():
            raise serializers.ValidationError({
                'message_bn': 'পণ্য পাওয়া যায়নি',
                'message_en': 'Product not found',
            })
        return value


class ExchangeReturnItemSerializer(serializers.Serializer):
    item_id  = serializers.IntegerField()
    quantity = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal('0.001'))


class ExchangeReplacementItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    quantity   = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal('0.001'))
    variant_id = serializers.IntegerField(required=False, allow_null=True, default=None)

    def validate_product_id(self, value):
        if not Product.objects.filter(id=value, is_active=True).exists():
            raise serializers.ValidationError({
                'message_bn': 'পণ্য পাওয়া যায়নি',
                'message_en': 'Product not found',
            })
        return value


class CreateExchangeSerializer(serializers.Serializer):
    returned_items         = ExchangeReturnItemSerializer(many=True)
    replacement_items      = ExchangeReplacementItemSerializer(many=True)
    delivery_charge_waived = serializers.BooleanField(default=False)
    discount_type          = serializers.ChoiceField(choices=['PERCENTAGE', 'FLAT'], required=False, allow_null=True, default=None)
    discount_value         = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, allow_null=True, default=None)
    note_bn                = serializers.CharField(required=False, allow_blank=True, default='')
    note_en                = serializers.CharField(required=False, allow_blank=True, default='')

    def validate_returned_items(self, value):
        if not value:
            raise serializers.ValidationError('At least one returned item is required')
        return value

    def validate_replacement_items(self, value):
        if not value:
            raise serializers.ValidationError('At least one replacement product is required')
        return value
