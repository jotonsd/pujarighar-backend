"""Market Demand analyzer — which Hindu religious products people in
Bangladesh look for most while few online shops sell them.

Sources, all free:
  * Google Trends (Bangladesh, last 12 months). Unofficial endpoints, so
    Google may refuse; the keyword keeps its previous numbers when it does.
    Trends only gives interest relative to the other terms in one request,
    so every request carries the same ANCHOR term and each keyword is stored
    as a ratio to it — that makes all batches comparable.
  * Google + YouTube autocomplete: what people actually type.
  * Daraz search (public listing pages): how much is on sale online.
  * Google Ads Keyword Planner export, uploaded by the admin (optional).

Opportunity score = Demand 45% + Online scarcity 40% + Festival season 15%.
Scores are worked out when read (score_rows), from the raw signals stored
on MarketKeyword, so changing a festival date or the offline mark shows at
once without a new run.
"""
import csv
import io
import json
import logging
import math
import random
import re
import threading
import time
from datetime import datetime, timedelta
from decimal import Decimal, InvalidOperation

import requests
from django.db import close_old_connections, connection
from django.db.models import DecimalField, OuterRef, Subquery, Sum, Value
from django.db.models.functions import Coalesce
from django.utils import timezone

from api.models import AdFestival, MarketDemandRun, MarketKeyword, Product, StockMovement

logger = logging.getLogger(__name__)

ANCHOR = 'রুদ্রাক্ষ + rudraksha'
BATCH = 4                      # keywords per Trends request (+ the anchor = Trends' limit of 5)
STUCK_AFTER = timedelta(hours=2)
AUTO_EVERY = timedelta(days=7)
AUTO_HOUR = 3                  # local hour the weekly refresh may start
TIMEOUT = 25
UA = ('Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 '
      '(KHTML, like Gecko) Chrome/131.0 Safari/537.36')

W_DEMAND, W_SCARCITY, W_SEASON = 0.45, 0.40, 0.15
LOW_DEMAND = 15                # demand below this → the "Low demand" list
SEASON_WINDOW = 60             # days before a festival that raise the season score
YEAR_ROUND_SEASON = 30         # items not tied to a festival

CATEGORIES = {
    'PUJA_ITEMS':     ('পূজার সামগ্রী', 'Puja items'),
    'IDOLS':          ('মূর্তি ও ছবি', 'Idols & photos'),
    'MALA_JEWELLERY': ('মালা ও শাঁখা-পলা', 'Mala & shakha-pola'),
    'INCENSE_LAMP':   ('ধূপ, প্রদীপ ও আরতি', 'Incense, lamps & aarti'),
    'UTENSILS':       ('পূজার পাত্র ও ঠাকুরঘর', 'Puja utensils & home temple'),
    'CLOTHING':       ('বস্ত্র', 'Clothing'),
    'BOOKS':          ('বই ও পঞ্জিকা', 'Books & panjika'),
    'RITUAL':         ('বিবাহ ও সংস্কার', 'Wedding & rituals'),
    'OFFERINGS':      ('নৈবেদ্য ও প্রসাদ', 'Offerings & prasad'),
    'DECOR':          ('সাজসজ্জা', 'Decoration'),
    'OTHER':          ('অন্যান্য', 'Other'),
}

FESTIVAL_KINDS = {
    'DURGA':       ('দুর্গাপূজা', 'Durga Puja'),
    'LAKSHMI':     ('লক্ষ্মীপূজা', 'Lakshmi Puja'),
    'KALI':        ('কালীপূজা ও দীপাবলি', 'Kali Puja & Diwali'),
    'BHAI_PHONTA': ('ভাইফোঁটা', 'Bhai Phonta'),
    'JAGADDHATRI': ('জগদ্ধাত্রী পূজা', 'Jagaddhatri Puja'),
    'SARASWATI':   ('সরস্বতী পূজা', 'Saraswati Puja'),
    'SHIVRATRI':   ('শিবরাত্রি', 'Shivratri'),
    'DOL':         ('দোলযাত্রা', 'Dol Jatra'),
    'BAISHAKH':    ('পয়লা বৈশাখ', 'Pohela Boishakh'),
    'RATH':        ('রথযাত্রা', 'Rath Yatra'),
    'JANMASHTAMI': ('জন্মাষ্টমী', 'Janmashtami'),
    'MANASA':      ('মনসা পূজা', 'Manasa Puja'),
    'VISHWAKARMA': ('বিশ্বকর্মা পূজা', 'Vishwakarma Puja'),
    'GANESH':      ('গণেশ চতুর্থী', 'Ganesh Chaturthi'),
}

STEP_LABELS = {
    'TRENDS':  ('Google Trends দেখছে', 'Reading Google Trends'),
    'SUGGEST': ('Google-এ মানুষ কী লেখে দেখছে', 'Reading Google suggestions'),
    'DARAZ':   ('Daraz-এ কতগুলো বিক্রি হচ্ছে দেখছে', 'Counting Daraz listings'),
}


class SourceBlocked(Exception):
    """The source refused us (rate limit / captcha) — stop asking it this run."""


def term_bn(k: MarketKeyword) -> str:
    return (k.search_bn or k.name_bn).strip()


def term_en(k: MarketKeyword) -> str:
    return (k.search_en or k.name_en).strip()


def trends_query(k: MarketKeyword) -> str:
    parts = [t for t in (term_bn(k), term_en(k).lower()) if t]
    return ' + '.join(dict.fromkeys(parts))


def _sleep(lo: float, hi: float) -> None:
    time.sleep(random.uniform(lo, hi))


def _json_after_prefix(text: str):
    """Trends answers start with ")]}'," to stop JSON hijacking."""
    i = text.find('{')
    if i < 0:
        raise ValueError('no JSON in reply')
    return json.loads(text[i:])


# ─── Google Trends ───────────────────────────────────────────────────────────

class _Trends:
    BASE = 'https://trends.google.com/trends/api'

    def __init__(self):
        self.s = requests.Session()
        self.s.headers.update({'User-Agent': UA, 'Accept-Language': 'en-US,en;q=0.9'})
        try:
            self.s.get('https://trends.google.com/trends/explore?geo=BD', timeout=TIMEOUT)
        except requests.RequestException:
            pass

    def _get(self, path: str, params: dict):
        for attempt in range(2):
            r = self.s.get(f'{self.BASE}/{path}', params={'hl': 'en-US', 'tz': '-360', **params}, timeout=TIMEOUT)
            if r.status_code == 429:
                if attempt == 0:
                    time.sleep(60)
                    continue
                raise SourceBlocked('Google Trends অনেক অনুরোধের কারণে আটকে দিয়েছে (429)')
            if r.status_code != 200:
                raise SourceBlocked(f'Google Trends উত্তর দেয়নি ({r.status_code})')
            return _json_after_prefix(r.text)
        raise SourceBlocked('Google Trends আটকে দিয়েছে')

    def batch(self, queries: list[str]) -> tuple[list[list[tuple[int, float]]], list[dict]]:
        """→ (weekly series per query as [(unix_time, value)], geo rows)."""
        req = {
            'comparisonItem': [{'keyword': q, 'geo': 'BD', 'time': 'today 12-m'} for q in queries],
            'category': 0, 'property': '',
        }
        explore = self._get('explore', {'req': json.dumps(req, ensure_ascii=False)})
        widgets = {w.get('id'): w for w in explore.get('widgets', [])}
        ts = widgets.get('TIMESERIES')
        if not ts:
            raise ValueError('no TIMESERIES widget')
        _sleep(1.5, 3)
        line = self._get('widgetdata/multiline', {
            'req': json.dumps(ts['request'], ensure_ascii=False), 'token': ts['token']})
        series = [[] for _ in queries]
        for point in line.get('default', {}).get('timelineData', []):
            values = point.get('value') or []
            for i in range(min(len(values), len(queries))):
                series[i].append((int(point.get('time', 0)), float(values[i] or 0)))
        geo_rows = []
        geo = widgets.get('GEO_MAP')
        if geo:
            _sleep(1.5, 3)
            try:
                g = self._get('widgetdata/comparedgeo', {
                    'req': json.dumps(geo['request'], ensure_ascii=False), 'token': geo['token']})
                geo_rows = g.get('default', {}).get('geoMapData', [])
            except (ValueError, requests.RequestException):
                geo_rows = []
        return series, geo_rows


def _monthly(series: list[tuple[int, float]]) -> list[dict]:
    buckets: dict[str, list[float]] = {}
    for ts, v in series:
        month = datetime.fromtimestamp(ts, tz=timezone.get_current_timezone()).strftime('%Y-%m')
        buckets.setdefault(month, []).append(v)
    return [{'month': m, 'value': round(sum(vs) / len(vs), 2)} for m, vs in sorted(buckets.items())]


def _run_trends(run: MarketDemandRun, keywords: list[MarketKeyword]) -> None:
    client = _Trends()
    for start in range(0, len(keywords), BATCH):
        chunk = keywords[start:start + BATCH]
        queries = [ANCHOR] + [trends_query(k) for k in chunk]
        try:
            series, geo_rows = client.batch(queries)
        except SourceBlocked:
            raise
        except (ValueError, KeyError, requests.RequestException) as e:
            for k in chunk:
                _source_error(k, 'trends', f'Google Trends পড়া যায়নি: {str(e)[:120]}')
            _progress(run, len(chunk))
            continue
        anchor_mean = sum(v for _, v in series[0]) / len(series[0]) if series[0] else 0
        now = timezone.now()
        for i, k in enumerate(chunk, start=1):
            values = series[i]
            mean = sum(v for _, v in values) / len(values) if values else 0
            months = _monthly(values)
            # Anchor and keyword share one scale inside a request, so the
            # ratio means the same thing in every batch. An anchor of 0 means
            # nothing in the batch had enough searches for Trends to show.
            ratio = (mean / anchor_mean) if anchor_mean > 0 else (0.0 if mean == 0 else None)
            regions = sorted(
                ({'name': r.get('geoName', ''), 'value': (r.get('value') or [0] * len(queries))[i]}
                 for r in geo_rows
                 if (r.get('hasData') or [False] * len(queries))[i] and (r.get('value') or [0] * len(queries))[i] > 0),
                key=lambda r: -r['value'])[:5]
            errors = {**k.source_errors}
            errors.pop('trends', None)
            MarketKeyword.objects.filter(pk=k.pk).update(
                trends_ratio=ratio, trends_months=months, trends_regions=regions,
                trends_at=now, source_errors=errors)
        _progress(run, len(chunk))
        _sleep(4, 8)


# ─── Google / YouTube autocomplete ───────────────────────────────────────────

def _suggestions(q: str, youtube: bool = False) -> list[str]:
    params = {'client': 'firefox', 'hl': 'bn', 'gl': 'bd', 'q': q}
    if youtube:
        params['ds'] = 'yt'
    r = requests.get('https://suggestqueries.google.com/complete/search', params=params,
                     headers={'User-Agent': UA}, timeout=TIMEOUT)
    if r.status_code == 429:
        raise SourceBlocked('Google সাজেশন আটকে দিয়েছে (429)')
    r.raise_for_status()
    data = json.loads(r.content.decode('utf-8', errors='replace'))
    return [s for s in (data[1] if len(data) > 1 else []) if isinstance(s, str)]


def _run_suggest(run: MarketDemandRun, keywords: list[MarketKeyword]) -> None:
    for k in keywords:
        found: list[str] = []
        failed = ''
        for q in dict.fromkeys(t for t in (term_bn(k), term_en(k).lower()) if t):
            for yt in (False, True):
                try:
                    found += _suggestions(q, youtube=yt)
                except SourceBlocked:
                    raise
                except (ValueError, requests.RequestException) as e:
                    failed = f'সাজেশন পড়া যায়নি: {str(e)[:120]}'
                _sleep(0.6, 1.4)
        own = {term_bn(k).lower(), term_en(k).lower()}
        related = [s for s in dict.fromkeys(x.strip() for x in found) if s and s.lower() not in own][:15]
        errors = {**k.source_errors}
        if failed and not related:
            errors['suggest'] = failed
            MarketKeyword.objects.filter(pk=k.pk).update(source_errors=errors)
        else:
            errors.pop('suggest', None)
            MarketKeyword.objects.filter(pk=k.pk).update(
                related_queries=related, suggest_at=timezone.now(), source_errors=errors)
        _progress(run, 1)


# ─── Daraz ───────────────────────────────────────────────────────────────────

def _tokens(text: str) -> list[str]:
    return [t for t in re.split(r'[\s,/\-–()]+', text.lower()) if len(t) >= 2]


def _matches(name: str, k: MarketKeyword) -> bool:
    low = name.lower()
    for term in (term_en(k), term_bn(k)):
        toks = _tokens(term)
        if toks and all(t in low for t in toks):
            return True
    return False


def _num(v) -> Decimal | None:
    try:
        return Decimal(str(v).replace(',', '').replace('৳', '').strip())
    except (InvalidOperation, ValueError):
        return None


def _daraz_search(q: str) -> dict:
    r = requests.get('https://www.daraz.com.bd/catalog/', params={'ajax': 'true', 'page': 1, 'q': q},
                     headers={'User-Agent': UA, 'Accept': 'application/json, text/plain, */*'}, timeout=TIMEOUT)
    if r.status_code in (403, 429):
        raise SourceBlocked(f'Daraz আটকে দিয়েছে ({r.status_code})')
    r.raise_for_status()
    try:
        data = r.json()
    except ValueError:
        raise SourceBlocked('Daraz যাচাই (captcha) চেয়েছে — পরে আবার চেষ্টা করুন')
    if not isinstance(data, dict) or 'mods' not in data:
        raise SourceBlocked('Daraz যাচাই (captcha) চেয়েছে — পরে আবার চেষ্টা করুন')
    return data


def daraz_stats(k: MarketKeyword, data: dict) -> dict:
    items = (data.get('mods') or {}).get('listItems') or []
    try:
        total = int(str((data.get('mainInfo') or {}).get('totalResults') or 0).replace(',', ''))
    except ValueError:
        total = len(items)
    matched = [it for it in items if _matches(str(it.get('name') or ''), k)]
    if not items:
        listings = 0
    elif total <= len(items):
        listings = len(matched)
    else:
        # Daraz pads results with loosely related items; scale the matching
        # share of the first page to the reported total.
        listings = round(total * len(matched) / len(items))
    prices = [p for p in (_num(it.get('price')) for it in matched) if p is not None and p > 0]
    reviews = [int(_num(it.get('review')) or 0) for it in matched]
    top = sorted(matched, key=lambda it: -int(_num(it.get('review')) or 0))[:5]
    url = lambda u: ('https:' + u) if str(u).startswith('//') else str(u or '')  # noqa: E731
    return {
        'daraz_listings': listings,
        'daraz_checked': len(items),
        'daraz_matched': len(matched),
        'daraz_sellers': len({str(it.get('sellerId') or it.get('sellerName') or '') for it in matched} - {''}),
        'daraz_in_stock': sum(1 for it in matched if it.get('inStock') is not False),
        'daraz_reviews': sum(reviews),
        'daraz_price_min': min(prices) if prices else None,
        'daraz_price_max': max(prices) if prices else None,
        'daraz_top': [{
            'name': str(it.get('name') or '')[:160],
            'price': str(it.get('priceShow') or it.get('price') or ''),
            'reviews': int(_num(it.get('review')) or 0),
            'rating': str(it.get('ratingScore') or ''),
            'seller': str(it.get('sellerName') or '')[:80],
            'url': url(it.get('itemUrl')),
        } for it in top],
    }


def _run_daraz(run: MarketDemandRun, keywords: list[MarketKeyword]) -> None:
    for k in keywords:
        q = term_en(k) or term_bn(k)
        errors = {**k.source_errors}
        try:
            stats = daraz_stats(k, _daraz_search(q))
            errors.pop('daraz', None)
            MarketKeyword.objects.filter(pk=k.pk).update(**stats, daraz_at=timezone.now(), source_errors=errors)
        except SourceBlocked:
            raise
        except (ValueError, requests.RequestException) as e:
            errors['daraz'] = f'Daraz পড়া যায়নি: {str(e)[:120]}'
            MarketKeyword.objects.filter(pk=k.pk).update(source_errors=errors)
        _progress(run, 1)
        _sleep(2, 4)


# ─── Keyword Planner upload ──────────────────────────────────────────────────

_RANGE = re.compile(r'([\d.,]+)\s*([KkMm]?)')


def _volume(text: str) -> tuple[int | None, int | None]:
    nums = []
    for n, unit in _RANGE.findall(text or ''):
        try:
            v = float(n.replace(',', ''))
        except ValueError:
            continue
        nums.append(int(v * {'k': 1_000, 'm': 1_000_000}.get(unit.lower(), 1)))
    if not nums:
        return None, None
    return min(nums), max(nums)


def import_planner(raw: bytes, add_new: bool = False) -> dict:
    """Google Ads → Keyword Planner → "Download keyword ideas" (CSV)."""
    text = None
    for enc in ('utf-16', 'utf-8-sig'):
        try:
            text = raw.decode(enc)
            if 'keyword' in text.lower():
                break
        except UnicodeDecodeError:
            continue
    if not text:
        raise ValueError('ফাইলটি পড়া যায়নি — Keyword Planner থেকে CSV ডাউনলোড করে দিন')
    lines = text.splitlines()
    header_at = next((i for i, l in enumerate(lines)
                      if l.lower().lstrip('\ufeff').startswith('keyword') and 'avg' in l.lower()), None)
    if header_at is None:
        raise ValueError('"Keyword" কলাম পাওয়া যায়নি — Keyword Planner-এর CSV দিন')
    body = '\n'.join(lines[header_at:])
    delim = '\t' if body.split('\n', 1)[0].count('\t') else ','
    reader = csv.DictReader(io.StringIO(body), delimiter=delim)
    vol_col = next((c for c in (reader.fieldnames or []) if 'avg' in c.lower() and 'search' in c.lower()), None)
    if not vol_col:
        raise ValueError('"Avg. monthly searches" কলাম পাওয়া যায়নি')
    kw_col = reader.fieldnames[0]

    index: dict[str, MarketKeyword] = {}
    for k in MarketKeyword.objects.all():
        for t in (k.name_bn, k.name_en, k.search_bn, k.search_en):
            if t:
                index.setdefault(t.strip().lower(), k)
    now = timezone.now()
    updated, added, unmatched = 0, 0, []
    for row in reader:
        word = (row.get(kw_col) or '').strip()
        label = (row.get(vol_col) or '').strip()
        lo, hi = _volume(label)
        if not word or lo is None:
            continue
        k = index.get(word.lower())
        if not k and add_new:
            is_bn = bool(re.search(r'[\u0980-\u09FF]', word))
            k = MarketKeyword.objects.create(
                name_bn=word[:150], name_en='' if is_bn else word[:150], category='OTHER')
            index[word.lower()] = k
            added += 1
        if not k:
            unmatched.append(word)
            continue
        MarketKeyword.objects.filter(pk=k.pk).update(
            planner_label=label[:40], planner_min=lo, planner_max=hi, planner_at=now)
        updated += 1
    return {'updated': updated, 'added': added, 'unmatched': len(unmatched), 'unmatched_sample': unmatched[:20]}


# ─── Run lifecycle ───────────────────────────────────────────────────────────

def _progress(run: MarketDemandRun, n: int) -> None:
    run.done += n
    MarketDemandRun.objects.filter(pk=run.pk).update(done=run.done, updated_at=timezone.now())


def _source_error(k: MarketKeyword, source: str, msg: str) -> None:
    errors = {**k.source_errors, source: msg}
    MarketKeyword.objects.filter(pk=k.pk).update(source_errors=errors)


def _set_step(run: MarketDemandRun, step: str) -> None:
    run.step = step
    MarketDemandRun.objects.filter(pk=run.pk).update(step=step, updated_at=timezone.now())


def run(pk) -> None:
    job = MarketDemandRun.objects.filter(pk=pk).first()
    if not job:
        return
    keywords = list(MarketKeyword.objects.filter(is_active=True).order_by('created_at'))
    job.total = len(keywords) * 3
    job.done = 0
    MarketDemandRun.objects.filter(pk=pk).update(total=job.total, done=0)
    warnings: list[str] = []
    error = ''
    try:
        for step, fn in (('TRENDS', _run_trends), ('SUGGEST', _run_suggest), ('DARAZ', _run_daraz)):
            _set_step(job, step)
            before = job.done
            try:
                # Each step reads fresh rows: the previous step changed source_errors.
                fresh = list(MarketKeyword.objects.filter(pk__in=[k.pk for k in keywords]).order_by('created_at'))
                fn(job, fresh)
            except SourceBlocked as e:
                warnings.append(str(e))
                # Count the skipped work so the bar still reaches the end.
                _progress(job, len(keywords) - (job.done - before))
    except Exception as e:  # noqa: BLE001
        logger.error(f'Market demand run {pk} failed: {e}', exc_info=True)
        error = 'বিশ্লেষণ মাঝপথে থেমে গেছে — আবার চালান'
    status = MarketDemandRun.STATUS_FAILED if error or len(warnings) == 3 else MarketDemandRun.STATUS_DONE
    if len(warnings) == 3 and not error:
        error = 'সব উৎস আটকে দিয়েছে — কয়েক ঘণ্টা পরে আবার চালান'
    MarketDemandRun.objects.filter(pk=pk).update(
        status=status, error=error, warnings=warnings, step='', detail='',
        finished_at=timezone.now(), updated_at=timezone.now())


def fail_stuck() -> None:
    """A run cut off by a server restart (deploy) would otherwise spin forever."""
    MarketDemandRun.objects.filter(
        status=MarketDemandRun.STATUS_RUNNING, updated_at__lt=timezone.now() - timedelta(minutes=20),
    ).update(status=MarketDemandRun.STATUS_FAILED, finished_at=timezone.now(),
             error='মাঝপথে থেমে গেছে (সার্ভার রিস্টার্ট) — আবার চালান')


_start_lock = threading.Lock()


def start(user=None, auto: bool = False) -> MarketDemandRun | None:
    """None when a run is already going."""
    with _start_lock:
        fail_stuck()
        if MarketDemandRun.objects.filter(status=MarketDemandRun.STATUS_RUNNING).exists():
            return None
        job = MarketDemandRun.objects.create(started_by=user, is_auto=auto)

    def _run():
        close_old_connections()
        try:
            run(job.pk)
        finally:
            connection.close()
    threading.Thread(target=_run, name='market-demand', daemon=True).start()
    return job


def run_soon() -> None:
    """Heartbeat tick (api/health.py): weekly refresh at AUTO_HOUR, only once
    the admin has run it by hand at least once."""
    now = timezone.localtime()
    if now.hour != AUTO_HOUR:
        return
    last = MarketDemandRun.objects.order_by('-created_at').first()
    if not last or timezone.now() - last.created_at < AUTO_EVERY:
        return
    if not MarketDemandRun.objects.filter(is_auto=False).exists():
        return
    start(auto=True)


# ─── Scoring (on read) ───────────────────────────────────────────────────────

def _clamp(v: float) -> float:
    return max(0.0, min(100.0, v))


def _demand(k: MarketKeyword, max_ratio: float) -> float | None:
    parts: list[tuple[float, float]] = []
    if k.trends_ratio is not None:
        t = 0.0 if k.trends_ratio <= 0 or max_ratio <= 0 else _clamp(
            50 * math.log10(1 + 99 * k.trends_ratio / max_ratio))
        parts.append((t, 0.45 if k.planner_max else 0.75))
    if k.planner_max:
        mid = ((k.planner_min or 0) + k.planner_max) / 2 or k.planner_max
        parts.append((_clamp(20 * math.log10(max(mid, 1))), 0.40))   # 10 → 20, 1K → 60, 100K → 100
    if k.suggest_at:
        parts.append((_clamp(len(k.related_queries) * 100 / 15), 0.15 if k.planner_max else 0.25))
    if not parts:
        return None
    weight = sum(w for _, w in parts)
    return sum(v * w for v, w in parts) / weight


OFFLINE_SCARCITY = {'EASY': 0, 'RARE': 70, 'NONE': 100}


def availability(k: MarketKeyword) -> str:
    if k.daraz_at is None:
        return ''
    n = k.daraz_listings or 0
    if n == 0:
        return 'NONE'
    if n <= 5 or (k.daraz_sellers or 0) <= 2 or (k.daraz_matched and not k.daraz_in_stock):
        return 'RARE'
    if n <= 30:
        return 'SOME'
    return 'PLENTY'


def _scarcity(k: MarketKeyword) -> float | None:
    if k.daraz_at is None:
        online = None
    else:
        n = k.daraz_listings or 0
        online = 100.0 if n == 0 else _clamp(100 * (1 - math.log10(n + 1) / math.log10(501)))
        if n and (k.daraz_sellers or 0) <= 2:
            online = max(online, 70.0)
        if k.daraz_matched and (k.daraz_in_stock or 0) / k.daraz_matched < 0.5:
            online += (100 - online) * 0.3
    offline = OFFLINE_SCARCITY.get(k.offline_availability)
    if online is None:
        return None if offline is None else float(offline)
    return online if offline is None else 0.75 * online + 0.25 * offline


def _festival_index(today) -> dict[str, list]:
    out: dict[str, list] = {}
    for f in AdFestival.objects.filter(date__gte=today, date__lte=today + timedelta(days=366)).exclude(kind=''):
        out.setdefault(f.kind, []).append(f)
    return out


def _season(k: MarketKeyword, fests: dict, today) -> tuple[float, dict | None]:
    upcoming = sorted((f for kind in (k.festival_kinds or []) for f in fests.get(kind, [])), key=lambda f: f.date)
    nxt = upcoming[0] if upcoming else None
    info = {'name_bn': nxt.name_bn, 'name_en': nxt.name_en, 'date': nxt.date.isoformat(),
            'days': (nxt.date - today).days} if nxt else None
    if not k.festival_kinds:
        score = float(YEAR_ROUND_SEASON)
    else:
        score = _clamp(100 * (1 - info['days'] / SEASON_WINDOW)) if info and info['days'] <= SEASON_WINDOW else 0.0
    # Trends' own peak months count too (e.g. a peak Google sees every October).
    peaks = peak_months(k)
    this_m, next_m = today.month, today.month % 12 + 1
    if peaks and (this_m in peaks or next_m in peaks):
        score = max(score, 60.0)
    return score, info


def peak_months(k: MarketKeyword) -> list[int]:
    months = k.trends_months or []
    vals = [m['value'] for m in months]
    if len(vals) < 6 or not any(vals):
        return []
    mean = sum(vals) / len(vals)
    ranked = sorted(months, key=lambda m: -m['value'])[:2]
    return [int(m['month'][5:7]) for m in ranked if m['value'] >= mean * 1.3 and m['value'] > 0]


def trend_direction(k: MarketKeyword) -> str:
    vals = [m['value'] for m in (k.trends_months or [])]
    if len(vals) < 6 or not any(vals):
        return ''
    half = len(vals) // 2
    a, b = sum(vals[:half]) / half, sum(vals[half:]) / (len(vals) - half)
    if a == 0:
        return 'UP' if b > 0 else 'FLAT'
    change = (b - a) / a
    return 'UP' if change > 0.15 else 'DOWN' if change < -0.15 else 'FLAT'


def _product_index() -> list[dict]:
    stock_sq = (StockMovement.objects.filter(product=OuterRef('pk')).values('product')
                .annotate(v=Sum('quantity')).values('v'))
    qs = Product.objects.filter(is_active=True).annotate(stock=Coalesce(
        Subquery(stock_sq, output_field=DecimalField(max_digits=12, decimal_places=3)),
        Value(Decimal('0'), output_field=DecimalField(max_digits=12, decimal_places=3)),
    )).values('id', 'name_bn', 'name_en', 'slug', 'stock')
    return [{**p, 'bn': (p['name_bn'] or '').lower(), 'en': (p['name_en'] or '').lower()} for p in qs]


def _own_products(k: MarketKeyword, products: list[dict]) -> list[dict]:
    needles_bn = {t.lower() for t in (k.name_bn, k.search_bn) if t}
    needles_en = {t.lower() for t in (k.name_en, k.search_en) if t}
    hits = [p for p in products
            if any(n in p['bn'] for n in needles_bn) or any(n in p['en'] for n in needles_en)]
    return [{'id': p['id'], 'name_bn': p['name_bn'], 'name_en': p['name_en'], 'slug': p['slug'],
             'stock': float(p['stock'])} for p in hits[:5]]


def _suggestion(low: bool, own: str, score: int | None, festival: dict | None) -> str:
    if low:
        return 'SKIP'
    if own == 'OUT_OF_STOCK':
        return 'RESTOCK'
    if own == 'IN_STOCK':
        return 'STOCK_FESTIVAL' if festival and festival['days'] <= 45 else 'STRONG'
    return 'ADD_NOW' if (score or 0) >= 55 else 'CONSIDER'


def score_rows(keywords: list[MarketKeyword]) -> list[dict]:
    today = timezone.localdate()
    fests = _festival_index(today)
    products = _product_index()
    ratios = [k.trends_ratio for k in keywords if k.trends_ratio]
    max_ratio = max(ratios) if ratios else 0.0
    rows = []
    for k in keywords:
        demand = _demand(k, max_ratio)
        scarcity = _scarcity(k)
        season, festival = _season(k, fests, today)
        analyzed = demand is not None or scarcity is not None
        low = demand is not None and demand < LOW_DEMAND
        score = None
        if analyzed:
            # A missing source counts as the middle, so it neither lifts nor sinks the row.
            score = round(W_DEMAND * (demand if demand is not None else 50)
                          + W_SCARCITY * (scarcity if scarcity is not None else 50)
                          + W_SEASON * season)
        own = _own_products(k, products)
        own_status = 'NONE' if not own else ('IN_STOCK' if any(p['stock'] > 0 for p in own) else 'OUT_OF_STOCK')
        rows.append({
            'id': str(k.id),
            'name_bn': k.name_bn, 'name_en': k.name_en, 'category': k.category,
            'search_bn': k.search_bn, 'search_en': k.search_en,
            'festival_kinds': k.festival_kinds, 'offline_availability': k.offline_availability,
            'is_active': k.is_active,
            'score': score,
            'demand_score': None if demand is None else round(demand),
            'scarcity_score': None if scarcity is None else round(scarcity),
            'season_score': round(season),
            'is_low_demand': low,
            'popularity': None if k.trends_ratio is None or max_ratio <= 0 else round(_clamp(100 * k.trends_ratio / max_ratio)),
            'trends_ratio': k.trends_ratio,
            'trend': trend_direction(k),
            'trends_months': k.trends_months,
            'peak_months': peak_months(k),
            'regions': k.trends_regions,
            'related_queries': k.related_queries,
            'planner_label': k.planner_label,
            'planner_min': k.planner_min, 'planner_max': k.planner_max,
            'next_festival': festival,
            'daraz_listings': k.daraz_listings, 'daraz_sellers': k.daraz_sellers,
            'daraz_matched': k.daraz_matched, 'daraz_checked': k.daraz_checked,
            'daraz_in_stock': k.daraz_in_stock, 'daraz_reviews': k.daraz_reviews,
            'daraz_price_min': None if k.daraz_price_min is None else float(k.daraz_price_min),
            'daraz_price_max': None if k.daraz_price_max is None else float(k.daraz_price_max),
            'daraz_top': k.daraz_top,
            'availability': availability(k),
            'competition': {'': '', 'NONE': 'LOW', 'RARE': 'LOW', 'SOME': 'MEDIUM', 'PLENTY': 'HIGH'}[availability(k)],
            'own_status': own_status,
            'own_products': own,
            'suggestion': _suggestion(low, own_status, score, festival) if analyzed else '',
            'source_errors': k.source_errors,
            'analyzed_at': max((d for d in (k.trends_at, k.suggest_at, k.daraz_at) if d), default=None),
        })
    return rows
