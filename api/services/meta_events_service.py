"""Where a website order came from, and the matching Purchase event for Meta.

Called once per order from the confirmation page (orders/<id>/track/), the
one spot every website checkout path passes through: COD and Bangla QR right
after checkout, online payment on /payment/success.

1. Which ad brought it (our own record, never sent to Meta): boosts made
   from the admin carry utm_source=facebook&utm_campaign={{campaign.id}}&
   utm_content={{ad.id}} (social_ads_service.create_boost), which the website
   keeps for 7 days after the visit (frontend utils/metaPixel.ts). Ads ->
   each ad then shows its orders, revenue and cost per order.

2. Conversions API Purchase event, only when a Pixel ID and token are set
   (Settings -> Facebook & Instagram). Deliberately minimal: order value,
   product ids and quantities, plus the visitor's IP, browser and Meta's own
   _fbp/_fbc cookie ids so Meta can match it. No name, phone, email or
   address. The browser Pixel sends the same Purchase with the same event_id,
   so Meta counts it once.
"""
import logging
import re
import threading
from datetime import datetime, timedelta

import requests
from django.db import transaction
from django.utils import timezone

from api.models import SalesOrder, SiteSetting
from api.services.social_post_service import _BASE

logger = logging.getLogger(__name__)

# The confirmation page reports within minutes; a day is plenty and keeps an
# old order's numbers from being rewritten later.
REPORT_WINDOW = timedelta(hours=24)
_FB_SOURCES = {'facebook', 'fb', 'instagram', 'ig', 'meta', 'messenger'}
_ID = re.compile(r'^\d{5,30}$')
_KEYS = ('utm_source', 'utm_medium', 'utm_campaign', 'utm_content', 'utm_term', 'fbclid', 'landed_at', 'landing_url')


def event_id(order: SalesOrder) -> str:
    return f'order-{order.order_number}'


def clean_attribution(raw) -> dict:
    if not isinstance(raw, dict):
        return {}
    return {k: str(raw[k]).strip()[:300] for k in _KEYS if raw.get(k)}


def _source_of(attr: dict) -> tuple[str, str, str]:
    """(ad_source, campaign_id, ad_id) from what the customer arrived with."""
    src = attr.get('utm_source', '').lower()
    campaign = attr.get('utm_campaign', '')
    ad = attr.get('utm_content', '')
    if src in _FB_SOURCES:
        if _ID.match(campaign):
            return 'facebook_ad', campaign, ad if _ID.match(ad) else ''
        return 'facebook', '', ''
    if src:
        return src[:30], '', ''
    if attr.get('fbclid'):
        return 'facebook', '', ''  # a plain Facebook link (organic post, bio, chat)
    return '', '', ''


def _contents(order: SalesOrder) -> list[dict]:
    rows = []
    for item in order.items.all():
        pid = str(item.variant_id or item.product_id)
        rows.append({'id': pid, 'quantity': float(item.quantity), 'item_price': float(item.unit_price)})
    return rows


def pixel_payload(order: SalesOrder) -> dict:
    """What the browser Pixel sends with its Purchase (same as the server's)."""
    contents = _contents(order)
    return {
        'event_id': event_id(order),
        'value': float(order.grand_total),
        'currency': 'BDT',
        'content_type': 'product',
        'content_ids': [c['id'] for c in contents],
        'contents': contents,
        'num_items': sum(int(c['quantity']) or 1 for c in contents),
    }


def _send_purchase(order_id: int, user_data: dict, url: str) -> None:
    s = SiteSetting.get()
    if not (s.meta_pixel_id and s.meta_capi_token):
        return
    try:
        order = SalesOrder.objects.prefetch_related('items').get(pk=order_id)
        data = pixel_payload(order)
        event = {
            'event_name': 'Purchase',
            'event_time': int(order.created_at.timestamp()),
            'event_id': data['event_id'],
            'action_source': 'website',
            'user_data': {k: v for k, v in user_data.items() if v},
            'custom_data': {
                'currency': 'BDT', 'value': data['value'], 'order_id': order.order_number,
                'content_type': 'product', 'content_ids': data['content_ids'],
                'contents': [{'id': c['id'], 'quantity': c['quantity']} for c in data['contents']],
                'num_items': data['num_items'],
            },
        }
        if url:
            event['event_source_url'] = url[:500]
        body = {'data': [event], 'access_token': s.meta_capi_token}
        if s.meta_test_event_code:
            body['test_event_code'] = s.meta_test_event_code
        resp = requests.post(f'{_BASE}/{s.meta_pixel_id}/events', json=body, timeout=20)
        if not resp.ok:
            logger.warning(f'Meta Purchase for {order.order_number} refused {resp.status_code}: {resp.text[:300]}')
    except Exception as e:  # noqa: BLE001 — never let this break an order
        logger.warning(f'Meta Purchase for order {order_id} failed: {e}')


def record(order: SalesOrder, *, attribution, fbp: str, fbc: str, url: str, ip: str, user_agent: str) -> dict:
    """Saves where the order came from (once) and sends the server Purchase.
    Returns the browser Pixel's Purchase data."""
    if not order.attribution.get('reported_at'):
        attr = clean_attribution(attribution)
        order.ad_source, order.ad_campaign_id, order.ad_id = _source_of(attr)
        attr['reported_at'] = timezone.now().isoformat()
        order.attribution = attr
        order.save(update_fields=['ad_source', 'ad_campaign_id', 'ad_id', 'attribution'])
        user_data = {
            'client_ip_address': ip[:64],
            'client_user_agent': user_agent[:500],
            'fbp': (fbp or '')[:200],
            'fbc': (fbc or '')[:300],
        }
        transaction.on_commit(lambda: threading.Thread(
            target=_send_purchase, args=(order.pk, user_data, url), daemon=True).start())
    return pixel_payload(order)


def orders_by_ad(campaign_ids: list[str]) -> dict[str, dict]:
    """Website orders per ad campaign (cancelled / returned left out)."""
    from django.db.models import Count, Sum

    ids = [c for c in campaign_ids if c]
    if not ids:
        return {}
    rows = (SalesOrder.objects.filter(ad_campaign_id__in=ids)
            .exclude(status__in=('CANCELLED', 'RETURNING', 'RETURNED'))
            .values('ad_campaign_id').annotate(n=Count('id'), revenue=Sum('grand_total')))
    return {r['ad_campaign_id']: {'count': r['n'], 'revenue': r['revenue']} for r in rows}


# ── Admin "Meta Pixel" page ─────────────────────────────────────────────────────
# Read-only: event counts come from Meta's own Pixel stats (asked with the
# ads token — its system user needs the dataset assigned — then the
# Conversions API token as a fallback); sales from ads come from our own orders. Meta's counts are
# cached a few minutes so reopening the page doesn't hit Meta every time.

FUNNEL = ('ViewContent', 'AddToCart', 'InitiateCheckout', 'Purchase')
EVENTS = ('PageView',) + FUNNEL
_STATS_TTL = 5 * 60


def _graph_get(path: str, token: str, **params) -> dict:
    from api.services.social_post_service import _check
    return _check(requests.get(f'{_BASE}/{path}', params={**params, 'access_token': token}, timeout=30))


def _meta_side(pixel: str, token: str, start: datetime, end: datetime) -> dict:
    from django.core.cache import cache

    key = f'meta_pixel_stats:{pixel}:{start:%Y%m%d}:{end:%Y%m%d%H%M}'[:200]
    if (hit := cache.get(key)) is not None:
        return hit
    info = _graph_get(pixel, token, fields='name,last_fired_time,is_unavailable')
    params = {'aggregation': 'event', 'start_time': int(start.timestamp()), 'end_time': int(end.timestamp())}
    buckets, path = [], f'{pixel}/stats'
    for _ in range(80):  # hourly buckets come in pages; 90 days fits inside this
        body = _graph_get(path, token, **params)
        buckets += body.get('data') or []
        nxt = (body.get('paging') or {}).get('next')
        cursor = (body.get('paging') or {}).get('cursors', {}).get('after')
        if not (nxt and cursor):
            break
        params['after'] = cursor

    totals: dict[str, int] = {}
    daily: dict[str, dict[str, int]] = {}
    for b in buckets:
        try:
            t = datetime.fromisoformat(str(b.get('start_time')).replace('+0000', '+00:00'))
        except ValueError:
            continue
        day = timezone.localtime(t).date().isoformat()
        for row in b.get('data') or []:
            name, n = row.get('value'), int(row.get('count') or 0)
            if not name:
                continue
            totals[name] = totals.get(name, 0) + n
            daily.setdefault(day, {})[name] = daily.setdefault(day, {}).get(name, 0) + n

    result = {
        'name': info.get('name') or '',
        'last_fired_time': info.get('last_fired_time'),
        'unavailable': bool(info.get('is_unavailable')),
        'totals': totals,
        'daily': [{'date': d, **daily[d]} for d in sorted(daily)],
    }
    cache.set(key, result, _STATS_TTL)
    return result


def _sales_side(start: datetime, end: datetime) -> dict:
    from django.db.models import Count, Sum

    qs = (SalesOrder.objects.filter(source='WEBSITE', created_at__gte=start, created_at__lt=end)
          .exclude(status__in=('CANCELLED', 'RETURNING', 'RETURNED')))
    by_source = {r['ad_source'] or 'direct': {'count': r['n'], 'revenue': str(r['rev'] or 0)}
                 for r in qs.values('ad_source').annotate(n=Count('id'), rev=Sum('grand_total'))}
    campaigns = [
        {'campaign_id': r['ad_campaign_id'], 'count': r['n'], 'revenue': str(r['rev'] or 0)}
        for r in (qs.exclude(ad_campaign_id='').values('ad_campaign_id')
                  .annotate(n=Count('id'), rev=Sum('grand_total')).order_by('-n')[:20])
    ]
    tracked = qs.exclude(attribution={}).count()
    return {'website_orders': qs.count(), 'tracked_orders': tracked, 'by_source': by_source, 'campaigns': campaigns}


def overview(start: datetime, end: datetime) -> dict:
    """start/end: the Analytics page's date range (whole days, shop time)."""
    s = SiteSetting.get()
    end = min(end, timezone.now())
    # Cache key uses the minute for "today", so a running day still refreshes.
    end = end.replace(second=0, microsecond=0)
    out = {
        'configured': bool(s.meta_pixel_id),
        'pixel_id': s.meta_pixel_id,
        'has_token': bool(s.meta_capi_token),
        'test_mode': bool(s.meta_test_event_code),
        'meta': None,
        'meta_error': '',
        'sales': _sales_side(start, end),
    }
    # Reading stats needs ads_read, which the ads (PJG Integration) token has;
    # the Conversions API token is often send-only ("(#100) Missing Permission").
    tokens = [t for t in (s.meta_ads_access_token, s.meta_capi_token) if t]
    if s.meta_pixel_id and tokens:
        for token in dict.fromkeys(tokens):
            try:
                out['meta'] = _meta_side(s.meta_pixel_id, token, start, end)
                out['meta_error'] = ''
                break
            except Exception as e:  # noqa: BLE001 — show Meta's reason on the page
                out['meta_error'] = out['meta_error'] or str(e)[:300]
    return out
