"""Partner portal (browser): email + password login → API documentation.
Plain Django views with a session — separate from the API's Bearer tokens."""
from django.conf import settings
from django.core.cache import cache
from django.shortcuts import redirect, render
from django.utils import timezone
from django.views.decorators.cache import never_cache
from django.views.decorators.csrf import csrf_protect
from django.views.decorators.http import require_http_methods

from api.models import ApiPartner
from api.utils.brand_logo import brand_logo_url
from api.partner_api.keys import TOKEN_TTL_SECONDS

SESSION_KEY = 'partner_portal_id'
_MAX_ATTEMPTS = 8
_LOCK_SECONDS = 15 * 60


def _client_ip(request) -> str:
    fwd = request.META.get('HTTP_X_FORWARDED_FOR', '')
    return fwd.split(',')[0].strip() if fwd else request.META.get('REMOTE_ADDR', '')


def current_partner(request) -> ApiPartner | None:
    pid = request.session.get(SESSION_KEY)
    if not pid:
        return None
    return ApiPartner.objects.filter(pk=pid, is_active=True).first()


@never_cache
@csrf_protect
@require_http_methods(['GET', 'POST'])
def login(request):
    if current_partner(request):
        return redirect('partner-docs')
    error, email = '', ''
    if request.method == 'POST':
        email = (request.POST.get('email') or '').strip().lower()[:254]
        password = request.POST.get('password') or ''
        lock_key = f'partner_portal_login:{_client_ip(request)}:{email}'
        attempts = cache.get(lock_key, 0)
        if attempts >= _MAX_ATTEMPTS:
            error = 'Too many attempts. Please try again in 15 minutes.'
        else:
            partner = ApiPartner.objects.filter(contact_email__iexact=email).first()
            if partner and partner.is_active and partner.check_portal_password(password):
                cache.delete(lock_key)
                request.session.cycle_key()  # new session id on login
                request.session[SESSION_KEY] = str(partner.pk)
                return redirect('partner-docs')
            cache.set(lock_key, attempts + 1, _LOCK_SECONDS)
            error = 'Email or password is incorrect.' if not (partner and not partner.is_active) \
                else 'This partner account is disabled. Contact PujariGhar.'
    return render(request, 'api/partner_login.html', {'error': error, 'email': email, 'year': timezone.localtime().year, 'logo_url': brand_logo_url(request)})


@require_http_methods(['POST'])
@csrf_protect
def logout(request):
    request.session.pop(SESSION_KEY, None)
    request.session.cycle_key()
    return redirect('partner-login')


@never_cache
def docs(request):
    partner = current_partner(request)
    if not partner:
        return redirect('partner-login')
    return render(request, 'api/partner_docs.html', {
        'partner': partner,
        'base_url': request.build_absolute_uri('/api/partner/v1/'),
        'site_url': settings.FRONTEND_URL.rstrip('/'),
        'logo_url': brand_logo_url(request),
        'token_minutes': TOKEN_TTL_SECONDS // 60,
        'token_seconds': TOKEN_TTL_SECONDS,
        'year': timezone.localtime().year,
    })
