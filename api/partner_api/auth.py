from django.utils import timezone
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.permissions import BasePermission
from rest_framework.throttling import SimpleRateThrottle

from api.models import ApiPartner
from api.partner_api.keys import read_access_token


class PartnerTokenAuthentication(BaseAuthentication):
    """`Authorization: Bearer <access_token>` (from /auth/token/) →
    request.user = request.auth = ApiPartner."""

    def authenticate(self, request):
        header = request.META.get('HTTP_AUTHORIZATION', '')
        if not header.startswith('Bearer '):
            return None
        payload = read_access_token(header[7:].strip())
        if not payload:
            raise AuthenticationFailed('Access token is invalid or expired. Request a new one from /auth/token/.')
        partner = ApiPartner.objects.filter(pk=payload.get('p')).first()
        if not partner or partner.secret_version != payload.get('v'):
            raise AuthenticationFailed('Access token has been revoked. Request a new one from /auth/token/.')
        if not partner.is_active:
            raise AuthenticationFailed('This partner account is disabled. Contact PujariGhar.')
        now = timezone.now()
        if not partner.last_used_at or (now - partner.last_used_at).total_seconds() > 60:
            ApiPartner.objects.filter(pk=partner.pk).update(last_used_at=now)
        return partner, partner

    def authenticate_header(self, request):
        return 'Bearer realm="PujariGhar Partner API"'


class IsApiPartner(BasePermission):
    message = 'Send an access token: Authorization: Bearer <token>.'

    def has_permission(self, request, view):
        return isinstance(request.auth, ApiPartner)


class CanPlaceOrders(BasePermission):
    message = 'Ordering is not enabled for this partner account. Contact PujariGhar.'

    def has_permission(self, request, view):
        return isinstance(request.auth, ApiPartner) and request.auth.can_order


class PartnerRateThrottle(SimpleRateThrottle):
    """Per-partner requests/minute, from ApiPartner.rate_limit_per_minute."""
    scope = 'partner_api'

    def get_cache_key(self, request, view):
        if not isinstance(request.auth, ApiPartner):
            return None
        return f'throttle_partner_api_{request.auth.pk}'

    def get_rate(self):
        return '60/min'  # placeholder; real rate is set per partner below

    def allow_request(self, request, view):
        if isinstance(request.auth, ApiPartner):
            self.num_requests = max(1, request.auth.rate_limit_per_minute)
            self.duration = 60
        return super().allow_request(request, view)


class TokenEndpointThrottle(SimpleRateThrottle):
    """Brute-force guard on /auth/token/: 20 attempts/min per client_id+IP."""
    rate = '20/min'
    scope = 'partner_token'

    def get_cache_key(self, request, view):
        cid = str(request.data.get('client_id', ''))[:40] if hasattr(request, 'data') else ''
        return f'throttle_partner_token_{cid}_{self.get_ident(request)}'
