import logging
import secrets
from decimal import Decimal

from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated

from django.core.exceptions import ValidationError
from api.models import CourierConsignment, CourierProvider, CourierReturnRequest, SalesOrder
from api.permissions import has_permission, has_any_permission
from api.services.order_service import order_pk_filter
from api.serializers.courier_serializers import (
    CourierConsignmentSerializer, CourierProviderSerializer, CourierReturnRequestSerializer,
)
from api.services.courier_service import CourierService
from api.utils.crypto import decrypt_token, encrypt_token
from api.utils.pagination import paginate_queryset
from api.utils.response import ApiResponse, api_error

logger = logging.getLogger(__name__)
_svc = CourierService()


# ─── Providers ─────────────────────────────────────────────────────────────────

@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated])
def providers(request):
    if request.method == 'GET':
        # Also readable by anyone who can view orders — the order-details
        # "assign to courier" flow needs this list to populate its provider
        # dropdown, without requiring the full 'courier' module permission.
        if not has_any_permission(('courier', 'view'), ('orders', 'view'))().has_permission(request, None):
            return ApiResponse(message='Permission denied', errors='Forbidden', status_code=403)
        qs = _svc.list_providers()
        return ApiResponse(message='Providers retrieved', data=CourierProviderSerializer(qs, many=True, context={'request': request}).data)

    if not has_permission('courier', 'view')().has_permission(request, None):
        return ApiResponse(message='Permission denied', errors='Forbidden', status_code=403)
    data = request.data
    if not data.get('code') or not data.get('name'):
        return ApiResponse(message='Code and name are required', errors='Validation error', status_code=422)
    provider = CourierProvider.objects.create(
        code=data['code'],
        name=data['name'],
        base_url=data.get('base_url', ''),
        is_active=bool(data.get('is_active', False)),
        store_id=data.get('store_id', ''),
        webhook_verification_secret=data.get('webhook_verification_secret', ''),
        cod_fee_percent=Decimal(str(data.get('cod_fee_percent') or 0)),
    )
    if data.get('api_key'):
        provider.api_key_encrypted = encrypt_token(data['api_key'])
    if data.get('secret_key'):
        provider.secret_key_encrypted = encrypt_token(data['secret_key'])
    if data.get('username'):
        provider.username_encrypted = encrypt_token(data['username'])
    if data.get('password'):
        provider.password_encrypted = encrypt_token(data['password'])
    if data.get('client_context'):
        provider.client_context_encrypted = encrypt_token(data['client_context'])
    provider.webhook_secret_encrypted = encrypt_token(secrets.token_urlsafe(32))
    provider.save()
    payload = CourierProviderSerializer(provider, context={'request': request}).data
    # Webhook secret shown once, in plaintext, right after creation only —
    # never returned again from the GET/list endpoint.
    payload['webhook_secret'] = decrypt_token(provider.webhook_secret_encrypted)
    return ApiResponse(message='Provider created', data=payload, status_code=201)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('courier', 'edit')])
def update_provider(request, pk):
    try:
        provider = CourierProvider.objects.get(pk=pk)
    except CourierProvider.DoesNotExist:
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)

    data = request.data
    for field in ('name', 'base_url', 'store_id', 'webhook_verification_secret'):
        if field in data:
            setattr(provider, field, data[field])
    if 'is_active' in data:
        provider.is_active = bool(data['is_active'])
    if 'cod_fee_percent' in data:
        try:
            provider.cod_fee_percent = Decimal(str(data['cod_fee_percent']))
        except Exception:
            pass
    if data.get('api_key'):
        provider.api_key_encrypted = encrypt_token(data['api_key'])
    if data.get('secret_key'):
        provider.secret_key_encrypted = encrypt_token(data['secret_key'])
    if data.get('username'):
        provider.username_encrypted = encrypt_token(data['username'])
    if data.get('password'):
        provider.password_encrypted = encrypt_token(data['password'])
    if data.get('client_context'):
        provider.client_context_encrypted = encrypt_token(data['client_context'])
    provider.save()
    return ApiResponse(message='Provider updated', data=CourierProviderSerializer(provider, context={'request': request}).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('courier', 'edit')])
def regenerate_webhook_secret(request, pk):
    """Issues a brand-new webhook secret and returns it in plaintext once —
    same as at provider creation. Needed because there was previously no way
    to ever see the secret again after that first moment, so if it wasn't
    copied into the courier's own dashboard correctly at creation time,
    there was no way to fix a mismatch short of this: get a fresh, known
    value and paste it into both places."""
    try:
        provider = CourierProvider.objects.get(pk=pk)
    except CourierProvider.DoesNotExist:
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)

    provider.webhook_secret_encrypted = encrypt_token(secrets.token_urlsafe(32))
    provider.save(update_fields=['webhook_secret_encrypted', 'updated_at'])
    payload = CourierProviderSerializer(provider, context={'request': request}).data
    payload['webhook_secret'] = decrypt_token(provider.webhook_secret_encrypted)
    return ApiResponse(message='Webhook secret regenerated', data=payload)


@api_view(['POST', 'DELETE'])
@permission_classes([IsAuthenticated, has_permission('courier', 'edit')])
def provider_logo(request, pk):
    """Multipart upload (POST, field 'logo') or removal (DELETE) of the logo
    shown at checkout — its own endpoint so update_provider can stay JSON
    (multipart there would turn is_active='false' into True)."""
    try:
        provider = CourierProvider.objects.get(pk=pk)
    except CourierProvider.DoesNotExist:
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)

    if request.method == 'DELETE':
        if provider.logo:
            provider.logo.delete(save=False)
        provider.logo = None
        provider.save(update_fields=['logo', 'updated_at'])
        return ApiResponse(message='Logo removed', data=CourierProviderSerializer(provider, context={'request': request}).data)

    if 'logo' not in request.FILES:
        return ApiResponse(message='Logo file is required', errors='Validation error', status_code=422)
    provider.logo = request.FILES['logo']
    provider.save(update_fields=['logo', 'updated_at'])
    return ApiResponse(message='Logo uploaded', data=CourierProviderSerializer(provider, context={'request': request}).data)


@api_view(['GET'])
@permission_classes([AllowAny])
def delivery_partners(request):
    """Public — the cart/checkout page (including anonymous guest checkout)
    shows the active couriers as "our delivery partners". Name and logo
    only, never any of the provider's credentials or config."""
    # Fixed storefront display order (Pathao, Carrybee, Steadfast), anything
    # else in creation order after that — there's no general display-order
    # field on CourierProvider, so this is a one-off pin rather than a real
    # sort key.
    _DISPLAY_ORDER = {'PATHAO': 0, 'CARRYBEE': 1, 'STEADFAST': 2}
    partners = sorted(
        CourierProvider.objects.filter(is_active=True).order_by('id'),
        key=lambda p: (_DISPLAY_ORDER.get(p.code, 99), p.id),
    )
    return ApiResponse(message='Delivery partners retrieved', data=[
        {
            'id':   p.id,
            'code': p.code,
            'name': p.name,
            'logo': request.build_absolute_uri(p.logo.url) if p.logo else None,
        }
        for p in partners
    ])


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def provider_balance(request, pk):
    try:
        provider = CourierProvider.objects.get(pk=pk)
    except CourierProvider.DoesNotExist:
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)
    try:
        return ApiResponse(message='Balance retrieved', data=_svc.get_balance(provider))
    except Exception as e:
        logger.error(f'Courier balance error: {e}', exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def provider_police_stations(request, pk):
    try:
        provider = CourierProvider.objects.get(pk=pk)
    except CourierProvider.DoesNotExist:
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)
    try:
        return ApiResponse(message='Police stations retrieved', data=_svc.list_police_stations(provider))
    except Exception as e:
        logger.error(f'Courier police stations error: {e}', exc_info=True)
        return api_error(e)


# ─── Send order / consignments ─────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated, has_any_permission(('courier', 'edit'), ('orders', 'edit'))])
def send_to_courier(request, pk):
    try:
        order = SalesOrder.objects.get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        consignment = _svc.send_order(order, request.data.get('provider_id'), request.user, request.data.get('weight'), request.data.get('note'))
        return ApiResponse(message='Sent to courier', data=CourierConsignmentSerializer(consignment).data, status_code=201)
    except Exception as e:
        logger.error(f'Send to courier error: {e}', exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def courier_status(request, pk):
    try:
        order = SalesOrder.objects.get(**order_pk_filter(pk))
        consignment = order.courier_consignment
    except (SalesOrder.DoesNotExist, CourierConsignment.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Consignment not found', errors='Not found', status_code=404)
    try:
        updated = _svc.refresh_status(consignment)
        return ApiResponse(message='Status refreshed', data=CourierConsignmentSerializer(updated).data)
    except Exception as e:
        logger.error(f'Courier status refresh error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_any_permission(('courier', 'edit'), ('orders', 'edit'))])
def courier_cod_updated(request, pk):
    """Staff set the new amount to collect in the courier's merchant panel."""
    from api.services.courier_cod_service import mark_cod_updated
    try:
        order = SalesOrder.objects.get(**order_pk_filter(pk))
        consignment = order.courier_consignment
    except (SalesOrder.DoesNotExist, CourierConsignment.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Consignment not found', errors='Not found', status_code=404)
    updated = mark_cod_updated(consignment, request.user)
    return ApiResponse(message='Marked updated', data=CourierConsignmentSerializer(updated).data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def list_consignments(request):
    qs = CourierConsignment.objects.select_related('order', 'provider').prefetch_related('events').order_by('-created_at')
    status_filter = request.query_params.get('status')
    if status_filter:
        qs = qs.filter(status=status_filter)
    provider_code = request.query_params.get('provider_code')
    if provider_code:
        qs = qs.filter(provider__code=provider_code)
    page_data, pagination = paginate_queryset(qs, request)
    return ApiResponse(
        message='Consignments retrieved',
        data=CourierConsignmentSerializer(page_data, many=True).data,
        pagination=pagination,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def get_consignment(request, pk):
    try:
        consignment = CourierConsignment.objects.select_related('order', 'provider').prefetch_related('events').get(pk=pk)
    except CourierConsignment.DoesNotExist:
        return ApiResponse(message='Consignment not found', errors='Not found', status_code=404)
    return ApiResponse(message='Consignment retrieved', data=CourierConsignmentSerializer(consignment).data)


# ─── Return requests ────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('courier', 'create')])
def create_return_request(request):
    try:
        consignment = CourierConsignment.objects.get(pk=request.data.get('consignment_id'))
    except (CourierConsignment.DoesNotExist, ValueError, TypeError):
        return ApiResponse(message='Consignment not found', errors='Not found', status_code=404)
    try:
        rr = _svc.create_return_request(consignment, request.data.get('reason', ''), request.user)
        return ApiResponse(message='Return request created', data=CourierReturnRequestSerializer(rr).data, status_code=201)
    except Exception as e:
        logger.error(f'Create return request error: {e}', exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def get_return_request(request, pk):
    try:
        rr = CourierReturnRequest.objects.select_related('consignment__order').get(pk=pk)
    except CourierReturnRequest.DoesNotExist:
        return ApiResponse(message='Return request not found', errors='Not found', status_code=404)
    try:
        rr = _svc.refresh_return_request(rr)
        return ApiResponse(message='Return request retrieved', data=CourierReturnRequestSerializer(rr).data)
    except Exception as e:
        logger.error(f'Get return request error: {e}', exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def list_return_requests(request):
    qs = CourierReturnRequest.objects.select_related('consignment__order').order_by('-created_at')
    page_data, pagination = paginate_queryset(qs, request)
    return ApiResponse(
        message='Return requests retrieved',
        data=CourierReturnRequestSerializer(page_data, many=True).data,
        pagination=pagination,
    )


# ─── Payments (read-through to provider) ───────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def list_payments(request):
    try:
        provider = CourierProvider.objects.get(pk=request.query_params.get('provider_id'))
    except (CourierProvider.DoesNotExist, ValueError, TypeError):
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)
    try:
        return ApiResponse(message='Payments retrieved', data=_svc.list_payments(provider))
    except Exception as e:
        logger.error(f'List payments error: {e}', exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('courier', 'view')])
def get_payment(request, payment_id):
    try:
        provider = CourierProvider.objects.get(pk=request.query_params.get('provider_id'))
    except (CourierProvider.DoesNotExist, ValueError, TypeError):
        return ApiResponse(message='Provider not found', errors='Not found', status_code=404)
    try:
        return ApiResponse(message='Payment retrieved', data=_svc.get_payment(provider, payment_id))
    except Exception as e:
        logger.error(f'Get payment error: {e}', exc_info=True)
        return api_error(e)


# ─── Webhook (public, Bearer-token authenticated) ──────────────────────────────

@api_view(['POST'])
@authentication_classes([])  # bypass DRF's global JWTAuthentication — this endpoint's
                             # Authorization: Bearer header is Steadfast's own webhook
                             # token, not one of our JWTs, and would otherwise 401 first
@permission_classes([AllowAny])
def steadfast_webhook(request):
    logger.info(f'Courier webhook received: {request.data}')
    auth_header = request.META.get('HTTP_AUTHORIZATION', '')
    token = auth_header.replace('Bearer ', '').strip()

    provider = CourierProvider.objects.filter(code='STEADFAST').first()
    if not provider:
        logger.warning('Courier webhook rejected: no STEADFAST provider configured')
        return ApiResponse(message='Invalid or missing token', errors='Unauthorized', status_code=401)
    if not token or decrypt_token(provider.webhook_secret_encrypted) != token:
        logger.warning(f'Courier webhook rejected: token mismatch (got {token[:8] + "..." if token else "(empty)"})')
        return ApiResponse(message='Invalid or missing token', errors='Unauthorized', status_code=401)

    try:
        _svc.handle_webhook(request.data)
        return ApiResponse(message='Webhook received successfully.')
    except Exception as e:
        logger.error(f'Courier webhook error: {e}', exc_info=True)
        return ApiResponse(message='Failed to process webhook', errors=str(e), status_code=400)


@api_view(['POST'])
@authentication_classes([])  # same reasoning as steadfast_webhook above — this
                             # endpoint's auth is Pathao's own signature header,
                             # not one of our JWTs
@permission_classes([AllowAny])
def pathao_webhook(request):
    logger.info(f'Pathao webhook received: {request.data}')
    provider = CourierProvider.objects.filter(code='PATHAO').first()
    if not provider:
        logger.warning('Pathao webhook rejected: no PATHAO provider configured')
        return ApiResponse(message='Invalid or missing signature', errors='Unauthorized', status_code=401)

    # One-time dashboard verification handshake, sent when the webhook URL is
    # first registered (and whenever Pathao re-checks it) — not signed the
    # same way real events are, just has to echo back the value their
    # dashboard shows, proving we control this URL.
    if request.data.get('event') == 'webhook_integration':
        if not provider.webhook_verification_secret:
            logger.warning('Pathao webhook verification failed: no webhook_verification_secret configured for this provider')
            return ApiResponse(message='Not configured', errors='webhook_verification_secret is not set', status_code=500)
        _svc.notify_webhook_verified(provider)
        return ApiResponse(
            message='Webhook verified',
            status_code=202,
            headers={'X-Pathao-Merchant-Webhook-Integration-Secret': provider.webhook_verification_secret},
        )

    signature = request.META.get('HTTP_X_PATHAO_SIGNATURE', '')
    if not signature or decrypt_token(provider.webhook_secret_encrypted) != signature:
        logger.warning(f'Pathao webhook rejected: signature mismatch (got {signature[:8] + "..." if signature else "(empty)"})')
        return ApiResponse(message='Invalid or missing signature', errors='Unauthorized', status_code=401)

    try:
        _svc.handle_pathao_webhook(request.data)
        return ApiResponse(message='Webhook received successfully.')
    except Exception as e:
        logger.error(f'Pathao webhook error: {e}', exc_info=True)
        return ApiResponse(message='Failed to process webhook', errors=str(e), status_code=400)


def _carrybee_header_summary(request) -> dict:
    """Which headers Carrybee actually sent — names plus only the first 4
    characters of each value, never a full value — to find where it puts the
    webhook secret, since X-CB-Webhook-Integration-Header arrives empty."""
    sent = {
        k[5:].replace('_', '-').title(): (str(v)[:4] + '…') if v else '(empty)'
        for k, v in request.META.items()
        if k.startswith('HTTP_') and k not in ('HTTP_COOKIE', 'HTTP_AUTHORIZATION')
    }
    if 'HTTP_AUTHORIZATION' in request.META:
        sent['Authorization'] = '(present)'
    return sent


@api_view(['POST'])
@authentication_classes([])  # same reasoning as steadfast_webhook/pathao_webhook
                             # above — this endpoint's auth is Carrybee's own
                             # header, not one of our JWTs
@permission_classes([AllowAny])
def carrybee_webhook(request):
    logger.info(f'Carrybee webhook received: {request.data}')
    provider = CourierProvider.objects.filter(code='CARRYBEE').first()
    if not provider:
        logger.warning('Carrybee webhook rejected: no CARRYBEE provider configured')
        return ApiResponse(message='Invalid or missing signature', errors='Unauthorized', status_code=401)

    # Carrybee's one-time setup probe (payload {"event": "webhook.integration"},
    # sent when the webhook form is submitted on their dashboard) does NOT
    # carry the value to echo in the request at all — Carrybee's dashboard
    # shows a fixed verification value when you open the "Add Webhook" form,
    # and our endpoint has to return that exact value back as this header
    # (same shape as Pathao's one-time dashboard-shown verification secret,
    # stored in webhook_verification_secret, separate from the real ongoing
    # event secret in webhook_secret_encrypted).
    # Carrybee's docs say the webhook secret arrives in
    # X-CB-Webhook-Integration-Header, but real traffic (confirmed from
    # production logs, on both the setup probe and order events) carries it
    # in X-Carrybee-Webhook-Signature instead — read that, keeping the
    # documented name only as a fallback in case they ever switch to it.
    header_secret = (
        request.META.get('HTTP_X_CARRYBEE_WEBHOOK_SIGNATURE', '')
        or request.META.get('HTTP_X_CB_WEBHOOK_INTEGRATION_HEADER', '')
    )
    expected = decrypt_token(provider.webhook_secret_encrypted) or ''
    secret_ok = bool(header_secret and expected and secrets.compare_digest(header_secret, expected))

    if request.data.get('event') == 'webhook.integration':
        # Log whether the secret arrived and matches (never the value), so a
        # broken secret shows up on setup instead of only when real order
        # events start being rejected.
        logger.info(
            'Carrybee webhook integration check: secret header '
            + ('missing' if not header_secret else ('matches' if secret_ok else 'does NOT match'))
        )
        if not provider.webhook_verification_secret:
            logger.warning('Carrybee webhook integration check failed: no webhook_verification_secret configured for this provider')
            return ApiResponse(message='Not configured', errors='webhook_verification_secret is not set', status_code=500)
        # Same "Webhook Verified" admin notification + Telegram ping Pathao's
        # handshake sends.
        _svc.notify_webhook_verified(provider)
        return ApiResponse(
            message='Webhook received successfully.',
            status_code=202,
            headers={'X-CB-Webhook-Integration-Header': provider.webhook_verification_secret},
        )

    if not secret_ok:
        sent = _carrybee_header_summary(request)
        logger.warning(
            f'Carrybee webhook rejected: secret mismatch (got {header_secret[:8] + "..." if header_secret else "(empty)"}); '
            f'headers sent: {sent}'
        )
        return ApiResponse(message='Invalid or missing signature', errors='Unauthorized', status_code=401)

    try:
        _svc.handle_carrybee_webhook(request.data)
        return ApiResponse(
            message='Webhook received successfully.',
            status_code=202,
            headers={'X-CB-Webhook-Integration-Header': provider.webhook_verification_secret},
        )
    except Exception as e:
        logger.error(f'Carrybee webhook error: {e}', exc_info=True)
        return ApiResponse(message='Failed to process webhook', errors=str(e), status_code=400)
