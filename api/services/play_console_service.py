"""Google Play Console data for Analytics -> App tab.

Uses the same "Connect Google" OAuth login as GA4/Search Console (see
google_analytics_service.SCOPES) — the connected Google account must have
access to the app in Play Console. Four sources:

* Play Developer Reporting API — crash/ANR rates (Android vitals) and the top
  error issues. Daily data, 1-2 days behind.
* Daily report CSVs in Play's Cloud Storage bucket — installs, uninstalls,
  active devices, ratings, by country/app version/Android version.
* Android Publisher API — reviews (last 7 days only, Google's limit) and
  replying to them; release tracks.
* Our own database — orders, revenue and signups that came from the app.

Everything is cached (Google updates once a day, and its APIs are rate-limited).
"""
import csv
import io
import logging
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from urllib.parse import quote

from django.core.cache import cache
from django.db.models import Count, Q, Sum
from django.utils import timezone

from api.models import GoogleIntegration
from api.services.google_analytics_service import PLAY_SCOPES, GoogleAnalyticsService, GoogleNotConnectedError

logger = logging.getLogger(__name__)

REPORTING = 'https://playdeveloperreporting.googleapis.com/v1beta1'
PUBLISHER = 'https://androidpublisher.googleapis.com/androidpublisher/v3/applications'
STORAGE = 'https://storage.googleapis.com/storage/v1/b'

DAY_CACHE = 6 * 3600   # vitals/stats: Google refreshes these once a day
REVIEW_CACHE = 600     # reviews: new ones can come any time
RELEASE_CACHE = 1800

# Google's "bad behaviour" thresholds (user-perceived, 28-day user-weighted):
# above these, Play can show a warning on the listing and rank the app lower.
CRASH_LIMIT = 0.0109
ANR_LIMIT = 0.0047

_PT = {'id': 'America/Los_Angeles'}  # Reporting API daily data is in Pacific time
_CANCELLED = ('CANCELLED', 'RETURNED', 'FAILED')


class PlayError(Exception):
    """A message that can be shown to the admin as is."""


def status() -> dict:
    integration = GoogleIntegration.get()
    granted = set(integration.scopes.split())
    return {
        'is_connected': integration.is_connected,
        'has_play_access': integration.is_connected and all(s in granted for s in PLAY_SCOPES),
        'package_name': integration.play_package_name,
        'bucket': integration.play_bucket,
    }


def _session():
    from google.auth.transport.requests import AuthorizedSession

    st = status()
    if not st['is_connected']:
        raise GoogleNotConnectedError('Google account is not connected')
    if not st['has_play_access']:
        raise PlayError('Google Play-এর অনুমতি নেই — "Google আবার সংযুক্ত করুন" চাপুন')
    return AuthorizedSession(GoogleAnalyticsService().get_credentials())


def _call(method: str, url: str, **kw) -> dict:
    resp = _session().request(method, url, timeout=60, **kw)
    if resp.status_code == 401:
        raise PlayError('Google সংযোগের মেয়াদ শেষ — আবার সংযুক্ত করুন')
    if resp.status_code == 403:
        msg = _google_message(resp)
        if 'has not been used' in msg or 'is disabled' in msg:
            raise PlayError(f'Google Cloud-এ এই API চালু করা নেই: {msg[:200]}')
        raise PlayError('এই Google অ্যাকাউন্টের Play Console-এ এই অ্যাপের অনুমতি নেই')
    if resp.status_code == 404:
        raise PlayError('পাওয়া যায়নি — প্যাকেজ নাম বা বাকেট ঠিক আছে কি না দেখুন')
    if not resp.ok:
        logger.warning(f'Play API {resp.status_code} {url}: {resp.text[:300]}')
        raise PlayError(f'Google Play থেকে ডেটা আনা যায়নি ({resp.status_code})')
    return resp.json() if resp.content and 'json' in resp.headers.get('content-type', '') else {'_raw': resp.content}


def _google_message(resp) -> str:
    try:
        return resp.json().get('error', {}).get('message', '')
    except ValueError:
        return resp.text[:300]


def _pkg() -> str:
    pkg = GoogleIntegration.get().play_package_name
    if not pkg:
        raise PlayError('অ্যাপ বাছাই করা হয়নি')
    return pkg


def _cached(key: str, timeout: int, fn):
    value = cache.get(key)
    if value is None:
        value = fn()
        cache.set(key, value, timeout)
    return value


# ─── Setup ────────────────────────────────────────────────────────────────────

def list_apps() -> list[dict]:
    data = _call('GET', f'{REPORTING}/apps:search', params={'pageSize': 100})
    return [{'package_name': a.get('packageName', ''), 'display_name': a.get('displayName', '')}
            for a in data.get('apps', [])]


def select(package_name: str, bucket: str) -> dict:
    bucket = bucket.strip().removeprefix('gs://').split('/')[0]
    integration = GoogleIntegration.get()
    integration.play_package_name = package_name.strip()
    integration.play_bucket = bucket
    integration.save(update_fields=['play_package_name', 'play_bucket', 'updated_at'])
    return status()


# ─── Vitals (crash / ANR) ─────────────────────────────────────────────────────

def _gdate(d: date) -> dict:
    return {'year': d.year, 'month': d.month, 'day': d.day, 'timeZone': _PT}


def _row_date(row: dict) -> str:
    t = row.get('startTime', {})
    return f"{t.get('year', 0):04d}-{t.get('month', 0):02d}-{t.get('day', 0):02d}"


def _metrics(row: dict) -> dict:
    out = {}
    for m in row.get('metrics', []):
        v = m.get('decimalValue', {}).get('value')
        out[m.get('metric')] = float(v) if v not in (None, '') else None
    return out


def _latest_day(metric_set: str) -> date | None:
    """Last day Google has data for (vitals lag 1-2 days)."""
    info = _call('GET', f'{REPORTING}/apps/{_pkg()}/{metric_set}')
    for f in info.get('freshnessInfo', {}).get('freshnesses', []):
        if f.get('aggregationPeriod') == 'DAILY':
            t = f.get('latestEndTime', {})
            return date(t['year'], t['month'], t['day'])  # exclusive end
    return None


def _query(metric_set: str, metrics: list[str], start: date, end: date, dimensions: list[str] | None = None) -> list[dict]:
    body = {
        'timelineSpec': {'aggregationPeriod': 'DAILY', 'startTime': _gdate(start), 'endTime': _gdate(end)},
        'metrics': metrics, 'dimensions': dimensions or [], 'pageSize': 1000,
    }
    rows, token = [], None
    for _ in range(10):
        if token:
            body['pageToken'] = token
        data = _call('POST', f'{REPORTING}/apps/{_pkg()}/{metric_set}:query', json=body)
        rows += data.get('rows', [])
        token = data.get('nextPageToken')
        if not token:
            break
    return rows


def _clamp(from_str: str, to_str: str, latest: date | None) -> tuple[date, date] | None:
    start = date.fromisoformat(from_str)
    end = date.fromisoformat(to_str) + timedelta(days=1)  # Google's end is exclusive
    if latest:
        end = min(end, latest)
    return (start, end) if start < end else None


def _rate_block(metric_set: str, rate: str, perceived: str, from_str: str, to_str: str) -> dict:
    latest = _latest_day(metric_set)
    span = _clamp(from_str, to_str, latest)
    if not span:
        return {'daily': [], 'by_version': [], 'current_28d': None, 'data_until': latest and str(latest - timedelta(days=1))}
    start, end = span
    daily = []
    for row in _query(metric_set, [rate, perceived, 'distinctUsers'], start, end):
        m = _metrics(row)
        daily.append({'date': _row_date(row), 'rate': m.get(rate), 'perceived': m.get(perceived), 'users': m.get('distinctUsers')})
    daily.sort(key=lambda r: r['date'])

    # Google's own verdict uses the 28-day user-weighted rate on the last day.
    last_start = end - timedelta(days=1)
    current = None
    rows = _query(metric_set, [f'{perceived}28dUserWeighted'], last_start, end)
    if rows:
        current = _metrics(rows[-1]).get(f'{perceived}28dUserWeighted')

    # Per app version over the period, weighted by users.
    agg = defaultdict(lambda: [0.0, 0.0])  # version -> [users * rate, users]
    for row in _query(metric_set, [perceived, 'distinctUsers'], start, end, ['versionCode']):
        m = _metrics(row)
        version = next((d.get('stringValue') or d.get('int64Value') for d in row.get('dimensions', [])), '?')
        users = m.get('distinctUsers') or 0
        agg[str(version)][0] += users * (m.get(perceived) or 0)
        agg[str(version)][1] += users
    by_version = sorted(
        ({'version_code': v, 'perceived': (s / u) if u else None, 'users': round(u)} for v, (s, u) in agg.items()),
        key=lambda r: -int(r['version_code']) if str(r['version_code']).isdigit() else 0,
    )[:8]
    return {'daily': daily, 'by_version': by_version, 'current_28d': current,
            'data_until': str(end - timedelta(days=1))}


def _issues(from_str: str) -> list[dict]:
    pkg = _pkg()
    params = {'pageSize': 15, 'orderBy': 'errorReportCount desc'}
    start = date.fromisoformat(from_str)
    try:
        data = _call('GET', f'{REPORTING}/apps/{pkg}/errorIssues:search', params={
            **params,
            'interval.startTime.year': start.year, 'interval.startTime.month': start.month,
            'interval.startTime.day': start.day, 'interval.startTime.timeZone.id': 'UTC',
        })
    except PlayError:
        data = _call('GET', f'{REPORTING}/apps/{pkg}/errorIssues:search', params=params)  # Google's default window
    out = []
    for i in data.get('errorIssues', []):
        out.append({
            'type': i.get('type', ''),
            'cause': i.get('cause', ''),
            'location': i.get('location', ''),
            'reports': int(i.get('errorReportCount') or 0),
            'users': int(i.get('distinctUsers') or 0),
            'last_seen': i.get('lastErrorReportTime', ''),
            'first_version': (i.get('firstAppVersion') or {}).get('versionCode', ''),
            'last_version': (i.get('lastAppVersion') or {}).get('versionCode', ''),
            'url': i.get('issueUri', ''),
        })
    return out


def vitals(from_str: str, to_str: str) -> dict:
    def build():
        crash = _rate_block('crashRateMetricSet', 'crashRate', 'userPerceivedCrashRate', from_str, to_str)
        anr = _rate_block('anrRateMetricSet', 'anrRate', 'userPerceivedAnrRate', from_str, to_str)
        try:
            issues = _issues(from_str)
        except PlayError as e:
            logger.warning(f'Play error issues failed: {e}')
            issues = []
        return {'crash': crash, 'anr': anr, 'issues': issues,
                'crash_limit': CRASH_LIMIT, 'anr_limit': ANR_LIMIT}
    return _cached(f'play:vitals:{_pkg()}:{from_str}:{to_str}', DAY_CACHE, build)


# ─── Installs & ratings (report CSVs) ─────────────────────────────────────────

def _months(start: date, end: date) -> list[str]:
    out, d = [], start.replace(day=1)
    while d <= end:
        out.append(d.strftime('%Y%m'))
        d = (d + timedelta(days=32)).replace(day=1)
    return out


def _csv(path: str) -> list[dict]:
    """A report file -> rows with lower-cased headers. Missing file -> []."""
    bucket = GoogleIntegration.get().play_bucket
    if not bucket:
        raise PlayError('রিপোর্ট বাকেট সেট করা নেই')
    try:
        raw = _call('GET', f'{STORAGE}/{bucket}/o/{quote(path, safe="")}', params={'alt': 'media'}).get('_raw', b'')
    except PlayError as e:
        if 'পাওয়া যায়নি' in str(e):
            return []  # that month's file doesn't exist (yet)
        raise
    text = raw.decode('utf-16') if raw[:2] in (b'\xff\xfe', b'\xfe\xff') else raw.decode('utf-8-sig')
    return [{(k or '').strip().lower(): (v or '').strip() for k, v in row.items()} for row in csv.DictReader(io.StringIO(text))]


def _num(row: dict, *names: str) -> float:
    for n in names:
        v = row.get(n.lower())
        if v not in (None, '', 'NA', 'N/A'):
            try:
                return float(v.replace(',', ''))
            except ValueError:
                pass
    return 0.0


def _in(row: dict, start: date, end: date) -> bool:
    try:
        return start <= date.fromisoformat(row.get('date', '')[:10]) <= end
    except ValueError:
        return False


def _breakdown(pkg: str, months: list[str], kind: str, column: str, start: date, end: date) -> list[dict]:
    """Installs in the period + active devices on the last day, per country/version/..."""
    rows = [r for m in months for r in _csv(f'stats/installs/installs_{pkg}_{m}_{kind}.csv') if _in(r, start, end)]
    if not rows:
        return []
    last_day = max(r['date'] for r in rows)
    agg = defaultdict(lambda: {'installs': 0.0, 'active': 0.0})
    for r in rows:
        key = r.get(column.lower()) or '—'
        agg[key]['installs'] += _num(r, 'daily user installs', 'install events')
        if r['date'] == last_day:
            agg[key]['active'] += _num(r, 'active device installs')
    out = [{'label': k, 'installs': round(v['installs']), 'active': round(v['active'])} for k, v in agg.items()]
    return sorted(out, key=lambda r: -r['active'])[:10]


def stats(from_str: str, to_str: str) -> dict:
    def build():
        pkg = _pkg()
        start, end = date.fromisoformat(from_str), date.fromisoformat(to_str)
        months = _months(start, end)
        overview = sorted(
            (r for m in months for r in _csv(f'stats/installs/installs_{pkg}_{m}_overview.csv') if _in(r, start, end)),
            key=lambda r: r['date'])
        daily = [{
            'date': r['date'][:10],
            'installs': round(_num(r, 'daily user installs', 'install events')),
            'uninstalls': round(_num(r, 'daily user uninstalls', 'uninstall events')),
            'updates': round(_num(r, 'daily device upgrades', 'update events')),
            'active': round(_num(r, 'active device installs')),
        } for r in overview]

        ratings_rows = sorted(
            (r for m in months for r in _csv(f'stats/ratings/ratings_{pkg}_{m}_overview.csv') if _in(r, start, end)),
            key=lambda r: r['date'])
        ratings = [{'date': r['date'][:10],
                    'daily': _num(r, 'daily average rating') or None,
                    'total': _num(r, 'total average rating') or None} for r in ratings_rows]

        installs = sum(d['installs'] for d in daily)
        uninstalls = sum(d['uninstalls'] for d in daily)
        return {
            'daily': daily,
            'ratings': ratings,
            'totals': {
                'installs': installs,
                'uninstalls': uninstalls,
                'net': installs - uninstalls,
                'active_devices': daily[-1]['active'] if daily else 0,
                'uninstall_rate': round(uninstalls / installs * 100, 1) if installs else None,
                'rating': next((r['total'] for r in reversed(ratings) if r['total']), None),
            },
            'by_country': _breakdown(pkg, months, 'country', 'country', start, end),
            'by_app_version': _breakdown(pkg, months, 'app_version', 'app version code', start, end),
            'by_android': _breakdown(pkg, months, 'os_version', 'android os version', start, end),
            'by_device': _breakdown(pkg, months, 'device', 'device', start, end),
            'data_until': daily[-1]['date'] if daily else None,
        }
    return _cached(f'play:stats:{_pkg()}:{from_str}:{to_str}', DAY_CACHE, build)


# ─── Reviews ──────────────────────────────────────────────────────────────────

def _ts(obj: dict | None) -> str:
    secs = int((obj or {}).get('seconds') or 0)
    return datetime.fromtimestamp(secs, tz=dt_timezone.utc).isoformat() if secs else ''


def reviews() -> list[dict]:
    def build():
        data = _call('GET', f'{PUBLISHER}/{_pkg()}/reviews', params={'maxResults': 100})
        out = []
        for r in data.get('reviews', []):
            user = next((c['userComment'] for c in r.get('comments', []) if 'userComment' in c), {})
            dev = next((c['developerComment'] for c in r.get('comments', []) if 'developerComment' in c), None)
            meta = user.get('deviceMetadata') or {}
            out.append({
                'id': r.get('reviewId', ''),
                'author': r.get('authorName', ''),
                'stars': user.get('starRating', 0),
                'text': (user.get('text') or '').strip(),
                'at': _ts(user.get('lastModified')),
                'language': user.get('reviewerLanguage', ''),
                'device': meta.get('productName') or user.get('device', ''),
                'android': user.get('androidOsVersion', ''),
                'app_version': user.get('appVersionName', ''),
                'reply': (dev or {}).get('text', ''),
                'replied_at': _ts((dev or {}).get('lastModified')),
            })
        return sorted(out, key=lambda r: r['at'], reverse=True)
    return _cached(f'play:reviews:{_pkg()}', REVIEW_CACHE, build)


def reply(review_id: str, text: str) -> None:
    text = text.strip()
    if not text:
        raise PlayError('উত্তর লিখুন')
    if len(text) > 350:
        raise PlayError('উত্তর ৩৫০ অক্ষরের মধ্যে রাখুন (Google-এর সীমা)')
    _call('POST', f'{PUBLISHER}/{_pkg()}/reviews/{quote(review_id, safe="")}:reply', json={'replyText': text})
    cache.delete(f'play:reviews:{_pkg()}')


# ─── Releases ─────────────────────────────────────────────────────────────────

def releases() -> list[dict]:
    """What's live on each track. Reading needs a throwaway "edit", deleted right after."""
    def build():
        base = f'{PUBLISHER}/{_pkg()}/edits'
        edit = _call('POST', base, json={})
        try:
            tracks = _call('GET', f"{base}/{edit['id']}/tracks").get('tracks', [])
        finally:
            try:
                _call('DELETE', f"{base}/{edit['id']}")
            except PlayError:
                pass  # an unused edit expires on its own
        out = []
        for t in tracks:
            for r in t.get('releases', []):
                notes = r.get('releaseNotes') or []
                out.append({
                    'track': t.get('track', ''),
                    'name': r.get('name', ''),
                    'version_codes': r.get('versionCodes', []),
                    'status': r.get('status', ''),
                    'rollout': r.get('userFraction'),
                    'notes': next((n.get('text', '') for n in notes if n.get('language', '').startswith('bn')),
                                  notes[0].get('text', '') if notes else ''),
                })
        return out
    return _cached(f'play:releases:{_pkg()}', RELEASE_CACHE, build)


# ─── Our own numbers: what the app brings in ──────────────────────────────────

def business(from_str: str, to_str: str) -> dict:
    """App vs website from our database — no Google needed."""
    from api.models import DeviceToken, SalesOrder, User

    start = timezone.make_aware(datetime.combine(date.fromisoformat(from_str), datetime.min.time()))
    end = timezone.make_aware(datetime.combine(date.fromisoformat(to_str) + timedelta(days=1), datetime.min.time()))
    orders = SalesOrder.objects.filter(created_at__gte=start, created_at__lt=end).exclude(status__in=_CANCELLED)
    by_source = {r['source']: r for r in orders.filter(source__in=('MOBILE_APP', 'WEBSITE'))
                 .values('source').annotate(n=Count('id'), revenue=Sum('grand_total'))}

    def pair(code):
        r = by_source.get(code) or {}
        return {'orders': r.get('n', 0), 'revenue': float(r.get('revenue') or Decimal(0))}

    app, web = pair('MOBILE_APP'), pair('WEBSITE')
    daily = defaultdict(lambda: {'app': 0, 'web': 0})
    for r in orders.filter(source__in=('MOBILE_APP', 'WEBSITE')).values('created_at', 'source'):
        day = timezone.localtime(r['created_at']).date().isoformat()
        daily[day]['app' if r['source'] == 'MOBILE_APP' else 'web'] += 1
    signups = User.objects.filter(date_joined__gte=start, date_joined__lt=end, role__code='CUSTOMER')
    return {
        'app': {**app, 'aov': round(app['revenue'] / app['orders']) if app['orders'] else 0},
        'web': {**web, 'aov': round(web['revenue'] / web['orders']) if web['orders'] else 0},
        'app_share': round(app['orders'] / (app['orders'] + web['orders']) * 100, 1) if (app['orders'] + web['orders']) else None,
        'signups': signups.aggregate(app=Count('id', filter=Q(registered_via='MOBILE_APP')),
                                     web=Count('id', filter=Q(registered_via='WEBSITE'))),
        'push_devices': DeviceToken.objects.count(),
        'push_devices_logged_in': DeviceToken.objects.filter(user__isnull=False).count(),
        'daily': [{'date': d, **v} for d, v in sorted(daily.items())],
    }
