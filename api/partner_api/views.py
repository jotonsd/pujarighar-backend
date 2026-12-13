import logging

from django.db.models import Prefetch
from django.utils.dateparse import parse_date
from rest_framework.decorators import (
    api_view, authentication_classes, permission_classes, throttle_classes,
)
from rest_framework.exceptions import ValidationError

from api.models import ApiPartnerOrder, Brand, Category, Product, SalesOrderItem
import secrets

from api.models import ApiPartner
from api.partner_api.auth import (
    CanPlaceOrders, IsApiPartner, PartnerRateThrottle, PartnerTokenAuthentication, TokenEndpointThrottle,
)
from api.partner_api.keys import TOKEN_TTL_SECONDS, hash_secret, issue_access_token
from api.partner_api.serializers import (
    PartnerOrderCreateSerializer, brand_data, category_data, order_data, product_data,
)
from api.partner_api.service import PartnerApiService
from api.services.product_service import ProductService
from api.utils.pagination import paginate_queryset
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)
_svc = PartnerApiService()

PRODUCT_ORDERINGS = ('newest', 'price_asc', 'price_desc', 'discount_desc')
MAX_PAGE_SIZE = 50


def partner_endpoint(methods, *, ordering=False):
    """Every partner endpoint: Bearer-token auth only (never the site's JWT/session),
    per-partner rate limit, and ordering permission where needed."""
    perms = [IsApiPartner, CanPlaceOrders] if ordering else [IsApiPartner]

    def wrap(fn):
        fn = throttle_classes([PartnerRateThrottle])(fn)
        fn = permission_classes(perms)(fn)
        fn = authentication_classes([PartnerTokenAuthentication])(fn)
        return api_view(methods)(fn)
    return wrap


def _error(e: Exception, status=400):
    if isinstance(e, ValidationError):
        detail = e.detail
        if isinstance(detail, dict) and 'message_en' in detail:
            return ApiResponse(message=str(detail['message_en']), errors=detail, status_code=status)
        return ApiResponse(message='Validation failed', errors=detail, status_code=status)
    logger.error(f'Partner API error: {e}', exc_info=True)
    return ApiResponse(message='Something went wrong. Please try again.', status_code=500)


def _page_size_capped(request):
    # paginate_queryset reads page_size itself — cap it for partners.
    try:
        size = int(request.query_params.get('page_size', 20))
    except (TypeError, ValueError):
        size = 20
    request.query_params._mutable = True
    request.query_params['page_size'] = str(max(1, min(MAX_PAGE_SIZE, size)))
    request.query_params._mutable = False


# ── auth ──────────────────────────────────────────────────────────────────────

@api_view(['POST'])
@authentication_classes([])
@permission_classes([])
@throttle_classes([TokenEndpointThrottle])
def token(request):
    """OAuth2 client-credentials: client_id + client_secret → access token.
    Accepts JSON or form body (grant_type is optional, must be
    client_credentials if sent)."""
    grant = request.data.get('grant_type', 'client_credentials')
    cid = str(request.data.get('client_id', '')).strip()
    secret = str(request.data.get('client_secret', '')).strip()
    if grant != 'client_credentials':
        return ApiResponse(message='grant_type must be client_credentials', status_code=400)
    if not cid or not secret:
        return ApiResponse(message='client_id and client_secret are required', status_code=400)
    partner = ApiPartner.objects.filter(client_id=cid).first()
    if not partner or not secrets.compare_digest(partner.client_secret_hash, hash_secret(secret)):
        return ApiResponse(message='Invalid client_id or client_secret', status_code=401)
    if not partner.is_active:
        return ApiResponse(message='This partner account is disabled. Contact PujariGhar.', status_code=403)
    return ApiResponse(message='Access token issued', data={
        'access_token': issue_access_token(partner),
        'token_type': 'Bearer',
        'expires_in': TOKEN_TTL_SECONDS,
    })


# ── catalog ───────────────────────────────────────────────────────────────────

@partner_endpoint(['GET'])
def brands(request):
    qs = Brand.objects.filter(is_active=True).order_by('name_en')
    return ApiResponse(message='Brands', data=[brand_data(b, request) for b in qs])


@partner_endpoint(['GET'])
def categories(request):
    qs = Category.objects.filter(is_active=True).order_by('order', 'name_en')
    return ApiResponse(message='Categories', data=[category_data(c) for c in qs])


@partner_endpoint(['GET'])
def products(request):
    try:
        p = request.query_params
        ordering = p.get('ordering') if p.get('ordering') in PRODUCT_ORDERINGS else 'newest'
        qs = ProductService().list_products(
            category=p.get('category'),
            brand=p.get('brand'),
            search=(p.get('search') or '').strip()[:100],
            is_package=p.get('is_package'),
            min_price=p.get('min_price') or None,
            max_price=p.get('max_price') or None,
            has_discount=(p.get('has_discount') or '').lower() == 'true',
            in_stock='true' if (p.get('in_stock') or '').lower() == 'true' else None,
            # Storefront 'newest' means "New-badge products only" — for
            # partners it's simply all products, most recently added first.
            ordering=None if ordering == 'newest' else ordering,
            channel='WEBSITE',
        )
        if ordering == 'newest':
            qs = qs.order_by('-created_at', '-id')
        _page_size_capped(request)
        page, pagination = paginate_queryset(qs, request)
        return ApiResponse(message='Products', data=[product_data(x, request) for x in page], pagination=pagination)
    except Exception as e:
        return _error(e)


@partner_endpoint(['GET'])
def product_detail(request, id_or_slug: str):
    qs = (Product.objects.filter(is_active=True)
          .select_related('category', 'brand')
          .prefetch_related('images', 'variants'))
    product = (qs.filter(id=int(id_or_slug)).first() if id_or_slug.isdigit()
               else qs.filter(slug=id_or_slug).first())
    if not product:
        return ApiResponse(message='Product not found', status_code=404)
    return ApiResponse(message='Product', data=product_data(product, request, detail=True))


# ── orders ────────────────────────────────────────────────────────────────────

def _partner_orders(partner):
    return (ApiPartnerOrder.objects.filter(partner=partner)
            .select_related('order')
            .prefetch_related(
                Prefetch('order__items', queryset=SalesOrderItem.objects.order_by('id')),
                'order__status_logs',
            ))


def _find_order(partner, key: str):
    """Look up by our order number (ORD-...) or the partner's own reference."""
    qs = _partner_orders(partner)
    return qs.filter(order__order_number=key).first() or qs.filter(partner_reference=key).first()


@partner_endpoint(['GET', 'POST'])
def orders(request):
    if request.method == 'POST':
        return _create_order(request)
    p = request.query_params
    qs = _partner_orders(request.auth)
    if p.get('status'):
        qs = qs.filter(order__status__in=[s.strip().upper() for s in p['status'].split(',') if s.strip()])
    if p.get('from') and parse_date(p['from']):
        qs = qs.filter(order__created_at__date__gte=parse_date(p['from']))
    if p.get('to') and parse_date(p['to']):
        qs = qs.filter(order__created_at__date__lte=parse_date(p['to']))
    _page_size_capped(request)
    page, pagination = paginate_queryset(qs, request)
    return ApiResponse(message='Orders', data=[order_data(x, detail=False) for x in page], pagination=pagination)


def _create_order(request):
    # Permission check for ordering (GET on the same URL doesn't need it).
    if not CanPlaceOrders().has_permission(request, None):
        return ApiResponse(message=CanPlaceOrders.message, status_code=403)
    ser = PartnerOrderCreateSerializer(data=request.data)
    if not ser.is_valid():
        return ApiResponse(message='Validation failed', errors=ser.errors, status_code=400)
    try:
        link, created = _svc.create_order(
            request.auth, ser.to_checkout_data(), ser.validated_data.get('partner_reference'),
        )
    except Exception as e:
        return _error(e)
    link = _find_order(request.auth, link.order.order_number)
    return ApiResponse(
        message='Order placed' if created else 'Order already exists for this partner_reference',
        data=order_data(link),
        status_code=201 if created else 200,
    )


@partner_endpoint(['GET'])
def order_detail(request, key: str):
    link = _find_order(request.auth, key)
    if not link:
        return ApiResponse(message='Order not found', status_code=404)
    return ApiResponse(message='Order', data=order_data(link))


@partner_endpoint(['POST'], ordering=True)
def cancel_order(request, key: str):
    link = _find_order(request.auth, key)
    if not link:
        return ApiResponse(message='Order not found', status_code=404)
    try:
        _svc.cancel_order(request.auth, link, reason=str(request.data.get('reason', '')))
    except Exception as e:
        return _error(e)
    return ApiResponse(message='Order cancelled', data=order_data(_find_order(request.auth, key)))


