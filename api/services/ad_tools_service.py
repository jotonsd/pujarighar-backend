"""Duplicate a boost, A/B tests and the alert log (see ad_watch_service for
alerts/rules and planned festival boosts)."""
import logging
from datetime import timedelta
from decimal import Decimal

from django.utils import timezone

from api.models import AdAbTest, SocialPost
from api.services import ad_boost_runner as runner
from api.services import social_ads_service as ads
from api.services.social_post_service import MetaError

logger = logging.getLogger(__name__)

_DEST_KEY = {v: k for k, v in ads.DESTINATIONS.items()}
_GOAL_OF = {opt: goal for goal, (_, opt) in ads.GOALS.items()}


# ── Duplicate ───────────────────────────────────────────────────────────────────

def ad_source(ad_id: str) -> dict:
    """What a boost was made of: its post and settings (to run it again)."""
    account, token, _ = ads._ads_credentials()
    ad = ads._get(ad_id, token, fields='account_id,creative{effective_object_story_id,effective_instagram_media_id,body},'
                                        'adset{optimization_goal,destination_type,targeting}')
    if str(ad.get('account_id') or '') != account.removeprefix('act_'):
        raise MetaError('This ad belongs to a different ad account.')
    creative, adset = ad.get('creative') or {}, ad.get('adset') or {}
    goal = _GOAL_OF.get(adset.get('optimization_goal') or '')
    if not goal:
        raise MetaError("This ad's goal can't be copied here — duplicate it in Ads Manager.")
    if creative.get('effective_object_story_id'):
        platform, media = 'facebook', creative['effective_object_story_id']
    elif creative.get('effective_instagram_media_id'):
        platform, media = 'instagram', creative['effective_instagram_media_id']
    else:
        raise MetaError("This ad isn't a boosted post, so it can't be copied here.")
    t = adset.get('targeting') or {}
    return {
        'platform': platform, 'media_id': media, 'goal': goal,
        'destination': _DEST_KEY.get(adset.get('destination_type') or '', 'AUTO') if goal == 'MESSAGES' else '',
        'placements': t.get('publisher_platforms') or ['facebook', 'instagram'],
        'label': runner.label_of(None, creative.get('body') or ''),
    }


def duplicate(ad_id: str, payload: dict) -> str:
    """New boost of the same post with the same goal; budget, dates and
    (optionally) audience from payload. Returns the new campaign id."""
    try:
        src = ad_source(ad_id)
    except MetaError as e:
        raise runner.BoostError('Meta refused the request', str(e), 502)
    c = runner.clean({**payload, 'goal': src['goal'], 'destination': payload.get('destination') or src['destination'],
                      'placements': src['placements']})
    return runner.run(platform=src['platform'], media_id=src['media_id'], label=src['label'], c=c)


# ── A/B tests ───────────────────────────────────────────────────────────────────

def create_ab_test(*, name: str, kind: str, payload: dict, variants: list[dict], user) -> AdAbTest:
    """variants: two of {post_id, platform, targeting}. Budget is per variant.
    If the second boost fails, the first is stopped again."""
    if kind not in (AdAbTest.KIND_AUDIENCE, AdAbTest.KIND_POST) or len(variants) != 2:
        raise runner.BoostError('Invalid test', 'An A/B test needs exactly two versions')
    c = runner.clean({**payload, 'targeting': variants[0].get('targeting') or {}})
    if c['days'] < 3:
        raise runner.BoostError('Too short', 'Run an A/B test for at least 3 days')
    made: list[dict] = []
    try:
        for label, v in zip('AB', variants):
            post = SocialPost.objects.filter(pk=v.get('post_id')).first()
            if not post:
                raise runner.BoostError('Not found', f'Post for version {label} not found', 404)
            platform = v.get('platform') or 'facebook'
            cv = {**c, 'targeting': runner.clean_targeting(v.get('targeting') or {})}
            campaign = runner.run(platform=platform, media_id=runner.media_of(post, platform),
                                  label=f'A/B {label} · {name[:30]}', c=cv)
            made.append({'label': label, 'post_id': str(post.pk), 'platform': platform,
                         'targeting': cv['targeting'], 'campaign_id': campaign})
    except runner.BoostError:
        for m in made:
            try:
                ads.set_campaign_status(m['campaign_id'], 'stop')
            except Exception as e:  # noqa: BLE001
                logger.warning(f'A/B cleanup of {m["campaign_id"]} failed: {e}')
        raise
    return AdAbTest.objects.create(
        name=name[:120], kind=kind, goal=c['goal'], variants=made, budget=c['budget'],
        budget_type=c['budget_type'], days=c['days'], ends_at=timezone.now() + timedelta(days=c['days']), created_by=user,
    )


MIN_RESULTS = 10


def ab_results(test: AdAbTest) -> dict:
    """Live numbers per version and the winner (lowest cost per result, once
    the test ended and both have at least MIN_RESULTS results)."""
    _, token, _ = ads._ads_credentials()
    result_type = ads._RESULT_ACTION.get(ads.GOALS[test.goal][1], 'post_engagement')
    rows = []
    for v in test.variants:
        try:
            data = ads._get(f'{v["campaign_id"]}/insights', token, date_preset='maximum',
                            fields='spend,reach,impressions,clicks,ctr,actions').get('data') or [{}]
            row = data[0] if data else {}
            spend = Decimal(str(row.get('spend') or 0))
            reach = int(row.get('reach') or 0)
            results = reach if test.goal == 'REACH' else ads._action(row.get('actions'), result_type)
            rows.append({**v, 'spend': str(spend), 'reach': reach, 'results': results,
                         'clicks': int(row.get('clicks') or 0), 'ctr': row.get('ctr'),
                         'cost_per_result': str((spend / results).quantize(Decimal('0.01'))) if results else None,
                         'error': ''})
        except Exception as e:  # noqa: BLE001
            rows.append({**v, 'spend': '0', 'reach': 0, 'results': 0, 'clicks': 0, 'ctr': None,
                         'cost_per_result': None, 'error': str(e)[:200]})
    ended = timezone.now() >= test.ends_at or test.status == AdAbTest.STATUS_STOPPED
    enough = all(r['results'] >= MIN_RESULTS for r in rows)
    winner = None
    if ended and enough:
        a, b = rows
        ca, cb = Decimal(a['cost_per_result']), Decimal(b['cost_per_result'])
        winner = 'A' if ca < cb else 'B' if cb < ca else 'TIE'
    return {'ended': ended, 'enough_data': enough, 'winner': winner, 'variants': rows, 'min_results': MIN_RESULTS}
