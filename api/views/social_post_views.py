import logging
from datetime import timedelta

from django.conf import settings
from django.core.files.storage import default_storage
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import Product, ProductImage, SocialPost
from api.permissions import IsAdmin, has_permission
from api.services import social_post_service as sps
from api.utils.pagination import paginate_queryset
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)

MAX_PHOTOS_FACEBOOK = 50
MAX_PHOTOS_INSTAGRAM = 10   # Instagram carousel limit
MAX_HASHTAGS_INSTAGRAM = 30
MAX_CAPTION_INSTAGRAM = 2200
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MIN_SCHEDULE_AHEAD = timedelta(minutes=2)
MAX_SCHEDULE_AHEAD = timedelta(days=60)


def _abs(url: str) -> str:
    return url if not url or url.startswith('http') else f'{settings.BACKEND_URL}{url}'


def _serialize(p: SocialPost) -> dict:
    return {
        'id':           str(p.id),
        'message':      p.message,
        'link':         p.link,
        'product_ids':  p.product_ids,
        'post_type':    p.post_type,
        'platforms':    p.platforms,
        'images':       [{'source': i.get('source'), 'url': i.get('url') or None} for i in p.images],
        'scheduled_at': p.scheduled_at.isoformat(),
        'is_scheduled': p.is_scheduled,
        'status':       p.status,
        'results':      p.results,
        'published_at': p.published_at.isoformat() if p.published_at else None,
        'posted_by':    p.posted_by.email if p.posted_by else None,
        'created_at':   p.created_at.isoformat(),
    }


def _error(message: str, detail: str, code: int = 422):
    return ApiResponse(message=message, errors=detail, status_code=code)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_connection_info(request):
    try:
        return ApiResponse(message='Connected', data=sps.get_connection_info())
    except sps.MetaError as e:
        return _error('Not connected', str(e))
    except Exception as e:
        logger.error(f'Social connection check failed: {e}', exc_info=True)
        return _error('Could not reach Facebook', str(e), 502)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def list_social_posts(request):
    qs = SocialPost.objects.select_related('posted_by').all()
    trash = [SocialPost.STATUS_DELETED, SocialPost.STATUS_CANCELLED]
    qs = qs.filter(status__in=trash) if request.query_params.get('view') == 'trash' else qs.exclude(status__in=trash)
    post_type = request.query_params.get('post_type')
    if post_type in (SocialPost.TYPE_FEED, SocialPost.TYPE_STORY):
        qs = qs.filter(post_type=post_type)
    page_data, pagination = paginate_queryset(qs, request, default_page_size=20)
    return ApiResponse(message='Social posts retrieved', data=[_serialize(p) for p in page_data], pagination=pagination)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def create_social_post(request):
    d = request.data
    getlist = d.getlist if hasattr(d, 'getlist') else (lambda k: d.get(k) or [])

    platforms = [p for p in dict.fromkeys(getlist('platforms')) if p in (sps.FB, sps.IG)]
    if not platforms:
        return _error('Choose a platform', 'Select Facebook and/or Instagram')

    post_type = d.get('post_type') or SocialPost.TYPE_FEED
    if post_type not in (SocialPost.TYPE_FEED, SocialPost.TYPE_STORY):
        return _error('Invalid post type', 'post_type must be FEED or STORY')

    message = (d.get('message') or '').strip()
    link = (d.get('link') or '').strip()
    if link and not link.startswith(('http://', 'https://')):
        return _error('Invalid link', 'Link must start with http:// or https://')

    raw_pids = [int(i) for i in getlist('product_ids') if str(i).isdigit()]
    product_ids = list(Product.objects.filter(pk__in=raw_pids).values_list('pk', flat=True))

    image_ids = [int(i) for i in getlist('product_image_ids') if str(i).isdigit()]
    found = {img.id: img for img in ProductImage.objects.filter(id__in=image_ids)}
    image_ids = [i for i in image_ids if i in found]
    uploads = request.FILES.getlist('images')
    photo_count = len(image_ids) + len(uploads)

    # Platform rules
    limit = MAX_PHOTOS_INSTAGRAM if sps.IG in platforms else MAX_PHOTOS_FACEBOOK
    if photo_count > limit:
        return _error('Too many photos', f'At most {limit} photos' + (' when Instagram is selected' if sps.IG in platforms else ''))
    if post_type == SocialPost.TYPE_STORY and not photo_count:
        return _error('Photo required', 'A story needs at least one photo')
    if sps.IG in platforms and not photo_count:
        return _error('Photo required', 'Instagram needs at least one photo')
    if not photo_count and not message and not link:
        return _error('Nothing to post', 'Write a message, add a link or attach a photo')
    if sps.IG in platforms and post_type == SocialPost.TYPE_FEED:
        if sps.count_hashtags(message) > MAX_HASHTAGS_INSTAGRAM:
            return _error('Too many hashtags', f'Instagram allows at most {MAX_HASHTAGS_INSTAGRAM} hashtags')
        if len(message) > MAX_CAPTION_INSTAGRAM:
            return _error('Text too long', f'Instagram captions are limited to {MAX_CAPTION_INSTAGRAM} characters')

    now = timezone.now()
    scheduled_at, is_scheduled = now, False
    raw_when = (d.get('scheduled_at') or '').strip()
    if raw_when:
        scheduled_at = parse_datetime(raw_when)
        if not scheduled_at or timezone.is_naive(scheduled_at):
            return _error('Invalid schedule time', 'scheduled_at must be an ISO datetime with timezone')
        if not (MIN_SCHEDULE_AHEAD <= scheduled_at - now <= MAX_SCHEDULE_AHEAD):
            return _error('Invalid schedule time', 'Schedule between 2 minutes and 60 days from now')
        is_scheduled = True

    images = [{'source': 'product', 'product_image_id': i, 'url': _abs(found[i].image.url)} for i in image_ids]
    saved_paths = []
    try:
        for up in uploads:
            if up.size > MAX_UPLOAD_BYTES:
                return _error('Photo too large', f'{up.name} is over 10MB')
            data = up.read()
            sps.to_jpeg(data)  # rejects anything that isn't a real image
            path = sps.save_upload(data, up.name)
            saved_paths.append(path)
            images.append({'source': 'upload', 'path': path, 'url': _abs(default_storage.url(path))})
    except Exception as e:
        for path in saved_paths:
            default_storage.delete(path)
        logger.warning(f'Social post upload rejected: {e}')
        return _error('Invalid photo', 'One of the photos could not be read as an image')

    post = SocialPost.objects.create(
        message=message, link=link, product_ids=product_ids,
        post_type=post_type, platforms=platforms, images=images,
        scheduled_at=scheduled_at, is_scheduled=is_scheduled, posted_by=request.user,
    )
    if not is_scheduled:
        sps.publish_soon()
    logger.info(f'Social post {post.id} created by {request.user.email} ({platforms}, {post_type}, scheduled={is_scheduled})')
    return ApiResponse(
        message='Scheduled' if is_scheduled else 'Publishing',
        data=_serialize(post), status_code=201,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def cancel_social_post(request, pk):
    """Cancel a scheduled post before it goes out."""
    updated = SocialPost.objects.filter(pk=pk, status=SocialPost.STATUS_SCHEDULED).update(
        status=SocialPost.STATUS_CANCELLED, updated_at=timezone.now(),
    )
    post = SocialPost.objects.filter(pk=pk).first()
    if not post:
        return _error('Not found', 'Post not found', 404)
    if not updated:
        return _error('Too late', 'This post is no longer scheduled')
    for item in post.images:
        if item.get('source') == 'upload' and item.get('path'):
            default_storage.delete(item['path'])
            item['path'] = ''
            item['url'] = ''
    post.save(update_fields=['images', 'updated_at'])
    return ApiResponse(message='Cancelled', data=_serialize(post))


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def delete_social_post_platform(request, pk, platform):
    """Delete the live copy of a post from one platform. Facebook: feed posts
    only — its API doesn't support deleting Page stories (they expire after
    24h, or can be removed in the Facebook app). Instagram: posts and stories."""
    if platform not in (sps.FB, sps.IG):
        return _error('Unknown platform', 'platform must be facebook or instagram', 404)
    post = SocialPost.objects.filter(pk=pk).first()
    if not post:
        return _error('Not found', 'Post not found', 404)
    name = 'Facebook' if platform == sps.FB else 'Instagram'
    result = (post.results or {}).get(platform) or {}
    if platform == sps.FB and post.post_type == SocialPost.TYPE_STORY:
        return _error('Not supported', "Facebook doesn't allow deleting stories through its API — it disappears after 24 hours, or delete it in the Facebook app")
    if result.get('status') != 'ok' or not result.get('ids'):
        return _error('Nothing to delete', f'There is no live {name} post for this entry')
    remove = sps.delete_facebook_post if platform == sps.FB else sps.delete_instagram_media
    try:
        for media_id in result['ids']:
            remove(media_id)
    except sps.MetaError as e:
        return _error(f'{name} refused the delete', str(e), 502)
    except Exception as e:
        logger.error(f'{name} delete failed: {e}', exc_info=True)
        return _error(f'Could not reach {name}', str(e), 502)
    post.results = {**post.results, platform: {**result, 'status': 'deleted'}}
    # Into Trash once nothing of it is live anywhere.
    if not any((post.results.get(p) or {}).get('status') == 'ok' for p in post.platforms):
        post.status = SocialPost.STATUS_DELETED
    post.save(update_fields=['results', 'status', 'updated_at'])
    return ApiResponse(message=f'Deleted from {name}', data=_serialize(post))


def delete_social_post_facebook(request, pk):
    # Earlier URL, kept so a not-yet-redeployed website still works.
    return delete_social_post_platform(request, pk, sps.FB)
