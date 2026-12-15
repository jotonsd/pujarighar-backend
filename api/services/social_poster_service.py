"""Social Post → AI Media → poster: an advertising picture with room for words, and the words.

1. A brief: the text model looks at the product(s) like an art director and decides the
   headline, offer line, colours and scene, in one of the LOOKS (a different one each time).
2. A sketch: the cut-out products placed on a white page, clear of where the words go.
3. The image model turns the sketch into a photo, without any words.
4. The browser draws the words over it (imagePoster.ts). So they are always spelled right, can be
   edited and resized afterwards, and move in a video.
"""
import logging
import random
import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from io import BytesIO
from pathlib import Path

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageStat, features

from api.models import ProductImage, SocialImage
from api.services import social_image_service as sis

logger = logging.getLogger(__name__)

_FONTS = Path(__file__).resolve().parent.parent / 'fonts'  # Hind Siliguri, as on the website and app
# The admin's choice of text size: how much bigger than normal.
TEXT_SIZES = {'S': .8, 'M': 1, 'L': 1.2, 'XL': 1.45}

# The tone to write in. Short, everyday words; every one of them correct Bengali.
_COPY = """headline | line
গোপালের নতুন সাজ | হাতে বোনা নরম উলের পোশাক
আজ ঘরে উৎসব | পূজার সব আয়োজন এক থালায়
আলোয় ভরুক ঘর | খাঁটি পিতলের প্রদীপ
শুভ শঙ্খধ্বনি | প্রতিটি পূজার শুভ সূচনা
মায়ের চরণে | পূজার জন্য তাজা ফুলের মালা
মনে আসুক শান্তি | প্রাকৃতিক চন্দনের সুবাস
শুদ্ধতায় পূজা | নিত্যপূজার খাঁটি উপকরণ
যত্নে গড়া ঐতিহ্য | কারিগরের হাতে তৈরি"""

# name: (the idea, how the products are grouped, the headline's colour on a dark background)
LOOKS = {
    'hero':     ('Premium brand hero shot: the product huge in the frame, low camera, one dramatic directional light carving out its texture, backdrop in one rich deep tone where a carved temple arch is only just visible in the shadow, one brass lamp beside the product. Quiet, expensive, confident.',
                 'tight', '#FBF3E4'),
    'plinth':   ('Modern studio set: products on simple stone and plaster plinths of different heights in the same colour as the wall, hard morning sun with soft leaf shadows falling across a wall that carries a fine white alpona relief, a small brass bell or conch on one plinth. Minimal, editorial, like a design magazine.',
                 'steps', '#FFFFFF'),
    'home':     ('Real life: the product in use in a beautiful real Bengali home puja corner in the morning, true window light, real objects slightly out of focus around it, honest and warm, shot like a documentary photo for a brand campaign.',
                 'natural', '#FFFFFF'),
    'air':      ('Frozen moment: the products float weightless in the air at lively angles, with flower petals, water drops or grains that belong to them flying around, razor-sharp high-speed flash photo, backdrop in one rich saturated colour with hanging marigold or jasmine garlands and temple bells softly out of focus at the sides.',
                 'scatter', '#FFFFFF'),
    'flatlay':  ('Overhead flat lay, camera straight above: products arranged with care on textured handmade paper, linen or stone, framed by a hand-painted alpona, fresh flowers, bel leaves and puja ingredients that lead the eye to them, soft daylight with gentle shadows.',
                 'scatter', '#FFF6E8'),
    'arch':     ('Sacred architecture: products presented in a carved temple niche or old brick terracotta doorway of Bengal, a beam of light with fine haze falling on them, grand and peaceful.',
                 'tight', '#F3D9A0'),
    'block':    ('Bold colour-block campaign: two strong harmonious colours split the paper-smooth set, a simple temple arch cut out of the back wall, a garland across one side, hard sunlight, sharp graphic shadows, products close together and large, playful and contemporary.',
                 'tight', '#FFF6E8'),
    'nature':   ('Outdoors at golden hour: products on a weathered stone or wooden step by a river ghat, lotus pond or flower garden, low sun behind them giving glowing edges, an old temple spire and the real landscape softly blurred behind.',
                 'natural', '#FFFFFF'),
    'night':    ('Festival night: products lit by the glow of real oil lamps in front of them, dozens of lamps as soft round lights along the steps and arches of a temple far behind, deep dark background, intimate and magical.',
                 'tight', '#FFE3A3'),
    'silk':     ('Flowing fabric: rich silk in one deep colour sweeps and folds around the products like a wave, glossy highlights on the folds, products nestled in it, a brass lamp and loose lotus petals on the folds, a carved temple panel dim behind, luxurious perfume-advert mood.',
                 'tight', '#F3D9A0'),
}


def pick_look() -> str:
    """One that the latest posters didn't use."""
    recent = [o.get('look') for o in SocialImage.objects.filter(style=sis.POSTER).order_by('-created_at').values_list('overlay', flat=True)[:6]]
    return random.choice([x for x in LOOKS if x not in recent])


def _brief(key: str, row: SocialImage, photos: list[ProductImage], sheet: str | None, look: str) -> dict:
    facts = sis.product_facts(photos)
    source = f'{row.prompt}\n{facts}'
    names = ', '.join(dict.fromkeys(x.product.name_bn for x in photos))
    question = '\n'.join(x for x in (
        'You are the creative director of a top advertising agency. Your client is PujariGhar (পূজারিঘর), an online shop in Bangladesh for Hindu puja goods. Design one scroll-stopping poster for Facebook and Instagram.',
        f'The attached photo shows {len(photos)} product(s) to advertise: {names}. Trust your eyes about what they are. Ignore background, hands and any writing in the photo.' if photos else '',
        f'Shop data (Bengali): {facts}' if facts else '',
        f'The shop owner says (this comes first, obey all of it): "{row.prompt}"' if row.prompt else 'The shop owner gave no wishes: decide everything yourself.',
        f'Visual direction for this poster: {LOOKS[look][0]} If the owner describes another scene or mood, follow the owner.',
        sis.DECOR,
        'Think about who buys this, the feeling it gives them, and one single idea that fits THIS product. Then answer with exactly these lines, each "key: text", nothing else:',
        'product: English, 20-45 words. What each item really is, its real size, material and colours, and how it would really stand, lie or hang.',
        f'How good copy sounds (do not copy these unless one fits perfectly):\n{_COPY}',
        'headline: 2 to 4 short words in natural, correct, everyday Bengali. If the owner gave a headline, occasion or offer name, use the owner\'s own words in Bengali letters ("Dhamaka Offer" becomes ধামাকা অফার). Otherwise a warm, simple thought about this product. Only common words that surely exist; no invented words, no literal translation from English, no exclamation marks.',
        'line: one supporting line, 3 to 6 plain Bengali words, saying what the product is. Only what the photo or shop data proves about the material.',
        'offer: the offer or price in Bengali, at most 5 words, for example "১০% ছাড়" or "মাত্র ৩০০ টাকা". ONLY numbers that are written above; "সর্বোচ্চ" or "ফ্ল্যাট" only if the owner said so. Leave empty if there is none.',
        'palette: English. One dominant colour and one or two accents that make the product stand out and suit the occasion. Do not always choose red.',
        'scene: English, 60-90 words, for a photographer: the set, surface, background with its puja decor, two or three props that truly belong with this product, light direction and mood. Concrete and realistic, physically possible. No people unless the owner asked. No text in the scene.',
        'Use English words for headline, line and offer only if the owner asked for an English poster.',
    ) if x)
    known = set(re.findall(r'\d+', source.translate(sis.BANGLA_DIGITS)))
    for attempt in range(2):
        answer = (attempt == 0 and sis.ask_gemini(question, sheet)) or sis.ask(key, question, sheet)
        raw = {k.lower(): v.strip(' *"“”').strip() for k, v in re.findall(r'^\W*(\w+)\W*?:[ \t]*(.*)$', answer, re.M)}
        words = {k: sis.fix_vowels(raw.get(k, ''))[:n] for k, n in (('headline', 32), ('line', 60), ('offer', 36))}
        for k, v in words.items():  # never let a made-up price, discount or date through
            if set(re.findall(r'\d+', v.translate(sis.BANGLA_DIGITS))) - known:
                words[k] = ''
        for word, asked in (('সর্বোচ্চ', 'সর্বোচ্চ|up ?to'), ('ফ্ল্যাট', 'ফ্ল্যাট|ফ্লাট|flat')):
            if word in words['offer'] and not re.search(asked, source, re.I):
                words['offer'] = words['offer'].replace(word, '').strip()
        # "Up to 10%" is a promise; "10%" alone would be a different one.
        if '%' in words['offer'] and 'সর্বোচ্চ' not in words['offer'] and re.search('সর্বোচ্চ|up ?to', row.prompt, re.I):
            words['offer'] = f'সর্বোচ্চ {words["offer"]}'
        if words['headline'] and raw.get('scene'):
            words = _proofread(key, words, row.prompt)
            return {**words, **{k: raw.get(k, '')[:700] for k in ('product', 'palette', 'scene')}}
        logger.warning(f'AI poster brief unreadable (try {attempt + 1}): {answer[:200]}')
    raise sis.ImageError('AI পোস্টারের পরিকল্পনা করতে পারেনি — আবার চেষ্টা করুন')


def _proofread(key: str, words: dict, wish: str) -> dict:
    """A second look at the Bengali only; keeps the words when the answer is no use."""
    question = '\n'.join((
        'তুমি একজন বাংলাদেশি পত্রিকার অভিজ্ঞ প্রুফরিডার ও বিজ্ঞাপন লেখক। নিচের পোস্টারের লেখা দুটি পরীক্ষা করো।',
        f'headline: {words["headline"]}', f'line: {words["line"]}', f'দোকানের মালিকের কথা: {wish}' if wish else '',
        'কোনো শব্দ অভিধানে না থাকলে, বানান ভুল হলে, বা বাক্যটি একজন সাধারণ বাঙালির কানে অদ্ভুত বা অর্থহীন শোনালে সহজ ও স্বাভাবিক বাংলায় নতুন করে লেখো (headline ২-৪ শব্দ, line ৩-৬ শব্দ)। ঠিক থাকলে হুবহু একই রাখো। মালিকের নিজের কথা বদলাবে না। নতুন সংখ্যা বা দাবি যোগ করবে না।',
        'ঠিক দুটি লাইন দাও, "headline: ..." ও "line: ..."। আর কিছু নয়।'))
    try:
        answer = sis.ask_gemini(question, None) or sis.ask(key, question)
        raw = dict(re.findall(r'^\W*(headline|line)\W*?:[ \t]*(.+)$', answer, re.M))
        digits = lambda t: set(re.findall(r'\d+', t.translate(sis.BANGLA_DIGITS)))
        for k, n in (('headline', 32), ('line', 60)):
            new = sis.fix_vowels(raw.get(k, '').strip(' *"“”'))
            if new and len(new) <= n and digits(new) <= digits(words[k]):
                words = {**words, k: new}
    except Exception as e:
        logger.warning(f'AI poster words not proofread: {e}')
    return words


# ── The sketch ──────────────────────────────────────────────────────────────────

# Where each product goes: (x, y, size, tilt) inside the products' area, biggest last (in front).
_GROUPS = {
    'tight':   {1: [(.5, .5, 1, 0)], 2: [(.34, .45, .72, 5), (.64, .56, .76, -5)], 3: [(.24, .5, .6, 7), (.76, .48, .6, -7), (.5, .57, .74, 0)],
                4: [(.2, .55, .5, 8), (.8, .55, .5, -8), (.4, .42, .54, 3), (.6, .62, .6, -3)]},
    'steps':   {1: [(.5, .5, .95, 0)], 2: [(.3, .6, .62, 0), (.7, .42, .66, 0)], 3: [(.2, .66, .5, 0), (.8, .62, .5, 0), (.5, .4, .6, 0)],
                4: [(.14, .66, .42, 0), (.38, .4, .46, 0), (.64, .6, .46, 0), (.87, .38, .42, 0)]},
    'natural': {1: [(.5, .55, .85, 0)], 2: [(.32, .5, .6, 0), (.67, .6, .62, 0)], 3: [(.22, .56, .5, 0), (.53, .42, .5, 0), (.77, .64, .54, 0)],
                4: [(.18, .46, .44, 0), (.5, .38, .44, 0), (.35, .7, .46, 0), (.78, .6, .5, 0)]},
    'scatter': {1: [(.5, .5, .95, -8)], 2: [(.3, .4, .62, 14), (.69, .62, .66, -10)], 3: [(.23, .32, .52, 16), (.76, .36, .5, -14), (.48, .7, .58, 5)],
                4: [(.22, .3, .46, 14), (.74, .28, .44, -12), (.3, .74, .46, -8), (.75, .73, .5, 9)]},
}
# ratio: (words: left, top, right, bottom), (products: the same), words centred
_AREAS = {
    '1:1':  ((.08, .06, .92, .33), (.08, .36, .92, .95), True),
    '9:16': ((.08, .09, .92, .34), (.06, .38, .94, .88), True),
    '16:9': ((.06, .2, .46, .8), (.48, .08, .97, .94), False),
}

# Centred words take at most this much of the height at their normal size.
_ROOM = .4


@lru_cache(maxsize=64)
def _font(px: int, weight: str) -> ImageFont.FreeTypeFont:
    return ImageFont.truetype(str(_FONTS / f'HindSiliguri-{weight}.ttf'), px, layout_engine=ImageFont.Layout.RAQM)


def _fit(text: str, weight: str, px: int, width: float) -> int:
    while px > 20 and _font(px, weight).getlength(text) > width:
        px -= 3
    return px


# Only to know how much room the words need; imagePoster.ts draws them by the same measures.
# Weight and share of the height; the small line gets more air around it.
_HEAD, _LINE, _OFFER, _SIZES = ('Bold', 1.12), ('SemiBold', 2), ('Bold', 1.35), ('SemiBold', 1.6)


def _halves(text: str) -> list[str]:
    """Two lines about as long as each other."""
    parts = text.split()
    if len(parts) < 2:
        return [text]
    cut = min(range(1, len(parts)), key=lambda i: abs(len(' '.join(parts[:i])) - len(' '.join(parts[i:]))))
    return [' '.join(parts[:cut]), ' '.join(parts[cut:])]


def _height(rows: list[tuple]) -> float:
    return sum(px * kind[1] for _, px, kind in rows)


def _shrink(rows: list[tuple], room: float) -> list[tuple]:
    k = min(1, room / _height(rows))
    return [(t, int(px * k), kind) for t, px, kind in rows]


def _rows(words: dict, unit: int, width: float, room: float, centred: bool) -> list[tuple]:
    """The words at their normal size: (text, size, kind) from top to bottom."""
    heads = [words['headline']]
    if not centred or _fit(words['headline'], 'Bold', int(unit * .17), width) < unit * .11:
        heads = _halves(words['headline'])
    head = min(_fit(h, 'Bold', int(unit * (.17 if len(heads) == 1 else .135)), width) for h in heads)
    rows = [(h, head, _HEAD) for h in heads]
    if words['line']:
        rows.append((words['line'], _fit(words['line'], 'SemiBold', int(unit * .05), width), _LINE))
    if words['offer']:
        rows.append((words['offer'], _fit(words['offer'], 'Bold', int(unit * .088), width), _OFFER))
    if words.get('sizes'):
        rows.append((words['sizes'], _fit(words['sizes'], 'SemiBold', int(unit * .045), width), _SIZES))
    return _shrink(rows, room * 1.04)  # keep clear of the products


def _resize(rows: list[tuple], headline: str, scale: float, width: float, room: float) -> list[tuple]:
    """The same words bigger or smaller. A headline too wide for one line goes on two."""
    heads = [t for t, _, kind in rows if kind is _HEAD]
    want = int(rows[0][1] * scale)
    if scale > 1 and len(heads) == 1 and _fit(headline, 'Bold', want, width) < want:
        heads = _halves(headline)
    head = min(_fit(h, 'Bold', want, width) for h in heads)
    rest = [(t, _fit(t, kind[0], int(px * scale), width), kind) for t, px, kind in rows if kind is not _HEAD]
    return _shrink([(h, head, _HEAD) for h in heads] + rest, room)


def _cut_mask(img: Image.Image) -> Image.Image:
    """The product's outline. Filled in from the corners, so white parts of the product stay."""
    flat = img.copy()
    for corner in ((0, 0), (img.width - 1, 0), (0, img.height - 1), (img.width - 1, img.height - 1)):
        ImageDraw.floodfill(flat, corner, (255, 0, 255), thresh=28)
    return ImageChops.difference(flat, Image.new('RGB', img.size, (255, 0, 255))).convert('L').point(lambda v: 255 if v > 8 else 0)


def _sketch(cuts: list[str], words: dict, ratio: str, group: str, scale: float = 1) -> str:
    a, b = (int(x) for x in ratio.split(':'))
    k = 1600 / max(a, b)
    W, H = round(a * k), round(b * k)
    page = Image.new('RGB', (W, H), 'white')
    (tl, tt, tr, tb), (pl, pt, pr, pb), centred = _AREAS[ratio]
    width, room, unit = (tr - tl) * W, (_ROOM * H if centred else (tb - tt) * H), min(W, H)
    rows = _rows(words, unit, width, room, centred)
    if scale != 1:
        if not centred:  # a wider and taller column for the words
            more = max(0, scale - 1) * .22
            tr, pl, tt, tb = tr + more, pl + more, tt - more, tb + more
            width = (tr - tl) * W
        rows = _resize(rows, words['headline'], scale, width, (max(room, .58 * H) if centred else (tb - tt) * H))
    if centred:  # the products make way for the words
        pt = max(pt, tt + _height(rows) / H + .02)
    pw, ph = (pr - pl) * W, (pb - pt) * H
    for uri, (x, y, size, tilt) in zip(cuts, _GROUPS[group].get(len(cuts), [])):
        img = sis.open_uri(uri)
        mask = _cut_mask(img)
        box = mask.getbbox() or (0, 0, *img.size)
        img, mask = img.crop(box), mask.crop(box)
        s = size * min(pw / img.width, ph / img.height)
        dims = (max(1, round(img.width * s)), max(1, round(img.height * s)))
        img, mask = img.resize(dims, Image.LANCZOS), mask.resize(dims, Image.LANCZOS)
        if tilt:
            img, mask = img.rotate(tilt, Image.BICUBIC, True, fillcolor='white'), mask.rotate(tilt, Image.BICUBIC, True)
        page.paste(img, (round(pl * W + x * pw - img.width / 2), round(pt * H + y * ph - img.height / 2)), mask)

    return sis.jpeg_uri(page)


# ── The poster ──────────────────────────────────────────────────────────────────

def _prompt(brief: dict, look: str, ratio: str, count: int) -> str:
    centred = _AREAS[ratio][2]
    return ' '.join(x for x in (
        'A finished, realistic advertising photograph by a world-class agency, shot on a medium-format camera, with professional retouching.',
        LOOKS[look][0], f'Scene: {brief["scene"]}', sis.DECOR, f'Colour palette: {brief["palette"]}.' if brief['palette'] else '',
        (f'The given sketch shows the {"product" if count == 1 else f"{count} products"} pasted roughly on white paper: {brief["product"]} Photograph {"it" if count == 1 else "all of them"} for real in this scene: about the same place and size as in the sketch, '
         'the same design, colours, material and details, but with true volume and thickness, seen in the perspective of the scene, lit by its light with bright and dark sides, colour reflected from the surroundings, '
         'real contact shadows and slight overlaps. Nothing may look like a flat cut-out or sticker. The white paper is not part of the scene: the scene fills the whole frame.') if count else '',
        f'Where the sketch is empty ({"the upper part" if centred else "the left half"} of the frame) the scene continues as calm, smooth, evenly toned background, out of focus and without any object or pattern: a headline is printed there later. '
        'Make that area clearly dark or clearly light.',
        'Clear focal point, strong depth, generous empty space, balanced composition. Absolutely no text, letters, numbers, frame, badges, logos or watermark.',
    ) if x)


def product_sizes(photos: list[ProductImage]) -> str:
    """"সাইজ: ২, ৩, ৪": the sizes in stock; '' when there are none or the products differ."""
    found = set()
    for product in {x.product_id: x.product for x in photos}.values():
        sizes = {}
        for v in product.variants.filter(is_active=True).prefetch_related('attribute_values__attribute_value__attribute_type'):
            for a in v.attribute_values.all():
                if a.attribute_value.attribute_type.code == 'size' and v.stock_on_hand > 0:
                    sizes[a.attribute_value.label(True)] = None
        found.add(tuple(sizes))
    sizes = found.pop() if len(found) == 1 else ()
    if not sizes:
        return ''
    if all(re.fullmatch(r'\d+(\.\d+)?', x.translate(sis.BANGLA_DIGITS)) for x in sizes):
        sizes = sorted(sizes, key=lambda x: float(x.translate(sis.BANGLA_DIGITS)))
    return f'সাইজ: {", ".join(sizes)}'[:60]


def _colours(poster: bytes, ratio: str, look: str) -> dict:
    """Light words on a dark background or dark ones on a light background, and how much to
    darken behind them when it is neither."""
    img = Image.open(BytesIO(poster)).convert('L')
    left, top, right, bottom = _AREAS[ratio][0]
    tone = ImageStat.Stat(img.crop((int(left * img.width), int(top * img.height), int(right * img.width), int(bottom * img.height)))).mean[0] / 255
    if tone > .66:
        return {'colors': {'headline': '#3A1508', 'line': '#4A2C17', 'offer': '#B00020', 'sizes': '#4A2C17'}, 'shade': 0}
    return {'colors': {'headline': LOOKS[look][2], 'line': '#F7EEDC', 'offer': '#FFD93D', 'sizes': '#F7EEDC'}, 'shade': round(min(.6, max(0, tone - .22) * 1.5), 2)}


_LIMITS = {'headline': 60, 'line': 100, 'offer': 60, 'sizes': 80}


def _number(value, low: float, high: float, default: float) -> float:
    try:
        value = float(value)
    except (TypeError, ValueError):
        return default
    return min(high, max(low, value)) if value == value else default


def clean_words(raw) -> dict:
    """The words over a picture, with the size, colour and place of each."""
    raw = raw if isinstance(raw, dict) else {}
    scale, colors = (raw.get(k) if isinstance(raw.get(k), dict) else {} for k in ('scale', 'colors'))
    usual = {'headline': '#FBF3E4', 'line': '#F7EEDC', 'offer': '#FFD93D', 'sizes': '#F7EEDC'}
    return {
        'layers': True,
        **{k: str(raw.get(k) or '').strip()[:n] for k, n in _LIMITS.items()},
        'scale': {k: _number(scale.get(k), .4, 2.5, 1) for k in _LIMITS},
        'colors': {k: colors[k] if re.fullmatch(r'#[0-9a-fA-F]{6}', str(colors.get(k))) else usual[k] for k in _LIMITS},
        'y': _number(raw.get('y'), -.3, .9, 0),
        'shade': _number(raw.get('shade'), 0, .8, .45),
    }


def words_of(row: SocialImage) -> dict | None:
    """None for older pictures: their words are in the picture, or of another kind."""
    o = row.overlay or {}
    if o.get('layers'):
        return clean_words(o)
    if row.style in (sis.POSTER, sis.BANNER) or any(o.get(k) for k in ('headline', 'sub', 'badge', 'logo', 'website')):
        return None
    return clean_words({})


def make_poster(row: SocialImage, key: str) -> bytes:
    if not features.check('raqm'):  # Bengali letters would come out broken
        logger.error('AI poster: Pillow has no raqm/fribidi on this server (apt install libfribidi0)')
        raise sis.ImageError('সার্ভারে বাংলা লেখার একটি অংশ নেই — ডেভেলপারকে জানান')
    look = pick_look()
    photos = sis.photos_of(row)
    inputs = [sis.input_photo(x) for x in photos]
    sizes = product_sizes(photos)
    with ThreadPoolExecutor(4) as pool:  # no database use inside
        cuts = [pool.submit(sis.cut_out, key, x) for x in inputs]
        brief = _brief(key, row, photos, sis.sheet(inputs), look)
        cuts = [c.result() for c in cuts]
    size = row.overlay.get('text_size')
    size = size if size in TEXT_SIZES else 'M'
    brief['sizes'] = sizes
    words = {'look': look, 'text_size': size, 'scale': dict.fromkeys(_LIMITS, TEXT_SIZES[size]), **{k: brief[k] for k in _LIMITS}}
    row.overlay = {'look': look, 'text_size': size}
    sketch = _sketch(cuts, brief, row.ratio, LOOKS[look][1], TEXT_SIZES[size]) if cuts else None
    poster = sis.draw(key, _prompt(brief, look, row.ratio, len(cuts)), '2K', row.ratio, sketch)
    row.overlay = {**words, **clean_words({**words, **_colours(poster, row.ratio, look)})}
    return poster
