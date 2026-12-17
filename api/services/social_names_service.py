"""Names of people who comment on the Facebook Page.

Facebook leaves the name out when we read a comment by someone without a role
on our Meta app. Its Page webhook ("feed") also carries the sender's name, so
it is kept from there and filled in by social_engagement_service.
"""
import hashlib
import hmac
import logging
import secrets

from django.utils import timezone

from api.models import SocialAutoReplyConfig, SocialCommenter
from api.services.social_engagement_service import comment_key
from api.services.social_post_service import _credentials, _post

logger = logging.getLogger(__name__)


def verify_token(cfg: SocialAutoReplyConfig) -> str:
    """Typed in at Meta when the webhook is added; made up here once."""
    if not cfg.webhook_verify_token:
        SocialAutoReplyConfig.objects.filter(pk=cfg.pk, webhook_verify_token='').update(webhook_verify_token=secrets.token_hex(16))
        cfg.refresh_from_db(fields=['webhook_verify_token'])
    return cfg.webhook_verify_token


def signed_by_meta(cfg: SocialAutoReplyConfig, body: bytes, signature: str) -> bool:
    if not cfg.webhook_app_secret:
        return False
    ours = 'sha256=' + hmac.new(cfg.webhook_app_secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(ours.encode(), (signature or '').encode())


def connect() -> None:
    """Ask Facebook to send this Page's feed events to our app."""
    page_id, token = _credentials()
    _post(f'{page_id}/subscribed_apps', token, {'subscribed_fields': 'feed'})


def handle(payload: dict) -> None:
    for entry in payload.get('entry') or []:
        for change in entry.get('changes') or []:
            value = change.get('value') or {}
            if change.get('field') != 'feed' or value.get('item') != 'comment':
                continue
            key = comment_key(str(value.get('comment_id') or ''))
            if not key:
                continue
            if value.get('verb') == 'remove':
                SocialCommenter.objects.filter(comment_key=key).delete()
                continue
            who = value.get('from') or {}
            if str(who.get('id') or '') == str(entry.get('id')):
                continue  # the Page itself
            name = str(who.get('name') or '').strip()[:200]
            if name:
                SocialCommenter.objects.update_or_create(
                    comment_key=key, defaults={'name': name, 'author_id': str(who.get('id') or '')[:64]})
            SocialAutoReplyConfig.objects.filter(pk=1).update(webhook_last_at=timezone.now(), webhook_last_named=bool(name))
            logger.info(f'Facebook webhook: comment {key}, name {"included" if name else "missing"}')
