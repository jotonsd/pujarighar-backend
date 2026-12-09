from decimal import Decimal
from rest_framework import serializers
from api.models import Product


class GuestCartItemSerializer(serializers.Serializer):
    product_id = serializers.IntegerField()
    quantity   = serializers.DecimalField(max_digits=10, decimal_places=3, min_value=Decimal('0.001'))
    variant_id = serializers.IntegerField(required=False, allow_null=True, default=None)
    # Transitional bridge for callers (e.g. the AI chatbot, older frontend
    # builds) still sending a plain color string instead of a variant_id —
    # see Product.resolve_color_variant.
    color_bn   = serializers.CharField(required=False, allow_blank=True, default='', max_length=40)
    color_en   = serializers.CharField(required=False, allow_blank=True, default='', max_length=40)

    def validate(self, data):
        try:
            product = Product.objects.get(id=data['product_id'], is_active=True)
        except Product.DoesNotExist:
            raise serializers.ValidationError({
                'message_bn': 'পণ্য পাওয়া যায়নি',
                'message_en': 'Product not found',
            })
        data['product'] = product
        if data.get('variant_id'):
            variant = product.variants.filter(id=data['variant_id']).first()
            if not variant:
                raise serializers.ValidationError({
                    'message_bn': 'ভ্যারিয়েন্ট পাওয়া যায়নি',
                    'message_en': 'Variant not found',
                })
            data['variant'] = variant
        else:
            data['variant'] = product.resolve_color_variant(data.get('color_bn', ''), data.get('color_en', ''))
        return data


class GuestCheckoutSerializer(serializers.Serializer):
    items            = GuestCartItemSerializer(many=True, min_length=1)
    name_bn          = serializers.CharField(max_length=200)
    name_en          = serializers.CharField(required=False, allow_blank=True, default='')
    phone            = serializers.CharField(max_length=15)
    email            = serializers.EmailField(required=False, allow_blank=True, default='')
    address_bn       = serializers.CharField()
    address_en       = serializers.CharField(required=False, allow_blank=True, default='')
    district         = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    thana            = serializers.CharField(max_length=100, required=False, allow_blank=True, default='')
    post_code        = serializers.CharField(max_length=10,  required=False, allow_blank=True, default='')
    notes_bn         = serializers.CharField(required=False, allow_blank=True, default='')
    # Not a ChoiceField — validated against the live PaymentMethod table
    # instead (see guest_views.py), so a newly admin-added method works
    # here without a code change once it's actually enabled.
    payment_method   = serializers.CharField(max_length=20, default='COD')
    apply_delivery   = serializers.BooleanField(default=True)
    delivery_zone    = serializers.ChoiceField(choices=['inside', 'outside'], required=False, allow_null=True, default=None)
    # Set by the AI support chatbot's create_order call — never something a
    # real guest checkout form would send — so admin staff can tell an
    # AI-placed order apart from a normal self-checkout.
    placed_via_ai    = serializers.BooleanField(default=False)


class POSCheckoutSerializer(GuestCheckoutSerializer):
    """POS-only: adds a staff-applied order discount on top of the guest
    checkout fields. Never exposed on the public guest checkout endpoint —
    only `pos_create_order` (admin/warehouse, authenticated) uses this.
    """
    discount_type  = serializers.ChoiceField(choices=['NONE', 'PERCENTAGE', 'FLAT'], required=False, default='NONE')
    discount_value = serializers.DecimalField(max_digits=12, decimal_places=2, required=False, default=Decimal('0'), min_value=Decimal('0'))

    def validate(self, data):
        if data.get('discount_type') == 'PERCENTAGE' and data.get('discount_value', Decimal('0')) > 100:
            raise serializers.ValidationError({'discount_value': 'Percentage discount cannot exceed 100'})
        return data
