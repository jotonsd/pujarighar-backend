"""Social Post extras: comments inbox, insights, templates and AI captions."""
import logging
from datetime import date

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import SocialPost, SocialTemplate
from api.permissions import has_permission
from api.services import social_engagement_service as ses
from api.services.social_post_service import MetaError
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)

MAX_REPLY = 8000


def _error(message: str, detail: str, code: int = 422):
    return ApiResponse(message=message, errors=detail, status_code=code)


def _meta(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs), None
    except MetaError as e:
        return None, _error('Meta refused the request', str(e), 502)
    except Exception as e:
        logger.error(f'Meta call failed: {e}', exc_info=True)
        return None, _error('Could not reach Meta', str(e), 502)


# ── Comments ────────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def list_social_comments(request):
    platform = request.query_params.get('platform') or 'all'
    status = request.query_params.get('status') or 'all'
    try:
        posts = max(1, min(int(request.query_params.get('posts') or 10), 25))
    except ValueError:
        posts = 10
    if platform not in ('all', ses.FB, ses.IG) or status not in ('all', 'unreplied', 'hidden'):
        return _error('Invalid filter', 'Unknown platform or status')
    data, err = _meta(ses.list_comments, platform, status, posts)
    return err or ApiResponse(message='Comments', data=data)


def _comment_target(platform: str, comment_id: str):
    if platform not in (ses.FB, ses.IG) or not ses.valid_comment_id(comment_id):
        return _error('Invalid comment', 'Unknown platform or comment id')
    return None


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def reply_social_comment(request, platform, comment_id):
    if bad := _comment_target(platform, comment_id):
        return bad
    message = (request.data.get('message') or '').strip()
    if not message:
        return _error('Empty reply', 'Write a reply first')
    if len(message) > MAX_REPLY:
        return _error('Too long', f'Reply must be under {MAX_REPLY} characters')
    reply_id, err = _meta(ses.reply_comment, platform, comment_id, message)
    if err:
        return err
    logger.info(f'{request.user.email} replied to {platform} comment {comment_id}')
    return ApiResponse(message='Replied', data={'id': reply_id})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def hide_social_comment(request, platform, comment_id):
    if bad := _comment_target(platform, comment_id):
        return bad
    hidden = bool(request.data.get('hidden', True))
    _, err = _meta(ses.hide_comment, platform, comment_id, hidden)
    if err:
        return err
    logger.info(f'{request.user.email} {"hid" if hidden else "unhid"} {platform} comment {comment_id}')
    return ApiResponse(message='Updated', data={'hidden': hidden})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def delete_social_comment(request, platform, comment_id):
    if bad := _comment_target(platform, comment_id):
        return bad
    _, err = _meta(ses.delete_comment, comment_id)
    if err:
        return err
    logger.info(f'{request.user.email} deleted {platform} comment {comment_id}')
    return ApiResponse(message='Deleted', data={'id': comment_id})


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_story_media(request, pk):
    post = SocialPost.objects.filter(pk=pk, post_type=SocialPost.TYPE_STORY).first()
    if not post:
        return _error('Not found', 'স্টোরিটি পাওয়া যায়নি', 404)
    data, err = _meta(ses.story_media, post)
    return err or ApiResponse(message='Story', data=data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_post_comments(request, platform, post_id):
    if bad := _comment_target(platform, post_id):
        return bad
    data, err = _meta(ses.post_comments, platform, post_id)
    return err or ApiResponse(message='Comments', data=data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def suggest_comment_replies(request):
    d = request.data
    platform, post_id = str(d.get('platform') or ''), str(d.get('post_id') or '')
    if bad := _comment_target(platform, post_id):
        return bad
    comment = str(d.get('comment') or '').strip()[:2000]
    if not comment:
        return _error('Empty comment', 'এই কমেন্টে কোনো লেখা নেই')
    thread = [str(x)[:500] for x in (d.get('thread') if isinstance(d.get('thread'), list) else [])][-6:]
    try:
        replies = ses.suggest_replies(platform, post_id, comment, str(d.get('post_text') or ''), thread)
    except RuntimeError as e:
        return _error('AI unavailable', str(e), 503)
    except Exception as e:
        logger.warning(f'AI comment replies failed: {e}')
        return _error('AI unavailable', 'AI উত্তর দেয়নি — একটু পরে আবার চেষ্টা করুন', 503)
    return ApiResponse(message='Replies', data={'replies': replies})


# ── Post engagement (reactions by type, comments, shares) ───────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_engagement(request):
    split = lambda v: [x for x in (v or '').split(',') if x]  # noqa: E731
    data, err = _meta(ses.get_engagement, split(request.query_params.get('fb')), split(request.query_params.get('ig')))
    return err or ApiResponse(message='Engagement', data=data)


# ── Insights ────────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_insights(request):
    q = request.query_params
    try:
        days = int(q.get('days') or 30)
    except ValueError:
        days = 30
    try:
        date_from = date.fromisoformat(q['from']) if q.get('from') else None
        date_to = date.fromisoformat(q['to']) if q.get('to') else None
        ses.resolve_range(days, date_from, date_to)
    except ValueError as e:
        msg = str(e) if any('\u0980' <= ch <= '\u09ff' for ch in str(e)) else 'তারিখ ঠিক নেই'
        return _error(msg, msg)
    data, err = _meta(ses.get_insights, days, q.get('refresh') == '1', date_from, date_to)
    return err or ApiResponse(message='Insights', data=data)


# ── Templates ───────────────────────────────────────────────────────────────────

def _serialize_template(t: SocialTemplate) -> dict:
    return {
        'id': str(t.id), 'name': t.name, 'kind': t.kind, 'text': t.text,
        'created_by': t.created_by.email if t.created_by else None,
        'updated_at': t.updated_at.isoformat(),
    }


def _template_fields(data) -> tuple[dict | None, str | None]:
    name = (data.get('name') or '').strip()
    text = (data.get('text') or '').strip()
    kind = data.get('kind') or SocialTemplate.KIND_CAPTION
    if not name or len(name) > 100:
        return None, 'Name is required (up to 100 characters)'
    if not text:
        return None, 'Text is required'
    if len(text) > 5000:
        return None, 'Text must be under 5000 characters'
    if kind not in (SocialTemplate.KIND_CAPTION, SocialTemplate.KIND_HASHTAGS):
        return None, 'Unknown template type'
    return {'name': name, 'text': text, 'kind': kind}, None


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_templates(request):
    if request.method == 'GET':
        qs = SocialTemplate.objects.select_related('created_by').all()
        return ApiResponse(message='Templates', data=[_serialize_template(t) for t in qs])
    if not has_permission('social_posts', 'create')().has_permission(request, None):
        return _error('Forbidden', 'You do not have permission to add templates', 403)
    fields, problem = _template_fields(request.data)
    if problem:
        return _error('Invalid template', problem)
    t = SocialTemplate.objects.create(**fields, created_by=request.user)
    return ApiResponse(message='Template saved', data=_serialize_template(t), status_code=201)


@api_view(['PUT', 'DELETE'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def social_template_detail(request, pk):
    t = SocialTemplate.objects.filter(pk=pk).first()
    if not t:
        return _error('Not found', 'Template not found', 404)
    if request.method == 'DELETE':
        t.delete()
        return ApiResponse(message='Template deleted', data={'id': str(pk)})
    fields, problem = _template_fields(request.data)
    if problem:
        return _error('Invalid template', problem)
    for k, v in fields.items():
        setattr(t, k, v)
    t.save()
    return ApiResponse(message='Template saved', data=_serialize_template(t))


# ── AI caption ──────────────────────────────────────────────────────────────────

@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def social_ai_caption(request):
    d = request.data
    try:
        product_ids = [int(x) for x in (d.get('product_ids') or [])][:10]
    except (TypeError, ValueError):
        return _error('Invalid products', 'product_ids must be numbers')
    instruction = str(d.get('instruction') or '')[:1000]
    draft = str(d.get('draft') or '')
    platforms = [p for p in (d.get('platforms') or []) if p in (ses.FB, ses.IG)] or [ses.FB]
    caption_type = str(d.get('type') or 'AUTO')
    if caption_type not in ses.CAPTION_TYPES:
        return _error('Invalid type', 'Unknown post type')
    if caption_type in ses.CAPTION_NEEDS_NOTE and not instruction.strip():
        return _error('More detail needed', ses.CAPTION_NEEDS_NOTE[caption_type])
    # A chosen type (e.g. New Year sale) is enough to write about by itself.
    if caption_type == 'AUTO' and not product_ids and not instruction.strip() and not draft.strip():
        return _error('Nothing to write about', 'Select a product or write what the post is about')
    try:
        text = ses.generate_caption(product_ids, instruction, draft, platforms, str(d.get('link') or ''), caption_type)
    except RuntimeError as e:
        return _error('AI unavailable', str(e), 503)
    except Exception as e:
        logger.warning(f'AI caption failed: {e}')
        return _error('AI unavailable', 'AI উত্তর দেয়নি, একটু পরে আবার চেষ্টা করুন', 503)
    return ApiResponse(message='Caption', data={'text': text})
