from rest_framework import serializers
from api.models import CourierConsignment, CourierReturnRequest, CourierTrackingEvent


class CourierProviderSerializer(serializers.Serializer):
    """Manual (non-ModelSerializer) so the encrypted key/secret/webhook-secret
    fields never leak — only booleans indicating whether each is set, same
    masking convention used for SiteSetting's email_host_password."""
    id = serializers.IntegerField(read_only=True)
    code = serializers.CharField()
    name = serializers.CharField()
    base_url = serializers.CharField()
    is_active = serializers.BooleanField()
    store_id = serializers.CharField(required=False, allow_blank=True)
    cod_fee_percent = serializers.DecimalField(max_digits=5, decimal_places=2, required=False)
    # Not sensitive (see the model field's comment) — shown/editable in full,
    # unlike the encrypted secrets below which only ever expose a boolean.
    webhook_verification_secret = serializers.CharField(required=False, allow_blank=True)
    has_api_key = serializers.SerializerMethodField()
    has_secret_key = serializers.SerializerMethodField()
    has_webhook_secret = serializers.SerializerMethodField()
    has_username = serializers.SerializerMethodField()
    has_password = serializers.SerializerMethodField()
    has_client_context = serializers.SerializerMethodField()
    logo = serializers.SerializerMethodField()

    def get_logo(self, obj):
        if not obj.logo:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(obj.logo.url) if request else obj.logo.url

    def get_has_api_key(self, obj):
        return bool(obj.api_key_encrypted)

    def get_has_secret_key(self, obj):
        return bool(obj.secret_key_encrypted)

    def get_has_webhook_secret(self, obj):
        return bool(obj.webhook_secret_encrypted)

    def get_has_username(self, obj):
        return bool(obj.username_encrypted)

    def get_has_password(self, obj):
        return bool(obj.password_encrypted)

    def get_has_client_context(self, obj):
        return bool(obj.client_context_encrypted)


class CourierTrackingEventSerializer(serializers.ModelSerializer):
    class Meta:
        model = CourierTrackingEvent
        fields = ['id', 'status', 'message', 'source', 'created_at']


def build_courier_tracking_url(consignment: CourierConsignment) -> str | None:
    """Public tracking-page URL for this consignment, on the provider's own
    site — Pathao and Carrybee expose one (Steadfast doesn't have an
    equivalent public tracker in what we've integrated)."""
    if not consignment.consignment_id:
        return None
    if consignment.provider.code == 'PATHAO':
        return f'https://merchant.pathao.com/tracking?consignment_id={consignment.consignment_id}&phone={consignment.order.shipping_phone}'
    if consignment.provider.code == 'CARRYBEE':
        return f'https://merchant.carrybee.com/order-track/{consignment.consignment_id}'
    return None


class CourierConsignmentSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source='order.order_number', read_only=True)
    # legacy_uuid, not the bigint pk — this id ends up in the admin order
    # link (`/admin/orders/{order_id}`), which must stay unguessable.
    order_id = serializers.UUIDField(source='order.legacy_uuid', read_only=True)
    provider_code = serializers.CharField(source='provider.code', read_only=True)
    provider_name = serializers.CharField(source='provider.name', read_only=True)
    events = CourierTrackingEventSerializer(many=True, read_only=True)
    tracking_url = serializers.SerializerMethodField()
    rider = serializers.SerializerMethodField()

    class Meta:
        model = CourierConsignment
        fields = [
            'id', 'order_id', 'order_number', 'provider', 'provider_code', 'provider_name',
            'consignment_id', 'tracking_code', 'status', 'cod_amount', 'delivery_charge', 'weight',
            'tracking_message', 'tracking_url', 'created_at', 'updated_at', 'events',
            'cod_update_amount', 'cod_update_since', 'rider',
        ]

    def get_tracking_url(self, obj):
        return build_courier_tracking_url(obj)

    def get_rider(self, obj):
        """Courier's last-mile rider ({name, phone}) from the webhook, or None."""
        from api.services.courier_service import courier_rider
        return courier_rider(obj)


class CourierReturnRequestSerializer(serializers.ModelSerializer):
    order_number = serializers.CharField(source='consignment.order.order_number', read_only=True)
    tracking_code = serializers.CharField(source='consignment.tracking_code', read_only=True)

    class Meta:
        model = CourierReturnRequest
        fields = [
            'id', 'consignment', 'order_number', 'tracking_code',
            'provider_request_id', 'reason', 'status', 'created_at', 'updated_at',
        ]
