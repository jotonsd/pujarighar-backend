import logging
from decimal import Decimal, InvalidOperation
from django.db import transaction
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import Account, JournalEntry, JournalLine
from api.serializers.accounting_serializers import AccountSerializer, JournalEntrySerializer
from api.services.accounting_service import AccountingService
from api.services.operations_report_service import OperationsReportService
from api.services import ai_insights_service
from api.utils.response import ApiResponse
from api.utils.pagination import paginate_queryset
from api.permissions import has_permission, has_any_permission
from api.utils.journal_number import next_entry_number
from api.utils.dates import parse_date

logger = logging.getLogger(__name__)
_svc = AccountingService()
_ops_svc = OperationsReportService()

# Accounts are a shared lookup consumed by several other modules' dropdowns
# (journal entry lines, ledger account picker, expense/income report filters)
# in addition to the Chart of Accounts management page itself.
_ACCOUNTS_VIEWERS = (
    ('accounting_chart', 'view'),
    ('accounting_journal', 'view'),
    ('accounting_ledger', 'view'),
    ('expenses', 'view'),
    ('reports_income', 'view'),
    ('reports_expenses', 'view'),
)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_any_permission(*_ACCOUNTS_VIEWERS)])
def list_accounts(request):
    include_inactive = request.query_params.get('include_inactive') == 'true'
    accounts = _svc.list_accounts(include_inactive=include_inactive)
    return ApiResponse(message="Accounts retrieved", data=AccountSerializer(accounts, many=True).data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_any_permission(*_ACCOUNTS_VIEWERS)])
def get_account(_request, pk):
    try:
        return ApiResponse(message="Account retrieved", data=AccountSerializer(_svc.get_account(pk)).data)
    except Account.DoesNotExist:
        return ApiResponse(message="Account not found", errors="Not found", status_code=404)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('accounting_chart', 'create')])
def create_account(request):
    serializer = AccountSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    account = _svc.create_account(serializer.validated_data)
    return ApiResponse(message="Account created", data=AccountSerializer(account).data, status_code=201)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('accounting_chart', 'edit')])
def update_account(request, pk):
    try:
        account = _svc.get_account(pk)
    except Account.DoesNotExist:
        return ApiResponse(message="Account not found", errors="Not found", status_code=404)
    serializer = AccountSerializer(account, data=request.data, partial=True)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    updated = _svc.update_account(account, serializer.validated_data)
    return ApiResponse(message="Account updated", data=AccountSerializer(updated).data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('accounting_journal', 'view')])
def list_journal_entries(request):
    try:
        qs = _svc.list_journal_entries(request.query_params)
        totals = _svc.get_journal_totals(qs)
        page_data, pagination = paginate_queryset(qs, request, default_page_size=100)
        return ApiResponse(
            message="Journal entries retrieved",
            data=JournalEntrySerializer(page_data, many=True).data,
            pagination={**pagination, **totals},
        )
    except Exception as e:
        logger.error(f"List journal entries error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('accounting_journal', 'view')])
def get_journal_entry(_request, pk):
    try:
        return ApiResponse(message="Journal entry retrieved", data=JournalEntrySerializer(_svc.get_journal_entry(pk)).data)
    except JournalEntry.DoesNotExist:
        return ApiResponse(message="Journal entry not found", errors="Not found", status_code=404)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('accounting_ledger', 'view')])
def get_ledger(request, account_id):
    try:
        locale = request.META.get('HTTP_ACCEPT_LANGUAGE', 'bn')[:2]
        data   = _svc.get_ledger(
            account_id,
            from_date=request.query_params.get('from', ''),
            to_date=request.query_params.get('to', ''),
            locale=locale,
        )
        return ApiResponse(message="Ledger retrieved", data={
            **data,
            'account': AccountSerializer(data['account']).data,
        })
    except Account.DoesNotExist:
        return ApiResponse(message="Account not found", errors="Not found", status_code=404)
    except Exception as e:
        logger.error(f"Ledger error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('accounting_trial_balance', 'view')])
def get_trial_balance(request):
    try:
        data = _svc.get_trial_balance(request.query_params.get('as_of', ''))
        rows = [{'account': AccountSerializer(r['account']).data, 'debit': str(r['debit']), 'credit': str(r['credit'])} for r in data['rows']]
        return ApiResponse(message="Trial balance retrieved", data={'rows': rows})
    except Exception as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('accounting_profit_loss', 'view')])
def get_profit_loss(request):
    try:
        data = _svc.get_profit_loss(request.query_params.get('from', ''), request.query_params.get('to', ''))
        return ApiResponse(message="Profit & loss retrieved", data=data)
    except Exception as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('reports_income', 'view')])
def get_income_report(request):
    data = _svc.get_income_report(
        account_id=request.query_params.get('account_id', ''),
        from_date=request.query_params.get('from', ''),
        to_date=request.query_params.get('to', ''),
    )
    return ApiResponse(message="Income report retrieved", data=data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('reports_expenses', 'view')])
def get_expense_report(request):
    data = _svc.get_expense_report(
        account_id=request.query_params.get('account_id', ''),
        from_date=request.query_params.get('from', ''),
        to_date=request.query_params.get('to', ''),
    )
    return ApiResponse(message="Expense report retrieved", data=data)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('reports_net_profit', 'view')])
def get_net_profit_report(request):
    """Same underlying figures as get_profit_loss (Accounting > Profit &
    Loss) — a separate endpoint/permission because this one lives in the
    admin Reports menu, grantable to a role that shouldn't otherwise see
    the Accounting section at all."""
    try:
        data = _svc.get_profit_loss(request.query_params.get('from', ''), request.query_params.get('to', ''))
        return ApiResponse(message="Net profit report retrieved", data=data)
    except Exception as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('reports_cashback_referral', 'view')])
def get_cashback_referral_report(request):
    data = _svc.get_cashback_referral_report(
        from_date=request.query_params.get('from', ''),
        to_date=request.query_params.get('to', ''),
    )
    return ApiResponse(message="Cashback & referral report retrieved", data=data)


def _ops_date_range(request):
    return request.query_params.get('from', ''), request.query_params.get('to', '')


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('analytics', 'view')])
def get_repeat_purchase_report(request):
    from_str, to_str = _ops_date_range(request)
    try:
        return ApiResponse(message="Repeat purchase report retrieved", data=_ops_svc.get_repeat_purchase_report(from_str, to_str))
    except Exception as e:
        logger.exception('Failed to compute repeat purchase report')
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('analytics', 'view')])
def get_stockout_frequency_report(request):
    from_str, to_str = _ops_date_range(request)
    try:
        return ApiResponse(message="Stock-out frequency report retrieved", data=_ops_svc.get_stockout_frequency_report(from_str, to_str))
    except Exception as e:
        logger.exception('Failed to compute stock-out frequency report')
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('analytics', 'view')])
def get_courier_fulfillment_report(request):
    from_str, to_str = _ops_date_range(request)
    try:
        return ApiResponse(message="Courier fulfillment report retrieved", data=_ops_svc.get_courier_fulfillment_report(from_str, to_str))
    except Exception as e:
        logger.exception('Failed to compute courier fulfillment report')
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('analytics', 'view')])
def get_cod_vs_prepaid_report(request):
    from_str, to_str = _ops_date_range(request)
    try:
        return ApiResponse(message="COD vs prepaid report retrieved", data=_ops_svc.get_cod_vs_prepaid_report(from_str, to_str))
    except Exception as e:
        logger.exception('Failed to compute COD vs prepaid report')
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('analytics', 'view')])
def get_promo_margin_report(request):
    from_str, to_str = _ops_date_range(request)
    try:
        return ApiResponse(message="Promo margin report retrieved", data=_ops_svc.get_promo_margin_report(from_str, to_str))
    except Exception as e:
        logger.exception('Failed to compute promo margin report')
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('analytics', 'view')])
def get_payment_gateway_failure_report(request):
    from_str, to_str = _ops_date_range(request)
    try:
        return ApiResponse(message="Payment gateway failure report retrieved", data=_ops_svc.get_payment_gateway_failure_report(from_str, to_str))
    except Exception as e:
        logger.exception('Failed to compute payment gateway failure report')
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('accounting_sales_summary', 'view')])
def get_sales_summary(request):
    try:
        data = _svc.get_sales_summary(
            request.query_params.get('from', ''),
            request.query_params.get('to', ''),
            request.query_params.get('group_by', 'day'),
        )
        return ApiResponse(message="Sales summary retrieved", data=data)
    except Exception as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('dashboard_overview', 'view')])
def get_dashboard_summary(request):
    try:
        # Dashboard date-range dropdown — the frontend resolves each preset
        # (today/this week/fortnight/this month/custom) to explicit dates
        # itself and sends them here; omitting both defaults to the current
        # calendar month, same as before this param existed.
        period_from = parse_date(request.query_params.get('from')) if request.query_params.get('from') else None
        period_to = parse_date(request.query_params.get('to')) if request.query_params.get('to') else None
        return ApiResponse(
            message="Dashboard summary retrieved",
            data=_svc.get_dashboard_summary(period_from=period_from, period_to=period_to),
        )
    except Exception as e:
        logger.error(f"Dashboard error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('dashboard_overview', 'view')])
def get_dashboard_ai_summary(request):
    """Narrates the same numbers the dashboard already shows — gated on the
    same dashboard_overview.view permission as get_dashboard_summary itself,
    since this adds no new visibility, just a plain-language read of figures
    the caller can already see. Not auto-loaded: the frontend only calls
    this when the admin explicitly asks for a summary, so idle dashboard
    views don't spend Gemini calls."""
    if not ai_insights_service.is_configured():
        return ApiResponse(message="AI summary is not configured", errors="Gemini API key not set", status_code=503)
    try:
        period_from = parse_date(request.query_params.get('from')) if request.query_params.get('from') else None
        period_to = parse_date(request.query_params.get('to')) if request.query_params.get('to') else None
        locale = 'bn' if request.query_params.get('locale') == 'bn' else 'en'

        # Check the cache BEFORE paying for get_dashboard_summary()'s own
        # heavy DB work (several full-table scans + N+1 Python loops over
        # every product/loan) — previously that ran unconditionally on
        # every click even when the Gemini text itself was already cached.
        cache_key = ai_insights_service.cache_key_for(period_from, period_to, locale)
        cached = ai_insights_service.get_cached_summary(cache_key)
        if cached is not None:
            return ApiResponse(message="AI summary generated", data={'summary': cached})

        data = _svc.get_dashboard_summary(period_from=period_from, period_to=period_to)
        summary = ai_insights_service.generate_dashboard_summary(data, locale, cache_key)
        return ApiResponse(message="AI summary generated", data={'summary': summary})
    except Exception as e:
        logger.error(f"Dashboard AI summary error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=500)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('accounting_journal', 'create')])
@transaction.atomic
def create_manual_journal(request):
    """
    Manual journal entry for expenses, equity contributions, bank transfers, etc.
    Body: { description_bn, description_en, reference_type, lines: [{account_code, debit, credit, memo_bn}] }
    """
    data = request.data
    lines_data = data.get('lines', [])
    if len(lines_data) < 2:
        return ApiResponse(message="At least 2 lines required", errors="Validation error", status_code=422)

    # Validate debits == credits
    try:
        total_debit  = sum(Decimal(str(l.get('debit',  0))) for l in lines_data)
        total_credit = sum(Decimal(str(l.get('credit', 0))) for l in lines_data)
    except InvalidOperation:
        return ApiResponse(message="Invalid amount", errors="Validation error", status_code=422)

    if abs(total_debit - total_credit) > Decimal('0.01'):
        return ApiResponse(
            message=f"Journal not balanced — debits {total_debit} ≠ credits {total_credit}",
            errors="Imbalance", status_code=422,
        )

    entry_number = next_entry_number()

    ref_type = data.get('reference_type', 'EXPENSE')
    entry = JournalEntry.objects.create(
        entry_number=entry_number,
        reference_type=ref_type,
        description_bn=data.get('description_bn', ''),
        description_en=data.get('description_en', ''),
        created_by=request.user,
        is_posted=True,
    )

    for line in lines_data:
        try:
            acct = Account.objects.get(code=line['account_code'])
        except Account.DoesNotExist:
            raise ValueError(f"Account {line['account_code']} not found")
        JournalLine.objects.create(
            journal_entry=entry,
            account=acct,
            debit=Decimal(str(line.get('debit', 0))),
            credit=Decimal(str(line.get('credit', 0))),
            memo_bn=line.get('memo_bn', ''),
            memo_en=line.get('memo_en', ''),
        )

    return ApiResponse(
        message="Journal entry created",
        data=JournalEntrySerializer(entry).data,
        status_code=201,
    )
