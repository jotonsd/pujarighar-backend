import logging
from decimal import Decimal
from urllib.parse import urlparse, parse_qs
from uuid import UUID
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated
from django.core.cache import cache
from django.db import transaction
from django.db.models import Sum, Subquery, OuterRef, DecimalField, Value, F
from django.db.models.deletion import ProtectedError
from django.db.models.functions import Coalesce

from api.models import Product, ProductImage, Category, SalesOrderItem, ProductView, SearchLog, ProductVariant
from api.serializers.product_serializers import ProductSerializer, ProductImageSerializer, CategorySerializer
from api.services.product_service import ProductService
from api.utils.response import ApiResponse
from api.utils.pagination import paginate_queryset
from api.utils.visitor import get_visitor
from api.permissions import has_permission

logger = logging.getLogger(__name__)
_svc = ProductService()


def _ctx(request):
    return {'request': request}


# list_products' 180s cache has no per-product invalidation of its own —
# the full-path cache key includes no concept of "this data changed". A
# create/update/image-upload landing inside that 180s window kept serving
# the pre-change response (e.g. a brand-new product's images missing from
# the admin list, even though the product's own detail page — a separate,
# uncached endpoint — showed them correctly) for up to 3 minutes. Bumping
# this version key on every product/image mutation and folding it into the
# cache key below orphans every previously-cached entry instantly, without
# needing pattern-based deletion (which the DatabaseCache fallback can't do
# — only django-redis's delete_pattern can, and this works identically on
# both backends).
def _bump_products_cache_version():
    cache.set('products_list_cache_version', cache.get('products_list_cache_version', 0) + 1, None)


@api_view(['GET'])
@permission_classes([AllowAny])
def list_products(request):
    try:
        include_inactive = request.query_params.get('include_inactive', '').lower() == 'true'
        ordering_param = request.query_params.get('ordering')
        # ProductService.list_products skips its personalization branch
        # entirely whenever an explicit `ordering` is passed (e.g. the
        # homepage's "New Arrivals"/"Trendy" rails) — making the response
        # identical for every visitor, so it's safe to cache by the query
        # string alone. Never caches the default/no-ordering path, which IS
        # personalized per user/guest, or the admin's include_inactive view.
        cache_key = None
        if ordering_param and not include_inactive:
            version = cache.get('products_list_cache_version', 0)
            cache_key = f'list_products:v{version}:' + request.get_full_path()
            cached = cache.get(cache_key)
            if cached is not None:
                return ApiResponse(**cached)

        # Personalized default ordering is a storefront-only concern — admin
        # staff browsing the catalog (who also trigger ProductView rows when
        # opening a product's edit page) should still get a stable, predictable
        # listing, not one reshuffled by their own recent admin activity.
        user, guest_id = get_visitor(request)
        is_staff = user is not None and user.role.code != 'CUSTOMER'
        channel = 'MOBILE_APP' if request.headers.get('X-Client-Platform') == 'mobile_app' else 'WEBSITE'
        qs = _svc.list_products(
            category=request.query_params.get('category'),
            brand=request.query_params.get('brand'),
            search=request.query_params.get('search', ''),
            is_package=request.query_params.get('is_package'),
            min_price=request.query_params.get('min_price'),
            max_price=request.query_params.get('max_price'),
            include_inactive=include_inactive,
            ordering=request.query_params.get('ordering'),
            has_discount=request.query_params.get('has_discount', '').lower() == 'true',
            is_active=request.query_params.get('is_active'),
            badges=request.query_params.get('badges'),
            payment_method=request.query_params.get('payment_method'),
            in_stock=request.query_params.get('in_stock'),
            personalize_user=None if is_staff else user,
            personalize_guest_id='' if is_staff else guest_id,
            channel=channel,
            # Opt-in only — admin Product List and POS keep one row per
            # product; only the storefront grids pass this explicitly.
            expand_variants=request.query_params.get('expand_variants', '').lower() == 'true',
        )
        page_data, pagination = paginate_queryset(qs, request)

        search = request.query_params.get('search', '').strip()
        if search and (user or guest_id):
            SearchLog.objects.create(user=user, guest_id=guest_id, query=search[:200])

        response_kwargs = dict(
            message="Products retrieved successfully",
            data=ProductSerializer(page_data, many=True, context=_ctx(request)).data,
            pagination=pagination,
        )
        if cache_key:
            cache.set(cache_key, response_kwargs, 180)
        return ApiResponse(**response_kwargs)
    except Exception as e:
        logger.error(f"List products error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('products', 'create')])
def create_product(request):
    serializer = ProductSerializer(data=request.data, context=_ctx(request))
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        product = _svc.create_product(serializer.validated_data)
        _bump_products_cache_version()
        return ApiResponse(
            message="Product created",
            data=ProductSerializer(product, context=_ctx(request)).data,
            status_code=status.HTTP_201_CREATED,
        )
    except Exception as e:
        logger.error(f"Create product error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_recommended_products(request):
    user, guest_id = get_visitor(request)
    try:
        limit = int(request.query_params.get('limit', 12))
    except ValueError:
        limit = 12
    products = _svc.get_recommended_products(user, guest_id, limit=limit)
    if request.query_params.get('expand_variants', '').lower() == 'true':
        products = _svc._explode_variants(products)[:limit]
    return ApiResponse(
        message="Recommended products retrieved",
        data=ProductSerializer(products, many=True, context=_ctx(request)).data,
    )


@api_view(['GET'])
@permission_classes([AllowAny])
def get_similar_products(request, pk):
    try:
        limit = int(request.query_params.get('limit', 12))
    except ValueError:
        limit = 12

    def _compute():
        products = _svc.get_similar_products(pk, limit=limit)
        return ProductSerializer(products, many=True, context=_ctx(request)).data

    # Per-product, not per-visitor — identical for every caller asking
    # about the same product.
    data = cache.get_or_set(f'similar_products:{pk}:{limit}', _compute, 600)
    return ApiResponse(message="Similar products retrieved", data=data)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_product(request, pk):
    try:
        product = _svc.get_product(pk)
        user, guest_id = get_visitor(request)
        if user or guest_id:
            ProductView.objects.create(user=user, guest_id=guest_id, product=product)
        return ApiResponse(
            message="Product retrieved",
            data=ProductSerializer(product, context=_ctx(request)).data,
        )
    except Product.DoesNotExist:
        return ApiResponse(message="Product not found", errors="Not found", status_code=404)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_product_by_slug(request, slug):
    try:
        product = _svc.get_product_by_slug(slug)
        user, guest_id = get_visitor(request)
        if user or guest_id:
            ProductView.objects.create(user=user, guest_id=guest_id, product=product)
        return ApiResponse(
            message="Product retrieved",
            data=ProductSerializer(product, context=_ctx(request)).data,
        )
    except Product.DoesNotExist:
        return ApiResponse(message="Product not found", errors="Not found", status_code=404)


# Prefix for a product/variant QR code's payload — generated once on the
# website admin's Product Edit page (client-side, via the `qrcode` npm
# package already used for the Play-Store-promo QR) and scanned here from
# the app's POS screen. A variant gets its own QR keyed by the variant's own
# UUID (already unique/stable) rather than inventing a new "base SKU +
# suffix" concatenation convention that doesn't exist anywhere else in this
# codebase.
_QR_SKU_PREFIX = 'PG-SKU:'
_QR_VARIANT_PREFIX = 'PG-VARIANT:'


def _extract_qr_code(raw: str) -> str:
    """The sticker now encodes a real, openable website URL (so a plain
    camera-app scan lands on the product page instead of showing bare
    text) — see ProductQrCode.tsx. That URL carries the original
    `PG-SKU:`/`PG-VARIANT:` payload as its own `code` query param, so both
    our in-app scanner (which sends the raw decoded text straight here) and
    anything that ever looked at an *old*, pre-URL sticker (bare payload,
    no query string) resolve the same way. Falls back to returning the
    input unchanged when there's no `?code=` to find."""
    if '?code=' not in raw and '&code=' not in raw:
        return raw
    query = urlparse(raw).query
    parsed = parse_qs(query).get('code')
    return parsed[0] if parsed else raw


class _QrResolveError(Exception):
    def __init__(self, status_code: int, message: str, message_bn: str, message_en: str):
        self.status_code = status_code
        self.message = message
        self.message_bn = message_bn
        self.message_en = message_en


def _resolve_qr_code(raw: str) -> tuple[Product, int | None]:
    """Shared by the staff-only `scan_product` (full product payload, for
    POS) and the public `resolve_qr_code` (bare IDs only, for the website's
    external-scan redirect page) — same parsing, same lookup, different
    amount of data handed back afterward."""
    code = _extract_qr_code(raw.strip())
    try:
        if code.startswith(_QR_VARIANT_PREFIX):
            variant_key = code[len(_QR_VARIANT_PREFIX):].strip()
            # Stickers printed before the UUID->bigint migration carry the
            # variant's old UUID — looked up via legacy_uuid instead of id.
            lookup = {'id': variant_key} if variant_key.isdigit() else {'legacy_uuid': UUID(variant_key)}
            variant = ProductVariant.objects.select_related('product').get(**lookup)
            return variant.product, variant.id
        elif code.startswith(_QR_SKU_PREFIX):
            return Product.objects.get(sku=code[len(_QR_SKU_PREFIX):]), None
        else:
            raise _QrResolveError(
                400, "Unrecognized QR code",
                'অপরিচিত QR কোড', 'Unrecognized QR code',
            )
    except (Product.DoesNotExist, ProductVariant.DoesNotExist, ValueError):
        raise _QrResolveError(
            404, "Product not found for this QR code",
            'এই QR কোডের জন্য কোনো পণ্য পাওয়া যায়নি', 'Product not found for this QR code',
        )


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('pos', 'create')])
def scan_product(request):
    try:
        product, variant_id = _resolve_qr_code(request.query_params.get('code', ''))
    except _QrResolveError as e:
        return ApiResponse(
            message=e.message,
            errors={'message_bn': e.message_bn, 'message_en': e.message_en},
            status_code=e.status_code,
        )
    return ApiResponse(
        message="Product resolved",
        data={'product': ProductSerializer(product, context=_ctx(request)).data, 'variant_id': variant_id},
    )


@api_view(['GET'])
@permission_classes([AllowAny])
def resolve_qr_code(request):
    """Backs the website's public `/[locale]/qr` redirect page — a plain
    camera-app scan of a product/variant sticker opens that page (see
    ProductQrCode.tsx), which calls this to turn the code into a product id
    to redirect to, then lands on the normal product detail page. No
    product data is returned here, just the id — anything more belongs on
    the actual product page, not duplicated in this redirect hop."""
    try:
        product, variant_id = _resolve_qr_code(request.query_params.get('code', ''))
    except _QrResolveError as e:
        return ApiResponse(
            message=e.message,
            errors={'message_bn': e.message_bn, 'message_en': e.message_en},
            status_code=e.status_code,
        )
    return ApiResponse(
        message="Product resolved",
        data={'product_id': product.id, 'slug': product.slug, 'variant_id': variant_id},
    )


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('products', 'edit')])
def update_product(request, pk):
    try:
        product = _svc.get_product(pk)
    except Product.DoesNotExist:
        return ApiResponse(message="Product not found", errors="Not found", status_code=404)
    serializer = ProductSerializer(product, data=request.data, partial=True, context=_ctx(request))
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        updated = _svc.update_product(product, serializer.validated_data)
        _bump_products_cache_version()
        return ApiResponse(
            message="Product updated",
            data=ProductSerializer(updated, context=_ctx(request)).data,
        )
    except Exception as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


# A product can only be hard-deleted if it was never actually SOLD
# (SalesOrderItem, real PROTECT), isn't used as a component inside a
# package (ProductPackageItem, real PROTECT), and has no CASH-paid stock
# movement — real money was already spent on that stock, so it shouldn't
# just vanish. CREDIT-only stock history (never paid for in cash) is
# cascade-deleted along with the product, on the assumption that un-sold,
# unpaid stock is safe to discard. Note: StockMovement.product is itself a
# DB-level PROTECT, so credit movements must be cleared explicitly before
# the product can be removed; that's the only reason
# _delete_product_or_raise exists instead of a bare product.delete().
_DELETE_BLOCK_REASONS = {
    'SalesOrderItem':     ('এটি অর্ডার করা হয়েছে', 'It has been ordered'),
    'StockMovement':      ('এর নগদ ক্রয় এন্ট্রি আছে', 'It has a cash purchase entry'),
    'ProductPackageItem': ('এটি একটি প্যাকেজের উপাদান', 'It is used as a component inside a package'),
}


def _delete_reason(exc: ProtectedError) -> tuple:
    blocking = next(iter(exc.protected_objects), None)
    model_name = type(blocking).__name__ if blocking else ''
    return _DELETE_BLOCK_REASONS.get(model_name, ('মুছে ফেলা যাচ্ছে না', 'Cannot be deleted'))


def _delete_product_or_raise(product: Product) -> None:
    """Raises ProtectedError (caught by callers) if the product has been
    sold, is used inside a package, or has any cash-paid stock purchase —
    otherwise removes it along with its (credit-only) stock ledger,
    atomically."""
    cash_movements = list(product.stock_movements.filter(payment_method='CASH'))
    if cash_movements:
        raise ProtectedError('Product has cash-paid stock movements', cash_movements)

    with transaction.atomic():
        product.stock_movements.all().delete()
        product.delete()


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('products', 'delete')])
def delete_product(_request, pk):
    try:
        product = _svc.get_product(pk)
    except Product.DoesNotExist:
        return ApiResponse(message="Product not found", errors="Not found", status_code=404)

    try:
        _delete_product_or_raise(product)
        _bump_products_cache_version()
        return ApiResponse(message="Product deleted")
    except ProtectedError as e:
        reason_bn, reason_en = _delete_reason(e)
        return ApiResponse(
            message=reason_en,
            errors={'message_bn': reason_bn, 'message_en': reason_en},
            status_code=409,
        )


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('products', 'edit')])
def bulk_update_product_status(request):
    ids = request.data.get('ids') or []
    is_active = request.data.get('is_active')
    if not ids or is_active is None:
        return ApiResponse(message="ids and is_active are required", status_code=422)
    updated = Product.objects.filter(id__in=ids).update(is_active=bool(is_active))
    _bump_products_cache_version()
    return ApiResponse(message="Products updated", data={'updated': updated})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('products', 'delete')])
def bulk_delete_products(request):
    ids = request.data.get('ids') or []
    if not ids:
        return ApiResponse(message="ids is required", status_code=422)

    deleted = 0
    skipped = []
    for product in Product.objects.filter(id__in=ids):
        name = product.name_en or product.name_bn
        try:
            _delete_product_or_raise(product)
            deleted += 1
        except ProtectedError as e:
            reason_bn, reason_en = _delete_reason(e)
            skipped.append({
                'id': product.id,
                'name': name,
                'reason_bn': reason_bn,
                'reason_en': reason_en,
            })

    if deleted:
        _bump_products_cache_version()
    return ApiResponse(message="Bulk delete complete", data={'deleted': deleted, 'skipped': skipped})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('products', 'edit')])
def mark_qr_printed(request):
    """Bumps qr_printed_count on whichever products/variants a bulk sticker
    print run just covered — called by the "Mark as printed" button on the
    bulk QR listing page (AllProductQrCodes.tsx), separately from the
    browser's own Print action, since opening the print dialog isn't proof
    anything actually came out of the printer. Cumulative, not a snapshot:
    repeated partial print runs (e.g. ran out of label paper halfway) each
    add their own quantity rather than overwriting the running total, so
    "stock not yet covered by a printed sticker" stays accurate."""
    items = request.data.get('items') or []
    if not items:
        return ApiResponse(message="items is required", status_code=422)

    product_qty = {}
    variant_qty = {}
    for item in items:
        kind = item.get('type')
        obj_id = item.get('id')
        try:
            qty = max(0, int(item.get('quantity', 0)))
        except (TypeError, ValueError):
            continue
        if not obj_id or qty == 0:
            continue
        bucket = product_qty if kind == 'product' else variant_qty if kind == 'variant' else None
        if bucket is None:
            continue
        bucket[obj_id] = bucket.get(obj_id, 0) + qty

    updated = 0
    for pid, qty in product_qty.items():
        updated += Product.objects.filter(id=pid).update(qr_printed_count=F('qr_printed_count') + qty)
    for vid, qty in variant_qty.items():
        updated += ProductVariant.objects.filter(id=vid).update(qr_printed_count=F('qr_printed_count') + qty)

    return ApiResponse(message="QR print counts updated", data={'updated': updated})


def _maybe_set_visual_attribute_type(product, images):
    """First time any photo on this product is tagged with a value, that
    value's attribute type becomes the product's visual_attribute_type
    (almost always Color) — fully automatic, no separate "which type do
    your photos vary by" admin control needed, per the design decision in
    the variant plan. Never overwrites an already-set type."""
    if product.visual_attribute_type_id:
        return
    tagged = next((img for img in images if img.visual_value_id), None)
    if not tagged:
        return
    product.visual_attribute_type_id = tagged.visual_value.attribute_type_id
    product.save(update_fields=['visual_attribute_type_id'])


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('products', 'edit')])
def add_product_image(request, pk):
    try:
        product = _svc.get_product(pk)
    except Product.DoesNotExist:
        return ApiResponse(message="Product not found", errors="Not found", status_code=404)

    files = request.FILES.getlist('images') or (
        [request.FILES['image']] if 'image' in request.FILES else []
    )
    if not files:
        return ApiResponse(message="No image provided", errors="images is required", status_code=422)

    # Index-aligned with `images` — one visual_value id per uploaded file
    # (the multipart form repeats the `visual_value_ids` key once per file,
    # in the same order). Missing/short lists, or a blank entry, just leave
    # that image untagged (visual_value=None).
    visual_value_ids = request.data.getlist('visual_value_ids') if hasattr(request.data, 'getlist') else []
    current_count = product.images.count()
    created = []
    for i, file in enumerate(files):
        value_id = visual_value_ids[i] if i < len(visual_value_ids) else ''
        img = ProductImage.objects.create(
            product=product,
            image=file,
            alt_bn=request.data.get('alt_bn', ''),
            alt_en=request.data.get('alt_en', ''),
            order=current_count + i,
            visual_value_id=value_id or None,
        )
        created.append(img)

    _maybe_set_visual_attribute_type(product, created)
    _bump_products_cache_version()

    return ApiResponse(
        message=f"{len(created)} image(s) uploaded",
        data=ProductImageSerializer(created, many=True, context=_ctx(request)).data,
        status_code=201,
    )


@api_view(['DELETE', 'PATCH'])
@permission_classes([IsAuthenticated, has_permission('products', 'edit')])
def delete_product_image(request, pk, image_id):
    try:
        img = ProductImage.objects.get(pk=image_id, product_id=pk)
    except ProductImage.DoesNotExist:
        return ApiResponse(message="Image not found", errors="Not found", status_code=404)

    if request.method == 'PATCH':
        # Re-tag an already-uploaded image's visual value without
        # re-uploading it — used by the edit-product page.
        if 'visual_value_id' in request.data:
            img.visual_value_id = request.data.get('visual_value_id') or None
            img.save(update_fields=['visual_value_id'])
            _maybe_set_visual_attribute_type(img.product, [img])
            _bump_products_cache_version()
        return ApiResponse(message="Image updated", data=ProductImageSerializer(img, context=_ctx(request)).data)

    img.image.delete(save=False)
    img.delete()
    _bump_products_cache_version()
    return ApiResponse(message="Image deleted")


@api_view(['GET'])
@permission_classes([AllowAny])
def popular_by_category(request):
    try:
        cached = cache.get('popular_by_category')
        if cached is not None:
            return ApiResponse(message="Popular by category", data=cached)

        sold_sq = Subquery(
            SalesOrderItem.objects.filter(
                product_id=OuterRef('pk'),
                order__status__in=['CONFIRMED', 'PACKED', 'ASSIGNED', 'PICKED', 'ON_THE_WAY', 'DELIVERED', 'PARTIALLY_DELIVERED'],
            ).values('product_id').annotate(total=Sum('quantity')).values('total')[:1],
            output_field=DecimalField(max_digits=12, decimal_places=2),
        )

        categories = Category.objects.filter(is_active=True).order_by('order', 'name_bn')
        result = []
        for cat in categories:
            products = list(
                Product.objects
                .filter(category=cat, is_active=True, is_package=False)
                .select_related('category', 'brand')
                .prefetch_related('images', 'variants')
                .annotate(total_sold=Coalesce(sold_sq, Value(Decimal('0')), output_field=DecimalField()))
                .order_by('-total_sold')[:12]
            )
            products = _svc._explode_variants(products)[:12]
            if products:
                result.append({
                    'category': CategorySerializer(cat).data,
                    'products': ProductSerializer(products, many=True, context={'request': request}).data,
                })
        cache.set('popular_by_category', result, 600)
        return ApiResponse(message="Popular by category", data=result)
    except Exception as e:
        logger.error(f"popular_by_category error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=500)
