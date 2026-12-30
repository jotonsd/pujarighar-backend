"""Admin → Dashboard → Market Demand (analyzer, keyword list, festival calendar).
Admin-only research pages; every endpoint is behind a role permission."""
from datetime import datetime

from rest_framework.decorators import api_view, parser_classes, permission_classes
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.permissions import IsAuthenticated

from api.models import AdFestival, MarketDemandRun, MarketKeyword, ScheduledBoost
from api.permissions import has_permission
from api.services import market_demand_service as svc
from api.utils.response import ApiResponse


def _error(detail: str, code: int = 422, message: str = 'Validation failed'):
    return ApiResponse(message=message, errors=detail, status_code=code)


def _allowed(request, module: str, action: str) -> bool:
    user = request.user
    return user.role.code == 'ADMIN' or user.role.permissions.filter(module=module, action=action).exists()


def _run(job: MarketDemandRun | None) -> dict | None:
    if not job:
        return None
    label = svc.STEP_LABELS.get(job.step, ('', ''))
    return {
        'id': str(job.id), 'status': job.status, 'step': job.step,
        'step_label_bn': label[0], 'step_label_en': label[1],
        'done': job.done, 'total': job.total, 'detail': job.detail, 'error': job.error, 'warnings': job.warnings,
        'is_auto': job.is_auto, 'created_at': job.created_at.isoformat(),
        'finished_at': job.finished_at.isoformat() if job.finished_at else None,
    }


def _meta() -> dict:
    return {
        'categories': [{'code': c, 'bn': bn, 'en': en} for c, (bn, en) in svc.CATEGORIES.items()],
        'festival_kinds': [{'code': c, 'bn': bn, 'en': en} for c, (bn, en) in svc.FESTIVAL_KINDS.items()],
    }


# ─── Analyzer ────────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('market_demand', 'view')])
def market_demand(request):
    svc.fail_stuck()
    svc.ensure_festivals()
    rows = svc.score_rows(list(MarketKeyword.objects.filter(is_active=True)))
    last_done = MarketDemandRun.objects.filter(status=MarketDemandRun.STATUS_DONE).first()
    return ApiResponse(message='OK', data={
        'rows': rows,
        'run': _run(MarketDemandRun.objects.first()),
        'last_done_at': last_done.finished_at.isoformat() if last_done and last_done.finished_at else None,
        'weights': {'demand': svc.W_DEMAND, 'scarcity': svc.W_SCARCITY, 'season': svc.W_SEASON},
        'anchor': svc.ANCHOR,
        **_meta(),
    })


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, has_permission('market_demand', 'view')])
def market_demand_run(request):
    if request.method == 'GET':
        svc.fail_stuck()
        return ApiResponse(message='OK', data=_run(MarketDemandRun.objects.first()))
    if not _allowed(request, 'market_demand', 'edit'):
        return _error('You do not have permission to run the analysis', 403, 'Forbidden')
    job = svc.start(user=request.user)
    if not job:
        return _error('একটি বিশ্লেষণ এখন চলছে — শেষ হওয়া পর্যন্ত অপেক্ষা করুন', 409)
    return ApiResponse(message='Started', data=_run(job), status_code=201)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('market_demand', 'edit')])
def market_demand_offline(request, pk):
    k = MarketKeyword.objects.filter(pk=pk).first()
    if not k:
        return _error('Keyword not found', 404, 'Not found')
    value = str(request.data.get('offline_availability', '')).upper()
    if value not in dict(MarketKeyword.OFFLINE_CHOICES):
        return _error('Choose EASY, RARE, NONE or empty')
    k.offline_availability = value
    k.save(update_fields=['offline_availability', 'updated_at'])
    return ApiResponse(message='Saved', data=svc.score_rows([k])[0])


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('market_demand', 'edit')])
@parser_classes([MultiPartParser, FormParser])
def market_demand_planner(request):
    f = request.FILES.get('file')
    if not f:
        return _error('Keyword Planner-এর CSV ফাইল দিন')
    if f.size > 5 * 1024 * 1024:
        return _error('ফাইলটি ৫ MB-এর বেশি')
    add_new = str(request.data.get('add_new', '')).lower() in ('1', 'true', 'yes')
    if add_new and not _allowed(request, 'market_keywords', 'create'):
        return _error('You do not have permission to add keywords', 403, 'Forbidden')
    try:
        result = svc.import_planner(f.read(), add_new=add_new)
    except ValueError as e:
        return _error(str(e))
    return ApiResponse(message='Imported', data=result)


# ─── Keyword list ────────────────────────────────────────────────────────────

def _keyword(k: MarketKeyword) -> dict:
    return {
        'id': str(k.id), 'name_bn': k.name_bn, 'name_en': k.name_en, 'category': k.category,
        'search_bn': k.search_bn, 'search_en': k.search_en, 'festival_kinds': k.festival_kinds,
        'is_active': k.is_active, 'trends_query': svc.trends_query(k), 'source': k.source,
        'analyzed': bool(k.trends_at or k.suggest_at or k.daraz_at),
    }


def _keyword_fields(d, partial: bool = False) -> tuple[dict | None, str]:
    out = {}
    if not partial or 'name_bn' in d:
        name = str(d.get('name_bn') or '').strip()
        if not name:
            return None, 'বাংলা নাম দিন'
        out['name_bn'] = name[:150]
    for f in ('name_en', 'search_bn', 'search_en'):
        if f in d:
            out[f] = str(d.get(f) or '').strip()[:150]
    if 'category' in d:
        cat = str(d.get('category') or 'OTHER')
        if cat not in svc.CATEGORIES:
            return None, 'Unknown category'
        out['category'] = cat
    if 'festival_kinds' in d:
        kinds = d.get('festival_kinds') or []
        if not isinstance(kinds, list) or any(x not in svc.FESTIVAL_KINDS for x in kinds):
            return None, 'Unknown festival'
        out['festival_kinds'] = list(dict.fromkeys(kinds))
    if 'is_active' in d:
        out['is_active'] = bool(d.get('is_active'))
    return out, ''


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, has_permission('market_keywords', 'view')])
def market_keywords(request):
    if request.method == 'POST':
        if not _allowed(request, 'market_keywords', 'create'):
            return _error('You do not have permission to add keywords', 403, 'Forbidden')
        fields, err = _keyword_fields(request.data)
        if err:
            return _error(err)
        if MarketKeyword.objects.filter(name_bn__iexact=fields['name_bn']).exists():
            return _error('এই নামে কীওয়ার্ড আগেই আছে')
        k = MarketKeyword.objects.create(**fields, source='MANUAL')
        return ApiResponse(message='Saved', data=_keyword(k), status_code=201)
    return ApiResponse(message='OK', data={
        'keywords': [_keyword(k) for k in MarketKeyword.objects.all()], **_meta()})


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated, has_permission('market_keywords', 'edit')])
def market_keyword_detail(request, pk):
    k = MarketKeyword.objects.filter(pk=pk).first()
    if not k:
        return _error('Keyword not found', 404, 'Not found')
    if request.method == 'DELETE':
        k.delete()
        return ApiResponse(message='Deleted')
    fields, err = _keyword_fields(request.data, partial=True)
    if err:
        return _error(err)
    if 'name_bn' in fields and MarketKeyword.objects.filter(
            name_bn__iexact=fields['name_bn']).exclude(pk=k.pk).exists():
        return _error('এই নামে কীওয়ার্ড আগেই আছে')
    for f, v in fields.items():
        setattr(k, f, v)
    k.save()
    return ApiResponse(message='Saved', data=_keyword(k))


# ─── Festival calendar (same table the Ads Center's festival planner uses) ──

def _festival(f: AdFestival) -> dict:
    return {'id': str(f.id), 'name_bn': f.name_bn, 'name_en': f.name_en,
            'date': f.date.isoformat(), 'note': f.note, 'kind': f.kind, 'is_auto': f.is_auto}


def _festival_fields(d) -> tuple[dict | None, str]:
    name = str(d.get('name_bn') or '').strip()
    if not name:
        return None, 'উৎসবের নাম দিন'
    try:
        day = datetime.strptime(str(d.get('date') or ''), '%Y-%m-%d').date()
    except ValueError:
        return None, 'তারিখ দিন (YYYY-MM-DD)'
    kind = str(d.get('kind') or '')
    if kind and kind not in svc.FESTIVAL_KINDS:
        return None, 'Unknown festival type'
    return {'name_bn': name[:120], 'name_en': str(d.get('name_en') or '').strip()[:120],
            'date': day, 'note': str(d.get('note') or '').strip()[:300], 'kind': kind}, ''


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, has_permission('market_festivals', 'view')])
def market_festivals(request):
    if request.method == 'POST':
        if not _allowed(request, 'market_festivals', 'create'):
            return _error('You do not have permission to add festivals', 403, 'Forbidden')
        fields, err = _festival_fields(request.data)
        if err:
            return _error(err)
        f = AdFestival.objects.create(**fields)
        return ApiResponse(message='Saved', data=_festival(f), status_code=201)
    svc.ensure_festivals()
    return ApiResponse(message='OK', data={
        'festivals': [_festival(f) for f in AdFestival.objects.filter(is_dismissed=False)], **_meta()})


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated, has_permission('market_festivals', 'edit')])
def market_festival_detail(request, pk):
    f = AdFestival.objects.filter(pk=pk, is_dismissed=False).first()
    if not f:
        return _error('Festival not found', 404, 'Not found')
    if request.method == 'DELETE':
        if f.boosts.filter(status=ScheduledBoost.STATUS_PENDING).exists():
            return _error('এই উৎসবে Ads Center-এ বুস্ট পরিকল্পনা আছে — আগে সেটি বাতিল করুন')
        if f.is_auto:
            # Hidden, not deleted, so the yearly fill doesn't add it again.
            f.is_dismissed = True
            f.save(update_fields=['is_dismissed', 'updated_at'])
        else:
            f.delete()
        return ApiResponse(message='Deleted')
    fields, err = _festival_fields({**_festival(f), **request.data})
    if err:
        return _error(err)
    if fields['date'] != f.date or fields['kind'] != f.kind:
        f.is_auto = False   # the admin corrected it — it's theirs now
    for k, v in fields.items():
        setattr(f, k, v)
    f.save()
    return ApiResponse(message='Saved', data=_festival(f))


@api_view(['GET', 'POST'])
@permission_classes([IsAuthenticated, has_permission('market_festivals', 'view')])
def market_festivals_ai(request):
    """POST {year}: Gemini + Google Search fills that year's festivals. GET ?year=: progress/result."""
    from django.utils import timezone
    src = request.data if request.method == 'POST' else request.query_params
    try:
        year = int(src.get('year') or timezone.localdate().year)
    except (TypeError, ValueError):
        return _error('Invalid year')
    this_year = timezone.localdate().year
    if not this_year - 1 <= year <= this_year + 2:
        return _error(f'{this_year - 1}–{this_year + 2} সালের মধ্যে একটি বছর দিন')
    if request.method == 'GET':
        return ApiResponse(message='OK', data=svc.ai_festivals_status(year))
    if not (_allowed(request, 'market_festivals', 'create') and _allowed(request, 'market_festivals', 'edit')):
        return _error('You do not have permission to change the festival calendar', 403, 'Forbidden')
    if not svc.start_ai_festivals(year):
        return _error('এই বছরের ক্যালেন্ডার এখন তৈরি হচ্ছে — একটু অপেক্ষা করুন', 409)
    return ApiResponse(message='Started', data={'status': 'RUNNING', 'year': year}, status_code=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('market_demand', 'edit')])
def market_demand_stop(request):
    job = svc.stop()
    if not job:
        return _error('কোনো বিশ্লেষণ চলছে না', 409)
    return ApiResponse(message='Stopped', data=_run(job))


def _year_month(src) -> tuple[int, int] | str:
    from django.utils import timezone
    today = timezone.localdate()
    try:
        year = int(src.get('year') or today.year)
        month = int(src.get('month') or today.month)
    except (TypeError, ValueError):
        return 'Invalid year or month'
    if not 1 <= month <= 12:
        return 'Invalid month'
    if not today.year - 1 <= year <= today.year + 2:
        return f'{today.year - 1}–{today.year + 2} সালের মধ্যে একটি বছর দিন'
    return year, month


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('market_festivals', 'view')])
def market_festivals_month(request):
    """?year=&month= → every day's panjika Bangla date, tithi, lunar days and festivals."""
    ym = _year_month(request.query_params)
    if isinstance(ym, str):
        return _error(ym)
    svc.ensure_festivals([ym[0]])
    return ApiResponse(message='OK', data=svc.panjika_month(*ym))


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('market_festivals', 'edit')])
def market_festivals_month_ai(request):
    """{year, month}: AI reads that month of the panjika (Google Search) to compare."""
    ym = _year_month(request.data)
    if isinstance(ym, str):
        return _error(ym)
    if not svc.start_panjika_ai(*ym):
        return _error('এই মাস এখন মিলিয়ে দেখা হচ্ছে — একটু অপেক্ষা করুন', 409)
    return ApiResponse(message='Started', data={'status': 'RUNNING', 'year': ym[0], 'month': ym[1]}, status_code=201)
