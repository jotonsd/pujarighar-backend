"""AI blog writer for the admin Blog page.

From one topic, fully automatic, in a background thread:
  1. KEYWORDS  Gemini + Google Search: focus keyword, related keywords, the
               questions people ask (plus what customers search on our own site)
  2. DRAFT     Gemini writes the Bangla article (HTML for the Tiptap editor)
  3. REVIEW    a second Gemini call edits it like an editor: facts, spelling, GEO
  4. FINAL     the draft rewritten with the review applied
  5. ENGLISH   the English version of the final article
  6. SEO       titles, SEO titles, meta descriptions, GEO score, cover idea
  7. COVER     Agnes draws the cover, cropped to 1980x960 and kept under 100 KB
Saved as an UNPUBLISHED BlogPost: a person reads it and publishes it.

Uses the site's own Gemini model setting (the free flash-lite), so every call
retries on the free tier's per-minute limit instead of failing.
"""
import json
import logging
import re
import threading
import time
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import close_old_connections, connection
from django.db.models import Count
from django.utils import timezone
from functools import lru_cache
from pathlib import Path

from concurrent.futures import ThreadPoolExecutor

from PIL import Image, ImageDraw, ImageEnhance, ImageFilter, ImageFont

from api.models import BlogAiJob, BlogPost, Product, SearchLog, SiteSetting

logger = logging.getLogger(__name__)

# Cover: the size the blog list and post page already show it at (2.06:1).
COVER_W, COVER_H = 1980, 960
COVER_MAX_BYTES = 100 * 1024

# Article length per language (owner's choice): a focused read that
# flash-lite can write without padding or repeating itself.
WORDS_MIN, WORDS_MAX = 800, 900

STUCK_AFTER = timedelta(minutes=20)
MAX_PER_DAY = 20

_GEMINI_TRIES = 4
_GEMINI_TIMEOUT = 120  # seconds per call; a full 900-word answer takes ~30-60s
_GEMINI_WAIT = 20  # seconds; the free tier resets its per-minute limit

ALLOWED_TAGS = ('h2', 'h3', 'p', 'ul', 'ol', 'li', 'strong', 'em', 'a', 'blockquote', 'br')

# Our own checklist (there is no official GEO score): how easy the article is
# for AI assistants (ChatGPT, Gemini, Perplexity) to understand and quote.
GEO_CRITERIA = [
    ('direct_answer', 15, 'The first 2-3 sentences directly answer the topic question.'),
    ('question_headings', 15, 'H2/H3 headings are phrased the way people ask questions.'),
    ('faq', 15, 'A FAQ section with 4-5 short, self-contained question/answer pairs.'),
    ('specific_facts', 15, 'Concrete facts, numbers, steps, names; no vague filler.'),
    ('structure', 10, 'Short paragraphs, bullet or numbered lists, one idea per section.'),
    ('brand_entity', 10, 'PujariGhar is named clearly as a Bangladeshi online puja shop, with relevant products linked.'),
    ('quotable', 10, 'Short standalone sentences an AI could quote without context.'),
    ('keyword_coverage', 10, 'Focus and related keywords used naturally, not stuffed.'),
]

STEP_LABELS = {
    'KEYWORDS': 'কীওয়ার্ড খোঁজা হচ্ছে',
    'DRAFT': 'খসড়া লেখা হচ্ছে',
    'REVIEW': 'রিভিউ হচ্ছে',
    'FINAL': 'চূড়ান্ত সংস্করণ লেখা হচ্ছে',
    'ENGLISH': 'ইংরেজি সংস্করণ লেখা হচ্ছে',
    'SEO': 'SEO ও GEO স্কোর',
    'COVER': 'কভার ছবি তৈরি হচ্ছে',
    'SAVING': 'সংরক্ষণ হচ্ছে',
}


class BlogAiError(Exception):
    """A message safe to show the admin."""


# ── Gemini ────────────────────────────────────────────────────────────────────

_ctx = threading.local()  # the job this thread is working on, for progress notes


def _note(text: str) -> None:
    """A short live note under the current step (e.g. "retrying in 20s")."""
    job_id = getattr(_ctx, 'job_id', None)
    if job_id:
        BlogAiJob.objects.filter(pk=job_id).update(detail=text[:300], updated_at=timezone.now())


def _is_timeout(msg: str) -> bool:
    low = msg.lower()
    return 'timeout' in low or 'timed out' in low or 'deadline' in low


def _gemini(prompt: str, *, search: bool = False, as_json: bool = False, temperature: float = 0.7) -> str:
    """Ask Gemini; if it fails (limit, outage, bad key), ask Agnes's text model instead.

    Search-grounded calls don't fall back here — Agnes can't search, and the
    keyword step already retries as a plain call, which does fall back.
    """
    try:
        return _ask_gemini(prompt, search=search, as_json=as_json, temperature=temperature)
    except BlogAiError as gemini_error:
        if search:
            raise
        key = SiteSetting.get().agnes_api_key
        if not key:
            raise
        _note('Gemini কাজ করছে না — Agnes AI দিয়ে লেখা হচ্ছে...')
        return _ask_agnes(key, prompt, as_json=as_json, gemini_error=gemini_error)


def _ask_agnes(key: str, prompt: str, *, as_json: bool, gemini_error: BlogAiError) -> str:
    from api.services import social_image_service as sis

    if as_json:
        prompt += '\n\nReply with valid JSON only — no markdown fences, no extra text.'
    try:
        text = sis.ask(key, prompt, timeout=(10, _GEMINI_TIMEOUT))
    except Exception as e:  # noqa: BLE001 — requests/HTTP/ImageError
        logger.warning(f'Agnes blog fallback failed: {e}')
        raise BlogAiError(f'{gemini_error} — Agnes AI দিয়েও হয়নি') from e
    if not text:
        raise BlogAiError(f'{gemini_error} — Agnes AI ফাঁকা উত্তর দিয়েছে')
    _note('')
    return text


def _ask_gemini(prompt: str, *, search: bool = False, as_json: bool = False, temperature: float = 0.7) -> str:
    from google import genai
    from google.genai import types

    s = SiteSetting.get()
    if not s.gemini_api_key:
        raise BlogAiError('Gemini API কী সেট করা নেই — সেটিংসে যোগ করুন')
    # Google Search grounding: one short try only — when its (small) free
    # quota is used up it can hang or 429 for minutes; the caller then falls
    # back to plain Gemini instead of the job sitting on this step.
    timeout_s, tries = (60, 1) if search else (_GEMINI_TIMEOUT, _GEMINI_TRIES)
    client = genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(timeout=timeout_s * 1000))
    config = types.GenerateContentConfig(temperature=temperature)
    if search:
        # Grounding can't be combined with a JSON response type — the prompt
        # asks for JSON and _json() digs it out of the text instead.
        config.tools = [types.Tool(google_search=types.GoogleSearch())]
    elif as_json:
        config.response_mime_type = 'application/json'

    last = None
    timeouts = 0
    for attempt in range(tries):
        _note('Google Search দিয়ে খোঁজা হচ্ছে...' if search else '')
        try:
            answer = client.models.generate_content(model=s.gemini_model or 'gemini-3.1-flash-lite', contents=prompt, config=config)
            text = (answer.text or '').strip()
            if text:
                _note('')
                return text
            last = 'empty answer'
        except Exception as e:  # noqa: BLE001 — the SDK raises many types
            last = e
            msg = str(e)
            if any(x in msg for x in ('API key not valid', 'API_KEY_INVALID', 'PERMISSION_DENIED')):
                raise BlogAiError('Gemini API কী কাজ করছে না — সেটিংসে কী ঠিক আছে কি না দেখুন')
            if _is_timeout(msg):
                timeouts += 1
                if timeouts > 1:  # a second slow answer won't be faster a third time
                    break
            elif not any(x in msg for x in ('429', 'RESOURCE_EXHAUSTED', '500', '503', 'UNAVAILABLE')):
                break
        if attempt == tries - 1:
            break
        wait = _GEMINI_WAIT * (attempt + 1)
        _note(f'Gemini ব্যস্ত বা ফ্রি সীমায় পৌঁছেছে — {wait} সেকেন্ড পরে আবার চেষ্টা ({attempt + 2}/{tries})')
        time.sleep(wait)
    logger.warning(f'Gemini blog call failed (search={search}): {last}')
    raise BlogAiError('Gemini থেকে উত্তর আসেনি (ফ্রি সীমা শেষ হতে পারে) — একটু পরে আবার চেষ্টা করুন')


def _json(text: str) -> dict:
    text = re.sub(r'^```(?:json)?\s*|\s*```$', '', text.strip())
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r'\{.*\}', text, re.S)
        if not m:
            raise BlogAiError('AI-এর উত্তর বোঝা যায়নি — আবার চেষ্টা করুন')
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            raise BlogAiError('AI-এর উত্তর বোঝা যায়নি — আবার চেষ্টা করুন')
    if not isinstance(data, dict):
        raise BlogAiError('AI-এর উত্তর বোঝা যায়নি — আবার চেষ্টা করুন')
    return data


def _clean_html(text: str, locale: str, allowed_links: set[str] | None = None) -> str:
    """Only the tags the blog editor uses; links only to our own product/blog
    pages that really exist (`allowed_links` holds "products/<slug>" and
    "blog/<slug>") — a made-up link would be a 404, which hurts SEO."""
    text = re.sub(r'^```(?:html)?\s*|\s*```$', '', text.strip())
    # The post title is its own field — an <h1> in the body would be a second one.
    text = re.sub(r'<(script|style|iframe|h1)[^>]*>.*?</\1>', '', text, flags=re.S | re.I)
    text = re.sub(r'</?(?:html|head|body|article|section|div|span|h1)[^>]*>', '', text, flags=re.I)

    prefix = '' if locale == 'bn' else '/en'

    def _tag(m):
        closing, name, attrs = m.group(1), m.group(2).lower(), m.group(3) or ''
        if name not in ALLOWED_TAGS:
            return ''
        if name == 'a' and not closing:
            href = re.search(r'href\s*=\s*["\']([^"\']+)["\']', attrs)
            target = re.search(r'/(products|blog)/([\w\-%]+)', href.group(1)) if href else None
            path = f'{target.group(1)}/{target.group(2)}' if target else ''
            ok = path and (allowed_links is None or path in allowed_links)
            return f'<a href="{prefix}/{path}" target="_blank" rel="noopener noreferrer">' if ok else '<a>'
        return f'</{name}>' if closing else f'<{name}>'

    text = re.sub(r'<(/?)([a-zA-Z0-9]+)([^>]*)>', _tag, text)
    text = re.sub(r'<a>(.*?)</a>', r'\1', text, flags=re.S)  # links that weren't to a product
    return _drop_prices(text).strip()


_MONEY = re.compile(r'টাকা|৳|\bTk\b\.?|\bBDT\b|\btaka\b', re.I)


def _drop_prices(text: str) -> str:
    """Safety net for the "no prices" rule: drop a bracket like "(মূল্য ২৮০ টাকা)"
    or "(৳280)" — a number with a currency — if the AI wrote one anyway."""
    def bracket(m):
        inner = m.group(1)
        return '' if re.search(r'[0-9০-৯]', inner) and _MONEY.search(inner) else m.group(0)
    return re.sub(r'\s*[(（]([^()（）<>]{1,60})[)）]', bracket, text)


def _words(html: str) -> int:
    return len(re.sub(r'<[^>]+>', ' ', html).split())


# ── Context from our own shop ─────────────────────────────────────────────────

def _site_searches() -> list[str]:
    since = timezone.now() - timedelta(days=90)
    rows = (SearchLog.objects.filter(created_at__gte=since).values('query')
            .annotate(n=Count('id')).order_by('-n')[:40])
    return [r['query'] for r in rows]


def _products(topic: str, keywords: list[str], featured=None) -> list[dict]:
    """Products the article may link to — real names and slugs only (no prices:
    they change, and an old blog would show the wrong one).
    Searched in the database (not just the first few hundred), best matches first;
    the product the post is about (if any) is always first."""
    from django.db.models import Q

    words = list(dict.fromkeys(w.lower() for w in re.split(r'\W+', ' '.join([topic, *keywords])) if len(w) > 2))[:15]
    base = (Product.objects.filter(is_active=True, is_package=False).exclude(slug__isnull=True).exclude(slug='')
            .select_related('category'))
    query = Q()
    for w in words:
        query |= Q(name_bn__icontains=w) | Q(name_en__icontains=w) | Q(category__name_bn__icontains=w) | Q(category__name_en__icontains=w)
    candidates = list(base.filter(query)[:300]) if words else []
    scored = []
    for p in candidates:
        hay = f'{p.name_bn} {p.name_en} {p.category.name_bn} {p.category.name_en}'.lower()
        scored.append((sum(1 for w in words if w in hay), p))
    picked = [p for _, p in sorted(scored, key=lambda x: -x[0])[:15]] or list(base[:10])
    if featured:
        picked = [featured] + [p for p in picked if p.pk != featured.pk][:14]
    return [{'name_bn': p.name_bn, 'name_en': p.name_en, 'slug': p.slug, 'category': p.category.name_bn,
             'in_stock': float(p.stock_on_hand or 0) > 0} for p in picked if p.slug]


def _product_facts(product) -> str:
    """Everything the shop knows about the product the post is about, so the
    AI writes from facts instead of guessing."""
    def plain(html: str) -> str:
        return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html or '')).strip()[:1500]

    variants = []
    for v in product.variants.filter(is_active=True):
        variants.append(f'{v.label(True)} / {v.label(False)}: '
                        + ('in stock' if float(v.stock_on_hand or 0) > 0 else 'out of stock'))
    facts = {
        'name_bn': product.name_bn, 'name_en': product.name_en, 'slug': product.slug,
        'category': f'{product.category.name_bn} / {product.category.name_en}',
        'brand': getattr(product.brand, 'name_bn', '') if getattr(product, 'brand_id', None) else '',
        'in_stock': float(product.stock_on_hand or 0) > 0,
        'weight_kg': str(product.weight_kg) if product.weight_kg else '',
        'description_bn': plain(product.description_bn),
        'description_en': plain(product.description_en),
        'variants': variants[:20],
    }
    return json.dumps({k: v for k, v in facts.items() if v not in ('', [], None)}, ensure_ascii=False)


def _related_posts(topic: str, keywords: list[str]) -> list[dict]:
    """Our own published posts the new one can link to (internal links help SEO)."""
    words = {w.lower() for w in re.split(r'\W+', ' '.join([topic, *keywords])) if len(w) > 2}
    scored = []
    for post in BlogPost.objects.filter(is_active=True).exclude(slug__isnull=True).exclude(slug='')[:300]:
        hay = f'{post.title_bn} {post.title_en} {post.focus_keyword}'.lower()
        score = sum(1 for w in words if w in hay)
        if score:
            scored.append((score, post))
    return [{'title_bn': p.title_bn, 'title_en': p.title_en, 'slug': p.slug}
            for _, p in sorted(scored, key=lambda x: -x[0])[:6]]


def _links(products: list[dict], posts: list[dict]) -> set[str]:
    return {f"products/{p['slug']}" for p in products} | {f"blog/{p['slug']}" for p in posts}


# ── The steps ─────────────────────────────────────────────────────────────────

SHOP = ('PujariGhar (পূজারিঘর, pujarighar.com) — a Bangladeshi online shop for Hindu puja items: '
        'idols/murti, puja samagri, incense (dhupkathi), lamps, conch, brass items, Laddu Gopal dresses and more, '
        'with home delivery across Bangladesh.')


def _featured(job: BlogAiJob) -> str:
    if not job.product_id:
        return ''
    return (f'\nTHIS ARTICLE IS ABOUT OUR PRODUCT (use only these facts about it; never add features, sizes, '
            f'or materials that are not here; never mention its price):\n{_product_facts(job.product)}\n')


def _keywords(job: BlogAiJob) -> dict:
    prompt = f"""You are an SEO and GEO (generative engine optimisation) researcher for {SHOP}
Topic for a new blog article: "{job.topic}"
{f'Owner notes: {job.notes}' if job.notes else ''}{_featured(job)}
What customers searched on our own site recently: {', '.join(_site_searches()[:40]) or 'none'}

Use Google Search to see what Bangladeshi Hindus actually search and ask about this topic (Bangla and English),
and what the top-ranking pages cover. The topic can be any puja, festival, occasion or subject our customers
care about (e.g. Durga Puja, Diwali, Pohela Boishakh, weddings, gifts, home decor) — find the angle that fits
PujariGhar's readers. Then answer ONLY with JSON:
{{
  "focus_keyword_bn": "main Bangla keyword, 2-5 words",
  "focus_keyword_en": "main English keyword, 2-5 words",
  "keywords_bn": ["8-12 related Bangla keywords / phrases"],
  "keywords_en": ["8-12 related English keywords"],
  "questions_bn": ["6-8 real questions people ask, in Bangla"],
  "angle": "one sentence: what our article should cover that the top results miss",
  "outline_bn": ["5-7 H2 headings in Bangla, question-style where natural, last one is the FAQ"]
}}"""
    try:
        data = _json(_gemini(prompt, search=True, temperature=0.4))
    except BlogAiError as e:
        if 'কী' in str(e):  # bad key: no point retrying without search
            raise
        # Grounding has its own (small) free quota — fall back to plain Gemini.
        logger.warning('Blog keyword research without Google Search: %s', e)
        _note('Google Search পাওয়া যায়নি — Gemini নিজেই কীওয়ার্ড বের করছে')
        data = _json(_gemini(prompt, as_json=True, temperature=0.4))
    return {
        'focus_keyword_bn': str(data.get('focus_keyword_bn', ''))[:150],
        'focus_keyword_en': str(data.get('focus_keyword_en', ''))[:150],
        'keywords_bn': [str(x) for x in data.get('keywords_bn', [])][:12],
        'keywords_en': [str(x) for x in data.get('keywords_en', [])][:12],
        'questions_bn': [str(x) for x in data.get('questions_bn', [])][:8],
        'angle': str(data.get('angle', ''))[:500],
        'outline_bn': [str(x) for x in data.get('outline_bn', [])][:9],
    }


def _rules(locale: str) -> str:
    lang = 'simple, correct, natural Bangla (standard spelling, no English words where a common Bangla word exists)' \
        if locale == 'bn' else 'clear, natural English for Bangladeshi readers'
    prefix = '' if locale == 'bn' else '/en'
    return f"""Writing rules:
- Language: {lang}. Respectful towards deities and rituals.
- Any puja, festival, occasion or topic is fine. Write it for PujariGhar's readers (Bangladeshi Hindu families):
  bring in the related puja, rituals, traditions or our products wherever that fits naturally, without forcing it.
- No politics, no other religion criticised, no medical, legal or financial claims, no superstition presented as guaranteed results.
- Length: {WORDS_MIN}-{WORDS_MAX} words.
- Start with 2-3 sentences that directly answer the topic (no "in this article we will...").
- H2 headings phrased the way people ask, H3 for sub-points. Short paragraphs (2-4 sentences). Use lists for steps/items.
- Include a FAQ section near the end: an H2, then 4-5 questions as H3 each followed by a 1-2 sentence answer.
- Mention PujariGhar naturally 2-3 times (not salesy). Link 2-5 relevant products from the list ONLY,
  as <a href="{prefix}/products/SLUG">name</a>, and 1-3 of our related blog posts from the list (if any)
  as <a href="{prefix}/blog/SLUG">title</a>. Use only slugs from the lists. Never invent products, posts,
  discounts, dates or delivery promises.
- NEVER mention any price, cost or amount of money (no টাকা, ৳, Tk, "মূল্য", "দাম ... টাকা") — prices change and the post stays online.
- Use only facts you are sure of; for ritual details that vary by region/family, say so.
- Output ONLY the article body as HTML using these tags: {', '.join(ALLOWED_TAGS)}. No <h1>, no title, no markdown, no code fences."""


def _draft(job: BlogAiJob, kw: dict, products: list[dict], posts: list[dict]) -> str:
    prompt = f"""You are an expert Bangla content writer for {SHOP}
Write a blog article on: "{job.topic}"
{f'Owner notes (follow these first): {job.notes}' if job.notes else ''}{_featured(job)}
Focus keyword: {kw['focus_keyword_bn']} (use it in the first paragraph and 1-2 headings)
Related keywords: {', '.join(kw['keywords_bn'])}
Questions to answer: {' | '.join(kw['questions_bn'])}
Angle: {kw['angle']}
Suggested outline: {' | '.join(kw['outline_bn'])}
Our products you may link: {json.dumps(products, ensure_ascii=False)}
Our related blog posts you may link: {json.dumps(posts, ensure_ascii=False)}

{_rules('bn')}"""
    return _clean_html(_gemini(prompt, temperature=0.8), 'bn', _links(products, posts))


def _review(job: BlogAiJob, kw: dict, draft: str, products: list[dict]) -> list[str]:
    criteria = '\n'.join(f'- {c[2]}' for c in GEO_CRITERIA)
    prompt = f"""You are a strict senior editor for {SHOP}
Review this Bangla blog draft on "{job.topic}" (focus keyword: {kw['focus_keyword_bn']}).{_featured(job)}
Check: wrong or doubtful facts about rituals, made-up product facts, ANY price or money amount (must be removed) (allowed products: {json.dumps(products, ensure_ascii=False)}),
Bangla spelling/grammar, repetition, filler, keyword stuffing, length ({_words(draft)} words; target {WORDS_MIN}-{WORDS_MAX}), and these GEO points:
{criteria}

Answer ONLY with JSON: {{"fixes": ["8-15 specific, actionable fixes, each one sentence, in Bangla"]}}

DRAFT:
{draft}"""
    data = _json(_gemini(prompt, as_json=True, temperature=0.3))
    return [str(x) for x in data.get('fixes', [])][:15]


def _final(job: BlogAiJob, kw: dict, draft: str, fixes: list[str], products: list[dict], posts: list[dict]) -> str:
    prompt = f"""You are an expert Bangla content writer for {SHOP}
Rewrite this draft into the final article, applying EVERY editor fix below. Keep what is already good.
Topic: "{job.topic}" | Focus keyword: {kw['focus_keyword_bn']}{_featured(job)}
Editor fixes:
{chr(10).join(f'- {f}' for f in fixes)}
Our products you may link: {json.dumps(products, ensure_ascii=False)}
Our related blog posts you may link: {json.dumps(posts, ensure_ascii=False)}

{_rules('bn')}

DRAFT:
{draft}"""
    return _clean_html(_gemini(prompt, temperature=0.6), 'bn', _links(products, posts))


def _english(job: BlogAiJob, kw: dict, final_bn: str, products: list[dict], posts: list[dict]) -> str:
    prompt = f"""Write the English version of this Bangla blog article for {SHOP}{_featured(job)}
Not a word-for-word translation: natural English with the same structure, facts, FAQ and product links.
Keep Hindu terms readers know (puja, aarti, prasad, murti) with a short explanation on first use.
English focus keyword: {kw['focus_keyword_en']}; related: {', '.join(kw['keywords_en'])}
Our products: {json.dumps(products, ensure_ascii=False)}
Our related blog posts: {json.dumps(posts, ensure_ascii=False)}

{_rules('en')}

BANGLA ARTICLE:
{final_bn}"""
    return _clean_html(_gemini(prompt, temperature=0.5), 'en', _links(products, posts))


def _seo_and_geo(job: BlogAiJob, kw: dict, bn: str, en: str) -> dict:
    criteria = '\n'.join(f'- {key} (max {pts}): {desc}' for key, pts, desc in GEO_CRITERIA)
    prompt = f"""For this blog article from {SHOP} on "{job.topic}", answer ONLY with JSON:
{{
  "title_bn": "Bangla title, under 70 characters, contains the focus keyword {kw['focus_keyword_bn']}",
  "title_en": "English title, under 70 characters",
  "seo_title_bn": "Bangla SEO title, max 60 characters, ends with | পূজারিঘর if it fits",
  "seo_title_en": "English SEO title, max 60 characters, ends with | PujariGhar if it fits",
  "meta_description_bn": "Bangla meta description, 130-160 characters, with the focus keyword and a reason to click",
  "meta_description_en": "English meta description, 130-160 characters",
  "geo": [{{"key": "criterion key", "score": number, "note": "one short Bangla sentence why"}}],
  "cover_prompt": "120-170 English words of art direction for an animated-film style blog cover, written as labelled parts: SUBJECT (one clear hero subject that fits the topic, e.g. a decorated puja thali, a cute animated child devotee lighting a diya, the festival's key items), SETTING (festive Bangladeshi Hindu home, temple or courtyard where it suits), LIGHTING (warm golden key light, rim light, volumetric glow from diyas), CAMERA (eye level or slight low angle, 35mm, shallow depth of field), COLOUR PALETTE (3-4 named colours), MOOD, SMALL DETAILS (3-5 specific props). The hero subject in the RIGHT THIRD of a wide 16:9 frame, the LEFT half soft blurred background only (our title goes there). No text, letters, logos or watermarks. Deities only respectfully."
}}
Score the BANGLA article honestly against each GEO criterion (score from 0 to its max):
{criteria}

BANGLA ARTICLE:
{bn}

ENGLISH ARTICLE (first part):
{en[:3000]}"""
    data = _json(_gemini(prompt, as_json=True, temperature=0.3))
    maxes = {k: pts for k, pts, _ in GEO_CRITERIA}
    breakdown = []
    for item in data.get('geo', []) if isinstance(data.get('geo'), list) else []:
        key = str(item.get('key', ''))
        if key in maxes and key not in {b['key'] for b in breakdown}:
            try:
                score = max(0, min(maxes[key], int(round(float(item.get('score', 0))))))
            except (TypeError, ValueError):
                score = 0
            breakdown.append({'key': key, 'score': score, 'max': maxes[key], 'note': str(item.get('note', ''))[:200]})
    data['geo'] = breakdown
    data['geo_score'] = sum(b['score'] for b in breakdown) if breakdown else None
    return data


# ── Cover image ───────────────────────────────────────────────────────────────

_ASSETS = Path(__file__).resolve().parent.parent
_FONTS = _ASSETS / 'fonts'  # Hind Siliguri, as on the website
_DEFAULT_LOGO = _ASSETS / 'assets' / 'logo.png'


@lru_cache(maxsize=32)
def _font(px: int, weight: str = 'Bold') -> ImageFont.FreeTypeFont:
    # RAQM shapes Bangla conjuncts and vowel signs correctly.
    return ImageFont.truetype(str(_FONTS / f'HindSiliguri-{weight}.ttf'), px, layout_engine=ImageFont.Layout.RAQM)


def _crop_cover(data: bytes) -> Image.Image:
    """Centre-crop to 1980x960."""
    img = Image.open(BytesIO(data)).convert('RGB')
    target = COVER_W / COVER_H
    w, h = img.size
    if w / h > target:
        nw = int(h * target)
        img = img.crop(((w - nw) // 2, 0, (w - nw) // 2 + nw, h))
    else:
        nh = int(w / target)
        img = img.crop((0, (h - nh) // 2, w, (h - nh) // 2 + nh))
    img = img.resize((COVER_W, COVER_H), Image.LANCZOS)
    # A light finishing pass: crisper detail, a touch more contrast and colour.
    img = img.filter(ImageFilter.UnsharpMask(radius=1.4, percent=70, threshold=3))
    img = ImageEnhance.Contrast(img).enhance(1.05)
    return ImageEnhance.Color(img).enhance(1.06)


def _wrap(text: str, font: ImageFont.FreeTypeFont, width: int) -> list[str]:
    lines, line = [], ''
    for word in text.split():
        trial = f'{line} {word}'.strip()
        if line and font.getlength(trial) > width:
            lines.append(line)
            line = word
        else:
            line = trial
    if line:
        lines.append(line)
    return lines


def _title_lines(title: str, width: int) -> tuple[ImageFont.FreeTypeFont, list[str]]:
    """Biggest size (96px down to 58px) that fits in 3 lines; cut with … if still too long."""
    for px in range(96, 57, -4):
        font = _font(px)
        lines = _wrap(title, font, width)
        if len(lines) <= 3:
            return font, lines
    lines = lines[:3]
    while font.getlength(lines[2] + '…') > width and ' ' in lines[2]:
        lines[2] = lines[2].rsplit(' ', 1)[0]
    lines[2] += '…'
    return font, lines


def _logo() -> Image.Image | None:
    try:
        uploaded = SiteSetting.get().logo
        if uploaded:
            with uploaded.open('rb') as f:
                return Image.open(BytesIO(f.read())).convert('RGBA')
    except Exception:  # noqa: BLE001 — fall back to the bundled logo
        pass
    try:
        return Image.open(_DEFAULT_LOGO).convert('RGBA')
    except Exception:  # noqa: BLE001
        return None


GOLD = (247, 190, 72)
GOLD_LIGHT = (255, 221, 140)
MAROON = (58, 8, 12)


def _mandala(size: int, color: tuple, alpha: int) -> Image.Image:
    """A simple line mandala (rings of petals and dots) — festive texture behind the text."""
    import math
    m = Image.new('RGBA', (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(m)
    c = size / 2
    col = (*color, alpha)
    for ring, (radius, petals, pr) in enumerate(((0.18, 8, 0.07), (0.3, 12, 0.07), (0.42, 16, 0.06))):
        r = radius * size
        for k in range(petals):
            ang = 2 * math.pi * k / petals + ring * 0.2
            x, y = c + r * math.cos(ang), c + r * math.sin(ang)
            pw = pr * size
            d.ellipse((x - pw, y - pw, x + pw, y + pw), outline=col, width=3)
        d.ellipse((c - r, c - r, c + r, c + r), outline=col, width=2)
    for k in range(32):
        ang = 2 * math.pi * k / 32
        x, y = c + 0.49 * size * math.cos(ang), c + 0.49 * size * math.sin(ang)
        d.ellipse((x - 5, y - 5, x + 5, y + 5), fill=col)
    d.ellipse((c - 0.06 * size, c - 0.06 * size, c + 0.06 * size, c + 0.06 * size), outline=col, width=3)
    return m


def _globe(d: ImageDraw.ImageDraw, cx: int, cy: int, r: int, color: tuple) -> None:
    d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=color, width=4)
    d.ellipse((cx - r // 2, cy - r, cx + r // 2, cy + r), outline=color, width=3)
    d.line((cx - r, cy, cx + r, cy), fill=color, width=3)
    d.line((cx - r + 5, cy - r // 2, cx + r - 5, cy - r // 2), fill=color, width=2)
    d.line((cx - r + 5, cy + r // 2, cx + r - 5, cy + r // 2), fill=color, width=2)


def _brand_cover(img: Image.Image, title: str) -> Image.Image:
    """Our own design over the AI photo — drawn here, never by the AI, so the
    Bangla is always spelled right. Maroon-to-saffron fade with a golden glow
    and faint mandala on the left, a gold frame, a gold "পূজারিঘর ব্লগ" tag,
    the title with a gold divider, and a bottom bar with the logo and website."""
    W, H = img.size
    pad = 96
    text_w = int(W * 0.50)

    # 1. Rich maroon fade from the left, warmed with a saffron tint.
    fade = Image.new('L', (W, 1))
    for x in range(W):
        t = x / (W * 0.70)
        fade.putpixel((x, 0), int(225 * max(0.0, 1 - t) ** 1.25))
    fade = fade.resize((W, H))
    tint = Image.new('RGB', (W, H), MAROON)
    img = Image.composite(tint, img, fade)
    # Soft saffron glow behind the title.
    glow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    ImageDraw.Draw(glow).ellipse((-W * 0.15, H * 0.05, W * 0.45, H * 0.95), fill=(255, 140, 20, 70))
    glow = glow.filter(ImageFilter.GaussianBlur(160))
    img = Image.alpha_composite(img.convert('RGBA'), glow)

    # 2. Faint mandala and festive bokeh on the left.
    mandala = _mandala(760, GOLD_LIGHT, 34)
    img.alpha_composite(mandala, (-260, (H - 760) // 2))
    bokeh = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    bd = ImageDraw.Draw(bokeh)
    for (x, y, r, a) in ((820, 120, 26, 90), (900, 820, 34, 70), (60, 60, 18, 80), (760, 520, 14, 70), (980, 300, 20, 60)):
        bd.ellipse((x - r, y - r, x + r, y + r), fill=(*GOLD_LIGHT, a))
    img = Image.alpha_composite(img, bokeh.filter(ImageFilter.GaussianBlur(8)))

    layer = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(layer)

    # 3. Thin gold frame with corner dots.
    inset = 28
    draw.rounded_rectangle((inset, inset, W - inset, H - inset), radius=26, outline=(*GOLD, 200), width=3)
    for cx, cy in ((inset, inset), (W - inset, inset), (inset, H - inset), (W - inset, H - inset)):
        draw.ellipse((cx - 9, cy - 9, cx + 9, cy + 9), fill=(*GOLD_LIGHT, 255))

    # 4. Title block.
    font, lines = _title_lines(title.strip(), text_w)
    line_h = int(font.size * 1.32)
    tag_font = _font(34, 'SemiBold')
    tag = 'পূজারিঘর ব্লগ'
    tag_w = int(tag_font.getlength(tag)) + 84  # room for a drawn diamond (the font has no ✦)
    block_h = 64 + 36 + line_h * len(lines) + 40
    top = max(pad, (H - 175 - block_h) // 2)

    # Gold gradient tag pill.
    pill = Image.new('RGBA', (tag_w, 64), (0, 0, 0, 0))
    grad = Image.new('RGBA', (tag_w, 64))
    for x in range(tag_w):
        k = x / tag_w
        grad.paste((int(255 - 25 * k), int(205 - 55 * k), int(90 - 50 * k), 255), (x, 0, x + 1, 64))
    mask = Image.new('L', (tag_w, 64), 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, tag_w - 1, 63), radius=32, fill=255)
    pill.paste(grad, (0, 0), mask)
    layer.alpha_composite(pill, (pad, top))
    dx, dc = pad + 30, top + 32
    draw.polygon([(dx, dc - 10), (dx + 10, dc), (dx, dc + 10), (dx - 10, dc)], fill=(110, 30, 0, 255))
    draw.text((pad + 54, top + 32), tag, font=tag_font, fill=(70, 20, 0, 255), anchor='lm')

    # Title with soft shadow.
    y = top + 64 + 36
    shadow = Image.new('RGBA', (W, H), (0, 0, 0, 0))
    sdraw = ImageDraw.Draw(shadow)
    for i, line in enumerate(lines):
        sdraw.text((pad + 3, y + i * line_h + 5), line, font=font, fill=(0, 0, 0, 190))
    layer = Image.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(7)), layer)
    draw = ImageDraw.Draw(layer)
    for i, line in enumerate(lines):
        draw.text((pad, y + i * line_h), line, font=font, fill=(255, 255, 255, 255))

    # Gold divider with a diamond.
    dy = y + line_h * len(lines) + 18
    draw.line((pad, dy, pad + 150, dy), fill=(*GOLD, 255), width=4)
    draw.polygon([(pad + 172, dy - 11), (pad + 183, dy), (pad + 172, dy + 11), (pad + 161, dy)], fill=(*GOLD_LIGHT, 255))
    draw.line((pad + 194, dy, pad + 260, dy), fill=(*GOLD, 160), width=2)

    # 5. Bottom bar: logo card + "online puja items" + gold website.
    logo = _logo()
    bar_h = 112
    by = H - inset - 30 - bar_h
    x = pad
    if logo:
        lh = bar_h - 26
        lw = int(logo.width * lh / logo.height)
        logo = logo.resize((lw, lh), Image.LANCZOS)
        card = (x, by, x + lw + 40, by + bar_h)
        draw.rounded_rectangle(card, radius=22, fill=(255, 250, 240, 248), outline=(*GOLD, 255), width=3)
        layer.alpha_composite(logo, (x + 20, by + 13))
        x = card[2] + 22
    # Divider between logo and text
    draw.line((x, by + 18, x, by + bar_h - 18), fill=(*GOLD, 180), width=2)
    x += 24
    draw.text((x, by + 30), 'অনলাইনে পূজার সামগ্রী', font=_font(30, 'SemiBold'), fill=(255, 240, 220, 235), anchor='lm')
    _globe(draw, x + 17, by + 78, 16, (*GOLD_LIGHT, 255))
    draw.text((x + 46, by + 78), 'www.pujarighar.com', font=_font(40, 'Bold'), fill=(*GOLD_LIGHT, 255), anchor='lm')

    return Image.alpha_composite(img, layer).convert('RGB')


def _encode_cover(img: Image.Image) -> bytes:
    """WebP under 100 KB. Full width is kept down to a decent quality (a
    sharp big image beats a blurry small one); only then is it made smaller."""
    target = COVER_W / COVER_H
    last = b''
    for width, qualities in ((COVER_W, (88, 84, 80, 76, 72, 68, 64, 60, 56, 52)),
                             (1600, (72, 66, 60, 54, 48)),
                             (1280, (66, 58, 50, 42, 34)),
                             (1024, (60, 50, 40, 30)),
                             (800, (50, 40, 30))):
        sized = img if width == img.width else img.resize((width, round(width / target)), Image.LANCZOS)
        for quality in qualities:
            buf = BytesIO()
            sized.save(buf, 'WEBP', quality=quality, method=6)
            last = buf.getvalue()
            if len(last) <= COVER_MAX_BYTES:
                return last
    return last


def _compress_cover(data: bytes, title: str = '') -> bytes:
    """Crop to 1980x960, add our title + logo (when a title is given), WebP under 100 KB."""
    img = _crop_cover(data)
    if title:
        img = _brand_cover(img, _cover_title(title))
    return _encode_cover(img)


def _cover_prompt_for(post: BlogPost) -> str:
    text = re.sub(r'<[^>]+>', ' ', post.body_en or post.body_bn)[:1500]
    data = _json(_gemini(f"""Answer ONLY with JSON {{"cover_prompt": "..."}}: 120-170 English words of art direction for an
animated-film style blog cover for this article from {SHOP}. Title: "{post.title_en or post.title_bn}". Article start: {text}
Write it as labelled parts: SUBJECT (one clear hero subject that fits the topic), SETTING (festive Bangladeshi Hindu setting where
it suits), LIGHTING (warm golden key light, rim light, volumetric glow), CAMERA (eye level or slight low angle, 35mm, shallow depth
of field), COLOUR PALETTE (3-4 named colours), MOOD, SMALL DETAILS (3-5 specific props). The hero subject in the RIGHT THIRD of a
wide 16:9 frame; the LEFT half soft blurred background only (our title goes there). No text, letters, logos or watermarks.""",
        as_json=True, temperature=0.7))
    return str(data.get('cover_prompt', ''))


# Owner's choice: animated-film art, not photographs. Said first and twice,
# because the image model otherwise drifts to photo-real renders.
_COVER_STYLE = ('STYLE: stylised 3D animated cartoon, like a frame from a modern animated feature film. '
                'Rounded, simplified cartoon shapes and proportions, big expressive eyes on any characters, smooth clean '
                'shading, slightly exaggerated playful forms, vibrant saturated festive colours (saffron, marigold, deep red, gold), '
                'glowing diya flames, magical soft light and bokeh, rich detailed animated environment. '
                'NOT photorealistic, NOT a photograph, NOT a realistic statue or real flowers. '
                'Any deity appears respectfully with correct traditional iconography, as a cute animated character or softly in the background; '
                'puja items, flowers, lamps and devotees are the focus.')
_COVER_LAYOUT = ('COMPOSITION: wide 16:9. The main subject sits in the RIGHT THIRD of the frame. '
                 'The left 55% is only soft, blurred, empty background (a title will be printed there) — nothing important on the left. ')
_COVER_QUALITY = ('QUALITY: masterpiece, ultra-detailed, crisp sharp focus on the hero subject, cinematic lighting with rim light '
                  'and soft volumetric glow, global illumination, subtle depth of field, clean polished render, high resolution. '
                  'AVOID: blurry, low resolution, noise, grain, jpeg artefacts, deformed hands or faces, extra fingers or limbs, '
                  'melted or distorted objects, cluttered composition, flat dull lighting, washed-out colours. ')
_COVER_RULES = ('The top and bottom edges will be cropped, so keep the subject away from them. '
                'Absolutely no text, letters, numbers, logos or watermarks.')


def _cover_title(title: str) -> str:
    """Drop the "| পূজারিঘর" SEO suffix — the logo already says it on the cover."""
    return re.sub(r'\s*[|\-–—]\s*(পূজারিঘর|Pujari ?Ghar|PujariGhar)\s*$', '', title.strip(), flags=re.I) or title


_COVER_CANDIDATES = 2  # drawn side by side; Gemini keeps the best one


def _draw_candidates(key: str, prompt: str, photo: str | None) -> list[bytes]:
    """Draw a few versions at once; keep whichever succeed."""
    from api.services import social_image_service as sis

    def one(_):
        try:
            return sis.draw(key, prompt, '2K', '16:9', photo)
        except sis.ImageError as e:
            return e
        except Exception as e:  # noqa: BLE001 — network etc.
            logger.warning(f'Blog cover candidate failed: {e}')
            return e

    with ThreadPoolExecutor(_COVER_CANDIDATES) as pool:
        results = list(pool.map(one, range(_COVER_CANDIDATES)))
    images = [r for r in results if isinstance(r, bytes)]
    if not images:
        first = results[0]
        raise BlogAiError(str(first) if isinstance(first, sis.ImageError) else 'কভার ছবি তৈরি করা যায়নি — একটু পরে আবার চেষ্টা করুন')
    return images


def _pick_best(images: list[bytes], topic: str) -> int:
    """Gemini looks at the candidates and picks the best cover (its index). Any trouble -> the first one."""
    if len(images) < 2:
        return 0
    s = SiteSetting.get()
    if not s.gemini_api_key:
        return 0
    try:
        from google import genai
        from google.genai import types

        parts = []
        for n, data in enumerate(images, 1):
            img = Image.open(BytesIO(data)).convert('RGB')
            img.thumbnail((1024, 1024))
            buf = BytesIO()
            img.save(buf, 'JPEG', quality=85)
            parts += [f'Image {n}:', types.Part.from_bytes(data=buf.getvalue(), mime_type='image/jpeg')]
        parts.append(f"""These are candidate blog cover images about "{topic}". A title will be printed over the LEFT half.
Score each from 0 to 10 on: animated-film look (not photo-real), sharpness and detail, no deformed faces/hands/objects,
no stray text or letters, LEFT half calm and empty enough for a title, overall beauty and fit to the topic.
Answer ONLY with JSON {{"best": <image number>, "why": "short reason"}}.""")
        client = genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(timeout=60_000))
        answer = client.models.generate_content(
            model=s.gemini_model or 'gemini-3.1-flash-lite', contents=parts,
            config=types.GenerateContentConfig(temperature=0.2, response_mime_type='application/json'),
        )
        best = int(_json(answer.text or '').get('best', 1))
        if 1 <= best <= len(images):
            return best - 1
    except Exception as e:  # noqa: BLE001 — judging is a bonus, never a failure
        logger.warning(f'Blog cover judging failed: {e}')
    return 0


def _make_cover(prompt: str, title: str, product=None) -> list[bytes]:
    """Every candidate as a finished cover, the one Gemini liked best first."""
    from api.services import social_image_service as sis

    key = SiteSetting.get().agnes_api_key
    if not key:
        raise BlogAiError('Agnes API কী সেট করা নেই — কভার ছবি তৈরি হয়নি')
    photo = product.images.order_by('order').first() if product else None
    cut, keep = None, ''
    if photo and photo.image:
        # The real product, cut out and placed into a new festive scene (same
        # two-step method as Social Post -> AI Media), in the right third.
        try:
            cut = sis.cut_out(key, sis.input_photo(photo))
        except sis.ImageError as e:
            raise BlogAiError(str(e))
        keep = ('The product is the item in the given cut-out photo: keep its exact design, colours, material and '
                'pieces so it stays clearly recognisable, resting on a surface with soft contact shadows; render the whole '
                'scene around it in the animated-film style, lit by the new scene. '
                'Place it large in the right third of the frame. ')
    full = f'{_COVER_STYLE}\n\n{prompt}\n\n{keep}{_COVER_LAYOUT}{_COVER_QUALITY}{_COVER_STYLE} {_COVER_RULES}'
    _note(f'{_COVER_CANDIDATES}টি কভার আঁকা হচ্ছে...')
    images = _draw_candidates(key, full, cut)
    _note('সেরা কভারটি বেছে নেওয়া হচ্ছে...' if len(images) > 1 else '')
    best = _pick_best(images, title)
    images.insert(0, images.pop(best))
    _note('')
    return [_compress_cover(raw, title) for raw in images]


def _save_cover(job: BlogAiJob, post: BlogPost, prompt: str) -> None:
    try:
        covers = _make_cover(prompt, post.title_bn or post.title_en, job.product)
    except BlogAiError as e:
        job.cover_error = str(e)[:300]
        return
    except Exception as e:  # noqa: BLE001 — network etc.; the post still counts
        logger.warning(f'Blog cover for {post.pk} failed: {e}')
        job.cover_error = 'কভার ছবি তৈরি করা যায়নি — পরে "AI কভার" দিয়ে আবার চেষ্টা করুন'
        return
    # Every version is kept so the admin can switch; the best goes on the post.
    job.cover_options = [
        default_storage.save(f'blog/ai-covers/{job.pk}-{n}.webp', ContentFile(data))
        for n, data in enumerate(covers, 1)
    ]
    use_cover(job, 0)


def use_cover(job: BlogAiJob, index: int) -> None:
    """Puts cover option `index` of this run on the post (a copy, so the
    options stay as they are)."""
    post = job.post
    if not post or not (0 <= index < len(job.cover_options)):
        raise BlogAiError('এই কভারটি পাওয়া যায়নি')
    with default_storage.open(job.cover_options[index], 'rb') as f:
        data = f.read()
    if post.cover_image:
        post.cover_image.delete(save=False)
    post.cover_image.save(f'ai-{uuid4().hex[:12]}.webp', ContentFile(data), save=False)
    post.save(update_fields=['cover_image', 'updated_at'])
    job.cover_choice = index
    job.cover_size_kb = round(len(data) / 1024)
    BlogAiJob.objects.filter(pk=job.pk).update(
        cover_options=job.cover_options, cover_choice=index, cover_size_kb=job.cover_size_kb,
    )


def drop_cover_options(job: BlogAiJob) -> None:
    for path in job.cover_options or []:
        try:
            default_storage.delete(path)
        except Exception:  # noqa: BLE001 — a missing file is fine
            pass


# ── Runner ────────────────────────────────────────────────────────────────────

def _set_step(job: BlogAiJob, step: str) -> None:
    job.step = step
    BlogAiJob.objects.filter(pk=job.pk).update(step=step, detail='', updated_at=timezone.now())


def _run_post(job: BlogAiJob) -> None:
    _set_step(job, 'KEYWORDS')
    kw = _keywords(job)
    job.keywords = kw
    BlogAiJob.objects.filter(pk=job.pk).update(keywords=kw)
    products = _products(job.topic, kw['keywords_bn'] + kw['keywords_en'], job.product)
    posts = _related_posts(job.topic, kw['keywords_bn'] + kw['keywords_en'])

    _set_step(job, 'DRAFT')
    draft = _draft(job, kw, products, posts)

    _set_step(job, 'REVIEW')
    fixes = _review(job, kw, draft, products)
    job.review_notes = fixes

    _set_step(job, 'FINAL')
    bn = _final(job, kw, draft, fixes, products, posts) or draft

    _set_step(job, 'ENGLISH')
    en = _english(job, kw, bn, products, posts)

    _set_step(job, 'SEO')
    meta = _seo_and_geo(job, kw, bn, en)

    _set_step(job, 'SAVING')
    post = BlogPost.objects.create(
        title_bn=str(meta.get('title_bn') or job.topic)[:300],
        title_en=str(meta.get('title_en') or kw['focus_keyword_en'] or job.topic)[:300],
        seo_title_bn=str(meta.get('seo_title_bn', ''))[:70],
        seo_title_en=str(meta.get('seo_title_en', ''))[:70],
        meta_description_bn=str(meta.get('meta_description_bn', ''))[:170],
        meta_description_en=str(meta.get('meta_description_en', ''))[:170],
        focus_keyword=kw['focus_keyword_bn'][:150],
        body_bn=bn, body_en=en,
        is_active=False,  # never auto-published
        created_by=job.created_by,
    )
    job.post = post
    job.geo_score = meta.get('geo_score')
    job.geo_breakdown = meta.get('geo', [])
    job.word_count_bn, job.word_count_en = _words(bn), _words(en)
    BlogAiJob.objects.filter(pk=job.pk).update(post=post)

    _set_step(job, 'COVER')
    _save_cover(job, post, str(meta.get('cover_prompt') or job.topic))


def _run_cover(job: BlogAiJob) -> None:
    post = job.post
    if not post:
        raise BlogAiError('পোস্টটি আর নেই')
    _set_step(job, 'COVER')
    prompt = job.notes.strip() or _cover_prompt_for(post)
    _save_cover(job, post, prompt)
    if job.cover_error:
        raise BlogAiError(job.cover_error)


def run(pk) -> None:
    job = BlogAiJob.objects.select_related('post', 'created_by', 'product', 'product__category').filter(pk=pk).first()
    if not job:
        return
    error = ''
    _ctx.job_id = job.pk
    try:
        (_run_cover if job.kind == BlogAiJob.KIND_COVER else _run_post)(job)
    except BlogAiError as e:
        error = str(e)
    except Exception as e:  # noqa: BLE001
        logger.error(f'Blog AI job {pk} failed: {e}', exc_info=True)
        error = 'লেখা তৈরি করা যায়নি — আবার চেষ্টা করুন'
    BlogAiJob.objects.filter(pk=pk).update(
        status=BlogAiJob.STATUS_FAILED if error else BlogAiJob.STATUS_DONE,
        error=error, step='' if not error else job.step, detail='',
        review_notes=job.review_notes, geo_score=job.geo_score, geo_breakdown=job.geo_breakdown,
        word_count_bn=job.word_count_bn, word_count_en=job.word_count_en,
        cover_error=job.cover_error, cover_size_kb=job.cover_size_kb, post=job.post,
        updated_at=timezone.now(),
    )


def start(job: BlogAiJob) -> None:
    def _run():
        close_old_connections()
        try:
            run(job.pk)
        finally:
            connection.close()
    threading.Thread(target=_run, name='blog-ai', daemon=True).start()


def fail_stuck() -> None:
    """A job interrupted by a server restart (deploy) would otherwise spin forever."""
    BlogAiJob.objects.filter(
        status=BlogAiJob.STATUS_RUNNING, updated_at__lt=timezone.now() - STUCK_AFTER,
    ).update(status=BlogAiJob.STATUS_FAILED, error='মাঝপথে থেমে গেছে (সার্ভার রিস্টার্ট) — আবার চেষ্টা করুন')


def used_today() -> int:
    return BlogAiJob.objects.filter(kind=BlogAiJob.KIND_POST, created_at__date=timezone.localdate()).count()
