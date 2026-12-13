"""Public landing page for the API host root (https://api.pujarighar.com/).

Shows only a friendly status card: service name, whether the database is
reachable, and server time. It deliberately exposes no endpoint list,
version strings, settings or other internals.
"""
import time

from django.conf import settings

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
        'year': timezone.localtime().year,
        'site_url': settings.FRONTEND_URL,
        'logo_url': brand_logo_url(request),
    }
    return render(request, 'api/home.html', context, status=200 if db_ok else 503)
