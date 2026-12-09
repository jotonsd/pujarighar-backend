from rest_framework_simplejwt.authentication import JWTAuthentication
from rest_framework_simplejwt.exceptions import InvalidToken


class SafeJWTAuthentication(JWTAuthentication):
    """JWTAuthentication, but treats a token whose `user_id` claim doesn't
    match the current PK type (e.g. a UUID claim from before the
    UUID->bigint migration, still sitting in an old session's stored
    token) as just an invalid token (401) instead of letting Django's
    ORM raise a raw ValueError/TypeError that surfaces as a 500."""

    def get_user(self, validated_token):
        try:
            return super().get_user(validated_token)
        except (ValueError, TypeError):
            raise InvalidToken('Token contains an invalid user identifier')
