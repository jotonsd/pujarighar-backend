import json
import logging

from google import genai
from google.genai import types

from api.models import SiteSetting

logger = logging.getLogger(__name__)


def detect_district_thana(address: str) -> dict:
    """Asks Gemini to pull the Bangladesh district (zilla), thana/upazila,
    and postal code out of a free-typed shipping address — backs the admin
    shipping form's refresh button next to District/Thana/Post Code, since
    a customer's written address (especially from the app/website, never
    structured) often buries these in the middle of a sentence rather than
    as clean fields. Reuses the same genai.Client(api_key=...) call shape
    as support_chat_service.describe_image_for_search."""
    s = SiteSetting.get()
    if not s.gemini_api_key:
        raise RuntimeError('Gemini API key is not configured')

    # A bounded timeout so one overloaded ("high demand") Gemini attempt
    # fails fast (surfacing "detection failed") instead of leaving the admin
    # staring at a spinner for ~30s.
    client = genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(timeout=15000))
    model = s.gemini_model or 'gemini-3.1-flash-lite'

    # Deciding the output script ourselves (rather than leaving it to a
    # "same language as the input" instruction) because Gemini kept drifting
    # to English even for a Bengali input — almost certainly because the
    # prompt's own worked example was English-only, which out-competed the
    # plain-text instruction. Checking for Bengali Unicode block characters
    # (U+0980–U+09FF) and then giving a same-script example removes that
    # ambiguity entirely.
    is_bn_input = any('ঀ' <= ch <= '৿' for ch in address)
    if is_bn_input:
        # District/Thana/Post Code are plain text fields, not looked up
        # against an id/list anywhere downstream (couriers just splice them
        # into a free-text delivery address; the one place that pattern-
        # matches on district — inside/outside-Dhaka delivery pricing —
        # already checks for both "dhaka" and "ঢাকা"), so there's no
        # correctness reason to force these to English when the admin's
        # whole address is in Bengali.
        language_instruction = (
            'The input address is written in BENGALI. Your "formatted_address" '
            'reply MUST be entirely in Bengali script too — do NOT translate or '
            'transliterate it into English. Example of the expected style: '
            '"দুর্গা প্যালেস (মুন্সিপাড়া ঈদগাহ্‌ মাঠ সংলগ্ন), বাসা নং ১৩, রোড নং ৩, '
            'মুন্সিপাড়া, রংপুর সদর, রংপুর". Likewise, "district", "thana", and '
            '"post_code" in the JSON must ALSO be in Bengali (e.g. "ঢাকা" not '
            '"Dhaka", "মিরপুর" not "Mirpur", "১২১৬" not "1216") — the standard '
            'Bengali names/digits for Bangladesh districts, upazilas/thanas, '
            'and postal codes, not a transliteration of the English spelling.'
        )
    else:
        language_instruction = (
            'The input address is written in ENGLISH. Your "formatted_address" '
            'reply MUST stay in English — do NOT translate it into Bengali. '
            'Example of the expected style: "Durga Palace, Ranirdigir Purbo '
            'Para, Kandirpar, Cumilla". Likewise, keep "district", "thana", and '
            '"post_code" in English/standard digits too (e.g. "Dhaka", '
            '"Mirpur", "1216").'
        )

    response = client.models.generate_content(
        model=model,
        contents=[types.Content(role='user', parts=[types.Part(text=(
            'This is a Bangladesh shipping address, typed free-hand by a '
            'customer — house/road/area details in no particular order, '
            'inconsistent capitalization. Do two things:\n'
            '1. Extract the district (zilla), thana/upazila, and postal (zip) code.\n'
            '2. Rewrite the SAME address (same details — do not invent or drop '
            'anything, do not translate it into a different language) in a '
            'clean, standard delivery-label order: house/road/flat first, then '
            'area/village, then thana/upazila, then district last — '
            'comma-separated, with proper capitalisation. Keep the district/thana '
            'off this rewritten line only if the input never mentioned the '
            'area/village either — never pad it with things not in the input.\n\n'
            f'{language_instruction}\n\n'
            'Reply with ONLY compact JSON: {"district": "...", "thana": "...", '
            '"post_code": "...", "formatted_address": "..."}. Use the standard '
            'postal code for that thana if the address itself does not state '
            'one explicitly. If any field truly cannot be determined, use an '
            'empty string for it.\n\n'
            f'Address: {address[:500]}'
        ))])],
        config=types.GenerateContentConfig(response_mime_type='application/json'),
    )
    try:
        data = json.loads(response.text or '{}')
    except ValueError:
        logger.error(f'detect_district_thana: non-JSON Gemini response: {response.text!r}')
        return {'district': '', 'thana': '', 'post_code': '', 'formatted_address': ''}
    return {
        'district':          (data.get('district') or '').strip(),
        'thana':             (data.get('thana') or '').strip(),
        'post_code':         (data.get('post_code') or '').strip(),
        'formatted_address': (data.get('formatted_address') or '').strip(),
    }
