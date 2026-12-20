"""AI pictures for Social Post → AI Media, made with Agnes AI.

The image model alone only touches up a product photo: it keeps the old
background and framing. So a picture takes three calls:
  1. a vision/text model looks at the product and plans a new scene
     (the admin's own prompt leads),
  2. the image model cuts the product out of its old background,
  3. the image model builds the planned scene around the cut-out.
If 1 or 2 fails, step 3 still runs with a plainer prompt or the original photo.

The prompt of these pictures forbids text, since image models misspell Bengali.
An offer banner (social_banner_service) and a poster (social_poster_service) are
planned as an advert, with words that the browser draws over the picture.

This takes 15-90 seconds, so it runs in a background thread and the page
polls the row's status. Nothing is posted from here: the admin sends a
finished picture to the normal post form.
"""
import base64
import logging
import re
import threading
import time
from datetime import timedelta
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from uuid import uuid4

import requests
from django.core.files.base import ContentFile
from django.db import close_old_connections, connection
from django.utils import timezone
from PIL import Image, ImageChops

from api.models import ProductImage, SiteSetting, SocialImage
from api.services.social_post_service import to_jpeg

logger = logging.getLogger(__name__)

_API = 'https://apihub.agnes-ai.com/v1'
_IMAGE_MODEL = 'agnes-image-2.5-flash'
_TEXT_MODEL = 'agnes-2.5-flash'
_TEXT_TIMEOUT = (10, 45)
_TIMEOUT = (10, 150)
_TRIES = 3
_BAD_KEY = 'Agnes API কী কাজ করছে না — সেটিংসে কী ঠিক আছে কি না দেখুন'
_RETRY_WAIT = 8
_MAX_INPUT_SIDE = 1280
# A row still GENERATING after this was interrupted (server restart).
STUCK_AFTER = timedelta(minutes=10)
MAX_PER_DAY = 50
MAX_PHOTOS = 4  # product photos combined in one picture

# 4:5 is Instagram's tallest feed photo, so no 3:4 here (it would get white bars).
RATIOS = ('1:1', '9:16', '16:9')

CUSTOM = 'CUSTOM'
BANNER = 'BANNER'  # big 3D offer letters over a photo (social_banner_service)
POSTER = 'POSTER'  # planned as an advert, with words over it (social_poster_service)
STYLES = {
    'PUJA_ALTAR': 'on a beautifully decorated Bengali Hindu home puja altar, marigold garlands, lit oil lamps, soft incense smoke, warm golden light',
    'FESTIVAL':   'in a festive Bengali puja celebration setting, deep red and gold colours, marigold flowers and petals, glowing diyas, warm bokeh lights',
    'STUDIO':     'in a clean professional product studio, soft cream backdrop with a carved temple arch and faint alpona relief, one brass lamp and a few flowers at the side, gentle shadow, even lighting',
    'TEMPLE':     'in the courtyard of a traditional Bengali temple at sunrise, soft morning light, peaceful devotional mood',
    'IN_USE':     'used in a real puja moment by a Bengali woman in a red-bordered white sari, her hands holding or arranging the product, family home altar behind',
    'OFFER':      'in a luxurious festive sale poster design: rich deep red and gold background, ornate golden arch and alpona patterns, '
                  'marigold garlands hanging at the sides, flower petals, glitter and glowing light rays behind the subject',
    'DRESS_DEITY':   'worn by a beautiful, dignified Hindu deity idol on a decorated altar, the outfit fitted properly on the idol and clearly visible, respectful devotional mood, flowers and warm light',
    'DRESS_PERSON':  'worn by an adult Bengali fashion model, full outfit clearly visible, modest traditional styling, natural pose, festive puja setting softly blurred behind',
    'DRESS_DISPLAY': 'shown neatly on display without any person: draped or arranged so that the fabric, border and embroidery are clearly visible, elegant setting with a carved temple arch and flower garlands behind, soft light',
    BANNER:       '',
    POSTER:       '',
    CUSTOM:       '',
}


class ImageError(Exception):
    """Shown to the admin as it is."""


NO_TEXT = 'No text, letters, numbers, logos or watermarks anywhere.'
# The shop owner wants this in every picture, whatever its style.
DECOR = (
    'The background always has Hindu puja decor, real and tasteful: choose what fits this product and scene from a carved temple arch or pillars, '
    'a home altar, brass lamps and bells, flower garlands, alpona patterns, a conch, a kalash with mango leaves, lotus or bel leaves. '
    'It stays behind and beside the product and never hides it or competes with it. '
    'No deity figure unless one is asked for or belongs to the product.'
)


def _fallback_plan(row: SocialImage) -> str:
    """The scene in plain words, for when the planning model doesn't answer."""
    scene = STYLES[row.style]
    what = 'The product' if row.product_image_id else ('A traditional outfit' if row.style.startswith('DRESS_') else 'A scene')
    return ' '.join(x for x in (
        f'{what} {scene}.' if scene else '',
        f'Follow this instruction (may be in Bengali): {row.prompt}' if row.prompt else '',
    ) if x)


def _plan_question(row: SocialImage, count: int = 1) -> str:
    scene = STYLES[row.style]
    product = row.product_image_id
    return '\n'.join(x for x in (
        'You are the art director of a Bangladeshi online shop for Hindu puja goods.',
        'Look at the product in the photo. Ignore its background, hands, text and watermarks.' if product else '',
        f'The photo shows {count} separate products side by side. All {count} must be in the picture together, as one natural group.' if count > 1 else '',
        f'Plan a brand-new advertising photograph{" of it" if product else ""}' + (f': {scene}.' if scene else '.'),
        f'The shop owner asks for this (may be in Bengali). It comes first, also where it differs from the line above; include every thing they mention: "{row.prompt}"' if row.prompt else '',
        'Write ONE English paragraph of 70-110 words for an image generator. Say: '
        + ('what the product is and its exact pieces, colours and material; where it stands and how big it is in the frame; a camera angle different from the photo; ' if product else 'the main subject and how big it is in the frame; the camera angle; ')
        + 'background, props, lighting and mood, all concrete. People only if asked for above; modest traditional clothing.',
        DECOR,
        'It must be a clearly different picture from the given photo.' if product else '',
        'Leave the top third of the frame calm and empty, with the subject in the lower two thirds.' if row.text_space else '',
        'No text or logos in the picture. Reply with the paragraph only.',
    ) if x)


def clean_overlay(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    return {
        'headline': str(raw.get('headline') or '').strip()[:80],
        'sub':      str(raw.get('sub') or '').strip()[:60],
        'badge':    str(raw.get('badge') or '').strip()[:20],
        'position': 'bottom' if raw.get('position') == 'bottom' else 'top',
        'logo':     bool(raw.get('logo')),
        'website':  bool(raw.get('website')),
    }


BANNER_WORDS = {'kicker': 30, 'line1': 26, 'line2': 26, 'left': 14, 'big': 10, 'right': 14, 'ribbon': 60}
# What has its own size: a name, the words above, or "number" (left, big and right together).
_BANNER_ROWS = ('brand', 'kicker', 'line1', 'line2', 'number', 'ribbon', 'website')
_VOWEL_SIGNS = {'a': 'া', 'e': 'ে', 'i': 'ি', 'o': 'ো', 'u': 'ু'}
BANGLA_DIGITS = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')


def fix_vowels(text: str) -> str:
    """The model sometimes ends a Bengali word in an English vowel ("মাসজুড়e")."""
    return re.sub(r'(?<=[\u0980-\u09FF])[aeiou](?![A-Za-z])', lambda m: _VOWEL_SIGNS[m[0]], text.strip())


def number(value, low: float, high: float, default: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, value)) if value == value else default


def clean_banner(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    color = str(raw.get('color') or '')
    scale, colors = (raw.get(k) if isinstance(raw.get(k), dict) else {} for k in ('scale', 'colors'))
    return {
        **{k: str(raw.get(k) or '').strip()[:n] for k, n in BANNER_WORDS.items()},
        'color':   color if re.fullmatch(r'#[0-9a-fA-F]{6}', color) else '#C8001B',
        'brand':   bool(raw.get('brand', True)),
        'website': bool(raw.get('website', True)),
        'scale':   {k: number(scale.get(k), .4, 2.5, 1) for k in _BANNER_ROWS},
        # '' is the design's own colour.
        'colors':  {k: colors[k] if re.fullmatch(r'#[0-9a-fA-F]{6}', str(colors.get(k))) else '' for k in _BANNER_ROWS},
        'y':       number(raw.get('y'), -.3, .9, 0),
    }


def photos_of(row: SocialImage) -> list[ProductImage]:
    """Every product photo that goes into the picture, the main one first."""
    if not row.product_image_id:
        return []
    extra = ProductImage.objects.select_related('product').in_bulk(row.extra_images)
    return [row.product_image, *(extra[i] for i in row.extra_images if i in extra)]


def product_facts(photos: list[ProductImage]) -> str:
    products = {x.product_id: x.product for x in photos}
    if len(products) > 1:  # each has its own price, so only the admin's words may name one
        return 'পণ্যগুলো: ' + ', '.join(p.name_bn for p in products.values())
    for p in products.values():
        price, before = p.effective_price, p.original_price
        facts = f'পণ্য: {p.name_bn} | দাম: ৳{price:.0f}'
        if before > price:
            facts += f' | আগের দাম: ৳{before:.0f} | ছাড়: {int((before - price) / before * 100)}%'
        return facts
    return ''


def open_uri(uri: str) -> Image.Image:
    return Image.open(BytesIO(base64.b64decode(uri.split(',', 1)[1]))).convert('RGB')


def jpeg_uri(img: Image.Image) -> str:
    buf = BytesIO()
    img.save(buf, 'JPEG', quality=92)
    return data_uri(buf.getvalue())


def sheet(inputs: list[str]) -> str | None:
    """The photos side by side as one picture, for the model that looks at them."""
    if len(inputs) < 2:
        return inputs[0] if inputs else None
    sheet = Image.new('RGB', (640 * len(inputs), 640), 'white')
    for n, uri in enumerate(inputs):
        img = open_uri(uri)
        img.thumbnail((620, 620))
        sheet.paste(img, (640 * n + (640 - img.width) // 2, (640 - img.height) // 2))
    return jpeg_uri(sheet)


def place(cuts: list[str], ratio: str, height: float) -> str:
    """The cut-out products together at the bottom of an empty frame of the final shape, using
    `height` of it. The image model keeps the layout of the photo it is given, so this decides
    where the products stand and keeps them clear of the words."""
    a, b = (int(x) for x in ratio.split(':'))
    k = 1280 / max(a, b)
    w, h = round(a * k), round(b * k)
    frame = Image.new('RGB', (w, h), 'white')
    # A tall frame is too narrow for three in a row.
    per_row = 2 if b > a and len(cuts) > 2 else len(cuts)
    rows = [cuts[i:i + per_row] for i in range(0, len(cuts), per_row)]
    row_h, bottom = h * height / len(rows), h * 0.95
    for row in reversed(rows):
        slot = w * (0.62 if len(row) == 1 else 0.92) / len(row)
        for n, uri in enumerate(row):
            img = open_uri(uri)
            box = ImageChops.difference(img, Image.new('RGB', img.size, 'white')).convert('L').point(lambda v: 255 if v > 24 else 0).getbbox()
            img = img.crop(box) if box else img
            scale = min(slot * (1 if len(row) == 1 else 0.9) / img.width, row_h * 0.96 / img.height)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
            frame.paste(img, (round(w / 2 + (n - (len(row) - 1) / 2) * slot - img.width / 2), round(bottom) - img.height))
        bottom -= row_h
    return jpeg_uri(frame)


def input_photo(photo: ProductImage) -> str:
    with photo.image.open('rb') as f:
        img = Image.open(BytesIO(to_jpeg(f.read())))
        img.thumbnail((_MAX_INPUT_SIDE, _MAX_INPUT_SIDE))
        buf = BytesIO()
        img.save(buf, 'JPEG', quality=90)
    return data_uri(buf.getvalue())


def data_uri(jpeg: bytes) -> str:
    return 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode()


def ask(key: str, question: str, photo: str | None = None, timeout=_TEXT_TIMEOUT) -> str:
    content = [{'type': 'text', 'text': question}]
    if photo:
        content.append({'type': 'image_url', 'image_url': {'url': photo}})
    for attempt in range(_TRIES):
        resp = requests.post(
            f'{_API}/chat/completions', headers={'Authorization': f'Bearer {key}'}, timeout=timeout,
            json={'model': _TEXT_MODEL, 'messages': [{'role': 'user', 'content': content}]},
        )
        if resp.status_code != 429 or attempt == _TRIES - 1:
            break
        time.sleep(_RETRY_WAIT * (attempt + 1))  # the free plan allows only so many a minute
    if resp.status_code in (401, 403):
        raise ImageError(_BAD_KEY)
    resp.raise_for_status()
    return (resp.json()['choices'][0]['message'].get('content') or '').strip()


def draw(key: str, prompt: str, size: str, ratio: str, photo: str | None = None, tries: int = _TRIES) -> bytes:
    extra = {'response_format': 'url'}
    if photo:
        extra['image'] = [photo]
    body = {'model': _IMAGE_MODEL, 'prompt': prompt, 'size': size, 'ratio': ratio, 'extra_body': extra}
    for attempt in range(tries):
        if attempt:
            time.sleep(_RETRY_WAIT * attempt)
        resp = requests.post(f'{_API}/images/generations', json=body, headers={'Authorization': f'Bearer {key}'}, timeout=_TIMEOUT)
        if resp.ok:
            picture = requests.get(resp.json()['data'][0]['url'], timeout=60)
            picture.raise_for_status()
            return to_jpeg(picture.content)
        logger.warning(f'Agnes image API {resp.status_code}: {resp.text[:300]}')
        if resp.status_code in (401, 403):
            raise ImageError(_BAD_KEY)
        if resp.status_code != 429 and resp.status_code < 500:
            raise ImageError('AI এই নির্দেশনা নেয়নি — লেখা বদলে আবার চেষ্টা করুন')
    raise ImageError('AI সার্ভার এখন ব্যস্ত — একটু পরে আবার চেষ্টা করুন')


def _on_white(photo: str) -> bool:
    """All four edges are already plain white."""
    img = open_uri(photo).convert('L')
    w, h = img.size
    edges = [(0, 0, w, 4), (0, h - 4, w, h), (0, 0, 4, h), (w - 4, 0, w, h)]
    return all(img.crop(e).getextrema()[0] >= 240 for e in edges)


def cut_out(key: str, photo: str) -> str:
    """The product alone on white, so the old background can't carry over."""
    if _on_white(photo):
        return photo  # nothing to remove: saves one picture of the AI's quota
    try:
        return data_uri(draw(
            key, 'Cut out only the main product for sale and place it on a plain pure white background. Remove everything else: '
                 'background, floor, mat, other objects, plants, hands, text and watermark. Keep the product itself exactly the same.',
            '1K', '1:1', photo, tries=2))
    except Exception as e:
        logger.warning(f'AI image cut-out failed, using the photo as it is: {e}')
        return photo


def _plan(key: str, row: SocialImage, photo: str | None, count: int = 1) -> str:
    try:
        return ask(key, _plan_question(row, count), photo) or _fallback_plan(row)
    except Exception as e:
        logger.warning(f'AI image planning failed, using the plain prompt: {e}')
        return _fallback_plan(row)


def make_picture(row: SocialImage, key: str) -> bytes:
    if row.style == POSTER:
        from api.services.social_poster_service import make_poster  # it uses this module
        return make_poster(row, key)
    if row.style == BANNER:
        from api.services.social_banner_service import make_banner
        return make_banner(row, key)
    inputs = [input_photo(x) for x in photos_of(row)]
    finish = f'{DECOR} Photorealistic commercial photography, rich detail. {NO_TEXT}'
    if not inputs:
        return draw(key, f'{_plan(key, row, None)}\n\n{finish}', '2K', row.ratio)
    with ThreadPoolExecutor(5) as pool:  # no database use inside these
        plan = pool.submit(_plan, key, row, sheet(inputs), len(inputs))
        cuts = [pool.submit(cut_out, key, x) for x in inputs]
        plan, cuts = plan.result(), [c.result() for c in cuts]
    if len(cuts) > 1:
        cut = place(cuts, row.ratio, 0.5)
        keep = (f'The products are the {len(cuts)} items in the given cut-out photo: all of them together in this one scene, none added or left out, about where they are in that photo. '
                'Keep the exact design, colours, material and pieces of each, resting naturally on the same surface with true contact shadows, lit by the new scene.')
    else:
        cut = cuts[0]
        keep = ('The garment is the item in the given cut-out photo: use exactly that garment, with the same colour, fabric, border, print and embroidery; only how it is worn or displayed changes.'
                if row.style.startswith('DRESS_') else
                'The product is the item in the given cut-out photo: keep its design, colours, material and pieces, but show it from the new camera angle, at the new size, lit by the new scene.')
    return draw(key, f'{plan}\n\n{keep} {finish}', '2K', row.ratio, cut)


def ask_gemini(question: str, photo: str | None) -> str:
    """Gemini writes much better Bengali than Agnes; '' when it isn't set up or fails."""
    s = SiteSetting.get()
    if not s.gemini_api_key:
        return ''
    try:
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(timeout=30000))
        answer = client.models.generate_content(
            model=s.gemini_model or 'gemini-3.1-flash-lite',
            contents=[types.Content(role='user', parts=[types.Part(text=question), *(
                [types.Part.from_bytes(data=base64.b64decode(photo.split(',', 1)[1]), mime_type='image/jpeg')] if photo else [])])],
        )
        return (answer.text or '').strip()
    except Exception as e:
        logger.warning(f'Gemini failed for AI media, trying Agnes: {e}')
        return ''


def suggest_prompts(photos: list[ProductImage], style: str, key: str) -> list[str]:
    """Three ready-to-use Bengali prompts for the product, or for several products together."""
    p = photos[0].product
    desc = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', p.description_bn or p.description_en or '')).strip()[:300]
    question = '\n'.join(x for x in (
        'তুমি একটি শীর্ষ বিজ্ঞাপন সংস্থার ক্রিয়েটিভ ডিরেক্টর। ক্লায়েন্ট পূজারিঘর, বাংলাদেশের একটি অনলাইন পূজার সামগ্রীর দোকান। ছবির পণ্যটি ভালো করে দেখো: কে কেনে, কেন কেনে, কী অনুভূতি দেয়।',
        f'পণ্যের নাম: {p.name_bn}' + (f' | বিবরণ: {desc}' if desc else '') + '। নাম ছবির সাথে না মিললে ছবিটিকেই ঠিক ধরবে।',
        f'ছবির ধরন: {STYLES[style]}' if STYLES.get(style) else '',
        f'ছবিতে পাশাপাশি {len(photos)}টি জিনিস আছে ({", ".join(dict.fromkeys(x.product.name_bn for x in photos))})। প্রতিটি আইডিয়ায় সবগুলো একসাথে থাকবে।' if len(photos) > 1 else '',
        'এই পণ্যের ব্র্যান্ডিংয়ের জন্য ৩টি একদম আলাদা আইডিয়া দাও: একটি দামি ও পরিপাটি স্টুডিও ধাঁচের, একটি বাস্তব ঘরোয়া বা পূজার মুহূর্তের, একটি চোখ আটকে যাওয়ার মতো সাহসী ও সৃজনশীল। '
        'প্রতিটি ২ বাক্যে: কী দৃশ্য ও মূল ভাবনা, পটভূমির রং যা পণ্যের রংকে ফুটিয়ে তোলে, আলো ও ক্যামেরা কোন দিক থেকে।'
        + (' শেষে একটি ছোট শিরোনাম যোগ করো এভাবে: শিরোনাম: "..." (২-৪টি সহজ শব্দ)।' if style == POSTER else ' ছবিতে কোনো লেখার কথা বলবে না।'),
        'সহজ, শুদ্ধ ও স্বাভাবিক বাংলা। প্রতিটি আইডিয়ার পটভূমিতে পূজার সাজ থাকবে, কিন্তু একেকটিতে একেক রকম (যেমন মন্দিরের খিলান, আলপনা, পিতলের ঘণ্টা ও প্রদীপ, ফুলের মালা, মঙ্গলঘট, পদ্ম); তিনটিতেই একই জিনিস দেবে না। দাম বা ছাড় বানাবে না। দেব-দেবী ও পূজার সামগ্রীর সম্মান রাখবে।',
        'ঠিক ৩টি লাইন দাও, প্রতিটি লাইনে একটি আইডিয়া, শুরুতে "1.", "2.", "3."। আর কিছু লিখবে না।',
    ) if x)
    picture = sheet([input_photo(x) for x in photos])
    for attempt in range(2):
        try:
            answer = (attempt == 0 and ask_gemini(question, picture)) or ask(key, question, picture)
        except requests.RequestException:
            if attempt:
                raise
            continue
        found = re.findall(r'^\W*[1-3১-৩]\s*[.)।:]\s*(.+)$', answer, re.M)
        ideas = list(dict.fromkeys(x.strip(' *"“”')[:500] for x in found if len(x) > 15))[:3]
        if ideas:
            return ideas
        logger.warning(f'AI image ideas unreadable (try {attempt + 1}): {answer[:200]}')
    raise ImageError('AI পরামর্শ দিতে পারেনি — আবার চেষ্টা করুন')


def generate(pk) -> None:
    row = SocialImage.objects.select_related('product', 'product_image').filter(pk=pk).first()
    if not row:
        return
    error = ''
    try:
        data = make_picture(row, SiteSetting.get().agnes_api_key)
        # Deleted while it was being made: don't leave a file behind.
        if not SocialImage.objects.filter(pk=pk).exists():
            return
        row.image.save(f'{uuid4().hex}.jpg', ContentFile(data), save=False)
    except ImageError as e:
        error = str(e)
    except requests.RequestException as e:
        logger.warning(f'AI image {pk} failed: {e}')
        error = 'AI সার্ভার থেকে উত্তর আসেনি — আবার চেষ্টা করুন'
    except Exception as e:
        logger.error(f'AI image {pk} failed: {e}', exc_info=True)
        error = 'ছবি তৈরি করা যায়নি — আবার চেষ্টা করুন'
    SocialImage.objects.filter(pk=pk).update(
        image=row.image.name or '', overlay=row.overlay, error=error, updated_at=timezone.now(),
        status=SocialImage.STATUS_FAILED if error else SocialImage.STATUS_READY,
    )


def generate_soon(row: SocialImage) -> None:
    def _run():
        close_old_connections()
        try:
            generate(row.pk)
        finally:
            connection.close()
    threading.Thread(target=_run, name='social-image', daemon=True).start()


def fail_stuck() -> None:
    SocialImage.objects.filter(
        status=SocialImage.STATUS_GENERATING, created_at__lt=timezone.now() - STUCK_AFTER,
    ).update(status=SocialImage.STATUS_FAILED, error='মাঝপথে থেমে গেছে — আবার চেষ্টা করুন')
