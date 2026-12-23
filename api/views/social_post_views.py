import logging
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.core.files.storage import default_storage
from django.http import FileResponse
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import Product, ProductImage, SocialPost
from api.permissions import IsAdmin, has_permission
from api.services import social_post_service as sps
from api.services.social_page_sync import sync_page_posts
from api.utils.pagination import paginate_queryset
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)

MAX_PHOTOS_FACEBOOK = 80
MAX_PHOTOS_INSTAGRAM = 10   # Instagram carousel limit
MAX_HASHTAGS_INSTAGRAM = 30
MAX_CAPTION_INSTAGRAM = 2200
MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MAX_VIDEO_BYTES = 60 * 1024 * 1024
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
        'images':       [{'source': i.get('source'), 'url': i.get('url') or None, 'video': bool(i.get('video'))} for i in p.images],
        'scheduled_at': p.scheduled_at.isoformat(),
        'is_scheduled': p.is_scheduled,
        'status':       p.status,
        'results':      p.results,
        'published_at': p.published_at.isoformat() if p.published_at else None,
        'posted_by':    p.posted_by.email if p.posted_by else None,
        'created_at':   p.created_at.isoformat(),
        'can_retry':    sps.can_retry(p),
    }


def _video_problem(video):
    if video.size > MAX_VIDEO_BYTES:
        return _error('Video too large', f'ভিডিও {MAX_VIDEO_BYTES // 1024 // 1024}MB-এর বেশি হতে পারবে না')
    head = video.read(12)
    video.seek(0)
    if head[4:8] != b'ftyp':
        return _error('Not a video', 'এটি MP4 ভিডিও নয়')
    return None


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
    # Newest first by the date each card shows, not by when it was written.
    qs = SocialPost.objects.select_related('posted_by').order_by(Coalesce('published_at', 'scheduled_at').desc(), '-created_at')
    trash = [SocialPost.STATUS_DELETED, SocialPost.STATUS_CANCELLED]
    view = request.query_params.get('view')
    if view == 'trash':
        qs = qs.filter(status__in=trash)
    elif view == 'scheduled':
        # Waiting to go out, soonest first.
        qs = qs.filter(status=SocialPost.STATUS_SCHEDULED).order_by('scheduled_at')
    else:
        # Drafts live only in the AI plan section until approved.
        # Posts planned for later only in the scheduled list; one sent with "post now" shows at once.
        qs = qs.exclude(status__in=[*trash, SocialPost.STATUS_DRAFT]).exclude(status=SocialPost.STATUS_SCHEDULED, is_scheduled=True)
    post_type = request.query_params.get('post_type')
    if post_type in (SocialPost.TYPE_FEED, SocialPost.TYPE_STORY):
        qs = qs.filter(post_type=post_type)
    page_data, pagination = paginate_queryset(qs, request, default_page_size=20)
    return ApiResponse(message='Social posts retrieved', data=[_serialize(p) for p in page_data], pagination=pagination)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def sync_social_posts(request):
    """Bring in posts made on Facebook itself; the feed asks for this when opened."""
    try:
        return ApiResponse(message='Synced', data={'changed': sync_page_posts()})
    except sps.MetaError as e:
        return _error('Facebook refused it', str(e))
    except Exception as e:
        logger.error(f'Facebook Page sync failed: {e}', exc_info=True)
        return _error('Could not reach Facebook', 'ফেসবুকের সাথে যোগাযোগ করা যায়নি', 502)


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
    # One video made in the browser (from AI Media, or photos with music) goes out instead of photos.
    # The product photos are only kept to show in our own list.
    video = request.FILES.get('video')
    if video:
        uploads = []
        problem = _video_problem(video)
        if problem:
            return problem
    photo_count = len(image_ids) + len(uploads) or int(bool(video))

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
        if video:
            path = default_storage.save(f'social_posts/{uuid4().hex}.mp4', video)
            saved_paths.append(path)
            images.append({'source': 'upload', 'video': True, 'path': path, 'url': _abs(default_storage.url(path))})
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


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def social_photo_file(request, pk):
    """A product photo's bytes through the API (which sends CORS headers, unlike
    /media/), so the browser may make a video from it."""
    photo = ProductImage.objects.filter(pk=pk).first()
    if not photo or not photo.image or not photo.image.storage.exists(photo.image.name):
        return _error('Not found', 'ছবিটি পাওয়া যায়নি', 404)
    return FileResponse(photo.image.open('rb'))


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
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def retry_social_post(request, pk):
    """Send a failed post again, only to the platforms it isn't on."""
    post = SocialPost.objects.filter(pk=pk).first()
    if not post:
        return _error('Not found', 'পোস্টটি পাওয়া যায়নি', 404)
    if not sps.retry(post):
        return _error('Cannot retry', 'পোস্টটি আবার পাঠানো যাচ্ছে না: এটি এখনই যাচ্ছে, অথবা ছবি/ভিডিও আর সার্ভারে নেই')
    logger.info(f'Social post {post.id} sent again by {request.user.email}')
    return ApiResponse(message='Publishing', data=_serialize(post))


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


# ── Ads Center (Meta Marketing API) — spends real money, so ADMIN only ───────────
# Nothing here is stored: every list and number is read live from Meta.

import re  # noqa: E402
from decimal import Decimal, InvalidOperation  # noqa: E402

from api.services import social_ads_service as ads  # noqa: E402

_CAMPAIGN_ID = re.compile(r'^\d{5,30}$')


def _meta_call(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs), None
    except sps.MetaError as e:
        return None, _error('Meta refused the request', str(e), 502)
    except Exception as e:
        logger.error(f'Meta ads call failed: {e}', exc_info=True)
        return None, _error('Could not reach Meta', str(e), 502)


def _post_lookup() -> dict[str, str]:
    """Meta post / media id → our SocialPost id, so ads of posts made here link back."""
    lookup = {}
    for pk, results in SocialPost.objects.exclude(results={}).values_list('id', 'results'):
        for r in (results or {}).values():
            for mid in (r or {}).get('ids') or []:
                lookup[str(mid)] = str(pk)
    return lookup


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def ads_account_info(request):
    data, err = _meta_call(ads.get_account_info)
    return err or ApiResponse(message='Ad account', data=data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def ads_account_daily(request):
    try:
        days = int(request.query_params.get('days') or 30)
    except ValueError:
        days = 30
    days = days if days in (7, 14, 30, 90) else 30
    data, err = _meta_call(ads.get_account_daily, days)
    return err or ApiResponse(message='Daily', data=data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def list_social_ads(request):
    status = request.query_params.get('status') or 'all'
    after = request.query_params.get('after') or ''
    try:
        limit = int(request.query_params.get('limit') or 20)
    except ValueError:
        limit = 20
    data, err = _meta_call(ads.list_ads, status, after, limit)
    if err:
        return err
    lookup = _post_lookup()
    for ad in data['ads']:
        c = ad['creative']
        ad['post_id'] = lookup.get(c['story_id']) or lookup.get(c['instagram_media_id'])
    return ApiResponse(message='Ads', data=data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsAdmin])
def ads_search(request):
    q = (request.query_params.get('q') or '').strip()
    kind = request.query_params.get('type')
    if len(q) < 2 or kind not in ('location', 'interest'):
        return ApiResponse(message='Search', data=[])
    data, err = _meta_call(ads.search_locations if kind == 'location' else ads.search_interests, q)
    return err or ApiResponse(message='Search', data=data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def ads_estimate(request):
    """Estimated daily reach / results for the boost form's audience."""
    d = request.data
    goal = d.get('goal')
    if goal not in ads.GOALS:
        return _error('Invalid goal', 'Choose a goal')
    placements = [p for p in (d.get('placements') or []) if p in ('facebook', 'instagram')] or ['facebook']
    targeting = d.get('targeting') if isinstance(d.get('targeting'), dict) else {}
    data, err = _meta_call(ads.estimate_delivery, goal=goal, targeting=targeting, placements=placements)
    return err or ApiResponse(message='Estimate', data=data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def boost_social_post(request, pk):
    post = SocialPost.objects.filter(pk=pk).first()
    if not post:
        return _error('Not found', 'Post not found', 404)
    if post.post_type != SocialPost.TYPE_FEED:
        return _error('Not supported', 'Only feed posts can be boosted, not stories')
    d = request.data
    platform = d.get('platform')
    result = (post.results or {}).get(platform) or {}
    if platform not in post.platforms or result.get('status') != 'ok' or not result.get('ids'):
        return _error('Not live', 'This post is not live on that platform')
    if platform == sps.FB and '_' not in str(result['ids'][0]):  # a video's own id, not a post id
        return _error('Not supported', 'Videos posted from AI Media can only be boosted on Facebook itself')
    goal = d.get('goal')
    if goal not in ads.GOALS:
        return _error('Invalid goal', 'Choose a goal')
    destination = d.get('destination') or ''
    if goal == 'MESSAGES' and destination not in ads.DESTINATIONS:
        return _error('Invalid destination', 'Choose Automatic, or one or two of Messenger, WhatsApp and Instagram DM')
    budget_type = d.get('budget_type')
    if budget_type not in ('DAILY', 'LIFETIME'):
        return _error('Invalid budget', 'Choose daily or total budget')
    try:
        budget = Decimal(str(d.get('budget')))
        days = int(d.get('days') or 0)
    except (InvalidOperation, TypeError, ValueError):
        return _error('Invalid budget', 'Budget and days must be numbers')
    if not budget.is_finite() or budget <= 0:
        return _error('Invalid budget', 'Budget must be more than 0')
    # days=0: runs continuously until paused or stopped (Meta allows that only with a daily budget).
    if days == 0 and budget_type != 'DAILY':
        return _error('Invalid duration', 'Running continuously needs a daily budget')
    if days < 0 or days > 90:
        return _error('Invalid duration', 'Duration must be 1-90 days, or continuous')
    targeting = d.get('targeting') or {}
    if not isinstance(targeting, dict):
        return _error('Invalid targeting', 'targeting must be an object')
    try:
        age_min, age_max = int(targeting.get('age_min', 13)), int(targeting.get('age_max', 65))
    except (TypeError, ValueError):
        return _error('Invalid age', 'Age must be a number')
    if not (13 <= age_min <= age_max <= 65):
        return _error('Invalid age', 'Age must be between 13 and 65')
    if age_min < 18 and (targeting.get('interests') or targeting.get('genders') in ([1], [2])):
        return _error('Not allowed by Meta', 'Interest or gender targeting needs minimum age 18 or more')
    placements = [p for p in (d.get('placements') or []) if p in ('facebook', 'instagram')] or ['facebook', 'instagram']
    # Business hours: {"start": 9, "end": 22} — shown only between those hours each day.
    hours = None
    raw_hours = d.get('hours')
    if raw_hours:
        try:
            hours = (int(raw_hours.get('start')), int(raw_hours.get('end')))
        except (AttributeError, TypeError, ValueError):
            return _error('Invalid hours', 'Business hours must be numbers')
        if not (0 <= hours[0] < hours[1] <= 24):
            return _error('Invalid hours', 'Business hours must be within 0-24, start before end')
        if budget_type != 'LIFETIME' or days < 1:
            return _error('Invalid hours', 'Business hours need a total budget and an end date')

    account, err = _meta_call(ads.get_account_info)
    if err:
        return err
    if account['status'] != 'ACTIVE':
        return _error('Ad account not active', f"Ad account status: {account['status']}")

    label = (post.message or '').strip().splitlines()[0] if (post.message or '').strip() else ''
    try:
        campaign_id = ads.create_boost(
            platform=platform, media_id=str(result['ids'][0]), label=label, goal=goal,
            destination=destination, budget_type=budget_type, budget=budget, currency=account['currency'], days=days,
            targeting={**targeting, 'age_min': age_min, 'age_max': age_max}, placements=placements, hours=hours,
        )
    except sps.MetaError as e:
        minimum = ads.learn_min_daily(goal, str(e))
        if minimum:
            # Remembered: the boost screen now starts from this for the goal.
            per = 'per day' if budget_type == 'DAILY' else 'per day of the run'
            return _error('Budget too low', f'For this goal Meta needs at least {account["currency"]} {minimum} {per}. '
                          f'Raise the budget and boost again.')
        return _error('Meta refused the request', str(e), 502)
    except Exception as e:
        logger.error(f'Meta ads call failed: {e}', exc_info=True)
        return _error('Could not reach Meta', str(e), 502)
    logger.info(f'Boost of post {post.id} by {request.user.email}: campaign {campaign_id}, '
                f'{budget} {account["currency"]} {budget_type} x {days or "continuous"}d')
    return ApiResponse(message='Boost created', data={'campaign_id': campaign_id}, status_code=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def social_ad_campaign_action(request, campaign_id):
    if not _CAMPAIGN_ID.match(campaign_id):
        return _error('Invalid campaign', 'Invalid campaign id')
    action = request.data.get('action')
    if action not in ('pause', 'resume', 'stop'):
        return _error('Invalid action', 'action must be pause, resume or stop')
    _, err = _meta_call(ads.set_campaign_status, campaign_id, action)
    if err:
        return err
    logger.info(f'Ad campaign {campaign_id} {action} by {request.user.email}')
    return ApiResponse(message='Updated', data={'campaign_id': campaign_id, 'action': action})


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def meta_pixel_overview(request):
    """Admin → Meta Pixel page: Meta's event counts + our sales from ads."""
    from api.services import meta_events_service as mes
    try:
        days = int(request.query_params.get('days') or 7)
    except ValueError:
        days = 7
    days = days if days in (1, 7, 30) else 7
    return ApiResponse(message='OK', data=mes.overview(days))

