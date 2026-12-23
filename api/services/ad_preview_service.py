"""Ad previews drawn by Meta itself (act/generatepreviews): nothing is
created or published and nothing is spent. Meta returns an <iframe> to a
facebook.com preview page; only its src is passed on, and only if it
really points at facebook.com."""
import html
import json
import re

from api.models import SiteSetting
from api.services import social_ads_service as ads
from api.services.social_post_service import MetaError, _instagram_account_id

FORMATS = {
    'FB_MOBILE': 'MOBILE_FEED_STANDARD',
    'FB_DESKTOP': 'DESKTOP_FEED_STANDARD',
    'IG_FEED': 'INSTAGRAM_STANDARD',
    'IG_STORY': 'INSTAGRAM_STORY',
}
_SRC = re.compile(r'src="([^"]+)"')
_ALLOWED = re.compile(r'^https://(www|business)\.facebook\.com/')


def _ig_id(page_id: str) -> str:
    return _instagram_account_id(page_id, SiteSetting.get().facebook_page_access_token)


def post_creative(platform: str, media_id: str, fmt: str) -> dict:
    _, _, page_id = ads._ads_credentials()
    if platform == 'facebook':
        creative = {'object_story_id': media_id}
    else:
        creative = {'object_id': page_id, 'source_instagram_media_id': media_id}
    if fmt.startswith('IG') or platform == 'instagram':
        creative['instagram_user_id'] = _ig_id(page_id)
    return creative


def render(creative: dict, fmt: str) -> str:
    """The preview iframe's URL."""
    if fmt not in FORMATS:
        raise MetaError('Unknown preview format.')
    account, token, _ = ads._ads_credentials()
    creative = {k: v for k, v in creative.items() if k not in ('name', 'url_tags')}
    rows = ads._get(f'{account}/generatepreviews', token, ad_format=FORMATS[fmt],
                    creative=json.dumps(creative)).get('data') or []
    body = (rows[0].get('body') if rows else '') or ''
    m = _SRC.search(body)
    src = html.unescape(m.group(1)) if m else ''
    if not _ALLOWED.match(src):
        raise MetaError('Meta did not return a preview.')
    return src
