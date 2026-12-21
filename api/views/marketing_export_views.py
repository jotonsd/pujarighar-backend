import io
import logging
import zipfile

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from django.http import HttpResponse

from api.models import ProductImage, ProductVariant
from api.permissions import has_permission
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)


def _safe_filename_part(value: str) -> str:
    # Product names are free-text (Bengali, punctuation, slashes from sizes
    # like "18/13 ইঞ্চি") — not safe to drop straight into a zip entry path,
    # where "/" would be read as a subfolder separator and other characters
    # can trip up some unzip tools on Windows.
    cleaned = ''.join(c for c in value if c not in '/\\:*?"<>|').strip()
    return cleaned or 'product'


def _has_stock(product) -> bool:
    """Anything of this product left to sell? A variant product's own
    stock_on_hand can stay positive (stock booked before variants existed)
    while every variant is at 0 — and only variants can be bought — so it
    counts as in stock only if one of its active variants is. Mirrors the
    frontend's utils/stock.ts hasSellableStock."""
    variants = list(product.variants.filter(is_active=True))
    if variants:
        return any(v.stock_on_hand > 0 for v in variants)
    return product.stock_on_hand > 0


def _image_variant_in_stock(img: ProductImage) -> bool:
    # An image tagged with a visual attribute value (e.g. a specific color)
    # represents just that one color/variant group, not the whole product —
    # a product can still show overall stock from a DIFFERENT color while
    # this exact one is sold out, so the product-level stock_on_hand alone
    # isn't enough here. Only exclude when every variant actually matching
    # this photo's value is confirmed out of stock; an untagged photo, or
    # one whose value matches no real variant (shouldn't normally happen),
    # is always kept rather than risk wrongly dropping a real photo.
    if not img.visual_value_id:
        return True
    matching_variants = list(
        ProductVariant.objects.filter(
            product_id=img.product_id, is_active=True,
            attribute_values__attribute_value_id=img.visual_value_id,
        ).distinct()
    )
    if not matching_variants:
        return True
    return any(v.stock_on_hand > 0 for v in matching_variants)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('marketing_image_export', 'view')])
def export_product_images_zip(request):
    """Bundles every image of the given products into one ZIP — built for
    grabbing a batch of product photos in one click to use as Facebook ad
    creatives, instead of opening and saving each image one by one."""
    product_ids = request.data.get('product_ids')
    if not product_ids or not isinstance(product_ids, list):
        return ApiResponse(
            message='Validation failed',
            errors={'product_ids': 'Provide a non-empty list of product IDs'},
            status_code=422,
        )

    # Optional: the exact images the admin ticked in the preview. Omitted =
    # every image of the selected products (the old behaviour). Always
    # scoped to product_ids too, and the stock checks below still apply, so
    # an id can never pull in an out-of-stock or unrelated product's photo.
    image_ids = request.data.get('image_ids')
    if image_ids is not None and (not isinstance(image_ids, list) or not image_ids):
        return ApiResponse(
            message='Validation failed',
            errors={'image_ids': 'Provide a non-empty list of image IDs'},
            status_code=422,
        )

    images = (
        ProductImage.objects
        .filter(product_id__in=product_ids)
        .select_related('product')
        .order_by('product__name_en', 'order')
    )
    if image_ids is not None:
        images = images.filter(id__in=image_ids)
    if not images:
        return ApiResponse(message='No images found for the selected products', errors='Not found', status_code=404)

    buffer = io.BytesIO()
    # All images flat at the zip root (no per-product subfolders) — the
    # product name + a short id prefix is still baked into each filename so
    # two products sharing a name never collide and photos stay sortable/
    # identifiable even once extracted loose.
    used_names = {}
    added = 0
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        in_stock = {}  # product id -> _has_stock, so it's worked out once per product
        for img in images:
            if not img.image:
                continue
            # Nothing left to sell (for a variant product: every variant at
            # 0) -> skip all its photos. A product with SOME stock can still
            # have THIS photo's own color/variant sold out — that's checked
            # per image by _image_variant_in_stock.
            if img.product_id not in in_stock:
                in_stock[img.product_id] = _has_stock(img.product)
            if not in_stock[img.product_id]:
                continue
            if not _image_variant_in_stock(img):
                continue
            product_label = _safe_filename_part(img.product.name_en or img.product.name_bn or str(img.product_id))
            base_name = f'{product_label}-{str(img.product_id)[:8]}'
            ext = img.image.name.rsplit('.', 1)[-1] if '.' in img.image.name else 'jpg'
            count = used_names.get(base_name, 0)
            used_names[base_name] = count + 1
            arcname = f'{base_name}-{count + 1:02d}.{ext}'
            try:
                with img.image.open('rb') as f:
                    zf.writestr(arcname, f.read())
                added += 1
            except (FileNotFoundError, ValueError) as e:
                logger.warning(f'Skipping missing product image file for product {img.product_id}: {e}')

    # Every candidate was out of stock / missing on disk — an empty ZIP
    # would just look like a broken download.
    if added == 0:
        return ApiResponse(message='No in-stock images for the selection', errors='Not found', status_code=404)

    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="product-images.zip"'
    return response
