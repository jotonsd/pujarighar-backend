"""Admin control and history of automatic replies to Facebook comments."""
import logging

from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import SiteSetting, SocialAutoReply, SocialAutoReplyConfig
from api.permissions import has_permission
from api.services import social_auto_reply_service as sars
from api.utils.pagination import paginate_queryset
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)

MAX_VERSIONS = 5
MAX_LENGTH = 1000
MAX_DELAY = 60
SWITCHES = ('reply_questions', 'reply_location', 'reply_praise', 'reply_greetings')


def _error(message: str, detail: str, code: int = 422):
    return ApiResponse(message=message, errors=detail, status_code=code)


def _serialize(cfg: SocialAutoReplyConfig) -> dict:
    s = SiteSetting.get()
    return {
        'enabled':         cfg.enabled,
        'enabled_at':      cfg.enabled_at.isoformat() if cfg.enabled_at else None,
        'delay_minutes':   cfg.delay_minutes,
        **{key: getattr(cfg, key) for key in SWITCHES},
        'templates':       sars.templates_of(cfg),
        'defaults':        sars.DEFAULT_TEMPLATES,
        'last_checked_at': cfg.last_checked_at.isoformat() if cfg.last_checked_at else None,
        'last_error':      cfg.last_error,
        'whatsapp':        s.contact_phone.strip(),
        'address_bn':      s.address_bn.strip(),
        'address_en':      s.address_en.strip(),
        'ai_ready':        bool(s.gemini_api_key),
        'page_ready':      bool(s.facebook_page_id and s.facebook_page_access_token),
    }


def _clean_templates(raw):
    """(templates, problem)"""
    if not isinstance(raw, dict):
        return None, 'টেমপ্লেট ঠিক নেই'
    clean = {}
    for key in sars.DEFAULT_TEMPLATES:
        if not isinstance(raw.get(key), list):
            return None, 'টেমপ্লেট ঠিক নেই'
        versions = [str(t).strip() for t in raw[key] if str(t).strip()]
        if not versions:
            return None, 'প্রতিটি ধরনের জন্য অন্তত একটি লেখা দিন'
        if len(versions) > MAX_VERSIONS:
            return None, f'একটি ধরনে সর্বোচ্চ {MAX_VERSIONS}টি লেখা রাখা যাবে'
        if any(len(t) > MAX_LENGTH for t in versions):
            return None, f'প্রতিটি লেখা {MAX_LENGTH} অক্ষরের মধ্যে রাখুন'
        clean[key] = versions
    return clean, None


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_auto_reply(request):
    cfg = SocialAutoReplyConfig.get()
    if request.method == 'GET':
        return ApiResponse(message='Auto-reply', data=_serialize(cfg))
    if request.user.role.code != 'ADMIN':
        return _error('Not allowed', 'শুধু অ্যাডমিন এটি বদলাতে পারবেন', 403)

    d, fields = request.data, []
    for key in ('enabled', *SWITCHES):
        if key in d and not isinstance(d[key], bool):
            return _error('Invalid value', f'{key} must be true or false')
    if 'delay_minutes' in d:
        delay = d['delay_minutes']
        if isinstance(delay, bool) or not isinstance(delay, int) or not 0 <= delay <= MAX_DELAY:
            return _error('Invalid delay', f'০ থেকে {MAX_DELAY} মিনিটের মধ্যে দিন')
        cfg.delay_minutes = delay
        fields.append('delay_minutes')
    if 'templates' in d:
        cfg.templates, problem = _clean_templates(d['templates'])
        if problem:
            return _error('Invalid templates', problem)
        fields.append('templates')
    for key in SWITCHES:
        if key in d:
            setattr(cfg, key, d[key])
            fields.append(key)
    if 'enabled' in d:
        now = _serialize(cfg)
        if d['enabled'] and not now['page_ready']:
            return _error('Not connected', 'আগে সেটিংসে ফেসবুক পেজ যুক্ত করুন')
        if d['enabled'] and not now['ai_ready']:
            return _error('No AI key', 'সেটিংস → এআই সহায়তা থেকে Gemini API কী দিন')
        sars.switch(cfg, d['enabled'])
        fields += ['enabled', 'enabled_at', 'last_error']
    if fields:
        # Only these: the background check writes last_checked_at on the same row.
        cfg.save(update_fields=fields)
        logger.info(f'{request.user.email} changed comment auto-reply: {", ".join(fields)} (enabled={cfg.enabled})')
    return ApiResponse(message='Saved', data=_serialize(cfg))


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'view')])
def social_auto_reply_log(request):
    rows = SocialAutoReply.objects.all()
    status = request.query_params.get('status')
    if status in (SocialAutoReply.STATUS_REPLIED, SocialAutoReply.STATUS_SKIPPED, SocialAutoReply.STATUS_FAILED):
        rows = rows.filter(status=status)
    items, pagination = paginate_queryset(rows, request, default_page_size=10)
    return ApiResponse(message='Auto-reply history', pagination=pagination, data=[{
        'id': str(r.id), 'author': r.author, 'text': r.text, 'url': r.url, 'kind': r.kind, 'status': r.status,
        'reason': r.reason, 'reply': r.reply, 'commented_at': r.commented_at.isoformat(),
        'replied_at': r.replied_at.isoformat() if r.replied_at else None,
    } for r in items])
