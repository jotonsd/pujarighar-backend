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
    ('BAISHAKH',    'পয়লা বৈশাখ',            'Pohela Boishakh',       ('fixed', 4, 14)),
    ('RATH',        'রথযাত্রা',               'Rath Yatra',            ('tithi', _M['Ashadha'], 2, 'sunrise')),
    ('MANASA',      'মনসা পূজা',              'Manasa Puja',           ('fixed', 8, 17)),   # Shravan sankranti — kept on 17 Aug in Bengal
    ('JANMASHTAMI', 'জন্মাষ্টমী',              'Janmashtami',           ('tithi', _M['Shravana'], 23, 'midnight')),
    ('GANESH',      'গণেশ চতুর্থী',            'Ganesh Chaturthi',      ('tithi', _M['Bhadrapada'], 4, 'noon')),
    ('VISHWAKARMA', 'বিশ্বকর্মা পূজা',         'Vishwakarma Puja',      ('fixed', 9, 17)),   # Bhadra sankranti — kept on 17 Sep in Bengal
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
    out = []
    for kind, bn, en, rule in FESTIVALS:
        if rule[0] == 'fixed':
            day = date(year, rule[1], rule[2])
        else:
            day = _tithi_date(year, months, rule[1], rule[2], rule[3])
        if day and day.year == year:
            out.append({'kind': kind, 'name_bn': bn, 'name_en': en, 'date': day})
    return sorted(out, key=lambda f: f['date'])
