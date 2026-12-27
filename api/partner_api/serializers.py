"""Response shapes for the partner API — explicit field lists only, so no
internal field (cost price, notes, staff info, ...) can ever leak through a
change to the internal serializers."""
from decimal import Decimal

from django.conf import settings
from rest_framework import serializers

from api.models import ORDER_STATUS
from api.serializers.guest_serializers import GuestCartItemSerializer

_STATUS_LABELS = dict(ORDER_STATUS)
_STATUS_LABELS_EN = {
    'PENDING': 'Pending', 'CONFIRMED': 'Confirmed', 'PACKED': 'Packed',
    'ASSIGNED': 'Ready for delivery', 'PICKED': 'Picked up', 'RIDER_ASSIGNED': 'Rider assigned',
    'ON_THE_WAY': 'On the way', 'DELIVERED': 'Delivered',
    'PARTIALLY_DELIVERED': 'Partially delivered', 'RETURNING': 'Returning', 'RETURNED': 'Returned',
    'EXCHANGED': 'Exchanged', 'CANCELLED': 'Cancelled',
}
CANCELLABLE_STATUSES = ('PENDING', 'CONFIRMED')


def _money(v) -> str:
    return str(Decimal(str(v or 0)).quantize(Decimal('0.01')))


def _qty(v) -> int:
    return max(0, int(Decimal(str(v or 0))))


def _abs_url(request, file_field) -> str | None:
    if not file_field:
        return None
    try:
        return request.build_absolute_uri(file_field.url)
    except ValueError:
        return None


# ── catalog ───────────────────────────────────────────────────────────────────

def brand_data(b, request) -> dict:
    return {
        'id': b.id, 'slug': b.slug, 'name_bn': b.name_bn, 'name_en': b.name_en,
        'logo': _abs_url(request, b.logo),
    }


def category_data(c) -> dict:
    return {
        'id': c.id, 'slug': c.slug, 'name_bn': c.name_bn, 'name_en': c.name_en,
        'parent_id': c.parent_id,
    }


def variant_data(v) -> dict:
    return {
        'id': v.id,
        'sku': f'{v.product.sku}-{v.sku_suffix}' if v.sku_suffix else v.product.sku,
        'label_bn': v.label(True),
        'label_en': v.label(False),
        'price': _money(v.effective_price),
        'original_price': _money(v.original_price),
        'available_quantity': _qty(v.stock_on_hand),
    }


def product_data(p, request, detail: bool = False) -> dict:
    p._channel = 'WEBSITE'  # partner prices == website prices
    images = sorted(p.images.all(), key=lambda i: i.order)
    variants = [v for v in p.variants.all() if v.is_active] if not p.is_package else []
    available = _qty(p.stock_on_hand) if not variants else sum(_qty(v.stock_on_hand) for v in variants)
    data = {
        'id': p.id,
        'slug': p.slug,
        'sku': p.sku,
        'name_bn': p.name_bn,
        'name_en': p.name_en,
        'category': {'id': p.category_id, 'slug': p.category.slug,
                     'name_bn': p.category.name_bn, 'name_en': p.category.name_en},
        'brand': ({'id': p.brand_id, 'slug': p.brand.slug,
                   'name_bn': p.brand.name_bn, 'name_en': p.brand.name_en} if p.brand_id else None),
        'price': _money(p.effective_price),
        'original_price': _money(p.original_price),
        'unit_bn': p.unit_bn,
        'unit_en': p.unit_en,
        'weight_kg': str(p.weight_kg) if p.weight_kg is not None else None,
        'is_package': p.is_package,
        'in_stock': available > 0,
        'available_quantity': available,
        'image': _abs_url(request, images[0].image) if images else None,
        'has_variants': bool(variants),
        'variants': [variant_data(v) for v in variants],
        'url': f"{settings.FRONTEND_URL.rstrip('/')}/products/{p.slug or p.id}",
    }
    if detail:
        data['description_bn'] = p.description_bn
        data['description_en'] = p.description_en
        data['images'] = [_abs_url(request, i.image) for i in images]
    return data


# ── orders ────────────────────────────────────────────────────────────────────

class PartnerOrderItemSerializer(GuestCartItemSerializer):
    """Same validation as the website's guest checkout line (product must be
    active, variant must belong to it); color_bn/color_en are internal
    leftovers and simply ignored if sent."""
    quantity = serializers.IntegerField(min_value=1, max_value=1000)

    def validate(self, data):
        data = super().validate(data)
        data['quantity'] = Decimal(data['quantity'])
        product = data['product']
        active_variants = [v for v in product.variants.all() if v.is_active] if not product.is_package else []
        if active_variants and not data.get('variant'):
            raise serializers.ValidationError({
                'message_bn': f'{product.name_bn}: ভ্যারিয়েন্ট বেছে নিন (variant_id)',
                'message_en': f'{product.name_en}: this product has variants — send variant_id',
            })
        if data.get('variant') and not data['variant'].is_active:
            raise serializers.ValidationError({
                'message_bn': 'ভ্যারিয়েন্টটি এখন পাওয়া যাচ্ছে না',
                'message_en': 'This variant is not available',
            })
        return data


class PartnerCustomerSerializer(serializers.Serializer):
    name      = serializers.CharField(max_length=200)
    phone     = serializers.RegexField(r'^(?:\+?88)?01[3-9]\d{8}$', max_length=15,
                                       error_messages={'invalid': 'Enter a valid Bangladeshi mobile number (01XXXXXXXXX).'})
    email     = serializers.EmailField(required=False, allow_blank=True, default='')
    address   = serializers.CharField(max_length=500)
    district  = serializers.CharField(max_length=100)
    thana     = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    post_code = serializers.CharField(max_length=10, required=False, allow_blank=True, default='')


class PartnerOrderCreateSerializer(serializers.Serializer):
    partner_reference = serializers.CharField(max_length=100, required=False, allow_blank=False, allow_null=True, default=None)
    items             = PartnerOrderItemSerializer(many=True, min_length=1, max_length=50)
    customer          = PartnerCustomerSerializer()
    note              = serializers.CharField(max_length=1000, required=False, allow_blank=True, default='')

    def to_checkout_data(self) -> dict:
        d, c = self.validated_data, self.validated_data['customer']
        phone = c['phone'][-11:]
        return {
            'items': d['items'],
            'name_bn': c['name'], 'name_en': c['name'],
            'phone': phone, 'email': c['email'],
            'address_bn': c['address'], 'address_en': c['address'],
            'district': c['district'], 'thana': c['thana'], 'post_code': c['post_code'],
            'notes_bn': d['note'],
            'payment_method': 'COD',
            'apply_delivery': True,
        }


def order_data(link, detail: bool = True) -> dict:
    o = link.order
    data = {
        'order_number': o.order_number,
        'partner_reference': link.partner_reference,
        'status': o.status,
        'status_label_bn': _STATUS_LABELS.get(o.status, o.status),
        'status_label_en': _STATUS_LABELS_EN.get(o.status, o.status),
        'can_cancel': o.status in CANCELLABLE_STATUSES,
        'payment_method': o.payment_method,
        'payment_status': o.payment_status,
        'subtotal': _money(o.subtotal),
        'discount_amount': _money(Decimal(str(o.discount_amount or 0))),
        'delivery_charge': _money(o.delivery_charge),
        'grand_total': _money(o.grand_total),
        'created_at': o.created_at.isoformat(),
        'updated_at': o.updated_at.isoformat(),
    }
    if detail:
        data['customer'] = {
            'name': o.shipping_name_bn or o.shipping_name_en,
            'phone': o.shipping_phone, 'email': o.guest_email,
            'address': o.shipping_address_bn or o.shipping_address_en,
            'district': o.shipping_district, 'thana': o.shipping_thana,
            'post_code': o.shipping_post_code,
        }
        data['note'] = o.notes_bn
        data['items'] = [
            {
                'product_id': i.product_id,
                'variant_id': i.variant_id,
                'name_bn': i.product_name_bn, 'name_en': i.product_name_en,
                'variant_label_bn': i.variant_label_bn, 'variant_label_en': i.variant_label_en,
                'unit_price': _money(i.unit_price),
                'quantity': _qty(i.quantity),
                'line_total': _money(i.line_total),
            }
            for i in o.items.all()
        ]
        data['status_history'] = [
            {
                'status': log.to_status,
                'label_bn': _STATUS_LABELS.get(log.to_status, log.to_status),
                'label_en': _STATUS_LABELS_EN.get(log.to_status, log.to_status),
                'at': log.changed_at.isoformat(),
            }
            for log in o.status_logs.all()
        ]
    return data
