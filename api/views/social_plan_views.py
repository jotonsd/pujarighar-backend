"""AI post plan: make drafts, have them written, review, then schedule.
Viewing needs social_posts.view; everything else social_posts.create — the
same permission that already allows posting by hand."""
import logging
import uuid
from datetime import date, datetime

from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import Product, SocialPost
from api.permissions import has_permission
from api.services import social_plan_service as plan
from api.services import social_post_service as sps
from api.utils.response import ApiResponse
from api.views.social_post_views import _serialize

logger = logging.getLogger(__name__)
CAN_VIEW = [IsAuthenticated, has_permission('social_posts', 'view')]
CAN_POST = [IsAuthenticated, has_permission('social_posts', 'create')]


def _error(message: str, detail: str, code: int = 422):
    return ApiResponse(message=message, errors=detail, status_code=code)


def _serialize_draft(p: SocialPost, names: dict) -> dict:
    return {**_serialize(p), 'ai_type': p.ai_type, 'ai_note': p.ai_note,
            'products': [names[i] for i in p.product_ids if i in names], 'problem': plan.problem_with(p)}


def _one(post: SocialPost):
    names = {p.id: {'id': p.id, 'name_bn': p.name_bn, 'name_en': p.name_en} for p in Product.objects.filter(id__in=post.product_ids)}
    return _serialize_draft(post, names)


@api_view(['GET'])
@permission_classes(CAN_VIEW)
def list_social_plan(request):
    drafts = list(SocialPost.objects.select_related('posted_by').filter(status=SocialPost.STATUS_DRAFT).order_by('scheduled_at'))
    ids = {i for d in drafts for i in d.product_ids}
    names = {p.id: {'id': p.id, 'name_bn': p.name_bn, 'name_en': p.name_en} for p in Product.objects.filter(id__in=ids)}
    return ApiResponse(message='Plan', data=[_serialize_draft(d, names) for d in drafts])


@api_view(['POST'])
@permission_classes(CAN_POST)
def create_social_plan(request):
    d = request.data
    platforms = [p for p in (sps.FB, sps.IG) if p in (d.get('platforms') or [])]
    if not platforms:
        return _error('Choose a platform', 'অন্তত একটি প্ল্যাটফর্ম বেছে নিন')
    try:
        start, end = date.fromisoformat(d['from']), date.fromisoformat(d['to'])
        times = [datetime.strptime(str(t), '%H:%M').time() for t in d.get('times') or []]
        ids = None if d.get('product_ids') is None else [int(i) for i in d['product_ids']]
        offer = None
        if d.get('offer'):
            o = d['offer']
            offer = {'type': o['type'], 'text': str(o.get('text') or '').strip()[:500],
                     'start': date.fromisoformat(o['from']), 'end': date.fromisoformat(o['to'])}
    except (KeyError, TypeError, ValueError):
        return _error('Invalid plan', 'তারিখ, সময় বা পণ্য ঠিক নেই')
    if not 1 <= len(set(times)) <= plan.MAX_PER_DAY:
        return _error('Invalid times', f'দিনে ১ থেকে {plan.MAX_PER_DAY}টি আলাদা সময় দিন')
    if offer and (offer['type'] not in plan.SALE_TYPES or not offer['text'] or offer['start'] > offer['end']):
        return _error('Invalid offer', 'অফারের ধরন, বিবরণ ও তারিখ দিন')
    try:
        count = plan.create_drafts(
            user=request.user, start=start, end=end, times=times, platforms=platforms, product_ids=ids,
            mix=bool(d.get('mix')), note=str(d.get('note') or '').strip()[:500], offer=offer)
    except plan.PlanError as e:
        return _error('Could not make the plan', str(e))
    logger.info(f'AI post plan: {count} drafts by {request.user.email}')
    return ApiResponse(message='Planned', data={'count': count}, status_code=201)


@api_view(['PUT', 'DELETE'])
@permission_classes(CAN_POST)
def social_plan_detail(request, pk):
    qs = SocialPost.objects.filter(pk=pk, status=SocialPost.STATUS_DRAFT)
    post = qs.first()
    if not post:
        return _error('Not found', 'পোস্টটি আর প্ল্যানে নেই', 404)
    if request.method == 'DELETE':
        qs.delete()  # never public, and its photos belong to the product
        return ApiResponse(message='Removed', data={'id': str(pk)})
    changes = {}
    if 'message' in request.data:
        changes['message'] = str(request.data['message'] or '').strip()
    if 'scheduled_at' in request.data:
        at = parse_datetime(str(request.data['scheduled_at']))
        if not at or timezone.is_naive(at) or not plan.MIN_AHEAD <= at - timezone.now() <= plan.MAX_AHEAD:
            return _error('Invalid time', 'সময় এখন থেকে ২ মিনিট থেকে ৬০ দিনের মধ্যে দিন')
        changes['scheduled_at'] = at
    qs.update(**changes, updated_at=timezone.now())
    post.refresh_from_db()
    return ApiResponse(message='Saved', data=_one(post))


@api_view(['POST'])
@permission_classes(CAN_POST)
def write_social_plan(request, pk):
    post = SocialPost.objects.filter(pk=pk, status=SocialPost.STATUS_DRAFT).first()
    if not post:
        return _error('Not found', 'পোস্টটি আর প্ল্যানে নেই', 404)
    try:
        plan.write_draft(post, str(request.data.get('instruction') or '')[:500])
    except RuntimeError as e:
        return _error('AI unavailable', str(e), 503)
    except Exception as e:
        logger.warning(f'AI plan caption failed: {e}')
        return _error('AI unavailable', 'Gemini উত্তর দেয়নি, একটু পরে আবার চেষ্টা করুন', 503)
    post.refresh_from_db()
    return ApiResponse(message='Written', data=_one(post))


def _ids(request) -> list[str]:
    out = []
    for i in (request.data.get('ids') or [])[:plan.MAX_DRAFTS]:
        try:
            out.append(str(uuid.UUID(str(i))))
        except ValueError:
            continue
    return out


@api_view(['POST'])
@permission_classes(CAN_POST)
def approve_social_plan(request):
    done, skipped = plan.approve(_ids(request), request.user)
    logger.info(f'AI post plan: {done} approved, {len(skipped)} held back by {request.user.email}')
    return ApiResponse(message='Scheduled', data={'scheduled': done, 'skipped': skipped})


@api_view(['POST'])
@permission_classes(CAN_POST)
def clear_social_plan(request):
    count, _ = SocialPost.objects.filter(pk__in=_ids(request), status=SocialPost.STATUS_DRAFT).delete()
    return ApiResponse(message='Cleared', data={'removed': count})
