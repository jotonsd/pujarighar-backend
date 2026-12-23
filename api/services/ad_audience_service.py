"""Meta custom audiences made from the admin (Ads Center → অডিয়েন্স):

* Website: everyone / product viewers / added to cart but didn't buy /
  started checkout but didn't buy / buyers — from our Pixel (up to 180 days).
* Facebook Page or Instagram: engaged, or sent a message (up to 365 days).
* Lookalike: people in Bangladesh similar to one of the above (1–10%).

Only rules are sent — Meta builds the lists from its own Pixel/Page data;
no customer names, phones or emails leave our server.
Meta asks the ad account to accept its Custom Audience terms once; that error
is shown with the link to accept them.
"""
import json
import logging
import re

from api.models import SiteSetting
from api.services import social_ads_service as ads
from api.services.social_post_service import MetaError, _instagram_account_id

logger = logging.getLogger(__name__)

DAY = 86400

# kind: (source, include event, exclude event, max days)
KINDS = {
    'WEB_ALL':       ('pixel', None, None, 180),
    'WEB_VIEWED':    ('pixel', 'ViewContent', None, 180),
    'WEB_CART':      ('pixel', 'AddToCart', 'Purchase', 180),
    'WEB_CHECKOUT':  ('pixel', 'InitiateCheckout', 'Purchase', 180),
    'WEB_BUYERS':    ('pixel', 'Purchase', None, 180),
    'PAGE_ENGAGED':  ('page', 'page_engaged', None, 365),
    'PAGE_MESSAGED': ('page', 'page_messaged', None, 365),
    'IG_ENGAGED':    ('ig_business', 'ig_business_profile_engaged', None, 365),
    'IG_MESSAGED':   ('ig_business', 'ig_user_messaged_business', None, 365),
}


def _terms_hint(e: MetaError, account: str) -> MetaError:
    msg = str(e)
    # Only Meta's real "accept the terms" refusal — not any message that
    # happens to contain those letters (e.g. a rule error).
    if re.search(r'terms of service|\btos\b|terms not accepted|accept the .{0,40}terms', msg, re.I):
        return MetaError(f'{msg} — Accept Meta\'s Custom Audience terms once at '
                         f'https://business.facebook.com/ads/manage/customaudiences/tos/?act={account.removeprefix("act_")} '
                         f'then try again.')
    return e


def _rule(source_type: str, source_id: str, event: str | None, seconds: int) -> dict:
    if source_type == 'pixel' and event is None:
        flt = {'field': 'url', 'operator': 'i_contains', 'value': ''}  # every page view
    else:
        flt = {'field': 'event', 'operator': 'eq', 'value': event}
    return {'event_sources': [{'id': source_id, 'type': source_type}], 'retention_seconds': seconds,
            'filter': {'operator': 'and', 'filters': [flt]}}


def create(kind: str, days: int, name: str) -> dict:
    if kind not in KINDS:
        raise MetaError('Unknown audience type.')
    source, include, exclude, max_days = KINDS[kind]
    days = max(1, min(int(days), max_days))
    account, token, page_id = ads._ads_credentials()
    s = SiteSetting.get()
    if source == 'pixel':
        if not s.meta_pixel_id:
            raise MetaError('Save the Pixel ID in Settings first.')
        source_id = s.meta_pixel_id
    elif source == 'page':
        source_id = page_id
    else:
        source_id = _instagram_account_id(page_id, s.facebook_page_access_token)
    rule = {'inclusions': {'operator': 'or', 'rules': [_rule(source, source_id, include, days * DAY)]}}
    if exclude:
        rule['exclusions'] = {'operator': 'or', 'rules': [_rule(source, source_id, exclude, days * DAY)]}
    data = {'name': name[:100], 'rule': json.dumps(rule), 'description': f'pujarighar:{kind}:{days}'}
    if source == 'pixel':
        data['prefill'] = 'true'  # include people from before the audience was made
    try:
        return ads._post(f'{account}/customaudiences', token, data)
    except MetaError as e:
        raise _terms_hint(e, account) from e


def create_lookalike(origin_id: str, percent: int, name: str) -> dict:
    account, token, _ = ads._ads_credentials()
    percent = max(1, min(int(percent), 10))
    try:
        return ads._post(f'{account}/customaudiences', token, {
            'name': name[:100], 'subtype': 'LOOKALIKE', 'origin_audience_id': origin_id,
            'lookalike_spec': json.dumps({'ratio': percent / 100, 'country': 'BD'}),
            'description': f'pujarighar:LOOKALIKE:{percent}',
        })
    except MetaError as e:
        raise _terms_hint(e, account) from e


def list_all() -> list[dict]:
    account, token, _ = ads._ads_credentials()
    try:
        rows = ads._get(f'{account}/customaudiences', token, limit=100, fields=(
            'id,name,subtype,description,approximate_count_lower_bound,approximate_count_upper_bound,'
            'delivery_status,operation_status,time_created')).get('data') or []
    except MetaError as e:
        raise _terms_hint(e, account) from e
    out = []
    for r in rows:
        desc = r.get('description') or ''
        kind = desc.split(':')[1] if desc.startswith('pujarighar:') and desc.count(':') >= 2 else ''
        lo, hi = r.get('approximate_count_lower_bound'), r.get('approximate_count_upper_bound')
        out.append({
            'id': r.get('id'), 'name': r.get('name') or '', 'subtype': r.get('subtype') or '', 'kind': kind,
            'size_lower': lo if isinstance(lo, int) and lo >= 0 else None,
            'size_upper': hi if isinstance(hi, int) and hi >= 0 else None,
            'delivery': (r.get('delivery_status') or {}).get('description') or '',
            'ready': (r.get('delivery_status') or {}).get('code') == 200,
            'operation': (r.get('operation_status') or {}).get('description') or '',
            'created': r.get('time_created'),
        })
    return out


def delete(audience_id: str) -> None:
    account, token, _ = ads._ads_credentials()
    info = ads._get(audience_id, token, fields='account_id')
    if str(info.get('account_id') or '') != account.removeprefix('act_'):
        raise MetaError('This audience belongs to a different ad account.')
    ads._delete(audience_id, token)
