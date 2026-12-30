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
  * AI (Gemini + Google Search; plain Gemini / Agnes as fallback) — first
    step of every run: the 100 Hindu religious products Bangladesh searches
    for and buys most. Every source above then measures those products.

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
    'AI_LIST': ('AI বাংলাদেশে সবচেয়ে বেশি খোঁজা ১০০টি পূজার পণ্যের তালিকা করছে', 'AI is listing the 100 most-searched puja products'),
    'TRENDS':  ('Google Trends দেখছে', 'Reading Google Trends'),
    'SUGGEST': ('Google-এ মানুষ কী লেখে দেখছে', 'Reading Google suggestions'),
    'DARAZ':   ('Daraz-এ কতগুলো বিক্রি হচ্ছে দেখছে', 'Counting Daraz listings'),
}


class RunStopped(Exception):
    """The admin pressed Stop — the run's row is no longer RUNNING."""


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


    def related(self, query: str) -> tuple[list[dict], list[dict]]:
        """Bangladesh's top and rising searches around one term (last 12 months)."""
        req = {'comparisonItem': [{'keyword': query, 'geo': 'BD', 'time': 'today 12-m'}], 'category': 0, 'property': ''}
        explore = self._get('explore', {'req': json.dumps(req, ensure_ascii=False)})
        widget = next((w for w in explore.get('widgets', []) if str(w.get('id', '')).startswith('RELATED_QUERIES')), None)
        if not widget:
            return [], []
        _sleep(1.5, 3)
        data = self._get('widgetdata/relatedsearches', {
            'req': json.dumps(widget['request'], ensure_ascii=False), 'token': widget['token']})
        lists = data.get('default', {}).get('rankedList', [])
        pick = lambda i: [{'query': x.get('query', ''), 'value': x.get('value', 0),  # noqa: E731
                           'label': x.get('formattedValue', '')}
                          for x in (lists[i].get('rankedKeyword', []) if len(lists) > i else [])]
        return pick(0), pick(1)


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


_CASE_ENDINGS = ('র', 'ের', 'এর', 'য়', 'য়ের', 'তে', 'কে', 'টি', 'টা', 's', 'es')


def has_term(text: str, term: str) -> bool:
    """Whole-word match: "আলতার দাম" has "আলতা", "আলতাফ হোসেন" doesn't."""
    words = _norm_text(text).split()
    want = _norm_text(term).split()
    if not want:
        return False
    for i in range(len(words) - len(want) + 1):
        ok = True
        for j, w in enumerate(want):
            got = words[i + j]
            if got != w and not (got.startswith(w) and got[len(w):] in _CASE_ENDINGS):
                ok = False
                break
        if ok:
            return True
    return False


def buying_suggestions(k: MarketKeyword, raw: list[tuple[str, str]]) -> list[str]:
    """Keeps only suggestions that name this product as a whole word and pass
    the junk filter (songs, names, places, questions, long lyric lines), and
    only buying searches — price, online, where to buy."""
    out = []
    for term, sug in raw:
        sug = sug.strip()
        if not sug or len(sug.split()) > 7 or not has_term(sug, term):
            continue
        core, intent = clean_query(sug)
        if core and intent and sug not in out:
            out.append(sug)
    return out[:12]


def _run_suggest(run: MarketDemandRun, keywords: list[MarketKeyword]) -> None:
    """How people search to BUY each product: Google autocomplete for
    "<name> দাম" and "<english> price", filtered (see buying_suggestions)."""
    for k in keywords:
        raw: list[tuple[str, str]] = []
        failed = ''
        asks = []
        if term_bn(k):
            asks.append((term_bn(k), f'{term_bn(k)} দাম'))
        if term_en(k) and term_en(k).lower() != term_bn(k).lower():
            asks.append((term_en(k), f'{term_en(k).lower()} price'))
        elif term_en(k):
            asks.append((term_en(k), f'{term_en(k).lower()} price'))
        for term, q in asks:
            try:
                raw += [(term, x) for x in _suggestions(q)]
            except SourceBlocked:
                raise
            except (ValueError, requests.RequestException) as e:
                failed = f'সাজেশন পড়া যায়নি: {str(e)[:120]}'
            _sleep(0.6, 1.4)
        related = buying_suggestions(k, raw)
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


# Sellers word the same thing differently: "Radha Krishna Idol" is listed as
# "... Statue" or "... Murti Showpiece". Any word of a group stands for all.
_SYNONYMS = [
    {'idol', 'murti', 'murthi', 'statue', 'showpiece', 'sculpture', 'figure', 'figurine', 'moorti'},
    {'book', 'boi', 'books'},
    {'saree', 'sari', 'shari'},
    {'frame', 'photo', 'picture', 'poster'},
    {'diya', 'prodip', 'pradip', 'lamp', 'deepak', 'deep', 'pradeep'},
    {'incense', 'agarbatti', 'agarbati', 'dhoop', 'dhup', 'dhoopkathi'},
    {'shankha', 'shankh', 'conch', 'shakh', 'sankha'},
    {'bell', 'ghanta', 'ghonta'},
    {'plate', 'thala', 'thali', 'thal'},
    {'mala', 'rosary', 'jaap', 'japa', 'beads'},
    {'sindoor', 'sindur', 'sidur', 'vermilion'},
    {'altar', 'singhasan', 'simhasan', 'throne', 'asan', 'asana'},
    {'temple', 'mandir', 'mondir'},
    {'kalash', 'kolosh', 'kalas', 'ghat', 'ghot'},
    {'dhoti', 'dhuti'}, {'panjabi', 'punjabi', 'kurta'},
    {'krishna', 'krisna', 'krishno', 'gopal', 'kanha'}, {'lakshmi', 'laxmi', 'lokkhi', 'lakhmi'},
    {'saraswati', 'saraswathi', 'sarasvati', 'swaraswati'}, {'ganesh', 'ganesha', 'ganpati', 'ganapati'},
    {'shiva', 'shiv', 'mahadev'}, {'shivling', 'shivlinga', 'shivalinga', 'lingam'},
]
_SYN = {w: g for g in _SYNONYMS for w in g}


def _match_terms(k: MarketKeyword) -> list[str]:
    alt = (k.discovery or {}).get('alt_en') or []
    return [t for t in (term_en(k), term_bn(k), *[str(a) for a in alt]) if t]


def _matches(name: str, k: MarketKeyword) -> bool:
    low = name.lower()
    words = set(_tokens(low))
    for term in _match_terms(k):
        toks = _tokens(term)
        if toks and all(t in low or (t in _SYN and words & _SYN[t]) for t in toks):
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
        q = term_en(k)
        errors = {**k.source_errors}
        if not q:
            # Daraz titles are English; a Bangla-only search would wrongly look "not available".
            errors['daraz'] = 'ইংরেজি নাম নেই — Keyword List-এ ইংরেজি নাম দিলে Daraz-এ মেলানো হবে'
            MarketKeyword.objects.filter(pk=k.pk).update(source_errors=errors)
            _progress(run, 1)
            continue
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


# ─── Step 1: AI lists the 100 products ───────────────────────────────────────
#
# Gemini with Google Search lists the Hindu religious products people in
# Bangladesh search for and buy most. Those become the run's keywords
# (source AI); Trends, suggestions and Daraz then measure each of them.
# Keywords the admin added (MANUAL / PLANNER) always stay in the run.

AI_LIST_SIZE = 100

# Cut off (and remember as buying intent).
_INTENT = [
    'কোথায় পাওয়া যায়', 'কোথায় পাবো', 'where to buy', 'price in bangladesh', 'price in bd', 'in bangladesh',
    'দাম কত', 'দাম', 'মূল্য', 'price', 'prices', 'rate', 'online', 'অনলাইন', 'buy', 'কিনুন', 'কিনতে',
    'kinun', 'shop', 'শপ', 'দোকান', 'near me', 'bd', 'bangladesh', 'বাংলাদেশ', 'daraz', 'ঢাকা', 'dhaka',
    'sale', 'cheap', 'wholesale', 'পাইকারি', 'কত টাকা', 'টাকা', 'কিনব', 'অর্ডার', 'order', 'home delivery',
    'হোম ডেলিভারি',
]
_INTENT_SET = {w for w in _INTENT if ' ' not in w}
# Drop the whole search: it's about something other than buying a product.
_EXCLUDE = {
    'গান', 'song', 'songs', 'video', 'ভিডিও', 'mp3', 'lyrics', 'লিরিক্স', 'status', 'স্ট্যাটাস', 'wish', 'wishes',
    'শুভেচ্ছা', 'sms', 'এসএমএস', 'caption', 'ক্যাপশন', 'kobe', 'কবে', 'date', 'তারিখ', 'time', 'সময়', 'সূচি',
    'schedule', 'mantra', 'মন্ত্র', 'রচনা', 'essay', 'paragraph', 'ছুটি', 'holiday', 'vacation', 'wallpaper', 'pic',
    'pics', 'image', 'images', 'png', 'hd', 'drawing', 'আঁকা', 'dj', 'remix', 'natok', 'নাটক', 'movie', 'cartoon',
    'কার্টুন', 'quiz', 'history', 'ইতিহাস', 'meaning', 'অর্থ', 'কি', 'কী', 'কেন', 'why', 'what', 'how', 'কিভাবে',
    'কীভাবে', 'news', 'খবর', 'live', 'লাইভ', 'viral', 'ভাইরাল', 'kolkata', 'কলকাতা', 'india', 'ভারত', 'pdf', 'app',
    'game', 'নিয়ম', 'niyom', 'বিধি', 'vidhi', 'list', 'তালিকা', 'ফর্দ', 'mandap', 'মণ্ডপ', 'pandal', 'প্যান্ডেল',
    'কবিতা', 'kobita', 'poem', 'quotes', 'উক্তি', 'ছন্দ', 'chhondo', 'story', 'গল্প', 'golpo', 'tiktok', 'reels',
    'download', 'ডাউনলোড', 'calendar', 'ক্যালেন্ডার', 'কত তারিখ', 'muhurat', 'মুহূর্ত', 'tithi', 'তিথি', 'nimontron',
    'invitation', 'card', 'কার্ড', 'logo', 'banner', 'ব্যানার', 'poster', 'পোস্টার', 'gif', 'emoji', 'sticker pack',
    'facebook', 'youtube', 'whatsapp', 'হিন্দু ধর্ম', 'ধর্ম', 'dharma', 'religion', 'জন্মদিন', 'birthday',
    'abhinandan', 'অভিনন্দন', 'shubheccha', 'subhechha', 'greetings', 'message', 'মেসেজ', 'বাণী', 'পোস্ট', 'post',
    'ছবি', 'photo', 'photos', 'picture', 'dp', 'pp', 'ডিপি', 'ডিজাইন', 'design', 'designs', 'নাচ', 'dance', 'হোসেন',
    'কন্যা', 'উদ্যান', 'জাতীয়', 'রিপোর্ট', 'report', 'ফড়িং', 'holidays', 'chuti', 'chhuti', 'ছুটির',
    'বন্ধ', 'actress', 'actor', 'hegde', 'serial', 'সিরিয়াল', 'episode', 'biryani', 'restaurant', 'hotel',
}
# A search made only of these words names an event or a god, not a thing to buy.
_GENERIC = {
    'পূজা', 'পূজার', 'পুজা', 'পুজার', 'puja', 'pooja', 'pujar', 'poojar', 'ঠাকুর', 'ঠাকুরের', 'হিন্দু', 'hindu',
    'মা', 'মায়ের', 'দেবী', 'দেবীর', 'শুভ', 'happy', 'জয়', 'শ্রী', 'শ্রীশ্রী', 'sri', 'shri', 'ঘরের', 'ঘর',
    'দুর্গা', 'দুর্গার', 'durga', 'কালী', 'কালীর', 'kali', 'লক্ষ্মী', 'লক্ষ্মীর', 'lakshmi', 'laxmi', 'সরস্বতী',
    'সরস্বতীর', 'saraswati', 'গোপাল', 'গোপালের', 'gopal', 'শিব', 'শিবের', 'shiva', 'shiv', 'কৃষ্ণ', 'কৃষ্ণের',
    'krishna', 'radha', 'রাধা', 'রাধাকৃষ্ণ', 'রাধাকৃষ্ণের', 'জগন্নাথ', 'জগন্নাথের', 'jagannath', 'গণেশ', 'গণেশের',
    'ganesh', 'বিয়ের', 'বিয়ে', 'wedding', 'biye', 'দোল', 'রথ', 'rath', 'জন্মাষ্টমী', 'janmashtami', 'শিবরাত্রি',
    'দীপাবলি', 'diwali', 'নবরাত্রি', 'navratri', 'মহালয়া', 'mahalaya', 'অষ্টমী', 'নবমী', 'দশমী', 'সপ্তমী', 'ষষ্ঠী',
    'items', 'item', 'জিনিস', 'সামগ্রী', 'the', 'for', 'of', 'and', 'er', 'in', 'ও', 'এর', 'কে', 'থেকে', 'সব',
    'ki', 'ka', 'ke', 'new', 'নতুন', 'best', 'সেরা', 'special',
}
_CATEGORY_HINTS = [
    ('IDOLS', ['মূর্তি', 'প্রতিমা', 'idol', 'murti', 'statue', 'ছবি', 'photo', 'frame', 'সিংহাসন', 'singhasan', 'মুকুট', 'mukut', 'jhula', 'দোলনা', 'গোপালের', 'gopal']),
    ('MALA_JEWELLERY', ['মালা', 'mala', 'শাঁখা', 'shakha', 'পলা', 'pola', 'রুদ্রাক্ষ', 'rudraksha', 'bala', 'বালা', 'চুড়ি', 'churi', 'লোহা', 'kavach', 'কবচ', 'আংটি', 'ring', 'tabiz']),
    ('INCENSE_LAMP', ['ধূপ', 'dhoop', 'agarbatti', 'প্রদীপ', 'diya', 'deep', 'pradip', 'ধুনুচি', 'dhunuchi', 'শঙ্খ', 'shankh', 'ঘণ্টা', 'bell', 'কর্পূর', 'camphor', 'আরতি', 'aarti']),
    ('UTENSILS', ['থালা', 'thala', 'thali', 'ঘট', 'ghat', 'কলস', 'kalash', 'পাত্র', 'plate', 'মন্দির', 'mandir', 'temple', 'কোশা', 'kosha', 'চৌকি', 'আসন', 'asan', 'pot', 'glass', 'বাটি', 'ঝাঁপি', 'jhapi']),
    ('CLOTHING', ['শাড়ি', 'saree', 'sari', 'ধুতি', 'dhoti', 'পাঞ্জাবি', 'panjabi', 'punjabi', 'kurta', 'ফতুয়া', 'নামাবলী', 'গামছা', 'lehenga', 'জামা', 'frock', 'cloth', 'kapor', 'কাপড়', 'dress', 'পোশাক', 'collection', 'কালেকশন']),
    ('BOOKS', ['বই', 'book', 'পঞ্জিকা', 'panjika', 'গীতা', 'gita', 'পাঁচালী', 'panchali', 'রামায়ণ', 'মহাভারত', 'চণ্ডী', 'chandi']),
    ('RITUAL', ['টোপর', 'topor', 'পিঁড়ি', 'ডালা', 'dala', 'তত্ত্ব', 'tatto', 'শ্রাদ্ধ', 'shraddha', 'অন্নপ্রাশন', 'উপনয়ন', 'বরণ', 'কুলো', 'gaye holud', 'হলুদ']),
    ('OFFERINGS', ['ভোগ', 'bhog', 'প্রসাদ', 'prasad', 'মিষ্টি', 'misti', 'sweet', 'নাড়ু', 'naru', 'বাতাসা', 'নকুল', 'খই', 'ফল', 'fruit', 'মিছরি']),
    ('DECOR', ['সাজ', 'decoration', 'decor', 'আলপনা', 'alpana', 'rangoli', 'রঙ্গোলি', 'তোরণ', 'toran', 'light', 'লাইট', 'ফুল', 'flower', 'phool', 'sticker', 'স্টিকার', 'ঝাড়বাতি']),
    ('PUJA_ITEMS', ['সিঁদুর', 'sindoor', 'sindur', 'আলতা', 'alta', 'চন্দন', 'chandan', 'গঙ্গাজল', 'পৈতে', 'poite', 'শিবলিঙ্গ', 'shivling', 'বেলপাতা', 'কুমকুম', 'kumkum', 'আবির', 'abir', 'gulal', 'হোম', 'havan']),
]


def _norm_text(text: str) -> str:
    t = text.lower().replace('পুজা', 'পূজা').replace('পুজার', 'পূজার')
    t = re.sub(r'[\d০-৯]+', ' ', t)            # years and counts: "2026", "২০২৬"
    t = re.sub(r'[^\w\u0980-\u09ff\s]', ' ', t)
    return re.sub(r'\s+', ' ', t).strip()


_SAME = {'pujar': 'puja', 'pooja': 'puja', 'poojar': 'puja', 'পূজার': 'পূজা', 'ঠাকুরের': 'ঠাকুর'}


def _key(text: str) -> str:
    """Match key: "pujar dress" and "Puja Dress" are the same search."""
    return ''.join(_SAME.get(w, w) for w in _norm_text(text).split())


def clean_query(raw: str) -> tuple[str | None, bool]:
    """→ (product core, buying intent) or (None, …) when it isn't a product search."""
    t = _norm_text(raw)
    intent = False
    for phrase in sorted((w for w in _INTENT if ' ' in w), key=len, reverse=True):
        if phrase in t:
            t = t.replace(phrase, ' ')
            intent = True
    words = t.split()
    if any(w in _EXCLUDE for w in words) or any(p in t for p in _EXCLUDE if ' ' in p):
        return None, intent
    kept = []
    for w in words:
        if w in _INTENT_SET:
            intent = True
        else:
            kept.append(w)
    if not kept or len(kept) > 5 or all(w in _GENERIC for w in kept):
        return None, intent
    core = ' '.join(kept)
    if len(core) < 3:
        return None, intent
    return core, intent


def guess_category(text: str) -> str:
    low = text.lower()
    for cat, hints in _CATEGORY_HINTS:
        if any(h in low for h in hints):
            return cat
    return 'OTHER'


def _ai_products_prompt() -> str:
    cats = ', '.join(CATEGORIES)
    kinds = ', '.join(FESTIVAL_KINDS)
    return f"""Search the web (Google Bangladesh, Daraz, Facebook shops, Bangladeshi news and puja-market reports)
and list the {AI_LIST_SIZE} Hindu religious products that people in BANGLADESH search for and buy the most —
for daily puja, the home shrine (ঠাকুরঘর), Hindu festivals (Durga, Kali, Lakshmi, Saraswati puja, Janmashtami,
Rath Yatra, Shivratri ...), Hindu weddings and rituals (shakha-pola, topor, annaprashan, shraddha, upanayan ...).

Rules:
- Physical products a shop can sell. Be specific ("পিতলের পঞ্চপ্রদীপ", not "puja items").
- Only things tied to Hindu worship or ritual. No general clothing, gold jewellery, food or decoration
  unless it is made for puja/ritual (e.g. "পূজার ধুতি", "লাল পাড় সাদা শাড়ি", "শাঁখা পলা" are fine).
- No people, books' authors, places, temples, events or services.
- Most searched first.

For each give: bn = Bengali name as Bangladeshi buyers search it, en = English name as a seller would title
it on Daraz, alt_en = 1-3 other English words sellers use (e.g. ["murti", "statue"]), category (one of: {cats}),
festivals (codes from: {kinds}; empty if used all year), why = one short line on the demand in Bangladesh.

Reply with JSON only:
{{"products": [{{"bn": "রাধাকৃষ্ণ মূর্তি", "en": "Radha Krishna Idol", "alt_en": ["Radha Krishna Murti", "Radha Krishna Statue"],
  "category": "IDOLS", "festivals": ["JANMASHTAMI"], "why": "..."}}]}}"""


def _name_key(text: str) -> str:
    """Like _key but keeps numbers: "১ মুখী রুদ্রাক্ষ" and "৫ মুখী রুদ্রাক্ষ" are different products."""
    t = re.sub(r'[^\w\u0980-\u09ff]+', ' ', text.lower().replace('পুজা', 'পূজা'))
    return ''.join(_SAME.get(w, w) for w in t.split())


def _parse_ai_products(text: str) -> list[dict]:
    from api.services.blog_ai_service import _json
    data = _json(text)
    out, seen = [], set()
    for p in data.get('products') or [] if isinstance(data, dict) else []:
        if not isinstance(p, dict):
            continue
        bn = str(p.get('bn') or '').strip()[:150]
        en = str(p.get('en') or '').strip()[:150]
        if not bn and not en:
            continue
        key = _name_key(en or bn)
        if key in seen or (bn and _name_key(bn) in seen):
            continue
        seen.update(x for x in (key, _name_key(bn) if bn else '') if x)
        cat = str(p.get('category') or '').upper()
        alt = [str(a).strip()[:80] for a in (p.get('alt_en') or []) if str(a).strip()][:3]
        out.append({
            'bn': bn or en, 'en': en,
            'alt_en': alt,
            'category': cat if cat in CATEGORIES else guess_category(f'{bn} {en}'),
            'festivals': [f for f in (str(x).upper() for x in (p.get('festivals') or [])) if f in FESTIVAL_KINDS],
            'why': str(p.get('why') or '').strip()[:200],
        })
        if len(out) >= AI_LIST_SIZE:
            break
    return out


def _ai_list(run: MarketDemandRun) -> list[str]:
    """Asks AI for the top products and makes them this run's keywords. Returns warnings."""
    from api.services.blog_ai_service import BlogAiError, _gemini
    found: list[dict] = []
    warn = ''
    try:
        found = _parse_ai_products(_gemini(_ai_products_prompt(), search=True, temperature=0.2))
    except BlogAiError as e:
        warn = str(e)
    if len(found) < 20:
        # Google Search grounding has a small free quota — ask without it
        # (Gemini, then Agnes) from what the model already knows.
        _check_stop(run)
        try:
            found = _parse_ai_products(_gemini(_ai_products_prompt(), as_json=True, temperature=0.2)) or found
        except BlogAiError as e:
            warn = str(e)
    _check_stop(run)
    if not found:
        return [f'AI পণ্যের তালিকা দিতে পারেনি ({warn or "ফাঁকা উত্তর"}) — আগের তালিকা দিয়েই বিশ্লেষণ চলছে']

    existing: dict[str, MarketKeyword] = {}
    for k in MarketKeyword.objects.all():
        for t in (k.name_bn, k.name_en, k.search_bn, k.search_en):
            if t:
                existing.setdefault(_name_key(t), k)
    now = timezone.now().isoformat()
    in_list: set = set()
    for rank, p in enumerate(found, 1):
        info = {'ai_rank': rank, 'why': p['why'], 'alt_en': p['alt_en'], 'seen_at': now}
        k = next((existing[x] for x in (_name_key(p['bn']), _name_key(p['en']) if p['en'] else '') if x and x in existing), None)
        if k and k.pk in in_list:
            continue
        if k:
            fields = {'discovery': info, 'is_active': True}
            if k.source in ('AI', 'GOOGLE', 'STARTER'):
                # Ours to rename; the admin's own rows keep their names.
                fields.update(source='AI', name_bn=p['bn'], name_en=p['en'] or k.name_en,
                              category=p['category'], festival_kinds=p['festivals'] or k.festival_kinds)
            MarketKeyword.objects.filter(pk=k.pk).update(**fields, updated_at=timezone.now())
        else:
            k = MarketKeyword.objects.create(
                name_bn=p['bn'], name_en=p['en'], category=p['category'],
                festival_kinds=p['festivals'], source='AI', discovery=info)
        for x in (_name_key(p['bn']), _name_key(p['en']) if p['en'] else ''):
            if x:
                existing[x] = k
        in_list.add(k.pk)
    # Last run's list and the old search-found rows give way to the new list,
    # unless the admin marked them offline (then they're the admin's now).
    removed = MarketKeyword.objects.filter(source__in=['AI', 'GOOGLE', 'STARTER'], offline_availability='') \
        .exclude(pk__in=in_list).delete()[0]
    MarketDemandRun.objects.filter(pk=run.pk).update(detail=str(len(in_list)), updated_at=timezone.now())
    out = [f'AI {len(found)}টির বেশি পণ্য দেয়নি'] if len(found) < AI_LIST_SIZE * 0.8 else []
    if removed:
        logger.info(f'Market demand: {removed} keywords off the new AI list removed')
    return out


# ─── Festival calendar, filled by itself ─────────────────────────────────────

AUTO_NOTE = 'পঞ্জিকা হিসাব অনুযায়ী স্বয়ংক্রিয়'


def ensure_festivals(years: list[int] | None = None) -> int:
    """Adds the year's festivals (hindu_calendar) once per kind and year, and
    moves untouched calculated rows when the calculation changes. Rows the
    admin edited, hid, or the AI set are left alone. Returns rows added."""
    from api.services import hindu_calendar
    today = timezone.localdate()
    years = years or [today.year, today.year + 1]
    added = 0
    from django.core.cache import cache
    for year in years:
        key = f'market-festivals-filled:v2:{year}'
        if cache.get(key):
            continue
        rows = {f.kind: f for f in AdFestival.objects.filter(date__year=year).exclude(kind='')}
        for f in hindu_calendar.festivals_for_year(year):
            row = rows.get(f['kind'])
            if row is None:
                AdFestival.objects.create(
                    name_bn=f['name_bn'], name_en=f['name_en'], date=f['date'], kind=f['kind'], is_auto=True,
                    note=AUTO_NOTE)
                added += 1
            elif row.is_auto and not row.is_dismissed and row.note == AUTO_NOTE and row.date != f['date']:
                row.date = f['date']
                row.save(update_fields=['date', 'updated_at'])
        cache.set(key, True, 6 * 3600)
    return added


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
                name_bn=word[:150], name_en='' if is_bn else word[:150],
                category=guess_category(word), source='PLANNER')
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

def _check_stop(run: MarketDemandRun) -> None:
    if not MarketDemandRun.objects.filter(pk=run.pk, status=MarketDemandRun.STATUS_RUNNING).exists():
        raise RunStopped()


def _progress(run: MarketDemandRun, n: int) -> None:
    run.done += n
    updated = MarketDemandRun.objects.filter(pk=run.pk, status=MarketDemandRun.STATUS_RUNNING).update(
        done=run.done, updated_at=timezone.now())
    if not updated:
        raise RunStopped()


def _source_error(k: MarketKeyword, source: str, msg: str) -> None:
    errors = {**k.source_errors, source: msg}
    MarketKeyword.objects.filter(pk=k.pk).update(source_errors=errors)


def _set_step(run: MarketDemandRun, step: str) -> None:
    _check_stop(run)
    run.step = step
    MarketDemandRun.objects.filter(pk=run.pk).update(step=step, updated_at=timezone.now())


def run(pk) -> None:
    job = MarketDemandRun.objects.filter(pk=pk).first()
    if not job:
        return
    warnings: list[str] = []
    error = ''
    try:
        ensure_festivals()
        _set_step(job, 'AI_LIST')
        warnings += _ai_list(job)
        keywords = list(MarketKeyword.objects.filter(is_active=True).order_by('created_at'))
        job.total = len(keywords) * 3
        job.done = 0
        MarketDemandRun.objects.filter(pk=pk).update(total=job.total, done=0)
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
    except RunStopped:
        return   # stop() already wrote the row; what was saved so far stays
    except Exception as e:  # noqa: BLE001
        logger.error(f'Market demand run {pk} failed: {e}', exc_info=True)
        error = 'বিশ্লেষণ মাঝপথে থেমে গেছে — আবার চালান'
    blocked_all = all(any(src in w for w in warnings) for src in ('Trends', 'সাজেশন', 'Daraz'))
    status = MarketDemandRun.STATUS_FAILED if error or blocked_all else MarketDemandRun.STATUS_DONE
    if blocked_all and not error:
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


def stop() -> MarketDemandRun | None:
    """Stops the running analysis (or clears one left by a server restart).
    The thread notices at its next step and quits; data saved so far stays."""
    job = MarketDemandRun.objects.filter(status=MarketDemandRun.STATUS_RUNNING).first()
    if not job:
        return None
    MarketDemandRun.objects.filter(pk=job.pk).update(
        status=MarketDemandRun.STATUS_FAILED, step='', detail='', finished_at=timezone.now(),
        error='বন্ধ করা হয়েছে — এ পর্যন্ত যা পাওয়া গেছে তা রাখা হয়েছে', updated_at=timezone.now())
    job.refresh_from_db()
    return job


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
        parts.append((_clamp(len(k.related_queries) * 100 / 8), 0.15 if k.planner_max else 0.25))
    if not parts:
        return None
    weight = sum(w for _, w in parts)
    value = sum(v * w for v, w in parts) / weight
    if k.trends_ratio is not None and k.trends_ratio <= 0 and not k.planner_max:
        # Google Trends found next to no searches — a few suggestions alone
        # mustn't make it look wanted.
        value = min(value, LOW_DEMAND - 1)
    return value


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
    for f in AdFestival.objects.filter(date__gte=today, date__lte=today + timedelta(days=366), is_dismissed=False).exclude(kind=''):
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
            'source': k.source, 'discovery': k.discovery,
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


# ─── Festival calendar by AI (Gemini + Google Search) ────────────────────────
#
# On the admin's click: Gemini looks up the year's Hindu festival dates as
# Bangladesh keeps them (panjika / government holiday list) with Google
# Search, then each date is compared with hindu_calendar's own calculation.
# Runs in a thread; the page polls the cache key for the result.

AI_FEST_KEY = 'market-festivals-ai:{year}'
AI_FEST_TTL = 3600


def _ai_festival_prompt(year: int) -> str:
    kinds = '\n'.join(f'- {code}: {bn} ({en})' for code, (bn, en) in FESTIVAL_KINDS.items())
    return f"""Search the web and list the dates of the Hindu festivals and pujas in the year {year}
AS THE BENGALI PANJIKA GIVES THEM (Gupta Press / Bisuddha Siddhanta, which Hindus in Bangladesh follow).
Use the panjika, NOT the Bangladesh government calendar: Pohela Boishakh is 1 Boishakh of the panjika
(14 or 15 April), not the fixed government 14 April.

Include every festival in this list (use these codes as "kind"):
{kinds}

For Durga Puja give the Mahashtami date (and also add Mahalaya, Maha Shashthi and Bijoya Dashami as
separate entries with kind "" ). Also add other widely kept Bengali Hindu festivals and pujas of {year}
(e.g. Jamai Shashthi, Rash Purnima, Nabanna, Annakut, Holi, Ram Navami, Akshaya Tritiya, Loknath
Brahmachari tirodhan dibosh) with kind "".

Only dates you found in a source for {year}. Do not guess. Reply with JSON only:
{{"festivals": [{{"kind": "DURGA", "name_bn": "দুর্গাপূজা (মহাষ্টমী)", "name_en": "Durga Puja (Mahashtami)",
  "date": "{year}-10-07", "source": "short source name"}}]}}"""


def _parse_ai_festivals(text: str, year: int) -> list[dict]:
    from api.services.blog_ai_service import _json
    data = _json(text)
    out, seen = [], set()
    for f in data.get('festivals', []) if isinstance(data, dict) else []:
        try:
            day = datetime.strptime(str(f.get('date', '')), '%Y-%m-%d').date()
        except ValueError:
            continue
        name_bn = str(f.get('name_bn') or '').strip()[:120]
        kind = str(f.get('kind') or '').upper()
        kind = kind if kind in FESTIVAL_KINDS else ''
        if day.year != year or not name_bn:
            continue
        key = kind or name_bn
        if key in seen:
            continue
        seen.add(key)
        out.append({'kind': kind, 'name_bn': name_bn, 'name_en': str(f.get('name_en') or '').strip()[:120],
                    'date': day, 'source': str(f.get('source') or '').strip()[:80]})
    return out


def apply_ai_festivals(year: int, found: list[dict]) -> list[dict]:
    """Saves the AI's dates. Rows the admin set by hand are not touched; a
    date that differs from the panjika calculation is flagged to check."""
    from api.services import hindu_calendar
    calc = {f['kind']: f['date'] for f in hindu_calendar.festivals_for_year(year)}
    report = []
    for f in found:
        qs = AdFestival.objects.filter(date__year=year)
        row = (qs.filter(kind=f['kind']).first() if f['kind']
               else qs.filter(kind='', name_bn=f['name_bn']).first())
        calc_date = calc.get(f['kind'])
        entry = {'kind': f['kind'], 'name_bn': f['name_bn'], 'name_en': f['name_en'],
                 'date': f['date'].isoformat(), 'source': f['source'],
                 'calc_date': calc_date.isoformat() if calc_date else None,
                 'mismatch': bool(calc_date and calc_date != f['date'])}
        note = f"AI + Google সার্চ{(' — ' + f['source']) if f['source'] else ''}"[:300]
        if row and row.is_dismissed:
            entry['status'] = 'HIDDEN'
        elif row and not row.is_auto:
            entry['status'] = 'KEPT_YOURS'
            entry['your_date'] = row.date.isoformat()
        elif row:
            changed = row.date != f['date']
            row.date, row.name_bn, row.name_en, row.note = f['date'], f['name_bn'], f['name_en'] or row.name_en, note
            row.save()
            entry['status'] = 'UPDATED' if changed else 'SAME'
        else:
            AdFestival.objects.create(kind=f['kind'], name_bn=f['name_bn'], name_en=f['name_en'],
                                      date=f['date'], note=note, is_auto=True)
            entry['status'] = 'ADDED'
        report.append(entry)
    return sorted(report, key=lambda e: e['date'])


def start_ai_festivals(year: int) -> bool:
    """False when one is already running for that year."""
    from django.core.cache import cache
    key = AI_FEST_KEY.format(year=year)
    if not cache.add(key, {'status': 'RUNNING', 'year': year}, AI_FEST_TTL):
        if (cache.get(key) or {}).get('status') == 'RUNNING':
            return False
        cache.set(key, {'status': 'RUNNING', 'year': year}, AI_FEST_TTL)

    def _run():
        from api.services.blog_ai_service import BlogAiError, _gemini
        close_old_connections()
        try:
            ensure_festivals([year])
            text = _gemini(_ai_festival_prompt(year), search=True, temperature=0.1)
            found = _parse_ai_festivals(text, year)
            if not found:
                raise BlogAiError('AI কোনো তারিখ খুঁজে পায়নি — একটু পরে আবার চেষ্টা করুন')
            result = {'status': 'DONE', 'year': year, 'festivals': apply_ai_festivals(year, found)}
        except BlogAiError as e:
            result = {'status': 'FAILED', 'year': year, 'error': str(e)}
        except Exception as e:  # noqa: BLE001
            logger.error(f'AI festival calendar {year} failed: {e}', exc_info=True)
            result = {'status': 'FAILED', 'year': year, 'error': 'AI দিয়ে ক্যালেন্ডার তৈরি করা যায়নি — আবার চেষ্টা করুন'}
        try:
            cache.set(key, result, AI_FEST_TTL)   # DB cache: save before the connection closes
        finally:
            connection.close()
    threading.Thread(target=_run, name='festival-ai', daemon=True).start()
    return True


def ai_festivals_status(year: int) -> dict | None:
    from django.core.cache import cache
    return cache.get(AI_FEST_KEY.format(year=year))


# ─── Month calendar (panjika) + AI check ─────────────────────────────────────
#
# The month grid: every day's panjika Bangla date and tithi (hindu_calendar),
# ekadashi / purnima / amavasya / sankranti, and the festivals saved in the
# Festival Calendar. On click the AI reads that month of the Bengali panjika
# with Google Search and the page shows where it differs from the calculation.

PANJIKA_AI_KEY = 'panjika-ai:{year}-{month}'
EN_MONTHS = ['January', 'February', 'March', 'April', 'May', 'June', 'July', 'August', 'September',
             'October', 'November', 'December']
LUNAR_EVENTS = ('EKADASHI', 'PURNIMA', 'AMAVASYA', 'SANKRANTI')


def panjika_month(year: int, month: int) -> dict:
    from api.services import hindu_calendar
    days = hindu_calendar.month_days(year, month)
    by_date = {d['date']: d for d in days}
    for f in AdFestival.objects.filter(date__year=year, date__month=month, is_dismissed=False).order_by('date'):
        d = by_date.get(f.date.isoformat())
        if d is not None:
            d['events'].append({'type': 'FESTIVAL', 'name_bn': f.name_bn, 'name_en': f.name_en, 'kind': f.kind})
    return {'year': year, 'month': month, 'days': days, 'ai': panjika_ai_status(year, month)}


def _panjika_prompt(year: int, month: int) -> str:
    name = EN_MONTHS[month - 1]
    return f"""Search the web for the Bengali panjika (Gupta Press / Bisuddha Siddhanta panjika, as Hindus in
Bangladesh follow it) for {name} {year}.

IMPORTANT: use the PANJIKA Bangla date, NOT the Bangladesh government / Bangla Academy revised calendar.

Give, for every day of {name} {year}: the panjika Bangla date (day number and month name in Bengali) and the
tithi at sunrise in Bengali (e.g. "শুক্লা একাদশী", "পূর্ণিমা", "কৃষ্ণা তৃতীয়া").
Also list every ekadashi, purnima, amavasya and sankranti day, and the Hindu pujas, vrats and festivals in
that month (type PUJA).

Reply with JSON only:
{{"days": [{{"date": "{year}-{month:02d}-01", "bn_day": 15, "bn_month": "পৌষ", "tithi": "কৃষ্ণা অষ্টমী"}}],
  "events": [{{"date": "{year}-{month:02d}-10", "type": "EKADASHI", "name_bn": "সফলা একাদশী", "name_en": "Saphala Ekadashi"}}],
  "source": "short source name"}}
type is one of EKADASHI, PURNIMA, AMAVASYA, SANKRANTI, PUJA."""


_BN_DIGITS = str.maketrans('০১২৩৪৫৬৭৮৯', '0123456789')


def compare_panjika(year: int, month: int, data: dict) -> dict:
    """Puts the AI's month next to the calculation: per-day differences,
    lunar days only one side has, and the AI's pujas for the grid."""
    from api.services import hindu_calendar
    calc = {d['date']: d for d in hindu_calendar.month_days(year, month)}
    prefix = f'{year}-{month:02d}-'
    day_diffs = {}
    for x in data.get('days') or []:
        if not isinstance(x, dict) or not str(x.get('date', '')).startswith(prefix):
            continue
        c = calc.get(x['date'])
        if not c:
            continue
        try:
            bn_day = int(str(x.get('bn_day', '')).translate(_BN_DIGITS))
        except ValueError:
            continue
        bn_month = str(x.get('bn_month') or '').strip()
        if bn_day != c['bn_day'] or (bn_month and bn_month != c['bn_month_name']):
            day_diffs[x['date']] = {'bn_day': bn_day, 'bn_month': bn_month or c['bn_month_name'],
                                    'tithi': str(x.get('tithi') or '')[:40]}
    ai_lunar: dict[str, set] = {t: set() for t in LUNAR_EVENTS}
    pujas = []
    for e in data.get('events') or []:
        if not isinstance(e, dict) or not str(e.get('date', '')).startswith(prefix) or e['date'] not in calc:
            continue
        typ = str(e.get('type') or '').upper()
        item = {'date': e['date'], 'type': typ, 'name_bn': str(e.get('name_bn') or '').strip()[:80],
                'name_en': str(e.get('name_en') or '').strip()[:80]}
        if typ in ai_lunar:
            ai_lunar[typ].add(e['date'])
            pujas.append(item)   # keeps the AI's names (e.g. "সফলা একাদশী")
        elif typ == 'PUJA' and item['name_bn']:
            pujas.append(item)
    lunar_diffs = []
    for typ in LUNAR_EVENTS:
        mine = {d for d, c in calc.items() if any(ev['type'] == typ for ev in c['events'])}
        if not ai_lunar[typ]:
            continue   # the AI said nothing about this kind — nothing to compare
        for d in sorted(ai_lunar[typ] - mine):
            lunar_diffs.append({'type': typ, 'date': d, 'side': 'AI_ONLY'})
        for d in sorted(mine - ai_lunar[typ]):
            lunar_diffs.append({'type': typ, 'date': d, 'side': 'CALC_ONLY'})
    return {'day_diffs': day_diffs, 'lunar_diffs': lunar_diffs, 'events': pujas,
            'source': str(data.get('source') or '')[:80]}


def start_panjika_ai(year: int, month: int) -> bool:
    from django.core.cache import cache
    key = PANJIKA_AI_KEY.format(year=year, month=month)
    running = {'status': 'RUNNING', 'year': year, 'month': month}
    if not cache.add(key, running, AI_FEST_TTL):
        if (cache.get(key) or {}).get('status') == 'RUNNING':
            return False
        cache.set(key, running, AI_FEST_TTL)

    def _run():
        from api.services.blog_ai_service import BlogAiError, _gemini, _json
        close_old_connections()
        ttl = AI_FEST_TTL
        try:
            data = _json(_gemini(_panjika_prompt(year, month), search=True, temperature=0.1))
            if not data.get('days') and not data.get('events'):
                raise BlogAiError('AI এই মাসের পঞ্জিকা খুঁজে পায়নি — একটু পরে আবার চেষ্টা করুন')
            result = {'status': 'DONE', 'year': year, 'month': month, 'checked_at': timezone.now().isoformat(),
                      **compare_panjika(year, month, data)}
            ttl = 60 * 86400   # a month's panjika doesn't change — keep the check
        except BlogAiError as e:
            result = {'status': 'FAILED', 'year': year, 'month': month, 'error': str(e)}
        except Exception as e:  # noqa: BLE001
            logger.error(f'Panjika AI check {year}-{month} failed: {e}', exc_info=True)
            result = {'status': 'FAILED', 'year': year, 'month': month,
                      'error': 'AI দিয়ে মিলিয়ে দেখা যায়নি — আবার চেষ্টা করুন'}
        try:
            cache.set(key, result, ttl)
        finally:
            connection.close()
    threading.Thread(target=_run, name='panjika-ai', daemon=True).start()
    return True


def panjika_ai_status(year: int, month: int) -> dict | None:
    from django.core.cache import cache
    return cache.get(PANJIKA_AI_KEY.format(year=year, month=month))
