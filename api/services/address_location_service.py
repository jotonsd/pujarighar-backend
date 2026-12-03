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
    model = s.gemini_model or 'gemini-3.6-flash'
    response = client.models.generate_content(
        model=model,
        contents=[types.Content(role='user', parts=[types.Part(text=(
            'This is a Bangladesh shipping address, written in Bengali or '
            'English, typed free-hand by a customer — house/road/area details '
            'in no particular order, inconsistent capitalization. Do two things:\n'
            '1. Extract the district (zilla), thana/upazila, and postal (zip) code.\n'
            '2. Rewrite the SAME address (same language as the input, same '
            'details — do not invent or drop anything) in a clean, standard '
            'delivery-label order: house/road/flat first, then area/village, '
            'then thana/upazila, then district last — comma-separated, with '
            'proper Title Case / সঠিক বাংলা capitalisation (e.g. "Durga Palace, '
            'Ranirdigir Purbo Para, Kandirpar, Cumilla" not "durga palace, '
            'ranirdigir purbo par, kandirpar,cumilla"). Keep the district/thana '
            'off this rewritten line only if the input never mentioned the '
            'area/village either — never pad it with things not in the input.\n\n'
            'Reply with ONLY compact JSON: {"district": "...", "thana": "...", '
            '"post_code": "...", "formatted_address": "..."} — use the standard '
            'English spelling for district/thana (e.g. "Dhaka", "Mirpur"), and '
            'the standard 4-digit Bangladesh postal code for that thana if the '
            'address itself does not state one explicitly. If any field truly '
            'cannot be determined, use an empty string for it.\n\n'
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
