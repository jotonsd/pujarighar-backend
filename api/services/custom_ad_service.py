"""New ads from the admin's own photos or video (Ads Center → "নতুন বিজ্ঞাপন").

Formats: one photo, a carousel of 2–10 photos (each card with its own
headline and link), or one MP4 video. Media is first uploaded to the ad
account's library (free): photos → image hash, video → video id that Meta
processes for a while; the screen waits until it is ready.
Buttons: Shop now / Learn more (website visits) or Messenger / WhatsApp
(messages).
"""
import base64
import io
import re

import requests
from django.conf import settings

from api.models import SiteSetting
from api.services import social_ads_service as ads
from api.services.social_post_service import MetaError, _instagram_account_id

MAX_IMAGE_BYTES = 8 * 1024 * 1024
MAX_VIDEO_BYTES = 60 * 1024 * 1024
MAX_CARDS = 10

# button → (goal, destination, Meta CTA type)
BUTTONS = {
    'SHOP_NOW':   ('TRAFFIC', '', 'SHOP_NOW'),
    'LEARN_MORE': ('TRAFFIC', '', 'LEARN_MORE'),
    'MESSENGER':  ('MESSAGES', 'MESSENGER', 'MESSAGE_PAGE'),
    'WHATSAPP':   ('MESSAGES', 'WHATSAPP', 'WHATSAPP_MESSAGE'),
}
_HASH = re.compile(r'^[0-9a-f]{32}$')
_VIDEO = re.compile(r'^\d{5,30}$')
_URL = re.compile(r'^https://[^\s<>"]{3,500}$')


def valid_hash(h) -> bool:
    return isinstance(h, str) and bool(_HASH.match(h))


def valid_video(v) -> bool:
    return isinstance(v, str) and bool(_VIDEO.match(v))


def site() -> str:
    return settings.FRONTEND_URL.rstrip('/')


def clean_link(link: str | None) -> str:
    link = (link or '').strip()
    if not link or link == site():
        return site()  # our own shop (http only on a dev machine)
    if not _URL.match(link):
        raise MetaError('Links must start with https://')
    return link


# ── Uploads ─────────────────────────────────────────────────────────────────────

def upload_image(f) -> str:
    """A photo → JPEG (max 1920 px on the long side) → image hash."""
    if f.size > MAX_IMAGE_BYTES:
        raise MetaError('Photo is larger than 8 MB.')
    return _upload_photo(f)


def _upload_photo(f) -> str:
    from PIL import Image
    try:
        img = Image.open(f)
        img.load()
    except Exception:  # noqa: BLE001
        raise MetaError('This file is not a photo.')
    img = img.convert('RGB')
    img.thumbnail((1920, 1920))
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=88, optimize=True)
    account, token, _ = ads._ads_credentials()
    res = ads._post(f'{account}/adimages', token, {'bytes': base64.b64encode(out.getvalue()).decode()})
    images = res.get('images') or {}
    h = next(iter(images.values()), {}).get('hash') if images else None
    if not h:
        raise MetaError('Meta did not accept the photo.')
    return h


def upload_video(f) -> str:
    if f.size > MAX_VIDEO_BYTES:
        raise MetaError('Video is larger than 60 MB.')
    head = f.read(12)
    f.seek(0)
    if head[4:8] != b'ftyp':
        raise MetaError('This file is not an MP4 video.')
    account, token, _ = ads._ads_credentials()
    res = ads._check(requests.post(
        f'{ads._BASE}/{account}/advideos', data={'access_token': token, 'name': (f.name or 'video.mp4')[:100]},
        files={'source': (f.name or 'video.mp4', f, 'video/mp4')}, timeout=300))
    vid = str(res.get('id') or '')
    if not valid_video(vid):
        raise MetaError('Meta did not accept the video.')
    return vid


def video_status(video_id: str) -> dict:
    """{ready, failed, thumbnail} — Meta needs a few minutes to process a video."""
    _, token, _ = ads._ads_credentials()
    info = ads._get(video_id, token, fields='status,picture,thumbnails{uri,is_preferred}')
    st = (info.get('status') or {}).get('video_status') or ''
    thumbs = (info.get('thumbnails') or {}).get('data') or []
    thumb = next((t['uri'] for t in thumbs if t.get('is_preferred')), None) or (thumbs[0]['uri'] if thumbs else info.get('picture'))
    return {'ready': st == 'ready', 'failed': st == 'error', 'status': st, 'thumbnail': thumb or ''}


# ── Creative ────────────────────────────────────────────────────────────────────

def check(d: dict) -> dict:
    """Validates the builder's choices → normalised dict. Raises MetaError."""
    fmt = d.get('format')
    if fmt not in ('IMAGE', 'CAROUSEL', 'VIDEO'):
        raise MetaError('Pick a photo, carousel or video.')
    button = d.get('button')
    if button not in BUTTONS:
        raise MetaError('Pick a button.')
    message = (d.get('message') or '').strip()
    if not message:
        raise MetaError('Write the ad text.')
    if len(message) > 2000:
        raise MetaError('Keep the ad text under 2000 characters.')
    out = {'format': fmt, 'button': button, 'message': message,
           'headline': (d.get('headline') or '').strip()[:100],
           'description': (d.get('description') or '').strip()[:150],
           'link': clean_link(d.get('link'))}
    if fmt == 'IMAGE':
        if not valid_hash(d.get('image_hash')):
            raise MetaError('Upload a photo.')
        out['image_hash'] = d['image_hash']
    elif fmt == 'CAROUSEL':
        cards = d.get('cards')
        if not isinstance(cards, list) or not 2 <= len(cards) <= MAX_CARDS:
            raise MetaError(f'A carousel needs 2 to {MAX_CARDS} photos.')
        out['cards'] = []
        for c in cards:
            if not isinstance(c, dict) or not valid_hash(c.get('image_hash')):
                raise MetaError('Every card needs a photo.')
            out['cards'].append({'image_hash': c['image_hash'], 'headline': (c.get('headline') or '').strip()[:100],
                                 'description': (c.get('description') or '').strip()[:150],
                                 'link': clean_link(c.get('link') or out['link'])})
    else:
        if not valid_video(d.get('video_id')):
            raise MetaError('Upload a video.')
        out['video_id'] = d['video_id']
    return out


def build_creative(c: dict, placements: list[str]) -> tuple[dict, list[str]]:
    _, _, page_id = ads._ads_credentials()
    goal, _, cta_type = BUTTONS[c['button']]

    def cta(link: str) -> dict:
        if c['button'] == 'MESSENGER':
            return {'type': cta_type, 'value': {'app_destination': 'MESSENGER'}}
        if c['button'] == 'WHATSAPP':
            return {'type': cta_type, 'value': {'app_destination': 'WHATSAPP'}}
        return {'type': cta_type, 'value': {'link': link}}

    spec: dict = {'page_id': page_id}
    if c['format'] == 'IMAGE':
        spec['link_data'] = {'link': c['link'], 'message': c['message'], 'image_hash': c['image_hash'],
                             'call_to_action': cta(c['link']),
                             **({'name': c['headline']} if c['headline'] else {}),
                             **({'description': c['description']} if c['description'] else {})}
    elif c['format'] == 'CAROUSEL':
        spec['link_data'] = {
            'link': c['link'], 'message': c['message'], 'multi_share_optimized': False, 'multi_share_end_card': False,
            'call_to_action': cta(c['link']),
            'child_attachments': [{'link': x['link'], 'image_hash': x['image_hash'], 'call_to_action': cta(x['link']),
                                   **({'name': x['headline']} if x['headline'] else {}),
                                   **({'description': x['description']} if x['description'] else {})} for x in c['cards']],
        }
    else:
        st = video_status(c['video_id'])
        if not st['ready']:
            raise MetaError('Meta is still processing the video — wait a minute and try again.')
        spec['video_data'] = {'video_id': c['video_id'], 'message': c['message'], 'image_url': st['thumbnail'],
                              'call_to_action': cta(c['link']),
                              **({'title': c['headline']} if c['headline'] else {}),
                              **({'link_description': c['description']} if c['description'] else {})}

    creative: dict = {'object_story_spec': spec}
    if goal == 'TRAFFIC':
        creative['url_tags'] = ads.AD_URL_TAGS
    if 'instagram' in placements:
        try:
            ig = _instagram_account_id(page_id, SiteSetting.get().facebook_page_access_token)
            spec['instagram_user_id'] = ig
            creative['instagram_user_id'] = ig
        except MetaError:
            placements = [p for p in placements if p != 'instagram'] or ['facebook']
    return creative, placements


def ai_text(topic: str, button: str, lang: str = 'bn') -> dict:
    import json
    from api.services.blog_ai_service import _gemini
    action = {'SHOP_NOW': 'tap Shop Now to order on our website', 'LEARN_MORE': 'tap Learn More',
              'MESSENGER': 'message us on Messenger', 'WHATSAPP': 'message us on WhatsApp'}[button]
    language = 'Bangla (natural, warm, not machine-translated)' if lang == 'bn' else 'simple English'
    prompt = (
        'You write Facebook/Instagram ad text for PujariGhar, a Bangladeshi shop for puja and Hindu religious items, '
        'delivering across Bangladesh with cash on delivery.\n'
        f'The ad is about: {topic[:500]}\n\n'
        f'Write in {language}. Primary text: 2–4 short lines, respectful, no exaggerated or false claims, '
        f'end by asking people to {action}. 1–2 fitting emoji at most. Headline: under 40 characters.\n'
        'Reply as JSON: {"message": "...", "headline": "..."}'
    )
    raw = _gemini(prompt, as_json=True, temperature=0.8)
    try:
        data = json.loads(raw[raw.find('{'): raw.rfind('}') + 1])
    except ValueError:
        raise MetaError('AI reply could not be read — try again.')
    return {'message': str(data.get('message') or '').strip()[:1500], 'headline': str(data.get('headline') or '').strip()[:100]}


# ── Rebuilding a boost from its post ────────────────────────────────────────────
# Meta refuses some existing posts for some goals ("The ad's creative is
# incompatible with the objective…"): e.g. a post with a website link for
# messages, or a photo post with no link for website visits. Then the boost
# is made as a new ad from the same post's photos / video and text, with a
# button that fits the goal. (It won't carry the post's likes and comments.)

INCOMPATIBLE = re.compile(r'incompatible with the objective|not compatible with (?:the|this|your) (?:campaign )?objective', re.I)


def _photo_hash_from_url(url: str) -> str:
    if not isinstance(url, str) or not url.startswith('https://'):
        raise MetaError('The post photo could not be read.')
    resp = requests.get(url, timeout=30, stream=True)
    if not resp.ok:
        raise MetaError('The post photo could not be downloaded.')
    data = b''
    for chunk in resp.iter_content(64 * 1024):
        data += chunk
        if len(data) > MAX_IMAGE_BYTES:
            raise MetaError('The post photo is larger than 8 MB.')
    return _upload_photo(io.BytesIO(data))


def _post_media(platform: str, media_id: str) -> dict:
    """{message, link, photos: [url], video_id, thumbnail} of a live post."""
    token = SiteSetting.get().facebook_page_access_token
    if platform == 'facebook':
        p = ads._get(media_id, token, fields='message,full_picture,attachments{media_type,type,url,unshimmed_url,'
                                              'target{id},media{image{src}},subattachments.limit(10){media_type,media{image{src}}}}')
        att = ((p.get('attachments') or {}).get('data') or [{}])[0]
        subs = (att.get('subattachments') or {}).get('data') or []
        photos = [s['media']['image']['src'] for s in subs
                  if s.get('media_type') == 'photo' and (s.get('media') or {}).get('image', {}).get('src')]
        if not photos and att.get('media_type') == 'photo':
            photos = [(att.get('media') or {}).get('image', {}).get('src') or p.get('full_picture')]
        link = (att.get('unshimmed_url') or att.get('url') or '') if att.get('type') == 'share' else ''
        video = str((att.get('target') or {}).get('id') or '') if att.get('media_type') == 'video' else ''
        if not photos and not video and p.get('full_picture'):
            photos = [p['full_picture']]
        return {'message': p.get('message') or '', 'link': link, 'photos': [u for u in photos if u][:MAX_CARDS],
                'video_id': video, 'thumbnail': p.get('full_picture') or ''}
    m = ads._get(media_id, token, fields='caption,media_type,media_url,thumbnail_url,children{media_type,media_url}')
    if m.get('media_type') == 'VIDEO':
        raise MetaError('Instagram videos can only be boosted with the Reach or Engagement goal.')
    kids = (m.get('children') or {}).get('data') or []
    photos = [k['media_url'] for k in kids if k.get('media_type') == 'IMAGE' and k.get('media_url')] or [m.get('media_url')]
    return {'message': m.get('caption') or '', 'link': '', 'photos': [u for u in photos if u][:MAX_CARDS],
            'video_id': '', 'thumbnail': ''}


def creative_from_post(*, platform: str, media_id: str, goal: str, destination: str) -> dict:
    """A new creative from the post's own media and text, its button fitting
    the goal. Raises MetaError if the post can't be rebuilt."""
    _, _, page_id = ads._ads_credentials()
    post = _post_media(platform, media_id)
    message = post['message'][:2000]
    link = post['link'] if goal == 'TRAFFIC' and _URL.match(post['link'] or '') else site()

    if goal == 'MESSAGES':
        app = {'WHATSAPP': ('WHATSAPP_MESSAGE', 'WHATSAPP'),
               'INSTAGRAM_DIRECT': ('INSTAGRAM_MESSAGE', 'INSTAGRAM_DIRECT')}.get(destination, ('MESSAGE_PAGE', 'MESSENGER'))
        cta = {'type': app[0], 'value': {'app_destination': app[1]}}
    else:
        cta = {'type': 'SHOP_NOW' if goal == 'TRAFFIC' else 'LEARN_MORE', 'value': {'link': link}}

    spec: dict = {'page_id': page_id}
    if post['video_id']:
        thumb = post['thumbnail'] or video_status(post['video_id'])['thumbnail']
        spec['video_data'] = {'video_id': post['video_id'], 'message': message, 'image_url': thumb, 'call_to_action': cta}
    elif len(post['photos']) > 1:
        hashes = [_photo_hash_from_url(u) for u in post['photos']]
        spec['link_data'] = {
            'link': link, 'message': message, 'multi_share_optimized': False, 'multi_share_end_card': False,
            'call_to_action': cta,
            'child_attachments': [{'link': link, 'image_hash': h, 'call_to_action': cta} for h in hashes],
        }
    elif post['photos']:
        spec['link_data'] = {'link': link, 'message': message, 'image_hash': _photo_hash_from_url(post['photos'][0]),
                             'call_to_action': cta}
    else:
        raise MetaError('This post has no photo or video to make the ad from.')
    creative: dict = {'object_story_spec': spec}
    if goal == 'TRAFFIC':
        creative['url_tags'] = ads.AD_URL_TAGS
    return creative
