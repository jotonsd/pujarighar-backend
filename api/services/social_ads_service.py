"""Ads Center: boosting posts and reading ads with Meta's Marketing API.

Nothing about ads is stored in our database. Every list, status and number
is read live from the ad account, so ads created anywhere (the Boost button
in the Facebook/Instagram app, Ads Manager, or this admin) show up the same.

A boost = one campaign → one ad set → one ad whose creative is the existing
post (Facebook: object_story_id; Instagram: source_instagram_media_id), the
same thing the Boost button creates.

Credentials (Settings → Facebook & Instagram → Ads): the ad account id and a
System User token with ads_management + ads_read, with the ad account, the
Page and the Instagram account assigned to that system user.

Money sent to Meta is in the account currency's minor unit (poisha / cents).
Meta's own numbers lag by roughly 15-30 minutes.
"""
import json
import logging
import re
from datetime import datetime, timedelta
from decimal import Decimal

import requests
from django.core.cache import cache
from django.utils import timezone

from api.models import SiteSetting
from api.services.social_post_service import MetaError, _BASE, _check, _instagram_account_id

logger = logging.getLogger(__name__)

_TIMEOUT = 60
# Currencies with no minor unit (Meta's "offset" of 1 rather than 100).
_ZERO_DECIMAL = {'JPY', 'KRW', 'VND', 'CLP', 'COP', 'CRC', 'HUF', 'ISK', 'IDR', 'PYG', 'TWD'}

GOALS = {
    # goal: (objective, optimization_goal)
    'MESSAGES':   ('OUTCOME_ENGAGEMENT', 'CONVERSATIONS'),
    'ENGAGEMENT': ('OUTCOME_ENGAGEMENT', 'POST_ENGAGEMENT'),
    'TRAFFIC':    ('OUTCOME_TRAFFIC',    'LINK_CLICKS'),
    'REACH':      ('OUTCOME_AWARENESS',  'REACH'),
}
# AUTO = Meta's "Automatic": each person gets the app they're most likely to reply in.
DESTINATIONS = {
    'AUTO':             'MESSAGING_INSTAGRAM_DIRECT_MESSENGER_WHATSAPP',
    'MESSENGER':        'MESSENGER',
    'WHATSAPP':         'WHATSAPP',
    'INSTAGRAM_DIRECT': 'INSTAGRAM_DIRECT',
    # Any two apps (picking all three is the same as AUTO).
    'MESSENGER_WHATSAPP':         'MESSAGING_MESSENGER_WHATSAPP',
    'INSTAGRAM_DIRECT_MESSENGER': 'MESSAGING_INSTAGRAM_DIRECT_MESSENGER',
    'INSTAGRAM_DIRECT_WHATSAPP':  'MESSAGING_INSTAGRAM_DIRECT_WHATSAPP',
}

# What counts as a "result" for an ad set's optimisation goal (as Ads Manager shows it).
_RESULT_ACTION = {
    'CONVERSATIONS':       'onsite_conversion.messaging_conversation_started_7d',
    'POST_ENGAGEMENT':     'post_engagement',
    'LINK_CLICKS':         'link_click',
    'LANDING_PAGE_VIEWS':  'landing_page_view',
    'THRUPLAY':            'video_view',
    'PAGE_LIKES':          'like',
    'LEAD_GENERATION':     'lead',
    'OFFSITE_CONVERSIONS': 'offsite_conversion',
}

# effective_status values to ask for (Meta leaves out ARCHIVED unless asked).
_STATUS_FILTERS = {
    'all':      ['ACTIVE', 'PAUSED', 'CAMPAIGN_PAUSED', 'ADSET_PAUSED', 'PENDING_REVIEW', 'IN_PROCESS',
                 'PREAPPROVED', 'DISAPPROVED', 'WITH_ISSUES', 'PENDING_BILLING_INFO', 'ARCHIVED'],
    'active':   ['ACTIVE', 'PENDING_REVIEW', 'IN_PROCESS', 'PREAPPROVED'],
    'paused':   ['PAUSED', 'CAMPAIGN_PAUSED', 'ADSET_PAUSED'],
    'issues':   ['DISAPPROVED', 'WITH_ISSUES', 'PENDING_BILLING_INFO'],
    'archived': ['ARCHIVED'],
}

# Also the template to paste in Ads Manager → URL parameters for ads made there.
AD_URL_TAGS = 'utm_source=facebook&utm_medium=paid&utm_campaign={{campaign.id}}&utm_content={{ad.id}}'

_AD_FIELDS = ','.join([
    'id', 'name', 'effective_status', 'configured_status', 'created_time', 'ad_review_feedback',
    'campaign{id,name,objective,status,effective_status,daily_budget,lifetime_budget,start_time,stop_time}',
    'adset{id,daily_budget,lifetime_budget,budget_remaining,start_time,end_time,optimization_goal,destination_type,targeting,adset_schedule}',
    'creative{id,effective_object_story_id,effective_instagram_media_id,thumbnail_url,image_url,body,title,instagram_permalink_url}',
    'insights.date_preset(maximum){spend,reach,impressions,frequency,clicks,inline_link_clicks,ctr,cpm,actions}',
])


# ── Credentials / HTTP ──────────────────────────────────────────────────────────

def _ads_credentials() -> tuple[str, str, str]:
    s = SiteSetting.get()
    if not s.meta_ad_account_id or not s.meta_ads_access_token:
        raise MetaError('Ad Account ID and Ads token are not set in Settings → Facebook & Instagram.')
    if not s.facebook_page_id:
        raise MetaError('Facebook Page ID is not set in Settings → Facebook & Instagram.')
    account = s.meta_ad_account_id.strip()
    if not account.startswith('act_'):
        account = f'act_{account}'
    return account, s.meta_ads_access_token, s.facebook_page_id


def _get(path: str, token: str, **params) -> dict:
    return _check(requests.get(f'{_BASE}/{path}', params={**params, 'access_token': token}, timeout=_TIMEOUT))


def _post(path: str, token: str, data: dict) -> dict:
    payload = {k: (json.dumps(v) if isinstance(v, (dict, list)) else v) for k, v in data.items()}
    return _check(requests.post(f'{_BASE}/{path}', data={**payload, 'access_token': token}, timeout=_TIMEOUT))


def _delete(path: str, token: str) -> None:
    _check(requests.delete(f'{_BASE}/{path}', params={'access_token': token}, timeout=_TIMEOUT))


def to_minor(amount: Decimal, currency: str) -> int:
    return int(amount) if currency.upper() in _ZERO_DECIMAL else int((amount * 100).quantize(Decimal('1')))


def from_minor(value, currency: str) -> str | None:
    if value in (None, '', '0', 0):
        return None
    v = Decimal(str(value))
    return str(v if currency.upper() in _ZERO_DECIMAL else v / 100)


# ── Account + targeting search ─────────────────────────────────────────────────

_ACCOUNT_STATUS = {1: 'ACTIVE', 2: 'DISABLED', 3: 'UNSETTLED', 7: 'PENDING_RISK_REVIEW',
                   8: 'PENDING_SETTLEMENT', 9: 'IN_GRACE_PERIOD', 100: 'PENDING_CLOSURE', 101: 'CLOSED'}


# Meta's account-wide min_daily_budget (e.g. ৳126) is only the floor for
# impression-billed ads; goals like messages or clicks need more and Meta only
# says so on refusal ("…budget must be more than BDT140.00…"). We remember
# that per goal so the boost screen starts from the real minimum next time.
_MIN_RE = re.compile(r'budget must be (?:more|greater) than\s*([A-Z]{3})?\s*৳?\s*([\d,]+(?:\.\d+)?)', re.I)
_MIN_KEY = 'meta_ads_min_daily:{}'


def learn_min_daily(goal: str, message: str) -> Decimal | None:
    m = _MIN_RE.search(message or '')
    if not m:
        return None
    # "more than 140" — the next whole unit is the real minimum.
    amount = (Decimal(m.group(2).replace(',', '')) + 1).quantize(Decimal('1'))
    cache.set(_MIN_KEY.format(goal), str(amount), 60 * 60 * 24 * 90)
    return amount


def learned_min_daily() -> dict[str, str]:
    return {g: v for g in GOALS if (v := cache.get(_MIN_KEY.format(g)))}


def get_account_info() -> dict:
    account, token, _ = _ads_credentials()
    info = _get(account, token, fields='name,currency,account_status,amount_spent,timezone_name,min_daily_budget')
    currency = info.get('currency', '')
    last30 = {}
    try:
        rows = _get(f'{account}/insights', token, date_preset='last_30d',
                    fields='spend,reach,impressions,clicks').get('data') or []
        last30 = rows[0] if rows else {}
    except MetaError as e:
        logger.info(f'Account insights unavailable: {e}')
    return {
        'id':           account,
        'name':         info.get('name'),
        'currency':     currency,
        'status':       _ACCOUNT_STATUS.get(info.get('account_status'), str(info.get('account_status'))),
        'amount_spent': from_minor(info.get('amount_spent'), currency) or '0',
        'timezone':     info.get('timezone_name'),
        # Meta's smallest allowed daily budget for this account (e.g. ৳126).
        'min_daily_budget': from_minor(info.get('min_daily_budget'), currency),
        # Higher minimums Meta told us about for particular goals (see learn_min_daily).
        'min_daily_by_goal': learned_min_daily(),
        'last_30d': {
            'spend':       last30.get('spend') or '0',
            'reach':       int(last30.get('reach') or 0),
            'impressions': int(last30.get('impressions') or 0),
            'clicks':      int(last30.get('clicks') or 0),
        },
    }


def get_account_daily(days: int = 30) -> list[dict]:
    """The ad account's numbers per day (oldest first), for the Ads Center chart.
    Days with no delivery are filled with zeros so the chart has no gaps."""
    account, token, _ = _ads_credentials()
    preset = {7: 'last_7d', 14: 'last_14d', 30: 'last_30d', 90: 'last_90d'}.get(days, 'last_30d')
    rows = _get(f'{account}/insights', token, date_preset=preset, time_increment=1, limit=100,
                fields='spend,reach,impressions,clicks,actions').get('data') or []
    by_day = {}
    for r in rows:
        by_day[r.get('date_start')] = {
            'spend':    float(r.get('spend') or 0),
            'reach':    int(r.get('reach') or 0),
            'clicks':   int(r.get('clicks') or 0),
            'messages': _action(r.get('actions'), 'onsite_conversion.messaging_conversation_started_7d'),
        }
    today = timezone.localdate()
    out = []
    for i in range(days, 0, -1):  # Meta's last_Nd excludes today
        day = (today - timedelta(days=i)).isoformat()
        out.append({'date': day, **by_day.get(day, {'spend': 0, 'reach': 0, 'clicks': 0, 'messages': 0})})
    return out


def search_locations(q: str) -> list[dict]:
    _, token, _ = _ads_credentials()
    body = _get('search', token, type='adgeolocation', q=q, limit=15,
                location_types=json.dumps(['country', 'region', 'city']))
    return [
        {'key': x.get('key'), 'name': x.get('name'), 'type': x.get('type'),
         'region': x.get('region'), 'country_code': x.get('country_code'), 'country_name': x.get('country_name')}
        for x in body.get('data', [])
    ]


def search_interests(q: str) -> list[dict]:
    _, token, _ = _ads_credentials()
    body = _get('search', token, type='adinterest', q=q, limit=20)
    return [
        {'id': x.get('id'), 'name': x.get('name'),
         'audience_size': x.get('audience_size_upper_bound') or x.get('audience_size')}
        for x in body.get('data', [])
    ]


# ── Reading ads ─────────────────────────────────────────────────────────────────

def _action(actions: list | None, action_type: str) -> int:
    for a in actions or []:
        if a.get('action_type') == action_type:
            try:
                return int(float(a.get('value', 0)))
            except (TypeError, ValueError):
                return 0
    return 0


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, '%Y-%m-%dT%H:%M:%S%z')
    except ValueError:
        return None


def _targeting_summary(t: dict | None) -> dict:
    t = t or {}
    geo = t.get('geo_locations') or {}
    places = list(geo.get('countries') or [])
    places += [r.get('name') or r.get('key') for r in geo.get('regions') or []]
    places += [c.get('name') or c.get('key') for c in geo.get('cities') or []]
    interests = [i.get('name') for spec in t.get('flexible_spec') or [] for i in spec.get('interests') or []]
    return {
        'locations': [p for p in places if p],
        'age_min':   t.get('age_min'),
        'age_max':   t.get('age_max'),
        'genders':   t.get('genders') or [],
        'interests': [i for i in interests if i],
        'platforms': t.get('publisher_platforms') or [],
    }


def _audience(t: dict | None) -> dict:
    """An ad set's targeting in the boost screen's own shape, to edit it."""
    t = t or {}
    geo = t.get('geo_locations') or {}
    locations = [{'key': c, 'name': c, 'type': 'country'} for c in geo.get('countries') or []]
    locations += [{'key': str(r.get('key')), 'name': r.get('name') or str(r.get('key')), 'type': 'region'}
                  for r in geo.get('regions') or []]
    locations += [{'key': str(c.get('key')), 'name': c.get('name') or str(c.get('key')), 'type': 'city',
                   'region': c.get('region')} for c in geo.get('cities') or []]
    interests = [{'id': str(i.get('id')), 'name': i.get('name') or ''}
                 for spec in t.get('flexible_spec') or [] for i in spec.get('interests') or []]
    return {
        'custom_audiences': [{'id': str(a.get('id')), 'name': a.get('name') or str(a.get('id'))}
                             for a in t.get('custom_audiences') or []],
        'excluded_custom_audiences': [{'id': str(a.get('id')), 'name': a.get('name') or str(a.get('id'))}
                                      for a in t.get('excluded_custom_audiences') or []],
        'locations': locations,
        'age_min': t.get('age_min') or 18,
        'age_max': t.get('age_max') or 65,
        'genders': t.get('genders') or [],
        'interests': interests,
        'platforms': t.get('publisher_platforms') or [],
    }


def _shape_ad(ad: dict, currency: str) -> dict:
    campaign = ad.get('campaign') or {}
    adset = ad.get('adset') or {}
    creative = ad.get('creative') or {}
    row = ((ad.get('insights') or {}).get('data') or [{}])[0]
    actions = row.get('actions')

    goal = adset.get('optimization_goal') or ''
    spend = Decimal(str(row.get('spend') or 0))
    reach = int(row.get('reach') or 0)
    if goal in ('REACH', 'IMPRESSIONS', 'AD_RECALL_LIFT'):
        results, result_type = reach, 'reach'
    else:
        result_type = _RESULT_ACTION.get(goal, 'post_engagement')
        results = _action(actions, result_type)

    if adset.get('daily_budget') or campaign.get('daily_budget'):
        budget_type, budget = 'DAILY', from_minor(adset.get('daily_budget') or campaign.get('daily_budget'), currency)
    else:
        budget_type, budget = 'LIFETIME', from_minor(adset.get('lifetime_budget') or campaign.get('lifetime_budget'), currency)

    end = _parse_time(adset.get('end_time') or campaign.get('stop_time'))
    status = ad.get('effective_status') or ''
    # Meta keeps a finished schedule "ACTIVE"; show it the way Ads Manager does.
    delivery = 'COMPLETED' if status == 'ACTIVE' and end and end < timezone.now() else status

    feedback = []
    for section in (ad.get('ad_review_feedback') or {}).values():
        if isinstance(section, dict):
            feedback += [f'{k}: {v}' for k, v in section.items()]

    story_id = creative.get('effective_object_story_id') or ''
    return {
        'id':                ad.get('id'),
        'name':              ad.get('name'),
        'created_time':      ad.get('created_time'),
        'effective_status':  status,
        'delivery':          delivery,
        'review_feedback':   feedback,
        'campaign': {
            'id': campaign.get('id'), 'name': campaign.get('name'),
            'objective': campaign.get('objective'), 'status': campaign.get('status'),
        },
        'goal':             goal,
        'destination':      adset.get('destination_type') or '',
        'budget_type':      budget_type,
        'budget':           budget,
        'budget_remaining': from_minor(adset.get('budget_remaining'), currency),
        'currency':         currency,
        'start_time':       adset.get('start_time') or campaign.get('start_time'),
        'end_time':         adset.get('end_time') or campaign.get('stop_time'),
        'targeting':        _targeting_summary(adset.get('targeting')),
        'adset_id':         adset.get('id'),
        'audience':         _audience(adset.get('targeting')),
        'has_hours':        bool(adset.get('adset_schedule')),
        'creative': {
            'story_id':           story_id,
            'instagram_media_id': creative.get('effective_instagram_media_id') or '',
            'thumbnail':          creative.get('image_url') or creative.get('thumbnail_url'),
            'body':               creative.get('body') or '',
            'title':              creative.get('title') or '',
            'post_url':           f'https://www.facebook.com/{story_id}' if story_id else (creative.get('instagram_permalink_url') or ''),
        },
        'insights': {
            'spend':           str(spend),
            'reach':           reach,
            'impressions':     int(row.get('impressions') or 0),
            'frequency':       row.get('frequency'),
            'clicks':          int(row.get('clicks') or 0),
            'link_clicks':     int(row.get('inline_link_clicks') or 0),
            'ctr':             row.get('ctr'),
            'cpm':             row.get('cpm'),
            'results':         results,
            'result_type':     result_type,
            'cost_per_result': str((spend / results).quantize(Decimal('0.01'))) if results else None,
            'reactions':       _action(actions, 'post_reaction'),
            'comments':        _action(actions, 'comment'),
            'shares':          _action(actions, 'post'),
            'messages':        _action(actions, 'onsite_conversion.messaging_conversation_started_7d'),
            'engagement':      _action(actions, 'post_engagement'),
        },
    }


def list_ads(status: str = 'all', after: str = '', limit: int = 20) -> dict:
    """One page of the ad account's ads, newest first, with lifetime numbers."""
    account, token, _ = _ads_credentials()
    currency = _get(account, token, fields='currency').get('currency', '')
    params = {
        'fields': _AD_FIELDS,
        'limit': max(1, min(limit, 50)),
        'effective_status': json.dumps(_STATUS_FILTERS.get(status, _STATUS_FILTERS['all'])),
    }
    if after:
        params['after'] = after
    body = _get(f'{account}/ads', token, **params)
    paging = body.get('paging') or {}
    ads = [_shape_ad(a, currency) for a in body.get('data', [])]
    # Our own website orders from each ad (see meta_events_service).
    from api.services.meta_events_service import orders_by_ad
    sales = orders_by_ad([a['campaign']['id'] for a in ads])
    for a in ads:
        got = sales.get(a['campaign']['id']) or {'count': 0, 'revenue': Decimal('0')}
        spend = Decimal(a['insights']['spend'])
        a['orders'] = {
            'count': got['count'],
            'revenue': str(got['revenue'] or 0),
            'cost_per_order': str((spend / got['count']).quantize(Decimal('0.01'))) if got['count'] else None,
        }
    return {
        'ads':  ads,
        'next': (paging.get('cursors') or {}).get('after') if paging.get('next') else None,
    }


# ── Creating a boost ────────────────────────────────────────────────────────────

def _targeting_spec(t: dict, placements: list[str]) -> dict:
    """The admin's choices → Meta's targeting spec."""
    geo: dict = {}
    for loc in t.get('locations') or []:
        kind = loc.get('type')
        if kind == 'country':
            geo.setdefault('countries', []).append(loc['key'])
        elif kind == 'region':
            geo.setdefault('regions', []).append({'key': loc['key']})
        elif kind == 'city':
            geo.setdefault('cities', []).append({'key': loc['key'], 'radius': 25, 'distance_unit': 'kilometer'})
    if not geo:
        geo = {'countries': ['BD']}
    spec: dict = {
        'geo_locations': geo,
        'age_min': int(t.get('age_min') or 13),
        'age_max': int(t.get('age_max') or 65),
        'publisher_platforms': placements,
        # Respect exactly what the admin chose instead of letting Meta widen it.
        'targeting_automation': {'advantage_audience': 0},
    }
    genders = t.get('genders') or []
    if genders in ([1], [2]):
        spec['genders'] = genders
    interests = t.get('interests') or []
    if interests:
        spec['flexible_spec'] = [{'interests': [{'id': i['id'], 'name': i.get('name', '')} for i in interests]}]
    # Saved Meta audiences (website visitors, Page engagers, lookalikes …).
    for key in ('custom_audiences', 'excluded_custom_audiences'):
        picked = [{'id': str(a['id'])} for a in t.get(key) or [] if str(a.get('id', '')).isdigit()]
        if picked:
            spec[key] = picked
    return spec


def estimate_delivery(*, goal: str, targeting: dict, placements: list[str]) -> dict:
    """Meta's estimate for this audience: how many people / views / results
    a day buys at each daily spend (daily_outcomes_curve), plus the audience
    size. Spend comes back in major units (৳)."""
    account, token, page_id = _ads_credentials()
    _, optimization = GOALS[goal]
    params = {
        'optimization_goal': optimization,
        'targeting_spec': json.dumps(_targeting_spec(targeting, placements)),
    }
    if goal in ('MESSAGES', 'ENGAGEMENT'):
        params['promoted_object'] = json.dumps({'page_id': page_id})
    currency = _get(account, token, fields='currency').get('currency', '')
    rows = _get(f'{account}/delivery_estimate', token, **params).get('data') or []
    row = rows[0] if rows else {}
    curve = []
    for p in row.get('daily_outcomes_curve') or []:
        spend = from_minor(p.get('spend'), currency)
        curve.append({
            'spend': float(spend) if spend else 0.0,
            'reach': int(p.get('reach') or 0),
            'impressions': int(p.get('impressions') or 0),
            'actions': int(p.get('actions') or 0),
        })
    curve.sort(key=lambda p: p['spend'])
    return {
        'ready': bool(row.get('estimate_ready', True)),
        'audience_lower': row.get('estimate_mau_lower_bound'),
        'audience_upper': row.get('estimate_mau_upper_bound'),
        'curve': curve,
    }


def create_boost(*, platform: str, media_id: str, label: str, goal: str, destination: str,
                 budget_type: str, budget: Decimal, currency: str, days: int,
                 targeting: dict, placements: list[str], hours: tuple[int, int] | None = None,
                 creative_spec: dict | None = None) -> str:
    """Creates campaign → ad set → creative → ad for a live post and returns
    the campaign id. days=0 (daily budget only) runs until it is paused or
    stopped: the ad set gets no end time. hours=(start, end) shows the ad only
    between those hours every day, in the viewer's time zone; Meta allows that
    only with a lifetime budget and an end date. On any failure the half-made campaign is deleted again
    and MetaError is raised."""
    account, token, page_id = _ads_credentials()
    objective, optimization = GOALS[goal]
    start = timezone.now() + timedelta(minutes=2)
    name = f'PujariGhar boost · {label[:40] or "Social post"} · {timezone.localtime(start):%d %b %H:%M}'

    campaign_id = None
    try:
        campaign_id = _post(f'{account}/campaigns', token, {
            'name': name,
            'objective': objective,
            'status': 'PAUSED',
            'special_ad_categories': [],
            # Budget lives on the ad set (no campaign budget optimisation).
            'is_adset_budget_sharing_enabled': 'false',
        })['id']

        adset: dict = {
            'name': name,
            'campaign_id': campaign_id,
            'billing_event': 'IMPRESSIONS',
            'optimization_goal': optimization,
            'bid_strategy': 'LOWEST_COST_WITHOUT_CAP',
            'targeting': _targeting_spec(targeting, placements),
            'start_time': start.isoformat(),
            'status': 'ACTIVE',
        }
        if days:
            adset['end_time'] = (start + timedelta(days=days)).isoformat()
        if hours:
            adset['pacing_type'] = ['day_parting']
            adset['adset_schedule'] = [{
                'start_minute': hours[0] * 60, 'end_minute': hours[1] * 60,
                'days': [0, 1, 2, 3, 4, 5, 6], 'timezone_type': 'USER',
            }]
        adset['daily_budget' if budget_type == 'DAILY' else 'lifetime_budget'] = to_minor(budget, currency)
        if goal == 'MESSAGES':
            adset['destination_type'] = DESTINATIONS.get(destination, DESTINATIONS['AUTO'])
            adset['promoted_object'] = {'page_id': page_id}
        elif goal == 'ENGAGEMENT':
            adset['destination_type'] = 'ON_POST'
            adset['promoted_object'] = {'page_id': page_id}
        adset_id = _post(f'{account}/adsets', token, adset)['id']

        # Links clicked in the ad carry these, so a website order can be
        # matched to its campaign (meta_events_service). Meta fills the {{…}}.
        creative: dict = {'name': name}
        if creative_spec:
            # A new ad made here (product ads): its own story spec, not an existing post.
            creative.update(creative_spec)
        elif platform == 'facebook':
            creative['object_story_id'] = media_id
            creative['url_tags'] = AD_URL_TAGS
        else:
            creative['object_id'] = page_id
            creative['source_instagram_media_id'] = media_id
        if ('instagram' in placements or platform == 'instagram') and 'instagram_user_id' not in creative:
            try:
                creative['instagram_user_id'] = _instagram_account_id(page_id, SiteSetting.get().facebook_page_access_token)
            except MetaError:
                pass
        def make_ad(cr: dict) -> None:
            try:
                creative_id = _post(f'{account}/adcreatives', token, cr)['id']
            except MetaError as e:
                if 'url_tags' not in cr or custom.INCOMPATIBLE.search(str(e)):
                    raise
                # Tags are only for counting orders — never let them stop a boost.
                logger.warning('Boost creative refused url_tags; retrying without them')
                cr.pop('url_tags')
                creative_id = _post(f'{account}/adcreatives', token, cr)['id']
            _post(f'{account}/ads', token, {
                'name': name,
                'adset_id': adset_id,
                'creative': {'creative_id': creative_id},
                'status': 'ACTIVE',
            })

        from api.services import custom_ad_service as custom
        try:
            make_ad(creative)
        except MetaError as e:
            if creative_spec or not custom.INCOMPATIBLE.search(str(e)):
                raise
            # Meta won't use this post as it is for this goal: make the same
            # ad from the post's own photos / video and text instead.
            logger.warning(f'Boost: post {media_id} refused for {goal} ({e}); rebuilding it as a new ad')
            try:
                rebuilt = custom.creative_from_post(platform=platform, media_id=media_id, goal=goal, destination=destination)
            except MetaError as e2:
                raise MetaError(f'{e} — and the ad could not be rebuilt from the post: {e2}') from e
            rebuilt['name'] = name
            ig = creative.get('instagram_user_id')
            if ig:
                rebuilt['instagram_user_id'] = ig
                rebuilt['object_story_spec']['instagram_user_id'] = ig
            make_ad(rebuilt)
        _post(campaign_id, token, {'status': 'ACTIVE'})
        return campaign_id
    except Exception:
        if campaign_id:
            try:
                _delete(campaign_id, token)  # takes the ad set and ad with it
            except Exception as e:
                logger.warning(f'Boost cleanup of campaign {campaign_id} failed: {e}')
        raise


# ── Controls ────────────────────────────────────────────────────────────────────

def set_campaign_status(campaign_id: str, action: str) -> None:
    """pause / resume / stop. Stop archives the campaign: it can't be resumed
    afterwards, but it and its numbers stay visible (under "archived")."""
    _, token, _ = _ads_credentials()
    _post(campaign_id, token, {'status': {'pause': 'PAUSED', 'resume': 'ACTIVE', 'stop': 'ARCHIVED'}[action]})


# ── Editing a running ad ────────────────────────────────────────────────────────

_GOAL_OF = {opt: goal for goal, (_, opt) in GOALS.items()}
_KEEP = object()


def update_adset(adset_id: str, *, budget: Decimal | None = None, end=_KEEP,
                 targeting: dict | None = None) -> dict:
    """Changes a boost's budget (same type: daily stays daily), end date and/or
    audience. end: a datetime, None = run until stopped (daily budget only),
    or left out. Budget and audience changes can put the ad back into Meta's
    learning phase for a few days; Meta decides that, not us.
    Returns what changed, for the log."""
    account, token, _ = _ads_credentials()
    currency = _get(account, token, fields='currency').get('currency', '')
    adset = _get(adset_id, token, fields='daily_budget,lifetime_budget,end_time,optimization_goal,'
                                         'targeting,adset_schedule,account_id')
    if str(adset.get('account_id') or '') != account.removeprefix('act_'):
        raise MetaError('This ad belongs to a different ad account.')
    daily = bool(adset.get('daily_budget'))
    data: dict = {}
    if budget is not None:
        data['daily_budget' if daily else 'lifetime_budget'] = to_minor(budget, currency)
    if end is not _KEEP:
        if end is None:
            if not daily:
                raise MetaError('A total budget needs an end date.')
            if adset.get('adset_schedule'):
                raise MetaError('Ads with set hours need an end date.')
            data['end_time'] = 0  # Meta: 0 = no end date (daily budget)
        else:
            if end <= timezone.now() + timedelta(hours=1):
                raise MetaError('The end date must be at least an hour from now.')
            data['end_time'] = end.isoformat()
    if targeting is not None:
        current = adset.get('targeting') or {}
        spec = _targeting_spec(targeting, current.get('publisher_platforms') or ['facebook', 'instagram'])
        # Keep Meta-side details we don't edit (e.g. positions on each platform).
        for k in ('facebook_positions', 'instagram_positions', 'device_platforms'):
            if current.get(k):
                spec[k] = current[k]
        data['targeting'] = spec
    if not data:
        return {}
    try:
        _post(adset_id, token, data)
    except MetaError as e:
        goal = _GOAL_OF.get(adset.get('optimization_goal') or '')
        if goal and budget is not None and (minimum := learn_min_daily(goal, str(e))):
            raise MetaError(f'For this goal Meta needs at least {currency} {minimum} per day.') from e
        raise
    return {k: ('…' if k == 'targeting' else v) for k, v in data.items()}

