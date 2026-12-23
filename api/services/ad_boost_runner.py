"""One way to start a boost, shared by the boost screen, duplicate, the
festival planner (run by the heartbeat, no request) and A/B tests: checks the
choices, finds the post's live id and creates the campaign."""
import logging
from decimal import Decimal, InvalidOperation

from api.models import SocialPost
from api.services import social_ads_service as ads
from api.services import social_post_service as sps

logger = logging.getLogger(__name__)


class BoostError(Exception):
    def __init__(self, title: str, detail: str, code: int = 422):
        super().__init__(detail)
        self.title, self.detail, self.code = title, detail, code


def clean_targeting(t) -> dict:
    if not isinstance(t, dict):
        raise BoostError('Invalid targeting', 'targeting must be an object')
    try:
        age_min, age_max = int(t.get('age_min', 13)), int(t.get('age_max', 65))
    except (TypeError, ValueError):
        raise BoostError('Invalid age', 'Age must be a number')
    if not (13 <= age_min <= age_max <= 65):
        raise BoostError('Invalid age', 'Age must be between 13 and 65')
    if age_min < 18 and (t.get('interests') or t.get('genders') in ([1], [2])):
        raise BoostError('Not allowed by Meta', 'Interest or gender targeting needs minimum age 18 or more')
    return {**t, 'age_min': age_min, 'age_max': age_max}


def clean(d: dict) -> dict:
    """The boost screen's payload → checked values (raises BoostError)."""
    goal = d.get('goal')
    if goal not in ads.GOALS:
        raise BoostError('Invalid goal', 'Choose a goal')
    destination = d.get('destination') or ''
    if goal == 'MESSAGES' and destination not in ads.DESTINATIONS:
        raise BoostError('Invalid destination', 'Choose Automatic, or one or two of Messenger, WhatsApp and Instagram DM')
    budget_type = d.get('budget_type')
    if budget_type not in ('DAILY', 'LIFETIME'):
        raise BoostError('Invalid budget', 'Choose daily or total budget')
    try:
        budget = Decimal(str(d.get('budget')))
        days = int(d.get('days') or 0)
    except (InvalidOperation, TypeError, ValueError):
        raise BoostError('Invalid budget', 'Budget and days must be numbers')
    if not budget.is_finite() or budget <= 0:
        raise BoostError('Invalid budget', 'Budget must be more than 0')
    # days=0: runs continuously until paused or stopped (Meta allows that only with a daily budget).
    if days == 0 and budget_type != 'DAILY':
        raise BoostError('Invalid duration', 'Running continuously needs a daily budget')
    if days < 0 or days > 90:
        raise BoostError('Invalid duration', 'Duration must be 1-90 days, or continuous')
    targeting = clean_targeting(d.get('targeting') or {})
    placements = [p for p in (d.get('placements') or []) if p in ('facebook', 'instagram')] or ['facebook', 'instagram']
    # Business hours: {"start": 9, "end": 22} — shown only between those hours each day.
    hours = None
    raw_hours = d.get('hours')
    if raw_hours:
        try:
            hours = (int(raw_hours.get('start')), int(raw_hours.get('end')))
        except (AttributeError, TypeError, ValueError):
            raise BoostError('Invalid hours', 'Business hours must be numbers')
        if not (0 <= hours[0] < hours[1] <= 24):
            raise BoostError('Invalid hours', 'Business hours must be within 0-24, start before end')
        if budget_type != 'LIFETIME' or days < 1:
            raise BoostError('Invalid hours', 'Business hours need a total budget and an end date')
    return {
        'platform': d.get('platform'), 'goal': goal, 'destination': destination, 'budget_type': budget_type,
        'budget': budget, 'days': days, 'targeting': targeting, 'placements': placements, 'hours': hours,
    }


def media_of(post: SocialPost, platform: str) -> str:
    """The live Facebook post id / Instagram media id of one of our posts."""
    if post.post_type != SocialPost.TYPE_FEED:
        raise BoostError('Not supported', 'Only feed posts can be boosted, not stories')
    result = (post.results or {}).get(platform) or {}
    if platform not in (post.platforms or []) or result.get('status') != 'ok' or not result.get('ids'):
        raise BoostError('Not live', 'This post is not live on that platform')
    media = str(result['ids'][0])
    if platform == sps.FB and '_' not in media:  # a video's own id, not a post id
        raise BoostError('Not supported', 'Videos posted from AI Media can only be boosted on Facebook itself')
    return media


def label_of(post: SocialPost | None, fallback: str = '') -> str:
    text = ((post.message if post else '') or fallback or '').strip()
    return text.splitlines()[0] if text else ''


def run(*, platform: str, media_id: str, label: str, c: dict, creative_spec: dict | None = None) -> str:
    """Creates the boost; returns the campaign id (raises BoostError)."""
    try:
        account = ads.get_account_info()
    except sps.MetaError as e:
        raise BoostError('Meta refused the request', str(e), 502)
    except Exception as e:
        logger.error(f'Meta ads call failed: {e}', exc_info=True)
        raise BoostError('Could not reach Meta', str(e), 502)
    if account['status'] != 'ACTIVE':
        raise BoostError('Ad account not active', f"Ad account status: {account['status']}")
    try:
        return ads.create_boost(
            platform=platform, media_id=media_id, label=label, goal=c['goal'],
            destination=c['destination'], budget_type=c['budget_type'], budget=c['budget'],
            currency=account['currency'], days=c['days'], targeting=c['targeting'],
            placements=c['placements'], hours=c.get('hours'), creative_spec=creative_spec,
        )
    except sps.MetaError as e:
        minimum = ads.learn_min_daily(c['goal'], str(e))
        if minimum:
            # Remembered: the boost screen now starts from this for the goal.
            per = 'per day' if c['budget_type'] == 'DAILY' else 'per day of the run'
            raise BoostError('Budget too low', f'For this goal Meta needs at least {account["currency"]} {minimum} {per}. '
                                               f'Raise the budget and boost again.')
        raise BoostError('Meta refused the request', str(e), 502)
    except Exception as e:
        logger.error(f'Meta ads call failed: {e}', exc_info=True)
        raise BoostError('Could not reach Meta', str(e), 502)
