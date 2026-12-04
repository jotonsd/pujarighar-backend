import io
import logging
import zipfile

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from django.http import HttpResponse

from api.models import ProductImage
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

    images = (
        ProductImage.objects
        .filter(product_id__in=product_ids)
        .select_related('product')
        .order_by('product__name_en', 'order')
    )
    if not images:
        return ApiResponse(message='No images found for the selected products', errors='Not found', status_code=404)

    buffer = io.BytesIO()
    # One subfolder per product (name + short id prefix, so two products
    # with the exact same name never collide) — keeps a multi-product
    # export browsable instead of dumping every photo flat with cryptic
    # names.
    used_names = {}
    with zipfile.ZipFile(buffer, 'w', zipfile.ZIP_DEFLATED) as zf:
        for img in images:
            if not img.image:
                continue
            product_label = _safe_filename_part(img.product.name_en or img.product.name_bn or str(img.product_id))
            folder = f'{product_label}-{str(img.product_id)[:8]}'
            ext = img.image.name.rsplit('.', 1)[-1] if '.' in img.image.name else 'jpg'
            count = used_names.get(folder, 0)
            used_names[folder] = count + 1
            arcname = f'{folder}/{count + 1:02d}.{ext}'
            try:
                with img.image.open('rb') as f:
                    zf.writestr(arcname, f.read())
            except (FileNotFoundError, ValueError) as e:
                logger.warning(f'Skipping missing product image file for product {img.product_id}: {e}')

    response = HttpResponse(buffer.getvalue(), content_type='application/zip')
    response['Content-Disposition'] = 'attachment; filename="product-images.zip"'
    return response
