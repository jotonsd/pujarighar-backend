import logging
import calendar
from datetime import date
from decimal import Decimal
from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import Account, JournalEntry, JournalLine, Partner, PartnerProfitPayment
from api.serializers.partner_serializers import PartnerSerializer, PartnerProfitPaymentSerializer
from api.services.accounting_service import AccountingService
from api.utils.response import ApiResponse
from api.permissions import has_permission
from api.utils.journal_number import next_entry_number as _next_entry_number

logger = logging.getLogger(__name__)
_svc = AccountingService()


def _month_range(start: date, end: date):
    """Every (year, month) from start to end inclusive, calendar order."""
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month):
        yield y, m
        m += 1
        if m > 12:
            m = 1
            y += 1


def _payment_status(share_amount: Decimal, paid_amount: Decimal) -> str:
    if share_amount <= 0 or paid_amount >= share_amount:
        return 'PAID'
    if paid_amount > 0:
        return 'PARTIAL'
    return 'UNPAID'


def _acct(code):
    try:
        return Account.objects.get(code=code)
    except Account.DoesNotExist:
        return None


def _create_profit_accrual_journal(payment: PartnerProfitPayment, user) -> None:
    """
    Dr Retained Earnings (3100) = share_amount   — reduces accumulated profit
    Cr Partner Profit Payable (2300) = share_amount — records obligation to partner
    """
    share = Decimal(str(payment.share_amount))
    if share <= 0:
        return
    entry = JournalEntry.objects.create(
        entry_number=_next_entry_number(), reference_type='EQUITY',
        reference_id=payment.id,
        description_bn=f'অংশীদার লাভ বরাদ্দ — {payment.partner.name_bn} ({payment.year}/{payment.month:02d})',
        description_en=f'Partner Profit Allocation — {payment.partner.name_en or payment.partner.name_bn} ({payment.year}/{payment.month:02d})',
        created_by=user, is_posted=True,
    )
    for code, debit, credit in [
        ('3100', share,          Decimal('0')),  # Dr Retained Earnings
        ('2300', Decimal('0'),   share),         # Cr Partner Profit Payable
    ]:
        acct = _acct(code)
        if acct:
            JournalLine.objects.create(journal_entry=entry, account=acct, debit=debit, credit=credit)


def _create_profit_payment_journal(payment: PartnerProfitPayment, paid_delta: Decimal, user) -> None:
    """
    Dr Partner Profit Payable (2300) = paid_delta  — settles the payable
    Cr Cash (1000) = paid_delta                    — cash goes out
    """
    if paid_delta <= 0:
        return
    entry = JournalEntry.objects.create(
        entry_number=_next_entry_number(), reference_type='EQUITY',
        reference_id=payment.id,
        description_bn=f'অংশীদার লাভ পরিশোধ — {payment.partner.name_bn} ({payment.year}/{payment.month:02d})',
        description_en=f'Partner Profit Payment — {payment.partner.name_en or payment.partner.name_bn} ({payment.year}/{payment.month:02d})',
        created_by=user, is_posted=True,
    )
    for code, debit, credit in [
        ('2300', paid_delta,     Decimal('0')),  # Dr Partner Profit Payable
        ('1000', Decimal('0'),   paid_delta),    # Cr Cash
    ]:
        acct = _acct(code)
        if acct:
            JournalLine.objects.create(journal_entry=entry, account=acct, debit=debit, credit=credit)


def _create_capital_journal(partner: Partner, user, amount: Decimal | None = None) -> None:
    """
    Dr Cash (1000) = amount   — cash received from partner
    Cr Owner's Capital (3000) = amount — equity recorded

    amount defaults to the partner's full invested_amount (used at creation
    time) — pass an explicit amount to post just an incremental top-up
    (used when update_partner raises an existing partner's invested_amount,
    so the journal reflects only the NEW cash received, not the whole
    balance being double-posted on top of what creation already recorded).
    """
    amount = Decimal(str(amount if amount is not None else partner.invested_amount))
    if amount <= 0:
        return
    entry = JournalEntry.objects.create(
        entry_number=_next_entry_number(), reference_type='CAPITAL',
        reference_id=partner.id,
        description_bn=f'মূলধন বিনিয়োগ — {partner.name_bn}',
        description_en=f'Capital Contribution — {partner.name_en or partner.name_bn}',
        created_by=user, is_posted=True,
    )
    for code, debit, credit in [
        ('1000', amount,         Decimal('0')),  # Dr Cash
        ('3000', Decimal('0'),   amount),        # Cr Owner's Capital
    ]:
        acct = _acct(code)
        if acct:
            JournalLine.objects.create(journal_entry=entry, account=acct, debit=debit, credit=credit)


def _create_capital_withdrawal_journal(partner: Partner, user, amount: Decimal) -> None:
    """
    Dr Owner's Capital (3000) = amount — equity reduced
    Cr Cash (1000) = amount           — cash actually leaves the business

    Mirror image of _create_capital_journal — posted when update_partner
    lowers a partner's invested_amount, since that's the same kind of real
    event as raising it (just reversed): the partner took cash back out.
    """
    if amount <= 0:
        return
    entry = JournalEntry.objects.create(
        entry_number=_next_entry_number(), reference_type='CAPITAL',
        reference_id=partner.id,
        description_bn=f'মূলধন প্রত্যাহার — {partner.name_bn}',
        description_en=f'Capital Withdrawal — {partner.name_en or partner.name_bn}',
        created_by=user, is_posted=True,
    )
    for code, debit, credit in [
        ('3000', amount,         Decimal('0')),  # Dr Owner's Capital
        ('1000', Decimal('0'),   amount),        # Cr Cash
    ]:
        acct = _acct(code)
        if acct:
            JournalLine.objects.create(journal_entry=entry, account=acct, debit=debit, credit=credit)


# ─── Partners CRUD ────────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('partners', 'view')])
def list_partners(_request):
    partners = Partner.objects.filter(is_active=True)
    return ApiResponse(message="Partners retrieved", data=PartnerSerializer(partners, many=True).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('partners', 'create')])
def create_partner(request):
    serializer = PartnerSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    partner = serializer.save()
    _create_capital_journal(partner, request.user)
    return ApiResponse(message="Partner created", data=PartnerSerializer(partner).data, status_code=201)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('partners', 'edit')])
@transaction.atomic
def update_partner(request, pk):
    try:
        partner = Partner.objects.get(pk=pk)
    except Partner.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)
    previous_invested = Decimal(str(partner.invested_amount))
    serializer = PartnerSerializer(partner, data=request.data, partial=True)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    updated = serializer.save()
    # Raising invested_amount means new cash actually came in from the
    # partner — post that increase as a real capital contribution, same as
    # creating a brand-new partner does. Lowering it is the mirror case —
    # the partner took cash back out — posted as a withdrawal so Cash and
    # Owner's Capital both move in sync with whatever the admin sets here.
    new_invested = Decimal(str(updated.invested_amount))
    if new_invested > previous_invested:
        _create_capital_journal(updated, request.user, amount=new_invested - previous_invested)
    elif new_invested < previous_invested:
        _create_capital_withdrawal_journal(updated, request.user, amount=previous_invested - new_invested)
    return ApiResponse(message="Partner updated", data=serializer.data)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('partners', 'delete')])
def delete_partner(_request, pk):
    try:
        partner = Partner.objects.get(pk=pk)
        partner.is_active = False
        partner.save(update_fields=['is_active'])
        return ApiResponse(message="Partner deleted")
    except Partner.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)


# ─── Profit Payments ─────────────────────────────────────────────────────────

@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('partners', 'view')])
def list_partner_payments(_request, pk):
    try:
        partner = Partner.objects.get(pk=pk)
    except Partner.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)
    payments = PartnerProfitPayment.objects.filter(partner=partner).order_by('-year', '-month')
    totals = payments.aggregate(total_share=Sum('share_amount'), total_paid=Sum('paid_amount'))

    # Full month-by-month picture since this partner's equity started
    # (best available proxy: when the Partner row itself was created —
    # there's no separate "joined date" field), not just the months
    # someone happened to click "+ Record Month" for — so an unpaid month
    # nobody has recorded yet is still visible, instead of silently never
    # showing up at all.
    payments_by_month = {(p.year, p.month): p for p in payments}
    today = timezone.localdate()
    # First payable month is the one AFTER they joined, not the join month
    # itself — someone added partway through December didn't earn a share
    # of December's profit (mostly booked before they had any equity), so
    # their first eligible month is January.
    joined = partner.created_at.date()
    start_year, start_month = joined.year, joined.month + 1
    if start_month > 12:
        start_month = 1
        start_year += 1
    start = date(start_year, start_month, 1)
    equity_pct = Decimal(str(partner.equity_percentage))
    months = []
    for y, m in _month_range(start, today):
        existing = payments_by_month.get((y, m))
        if existing:
            months.append({
                'year': y, 'month': m, 'recorded': True,
                'payment_id': str(existing.id),
                'total_profit': str(existing.total_profit),
                'share_amount': str(existing.share_amount),
                'paid_amount': str(existing.paid_amount),
                'balance': str((Decimal(str(existing.share_amount)) - Decimal(str(existing.paid_amount))).quantize(Decimal('0.01'))),
                'paid_date': existing.paid_date.isoformat() if existing.paid_date else None,
                'note': existing.note,
                'status': _payment_status(Decimal(str(existing.share_amount)), Decimal(str(existing.paid_amount))),
            })
        else:
            last_day = calendar.monthrange(y, m)[1]
            pl = _svc.get_profit_loss(f'{y}-{m:02d}-01', f'{y}-{m:02d}-{last_day:02d}')
            net_profit = Decimal(str(pl['net_profit']))
            share = (net_profit * equity_pct / 100).quantize(Decimal('0.01'))
            months.append({
                'year': y, 'month': m, 'recorded': False,
                'payment_id': None,
                'total_profit': str(net_profit),
                'share_amount': str(share),
                'paid_amount': '0.00',
                'balance': str(share),
                'paid_date': None,
                'note': '',
                'status': _payment_status(share, Decimal('0')),
            })
    months.sort(key=lambda r: (r['year'], r['month']), reverse=True)

    data = {
        'payments': PartnerProfitPaymentSerializer(payments, many=True).data,
        'months': months,
        'total_share': str(Decimal(str(totals['total_share'] or 0)).quantize(Decimal('0.01'))),
        'total_paid':  str(Decimal(str(totals['total_paid'] or 0)).quantize(Decimal('0.01'))),
    }
    return ApiResponse(message="Payments retrieved", data=data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('partners', 'create')])
@transaction.atomic
def create_partner_payment(request, pk):
    try:
        partner = Partner.objects.get(pk=pk)
    except Partner.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)

    data = request.data.copy()
    data['partner'] = str(partner.id)

    if 'share_amount' not in data and 'total_profit' in data:
        total_profit = Decimal(str(data['total_profit']))
        data['share_amount'] = str((total_profit * partner.equity_percentage / 100).quantize(Decimal('0.01')))

    serializer = PartnerProfitPaymentSerializer(data=data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    payment = serializer.save()

    # Auto-generate accounting journals
    _create_profit_accrual_journal(payment, request.user)
    paid = Decimal(str(payment.paid_amount))
    if paid > 0:
        _create_profit_payment_journal(payment, paid, request.user)

    return ApiResponse(message="Payment recorded", data=PartnerProfitPaymentSerializer(payment).data, status_code=201)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('partners', 'edit')])
@transaction.atomic
def update_partner_payment(request, pk, payment_pk):
    try:
        payment = PartnerProfitPayment.objects.get(pk=payment_pk, partner__id=pk)
    except PartnerProfitPayment.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)

    serializer = PartnerProfitPaymentSerializer(payment, data=request.data, partial=True)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    payment = serializer.save()

    # Void existing journals for this payment and recreate from current values
    JournalEntry.objects.filter(reference_type='EQUITY', reference_id=payment.id).delete()
    _create_profit_accrual_journal(payment, request.user)
    if Decimal(str(payment.paid_amount)) > 0:
        _create_profit_payment_journal(payment, Decimal(str(payment.paid_amount)), request.user)

    return ApiResponse(message="Payment updated", data=PartnerProfitPaymentSerializer(payment).data)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('partners', 'delete')])
@transaction.atomic
def delete_partner_payment(_request, pk, payment_pk):
    try:
        payment = PartnerProfitPayment.objects.get(pk=payment_pk, partner__id=pk)
        JournalEntry.objects.filter(reference_type='EQUITY', reference_id=payment.id).delete()
        payment.delete()
        return ApiResponse(message="Payment deleted")
    except PartnerProfitPayment.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)
