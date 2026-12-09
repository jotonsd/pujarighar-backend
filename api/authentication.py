from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken, TokenError


class SafeJWTAuthentication(JWTAuthentication):
    """JWTAuthentication, but any invalid/stale/expired bearer token is
    treated as "no credentials provided" (request proceeds as anonymous)
    instead of hard-failing the whole request with 401/500.

    This matters because every browser's token predating the UUID->bigint
    PK migration now carries a `user_id` claim of the wrong type, and a
    leftover token like that gets attached to requests against AllowAny
    endpoints (login, chat, public catalog, etc.) too. DRF's default
    behavior is that an authenticator raising on a bad token hard-fails
    the request regardless of permission_classes, which blocks guests
    from endpoints that never required login in the first place. Failing
    open to anonymous here means a stale token degrades gracefully: an
    AllowAny view still works, and an IsAuthenticated view still ends up
    401'ing via the permission check instead, just with a generic
    "not authenticated" reason rather than "invalid token"."""

    def authenticate(self, request):
        try:
            return super().authenticate(request)
        except (InvalidToken, TokenError, ValueError, TypeError):
            return None
