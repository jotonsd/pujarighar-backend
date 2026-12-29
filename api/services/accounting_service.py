import calendar
import logging
from collections import defaultdict
from datetime import date
from decimal import Decimal
from django.db.models import DecimalField, ExpressionWrapper, Sum
from django.utils import timezone
from django.db.models import F, Q
from api.models import (
    Account, JournalEntry, JournalLine, JournalLine as JL,
    SalesOrder, SalesOrderItem, User, Product, Partner, PartnerProfitPayment,
    StockMovement, SupplierPayment, LoanInvestor, LoanPayment, PendingCheckout,
    ReferralBonus,
)
from api.utils.dates import local_day_start, local_day_end_exclusive, local_period_bucket, to_local

logger = logging.getLogger(__name__)


class AccountingService:

    def list_accounts(self, include_inactive: bool = False):
        qs = Account.objects.all() if include_inactive else Account.objects.filter(is_active=True)
        return qs.order_by('code')

    def get_account(self, pk: str) -> Account:
        return Account.objects.get(pk=pk)

    def create_account(self, data: dict) -> Account:
        return Account.objects.create(
            code=data['code'],
            name_bn=data['name_bn'],
            name_en=data['name_en'],
            account_type=data['account_type'],
            parent=data.get('parent'),
        )

    def update_account(self, account: Account, data: dict) -> Account:
        # `code` is intentionally not editable here — journal lines and manual
        # entries reference accounts by code (see create_manual_journal), so
        # changing it after creation would silently break those lookups.
        for field in ('name_bn', 'name_en', 'account_type'):
            if field in data:
                setattr(account, field, data[field])
        if 'parent' in data:
            account.parent = data['parent']
        if 'is_active' in data:
            account.is_active = data['is_active']
        account.save()
        return account

    def list_journal_entries(self, params: dict):
        qs = JournalEntry.objects.prefetch_related('lines__account')
        if params.get('from'):
            qs = qs.filter(created_at__gte=local_day_start(params['from']))
        if params.get('to'):
            qs = qs.filter(created_at__lt=local_day_end_exclusive(params['to']))
        if params.get('reference_type'):
            qs = qs.filter(reference_type=params['reference_type'])
        if params.get('reference_id'):
            qs = qs.filter(reference_id=params['reference_id'])
        return qs

    def get_journal_entry(self, pk: str) -> JournalEntry:
        return JournalEntry.objects.prefetch_related('lines__account').get(pk=pk)

    def get_journal_totals(self, qs) -> dict:
        """Debit/credit sums across the FULL filtered queryset (pre-pagination)
        — the journal list page shows these next to the (paginated) entries,
        so they need to reflect the whole date range, not just the visible page."""
        agg = JournalLine.objects.filter(journal_entry__in=qs).aggregate(d=Sum('debit'), c=Sum('credit'))
        return {
            'total_debit':  str(agg['d'] or Decimal('0')),
            'total_credit': str(agg['c'] or Decimal('0')),
        }

    def get_ledger(self, account_id: str, from_date: str, to_date: str, locale: str) -> dict:
        account  = Account.objects.get(pk=account_id)
        lines_qs = JournalLine.objects.filter(account=account).select_related('journal_entry').order_by('journal_entry__created_at')
        # ASSET/EXPENSE accounts increase with a debit; LIABILITY/EQUITY/
        # REVENUE increase with a credit — without this, every revenue and
        # liability account's running balance would show as negative (e.g.
        # a healthy Sales Revenue account, all credits, would read as a
        # large negative number) even though the postings themselves are
        # correct — this is purely a display-direction fix.
        sign = Decimal('1') if account.account_type in ('ASSET', 'EXPENSE') else Decimal('-1')

        if from_date:
            opening_lines   = lines_qs.filter(journal_entry__created_at__lt=local_day_start(from_date))
            opening_balance = sign * (
                (opening_lines.aggregate(d=Sum('debit'))['d']  or Decimal('0')) -
                (opening_lines.aggregate(c=Sum('credit'))['c'] or Decimal('0'))
            )
            lines_qs = lines_qs.filter(journal_entry__created_at__gte=local_day_start(from_date))
        else:
            opening_balance = Decimal('0')

        if to_date:
            lines_qs = lines_qs.filter(journal_entry__created_at__lt=local_day_end_exclusive(to_date))

        running   = opening_balance
        line_data = []
        for line in lines_qs:
            running += sign * (line.debit - line.credit)
            desc = line.journal_entry.description_bn if locale == 'bn' else line.journal_entry.description_en
            line_data.append({
                'date':         line.journal_entry.created_at,
                'entry_number': line.journal_entry.entry_number,
                'description':  desc,
                'debit':        str(line.debit),
                'credit':       str(line.credit),
                'balance':      str(running),
            })

        return {
            'account':         account,
            'opening_balance': str(opening_balance),
            'closing_balance': str(running),
            'lines':           line_data,
        }

    def get_trial_balance(self, as_of: str) -> dict:
        lines_qs = JournalLine.objects.select_related('account')
        if as_of:
            lines_qs = lines_qs.filter(journal_entry__created_at__lt=local_day_end_exclusive(as_of))

        rows: dict = {}
        for line in lines_qs:
            acct = line.account
            if acct.id not in rows:
                rows[acct.id] = {'account': acct, 'debit': Decimal('0'), 'credit': Decimal('0')}
            rows[acct.id]['debit']  += line.debit
            rows[acct.id]['credit'] += line.credit
        return {'rows': list(rows.values())}

    def get_profit_loss(self, from_date: str, to_date: str) -> dict:
        lines_qs = JournalLine.objects.select_related('account').filter(
            account__account_type__in=['REVENUE', 'EXPENSE']
        )
        if from_date:
            lines_qs = lines_qs.filter(journal_entry__created_at__gte=local_day_start(from_date))
        if to_date:
            lines_qs = lines_qs.filter(journal_entry__created_at__lt=local_day_end_exclusive(to_date))

        revenue = Decimal('0')
        expense = Decimal('0')
        for line in lines_qs:
            if line.account.account_type == 'REVENUE':
                revenue += line.credit - line.debit
            else:
                expense += line.debit - line.credit

        net_profit = revenue - expense
        partners   = Partner.objects.filter(is_active=True)
        equity_shares = [
            {
                'partner_id':   str(p.id),
                'name_bn':      p.name_bn,
                'name_en':      p.name_en,
                'percentage':   str(p.equity_percentage),
                'share_amount': str((net_profit * p.equity_percentage / 100).quantize(Decimal('0.01'))),
            }
            for p in partners
        ]
        return {
            'revenue':       str(revenue),
            'expense':       str(expense),
            'net_profit':    str(net_profit),
            'equity_shares': equity_shares,
        }

    def _get_ledger_report(self, account_type: str, account_id: str = '',
                            from_date: str = '', to_date: str = '') -> dict:
        """Itemized income/expense lines (one row per journal line posted to a
        REVENUE or EXPENSE account), with locale-agnostic amounts — the sign
        convention (credit-debit for REVENUE, debit-credit for EXPENSE) is
        applied here so the caller always sees a positive "amount owed to this
        report's story" figure.
        """
        qs = JournalLine.objects.filter(account__account_type=account_type).select_related('account', 'journal_entry')

        if account_id:
            qs = qs.filter(account_id=account_id)
        if from_date:
            qs = qs.filter(journal_entry__created_at__gte=local_day_start(from_date))
        if to_date:
            qs = qs.filter(journal_entry__created_at__lt=local_day_end_exclusive(to_date))

        qs = qs.order_by('-journal_entry__created_at')

        def _amount(line):
            return line.credit - line.debit if account_type == 'REVENUE' else line.debit - line.credit

        rows = [
            {
                'id':             str(line.id),
                'date':           line.journal_entry.created_at.isoformat(),
                'entry_number':   line.journal_entry.entry_number,
                'account_id':     str(line.account_id),
                'account_name_bn': line.account.name_bn,
                'account_name_en': line.account.name_en,
                'description_bn': line.journal_entry.description_bn,
                'description_en': line.journal_entry.description_en,
                'reference_type': line.journal_entry.reference_type,
                'amount':         str(_amount(line)),
            }
            for line in qs
        ]

        total_amount = sum((_amount(line) for line in qs), Decimal('0'))

        return {
            'rows':         rows,
            'total_amount': str(total_amount),
        }

    def get_income_report(self, account_id: str = '', from_date: str = '', to_date: str = '') -> dict:
        return self._get_ledger_report('REVENUE', account_id, from_date, to_date)

    def get_expense_report(self, account_id: str = '', from_date: str = '', to_date: str = '') -> dict:
        return self._get_ledger_report('EXPENSE', account_id, from_date, to_date)

    def get_cashback_referral_report(self, from_date: str = '', to_date: str = '') -> dict:
        """Who actually got cashback/referral money credited, and when —
        distinct from a tier/program description, this lists real individual
        credit events. Cashback events are read off the CASHBACK journal
        entry deliver() posts (see OrderService.deliver/
        _create_cashback_earned_journal) rather than SalesOrder.cashback_amount
        directly, since that field is only an ESTIMATE set at checkout and
        isn't actually credited to the customer's balance until delivery —
        reading the journal instead means this only ever lists cashback that
        was really paid out. A CASHBACK_REVERSAL entry for the same order
        (return_order()/partial_deliver() clawing it back) is flagged rather
        than silently dropping the row, since the credit genuinely did
        happen at some point."""
        cashback_entries = JournalEntry.objects.filter(reference_type='CASHBACK')
        if from_date:
            cashback_entries = cashback_entries.filter(created_at__gte=local_day_start(from_date))
        if to_date:
            cashback_entries = cashback_entries.filter(created_at__lt=local_day_end_exclusive(to_date))
        order_ids = list(cashback_entries.values_list('reference_id', flat=True))
        orders_by_id = {
            o.id: o for o in SalesOrder.objects.filter(id__in=order_ids).select_related('customer__profile')
        }
        reversed_order_ids = set(
            JournalEntry.objects.filter(reference_type='CASHBACK_REVERSAL', reference_id__in=order_ids)
            .values_list('reference_id', flat=True)
        )
        cashback_rows = []
        total_cashback = Decimal('0')
        for je in cashback_entries.order_by('-created_at'):
            order = orders_by_id.get(je.reference_id)
            if not order or not order.customer_id:
                continue
            amount = order.cashback_amount
            total_cashback += amount
            cashback_rows.append({
                'user_id':       str(order.customer_id),
                'user_name_bn':  order.customer.profile.full_name_bn,
                'user_name_en':  order.customer.profile.full_name_en,
                'user_phone':    order.customer.phone,
                'order_number':  order.order_number,
                'amount':        str(amount),
                'date':          je.created_at.isoformat(),
                'reversed':      order.id in reversed_order_ids,
            })

        referral_qs = ReferralBonus.objects.select_related(
            'referrer__profile', 'referred_user__profile', 'order',
        )
        if from_date:
            referral_qs = referral_qs.filter(created_at__gte=local_day_start(from_date))
        if to_date:
            referral_qs = referral_qs.filter(created_at__lt=local_day_end_exclusive(to_date))
        referral_rows = []
        total_referral = Decimal('0')
        for rb in referral_qs.order_by('-created_at'):
            total_referral += rb.amount
            referral_rows.append({
                'user_id':            str(rb.referrer_id),
                'user_name_bn':       rb.referrer.profile.full_name_bn,
                'user_name_en':       rb.referrer.profile.full_name_en,
                'user_phone':         rb.referrer.phone,
                'referred_name_bn':   rb.referred_user.profile.full_name_bn,
                'referred_name_en':   rb.referred_user.profile.full_name_en,
                'order_number':       rb.order.order_number if rb.order else None,
                'amount':             str(rb.amount),
                'date':               rb.created_at.isoformat(),
            })

        return {
            'cashback_rows':  cashback_rows,
            'referral_rows':  referral_rows,
            'total_cashback': str(total_cashback),
            'total_referral': str(total_referral),
        }

    def get_sales_summary(self, from_date: str, to_date: str, group_by: str) -> dict:
        # "Sales" = orders that are still a real, kept sale — excludes
        # PENDING (nothing confirmed/paid yet), CANCELLED, and RETURNED
        # (revenue was reversed for both). EXCHANGED stays included: the
        # customer kept equivalent value, just swapped for a different
        # product, so it's still a real sale, not a refund.
        qs = SalesOrder.objects.exclude(status__in=('PENDING', 'CANCELLED', 'RETURNING', 'RETURNED'))
        if from_date:
            qs = qs.filter(created_at__gte=local_day_start(from_date))
        if to_date:
            qs = qs.filter(created_at__lt=local_day_end_exclusive(to_date))

        # Group by local (Asia/Dhaka) calendar day/week/month in Python — see
        # api/utils/dates.py for why we avoid the DB-side Trunc functions.
        buckets: dict = defaultdict(lambda: {'total_revenue': Decimal('0'), 'order_count': 0})
        for created_at, grand_total in qs.values_list('created_at', 'grand_total'):
            period = local_period_bucket(created_at, group_by)
            buckets[period]['total_revenue'] += grand_total
            buckets[period]['order_count'] += 1
        rows = [
            {'period': period, **data}
            for period, data in sorted(buckets.items())
        ]

        total_revenue = qs.aggregate(t=Sum('grand_total'))['t'] or Decimal('0')
        total_orders  = qs.count()
        avg_order     = (total_revenue / total_orders).quantize(Decimal('0.01')) if total_orders else Decimal('0')

        return {
            'rows': rows,
            'total_revenue': str(total_revenue),
            'total_orders':  total_orders,
            'avg_order':     str(avg_order),
        }

    def get_native_sales_metrics(self, from_date: str, to_date: str) -> dict:
        """Revenue/AOV/funnel/top-products computed straight from our own
        order data, for the admin Analytics > Sales tab — a from-our-own-
        database alternative to the GA4-event-based equivalents (which read
        as zero whenever the storefront's gtag ecommerce events aren't
        actually firing/configured). add_to_cart_count and conversion_rate
        stay GA4-sourced on the caller's side (no native event log for
        add-to-cart, and no visitor/session concept to define conversion
        against) — this only covers the pieces our own tables can answer
        for real: revenue, AOV, the checkout-started/purchased funnel
        steps, and top selling products.
        """
        date_from = local_day_start(from_date) if from_date else None
        date_to   = local_day_end_exclusive(to_date) if to_date else None

        # "Purchases" = a real, kept sale — same exclusion convention as
        # get_sales_summary above (excludes PENDING/CANCELLED/RETURNED).
        sales_qs = SalesOrder.objects.exclude(status__in=('PENDING', 'CANCELLED', 'RETURNING', 'RETURNED'))
        if date_from:
            sales_qs = sales_qs.filter(created_at__gte=date_from)
        if date_to:
            sales_qs = sales_qs.filter(created_at__lt=date_to)

        total_revenue = sales_qs.aggregate(t=Sum('grand_total'))['t'] or Decimal('0')
        purchases     = sales_qs.count()
        avg_order     = (total_revenue / purchases).quantize(Decimal('0.01')) if purchases else Decimal('0')

        # "Checkout started" — a COD order posts straight to a real
        # SalesOrder at checkout time regardless of what happens to it
        # after (see CheckoutService.checkout), so every COD order ever
        # created in range counts, whatever its current status. An online
        # gateway (SSLCommerz/bKash/etc.) never creates a SalesOrder until
        # payment actually succeeds (see PendingCheckout's own docstring) —
        # so for that path, every PendingCheckout row started in range is
        # the "checkout started" event instead, successful or not.
        cod_checkouts_qs = SalesOrder.objects.filter(payment_method='COD')
        pending_checkouts_qs = PendingCheckout.objects.all()
        if date_from:
            cod_checkouts_qs = cod_checkouts_qs.filter(created_at__gte=date_from)
            pending_checkouts_qs = pending_checkouts_qs.filter(created_at__gte=date_from)
        if date_to:
            cod_checkouts_qs = cod_checkouts_qs.filter(created_at__lt=date_to)
            pending_checkouts_qs = pending_checkouts_qs.filter(created_at__lt=date_to)
        checkout_starts = cod_checkouts_qs.count() + pending_checkouts_qs.count()

        top_products_qs = (
            SalesOrderItem.objects
            .filter(order__in=sales_qs)
            .values('product__name_bn', 'product__name_en')
            .annotate(
                units_sold=Sum('quantity'),
                revenue=Sum(ExpressionWrapper(F('unit_price') * F('quantity'), output_field=DecimalField(max_digits=14, decimal_places=2))),
            )
            .order_by('-revenue')[:10]
        )
        top_selling_products = [
            {
                'name':       r['product__name_en'] or r['product__name_bn'],
                'units_sold': int(r['units_sold'] or 0),
                'revenue':    float(r['revenue'] or 0),
            }
            for r in top_products_qs
        ]

        return {
            'revenue':               float(total_revenue),
            'average_order_value':   float(avg_order),
            'checkout_starts':       checkout_starts,
            'purchases':             purchases,
            'top_selling_products':  top_selling_products,
        }

    def get_dashboard_summary(self, period_from: date = None, period_to: date = None) -> dict:
        today = to_local(timezone.now()).date()

        # Rolling 12-month spine: the 11 months before this one + this month.
        def _month_back(n: int) -> date:
            y, m = divmod(today.year * 12 + today.month - 1 - n, 12)
            return date(y, m + 1, 1)
        all_months = [_month_back(n) for n in range(11, -1, -1)]
        year_start = local_day_start(all_months[0])
        year_end   = local_day_end_exclusive(today)

        # Monthly revenue from every REVENUE-type account (current year) — not
        # just Sales Revenue (4000): Delivery Income (4200) and Other Income
        # (4300) are real income too, and Sales Discount/Returns (4050/4100)
        # are contra-revenue accounts that correctly net OUT of the total via
        # the debit side below. Bucketed by local month in Python (see
        # api/utils/dates.py). Net of debit, same reasoning as _rev() below —
        # credit-only would overstate revenue whenever a return/cancellation
        # lands in the same window as the sale it's reversing.
        revenue_map: dict = defaultdict(lambda: Decimal('0'))
        for created_at, debit, credit in JournalLine.objects.filter(
            account__account_type='REVENUE',
            journal_entry__created_at__gte=year_start,
            journal_entry__created_at__lt=year_end,
        ).values_list('journal_entry__created_at', 'debit', 'credit'):
            revenue_map[local_period_bucket(created_at, 'month')] += credit - debit

        # Monthly expense from journal lines (current year) — net of any
        # reversal (e.g. a cashback-earned expense line reversed via
        # _reverse_cashback when an order is partially returned, which
        # CREDITS the expense account). This summed only `debit` before,
        # so a reversed expense stayed counted in full in whatever month
        # it was originally booked and never came back out — overstating
        # that month's expense and disagreeing with this_month_expense
        # above, which already nets debit-credit correctly via _exp().
        expense_map: dict = defaultdict(lambda: Decimal('0'))
        for created_at, debit, credit in JournalLine.objects.filter(
            account__account_type='EXPENSE',
            journal_entry__created_at__gte=year_start,
            journal_entry__created_at__lt=year_end,
        ).values_list('journal_entry__created_at', 'debit', 'credit'):
            expense_map[local_period_bucket(created_at, 'month')] += debit - credit

        monthly_chart = [
            {
                'month':   str(m),
                'revenue': str(revenue_map.get(m, Decimal('0'))),
                'expense': str(expense_map.get(m, Decimal('0'))),
            }
            for m in all_months
        ]

        # ── This month vs last month ──────────────────────────────────────────
        from datetime import timedelta
        month_start   = today.replace(day=1)
        if today.month == 1:
            last_month_start = date(today.year - 1, 12, 1)
            last_month_end   = date(today.year - 1, 12, 31)
        else:
            last_month_start = date(today.year, today.month - 1, 1)
            last_month_end   = month_start - timedelta(days=1)

        # ── Filterable period (dashboard date-range dropdown) ──────────────────
        # Defaults to the current calendar month — same as before this param
        # existed — when the dashboard is loaded with no explicit range. The
        # stat cards below ("This Month Revenue/Expense/Profit", deductions)
        # all use this instead of the hardcoded month_start/today so the
        # dropdown can swap them to any preset (today, this week, a
        # fortnight, a custom range) without touching order_comparison_chart
        # or monthly_revenue_chart, which stay fixed calendar-month/year
        # views regardless of the filter.
        period_start = period_from or month_start
        period_end   = period_to or today
        period_days  = (period_end - period_start).days + 1
        prev_period_end   = period_start - timedelta(days=1)
        prev_period_start = prev_period_end - timedelta(days=period_days - 1)

        # Order status breakdown — scoped to the same dashboard date-range
        # dropdown as the stat cards above, not every order ever placed.
        # Previously unfiltered/all-time, which made "৫৩ ডেলিভারি হয়েছে"
        # mean nothing in relation to whatever period was actually selected
        # on the rest of the page.
        statuses = ['PENDING', 'CONFIRMED', 'PACKED', 'ASSIGNED', 'PICKED', 'RIDER_ASSIGNED', 'ON_THE_WAY', 'DELIVERED', 'PARTIALLY_DELIVERED', 'EXCHANGED', 'RETURNING', 'RETURNED', 'CANCELLED']
        status_breakdown = [
            {
                'status': s,
                'count': SalesOrder.objects.filter(
                    status=s,
                    created_at__gte=local_day_start(period_start),
                    created_at__lt=local_day_end_exclusive(period_end),
                ).count(),
            }
            for s in statuses
        ]

        def _rev(date_from, date_to):
            # Every REVENUE-type account, not just Sales Revenue (4000) —
            # Delivery Income (4200, what a courier/self-delivery charge
            # nets after _post_delivery_expense_if_needed's own expense
            # line) and Other Income (4300) are real income too, and
            # omitting them understated revenue while _exp() below already
            # counts the FULL expense side (including delivery expense),
            # making "this month profit" asymmetric. Net of any reversal (a
            # RETURN/CANCEL debits a revenue account to reverse it) —
            # credit-only would overstate revenue whenever a return/
            # cancellation lands in the same window as the sale it's
            # reversing.
            agg = JournalLine.objects.filter(
                account__account_type='REVENUE',
                journal_entry__created_at__gte=local_day_start(date_from),
                journal_entry__created_at__lt=local_day_end_exclusive(date_to),
            ).aggregate(d=Sum('debit'), c=Sum('credit'))
            return (agg['c'] or Decimal('0')) - (agg['d'] or Decimal('0'))

        def _exp(date_from, date_to):
            # Net of any reversal (e.g. a cashback-earned expense line
            # reversed via _reverse_cashback), same reasoning as _rev above.
            agg = JournalLine.objects.filter(
                account__account_type='EXPENSE',
                journal_entry__created_at__gte=local_day_start(date_from),
                journal_entry__created_at__lt=local_day_end_exclusive(date_to),
            ).aggregate(d=Sum('debit'), c=Sum('credit'))
            return (agg['d'] or Decimal('0')) - (agg['c'] or Decimal('0'))

        this_month_rev  = _rev(period_start, period_end)
        last_month_rev  = _rev(prev_period_start, prev_period_end)
        this_month_exp  = _exp(period_start, period_end)
        this_month_profit = this_month_rev - this_month_exp

        rev_change_pct = (
            round(float((this_month_rev - last_month_rev) / last_month_rev * 100), 1)
            if last_month_rev > 0 else None
        )

        # ── This month vs last month order count, by day-of-month ─────────────
        # Aligned by day number (1st vs 1st, 2nd vs 2nd, ...) rather than by
        # weekday, so the single-month overview chart shows how far this
        # month has progressed against the same point in the prior one.
        def _daily_order_stats(date_from, date_to, status_filter):
            # Returns per-day (count, amount) for orders matching status_filter
            # — a Q object or kwargs-style filter applied to SalesOrder.
            counts: dict = defaultdict(int)
            amounts: dict = defaultdict(lambda: Decimal('0'))
            qs = SalesOrder.objects.filter(
                created_at__gte=local_day_start(date_from),
                created_at__lt=local_day_end_exclusive(date_to),
            ).filter(status_filter)
            for created_at, grand_total in qs.values_list('created_at', 'grand_total'):
                d = local_period_bucket(created_at, 'day').day
                counts[d] += 1
                amounts[d] += grand_total
            return counts, amounts

        # "This month"/"last month" lines: only DELIVERED/EXCHANGED — a real,
        # kept sale — not every order ever placed regardless of what
        # happened to it since (pending, cancelled, returned).
        _delivered_q = Q(status__in=('DELIVERED', 'EXCHANGED'))
        this_month_daily, this_month_amt = _daily_order_stats(month_start, today, _delivered_q)
        last_month_daily, last_month_amt = _daily_order_stats(last_month_start, last_month_end, _delivered_q)

        # Extra "processing" line (this month only): still in play — not yet
        # delivered/exchanged, and not cancelled/returned either.
        _processing_q = ~Q(status__in=('DELIVERED', 'EXCHANGED', 'CANCELLED', 'RETURNED'))
        this_month_processing_daily, this_month_processing_amt = _daily_order_stats(month_start, today, _processing_q)

        # Show the full previous month for context even though this month's
        # line necessarily stops at today.
        days_in_chart = max(calendar.monthrange(today.year, today.month)[1], last_month_end.day)
        order_comparison_chart = [
            {
                'day':                     d,
                'this_month':              this_month_daily.get(d, 0),
                'this_month_amount':       str(this_month_amt.get(d, Decimal('0'))),
                'last_month':              last_month_daily.get(d, 0),
                'last_month_amount':       str(last_month_amt.get(d, Decimal('0'))),
                'this_month_processing':        this_month_processing_daily.get(d, 0),
                'this_month_processing_amount': str(this_month_processing_amt.get(d, Decimal('0'))),
            }
            for d in range(1, days_in_chart + 1)
        ]

        # ── Financial obligations ─────────────────────────────────────────────
        # Same movement set as SupplierSerializer._totals (the Suppliers
        # page's own "total due") — SUPPLIER_RETURN carries a negative
        # quantity, so including it here nets a credit return against what's
        # owed. Omitting it (as this used to) overstated the dashboard's
        # figure by however much stock had been returned to suppliers.
        credit_moves = StockMovement.objects.filter(
            payment_method='CREDIT', movement_type__in=['PURCHASE', 'SUPPLIER_RETURN'],
        )
        total_credit = sum(m.unit_cost * m.quantity for m in credit_moves)
        total_paid_sup = SupplierPayment.objects.aggregate(t=Sum('amount'))['t'] or Decimal('0')
        supplier_outstanding = Decimal(str(total_credit)) - Decimal(str(total_paid_sup))

        loan_outstanding = Decimal('0')
        for loan in LoanInvestor.objects.filter(is_active=True):
            paid_principal = loan.payments.filter(payment_type='PRINCIPAL').aggregate(t=Sum('amount'))['t'] or Decimal('0')
            loan_outstanding += Decimal(str(loan.principal)) - paid_principal

        partner_agg = PartnerProfitPayment.objects.aggregate(ts=Sum('share_amount'), tp=Sum('paid_amount'))
        partner_outstanding = (Decimal(str(partner_agg['ts'] or 0)) - Decimal(str(partner_agg['tp'] or 0)))

        # ── Cash on hand ───────────────────────────────────────────────────────
        # Every cash-affecting action in the app (COD payments, cash purchases,
        # supplier cash payments, loan cash in/out, partner cash in/out, manual
        # journal entries) posts a JournalLine against Account '1000' (Cash) —
        # so its all-time debit-minus-credit balance IS the current cash
        # position. Same formula as AccountingService.get_ledger's running
        # balance, just unfiltered by date (this is the "closing" balance now).
        cash_agg = JournalLine.objects.filter(account__code='1000').aggregate(d=Sum('debit'), c=Sum('credit'))
        cash_on_hand = (cash_agg['d'] or Decimal('0')) - (cash_agg['c'] or Decimal('0'))
        cash_account = Account.objects.filter(code='1000').first()

        # ── Stock alerts ──────────────────────────────────────────────────────
        active_products = list(Product.objects.filter(is_active=True))
        low_stock_count  = sum(1 for p in active_products if 0 < p.stock_on_hand <= 5)
        out_of_stock     = sum(1 for p in active_products if p.stock_on_hand <= 0)
        # Packages excluded — their stock_on_hand is derived from component
        # stock (see Product.stock_on_hand), so counting them here would
        # double the components' own value into the total.
        total_stock_value = sum(
            (p.stock_on_hand * p.cost_price for p in active_products if not p.is_package),
            Decimal('0'),
        )

        # Cash vs credit ("বাকি") stock — there's no batch/lot tracking, so
        # this can't say exactly which physical units were bought which way.
        # Approximation: split each product's current stock_on_hand
        # proportionally to its all-time PURCHASE quantity by payment_method
        # (e.g. 70% of everything ever bought was on credit -> 70% of what's
        # left on the shelf is treated as credit stock too).
        purchase_qty_by_product: dict = defaultdict(lambda: {'CASH': Decimal('0'), 'CREDIT': Decimal('0')})
        for row in (
            StockMovement.objects.filter(movement_type='PURCHASE')
            .values('product_id', 'payment_method')
            .annotate(qty=Sum('quantity'))
        ):
            purchase_qty_by_product[row['product_id']][row['payment_method']] = row['qty'] or Decimal('0')

        cash_stock_value = Decimal('0')
        credit_stock_value = Decimal('0')
        for p in active_products:
            if p.is_package or p.stock_on_hand <= 0:
                continue
            purchases = purchase_qty_by_product.get(p.id, {'CASH': Decimal('0'), 'CREDIT': Decimal('0')})
            total_purchased = purchases['CASH'] + purchases['CREDIT']
            stock_value = p.stock_on_hand * p.cost_price
            if total_purchased <= 0:
                # No purchase history at all (stock only ever entered via a
                # manual ADJUSTMENT) — default to cash rather than guess.
                cash_stock_value += stock_value
                continue
            cash_ratio = purchases['CASH'] / total_purchased
            cash_stock_value += stock_value * cash_ratio
            credit_stock_value += stock_value * (Decimal('1') - cash_ratio)

        # ── Recent orders ─────────────────────────────────────────────────────
        recent_qs = SalesOrder.objects.order_by('-created_at')[:10]
        recent_orders = [
            {
                'id':           str(o.id),
                'order_number': o.order_number,
                'name_bn':      o.shipping_name_bn or '',
                'name_en':      o.shipping_name_en or '',
                'grand_total':  str(o.grand_total),
                'status':       o.status,
                'created_at':   o.created_at.isoformat(),
            }
            for o in recent_qs
        ]

        # ── Top 5 products by revenue (this calendar month, delivered) ────────
        # Deliberately always "this month" — independent of whatever period
        # the dashboard's own date-range selector is set to, same reasoning
        # as the Home Snapshot card in Analytics being independent of its
        # page's filters.
        top_products_qs = (
            SalesOrderItem.objects
            .filter(
                order__status='DELIVERED',
                order__created_at__gte=local_day_start(month_start),
                order__created_at__lt=local_day_end_exclusive(today),
            )
            .values('product__id', 'product__name_bn', 'product__name_en')
            .annotate(revenue=Sum(ExpressionWrapper(F('unit_price') * F('quantity'), output_field=DecimalField(max_digits=14, decimal_places=2))))
            .order_by('-revenue')[:5]
        )
        top_products = [
            {
                'id':       r['product__id'],
                'name_bn':  r['product__name_bn'],
                'name_en':  r['product__name_en'] or r['product__name_bn'],
                'revenue':  str(r['revenue'] or 0),
            }
            for r in top_products_qs
        ]

        week_start = today - timedelta(days=6)  # rolling 7-day window including today
        # "Sales" everywhere on this dashboard = a real, kept sale —
        # excludes PENDING (nothing confirmed/paid yet), CANCELLED, and
        # RETURNED (revenue was reversed for both). EXCHANGED stays
        # included: the customer kept equivalent value, just swapped for a
        # different product. Same exclusion list as get_sales_summary
        # (Sales Report), so the two stay reconcilable with each other.
        sales_status_exclude = ('PENDING', 'CANCELLED', 'RETURNING', 'RETURNED')
        week_orders_qs = SalesOrder.objects.filter(
            created_at__gte=local_day_start(week_start), created_at__lt=local_day_end_exclusive(today),
        ).exclude(status__in=sales_status_exclude)
        this_month_orders_qs = SalesOrder.objects.filter(
            created_at__gte=local_day_start(period_start),
            created_at__lt=local_day_end_exclusive(period_end),
        ).exclude(status__in=sales_status_exclude)
        this_month_orders = this_month_orders_qs.count()
        this_month_sales_amount = this_month_orders_qs.aggregate(t=Sum('grand_total'))['t'] or Decimal('0')
        # What the couriers keep for delivering these same orders — the
        # delivery fee each courier reported plus its COD collection fee
        # (same two amounts _post_delivery_expense_if_needed books as the
        # delivery expense). Orders with no courier, or whose courier hasn't
        # reported a fee yet, contribute 0.
        from api.models import CourierConsignment
        courier_cost = Decimal('0')
        for c in CourierConsignment.objects.filter(order__in=this_month_orders_qs).select_related('provider'):
            fee = c.delivery_charge or Decimal('0')
            pct = c.provider.cod_fee_percent or Decimal('0')
            if pct > 0 and (c.cod_amount or 0) > 0:
                fee += (c.cod_amount * pct / 100).quantize(Decimal('0.01'))
            courier_cost += fee
        this_month_net_sales_amount = this_month_sales_amount - courier_cost
        return {
            # existing
            'week_orders':           week_orders_qs.count(),
            'week_revenue':          str(_rev(week_start, today)),
            'pending_orders':        SalesOrder.objects.filter(status='PENDING').count(),
            'low_stock_count':       low_stock_count,
            'total_customers':       User.objects.filter(role__code='CUSTOMER', is_active=True).count(),
            'total_products':        Product.objects.filter(is_active=True).count(),
            'monthly_revenue_chart': monthly_chart,
            'order_comparison_chart': order_comparison_chart,
            'status_breakdown':      status_breakdown,
            # new
            'this_month_revenue':    str(this_month_rev),
            'last_month_revenue':    str(last_month_rev),
            'this_month_expense':    str(this_month_exp),
            'this_month_profit':     str(this_month_profit),
            'revenue_change_pct':    rev_change_pct,
            'supplier_outstanding':  str(supplier_outstanding),
            'loan_outstanding':      str(loan_outstanding),
            'partner_outstanding':   str(partner_outstanding),
            'cash_on_hand':          str(cash_on_hand),
            'cash_account_id':       str(cash_account.id) if cash_account else None,
            'out_of_stock_count':    out_of_stock,
            'total_stock_value':     str(total_stock_value),
            'cash_stock_value':      str(cash_stock_value),
            'credit_stock_value':    str(credit_stock_value),
            'this_month_orders':     this_month_orders,
            'this_month_sales_amount': str(this_month_sales_amount),
            'this_month_courier_cost': str(courier_cost),
            'this_month_net_sales_amount': str(this_month_net_sales_amount),
            'recent_orders':         recent_orders,
            'top_products':          top_products,
            'period_from':           period_start.isoformat(),
            'period_to':             period_end.isoformat(),
        }
