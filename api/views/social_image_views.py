"""Social Post → AI Media: make pictures with AI. Viewing needs
social_posts.view, making and deleting social_posts.create."""
import logging

from django.http import FileResponse
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import ProductImage, SiteSetting, SocialImage
from api.permissions import has_permission
from api.services import social_image_service as sis
from api.services.social_poster_service import TEXT_SIZES, clean_words, words_of
from api.utils.pagination import paginate_queryset
from api.utils.response import ApiResponse
from api.views.social_post_views import _abs, _error

logger = logging.getLogger(__name__)
CAN_VIEW = [IsAuthenticated, has_permission('social_posts', 'view')]
CAN_POST = [IsAuthenticated, has_permission('social_posts', 'create')]


def _serialize(r: SocialImage) -> dict:
    return {
        'id':               str(r.id),
        'prompt':           r.prompt,
        'style':            r.style,
        'ratio':            r.ratio,
        'words':            words_of(r),
        'overlay':          sis.clean_overlay({} if r.style == sis.POSTER or r.overlay.get('layers') else r.overlay),
        'text_size':        r.overlay.get('text_size') or 'M',  # posters only
        'banner':           sis.clean_banner(r.overlay) if r.style == sis.BANNER else None,
        'product':          {'id': r.product.id, 'name_bn': r.product.name_bn, 'name_en': r.product.name_en} if r.product else None,
        'product_image_id': r.product_image_id,
        'extra_image_ids':  r.extra_images,
        'url':              _abs(r.image.url) if r.image else None,
        'status':           r.status,
        'error':            r.error,
        'created_at':       r.created_at.isoformat(),
    }


def _photos(d) -> list[ProductImage] | None:
    """The chosen product photos, main one first; None when one of them is gone."""
    extra = d.get('extra_image_ids')
    ids = [d.get('product_image_id'), *(extra if isinstance(extra, list) else [])]
    ids = list(dict.fromkeys(str(i) for i in ids if i))
    if not all(i.isdigit() for i in ids):
        return None
    found = ProductImage.objects.select_related('product').in_bulk([int(i) for i in ids])
    return [found[int(i)] for i in ids] if len(found) == len(ids) else None


@api_view(['GET'])
@permission_classes(CAN_VIEW)
def list_social_images(request):
    sis.fail_stuck()
    page, pagination = paginate_queryset(SocialImage.objects.select_related('product'), request, default_page_size=12)
    return ApiResponse(message='AI images', data={
        'configured': bool(SiteSetting.get().agnes_api_key), 'images': [_serialize(r) for r in page],
    }, pagination=pagination)


@api_view(['POST'])
@permission_classes(CAN_POST)
def generate_social_image(request):
    d = request.data
    if not SiteSetting.get().agnes_api_key:
        return _error('Not set up', 'সেটিংস → এআই সহায়তা থেকে Agnes API কী দিন')
    style, ratio = d.get('style'), d.get('ratio') or '1:1'
    if style == 'OFFER':  # the older kind of offer picture
        style = sis.BANNER
    prompt = str(d.get('prompt') or '').strip()[:1000]
    if style not in sis.STYLES or ratio not in sis.RATIOS:
        return _error('Invalid choice', 'ধরন বা সাইজ ঠিক নেই')
    photos = _photos(d)
    if photos is None:
        return _error('Photo not found', 'পণ্যের ছবিটি পাওয়া যায়নি')
    if len(photos) > sis.MAX_PHOTOS:
        return _error('Too many photos', f'একসাথে সর্বোচ্চ {sis.MAX_PHOTOS}টি ছবি দেওয়া যায়')
    if len(photos) > 1 and style.startswith('DRESS_'):
        return _error('One photo only', 'পোশাকের ছবিতে একটি ছবিই দেওয়া যায়')
    photo = photos[0] if photos else None
    if not prompt and (style == sis.CUSTOM or not photo):
        return _error('Write a prompt', 'কী ছবি চান লিখুন, অথবা একটি পণ্য ও ধরন বেছে নিন')
    if SocialImage.objects.filter(created_at__date=timezone.localdate()).count() >= sis.MAX_PER_DAY:
        return _error('Daily limit', f'আজকের সীমা ({sis.MAX_PER_DAY}টি ছবি) শেষ — কাল আবার চেষ্টা করুন', 429)
    # The words of a poster or banner come from its own brief.
    overlay = sis.clean_overlay({} if style in (sis.POSTER, sis.BANNER) else d.get('overlay'))
    size = d.get('text_size') if d.get('text_size') in list(TEXT_SIZES) else 'M'
    row = SocialImage.objects.create(
        prompt=prompt, style=style, ratio=ratio, overlay={'text_size': size} if style == sis.POSTER else overlay,
        text_space=overlay['position'] == 'top' and bool(overlay['headline'] or overlay['sub']),
        product=photo.product if photo else None, product_image=photo,
        extra_images=[x.id for x in photos[1:]], created_by=request.user,
    )
    sis.generate_soon(row)
    logger.info(f'AI image {row.id} requested by {request.user.email}')
    return ApiResponse(message='Generating', data=_serialize(row), status_code=201)


@api_view(['POST'])
@permission_classes(CAN_POST)
def suggest_image_prompts(request):
    d = request.data
    key = SiteSetting.get().agnes_api_key
    if not key:
        return _error('Not set up', 'সেটিংস → এআই সহায়তা থেকে Agnes API কী দিন')
    photos = _photos(d)
    if not photos:
        return _error('Choose a product', 'আগে একটি পণ্য বেছে নিন')
    try:
        return ApiResponse(message='Ideas', data={'ideas': sis.suggest_prompts(photos[:sis.MAX_PHOTOS], str(d.get('style') or ''), key)})
    except sis.ImageError as e:
        return _error('AI unavailable', str(e), 503)
    except Exception as e:
        logger.warning(f'AI image ideas failed: {e}')
        return _error('AI unavailable', 'AI উত্তর দেয়নি — একটু পরে আবার চেষ্টা করুন', 503)


@api_view(['PATCH', 'DELETE'])
@permission_classes(CAN_POST)
def social_image_detail(request, pk):
    row = SocialImage.objects.filter(pk=pk).first()
    if not row:
        return _error('Not found', 'ছবিটি পাওয়া যায়নি', 404)
    if request.method == 'PATCH':  # only what is drawn over the picture
        if words_of(row):
            row.overlay = {**{k: row.overlay[k] for k in ('look', 'text_size') if k in row.overlay}, **clean_words(request.data.get('overlay'))}
        elif row.style == sis.POSTER:
            return _error('Nothing to edit', 'এই পোস্টারের লেখা ছবিরই অংশ — বদলাতে নতুন করে বানান')
        else:
            clean = sis.clean_banner if row.style == sis.BANNER else sis.clean_overlay
            row.overlay = clean(request.data.get('overlay'))
        row.save(update_fields=['overlay', 'updated_at'])
        return ApiResponse(message='Saved', data=_serialize(row))
    if row.image:
        row.image.delete(save=False)
    row.delete()
    return ApiResponse(message='Deleted', data={'id': str(pk)})


@api_view(['GET'])
@permission_classes(CAN_VIEW)
def social_image_file(request, pk):
    """The picture's bytes through the API (which sends CORS headers, unlike
    /media/), so the browser may draw text over it and save the result."""
    row = SocialImage.objects.filter(pk=pk).first()
    if not row or not row.image:
        return _error('Not found', 'ছবিটি পাওয়া যায়নি', 404)
    return FileResponse(row.image.open('rb'), content_type='image/jpeg')
