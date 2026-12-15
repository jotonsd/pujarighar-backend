"""Brings posts made outside this panel (in the Facebook app, Business Suite…)
into the Social Post feed. Only the text, time and link are stored; pictures,
reactions and comments are read live with the rest of the feed."""
import logging
from datetime import timezone as dt_timezone

from django.db import transaction
from django.utils.dateparse import parse_datetime

from api.models import SiteSetting, SocialPost
from api.services.social_post_service import FB, _credentials, _get

logger = logging.getLogger(__name__)

_LATEST = 50


def sync_page_posts() -> int:
    """Looks at the Page's latest posts; returns how many of our rows were added or completed."""
    page_id, token = _credentials()
    found = _get(f'{page_id}/published_posts', token, limit=_LATEST, fields=(
        'id,message,created_time,permalink_url,attachments{media_type,target{id}}'
    )).get('data', [])

    changed = 0
    with transaction.atomic():
        # One at a time, so two open panels never add the same post twice.
        SiteSetting.objects.select_for_update().filter(pk=SiteSetting.get().pk).first()
        # Asked only after reading from Facebook: a post of ours that is already there
        # is either still marked as going out (try again later) or has its id saved.
        if SocialPost.objects.filter(status=SocialPost.STATUS_PUBLISHING).exists():
            return 0
        known = {}
        for post in SocialPost.objects.exclude(results={}).only('id', 'results'):
            for mid in ((post.results or {}).get(FB) or {}).get('ids') or []:
                known[str(mid)] = post

        for item in found:
            attached = (item.get('attachments') or {}).get('data') or []
            if item['id'] in known or not (item.get('message') or attached):
                continue
            result = {'status': 'ok', 'ids': [item['id']], 'url': item.get('permalink_url') or f'https://www.facebook.com/{item["id"]}'}
            # A video is first known by its own id; with the post's id its reactions and boost work too.
            ours = next((known[t] for a in attached if (t := str((a.get('target') or {}).get('id'))) in known), None)
            if ours:
                SocialPost.objects.filter(pk=ours.pk).update(results={**ours.results, FB: {**ours.results[FB], **result, 'status': ours.results[FB]['status']}})
                changed += 1
                continue
            when = parse_datetime(item['created_time']).astimezone(dt_timezone.utc)
            post = SocialPost.objects.create(
                message=item.get('message') or '', platforms=[FB], results={FB: result},
                images=[{'source': 'facebook', 'video': any(a.get('media_type') == 'video' for a in attached)}] if attached else [],
                status=SocialPost.STATUS_PUBLISHED, scheduled_at=when, published_at=when,
            )
            SocialPost.objects.filter(pk=post.pk).update(created_at=when)  # the feed is sorted by it
            changed += 1
    if changed:
        logger.info(f'Social posts: {changed} brought in from the Facebook Page')
    return changed
