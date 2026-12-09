import logging
import re
import threading
from decimal import Decimal
from email.utils import formataddr

from django.conf import settings
from django.core.mail import EmailMultiAlternatives, get_connection
from django.db import close_old_connections
from django.utils import timezone

from api.models import SiteSetting, User
from api.services.notification_recipients import get_notified_users
from api.services.short_link_service import get_short_url
from api.services.sms_service import send_sms
from api.services.telegram_service import send_telegram_message

logger = logging.getLogger(__name__)


def _get_connection():
    s = SiteSetting.get()
    if not s.email_host or not s.email_host_user:
        return None, None
    # Port 465 is implicit-SSL; STARTTLS (use_tls) only applies to 587/25.
    use_ssl = s.email_port == 465
    conn = get_connection(
        backend='django.core.mail.backends.smtp.EmailBackend',
        host=s.email_host,
        port=s.email_port,
        username=s.email_host_user,
        password=s.email_host_password,
        use_tls=s.email_use_tls and not use_ssl,
        use_ssl=use_ssl,
        fail_silently=False,
    )
    address  = s.email_default_from or s.email_host_user
    sender_name = f"{s.company_name_bn} | {s.company_name_en}" if s.company_name_bn or s.company_name_en else "PujariGhar"
    from_email = formataddr((sender_name, address))
    return conn, from_email


def _admin_emails():
    return list(
        get_notified_users()
        .exclude(email='')
        .values_list('email', flat=True)
    )


def _html_to_text(html: str) -> str:
    text = re.sub(r'<br\s*/?>|</tr>|</p>|</h\d>', '\n', html)
    text = re.sub(r'<[^>]+>', '', text)
    text = re.sub(r'\n\s*\n+', '\n\n', text)
    return text.strip()


def _send_async(subject, html_body, recipients):
    def _send():
        try:
            conn, from_email = _get_connection()
            if not conn:
                logger.warning(f"Mail skipped (no SMTP configured): subject={subject!r} recipients={recipients}")
                return
            if not recipients:
                logger.warning(f"Mail skipped (no recipients): subject={subject!r}")
                return
            s = SiteSetting.get()
            reply_to = [s.email_default_from or s.email_host_user]
            msg = EmailMultiAlternatives(
                subject,
                _html_to_text(html_body),
                from_email,
                recipients,
                reply_to=reply_to,
                connection=conn,
            )
            msg.attach_alternative(html_body, 'text/html')
            msg.send()
            logger.info(f"Mail sent: subject={subject!r} recipients={recipients}")
        except Exception as e:
            logger.error(f"Mail send error: subject={subject!r} recipients={recipients} error={e}", exc_info=True)
    threading.Thread(target=_send, daemon=True).start()


def _customer_email(order) -> str | None:
    email = (
        (order.customer.email if order.customer else None)
        or order.guest_email
        or None
    )
    return email.strip() if email and email.strip() else None


def _customer_lang(order) -> str:
    if order.customer and order.customer.preferred_language:
        return order.customer.preferred_language
    return 'bn'


def _customer_display(order) -> str:
    """Admin-facing "who placed this order" line. Guests never have an
    email (it's not collected at guest/POS checkout), only a name + phone —
    showing just the email (or 'Guest' when it's blank) silently dropped
    that name/phone, which is the only identifying info admin has for them."""
    name  = order.shipping_name_bn or order.shipping_name_en or ''
    parts = [p for p in [name, order.shipping_phone] if p]
    label = ' — '.join(parts) if parts else 'Guest'
    email = _customer_email(order)
    return f'{label} ({email})' if email else label


def _telegram_order_block(order, header: str) -> str:
    """Shared multi-line Telegram layout for every order-lifecycle event
    (new/cancelled/delivered/returned/payment) — Telegram only, the email
    templates keep their own HTML layout untouched. Email line omitted
    entirely when the order has none (guest/POS orders usually don't)."""
    name = order.shipping_name_bn or order.shipping_name_en or 'Guest'
    address = order.shipping_address_bn or order.shipping_address_en or ''
    location = ', '.join(p for p in [order.shipping_thana, order.shipping_district] if p)
    full_address = ', '.join(p for p in [address, location] if p)
    lines = [
        header,
        f"Order No: {order.order_number}",
        f"Name: {name}",
        f"Phone: {order.shipping_phone or '-'}",
    ]
    email = _customer_email(order)
    if email:
        lines.append(f"Email: {email}")
    lines.append(f"Address: {full_address}")
    lines.append(f"Payment Method: {order.payment_method}")
    lines.append(f"Amount: ৳{_fmt(order.grand_total)}")
    return "\n".join(lines)


def _fmt(value) -> str:
    try:
        return f'{Decimal(str(value)):,.2f}'
    except Exception:
        return '0.00'


def _order_summary_html(order, is_bn: bool):
    name = (lambda p: p.name_bn) if is_bn else (lambda p: p.name_en)
    items_html = ''.join(
        f"<tr><td style='padding:4px 8px'>{name(item.product)}</td>"
        f"<td style='padding:4px 8px;text-align:center'>{int(item.quantity)}</td>"
        f"<td style='padding:4px 8px;text-align:right'>৳{_fmt(item.line_total)}</td></tr>"
        for item in order.items.select_related('product').all()
    )
    headers = ('পণ্য', 'পরিমাণ', 'মোট') if is_bn else ('Product', 'Qty', 'Total')
    discount_amount = Decimal(str(order.discount_amount or 0))
    delivery_charge = Decimal(str(order.delivery_charge or 0))

    totals_rows = ''
    if discount_amount > 0:
        product_total = Decimal(str(order.subtotal)) + discount_amount
        totals_rows += (
            f"<tr><td colspan='2' style='padding:4px 8px;text-align:right;color:#6b7280'>{'পণ্য মূল্য' if is_bn else 'Product Total'}</td>"
            f"<td style='padding:4px 8px;text-align:right'>৳{_fmt(product_total)}</td></tr>"
        )
        totals_rows += (
            f"<tr><td colspan='2' style='padding:4px 8px;text-align:right;color:#166534'>{'ছাড়' if is_bn else 'Discount'}</td>"
            f"<td style='padding:4px 8px;text-align:right;color:#166534'>−৳{_fmt(discount_amount)}</td></tr>"
        )
        totals_rows += (
            f"<tr><td colspan='2' style='padding:4px 8px;text-align:right;color:#6b7280'>{'সাবটোটাল' if is_bn else 'Subtotal'}</td>"
            f"<td style='padding:4px 8px;text-align:right'>৳{_fmt(order.subtotal)}</td></tr>"
        )
    if delivery_charge > 0:
        totals_rows += (
            f"<tr><td colspan='2' style='padding:4px 8px;text-align:right;color:#6b7280'>{'ডেলিভারি চার্জ' if is_bn else 'Delivery Charge'}</td>"
            f"<td style='padding:4px 8px;text-align:right'>৳{_fmt(delivery_charge)}</td></tr>"
        )

    grand_label = 'সর্বমোট' if is_bn else 'Grand Total'
    return f"""
    <table style='width:100%;border-collapse:collapse;font-size:13px'>
      <thead>
        <tr style='background:#fef3c7'>
          <th style='padding:6px 8px;text-align:left'>{headers[0]}</th>
          <th style='padding:6px 8px'>{headers[1]}</th>
          <th style='padding:6px 8px;text-align:right'>{headers[2]}</th>
        </tr>
      </thead>
      <tbody>{items_html}</tbody>
      <tfoot>
        {totals_rows}
        <tr><td colspan='3' style='padding:8px;text-align:right;font-weight:bold;border-top:1px solid #e5e7eb'>
          {grand_label}: ৳{_fmt(order.grand_total)}
        </td></tr>
      </tfoot>
    </table>
    """


def _cashback_note_html(order, is_bn: bool) -> str:
    cb = Decimal(str(order.cashback_amount or 0))
    if order.is_guest or not order.customer_id or cb <= 0:
        return ''
    if is_bn:
        return f"""
        <p style='background:#ecfdf5;border:1px solid #a7f3d0;color:#166534;padding:10px 14px;border-radius:8px;font-size:13px;margin-top:16px'>
          ★ এই অর্ডারে আপনি <strong>৳{_fmt(cb)}</strong> ক্যাশব্যাক অর্জন করেছেন — আপনার অ্যাকাউন্টে যোগ হয়েছে, পরবর্তী অর্ডারে ব্যবহার করুন।
        </p>
        """
    return f"""
    <p style='background:#ecfdf5;border:1px solid #a7f3d0;color:#166534;padding:10px 14px;border-radius:8px;font-size:13px;margin-top:16px'>
      ★ You earned <strong>৳{_fmt(cb)}</strong> cashback on this order — added to your account, redeemable on your next purchase.
    </p>
    """


def _referral_share_block(code: str, is_bn: bool) -> str:
    if not code:
        return ''
    if is_bn:
        return f"""
        <p style='background:#fffbeb;border:1px solid #fde68a;color:#92400e;padding:10px 14px;border-radius:8px;font-size:13px;margin-top:12px'>
          🎁 আপনার রেফারেল কোড <strong>{code}</strong> বন্ধুদের সাথে শেয়ার করুন — তারা অর্ডার করলে আপনি রেফারেল বোনাস পাবেন!
        </p>
        """
    return f"""
    <p style='background:#fffbeb;border:1px solid #fde68a;color:#92400e;padding:10px 14px;border-radius:8px;font-size:13px;margin-top:12px'>
      🎁 Share your referral code <strong>{code}</strong> with friends — you'll earn a referral bonus when they order!
    </p>
    """


def _referral_share_html(order, is_bn: bool) -> str:
    if order.is_guest or not order.customer_id:
        return ''
    return _referral_share_block(order.customer.referral_code, is_bn)


def _base_html(title, body_content):
    return f"""
    <div style='font-family:Arial,sans-serif;max-width:600px;margin:0 auto;border:1px solid #e5e7eb;border-radius:8px;overflow:hidden'>
      <div style='background:#f59e0b;padding:20px 24px'>
        <h1 style='color:#fff;margin:0;font-size:20px'>পূজারিঘর — PujariGhar</h1>
      </div>
      <div style='padding:24px'>
        <h2 style='color:#1f2937;margin-top:0'>{title}</h2>
        {body_content}
      </div>
      <div style='background:#f9fafb;padding:12px 24px;text-align:center;font-size:12px;color:#9ca3af'>
        পূজারিঘর | PujariGhar — All your puja essentials in one place.
      </div>
    </div>
    """


# ── Public API ────────────────────────────────────────────────────────────────

def send_password_reset(user, reset_link: str):
    if not user.email:
        return
    body = _base_html(
        "পাসওয়ার্ড রিসেট করুন — Reset Your Password",
        f"""
        <p>আপনি আপনার পাসওয়ার্ড রিসেট করার অনুরোধ করেছেন।<br>
        We received a request to reset your password.</p>
        <p style='text-align:center;margin:24px 0'>
          <a href='{reset_link}' style='display:inline-block;padding:12px 28px;background:#f59e0b;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold'>
            পাসওয়ার্ড রিসেট করুন / Reset Password
          </a>
        </p>
        <p style='color:#6b7280;font-size:12px;margin-top:16px'>
        এই লিংকটি ৩০ মিনিটের জন্য বৈধ। যদি আপনি এই অনুরোধ না করেন, এই ইমেইলটি উপেক্ষা করুন।<br>
        This link is valid for 30 minutes. If you didn't request this, you can safely ignore this email.
        </p>
        """
    )
    _send_async("[PujariGhar] Reset Your Password", body, [user.email])


def send_welcome(user):
    if not user.email:
        return
    is_bn = user.preferred_language == 'bn'

    if is_bn:
        title = "পূজারিঘরে স্বাগতম! — Welcome to PujariGhar"
        intro = "আপনার অ্যাকাউন্ট সফলভাবে তৈরি হয়েছে। পূজারিঘরে আপনাকে স্বাগতম!"
        outro = "কেনাকাটা শুরু করুন এবং পূজার সকল প্রয়োজনীয় সামগ্রী এক জায়গায় পান।"
    else:
        title = "Welcome to PujariGhar!"
        intro = "Your account has been created successfully. Welcome to PujariGhar!"
        outro = "Start shopping and get all your puja essentials in one place."

    body = _base_html(
        title,
        f"""
        <p>{intro}</p>
        {_referral_share_block(user.referral_code, is_bn)}
        <p style='color:#6b7280;font-size:12px;margin-top:16px'>{outro}</p>
        """
    )
    _send_async("[PujariGhar] Welcome to PujariGhar!", body, [user.email])


def send_order_created(order):
    customer_email = _customer_email(order)
    admins = _admin_emails()
    is_bn = _customer_lang(order) == 'bn'

    # Customer mail — single language, based on customer's preferred_language
    if customer_email:
        if is_bn:
            title = f"অর্ডার নিশ্চিত হয়েছে — Order Confirmed #{order.order_number}"
            intro = "আপনার অর্ডার সফলভাবে গ্রহণ করা হয়েছে।"
            outro = "আপনার অর্ডার শীঘ্রই প্রস্তুত করা হবে। ধন্যবাদ!"
        else:
            title = f"Order Confirmed #{order.order_number}"
            intro = "Your order has been placed successfully."
            outro = "Your order will be prepared shortly. Thank you!"
        body = _base_html(
            title,
            f"""
            <p>{intro}</p>
            <p><strong>Order #:</strong> {order.order_number}<br>
            <strong>Payment:</strong> {order.payment_method} — {order.payment_status}</p>
            {_order_summary_html(order, is_bn)}
            <p style='color:#6b7280;font-size:12px;margin-top:16px'>{outro}</p>
            """
        )
        _send_async(f"[PujariGhar] Order #{order.order_number} Confirmed", body, [customer_email])

    # Admin mail
    if admins:
        body = _base_html(
            f"New Order #{order.order_number}",
            f"""
            <p>A new order has been placed.</p>
            <p><strong>Order #:</strong> {order.order_number}<br>
            <strong>Customer:</strong> {_customer_display(order)}<br>
            <strong>Payment:</strong> {order.payment_method} — {order.payment_status}</p>
            {_order_summary_html(order, False)}
            """
        )
        _send_async(f"[PujariGhar] New Order #{order.order_number}", body, admins)
        send_telegram_message(_telegram_order_block(order, "🚀🚀New order🚀🚀"))


def send_order_confirmed(order):
    """Customer SMS only, fired when staff move an order PENDING → CONFIRMED
    (not at initial placement, which already gets send_order_created's
    email) — reaches every customer since it doesn't depend on having an
    email on file."""
    if not order.shipping_phone:
        return
    is_bn = _customer_lang(order) == 'bn'
    locale = 'bn' if is_bn else 'en'
    tracking_url = get_short_url(f'{settings.FRONTEND_URL}/{locale}/orders/{order.legacy_uuid}/tracking')
    name = (order.shipping_name_bn if is_bn else order.shipping_name_en) \
        or order.shipping_name_bn or order.shipping_name_en or ''

    if is_bn:
        confirmed_line = f"অর্ডার #{order.order_number} নিশ্চিত হয়েছে।"
        track_line = f"ট্র্যাক: {tracking_url}"
        greeting = f"প্রিয় {name}," if name else ""
        signature = "পূজারিঘর"
    else:
        confirmed_line = f"Order #{order.order_number} confirmed."
        track_line = f"Track: {tracking_url}"
        greeting = f"Dear {name}," if name else ""
        signature = "PujariGhar"

    sms_text = "\n".join(l for l in [greeting, confirmed_line, track_line, signature] if l)

    # Bengali/Unicode SMS is capped at 67 chars/segment once multi-part (70
    # single) — far tighter than GSM-7's 153/160 — so an unusually long
    # customer name can push the full greeting+signature wording into a 3rd
    # billed segment. Fall back to just the two essential lines whenever
    # that happens, rather than always paying for the extra segment.
    segment_size = 67 if is_bn else 153
    if len(sms_text) > segment_size * 2:
        sms_text = "\n".join([confirmed_line, track_line])

    send_sms(order.shipping_phone, sms_text, order=order)


def send_payment_link(order, gateway_url: str):
    """Admin-triggered only (order_views.send_payment_link) — never fired
    automatically. Sends the given SSLCommerz session URL via SMS (every
    order has a phone) and, if an email is on file, via mail too."""
    is_bn = _customer_lang(order) == 'bn'
    short_url = get_short_url(gateway_url)
    name = (order.shipping_name_bn if is_bn else order.shipping_name_en) \
        or order.shipping_name_bn or order.shipping_name_en or ''

    if order.shipping_phone:
        if is_bn:
            lines = [
                f"প্রিয় {name}," if name else "",
                f"অর্ডার #{order.order_number} পরিশোধ করতে:",
                short_url,
                "পূজারিঘর",
            ]
        else:
            lines = [
                f"Dear {name}," if name else "",
                f"Pay for order #{order.order_number}:",
                short_url,
                "PujariGhar",
            ]
        sms_text = "\n".join(l for l in lines if l)
        segment_size = 67 if is_bn else 153
        if len(sms_text) > segment_size * 2:
            sms_text = "\n".join([lines[1], short_url])
        send_sms(order.shipping_phone, sms_text, order=order)

    customer_email = _customer_email(order)
    if customer_email:
        if is_bn:
            title = f"অর্ডার #{order.order_number} পেমেন্ট লিংক"
            body_text = f"""
            <p>আপনার অর্ডার #{order.order_number} পরিশোধ করতে নিচের বাটনে ক্লিক করুন।</p>
            <p style='text-align:center;margin:24px 0'>
              <a href='{gateway_url}' style='display:inline-block;padding:12px 28px;background:#f59e0b;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold'>
                এখনই পরিশোধ করুন
              </a>
            </p>
            """
        else:
            title = f"Payment link for order #{order.order_number}"
            body_text = f"""
            <p>Click below to complete payment for order #{order.order_number}.</p>
            <p style='text-align:center;margin:24px 0'>
              <a href='{gateway_url}' style='display:inline-block;padding:12px 28px;background:#f59e0b;color:#fff;text-decoration:none;border-radius:8px;font-weight:bold'>
                Pay Now
              </a>
            </p>
            """
        body = _base_html(title, body_text)
        _send_async(f"[PujariGhar] Payment link — Order #{order.order_number}", body, [customer_email])


def send_manual_payment_pending(order):
    """Admin-only, fired once when a MANUAL_QR order is placed — distinct
    from send_order_created's generic "New Order" admin mail (every order
    gets that one) so admin's inbox makes clear this one specifically needs
    a receipt reviewed, not just acknowledged."""
    admins = _admin_emails()
    if not admins:
        return
    receipt_url = ''
    proof = getattr(order, 'manual_payment_proof', None)
    if proof and proof.receipt_image:
        try:
            receipt_url = f'{settings.BACKEND_URL}{proof.receipt_image.url}'
        except Exception:
            receipt_url = ''
    body = _base_html(
        f"Payment Verification Needed — Order #{order.order_number}",
        f"""
        <p>A customer paid via Manual QR and uploaded a receipt for review.</p>
        <p><strong>Order #:</strong> {order.order_number}<br>
        <strong>Customer:</strong> {_customer_display(order)}<br>
        <strong>Amount:</strong> ৳{order.grand_total}</p>
        {f"<p><a href='{receipt_url}'>View receipt</a></p>" if receipt_url else ''}
        {_order_summary_html(order, False)}
        """
    )
    _send_async(f"[PujariGhar] Payment verification needed — Order #{order.order_number}", body, admins)


def send_manual_payment_pending_customer(order):
    """Customer-facing mail for a MANUAL_QR order — distinct from
    send_order_created's generic "Order Confirmed" mail (which every order
    gets regardless of payment method): tells the customer explicitly that
    their QR receipt is pending admin review rather than implying the
    order itself is already confirmed."""
    customer_email = _customer_email(order)
    if not customer_email:
        return
    is_bn = _customer_lang(order) == 'bn'
    if is_bn:
        title = f"পেমেন্ট যাচাই হচ্ছে — Order #{order.order_number}"
        intro = "আপনার QR পেমেন্ট রিসিট পাওয়া গেছে। অ্যাডমিন যাচাই করার পর আপনার অর্ডার নিশ্চিত করা হবে।"
        outro = "যাচাই সম্পন্ন হলে আপনাকে জানানো হবে। ধন্যবাদ!"
    else:
        title = f"Payment Under Review — Order #{order.order_number}"
        intro = "We've received your QR payment receipt. Your order will be confirmed once admin reviews it."
        outro = "You'll be notified once it's verified. Thank you!"
    body = _base_html(
        title,
        f"""
        <p>{intro}</p>
        <p><strong>Order #:</strong> {order.order_number}<br>
        <strong>Amount:</strong> ৳{order.grand_total}</p>
        {_order_summary_html(order, is_bn)}
        <p style='color:#6b7280;font-size:12px;margin-top:16px'>{outro}</p>
        """
    )
    _send_async(f"[PujariGhar] Payment under review — Order #{order.order_number}", body, [customer_email])


def send_order_cancelled(order):
    customer_email = _customer_email(order)
    admins = _admin_emails()
    is_bn = _customer_lang(order) == 'bn'

    if customer_email:
        if is_bn:
            title = f"অর্ডার বাতিল হয়েছে — Order Cancelled #{order.order_number}"
            intro = "আপনার অর্ডার বাতিল করা হয়েছে।"
            outro = "কোনো সমস্যা হলে আমাদের সাথে যোগাযোগ করুন।"
        else:
            title = f"Order Cancelled #{order.order_number}"
            intro = "Your order has been cancelled."
            outro = "If you have any questions, please contact us."
        body = _base_html(
            title,
            f"""
            <p>{intro}</p>
            <p><strong>Order #:</strong> {order.order_number}</p>
            {_order_summary_html(order, is_bn)}
            <p style='color:#6b7280;font-size:12px;margin-top:16px'>{outro}</p>
            """
        )
        _send_async(f"[PujariGhar] Order #{order.order_number} Cancelled", body, [customer_email])

    if admins:
        body = _base_html(
            f"Order Cancelled #{order.order_number}",
            f"""
            <p>An order has been cancelled.</p>
            <p><strong>Order #:</strong> {order.order_number}<br>
            <strong>Customer:</strong> {_customer_display(order)}</p>
            {_order_summary_html(order, False)}
            """
        )
        _send_async(f"[PujariGhar] Order #{order.order_number} Cancelled", body, admins)
        send_telegram_message(_telegram_order_block(order, "❌❌Order Cancelled❌❌"))


def send_order_delivered(order):
    customer_email = _customer_email(order)
    admins = _admin_emails()
    is_bn = _customer_lang(order) == 'bn'

    if customer_email:
        if is_bn:
            title = f"অর্ডার ডেলিভারি হয়েছে — Order Delivered #{order.order_number}"
            intro = "আপনার অর্ডার সফলভাবে ডেলিভারি হয়েছে। ধন্যবাদ!"
            outro = "আমাদের পণ্য পেয়ে আপনি সন্তুষ্ট হলে রিভিউ দিন।"
        else:
            title = f"Order Delivered #{order.order_number}"
            intro = "Your order has been delivered successfully. Thank you!"
            outro = "We'd love to hear your feedback — please leave a review!"
        body = _base_html(
            title,
            f"""
            <p>{intro}</p>
            <p><strong>Order #:</strong> {order.order_number}</p>
            {_order_summary_html(order, is_bn)}
            {_cashback_note_html(order, is_bn)}
            {_referral_share_html(order, is_bn)}
            <p style='color:#6b7280;font-size:12px;margin-top:16px'>{outro}</p>
            """
        )
        _send_async(f"[PujariGhar] Order #{order.order_number} Delivered", body, [customer_email])

    if admins:
        body = _base_html(
            f"Order Delivered #{order.order_number}",
            f"""
            <p>An order has been delivered.</p>
            <p><strong>Order #:</strong> {order.order_number}<br>
            <strong>Customer:</strong> {_customer_display(order)}</p>
            {_order_summary_html(order, is_bn)}
            """
        )
        _send_async(f"[PujariGhar] Order #{order.order_number} Delivered", body, admins)
        send_telegram_message(_telegram_order_block(order, "✅✅Order Delivered✅✅"))


def send_order_returned(order):
    """Admin notification only (email + Telegram) — no customer email, no
    SMS, unlike send_order_cancelled/send_order_delivered."""
    admins = _admin_emails()
    if admins:
        body = _base_html(
            f"Order Returned #{order.order_number}",
            f"""
            <p>An order has been marked as returned.</p>
            <p><strong>Order #:</strong> {order.order_number}<br>
            <strong>Customer:</strong> {_customer_display(order)}</p>
            {_order_summary_html(order, False)}
            """
        )
        _send_async(f"[PujariGhar] Order #{order.order_number} Returned", body, admins)

    send_telegram_message(_telegram_order_block(order, "↩️↩️Order Returned↩️↩️"))


# ── Promotional / marketing emails ──────────────────────────────────────────────

_PROMO_PREF_FIELD = {
    'NEW_PRODUCT': 'profile__notify_new_product',
    'NEW_PACKAGE': 'profile__notify_new_package',
    'OFFER':       'profile__notify_offers',
}


def promo_recipients_by_language(email_type: str):
    """Returns {'bn': [emails], 'en': [emails]} based on each user's preferred_language."""
    qs = (
        User.objects.filter(role__code='CUSTOMER', is_active=True, profile__notify_marketing=True)
        .exclude(email='')
    )
    field = _PROMO_PREF_FIELD.get(email_type)
    if field:
        qs = qs.filter(**{field: True})
    qs = qs.values_list('email', 'preferred_language').distinct()

    grouped = {'bn': [], 'en': []}
    for email, lang in qs:
        grouped['bn' if lang == 'bn' else 'en'].append(email)
    return grouped


def promo_recipients(email_type: str):
    grouped = promo_recipients_by_language(email_type)
    return grouped['bn'] + grouped['en']


def _send_promo_batch(conn, from_email, subject, html, recipients):
    BATCH_SIZE = 40  # BCC in batches: hides recipients from each other, stays under SMTP limits
    for i in range(0, len(recipients), BATCH_SIZE):
        batch = recipients[i:i + BATCH_SIZE]
        msg = EmailMultiAlternatives(
            subject,
            _html_to_text(html),
            from_email,
            [from_email],
            bcc=batch,
            connection=conn,
        )
        msg.attach_alternative(html, 'text/html')
        msg.send()
        logger.info(f"Promo mail batch sent: subject={subject!r} batch_size={len(batch)}")


def send_promo_email(promo):
    """Sends a PromoEmail campaign in the background, one single-language email per
    recipient's preferred_language, and updates its status when done."""
    def _send():
        close_old_connections()
        try:
            grouped = promo_recipients_by_language(promo.email_type)
            total = len(grouped['bn']) + len(grouped['en'])
            logger.info(f"Promo mail queued: id={promo.id} type={promo.email_type} recipients={total}")
            if not total:
                logger.warning(f"Promo mail failed (no recipients): id={promo.id} type={promo.email_type}")
                promo.status = 'FAILED'
                promo.recipient_count = 0
                promo.save(update_fields=['status', 'recipient_count'])
                return

            conn, from_email = _get_connection()
            if not conn:
                logger.warning(f"Promo mail failed (no SMTP configured): id={promo.id}")
                promo.status = 'FAILED'
                promo.recipient_count = total
                promo.save(update_fields=['status', 'recipient_count'])
                return

            if grouped['bn']:
                html = _base_html(promo.subject_bn, f"<p>{promo.message_bn.replace(chr(10), '<br>')}</p>")
                _send_promo_batch(conn, from_email, f"[PujariGhar] {promo.subject_bn}", html, grouped['bn'])

            if grouped['en']:
                html = _base_html(promo.subject_en, f"<p>{promo.message_en.replace(chr(10), '<br>')}</p>")
                _send_promo_batch(conn, from_email, f"[PujariGhar] {promo.subject_en}", html, grouped['en'])

            promo.status = 'SENT'
            promo.recipient_count = total
            promo.sent_at = timezone.now()
            promo.save(update_fields=['status', 'recipient_count', 'sent_at'])
            logger.info(f"Promo mail sent: id={promo.id} type={promo.email_type} recipients={total}")
        except Exception as e:
            logger.error(f"Promo mail send error: id={promo.id} error={e}", exc_info=True)
            promo.status = 'FAILED'
            promo.save(update_fields=['status'])
    threading.Thread(target=_send, daemon=True).start()
