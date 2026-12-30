"""Hindu festival dates for a year, worked out the way a panjika does — from
the Sun's and Moon's positions — for Dhaka, so the Festival Calendar fills
itself every year without anyone typing dates.

  * tithi    = Moon–Sun elongation / 12°  (1–15 shukla, 16–30 krishna, 30 = amavasya)
  * month    = amanta lunar month (new moon to new moon), named by the
               sidereal (Lahiri) sign the Sun is in at the new moon that
               starts it; a month with no sankranti is adhika and skipped
  * a festival = month + tithi, checked at the time of day its rite needs
               (sunrise, midday or midnight in Dhaka)

Positions use Meeus' shortened series (Moon ±0.05°, Sun ±0.01°), plenty for
12° tithis; a tithi ending within minutes of the checked time can still
land a day off, so the admin can correct any date (an edited date is kept).

The Bangla date (বঙ্গাব্দ) is the panjika's solar calendar, not the Bangla
Academy / government one: the Sun of the Surya Siddhanta (the system of the
Gupta Press panjika) enters a sign — sankranti — and the new month starts
the next day if that moment is before midnight, the day after if later.
Checked against West Bengal's Poila Baisakh 2019–2025 (14 or 15 April).
"""
import math
from datetime import date, datetime, timedelta, timezone as dt_timezone

DHAKA_LAT, DHAKA_LON = 23.8103, 90.4125
UTC_OFFSET_H = 6

# (kind, bn, en, rule). rule: ('tithi', amanta month, tithi, when) | ('fixed', month, day)
MONTHS = ['Chaitra', 'Vaishakha', 'Jyeshtha', 'Ashadha', 'Shravana', 'Bhadrapada',
          'Ashwin', 'Kartika', 'Margashirsha', 'Pausha', 'Magha', 'Phalguna']
_M = {n: i for i, n in enumerate(MONTHS)}

FESTIVALS = [
    ('SARASWATI',   'সরস্বতী পূজা',          'Saraswati Puja',        ('tithi', _M['Magha'], 5, 'sunrise')),
    ('SHIVRATRI',   'মহা শিবরাত্রি',          'Maha Shivratri',        ('tithi', _M['Magha'], 29, 'midnight')),
    ('DOL',         'দোলযাত্রা',              'Dol Jatra',             ('tithi', _M['Phalguna'], 15, 'sunrise')),
    ('BAISHAKH',    'পয়লা বৈশাখ',            'Pohela Boishakh',       ('month', 0)),        # 1 Boishakh by the panjika
    ('RATH',        'রথযাত্রা',               'Rath Yatra',            ('tithi', _M['Ashadha'], 2, 'sunrise')),
    ('MANASA',      'মনসা পূজা',              'Manasa Puja',           ('sankranti', 4)),    # Shravan sankranti (Sun enters Simha)
    ('JANMASHTAMI', 'জন্মাষ্টমী',              'Janmashtami',           ('tithi', _M['Shravana'], 23, 'midnight')),
    ('GANESH',      'গণেশ চতুর্থী',            'Ganesh Chaturthi',      ('tithi', _M['Bhadrapada'], 4, 'noon')),
    ('VISHWAKARMA', 'বিশ্বকর্মা পূজা',         'Vishwakarma Puja',      ('sankranti', 5)),    # Bhadra sankranti (Sun enters Kanya)
    ('DURGA',       'দুর্গাপূজা (মহাষ্টমী)',    'Durga Puja (Mahashtami)', ('tithi', _M['Ashwin'], 8, 'sunrise')),
    ('LAKSHMI',     'কোজাগরী লক্ষ্মীপূজা',     'Kojagari Lakshmi Puja', ('tithi', _M['Ashwin'], 15, 'midnight')),
    ('KALI',        'কালীপূজা ও দীপাবলি',      'Kali Puja & Diwali',    ('tithi', _M['Ashwin'], 30, 'midnight')),
    ('BHAI_PHONTA', 'ভাইফোঁটা',               'Bhai Phonta',           ('tithi', _M['Kartika'], 2, 'sunrise')),
    ('JAGADDHATRI', 'জগদ্ধাত্রী পূজা',         'Jagaddhatri Puja',      ('tithi', _M['Kartika'], 9, 'sunrise')),
]


# ─── Astronomy ───────────────────────────────────────────────────────────────

def _jd(dt: datetime) -> float:
    dt = dt.astimezone(dt_timezone.utc)
    return dt.timestamp() / 86400.0 + 2440587.5


def _norm(x: float) -> float:
    return x % 360.0


def sun_longitude(jd: float) -> float:
    t = (jd - 2451545.0) / 36525.0
    l0 = 280.46646 + 36000.76983 * t + 0.0003032 * t * t
    m = math.radians(357.52911 + 35999.05029 * t - 0.0001537 * t * t)
    c = ((1.914602 - 0.004817 * t - 0.000014 * t * t) * math.sin(m)
         + (0.019993 - 0.000101 * t) * math.sin(2 * m) + 0.000289 * math.sin(3 * m))
    omega = math.radians(125.04 - 1934.136 * t)
    return _norm(l0 + c - 0.00569 - 0.00478 * math.sin(omega))


# Meeus, Astronomical Algorithms ch. 47, the largest longitude terms:
# (D, M, M', F, coefficient in 1e-6 degree)
_MOON = [
    (0, 0, 1, 0, 6288774), (2, 0, -1, 0, 1274027), (2, 0, 0, 0, 658314), (0, 0, 2, 0, 213618),
    (0, 1, 0, 0, -185116), (0, 0, 0, 2, -114332), (2, 0, -2, 0, 58793), (2, -1, -1, 0, 57066),
    (2, 0, 1, 0, 53322), (2, -1, 0, 0, 45758), (0, 1, -1, 0, -40923), (1, 0, 0, 0, -34720),
    (0, 1, 1, 0, -30383), (2, 0, 0, -2, 15327), (0, 0, 1, 2, -12528), (0, 0, 1, -2, 10980),
    (4, 0, -1, 0, 10675), (0, 0, 3, 0, 10034), (4, 0, -2, 0, 8548), (2, 1, -1, 0, -7888),
    (2, 1, 0, 0, -6766), (1, 0, -1, 0, -5163), (1, 1, 0, 0, 4987), (2, -1, 1, 0, 4036),
    (2, 0, 2, 0, 3994), (4, 0, 0, 0, 3861), (2, 0, -3, 0, 3665), (0, 1, -2, 0, -2689),
    (2, 0, -1, 2, -2602), (2, -1, -2, 0, 2390), (1, 0, 1, 0, -2348), (2, -2, 0, 0, 2236),
    (0, 1, 2, 0, -2120), (0, 2, 0, 0, -2069), (2, -2, -1, 0, 2048), (2, 0, 1, -2, -1773),
    (2, 0, 0, 2, -1595), (4, -1, -1, 0, 1215), (0, 0, 2, 2, -1110), (3, 0, -1, 0, -892),
]


def moon_longitude(jd: float) -> float:
    t = (jd - 2451545.0) / 36525.0
    lp = 218.3164477 + 481267.88123421 * t
    d = math.radians(297.8501921 + 445267.1114034 * t)
    m = math.radians(357.5291092 + 35999.0502909 * t)
    mp = math.radians(134.9633964 + 477198.8675055 * t)
    f = math.radians(93.2720950 + 483202.0175233 * t)
    e = 1 - 0.002516 * t - 0.0000074 * t * t
    s = 0.0
    for cd, cm, cmp_, cf, coef in _MOON:
        k = coef * (e ** abs(cm))
        s += k * math.sin(cd * d + cm * m + cmp_ * mp + cf * f)
    a1 = math.radians(119.75 + 131.849 * t)
    a2 = math.radians(53.09 + 479264.290 * t)
    s += 3958 * math.sin(a1) + 1962 * math.sin(math.radians(lp) - f) + 318 * math.sin(a2)
    omega = math.radians(125.04 - 1934.136 * t)
    return _norm(lp + s / 1e6 - 0.00478 * math.sin(omega))


def ayanamsa(jd: float) -> float:
    """Lahiri (Chitrapaksha), linear — good to a few arc-seconds this century."""
    return 23.85306 + 1.396971 * (jd - 2451545.0) / 36525.0


def sidereal_sun(jd: float) -> float:
    return _norm(sun_longitude(jd) - ayanamsa(jd))


def elongation(jd: float) -> float:
    return _norm(moon_longitude(jd) - sun_longitude(jd))


def tithi(jd: float) -> int:
    return int(elongation(jd) // 12) + 1


def sunrise_utc(day: date) -> datetime:
    """NOAA-style sunrise for Dhaka (good to a minute or two)."""
    n = day.timetuple().tm_yday
    g = 2 * math.pi / 365 * (n - 1)
    eqt = 229.18 * (0.000075 + 0.001868 * math.cos(g) - 0.032077 * math.sin(g)
                    - 0.014615 * math.cos(2 * g) - 0.040849 * math.sin(2 * g))
    decl = (0.006918 - 0.399912 * math.cos(g) + 0.070257 * math.sin(g) - 0.006758 * math.cos(2 * g)
            + 0.000907 * math.sin(2 * g) - 0.002697 * math.cos(3 * g) + 0.00148 * math.sin(3 * g))
    lat = math.radians(DHAKA_LAT)
    ha = math.degrees(math.acos(math.cos(math.radians(90.833)) / (math.cos(lat) * math.cos(decl))
                                - math.tan(lat) * math.tan(decl)))
    minutes = 720 - 4 * (DHAKA_LON + ha) - eqt
    return datetime(day.year, day.month, day.day, tzinfo=dt_timezone.utc) + timedelta(minutes=minutes)


def _moment(day: date, when: str) -> datetime:
    if when == 'sunrise':
        return sunrise_utc(day)
    local_midnight = datetime(day.year, day.month, day.day, tzinfo=dt_timezone.utc) - timedelta(hours=UTC_OFFSET_H)
    if when == 'noon':
        return local_midnight + timedelta(hours=12)
    return local_midnight + timedelta(hours=24)   # the midnight that ends this day (the night of the puja)


# ─── Lunar months ────────────────────────────────────────────────────────────

def _new_moons(start: date, end: date) -> list[float]:
    out = []
    d = start
    prev_jd = _jd(datetime(d.year, d.month, d.day, tzinfo=dt_timezone.utc))
    prev = elongation(prev_jd)
    while d <= end:
        d += timedelta(days=1)
        jd = _jd(datetime(d.year, d.month, d.day, tzinfo=dt_timezone.utc))
        cur = elongation(jd)
        if prev > 300 and cur < 60:
            lo, hi = prev_jd, jd
            for _ in range(40):
                mid = (lo + hi) / 2
                if elongation(mid) > 180:
                    lo = mid
                else:
                    hi = mid
            out.append(hi)
        prev, prev_jd = cur, jd
    return out


def lunar_months(year: int) -> list[dict]:
    """Amanta months overlapping the year: {start_jd, end_jd, month, adhika}."""
    nms = _new_moons(date(year - 1, 11, 1), date(year + 1, 2, 28))
    months = []
    for i in range(len(nms) - 1):
        sign = int(sidereal_sun(nms[i]) // 30)
        next_sign = int(sidereal_sun(nms[i + 1]) // 30)
        months.append({'start': nms[i], 'end': nms[i + 1], 'month': (sign + 1) % 12, 'adhika': sign == next_sign})
    return months


def _month_at(months: list[dict], jd: float) -> dict | None:
    for m in months:
        if m['start'] <= jd < m['end']:
            return m
    return None


def _tithi_date(year: int, months: list[dict], month: int, target: int, when: str) -> date | None:
    """The day in `month` whose checked moment falls in `target` tithi; when
    the tithi is skipped (kshaya) the day it begins and ends inside."""
    d = date(year - 1, 12, 1)
    end = date(year + 1, 1, 31)
    prev_t = None
    while d <= end:
        jd = _jd(_moment(d, when))
        m = _month_at(months, jd)
        t = tithi(jd)
        if m and m['month'] == month and not m['adhika']:
            if t == target:
                return d
            if prev_t is not None and (prev_t % 30) + 1 == target and t == (target % 30) + 1:
                return d   # kshaya: the tithi began and ended between two checks
        prev_t = t if m and m['month'] == month and not m['adhika'] else None
        d += timedelta(days=1)
    return None


def festivals_for_year(year: int) -> list[dict]:
    months = lunar_months(year)
    sks = sankrantis(date(year - 1, 12, 1), date(year, 12, 31))
    out = []
    for kind, bn, en, rule in FESTIVALS:
        if rule[0] == 'fixed':
            day = date(year, rule[1], rule[2])
        elif rule[0] == 'month':
            day = next((x['month_start'] for x in sks if x['sign'] == rule[1] and x['month_start'].year == year), None)
        elif rule[0] == 'sankranti':
            day = next((x['day'] for x in sks if x['sign'] == rule[1] and x['day'].year == year), None)
        else:
            day = _tithi_date(year, months, rule[1], rule[2], rule[3])
        if day and day.year == year:
            out.append({'kind': kind, 'name_bn': bn, 'name_en': en, 'date': day})
    return sorted(out, key=lambda f: f['date'])


# ─── Bangla date: the panjika's solar calendar ───────────────────────────────

BN_MONTHS = [('বৈশাখ', 'Boishakh'), ('জ্যৈষ্ঠ', 'Joishtho'), ('আষাঢ়', 'Asharh'), ('শ্রাবণ', 'Srabon'),
             ('ভাদ্র', 'Bhadro'), ('আশ্বিন', 'Ashwin'), ('কার্তিক', 'Kartik'), ('অগ্রহায়ণ', 'Agrahayon'),
             ('পৌষ', 'Poush'), ('মাঘ', 'Magh'), ('ফাল্গুন', 'Falgun'), ('চৈত্র', 'Choitro')]
TITHI_BN = ['প্রতিপদ', 'দ্বিতীয়া', 'তৃতীয়া', 'চতুর্থী', 'পঞ্চমী', 'ষষ্ঠী', 'সপ্তমী', 'অষ্টমী', 'নবমী', 'দশমী',
            'একাদশী', 'দ্বাদশী', 'ত্রয়োদশী', 'চতুর্দশী']
TITHI_EN = ['Pratipada', 'Dwitiya', 'Tritiya', 'Chaturthi', 'Panchami', 'Shashthi', 'Saptami', 'Ashtami',
            'Navami', 'Dashami', 'Ekadashi', 'Dwadashi', 'Trayodashi', 'Chaturdashi']

# Surya Siddhanta Sun: mean longitude from the Kali Yuga epoch (midnight at
# Ujjain, mean Sun at 0°) plus the manda correction.
_KALI_JD = 588465.5
_UJJAIN_LON = 75.7683
_SS_YEAR = 1577917828 / 4320000          # sidereal year, days
_SS_APOGEE = 77 + 7 / 60


def ss_sun_longitude(jd: float) -> float:
    days = jd - _KALI_JD + _UJJAIN_LON / 360
    mean = (days * 360 / _SS_YEAR) % 360
    m = math.radians(mean - _SS_APOGEE)
    periphery = 14 - (20 / 60) * abs(math.sin(m))
    return _norm(mean - math.degrees(math.asin(periphery / 360 * math.sin(m))))


def _from_jd(jd: float) -> datetime:
    return datetime(1970, 1, 1, tzinfo=dt_timezone.utc) + timedelta(days=jd - 2440587.5)


def _hindu_day(moment: datetime) -> date:
    """The day (sunrise to sunrise, Dhaka) a moment belongs to."""
    local = (moment + timedelta(hours=UTC_OFFSET_H)).date()
    return local - timedelta(days=1) if moment < sunrise_utc(local) else local


def sankrantis(start: date, end: date) -> list[dict]:
    """Every sankranti from `start` to `end`: {sign (0 = Mesha → Boishakh),
    moment (UTC), day (the Hindu day it falls in), month_start}."""
    out = []
    d = start
    jd = _jd(datetime(d.year, d.month, d.day, tzinfo=dt_timezone.utc))
    sign = int(ss_sun_longitude(jd) // 30)
    while d <= end:
        nd = d + timedelta(days=1)
        njd = _jd(datetime(nd.year, nd.month, nd.day, tzinfo=dt_timezone.utc))
        nsign = int(ss_sun_longitude(njd) // 30)
        if nsign != sign:
            lo, hi = jd, njd
            for _ in range(40):
                mid = (lo + hi) / 2
                if int(ss_sun_longitude(mid) // 30) == sign:
                    lo = mid
                else:
                    hi = mid
            moment = _from_jd(hi)
            day = _hindu_day(moment)
            before_midnight = (moment + timedelta(hours=UTC_OFFSET_H)).date() == day
            out.append({'sign': nsign, 'moment': moment, 'day': day,
                        'month_start': day + timedelta(days=1 if before_midnight else 2)})
        d, jd, sign = nd, njd, nsign
    return out


def bangla_dates(start: date, end: date) -> dict[date, dict]:
    """date → {day, month (0 = Boishakh), year (বঙ্গাব্দ)} for start…end."""
    sks = sankrantis(start - timedelta(days=35), end)
    starts = [(x['month_start'], x['sign']) for x in sks]
    out = {}
    d = start
    while d <= end:
        ms, sign = max(((s, g) for s, g in starts if s <= d), default=(None, None))
        if ms is not None:
            # Boishakh…Poush start in April…December of year N+593; Magh…Choitro in January…March.
            year = ms.year - 593 if ms.month >= 4 else ms.year - 594
            out[d] = {'day': (d - ms).days + 1, 'month': sign, 'year': year}
        d += timedelta(days=1)
    return out


def tithi_name(t: int) -> tuple[str, str, str]:
    """→ (paksha 'SHUKLA' | 'KRISHNA', bn, en). t: 1–30."""
    if t == 15:
        return 'SHUKLA', 'পূর্ণিমা', 'Purnima'
    if t == 30:
        return 'KRISHNA', 'অমাবস্যা', 'Amavasya'
    paksha = 'SHUKLA' if t < 15 else 'KRISHNA'
    i = (t - 1) % 15
    return paksha, TITHI_BN[i], TITHI_EN[i]


def month_days(year: int, month: int) -> list[dict]:
    """Every day of a Gregorian month with its panjika Bangla date, the
    tithi at sunrise, and the ekadashi / purnima / amavasya / sankranti days."""
    first = date(year, month, 1)
    last = (first.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)
    bn = bangla_dates(first, last)
    sk_by_day = {x['day']: x for x in sankrantis(first - timedelta(days=2), last)}
    out = []
    prev = tithi(_jd(sunrise_utc(first - timedelta(days=1))))
    d = first
    while d <= last:
        t = tithi(_jd(sunrise_utc(d)))
        nxt = tithi(_jd(sunrise_utc(d + timedelta(days=1))))
        # A tithi that holds at no sunrise (kshaya) is kept on the day it
        # begins and ends in; one that holds at two sunrises counts once.
        present = {t} | ({(t % 30) + 1} if nxt == (t % 30) + 2 or (t == 29 and nxt == 1) else set())
        events = []
        for target, kind, ebn, een in ((11, 'EKADASHI', 'একাদশী', 'Ekadashi'), (26, 'EKADASHI', 'একাদশী', 'Ekadashi'),
                                       (15, 'PURNIMA', 'পূর্ণিমা', 'Purnima'), (30, 'AMAVASYA', 'অমাবস্যা', 'Amavasya')):
            if target in present and prev != target:
                side = ('শুক্লা' if target == 11 else 'কৃষ্ণা') if kind == 'EKADASHI' else ''
                side_en = ('Shukla' if target == 11 else 'Krishna') if kind == 'EKADASHI' else ''
                events.append({'type': kind, 'name_bn': f'{side} {ebn}'.strip(), 'name_en': f'{side_en} {een}'.strip()})
        sk = sk_by_day.get(d)
        if sk:
            m = BN_MONTHS[(sk['sign'] - 1) % 12]
            events.append({'type': 'SANKRANTI', 'name_bn': f'{m[0]} সংক্রান্তি', 'name_en': f'{m[1]} Sankranti'})
        paksha, tbn, ten = tithi_name(t)
        b = bn.get(d)
        out.append({
            'date': d.isoformat(),
            'bn_day': b['day'] if b else None,
            'bn_month': b['month'] if b else None,
            'bn_month_name': BN_MONTHS[b['month']][0] if b else '',
            'bn_month_en': BN_MONTHS[b['month']][1] if b else '',
            'bn_year': b['year'] if b else None,
            'tithi': t, 'paksha': paksha, 'tithi_bn': tbn, 'tithi_en': ten,
            'events': events,
        })
        prev = t
        d += timedelta(days=1)
    return out
