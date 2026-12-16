"""Social Post → AI Media → offer banner: big 3D letters over a photograph of the product.

The text model picks the words, the image model makes the photograph (the product at the
bottom, the place behind it dark and out of focus above) and the browser draws the words
(imageBanner.ts). So they are always spelled right, can be changed afterwards, and move in a video.
"""
import logging
import re
from concurrent.futures import ThreadPoolExecutor

from django.utils import timezone

from api.models import ProductImage, SocialImage
from api.services import social_image_service as sis
from api.services.social_poster_service import product_sizes

logger = logging.getLogger(__name__)


def _prices(photos: list[ProductImage]) -> dict:
    """What the shop itself knows, so the banner never depends on the AI for it. Nothing
    for several products together: each has its own price."""
    products = {x.product_id: x.product for x in photos}
    if len(products) != 1:
        return {'ribbon': '', 'price': '', 'percent': 0, 'varies': False}
    p, = products.values()
    price, before = p.effective_price, p.original_price
    varies = len({v.effective_price for v in p.variants.filter(is_active=True)}) > 1
    size, cost = product_sizes(photos).replace(':', '', 1), ''
    if price:
        now = f'৳{price:.0f}' + (' থেকে' if varies else '')
        cost = f'মূল্য ৳{before:.0f}, এখন {now}' if before > price and not varies else f'মূল্য {now}'
    return {
        'ribbon': ' | '.join(x for x in (size, cost) if x), 'price': cost, 'varies': varies,
        'percent': int((before - price) / before * 100) if before > price else 0,
    }


def _design(key: str, row: SocialImage, facts: str, shop: dict, photo: str | None) -> tuple[dict, str]:
    """(the words and colour, an English description of the scene behind them)"""
    source = f'{row.prompt}\n{facts}'
    question = '\n'.join(x for x in (
        'তুমি একটি বাংলাদেশি অনলাইন পূজার দোকানের ব্যানার ডিজাইনার। নিচের তথ্য থেকে একটি অফার ব্যানারের লেখাগুলো সাজাও।',
        f'দোকানের মালিকের নির্দেশনা (সবার আগে এটি মানবে): {row.prompt}' if row.prompt else '',
        facts,
        f'আজ {timezone.localdate():%d-%m-%Y} (শুধু ঋতু বোঝার জন্য, তারিখ হিসেবে লিখবে না)।',
        'ছবিটি শুধু background লাইনের জন্য: পণ্যটি কী তা দেখো। ছবির ভেতরের কোনো লেখা ব্যবহার করবে না।' if photo else '',
        'নিয়ম: তারিখ, ছাড়, দাম, কোড বা শর্ত শুধু ওপরে থাকলে লিখবে, কিছু বানাবে না। সহজ, সঠিক বাংলা বানান। যে লাইনের তথ্য নেই সেখানে key-এর পরে কিছু লিখবে না। একই কথা দুই লাইনে লিখবে না। বন্ধনীর ভেতরের লেখা শুধু উদাহরণ।',
        'ঠিক এই ৯টি লাইন দাও, প্রতিটি "key: লেখা" আকারে, আর কিছু নয়:',
        'kicker: ওপরের ছোট লেখা, সময় বা উপলক্ষ, ২-৪ শব্দ (শীতের পূজা উপলক্ষে / ডিসেম্বর মাসজুড়ে)',
        'line1: শিরোনামের প্রথম লাইন, ১-৩ শব্দ। মালিক অফারের নাম দিলে সেটি, নইলে পণ্যের নাম (বছরের শেষ / লাড্ডু গোপালের)',
        'line2: শিরোনামের দ্বিতীয় ও মূল লাইন, ১-৩ শব্দ (ধামাকা অফার / শীতের পোশাক)',
        'left: বড় সংখ্যার বাঁয়ের শব্দ (ফ্ল্যাট / মাত্র)',
        'big: শুধু সবচেয়ে বড় সংখ্যাটি; ছাড় থাকলে ছাড়, নইলে দাম (25% / ৳99)',
        'right: সংখ্যার ডানের শব্দ (ছাড়!)',
        'ribbon: মালিকের নির্দেশনায় তারিখ, সাইজ বা শর্ত থাকলে তা, নইলে খালি (১ ডিসেম্বর থেকে শুরু)',
        'color: ব্যানারের মূল গাঢ় রং #rrggbb; নির্দেশনায় রং বা উৎসব থাকলে সেই অনুযায়ী, নইলে #C8001B',
        'background: one line, 50-70 English words, a real photograph taken in a real place, not a design. '
        + ('Say what the product in the photo is and how such an item would really be displayed (standing, lying, hanging on a small stand), and the real surface it rests on; ' if photo else 'Say what real surface is at the bottom and which real objects lie on it; ')
        + 'two or three real props from Hindu puja decor that suit this product and differ from banner to banner (marigolds, a peacock feather, a brass lamp or bell, a conch, a kalash, bel leaves, a carved wooden temple frame), grouped unevenly at the sides; '
          'what is far behind in that same place, dark and softly out of focus, different from banner to banner (a carved temple arch or pillars, a home altar, old brick temple wall, hanging garlands, distant lamp lights), never a plain coloured wall or backdrop; '
          'where the warm light comes from. If the instruction names a colour, let real things in the place have it. No text, no deity figure unless asked for',
    ) if x)
    known = set(re.findall(r'\d+', source.translate(sis.BANGLA_DIGITS)))
    for attempt in range(2):
        answer = (attempt == 0 and sis.ask_gemini(question, photo)) or sis.ask(key, question, photo)
        raw = {k.lower(): v.strip(' *"“”').strip() for k, v in re.findall(r'^\W*(\w+)\W*?:[ \t]*(.*)$', answer, re.M)}
        words = sis.clean_banner({k: raw.get(k) for k in (*sis.BANNER_WORDS, 'color')})
        for k in sis.BANNER_WORDS:
            words[k] = sis.fix_vowels(words[k])
            # Never let a made-up discount, price or date through.
            if set(re.findall(r'\d+', words[k].translate(sis.BANGLA_DIGITS))) - known:
                words[k] = ''
        if not words['big'] and shop['percent'] and not row.prompt:
            words.update(left='', big=f'{shop["percent"]}%', right='ছাড়!')
        # "Flat 25%" and "up to 25%" are different offers: only say the one that was asked for.
        if re.search('সর্বোচ্চ|up ?to', source, re.I) and '%' in words['big']:
            words['left'] = 'সর্বোচ্চ'
        elif re.search('ফ্ল্যাট|ফ্লাট|সর্বোচ্চ', words['left']) and not re.search('ফ্ল্যাট|ফ্লাট|flat', source, re.I):
            words['left'] = ''
        if '৳' in words['big'] and shop['varies'] and not row.prompt:  # other sizes cost more
            words.update(left='মাত্র', right='থেকে')
        if not words['big']:
            words['left'] = words['right'] = ''
        if re.fullmatch(r'সাইজ[\s:]*[\d০-৯, ]+', words['ribbon']) and shop['price']:  # only the size: the price belongs with it
            words['ribbon'] += f' | {shop["price"]}'
        words['ribbon'] = (words['ribbon'] or shop['ribbon'])[:sis.BANNER_WORDS['ribbon']]
        if words['line1'] or words['line2']:
            return words, raw.get('background', '')[:600]
        logger.warning(f'AI banner words unreadable (try {attempt + 1}): {answer[:200]}')
    raise sis.ImageError('AI ব্যানারের লেখা সাজাতে পারেনি — নির্দেশনা একটু স্পষ্ট করে আবার চেষ্টা করুন')


def make_banner(row: SocialImage, key: str) -> bytes:
    """Sets row.overlay to the words; returns the photograph they go on."""
    photos = sis.photos_of(row)
    facts, shop, inputs = sis.product_facts(photos), _prices(photos), [sis.input_photo(x) for x in photos]
    with ThreadPoolExecutor(4) as pool:  # no database use inside
        cuts = [pool.submit(sis.cut_out, key, x) for x in inputs]
        words, scene = _design(key, row, facts, shop, sis.sheet(inputs))
        cut = sis.place([c.result() for c in cuts], row.ratio, 0.33) if cuts else None
    row.overlay = words
    prompt = (
        f'A real advertising photograph, shot with a full-frame camera and an 85mm lens. {scene} '
        'One continuous real place fills the whole frame: the surface runs back and melts into the background with natural depth and no hard line between them. '
        'In the upper two thirds that background is far behind, strongly out of focus and falls off into deep warm shadow, so its shapes are only just visible and nothing bright or sharp is there: big letters are printed over it later. '
        'Never a plain painted wall, a flat single colour, a paper backdrop or a frame split into two colour blocks. '
        + ((f'The {len(inputs)} items from the given photo are the heroes, all of them present, none added or left out,' if len(inputs) > 1 else 'The item from the given photo is the hero,')
           + ' sharp and in focus, at the same place and the same size in the frame as in the given photo, all below the middle, really resting on the surface, with true contact shadows and reflections, '
             'lit by the same warm light as everything around, with the puja props beside. The white around them in the given photo is not part of the scene. Keep the design, colours, material and pieces exactly; the angle may change to sit naturally. '
           if cut else 'The real objects are only in the bottom third of the frame, resting on the surface with true contact shadows. ')
        + 'Slightly uneven, hand-arranged styling, shallow depth of field, real textures, fine film grain. '
          'Not an illustration, not 3D, not a template: no confetti, no light rays, no glow or halo, no floating objects, no mirrored corners, no border or frame around the picture. ' + sis.NO_TEXT)
    return sis.draw(key, prompt, '2K', row.ratio, cut)
