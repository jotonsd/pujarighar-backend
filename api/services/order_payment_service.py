"""Partial payments staff record on an order (admin panel only) — e.g. a
৳200 bKash advance on a COD order. Customers can't pay part of an order on
the website or app.

Money flow:
  add    : Dr Cash (1000) / Cr Customer Advance (2150) — the money is in, but
           it's owed back to the customer until the order is delivered.
  deliver: OrderService's payment journal takes the advance off 2150 and only
           counts the rest as cash collected (see advance_to_apply).
  remove : the reverse of add (refund or a mistake) — only before delivery.

The courier collects SalesOrder.cod_collect_amount (total - advance), and the
order is PARTIAL while 0 < paid < total.
"""
import logging
from decimal import Decimal

from django.db import transaction
from django.db.models import Sum
from rest_framework.exceptions import ValidationError

from api.models import Account, JournalEntry, JournalLine, OrderPayment, SalesOrder, User
from api.utils.journal_number import next_entry_number

logger = logging.getLogger(__name__)

CASH = '1000'
ADVANCE = '2150'
_CLOSED = ('CANCELLED', 'RETURNING', 'RETURNED', 'EXCHANGED')


def _err(bn: str, en: str):
    return ValidationError({'message_bn': bn, 'message_en': en})


def _sale_booked(order: SalesOrder) -> bool:
    """The delivery/payment journal is posted — the advance is already used up."""
    return JournalEntry.objects.filter(reference_type__in=('PAYMENT', 'SALE'), reference_id=order.id).exists()


def _journal(order: SalesOrder, user: User, amount: Decimal, refund: bool, payment: OrderPayment) -> None:
    accounts = {a.code: a for a in Account.objects.filter(code__in=(CASH, ADVANCE))}
    if len(accounts) < 2:
        logger.warning('Order advance journal skipped: account 1000 or 2150 missing')
        return
    word_bn, word_en = ('অগ্রিম ফেরত', 'Advance refunded') if refund else ('অগ্রিম গ্রহণ', 'Advance received')
    entry = JournalEntry.objects.create(
        entry_number=next_entry_number(), reference_type='ORDER_ADVANCE', reference_id=order.id,
        description_bn=f'{word_bn} — {order.order_number} ({payment.get_method_display()}{" " + payment.reference if payment.reference else ""})',
        description_en=f'{word_en} — {order.order_number} ({payment.method}{" " + payment.reference if payment.reference else ""})',
        created_by=user, is_posted=True,
    )
    debit, credit = (ADVANCE, CASH) if refund else (CASH, ADVANCE)
    JournalLine.objects.create(journal_entry=entry, account=accounts[debit], debit=amount, credit=Decimal('0'))
    JournalLine.objects.create(journal_entry=entry, account=accounts[credit], debit=Decimal('0'), credit=amount)


def sync_status(order: SalesOrder) -> SalesOrder:
    """amount_paid = what's recorded; status follows it (never touches a PAID order)."""
    paid = order.payments.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    order.amount_paid = paid
    if order.payment_status != 'PAID':
        if paid <= 0:
            order.payment_status = 'UNPAID'
        elif paid >= order.grand_total:
            order.payment_status = 'PAID'
        else:
            order.payment_status = 'PARTIAL'
    order.save(update_fields=['amount_paid', 'payment_status'])
    from api.services.courier_cod_service import flag_cod_change
    flag_cod_change(order)  # an advance lowers what the courier should collect
    return order


@transaction.atomic
def add_payment(order: SalesOrder, user: User, amount, method: str, reference: str = '', note: str = '', receipt=None) -> OrderPayment:
    order = SalesOrder.objects.select_for_update().get(pk=order.pk)
    try:
        amount = Decimal(str(amount)).quantize(Decimal('0.01'))
    except Exception:
        raise _err('সঠিক টাকার পরিমাণ দিন', 'Enter a valid amount')
    if amount <= 0:
        raise _err('টাকার পরিমাণ ০-এর বেশি হতে হবে', 'Amount must be more than 0')
    if order.payment_method != 'COD':
        raise _err('শুধু ক্যাশ অন ডেলিভারি অর্ডারে আংশিক পেমেন্ট যোগ করা যায়',
                   'Partial payments are only for Cash on Delivery orders')
    if order.status in _CLOSED:
        raise _err('বাতিল/ফেরত অর্ডারে পেমেন্ট যোগ করা যায় না', 'Not for a cancelled/returned order')
    if order.payment_status == 'PAID' or _sale_booked(order):
        raise _err('এই অর্ডার ইতিমধ্যে পরিশোধিত', 'This order is already paid')
    due = order.amount_due
    if amount > due:
        raise _err(f'বাকি আছে মাত্র ৳{due:.0f}', f'Only ৳{due:.0f} is due')
    if method not in dict(OrderPayment.METHOD_CHOICES):
        raise _err('পেমেন্টের ধরন বেছে নিন (বিকাশ/নগদ/বাংলা QR/ব্যাংক)', 'Choose a payment type')
    if receipt is not None:
        if not (getattr(receipt, 'content_type', '') or '').startswith('image/'):
            raise _err('রসিদ হিসেবে শুধু ছবি দেওয়া যাবে', 'The receipt must be an image')
        if receipt.size > 5 * 1024 * 1024:
            raise _err('রসিদের ছবি ৫MB-এর কম হতে হবে', 'The receipt image must be under 5MB')

    payment = OrderPayment.objects.create(
        order=order, amount=amount, method=method,
        reference=(reference or '').strip()[:100], note=(note or '').strip()[:300], received_by=user,
        receipt=receipt,
    )
    _journal(order, user, amount, refund=False, payment=payment)
    sync_status(order)
    if order.payment_status == 'PAID':
        # The whole amount came in this way — book the sale now, like "mark COD paid" does.
        from api.services.order_service import OrderService
        OrderService()._create_payment_journal(order, user)
    logger.info(f'Order {order.order_number}: ৳{amount} {method} recorded by {user.email} (now {order.payment_status})')
    return payment


@transaction.atomic
def remove_payment(payment: OrderPayment, user: User) -> SalesOrder:
    order = SalesOrder.objects.select_for_update().get(pk=payment.order_id)
    if _sale_booked(order):
        raise _err('ডেলিভারি/পেমেন্ট হিসাব হয়ে গেছে — এখন আর সরানো যাবে না',
                   'The sale is already booked — this payment can no longer be removed')
    _journal(order, user, payment.amount, refund=True, payment=payment)
    logger.info(f'Order {order.order_number}: ৳{payment.amount} {payment.method} removed by {user.email}')
    if payment.receipt:
        payment.receipt.delete(save=False)
    payment.delete()
    return sync_status(order)


def advance_to_apply(order: SalesOrder, cash_total: Decimal) -> Decimal:
    """How much of the recorded advance pays for this sale (the rest of
    cash_total is collected at delivery). Called when the sale is booked."""
    advance = order.payments.aggregate(t=Sum('amount'))['t'] or Decimal('0')
    return min(advance, max(Decimal('0'), cash_total))


def _url(f, request):
    if not f:
        return None
    return request.build_absolute_uri(f.url) if request else f.url


def _who(user):
    if not user:
        return None
    profile = getattr(user, 'profile', None)
    return (profile and (profile.full_name_bn or profile.full_name_en)) or user.email


def transactions(order: SalesOrder, request=None) -> list[dict]:
    """Every money movement on one order, oldest first, for the admin
    "লেনদেন" list: staff-recorded payments, the Bangla QR receipt, the online
    gateway payment and the cash the courier/rider collected at delivery."""
    rows = []
    advance = Decimal('0')
    for p in order.payments.select_related('received_by').all():
        advance += p.amount
        rows.append({
            'id': str(p.id), 'kind': 'RECORDED', 'type_bn': 'আংশিক/অগ্রিম পেমেন্ট', 'type_en': 'Recorded payment',
            'amount': str(p.amount), 'method': p.method, 'method_label': p.get_method_display(),
            'reference': p.reference, 'note': p.note, 'receipt': _url(p.receipt, request),
            'status': 'RECEIVED', 'by': _who(p.received_by), 'at': p.created_at.isoformat(),
            'can_delete': True,
        })

    proof = getattr(order, 'manual_payment_proof', None) if hasattr(order, 'manual_payment_proof') else None
    if proof:
        rows.append({
            'id': f'qr-{proof.pk}', 'kind': 'QR', 'type_bn': 'বাংলা QR', 'type_en': 'Bangla QR',
            'amount': str(order.grand_total), 'method': 'QR', 'method_label': 'Bangla QR',
            'reference': proof.sender_number, 'note': proof.admin_note,
            'receipt': _url(proof.receipt_image, request),
            'status': proof.status, 'by': _who(proof.reviewed_by),
            'at': proof.created_at.isoformat() if getattr(proof, 'created_at', None) else order.created_at.isoformat(),
            'can_delete': False,
        })

    txn = getattr(order, 'payment_transaction', None) if hasattr(order, 'payment_transaction') else None
    if txn:
        rows.append({
            'id': f'gw-{txn.pk}', 'kind': 'ONLINE', 'type_bn': 'অনলাইন পেমেন্ট', 'type_en': 'Online payment',
            'amount': str(txn.amount if txn.amount is not None else order.grand_total),
            'method': 'SSLCOMMERZ', 'method_label': txn.card_type or 'SSLCommerz',
            'reference': txn.bank_tran_id or txn.tran_id, 'note': f'Tran ID: {txn.tran_id}' if txn.bank_tran_id else '',
            'receipt': None, 'status': txn.status, 'by': None, 'at': txn.created_at.isoformat(),
            'can_delete': False,
        })

    if order.payment_method == 'COD' and order.payment_status == 'PAID':
        collected = max(Decimal('0'), order.grand_total - advance)
        if collected > 0:
            sale = (JournalEntry.objects.filter(reference_type__in=('PAYMENT', 'SALE'), reference_id=order.id)
                    .select_related('created_by').order_by('created_at').first())
            rows.append({
                'id': 'cod', 'kind': 'COD', 'type_bn': 'ডেলিভারিতে সংগ্রহ', 'type_en': 'Collected on delivery',
                'amount': str(collected), 'method': 'COD', 'method_label': 'ক্যাশ অন ডেলিভারি',
                'reference': '', 'note': '', 'receipt': None, 'status': 'RECEIVED',
                'by': _who(sale.created_by) if sale else None,
                'at': (sale.created_at if sale else order.updated_at).isoformat(),
                'can_delete': False,
            })

    rows.sort(key=lambda r: r['at'])
    return rows
