import logging
import re

from django.core.cache import cache
from google import genai
from google.genai import types

from api.models import SiteSetting

logger = logging.getLogger(__name__)

# Manual trigger only (admin "Check now" button, like PageSpeed's Refresh) —
# a day-long cache since brand visibility in an AI's answer doesn't shift
# minute to minute, and this spends real Gemini quota per check.
_CACHE_TTL = 86400
_CACHE_KEY = 'ai_citation_check:v1'

# Fixed, realistic prompts a Bangladeshi shopper might actually type into an
# AI assistant while shopping for puja items — not "best Bangladeshi
# e-commerce sites" in general, which would never plausibly cite a single
# niche store regardless of how well it ranks.
PROMPTS = [
    {'key': 'buy_puja_items_bd', 'text': 'Where can I buy puja (Hindu worship) items online in Bangladesh?'},
    {'key': 'best_religious_shop_bd', 'text': 'What is a good online shop for Hindu religious products and murti/idols in Bangladesh?'},
    {'key': 'puja_samagri_bn', 'text': 'পূজার সামগ্রী অনলাইনে কোথায় পাওয়া যায়?'},
    {'key': 'incense_bd', 'text': 'Recommend an online store in Bangladesh to buy incense sticks (dhupkathi) and puja accessories.'},
]

BRAND_PATTERN = re.compile(r'pujari\s*ghar|pujarighar\.com', re.IGNORECASE)


def is_configured() -> bool:
    return bool(SiteSetting.get().gemini_api_key)


def _ask(client, model: str, prompt_text: str) -> str:
    response = client.models.generate_content(
        model=model,
        contents=[types.Content(role='user', parts=[types.Part(text=prompt_text)])],
    )
    return (response.text or '').strip()


def run_citation_check(force: bool = False) -> dict:
    """Asks Gemini a handful of realistic shopping prompts and checks whether
    PujariGhar gets mentioned in the answer — a cheap, no-new-dependency proxy
    for "does this AI even know this site exists," which classic Search
    Console/GA4 data can't answer at all."""
    if not force:
        cached = cache.get(_CACHE_KEY)
        if cached is not None:
            return cached

    s = SiteSetting.get()
    if not s.gemini_api_key:
        raise RuntimeError('Gemini API key is not configured')

    # A bounded timeout so one overloaded ("high demand") Gemini attempt
    # fails fast instead of hanging for ~30s — this runs the prompt list
    # sequentially, so an unbounded per-call wait multiplies badly.
    client = genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(timeout=15000))
    model = s.gemini_model or 'gemini-3.1-flash-lite'

    results = []
    for p in PROMPTS:
        try:
            text = _ask(client, model, p['text'])
            cited = bool(BRAND_PATTERN.search(text))
        except Exception as e:
            logger.warning(f'AI citation check failed for prompt {p["key"]}: {e}')
            text = ''
            cited = False
        results.append({
            'key': p['key'],
            'prompt': p['text'],
            'cited': cited,
            'response_excerpt': text[:400],
        })

    from django.utils import timezone

    cited_count = sum(1 for r in results if r['cited'])
    data = {
        'checked_at': timezone.now().isoformat(),
        'cited_count': cited_count,
        'total_prompts': len(results),
        'citation_rate': round(cited_count / len(results) * 100, 1) if results else 0.0,
        'results': results,
    }
    cache.set(_CACHE_KEY, data, _CACHE_TTL)
    return data
