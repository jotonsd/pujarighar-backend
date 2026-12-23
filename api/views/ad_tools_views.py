"""Ads Center tools: duplicate, festival planner, A/B tests, alert log."""
import logging
from datetime import datetime, timedelta

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import AdAbTest, AdFestival, AdWatchEvent, ScheduledBoost, SocialPost
from api.permissions import IsAdmin
from api.services import ad_boost_runner as runner
from api.services import ad_tools_service as tools
from api.services import social_ads_service as ads
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)
_PERMS = [IsAuthenticated, IsAdmin]


def _error(message: str, detail: str, code: int = 422):
    return ApiResponse(message=message, errors=detail, status_code=code)


def _id_ok(v: str) -> bool:
    return str(v).isdigit() and 5 <= len(str(v)) <= 30


# ── Duplicate ───────────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes(_PERMS)
def duplicate_ad(request, ad_id):
    if not _id_ok(ad_id):
        return _error('Invalid ad', 'Invalid ad id')
    try:
        campaign_id = tools.duplicate(ad_id, request.data)
    except runner.BoostError as e:
        return _error(e.title, e.detail, e.code)
    logger.info(f'Ad {ad_id} duplicated by {request.user.email}: campaign {campaign_id}')
    return ApiResponse(message='Boost created', data={'campaign_id': campaign_id}, status_code=201)


# ── Festivals + planned boosts ──────────────────────────────────────────────────

def _festival(f: AdFestival) -> dict:
    return {'id': str(f.id), 'name_bn': f.name_bn, 'name_en': f.name_en, 'date': f.date.isoformat(), 'note': f.note}


def _planned(b: ScheduledBoost) -> dict:
    p = b.post
    return {
        'id': str(b.id), 'festival_id': str(b.festival_id) if b.festival_id else None,
        'post': {'id': str(p.id), 'message': (p.message or '')[:120], 'status': p.status},
        'platform': b.platform, 'payload': b.payload, 'start_at': b.start_at.isoformat(),
        'status': b.status, 'campaign_id': b.campaign_id, 'error': b.error,
    }


def _festival_fields(d) -> tuple[dict | None, str]:
    name = (d.get('name_bn') or '').strip()
    if not name:
        return None, 'Give the festival a name'
    try:
        day = datetime.strptime(str(d.get('date') or ''), '%Y-%m-%d').date()
    except ValueError:
        return None, 'Date must be YYYY-MM-DD'
    return {'name_bn': name[:120], 'name_en': (d.get('name_en') or '').strip()[:120],
            'date': day, 'note': (d.get('note') or '').strip()[:300]}, ''


@api_view(['GET', 'POST'])
@permission_classes(_PERMS)
def festivals(request):
    if request.method == 'POST':
        fields, err = _festival_fields(request.data)
        if err:
            return _error('Invalid festival', err)
        f = AdFestival.objects.create(**fields)
        return ApiResponse(message='Saved', data=_festival(f), status_code=201)
    since = timezone.localdate() - timedelta(days=30)
    fests = AdFestival.objects.filter(date__gte=since)
    boosts = ScheduledBoost.objects.select_related('post').filter(
        start_at__gte=timezone.now() - timedelta(days=30)).exclude(status=ScheduledBoost.STATUS_CANCELLED)
    return ApiResponse(message='OK', data={
        'festivals': [_festival(f) for f in fests],
        'boosts': [_planned(b) for b in boosts],
    })


@api_view(['PATCH', 'DELETE'])
@permission_classes(_PERMS)
def festival_detail(request, pk):
    f = AdFestival.objects.filter(pk=pk).first()
    if not f:
        return _error('Not found', 'Festival not found', 404)
    if request.method == 'DELETE':
        if f.boosts.filter(status=ScheduledBoost.STATUS_PENDING).exists():
            return _error('Has planned boosts', 'Cancel its planned boosts first')
        f.delete()
        return ApiResponse(message='Deleted')
    fields, err = _festival_fields({**_festival(f), **request.data})
    if err:
        return _error('Invalid festival', err)
    for k, v in fields.items():
        setattr(f, k, v)
    f.save()
    return ApiResponse(message='Saved', data=_festival(f))


@api_view(['POST'])
@permission_classes(_PERMS)
def plan_boost(request):
    """{post_id, platform, festival_id?, start_at (ISO with zone), …boost screen's choices}."""
    d = request.data
    post = SocialPost.objects.filter(pk=d.get('post_id')).first()
    if not post or post.post_type != SocialPost.TYPE_FEED:
        return _error('Not found', 'Pick a feed post')
    platform = d.get('platform')
    if platform not in (post.platforms or []):
        return _error('Invalid platform', 'The post is not on that platform')
    if post.status not in (SocialPost.STATUS_SCHEDULED, SocialPost.STATUS_PUBLISHING, SocialPost.STATUS_PUBLISHED):
        return _error('Not live', 'The post is not published or scheduled')
    start = parse_datetime(str(d.get('start_at') or ''))
    if not start or timezone.is_naive(start):
        return _error('Invalid start', 'start_at must be an ISO datetime with time zone')
    if start < timezone.now() - timedelta(minutes=5):
        return _error('Invalid start', 'The start time is in the past')
    if post.status != SocialPost.STATUS_PUBLISHED and post.scheduled_at and start < post.scheduled_at:
        return _error('Invalid start', 'The boost must start after the post is published')
    festival = None
    if d.get('festival_id'):
        festival = AdFestival.objects.filter(pk=d['festival_id']).first()
        if not festival:
            return _error('Not found', 'Festival not found', 404)
    try:
        c = runner.clean({**d, 'platform': platform})
    except runner.BoostError as e:
        return _error(e.title, e.detail, e.code)
    payload = {**{k: c[k] for k in ('goal', 'destination', 'budget_type', 'days', 'targeting', 'placements')},
               'budget': str(c['budget']),
               'hours': {'start': c['hours'][0], 'end': c['hours'][1]} if c['hours'] else None}
    b = ScheduledBoost.objects.create(festival=festival, post=post, platform=platform, payload=payload,
                                      start_at=start, created_by=request.user)
    return ApiResponse(message='Planned', data=_planned(b), status_code=201)


@api_view(['DELETE'])
@permission_classes(_PERMS)
def cancel_planned_boost(request, pk):
    b = ScheduledBoost.objects.filter(pk=pk, status=ScheduledBoost.STATUS_PENDING).first()
    if not b:
        return _error('Not found', 'Only a boost that has not started can be cancelled', 404)
    b.status = ScheduledBoost.STATUS_CANCELLED
    b.save(update_fields=['status', 'updated_at'])
    return ApiResponse(message='Cancelled')


# ── A/B tests ───────────────────────────────────────────────────────────────────

def _test(t: AdAbTest, live: bool) -> dict:
    out = {'id': str(t.id), 'name': t.name, 'kind': t.kind, 'goal': t.goal, 'budget': str(t.budget),
           'budget_type': t.budget_type, 'days': t.days, 'ends_at': t.ends_at.isoformat(), 'status': t.status,
           'created_at': t.created_at.isoformat(), 'variants': t.variants, 'results': None, 'error': ''}
    if live:
        try:
            out['results'] = tools.ab_results(t)
        except Exception as e:  # noqa: BLE001
            out['error'] = str(e)[:200]
    return out


@api_view(['GET', 'POST'])
@permission_classes(_PERMS)
def ab_tests(request):
    if request.method == 'POST':
        d = request.data
        name = (d.get('name') or '').strip() or 'A/B test'
        try:
            t = tools.create_ab_test(name=name, kind=d.get('kind'), payload=d, variants=d.get('variants') or [],
                                     user=request.user)
        except runner.BoostError as e:
            return _error(e.title, e.detail, e.code)
        logger.info(f'A/B test {t.id} by {request.user.email}: {[v["campaign_id"] for v in t.variants]}')
        return ApiResponse(message='Started', data=_test(t, live=False), status_code=201)
    tests = list(AdAbTest.objects.all()[:10])
    return ApiResponse(message='OK', data=[_test(t, live=True) for t in tests])


@api_view(['POST'])
@permission_classes(_PERMS)
def stop_ab_test(request, pk):
    t = AdAbTest.objects.filter(pk=pk).first()
    if not t:
        return _error('Not found', 'Test not found', 404)
    errors = []
    for v in t.variants:
        try:
            ads.set_campaign_status(v['campaign_id'], 'pause')
        except Exception as e:  # noqa: BLE001
            errors.append(str(e)[:150])
    t.status = AdAbTest.STATUS_STOPPED
    t.save(update_fields=['status', 'updated_at'])
    return ApiResponse(message='Stopped', data={'errors': errors})


# ── Alert log ───────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes(_PERMS)
def ad_watch_events(request):
    import re
    rows = AdWatchEvent.objects.all()[:30]
    strip = re.compile(r'<[^>]+>')
    return ApiResponse(message='OK', data=[
        {'id': str(e.id), 'kind': e.kind, 'ad_id': e.ad_id, 'at': e.created_at.isoformat(),
         'text': strip.sub('', e.message).replace('&lt;', '<').replace('&gt;', '>').replace('&amp;', '&')}
        for e in rows])
