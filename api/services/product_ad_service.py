"""New Meta ads made from products (Ads Center → "পণ্য থেকে বিজ্ঞাপন").

1 product → a single-image ad; 2–10 → a carousel, one card per product.
Each card links to the product page (with the order-matching url tags) or,
for the Messages goal, opens a chat. The product's first photo is sent to
Meta as a JPEG (act/adimages) and its hash reused for 30 days.
Ad text can be drafted by AI (Gemini → Agnes fallback, as for blog posts).
"""
import base64
import io
import json
import logging

from django.conf import settings
from django.core.cache import cache

from api.models import Product, SiteSetting
from api.services import social_ads_service as ads
from api.services.social_post_service import MetaError, _instagram_account_id

logger = logging.getLogger(__name__)

MAX_PRODUCTS = 10
_IMG_TTL = 30 * 86400


def _site() -> str:
    return settings.FRONTEND_URL.rstrip('/')


def product_link(p: Product) -> str:
    return f'{_site()}/products/{p.slug or p.id}'


def _first_image(p: Product):
    return next(iter(p.images.all()), None)


def _jpeg(field) -> bytes:
    from PIL import Image
    field.open('rb')
    try:
        img = Image.open(field)
        img.load()
    finally:
        field.close()
    img = img.convert('RGB')
    img.thumbnail((1080, 1080))
    out = io.BytesIO()
    img.save(out, 'JPEG', quality=88, optimize=True)
    return out.getvalue()


def image_hash(account: str, token: str, pimg) -> str:
    key = f'meta_ad_img:{account}:{pimg.pk}:{pimg.image.name}'
    cached = cache.get(key)
    if cached:
        return cached
    res = ads._post(f'{account}/adimages', token, {'bytes': base64.b64encode(_jpeg(pimg.image)).decode()})
    images = res.get('images') or {}
    h = next(iter(images.values()), {}).get('hash') if images else None
    if not h:
        raise MetaError('Meta did not accept the product photo.')
    cache.set(key, h, _IMG_TTL)
    return h


def _cta(goal: str, destination: str, link: str) -> dict:
    if goal == 'MESSAGES':
        if destination == 'WHATSAPP':
            return {'type': 'WHATSAPP_MESSAGE', 'value': {'app_destination': 'WHATSAPP'}}
        return {'type': 'MESSAGE_PAGE', 'value': {'app_destination': 'MESSENGER'}}
    return {'type': 'SHOP_NOW', 'value': {'link': link}}


def _price(p: Product) -> str:
    try:
        return f'৳{p.effective_price:,.0f}'
    except Exception:  # noqa: BLE001 — a price is a nicety, never a blocker
        return ''


def load_products(ids: list) -> list[Product]:
    """Active products with a photo, in the order picked."""
    found = {str(p.id): p for p in Product.objects.filter(id__in=ids, is_active=True).prefetch_related('images')}
    out = [found[str(i)] for i in ids if str(i) in found]
    missing = [p.name_en or p.name_bn for p in out if not _first_image(p)]
    if missing:
        raise MetaError(f'These products have no photo: {", ".join(missing)}')
    return out


def build_creative(products: list[Product], *, goal: str, destination: str, message: str,
                   headline: str, placements: list[str]) -> tuple[dict, list[str]]:
    """object_story_spec for one product (single image) or several (carousel).
    Returns (creative fields, placements) — Instagram is dropped when no
    Instagram account is linked to the Page."""
    account, token, page_id = ads._ads_credentials()
    if not 1 <= len(products) <= MAX_PRODUCTS:
        raise MetaError(f'Pick 1 to {MAX_PRODUCTS} products.')

    spec: dict = {'page_id': page_id}
    if len(products) == 1:
        p = products[0]
        link = product_link(p)
        spec['link_data'] = {
            'link': link, 'message': message,
            'name': (headline or p.name_bn or p.name_en)[:255],
            'description': _price(p),
            'image_hash': image_hash(account, token, _first_image(p)),
            'call_to_action': _cta(goal, destination, link),
        }
    else:
        cards = []
        for p in products:
            link = product_link(p)
            cards.append({
                'link': link, 'name': (p.name_bn or p.name_en)[:255], 'description': _price(p),
                'image_hash': image_hash(account, token, _first_image(p)),
                'call_to_action': _cta(goal, destination, link),
            })
        spec['link_data'] = {
            'link': f'{_site()}/products', 'message': message, 'child_attachments': cards,
            'multi_share_optimized': True, 'multi_share_end_card': False,
            'call_to_action': _cta(goal, destination, f'{_site()}/products'),
        }

    creative: dict = {'object_story_spec': spec}
    if goal != 'MESSAGES':
        creative['url_tags'] = ads.AD_URL_TAGS
    if 'instagram' in placements:
        try:
            ig = _instagram_account_id(page_id, SiteSetting.get().facebook_page_access_token)
            spec['instagram_user_id'] = ig
            creative['instagram_user_id'] = ig
        except MetaError:
            placements = [p for p in placements if p != 'instagram'] or ['facebook']
    return creative, placements


def ai_text(products: list[Product], goal: str, lang: str = 'bn') -> dict:
    """{message, headline} drafted by AI. Raises on AI failure."""
    from api.services.blog_ai_service import _gemini
    items = '\n'.join(f'- {p.name_bn} / {p.name_en} — {_price(p)}' for p in products)
    action = 'message us on Messenger to order' if goal == 'MESSAGES' else 'tap Shop Now to order on our website'
    language = 'Bangla (natural, warm, not machine-translated)' if lang == 'bn' else 'simple English'
    prompt = (
        'You write Facebook/Instagram ad text for PujariGhar, a Bangladeshi shop for puja and Hindu religious items, '
        'delivering across Bangladesh.\n'
        f'Products:\n{items}\n\n'
        f'Write in {language}. Primary text: 2–4 short lines, respectful (no exaggerated or false claims, '
        f'no "best in the world"), mention cash on delivery, end by asking people to {action}. 1–2 fitting emoji at most. '
        'Headline: under 40 characters.\n'
        'Reply as JSON: {"message": "...", "headline": "..."}'
    )
    raw = _gemini(prompt, as_json=True, temperature=0.8)
    try:
        data = json.loads(raw[raw.find('{'): raw.rfind('}') + 1])
    except ValueError:
        raise MetaError('AI reply could not be read — try again.')
    return {'message': str(data.get('message') or '').strip()[:1500], 'headline': str(data.get('headline') or '').strip()[:100]}
