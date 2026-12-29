"""Service health recording for the API home page's 30-day status graph.

* HealthMetricsMiddleware counts every request (status class + duration) in
  process memory — no DB write on the request path.
* A daemon heartbeat thread (one per server process, started when the
  middleware chain is built, i.e. at server startup — never for manage.py
  commands) flushes those counters every minute into ApiHealthMinute and
  always writes the current minute, even with zero traffic. So a minute
  with no row means the server was down.
* daily_health() turns the rows into per-day uptime / requests / errors /
  latency for the last N days (cached 60s).
"""
import logging
import threading
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone as dt_timezone

from django.core.cache import cache
from django.db import IntegrityError, close_old_connections, connection
from django.db.models import Count, F, Sum
from django.db.models.functions import TruncDate
from django.utils import timezone

logger = logging.getLogger(__name__)

_lock = threading.Lock()
_counters: dict = defaultdict(lambda: [0, 0, 0, 0])  # minute -> [requests, 4xx, 5xx, total_ms]
_thread_started = False
PROCESS_STARTED_AT = timezone.now()
_SKIP_PREFIXES = ('/static/', '/media/', '/favicon')
RETENTION_DAYS = 90


def _minute(dt: datetime) -> datetime:
    return dt.replace(second=0, microsecond=0)


def _add(minute, req=0, e4=0, e5=0, ms=0) -> None:
    from api.models import ApiHealthMinute
    updated = ApiHealthMinute.objects.filter(minute=minute).update(
        requests=F('requests') + req, errors_4xx=F('errors_4xx') + e4,
        errors_5xx=F('errors_5xx') + e5, total_ms=F('total_ms') + ms,
    )
    if not updated:
        try:
            ApiHealthMinute.objects.create(minute=minute, requests=req, errors_4xx=e4, errors_5xx=e5, total_ms=ms)
        except IntegrityError:  # another process created it first
            _add(minute, req, e4, e5, ms)


def _flush() -> None:
    with _lock:
        pending = dict(_counters)
        _counters.clear()
    now_minute = _minute(timezone.now())
    pending.setdefault(now_minute, [0, 0, 0, 0])  # heartbeat
    for minute, (req, e4, e5, ms) in pending.items():
        _add(minute, req, e4, e5, ms)


def _prune() -> None:
    from api.models import ApiHealthMinute
    ApiHealthMinute.objects.filter(minute__lt=timezone.now() - timedelta(days=RETENTION_DAYS)).delete()


def _loop() -> None:
    last_prune = 0.0
    while True:
        try:
            close_old_connections()
            _flush()
            if time.time() - last_prune > 86400:
                _prune()
                last_prune = time.time()
        except Exception as e:  # never let the thread die
            logger.warning(f'Health heartbeat failed: {e}')
        try:
            # Same once-a-minute tick publishes scheduled Social Posts, in a
            # thread of its own: a video can take minutes.
            from api.services.social_post_service import publish_soon
            publish_soon()
        except Exception as e:
            logger.warning(f'Social post dispatch failed: {e}')
        try:
            from api.services.social_auto_reply_service import run_soon
            run_soon()
        except Exception as e:
            logger.warning(f'Social auto-reply dispatch failed: {e}')
        try:
            # Planned (festival) boosts + ad alerts/rules — see ad_watch_service.
            from api.services.ad_watch_service import run_soon as ads_run_soon
            ads_run_soon()
        except Exception as e:
            logger.warning(f'Ad watch dispatch failed: {e}')
        try:
            # Weekly Market Demand refresh (only after a first manual run).
            from api.services.market_demand_service import run_soon as demand_run_soon
            demand_run_soon()
        except Exception as e:
            logger.warning(f'Market demand dispatch failed: {e}')
        finally:
            connection.close()
        time.sleep(60 - (time.time() % 60) + 1)  # just after each minute boundary


def start_heartbeat() -> None:
    global _thread_started
    with _lock:
        if _thread_started:
            return
        _thread_started = True
    threading.Thread(target=_loop, name='api-health-heartbeat', daemon=True).start()


class HealthMetricsMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response
        start_heartbeat()

    def __call__(self, request):
        start = time.monotonic()
        response = self.get_response(request)
        if not request.path.startswith(_SKIP_PREFIXES):
            ms = int((time.monotonic() - start) * 1000)
            code = getattr(response, 'status_code', 200)
            with _lock:
                c = _counters[_minute(timezone.now())]
                c[0] += 1
                c[1] += 1 if 400 <= code < 500 else 0
                c[2] += 1 if code >= 500 else 0
                c[3] += ms
        return response


def _has_row(now) -> bool:
    from api.models import ApiHealthMinute
    return ApiHealthMinute.objects.filter(minute=_minute(now)).exists()


def daily_health(days: int = 30) -> dict:
    """Per-day health for the last `days` local (Asia/Dhaka) days, oldest
    first. Days before tracking began are `has_data: False`, never "down"."""
    cache_key = f'api_health_daily_{days}'
    cached = cache.get(cache_key)
    if cached:
        return cached
    from api.models import ApiHealthMinute

    tz = timezone.get_current_timezone()
    now = timezone.now()
    today = timezone.localdate()
    start_day = today - timedelta(days=days - 1)
    start_dt = datetime.combine(start_day, datetime.min.time(), tzinfo=tz)

    first = ApiHealthMinute.objects.order_by('minute').values_list('minute', flat=True).first()
    rows = {
        r['day']: r for r in
        ApiHealthMinute.objects.filter(minute__gte=start_dt)
        .annotate(day=TruncDate('minute', tzinfo=tz)).values('day')
        .annotate(up=Count('id'), req=Sum('requests'), e4=Sum('errors_4xx'), e5=Sum('errors_5xx'), ms=Sum('total_ms'))
    }

    out = []
    tot_up = tot_span = tot_req = tot_e5 = tot_ms = 0
    for i in range(days):
        day = start_day + timedelta(days=i)
        day_start = datetime.combine(day, datetime.min.time(), tzinfo=tz)
        # Include the minute in progress: this process is serving the request,
        # so the server is up right now (its heartbeat row may not be written yet).
        day_end = min(day_start + timedelta(days=1), _minute(now) + timedelta(minutes=1))
        if first:
            day_start = max(day_start, _minute(first.astimezone(tz)))
        span = int((day_end - day_start).total_seconds() // 60)
        r = rows.get(day)
        if not first or span <= 0:
            out.append({'date': day.isoformat(), 'has_data': False})
            continue
        up = (r['up'] if r else 0) + (1 if day == today and day_end > _minute(now) and not _has_row(now) else 0)
        up = min(up, span)
        req = (r['req'] or 0) if r else 0
        e5 = (r['e5'] or 0) if r else 0
        ms = (r['ms'] or 0) if r else 0
        out.append({
            'date': day.isoformat(), 'has_data': True,
            'uptime': round(up / span * 100, 2),
            'down_minutes': span - up,
            'requests': req,
            'errors_4xx': (r['e4'] or 0) if r else 0,
            'errors_5xx': e5,
            'avg_ms': round(ms / req) if req else None,
        })
        tot_up += up; tot_span += span; tot_req += req; tot_e5 += e5; tot_ms += ms

    data = {
        'days': out,
        'uptime': round(tot_up / tot_span * 100, 2) if tot_span else None,
        'requests': tot_req,
        'error_rate': round(tot_e5 / tot_req * 100, 2) if tot_req else None,
        'avg_ms': round(tot_ms / tot_req) if tot_req else None,
        'tracking_since': first.isoformat() if first else None,
    }
    cache.set(cache_key, data, 30)
    return data
