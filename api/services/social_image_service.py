"""AI pictures for Social Post → AI Media, made with Agnes AI.

The image model alone only touches up a product photo: it keeps the old
background and framing. So a picture takes three calls:
  1. a vision/text model looks at the product and plans a new scene
     (the admin's own prompt leads),
  2. the image model cuts the product out of its old background,
  3. the image model builds the planned scene around the cut-out.
If 1 or 2 fails, step 3 still runs with a plainer prompt or the original photo.

The prompt always forbids text, since image models misspell Bengali; the
headline, price and badge are drawn over the picture in the browser.

An offer banner (style BANNER) is different: the model picks the words out of
the admin's prompt, the image model makes only the background, and the browser
draws the words in big 3D letters.

This takes 15-60 seconds, so it runs in a background thread and the page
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
BANNER = 'BANNER'
STYLES = {
    'PUJA_ALTAR': 'on a beautifully decorated Bengali Hindu home puja altar, marigold garlands, lit oil lamps, soft incense smoke, warm golden light',
    'FESTIVAL':   'in a festive Bengali puja celebration setting, deep red and gold colours, marigold flowers and petals, glowing diyas, warm bokeh lights',
    'STUDIO':     'in a clean professional product studio, plain soft cream background, gentle shadow, even lighting',
    'TEMPLE':     'in the courtyard of a traditional Bengali temple at sunrise, soft morning light, peaceful devotional mood',
    'IN_USE':     'used in a real puja moment by a Bengali woman in a red-bordered white sari, her hands holding or arranging the product, family home altar behind',
    'OFFER':      'in a luxurious festive sale poster design: rich deep red and gold background, ornate golden arch and alpona patterns, '
                  'marigold garlands hanging at the sides, flower petals, glitter and glowing light rays behind the subject',
    'DRESS_DEITY':   'worn by a beautiful, dignified Hindu deity idol on a decorated altar, the outfit fitted properly on the idol and clearly visible, respectful devotional mood, flowers and warm light',
    'DRESS_PERSON':  'worn by an adult Bengali fashion model, full outfit clearly visible, modest traditional styling, natural pose, festive puja setting softly blurred behind',
    'DRESS_DISPLAY': 'shown neatly on display without any person: draped or arranged so that the fabric, border and embroidery are clearly visible, elegant boutique setting, soft light',
    BANNER:       'bold festive sale banner',
    CUSTOM:       '',
}


class ImageError(Exception):
    """Shown to the admin as it is."""


_NO_TEXT = 'No text, letters, numbers, logos or watermarks anywhere.'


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


_BANNER_WORDS = {'kicker': 30, 'line1': 26, 'line2': 26, 'left': 14, 'big': 10, 'right': 14, 'ribbon': 36}
_VOWEL_SIGNS = {'a': 'া', 'e': 'ে', 'i': 'ি', 'o': 'ো', 'u': 'ু'}
_BANGLA_DIGITS = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')


def clean_banner(raw) -> dict:
    raw = raw if isinstance(raw, dict) else {}
    color = str(raw.get('color') or '')
    return {
        **{k: str(raw.get(k) or '').strip()[:n] for k, n in _BANNER_WORDS.items()},
        'color':   color if re.fullmatch(r'#[0-9a-fA-F]{6}', color) else '#C8001B',
        'brand':   bool(raw.get('brand', True)),
        'website': bool(raw.get('website', True)),
    }


def photos_of(row: SocialImage) -> list[ProductImage]:
    """Every product photo that goes into the picture, the main one first."""
    if not row.product_image_id:
        return []
    extra = ProductImage.objects.select_related('product').in_bulk(row.extra_images)
    return [row.product_image, *(extra[i] for i in row.extra_images if i in extra)]


def _banner_facts(photos: list[ProductImage]) -> str:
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


def _banner_design(key: str, row: SocialImage, facts: str, photo: str | None) -> tuple[dict, str]:
    """(the words and colour, an English description of the scene behind them)"""
    source = f'{row.prompt}\n{facts}'
    question = '\n'.join(x for x in (
        'তুমি একটি বাংলাদেশি অনলাইন পূজার দোকানের ব্যানার ডিজাইনার। নিচের নির্দেশনা থেকে একটি সেল ব্যানারের লেখাগুলো সাজাও।',
        f'নির্দেশনা: {row.prompt}' if row.prompt else '',
        facts,
        'ছবিটি শুধু background লাইনের জন্য: পণ্যটি কী তা দেখো। ছবির ভেতরের কোনো লেখা ব্যবহার করবে না।' if photo else '',
        'নিয়ম: তারিখ, ছাড়, দাম, কোড বা শর্ত শুধু ওপরে থাকলে লিখবে, কিছু বানাবে না। সঠিক বাংলা বানান। যে লাইনের তথ্য নেই সেখানে key-এর পরে কিছু লিখবে না। একই কথা দুই লাইনে লিখবে না। বন্ধনীর ভেতরের লেখা শুধু উদাহরণ।',
        'ঠিক এই ৯টি লাইন দাও, প্রতিটি "key: লেখা" আকারে, আর কিছু নয়:',
        'kicker: ওপরের ছোট লেখা, যেমন সময় বা উপলক্ষ (ডিসেম্বর মাসজুড়ে)',
        'line1: শিরোনামের প্রথম লাইন, ১-৩ শব্দ (বছরের শেষ)',
        'line2: শিরোনামের দ্বিতীয় ও মূল লাইন, ১-৩ শব্দ (ধামাকা অফার)',
        'left: বড় সংখ্যার বাঁয়ের শব্দ (ফ্ল্যাট / মাত্র)',
        'big: শুধু সবচেয়ে বড় সংখ্যাটি (25% / ৳99)',
        'right: সংখ্যার ডানের শব্দ (ছাড়!)',
        'ribbon: নিচের ফিতার লেখা, শুরু/শেষ তারিখ বা শর্ত (১ ডিসেম্বর থেকে শুরু)',
        'color: ব্যানারের মূল গাঢ় রং #rrggbb; নির্দেশনায় রং বা উৎসব থাকলে সেই অনুযায়ী, নইলে #C8001B',
        'background: one line, 50-70 English words, a real photograph taken in a real place, not a design. '
        + ('Say what the product in the photo is and how such an item would really be displayed (standing, lying, hanging on a small stand), and the real surface it rests on; ' if photo else 'Say what real surface is at the bottom and which real objects lie on it; ')
        + 'two or three real props that suit the instruction, grouped unevenly at the sides; a plain wall or cloth of the main colour behind; where the light comes from. No text',
    ) if x)
    for attempt in range(2):
        try:
            answer = _ask(key, question, photo)
            raw = {k: v.strip(' *"“”').strip() for k, v in re.findall(r'^\W*(\w+)\W*?:[ \t]*(.*)$', answer, re.M)}
            words = clean_banner({k: v for k, v in raw.items() if k in _BANNER_WORDS or k == 'color'})
            for k in _BANNER_WORDS:  # the model sometimes ends a Bengali word in an English vowel ("মাসজুড়e")
                words[k] = re.sub(r'(?<=[\u0980-\u09FF])[aeiou](?![A-Za-z])', lambda m: _VOWEL_SIGNS[m[0]], words[k])
            # Never let a made-up discount, price or date through.
            known = set(re.findall(r'\d+', source.translate(_BANGLA_DIGITS)))
            for k in _BANNER_WORDS:
                if set(re.findall(r'\d+', words[k].translate(_BANGLA_DIGITS))) - known:
                    words[k] = ''
            # "Flat 25%" and "up to 25%" are different offers: only say the one that was asked for.
            if 'সর্বোচ্চ' in source and '%' in words['big']:
                words['left'] = 'সর্বোচ্চ'
            elif re.search('ফ্ল্যাট|ফ্লাট|সর্বোচ্চ', words['left']) and not re.search('ফ্ল্যাট|ফ্লাট|flat', source, re.I):
                words['left'] = ''
            if not words['big']:
                words['left'] = words['right'] = ''
            if words['line1'] or words['line2']:
                return words, str(raw.get('background') or '')[:600]
        except ImageError:
            raise
        except Exception as e:
            logger.warning(f'AI banner words failed (try {attempt + 1}): {e}')
    raise ImageError('AI ব্যানারের লেখা সাজাতে পারেনি — নির্দেশনা একটু স্পষ্ট করে আবার চেষ্টা করুন')


def _make_banner(row: SocialImage, key: str) -> bytes:
    """Sets row.overlay to the words; returns the photograph they go on."""
    photos = photos_of(row)
    facts, inputs = _banner_facts(photos), [_input_photo(x) for x in photos]
    many = len(inputs) > 1
    with ThreadPoolExecutor(5) as pool:  # no database use inside
        cuts = [pool.submit(_cut_out, key, x) for x in inputs]
        words, scene = _banner_design(key, row, facts, _sheet(inputs))
        cut = _place([c.result() for c in cuts], row.ratio, 0.33) if cuts else None
    row.overlay = words
    prompt = (
        f'A real advertising photograph, shot with a full-frame camera and an 85mm lens. {scene} '
        f'The upper two thirds of the frame is only a plain, softly lit, out-of-focus wall in deep {words["color"]}, with gentle natural light falloff and nothing on it. '
        + ((f'The {len(inputs)} items from the given photo are the heroes, all of them present, none added or left out,' if many else 'The item from the given photo is the hero,')
           + ' sharp and in focus, at the same place and the same size in the frame as in the given photo, all below the middle, really resting on the surface, with true contact shadows and reflections, '
             'lit by the same warm light as everything around, with small props beside. Keep the design, colours, material and pieces exactly; the angle may change to sit naturally. '
           if cut else 'The real objects are only in the bottom third of the frame, resting on the surface with true contact shadows. ')
        + 'Slightly uneven, hand-arranged styling, shallow depth of field, real textures, fine film grain. '
          'Not an illustration, not 3D, not a template: no confetti, no light rays, no glow or halo, no floating objects, no mirrored corners, no border or frame. ' + _NO_TEXT)
    return _draw(key, prompt, '2K', row.ratio, cut)


def _open(uri: str) -> Image.Image:
    return Image.open(BytesIO(base64.b64decode(uri.split(',', 1)[1]))).convert('RGB')


def _jpeg_uri(img: Image.Image) -> str:
    buf = BytesIO()
    img.save(buf, 'JPEG', quality=92)
    return _data_uri(buf.getvalue())


def _sheet(inputs: list[str]) -> str | None:
    """The photos side by side as one picture, for the model that looks at them."""
    if len(inputs) < 2:
        return inputs[0] if inputs else None
    sheet = Image.new('RGB', (640 * len(inputs), 640), 'white')
    for n, uri in enumerate(inputs):
        img = _open(uri)
        img.thumbnail((620, 620))
        sheet.paste(img, (640 * n + (640 - img.width) // 2, (640 - img.height) // 2))
    return _jpeg_uri(sheet)


def _place(cuts: list[str], ratio: str, height: float) -> str:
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
            img = _open(uri)
            box = ImageChops.difference(img, Image.new('RGB', img.size, 'white')).convert('L').point(lambda v: 255 if v > 24 else 0).getbbox()
            img = img.crop(box) if box else img
            scale = min(slot * (1 if len(row) == 1 else 0.9) / img.width, row_h * 0.96 / img.height)
            img = img.resize((max(1, round(img.width * scale)), max(1, round(img.height * scale))), Image.LANCZOS)
            frame.paste(img, (round(w / 2 + (n - (len(row) - 1) / 2) * slot - img.width / 2), round(bottom) - img.height))
        bottom -= row_h
    return _jpeg_uri(frame)


def _input_photo(photo: ProductImage) -> str:
    with photo.image.open('rb') as f:
        img = Image.open(BytesIO(to_jpeg(f.read())))
        img.thumbnail((_MAX_INPUT_SIDE, _MAX_INPUT_SIDE))
        buf = BytesIO()
        img.save(buf, 'JPEG', quality=90)
    return _data_uri(buf.getvalue())


def _data_uri(jpeg: bytes) -> str:
    return 'data:image/jpeg;base64,' + base64.b64encode(jpeg).decode()


def _ask(key: str, question: str, photo: str | None = None) -> str:
    content = [{'type': 'text', 'text': question}]
    if photo:
        content.append({'type': 'image_url', 'image_url': {'url': photo}})
    resp = requests.post(
        f'{_API}/chat/completions', headers={'Authorization': f'Bearer {key}'}, timeout=_TEXT_TIMEOUT,
        json={'model': _TEXT_MODEL, 'messages': [{'role': 'user', 'content': content}]},
    )
    if resp.status_code in (401, 403):
        raise ImageError(_BAD_KEY)
    resp.raise_for_status()
    return (resp.json()['choices'][0]['message'].get('content') or '').strip()


def _draw(key: str, prompt: str, size: str, ratio: str, photo: str | None = None, tries: int = _TRIES) -> bytes:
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


def _cut_out(key: str, photo: str) -> str:
    """The product alone on white, so the old background can't carry over."""
    try:
        return _data_uri(_draw(
            key, 'Cut out only the main product for sale and place it on a plain pure white background. Remove everything else: '
                 'background, floor, mat, other objects, plants, hands, text and watermark. Keep the product itself exactly the same.',
            '1K', '1:1', photo, tries=2))
    except Exception as e:
        logger.warning(f'AI image cut-out failed, using the photo as it is: {e}')
        return photo


def _plan(key: str, row: SocialImage, photo: str | None, count: int = 1) -> str:
    try:
        return _ask(key, _plan_question(row, count), photo) or _fallback_plan(row)
    except Exception as e:
        logger.warning(f'AI image planning failed, using the plain prompt: {e}')
        return _fallback_plan(row)


def make_picture(row: SocialImage, key: str) -> bytes:
    if row.style == BANNER:
        return _make_banner(row, key)
    inputs = [_input_photo(x) for x in photos_of(row)]
    finish = f'Photorealistic commercial photography, rich detail. {_NO_TEXT}'
    if not inputs:
        return _draw(key, f'{_plan(key, row, None)}\n\n{finish}', '2K', row.ratio)
    with ThreadPoolExecutor(5) as pool:  # no database use inside these
        plan = pool.submit(_plan, key, row, _sheet(inputs), len(inputs))
        cuts = [pool.submit(_cut_out, key, x) for x in inputs]
        plan, cuts = plan.result(), [c.result() for c in cuts]
    if len(cuts) > 1:
        cut = _place(cuts, row.ratio, 0.5)
        keep = (f'The products are the {len(cuts)} items in the given cut-out photo: all of them together in this one scene, none added or left out, about where they are in that photo. '
                'Keep the exact design, colours, material and pieces of each, resting naturally on the same surface with true contact shadows, lit by the new scene.')
    else:
        cut = cuts[0]
        keep = ('The garment is the item in the given cut-out photo: use exactly that garment, with the same colour, fabric, border, print and embroidery; only how it is worn or displayed changes.'
                if row.style.startswith('DRESS_') else
                'The product is the item in the given cut-out photo: keep its design, colours, material and pieces, but show it from the new camera angle, at the new size, lit by the new scene.')
    return _draw(key, f'{plan}\n\n{keep} {finish}', '2K', row.ratio, cut)


def _ask_gemini(question: str, jpeg: bytes) -> str:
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
            contents=[types.Content(role='user', parts=[
                types.Part(text=question), types.Part.from_bytes(data=jpeg, mime_type='image/jpeg')])],
        )
        return (answer.text or '').strip()
    except Exception as e:
        logger.warning(f'Gemini image ideas failed, trying Agnes: {e}')
        return ''


def suggest_prompts(photos: list[ProductImage], style: str, key: str) -> list[str]:
    """Three ready-to-use Bengali prompts for the product, or for several products together."""
    p = photos[0].product
    desc = re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', p.description_bn or p.description_en or '')).strip()[:300]
    question = '\n'.join(x for x in (
        'তুমি একটি বাংলাদেশি পূজার সামগ্রীর দোকানের বিজ্ঞাপনের আর্ট ডিরেক্টর। ছবির পণ্যটি দেখো।',
        f'দোকানে পণ্যের নাম: {p.name_bn}' + (f' | বিবরণ: {desc}' if desc else '') + '। নাম ছবির সাথে না মিললে ছবিটিকেই ঠিক ধরবে।',
        f'ছবির ধরন: {STYLES[style]}' if STYLES.get(style) else '',
        f'ছবিতে পাশাপাশি {len(photos)}টি জিনিস আছে ({", ".join(dict.fromkeys(x.product.name_bn for x in photos))})। প্রতিটি নির্দেশনায় সবগুলো একসাথে এক ছবিতে থাকবে।' if len(photos) > 1 else '',
        'এই পণ্যের নতুন বিজ্ঞাপনের ছবির জন্য একে অন্যের থেকে একদম আলাদা ৩টি নির্দেশনা লেখো। প্রতিটি ১–২ বাক্যে, সহজ, প্রচলিত ও শুদ্ধ বাংলায়: '
        'পণ্যটি কোথায় ও কীভাবে থাকবে, চারপাশে কী কী থাকবে, আলো ও আবহ কেমন। যা ক্যামেরায় দেখা যায় শুধু তা-ই লিখবে। '
        'দাম, অফার, স্লোগান বা ছবিতে কোনো লেখার কথা বলবে না। দেব-দেবী ও পূজার সামগ্রীর সম্মান বজায় রাখবে।',
        'ঠিক ৩টি লাইন দাও, প্রতিটি লাইনে একটি করে নির্দেশনা, শুরুতে "1.", "2.", "3."। আর কিছু লিখবে না।',
    ) if x)
    picture = _sheet([_input_photo(x) for x in photos])
    for attempt in range(2):
        try:
            answer = (attempt == 0 and _ask_gemini(question, base64.b64decode(picture.split(',', 1)[1]))) or _ask(key, question, picture)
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
