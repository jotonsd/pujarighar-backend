import logging
from decimal import Decimal

from django.db.models import Count, Q, Sum
from django.db.models.functions import Coalesce

from api.models import (
    CourierConsignment, PendingCheckout, Profile, SalesOrder,
    StockMovement,
)
from api.utils.dates import local_day_start, local_day_end_exclusive

logger = logging.getLogger(__name__)

# Orders in these statuses were never a real kept sale — same exclusion
# convention AccountingService.get_native_sales_metrics already uses.
_EXCLUDED_STATUSES = ('PENDING', 'CANCELLED', 'RETURNING', 'RETURNED')


class OperationsReportService:
    """Business/ops reports computed straight from our own order, stock, and
    courier data — no GA4/Search Console dependency. Each method mirrors
    AccountingService's date-range convention (from_date/to_date as ISO
    strings, converted via local_day_start/local_day_end_exclusive)."""

    def _range(self, from_date: str, to_date: str):
        return (
            local_day_start(from_date) if from_date else None,
            local_day_end_exclusive(to_date) if to_date else None,
        )

    # ─── Repeat purchase rate / customer LTV ───────────────────────────────

    def get_repeat_purchase_report(self, from_date: str, to_date: str) -> dict:
        date_from, date_to = self._range(from_date, to_date)

        orders_qs = SalesOrder.objects.exclude(status__in=_EXCLUDED_STATUSES).filter(
            is_guest=False, customer__isnull=False,
        )
        period_qs = orders_qs
        if date_from:
            period_qs = period_qs.filter(created_at__gte=date_from)
        if date_to:
            period_qs = period_qs.filter(created_at__lt=date_to)

        customer_ids = list(period_qs.values_list('customer_id', flat=True).distinct())
        total_customers = len(customer_ids)
        if total_customers == 0:
            return {
                'total_customers': 0, 'repeat_customers': 0, 'repeat_rate': 0.0,
                'average_ltv': '0.00', 'top_customers': [],
            }

        # All-time order count/spend for each of those customers — "repeat"
        # means they have more than one order ever, not just in this window.
        lifetime = (
            orders_qs.filter(customer_id__in=customer_ids)
            .values('customer_id')
            .annotate(order_count=Count('id'), total_spend=Sum('grand_total'))
        )
        lifetime_by_customer = {row['customer_id']: row for row in lifetime}

        repeat_customers = sum(1 for row in lifetime_by_customer.values() if row['order_count'] > 1)
        total_spend_all = sum((row['total_spend'] or Decimal('0')) for row in lifetime_by_customer.values())
        average_ltv = (total_spend_all / total_customers).quantize(Decimal('0.01')) if total_customers else Decimal('0')

        top_rows = sorted(lifetime_by_customer.items(), key=lambda kv: kv[1]['total_spend'] or 0, reverse=True)[:10]
        profiles_by_user = {p.user_id: p for p in Profile.objects.filter(user_id__in=[cid for cid, _ in top_rows])}
        top_customers = [{
            'customer_id': str(cid),
            'name_bn': getattr(profiles_by_user.get(cid), 'full_name_bn', '') or '',
            'name_en': getattr(profiles_by_user.get(cid), 'full_name_en', '') or '',
            'order_count': row['order_count'],
            'total_spend': str(row['total_spend'] or Decimal('0')),
        } for cid, row in top_rows]

        return {
            'total_customers': total_customers,
            'repeat_customers': repeat_customers,
            'repeat_rate': round(repeat_customers / total_customers * 100, 1),
            'average_ltv': str(average_ltv),
            'top_customers': top_customers,
        }

    # ─── Stock-out frequency ────────────────────────────────────────────────

    def get_stockout_frequency_report(self, from_date: str, to_date: str) -> dict:
        """Reconstructs each product/variant's running stock balance from its
        full StockMovement history (not just the range) so a crossing from
        positive to <=0 can be detected correctly even if the movement that
        caused it happened right at the range boundary — then counts only
        the crossings whose movement timestamp falls inside [from_date, to_date]."""
        date_from, date_to = self._range(from_date, to_date)

        movements = (
            StockMovement.objects.all()
            .select_related('product', 'variant')
            .order_by('product_id', 'variant_id', 'created_at')
        )

        counts: dict[tuple, dict] = {}
        running: dict[tuple, Decimal] = {}

        for m in movements:
            key = (m.product_id, m.variant_id)
            before = running.get(key, Decimal('0'))
            after = before + m.quantity
            running[key] = after

            in_range = (date_from is None or m.created_at >= date_from) and (date_to is None or m.created_at < date_to)
            if in_range and before > 0 and after <= 0:
                variant_suffix = f' ({m.variant.sku_suffix})' if m.variant and m.variant.sku_suffix else ''
                entry = counts.setdefault(key, {
                    'product_id': str(m.product_id),
                    'variant_id': str(m.variant_id) if m.variant_id else None,
                    'name_bn': m.product.name_bn + variant_suffix,
                    'name_en': m.product.name_en + variant_suffix,
                    'count': 0,
                })
                entry['count'] += 1

        rows = sorted(counts.values(), key=lambda r: r['count'], reverse=True)
        return {
            'total_stockout_events': sum(r['count'] for r in rows),
            'affected_products': len(rows),
            'top_products': rows[:15],
        }

    # ─── Courier fulfillment time ───────────────────────────────────────────

    def get_courier_fulfillment_report(self, from_date: str, to_date: str) -> dict:
        date_from, date_to = self._range(from_date, to_date)

        consignments = CourierConsignment.objects.select_related('provider', 'order')
        if date_from:
            consignments = consignments.filter(created_at__gte=date_from)
        if date_to:
            consignments = consignments.filter(created_at__lt=date_to)

        by_provider: dict[str, dict] = {}
        for c in consignments:
            delivered_log = c.order.status_logs.filter(to_status='DELIVERED').order_by('changed_at').first()
            bucket = by_provider.setdefault(c.provider.code, {
                'provider': c.provider.name, 'assigned': 0, 'delivered': 0, 'total_hours': Decimal('0'),
            })
            bucket['assigned'] += 1
            if delivered_log:
                hours = (delivered_log.changed_at - c.created_at).total_seconds() / 3600
                bucket['delivered'] += 1
                bucket['total_hours'] += Decimal(str(round(hours, 2)))

        rows = []
        for code, b in by_provider.items():
            avg_hours = round(float(b['total_hours']) / b['delivered'], 1) if b['delivered'] else None
            rows.append({
                'provider_code': code,
                'provider': b['provider'],
                'assigned': b['assigned'],
                'delivered': b['delivered'],
                'delivery_rate': round(b['delivered'] / b['assigned'] * 100, 1) if b['assigned'] else 0.0,
                'average_hours': avg_hours,
            })
        rows.sort(key=lambda r: r['assigned'], reverse=True)
        return {'providers': rows}

    # ─── COD vs Prepaid cancellation/return rate ───────────────────────────

    def get_cod_vs_prepaid_report(self, from_date: str, to_date: str) -> dict:
        date_from, date_to = self._range(from_date, to_date)

        orders_qs = SalesOrder.objects.all()
        if date_from:
            orders_qs = orders_qs.filter(created_at__gte=date_from)
        if date_to:
            orders_qs = orders_qs.filter(created_at__lt=date_to)

        def bucket_stats(qs):
            total = qs.count()
            cancelled = qs.filter(status='CANCELLED').count()
            returned = qs.filter(status__in=('RETURNING', 'RETURNED', 'PARTIALLY_DELIVERED')).count()
            return {
                'total_orders': total,
                'cancelled': cancelled,
                'returned': returned,
                'cancellation_rate': round(cancelled / total * 100, 1) if total else 0.0,
                'return_rate': round(returned / total * 100, 1) if total else 0.0,
            }

        return {
            'cod': bucket_stats(orders_qs.filter(payment_method='COD')),
            'prepaid': bucket_stats(orders_qs.exclude(payment_method='COD')),
        }

    # ─── Promo code discount/margin impact ─────────────────────────────────

    def get_promo_margin_report(self, from_date: str, to_date: str) -> dict:
        """Discount-vs-revenue impact per promo code — not a full margin
        calculation (that would need per-item COGS at time of sale), but a
        direct, honest measure of how much revenue a code drove vs. how much
        discount it cost, which is what "is this code worth it" actually
        needs."""
        date_from, date_to = self._range(from_date, to_date)

        orders_qs = SalesOrder.objects.exclude(status__in=_EXCLUDED_STATUSES).exclude(promo_code_used='')
        if date_from:
            orders_qs = orders_qs.filter(created_at__gte=date_from)
        if date_to:
            orders_qs = orders_qs.filter(created_at__lt=date_to)

        rows = (
            orders_qs.values('promo_code_used')
            .annotate(
                orders=Count('id'),
                total_discount=Coalesce(Sum('mobile_app_discount_amount'), Decimal('0')),
                total_revenue=Coalesce(Sum('grand_total'), Decimal('0')),
            )
            .order_by('-total_revenue')
        )
        result = []
        for r in rows:
            discount_pct = round(float(r['total_discount']) / float(r['total_revenue']) * 100, 1) if r['total_revenue'] else 0.0
            result.append({
                'code': r['promo_code_used'],
                'orders': r['orders'],
                'total_discount': str(r['total_discount']),
                'total_revenue': str(r['total_revenue']),
                'discount_pct_of_revenue': discount_pct,
            })
        return {'codes': result}

    # ─── Payment gateway failure rate ───────────────────────────────────────

    def get_payment_gateway_failure_report(self, from_date: str, to_date: str) -> dict:
        date_from, date_to = self._range(from_date, to_date)

        qs = PendingCheckout.objects.all()
        if date_from:
            qs = qs.filter(created_at__gte=date_from)
        if date_to:
            qs = qs.filter(created_at__lt=date_to)

        rows = (
            qs.values('payment_method')
            .annotate(
                attempts=Count('id'),
                failed=Count('id', filter=Q(status='FAILED')),
                cancelled=Count('id', filter=Q(status='CANCELLED')),
                confirmed=Count('id', filter=Q(status='CONFIRMED')),
            )
            .order_by('-attempts')
        )
        result = []
        for r in rows:
            # "Resolved" attempts exclude still-PENDING ones (customer hasn't
            # finished the gateway flow yet, not a failure) from the
            # denominator — an in-progress attempt shouldn't count against
            # the gateway.
            resolved = r['failed'] + r['cancelled'] + r['confirmed']
            result.append({
                'payment_method': r['payment_method'],
                'attempts': r['attempts'],
                'failed': r['failed'],
                'cancelled': r['cancelled'],
                'confirmed': r['confirmed'],
                'failure_rate': round(r['failed'] / resolved * 100, 1) if resolved else 0.0,
            })
        return {'gateways': result}
