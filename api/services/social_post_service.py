"""Publishing admin "Social Post"s to the shop's Facebook Page and its linked
Instagram professional account, through Meta's Graph API.

Credentials: one Page access token (Settings → Facebook & Instagram) with
pages_manage_posts, pages_read_engagement, instagram_basic and
instagram_content_publish. The Instagram account is found from the Page
(`instagram_business_account`), so it needs no settings of its own.

Facebook
  feed : photos are uploaded unpublished (raw bytes) to /{page}/photos,
         then /{page}/feed attaches them. No photos → /{page}/feed with
         `link`, so Facebook draws the link preview card.
  story: each photo is uploaded unpublished, then /{page}/photo_stories.

Instagram (only accepts a public JPEG URL — it downloads the photo itself)
  every photo is re-encoded as a temporary JPEG under media/social_tmp/,
  served from BACKEND_URL, and deleted as soon as Instagram has it.
  feed : 1 photo → a single image; 2-10 → a carousel.
  story: one story per photo (media_type=STORIES).

Photos with music: neither API takes a song with a photo, so the browser turns
them into one MP4, which goes out instead (Facebook: /{page}/videos or
/{page}/video_stories, Instagram: a Reel or a story). It is kept under
media/social_posts/ only until it is out, like uploaded photos. When a platform
refuses it, it stays up to RETRY_FOR so the admin can try again.

Scheduling: Meta can't schedule Stories or anything on Instagram, so all
scheduling is done here — run_due_posts() is called every minute by the
api.health heartbeat thread and claims due rows atomically, so several
gunicorn workers never publish the same post twice.
"""
import logging
import os
import re
import threading
import time
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

import requests
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import close_old_connections, connection
from django.utils import timezone
from PIL import Image, ImageOps

from api.models import Product, ProductImage, SiteSetting, SocialPost

logger = logging.getLogger(__name__)

_API_VERSION = 'v24.0'
_BASE = f'https://graph.facebook.com/{_API_VERSION}'
_TIMEOUT = 60
_VIDEO_TIMEOUT = (10, 180)
_MAX_PHOTO_DIMENSION = 2048
# Instagram feed photos must sit between 4:5 (portrait) and 1.91:1
# (landscape); anything outside is padded with white rather than rejected.
_IG_MIN_RATIO = 4 / 5
_IG_MAX_RATIO = 1.91
# A post stuck in PUBLISHING this long was interrupted (server restart
# mid-publish) — surfaced as failed instead of spinning forever.
_STUCK_AFTER = timedelta(minutes=15)
# Uploads of a post that failed somewhere are kept this long, for another try.
RETRY_FOR = timedelta(hours=24)

FB = SocialPost.PLATFORM_FACEBOOK
IG = SocialPost.PLATFORM_INSTAGRAM


class MetaError(Exception):
    """A Graph API call failed — the message is Meta's own explanation,
    shown as-is to the admin (it's usually actionable)."""


# ── Graph API helpers ───────────────────────────────────────────────────────────

def _credentials() -> tuple[str, str]:
    s = SiteSetting.get()
    if not s.facebook_page_id or not s.facebook_page_access_token:
        raise MetaError('Facebook Page ID and Page access token are not set in Settings → Facebook & Instagram.')
    return s.facebook_page_id, s.facebook_page_access_token


def _check(resp: requests.Response) -> dict:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    if not resp.ok or 'error' in body:
        err = body.get('error') or {}
        msg = err.get('error_user_msg') or err.get('message') or f'HTTP {resp.status_code}'
        logger.warning(f'Meta Graph API error {resp.status_code}: {body or resp.text[:500]}')
        raise MetaError(msg)
    return body


def _get(path: str, token: str, **params) -> dict:
    return _check(requests.get(f'{_BASE}/{path}', params={**params, 'access_token': token}, timeout=_TIMEOUT))


def _post(path: str, token: str, data: dict | None = None, files=None) -> dict:
    return _check(requests.post(
        f'{_BASE}/{path}', data={**(data or {}), 'access_token': token}, files=files, timeout=_TIMEOUT,
    ))


def _instagram_account_id(page_id: str, token: str) -> str:
    info = _get(page_id, token, fields='instagram_business_account')
    ig = (info.get('instagram_business_account') or {}).get('id')
    if not ig:
        raise MetaError('No Instagram professional account is linked to this Facebook Page.')
    return ig


def get_connection_info() -> dict:
    """For the Settings page's "Check connection" button."""
    page_id, token = _credentials()
    me = _get('me', token, fields='id,name')
    if str(me.get('id')) != str(page_id):
        raise MetaError(
            f'This token belongs to "{me.get("name")}" ({me.get("id")}), not Page ID {page_id}. '
            'Use a Page access token for this Page.'
        )
    page = _get(page_id, token, fields='id,name,link,picture{url},instagram_business_account{id,username}')
    ig = page.get('instagram_business_account') or {}
    return {
        'page_id':            page.get('id'),
        'page_name':          page.get('name'),
        'page_link':          page.get('link'),
        'page_picture':       ((page.get('picture') or {}).get('data') or {}).get('url'),
        'instagram_id':       ig.get('id'),
        'instagram_username': ig.get('username'),
    }


# ── Images ──────────────────────────────────────────────────────────────────────

def to_jpeg(data: bytes, instagram_feed: bool = False) -> bytes:
    """Re-encode any image as a JPEG (WEBP product photos included) —
    optionally padded with white into Instagram's allowed feed ratios."""
    img = ImageOps.exif_transpose(Image.open(BytesIO(data)))
    if img.mode in ('RGBA', 'LA', 'P'):
        rgba = img.convert('RGBA')
        bg = Image.new('RGB', img.size, (255, 255, 255))
        bg.paste(rgba, mask=rgba.split()[-1])
        img = bg
    elif img.mode != 'RGB':
        img = img.convert('RGB')
    img.thumbnail((_MAX_PHOTO_DIMENSION, _MAX_PHOTO_DIMENSION), Image.LANCZOS)
    if instagram_feed:
        w, h = img.size
        ratio = w / h
        if ratio < _IG_MIN_RATIO or ratio > _IG_MAX_RATIO:
            nw, nh = (round(h * _IG_MIN_RATIO), h) if ratio < _IG_MIN_RATIO else (w, round(w / _IG_MAX_RATIO))
            canvas = Image.new('RGB', (nw, nh), (255, 255, 255))
            canvas.paste(img, ((nw - w) // 2, (nh - h) // 2))
            img = canvas
    out = BytesIO()
    img.save(out, format='JPEG', quality=90, optimize=True)
    return out.getvalue()


def _read_images(post: SocialPost) -> list[bytes]:
    photos = []
    for item in post.images:
        if item.get('source') == 'product':
            img = ProductImage.objects.filter(id=item.get('product_image_id')).first()
            if not img:
                continue
            with img.image.open('rb') as f:
                photos.append(f.read())
        elif item.get('path'):
            with default_storage.open(item['path'], 'rb') as f:
                photos.append(f.read())
    return photos


def video_of(post: SocialPost) -> str:
    """Path of the video that goes out instead of the photos, if there is one."""
    return next((i['path'] for i in post.images if i.get('video') and i.get('path')), '')


def _public_url(path: str) -> str:
    url = default_storage.url(path)
    return url if url.startswith('http') else f'{settings.BACKEND_URL}{url}'


def count_hashtags(text: str) -> int:
    return len(re.findall(r'(?<![\w&])#\w+', text))


# ── Facebook ────────────────────────────────────────────────────────────────────

def _fb_upload_photo(page_id: str, token: str, jpeg: bytes) -> str:
    body = _post(f'{page_id}/photos', token, {'published': 'false'},
                 files={'source': ('photo.jpg', jpeg, 'image/jpeg')})
    return body['id']


def _fb_permalink(post_id: str, token: str) -> str:
    try:
        url = _get(post_id, token, fields='permalink_url').get('permalink_url')
        if url:
            return url
    except MetaError:
        pass
    if '_' in post_id:
        page_part, story_part = post_id.split('_', 1)
        return f'https://www.facebook.com/{page_part}/posts/{story_part}'
    return f'https://www.facebook.com/{post_id}'


def _publish_facebook(post: SocialPost, photos: list[bytes]) -> dict:
    page_id, token = _credentials()
    caption = post.message.strip()

    if post.post_type == SocialPost.TYPE_STORY:
        ids = []
        for p in photos:
            photo_id = _fb_upload_photo(page_id, token, to_jpeg(p))
            story = _post(f'{page_id}/photo_stories', token, {'photo_id': photo_id})
            ids.append(story.get('post_id') or story.get('id') or photo_id)
        return {'status': 'ok', 'ids': ids, 'url': f'https://www.facebook.com/{page_id}'}

    data: dict = {}
    if photos:
        for i, p in enumerate(photos):
            data[f'attached_media[{i}]'] = f'{{"media_fbid":"{_fb_upload_photo(page_id, token, to_jpeg(p))}"}}'
        # With photos Facebook ignores `link`, so it goes into the text.
        text = '\n\n'.join(x for x in (caption, post.link) if x)
    else:
        text = caption
        if post.link:
            data['link'] = post.link
    if text:
        data['message'] = text
    result = _post(f'{page_id}/feed', token, data)
    return {'status': 'ok', 'ids': [result['id']], 'url': _fb_permalink(result['id'], token)}


def post_facebook_video(video, message: str) -> dict:
    page_id, token = _credentials()
    result = _check(requests.post(
        f'https://graph-video.facebook.com/{_API_VERSION}/{page_id}/videos',
        data={'description': message, 'access_token': token},
        files={'source': ('video.mp4', video, 'video/mp4')}, timeout=_VIDEO_TIMEOUT,
    ))
    return {'status': 'ok', 'ids': [result['id']], 'url': f'https://www.facebook.com/{page_id}/videos/{result["id"]}'}


def _publish_facebook_video(post: SocialPost, path: str) -> dict:
    with default_storage.open(path, 'rb') as video:
        if post.post_type != SocialPost.TYPE_STORY:
            return post_facebook_video(video, '\n\n'.join(x for x in (post.message.strip(), post.link) if x))
        page_id, token = _credentials()
        start = _post(f'{page_id}/video_stories', token, {'upload_phase': 'start'})
        _check(requests.post(start['upload_url'], data=video, timeout=_VIDEO_TIMEOUT, headers={
            'Authorization': f'OAuth {token}', 'offset': '0', 'file_size': str(default_storage.size(path)),
        }))
        done = _post(f'{page_id}/video_stories', token, {'upload_phase': 'finish', 'video_id': start['video_id']})
        return {'status': 'ok', 'ids': [str(done.get('post_id') or start['video_id'])], 'url': f'https://www.facebook.com/{page_id}'}


def delete_facebook_post(post_id: str) -> None:
    _, token = _credentials()
    _check(requests.delete(f'{_BASE}/{post_id}', params={'access_token': token}, timeout=_TIMEOUT))


def delete_instagram_media(media_id: str) -> None:
    """Instagram media delete (added by Meta Dec 2025) — posts, carousels
    and stories of an account linked to the Page. Needs the
    instagram_manage_contents permission on the token."""
    _, token = _credentials()
    _check(requests.delete(f'{_BASE}/{media_id}', params={'access_token': token}, timeout=_TIMEOUT))


# ── Instagram ───────────────────────────────────────────────────────────────────

def _ig_wait_ready(container_id: str, token: str, tries: int = 20) -> None:
    """Instagram fetches and processes the photo asynchronously — publishing
    before the container is FINISHED fails, so poll briefly."""
    for _ in range(tries):
        status = _get(container_id, token, fields='status_code').get('status_code')
        if status in (None, 'FINISHED', 'PUBLISHED'):
            return
        if status in ('ERROR', 'EXPIRED'):
            raise MetaError(f'Instagram could not process the photo or video (status {status}).')
        time.sleep(2)
    raise MetaError('Instagram took too long to process the photo or video.')


def _ig_publish(ig_id: str, token: str, container_id: str, tries: int = 20) -> str:
    _ig_wait_ready(container_id, token, tries)
    return _post(f'{ig_id}/media_publish', token, {'creation_id': container_id})['id']


def _publish_instagram(post: SocialPost, photos: list[bytes]) -> dict:
    if not photos:
        raise MetaError('Instagram needs at least one photo.')
    page_id, token = _credentials()
    ig_id = _instagram_account_id(page_id, token)
    is_story = post.post_type == SocialPost.TYPE_STORY

    temp_paths = []
    try:
        urls = []
        for p in photos:
            path = default_storage.save(f'social_tmp/{uuid4().hex}.jpg',
                                        ContentFile(to_jpeg(p, instagram_feed=not is_story)))
            temp_paths.append(path)
            urls.append(_public_url(path))

        if is_story:
            ids = []
            for url in urls:
                c = _post(f'{ig_id}/media', token, {'image_url': url, 'media_type': 'STORIES'})['id']
                ids.append(_ig_publish(ig_id, token, c))
            username = _get(ig_id, token, fields='username').get('username')
            return {'status': 'ok', 'ids': ids, 'url': f'https://www.instagram.com/{username}/' if username else ''}

        caption = post.message.strip()
        if len(urls) == 1:
            container = _post(f'{ig_id}/media', token, {'image_url': urls[0], 'caption': caption})['id']
        else:
            children = []
            for url in urls:
                child = _post(f'{ig_id}/media', token, {'image_url': url, 'is_carousel_item': 'true'})['id']
                _ig_wait_ready(child, token)
                children.append(child)
            container = _post(f'{ig_id}/media', token, {
                'media_type': 'CAROUSEL', 'children': ','.join(children), 'caption': caption,
            })['id']
        media_id = _ig_publish(ig_id, token, container)
        try:
            url = _get(media_id, token, fields='permalink').get('permalink') or ''
        except MetaError:
            url = ''
        return {'status': 'ok', 'ids': [media_id], 'url': url}
    finally:
        for path in temp_paths:
            try:
                default_storage.delete(path)
            except Exception:
                pass


def _publish_instagram_video(post: SocialPost, path: str) -> dict:
    page_id, token = _credentials()
    ig_id = _instagram_account_id(page_id, token)
    is_story = post.post_type == SocialPost.TYPE_STORY
    # Instagram downloads it from here; every feed video is a Reel there.
    kind = {'media_type': 'STORIES'} if is_story else {'media_type': 'REELS', 'share_to_feed': 'true', 'caption': post.message.strip()}
    container = _post(f'{ig_id}/media', token, {'video_url': _public_url(path), **kind})['id']
    media_id = _ig_publish(ig_id, token, container, tries=150)  # up to 5 minutes
    try:
        if is_story:
            url = f"https://www.instagram.com/{_get(ig_id, token, fields='username')['username']}/"
        else:
            url = _get(media_id, token, fields='permalink').get('permalink') or ''
    except Exception:  # it is out; only the link is missing
        url = ''
    return {'status': 'ok', 'ids': [media_id], 'url': url}


# ── Publishing / scheduling ─────────────────────────────────────────────────────

_PUBLISHERS = {FB: _publish_facebook, IG: _publish_instagram}
_VIDEO_PUBLISHERS = {FB: _publish_facebook_video, IG: _publish_instagram_video}


def _delete_uploads(post: SocialPost) -> None:
    changed = False
    for item in post.images:
        if item.get('source') == 'upload' and item.get('path'):
            try:
                default_storage.delete(item['path'])
            except Exception:
                pass
            item['path'] = ''
            item['url'] = ''
            changed = True
    if changed:
        post.save(update_fields=['images', 'updated_at'])


def _settled(post: SocialPost, platform: str) -> bool:
    """Out already (or removed again by the admin): never send it there twice."""
    return ((post.results or {}).get(platform) or {}).get('status') in ('ok', 'deleted')


def can_retry(post: SocialPost) -> bool:
    """It failed somewhere, and everything it was made of is still here."""
    if post.status not in (SocialPost.STATUS_PARTIAL, SocialPost.STATUS_FAILED) or all(_settled(post, p) for p in post.platforms):
        return False
    here = lambda i: bool(i.get('path')) and default_storage.exists(i['path'])
    if video := next((i for i in post.images if i.get('video')), None):
        return here(video) or bool(_instagram_copy(post))
    return all(i.get('source') == 'product' or here(i) for i in post.images)


def _instagram_copy(post: SocialPost) -> str:
    """Id of the post's video on Instagram, to fetch it from when ours is gone. A story is there for a day."""
    result = (post.results or {}).get(IG) or {}
    if result.get('status') != 'ok' or not result.get('ids'):
        return ''
    if post.post_type == SocialPost.TYPE_STORY and (not post.published_at or post.published_at < timezone.now() - timedelta(hours=23)):
        return ''
    return str(result['ids'][0])


def _restore_video(post: SocialPost) -> None:
    item = next((i for i in post.images if i.get('video')), None)
    if not item or (item.get('path') and default_storage.exists(item['path'])):
        return
    _, token = _credentials()
    url = _get(_instagram_copy(post), token, fields='media_url').get('media_url')
    if not url:
        raise MetaError('ইনস্টাগ্রাম ভিডিওটি দেয়নি। নতুন করে পোস্ট করুন।')
    resp = requests.get(url, timeout=_VIDEO_TIMEOUT)
    resp.raise_for_status()
    if resp.content[4:8] != b'ftyp':
        raise MetaError('ইনস্টাগ্রাম থেকে পাওয়া ফাইলটি MP4 ভিডিও নয়। নতুন করে পোস্ট করুন।')
    item['path'] = save_upload(resp.content, 'video.mp4')
    item['url'] = _public_url(item['path'])
    post.save(update_fields=['images', 'updated_at'])


def _publish_again(post: SocialPost) -> None:
    try:
        _restore_video(post)
    except Exception as e:
        logger.warning(f'Social post {post.id}: its video could not be fetched from Instagram: {e}')
        error = str(e) if isinstance(e, MetaError) else 'ইনস্টাগ্রাম থেকে ভিডিওটি আনা যায়নি। একটু পরে আবার চেষ্টা করুন।'
        post.results = {**post.results, **{p: {'status': 'failed', 'error': error} for p in post.platforms if not _settled(post, p)}}
        post.status = SocialPost.STATUS_PARTIAL  # it is on Instagram
        post.save(update_fields=['results', 'status', 'updated_at'])
        return
    publish(post)


def _send(post: SocialPost, platform: str, photos: list[bytes], video: str) -> dict:
    def go():
        return _VIDEO_PUBLISHERS[platform](post, video) if video else _PUBLISHERS[platform](post, photos)
    try:
        return go()
    except MetaError as e:
        # Meta's own passing trouble ("There was a problem uploading your video. Please try again.").
        # Only a video: of several photos some may be out already.
        if not video or 'try again' not in str(e).lower():
            raise
        logger.warning(f'Social post {post.id} → {platform}: {e} Trying once more.')
        time.sleep(5)
        return go()


def publish(post: SocialPost) -> None:
    """Publishes a post already claimed as PUBLISHING to each platform it isn't on yet,
    independently — one failing doesn't stop the other."""
    results = dict(post.results or {})
    todo = [p for p in post.platforms if not _settled(post, p)]
    video = video_of(post)
    try:
        photos = [] if video else _read_images(post)
    except Exception as e:
        logger.error(f'Social post {post.id}: reading photos failed: {e}', exc_info=True)
        photos = None
        for platform in todo:
            results[platform] = {'status': 'failed', 'error': f'Could not read the photos: {e}'}

    if photos is not None:
        for platform in todo:
            try:
                results[platform] = _send(post, platform, photos, video)
            except MetaError as e:
                results[platform] = {'status': 'failed', 'error': str(e)}
            except Exception as e:
                logger.error(f'Social post {post.id} → {platform} failed: {e}', exc_info=True)
                results[platform] = {'status': 'failed', 'error': f'Could not reach {platform.title()}: {e}'}
            # At once: if the server stops now, a later try must know this one is out.
            post.results = results
            post.save(update_fields=['results', 'updated_at'])

    post.results = results
    ok = any(results.get(p, {}).get('status') == 'ok' for p in post.platforms)
    post.status = (SocialPost.STATUS_PUBLISHED if all(_settled(post, p) for p in post.platforms)
                   else SocialPost.STATUS_PARTIAL if ok else SocialPost.STATUS_FAILED)
    post.published_at = (post.published_at or timezone.now()) if ok else None
    post.save(update_fields=['results', 'status', 'published_at', 'updated_at'])
    if post.status == SocialPost.STATUS_PUBLISHED:
        _delete_uploads(post)
    logger.info(f'Social post {post.id} {post.status}: {results}')


def _out_of_stock(post: SocialPost) -> bool:
    """A planned post may go out days after it was approved; its product can
    have sold out or been switched off meanwhile."""
    if not post.product_ids:
        return False
    products = Product.objects.filter(id__in=post.product_ids, is_active=True)
    return not any(p.stock_on_hand > 0 for p in products)


def run_due_posts() -> None:
    """Publish every post whose time has come. Claiming is a conditional
    UPDATE, so concurrent callers (several workers' heartbeat threads, the
    immediate-post thread) never publish the same post twice."""
    now = timezone.now()
    for post in SocialPost.objects.filter(status=SocialPost.STATUS_PUBLISHING, updated_at__lt=now - _STUCK_AFTER):
        out = any((post.results.get(p) or {}).get('status') == 'ok' for p in post.platforms)
        SocialPost.objects.filter(pk=post.pk, status=SocialPost.STATUS_PUBLISHING, updated_at=post.updated_at).update(
            status=SocialPost.STATUS_PARTIAL if out else SocialPost.STATUS_FAILED, updated_at=now,
            published_at=post.published_at or (now if out else None),
            results={**post.results, 'error': 'পোস্ট করার মাঝপথে সার্ভার বন্ধ হয়েছিল। আবার চেষ্টার আগে পেজে দেখে নিন পোস্টটি হয়ে গেছে কি না।'})
    # Nobody tried again in time: the uploads go.
    for post in SocialPost.objects.filter(
        status__in=[SocialPost.STATUS_PARTIAL, SocialPost.STATUS_FAILED, SocialPost.STATUS_DELETED],
        updated_at__lt=now - RETRY_FOR, updated_at__gt=now - RETRY_FOR - timedelta(days=7), images__contains=[{'source': 'upload'}],
    ):
        _delete_uploads(post)

    due_ids = list(SocialPost.objects.filter(
        status=SocialPost.STATUS_SCHEDULED, scheduled_at__lte=now,
    ).order_by('scheduled_at').values_list('id', flat=True)[:20])
    for pid in due_ids:
        claimed = SocialPost.objects.filter(id=pid, status=SocialPost.STATUS_SCHEDULED).update(
            status=SocialPost.STATUS_PUBLISHING, updated_at=timezone.now(),
        )
        if claimed:
            post = SocialPost.objects.get(id=pid)
            if post.ai_type and _out_of_stock(post):
                post.status = SocialPost.STATUS_CANCELLED
                post.results = {'error': 'পণ্যের স্টক শেষ বা পণ্যটি বন্ধ, তাই পোস্টটি হয়নি।'}
                post.save(update_fields=['status', 'results', 'updated_at'])
                logger.info(f'Planned social post {post.id} skipped: product out of stock')
                continue
            publish(post)


def retry(post: SocialPost) -> bool:
    """Send it again, only to where it failed. False when it can't be, or is already going out."""
    if not can_retry(post):
        return False
    results = {p: post.results[p] for p in post.platforms if _settled(post, p)}
    if not SocialPost.objects.filter(pk=post.pk, status=post.status, updated_at=post.updated_at).update(
            status=SocialPost.STATUS_PUBLISHING, results=results, updated_at=timezone.now()):
        return False
    post.refresh_from_db()
    _in_background(_publish_again, post)
    return True


def publish_soon() -> None:
    """Kick the dispatcher in the background right away (for "post now"),
    instead of waiting up to a minute for the heartbeat."""
    _in_background(run_due_posts)


def _in_background(work, *args) -> None:
    def _run():
        try:
            close_old_connections()
            work(*args)
        except Exception as e:
            logger.error(f'Social post dispatch failed: {e}', exc_info=True)
        finally:
            connection.close()
    threading.Thread(target=_run, name='social-post-publish', daemon=True).start()


def save_upload(data: bytes, filename: str) -> str:
    ext = os.path.splitext(filename)[1].lower() or '.jpg'
    return default_storage.save(f'social_posts/{uuid4().hex}{ext}', ContentFile(data))
