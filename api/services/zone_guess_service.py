"""AI backup for checkout's inside/outside Dhaka pick.

The storefront first decides from the district / area names itself (free,
instant — frontend utils/deliveryZone.ts). Only an address it can't place
comes here: Gemini (→ Agnes fallback) names the district once. Answers are
cached per address, and the whole site is capped per day so a public
endpoint can't run up the AI bill.
"""
import hashlib
import json
import logging
import re

from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger(__name__)

DAILY_CAP = 500
_CACHE_TTL = 30 * 24 * 3600


def _norm(s: str) -> str:
    return re.sub(r'\s+', ' ', (s or '').strip().lower())[:300]


def guess(address: str, district: str = '', thana: str = '') -> str | None:
    """'inside' / 'outside' Dhaka district, or None if unsure / unavailable."""
    text = ', '.join(p for p in (_norm(address), _norm(thana), _norm(district)) if p)
    if len(text) < 6:
        return None
    key = 'zone_guess:' + hashlib.sha1(text.encode()).hexdigest()
    hit = cache.get(key)
    if hit is not None:
        return hit or None
    day_key = f'zone_guess_count:{timezone.localdate():%Y%m%d}'
    cache.add(day_key, 0, 26 * 3600)
    try:
        used = cache.incr(day_key)
    except ValueError:
        used = 1
    if used > DAILY_CAP:
        return None

    from api.services.blog_ai_service import _gemini
    prompt = (
        'A customer in Bangladesh typed this delivery address (Bangla or English, may be informal):\n'
        f'"{text}"\n\n'
        'Which of Bangladesh\'s 64 districts is it in? Reply as JSON: '
        '{"district": "<English district name or empty>", "confident": true|false}. '
        'Only set confident true if the address clearly points to one district. Do not guess from a road or shop name alone.'
    )
    try:
        raw = _gemini(prompt, as_json=True, temperature=0)
        data = json.loads(raw[raw.find('{'): raw.rfind('}') + 1])
    except Exception as e:  # noqa: BLE001 — checkout must never break on this
        logger.warning(f'Zone guess failed: {e}')
        return None
    district_name = str(data.get('district') or '').strip().lower()
    zone = None
    if data.get('confident') is True and district_name:
        zone = 'inside' if district_name == 'dhaka' else 'outside'
    cache.set(key, zone or '', _CACHE_TTL)
    return zone
