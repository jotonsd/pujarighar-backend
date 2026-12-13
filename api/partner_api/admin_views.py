"""Admin dashboard management of partner API accounts (Dashboard → API
Partners). Staff JWT auth + `api_partners` permissions — completely separate
from the partner-facing API in views.py.

Secrets and portal passwords are returned exactly once, in the response of
the action that created them; only hashes are stored."""
import logging

from django.conf import settings
from django.db.models import Count, F
from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import ApiPartner
from api.partner_api.keys import generate_client_id, generate_client_secret, generate_portal_password
from api.permissions import IsAdmin, has_permission
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)
MIN_PASSWORD_LEN = 8


def _portal_url() -> str:
    return f"{settings.BACKEND_URL.rstrip('/')}/api/partner/v1/login/"


def _data(p: ApiPartner) -> dict:
    return {
        'id': str(p.id),
        'name': p.name,
        'contact_name': p.contact_name,
        'contact_phone': p.contact_phone,
        'contact_email': p.contact_email,
        'client_id': p.client_id,
        'is_active': p.is_active,
        'can_order': p.can_order,
        'rate_limit_per_minute': p.rate_limit_per_minute,
        'notes': p.notes,
        'has_portal_password': bool(p.portal_password),
        'orders_count': p.orders_count if hasattr(p, 'orders_count') else p.orders.count(),
        'last_used_at': p.last_used_at.isoformat() if p.last_used_at else None,
        'created_at': p.created_at.isoformat(),
    }


def _credentials(p: ApiPartner, *, secret: str | None = None, password: str | None = None) -> dict:
    return {
        'portal_url': _portal_url(),
        'login_email': p.contact_email,
        'password': password,
        'client_id': p.client_id,
        'client_secret': secret,
    }


class _PartnerSerializer(serializers.Serializer):
    name          = serializers.CharField(max_length=200)
    contact_name  = serializers.CharField(max_length=200, required=False, allow_blank=True, default='')
    contact_phone = serializers.CharField(max_length=20, required=False, allow_blank=True, default='')
    contact_email = serializers.EmailField()
    can_order     = serializers.BooleanField(required=False, default=True)
    is_active     = serializers.BooleanField(required=False, default=True)
    rate_limit_per_minute = serializers.IntegerField(required=False, default=60, min_value=1, max_value=1000)
    notes         = serializers.CharField(required=False, allow_blank=True, default='')
    # create only — blank means "generate one"
    password      = serializers.CharField(required=False, allow_blank=True, default='', write_only=True)

    def validate_contact_email(self, v):
        v = v.strip().lower()
        qs = ApiPartner.objects.filter(contact_email__iexact=v)
        if self.instance:
            qs = qs.exclude(pk=self.instance.pk)
        if qs.exists():
            raise serializers.ValidationError('Another API partner already uses this email.')
        return v

    def validate_password(self, v):
        if v and len(v) < MIN_PASSWORD_LEN:
            raise serializers.ValidationError(f'Password must be at least {MIN_PASSWORD_LEN} characters.')
        return v


def _get(pk) -> ApiPartner | None:
    return ApiPartner.objects.filter(pk=pk).first()


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('api_partners', 'view')])
def list_api_partners(request):
    qs = ApiPartner.objects.annotate(orders_count=Count('orders')).order_by('-created_at')
    return ApiResponse(message='API partners', data={'portal_url': _portal_url(), 'results': [_data(p) for p in qs]})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('api_partners', 'create')])
def create_api_partner(request):
    ser = _PartnerSerializer(data=request.data)
    if not ser.is_valid():
        return ApiResponse(message='Validation failed', errors=ser.errors, status_code=400)
    d = dict(ser.validated_data)
    password = d.pop('password') or generate_portal_password()
    secret, secret_hash = generate_client_secret()
    p = ApiPartner(**d, client_id=generate_client_id(), client_secret_hash=secret_hash, created_by=request.user)
    p.set_portal_password(password)
    p.save()
    logger.info(f'API partner created: {p.name} by {request.user.email}')
    return ApiResponse(message='API partner created', status_code=201, data={
        'partner': _data(p), 'credentials': _credentials(p, secret=secret, password=password),
    })


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('api_partners', 'edit')])
def update_api_partner(request, pk):
    p = _get(pk)
    if not p:
        return ApiResponse(message='Not found', status_code=404)
    ser = _PartnerSerializer(instance=p, data=request.data, partial=True)
    if not ser.is_valid():
        return ApiResponse(message='Validation failed', errors=ser.errors, status_code=400)
    fields = [k for k in ser.validated_data if k != 'password']
    for k in fields:
        setattr(p, k, ser.validated_data[k])
    if fields:
        p.save(update_fields=[*fields, 'updated_at'])
    return ApiResponse(message='Updated', data=_data(p))


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('api_partners', 'edit')])
def reset_api_partner_secret(request, pk):
    """New client secret (client_id kept). Old secret + every token issued
    with it stop working immediately (secret_version bump)."""
    p = _get(pk)
    if not p:
        return ApiResponse(message='Not found', status_code=404)
    secret, p.client_secret_hash = generate_client_secret()
    p.secret_version = F('secret_version') + 1
    p.save(update_fields=['client_secret_hash', 'secret_version', 'updated_at'])
    p.refresh_from_db()
    logger.info(f'API partner secret reset: {p.name} by {request.user.email}')
    return ApiResponse(message='Client secret reset', data={'partner': _data(p), 'credentials': _credentials(p, secret=secret)})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('api_partners', 'edit')])
def reset_api_partner_credentials(request, pk):
    """New client_id AND new client secret — the old pair stops working."""
    p = _get(pk)
    if not p:
        return ApiResponse(message='Not found', status_code=404)
    p.client_id = generate_client_id()
    secret, p.client_secret_hash = generate_client_secret()
    p.secret_version = F('secret_version') + 1
    p.save(update_fields=['client_id', 'client_secret_hash', 'secret_version', 'updated_at'])
    p.refresh_from_db()
    logger.info(f'API partner client id + secret reset: {p.name} by {request.user.email}')
    return ApiResponse(message='Client ID and secret reset', data={'partner': _data(p), 'credentials': _credentials(p, secret=secret)})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('api_partners', 'edit')])
def reset_api_partner_password(request, pk):
    """New docs-portal password: the one sent, or a generated one if blank."""
    p = _get(pk)
    if not p:
        return ApiResponse(message='Not found', status_code=404)
    password = str(request.data.get('password') or '').strip()
    if password and len(password) < MIN_PASSWORD_LEN:
        return ApiResponse(message=f'Password must be at least {MIN_PASSWORD_LEN} characters.',
                           errors={'password': [f'Password must be at least {MIN_PASSWORD_LEN} characters.']}, status_code=400)
    password = password or generate_portal_password()
    p.set_portal_password(password)
    p.save(update_fields=['portal_password', 'updated_at'])
    logger.info(f'API partner portal password reset: {p.name} by {request.user.email}')
    return ApiResponse(message='Portal password reset', data={'partner': _data(p), 'credentials': _credentials(p, password=password)})


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, IsAdmin])
def delete_api_partner(request, pk):
    p = _get(pk)
    if not p:
        return ApiResponse(message='Not found', status_code=404)
    if p.orders.exists():
        return ApiResponse(
            message='This partner has orders, so it can\'t be deleted. Disable it instead.',
            errors={'message_bn': 'এই পার্টনারের অর্ডার আছে, তাই মুছা যাবে না। নিষ্ক্রিয় করে দিন।',
                    'message_en': 'This partner has orders, so it can\'t be deleted. Disable it instead.'},
            status_code=400,
        )
    p.delete()
    return ApiResponse(message='Deleted')
