"""Public landing page for the API host root (https://api.pujarighar.com/).

Shows a friendly status card: service name, database reachability, a live
server clock and a 30-day uptime / traffic / error graph (aggregate numbers
only — see api/health.py). It deliberately exposes no endpoint list, error
messages, version strings, settings or other internals.
"""
import time

from django.conf import settings

from api.health import PROCESS_STARTED_AT, daily_health
from api.utils.brand_logo import brand_logo_url
from django.db import connection
from django.shortcuts import render
from django.utils import timezone
from django.views.decorators.http import require_GET


def _db_ok() -> tuple[bool, int | None]:
    start = time.perf_counter()
    try:
        with connection.cursor() as cur:
            cur.execute('SELECT 1')
            cur.fetchone()
    except Exception:
        return False, None
    return True, round((time.perf_counter() - start) * 1000)


@require_GET
def api_home(request):
    db_ok, db_ms = _db_ok()
    context = {
        'db_ok': db_ok,
        'db_ms': db_ms,
        'now': timezone.localtime(),
        'server_epoch_ms': int(timezone.now().timestamp() * 1000),
        'started_at': timezone.localtime(PROCESS_STARTED_AT),
        'health': daily_health(30),
        'year': timezone.localtime().year,
        'site_url': settings.FRONTEND_URL,
        'logo_url': brand_logo_url(request),
    }
    return render(request, 'api/home.html', context, status=200 if db_ok else 503)
