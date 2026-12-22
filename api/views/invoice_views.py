import base64
import io
import os
import logging
from decimal import ROUND_CEILING, Decimal

import qrcode
from django.http import HttpResponse
from PIL import Image as PILImage, ImageDraw
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from weasyprint import HTML as WeasyHTML
from weasyprint.fonts import FontConfiguration

from django.core.exceptions import ValidationError
from api.models import SalesOrder, SiteSetting
from api.permissions import has_permission
from api.services.order_pricing import OrderPriceBreakdown, order_price_breakdown
from api.services.order_service import order_pk_filter
from api.utils.response import ApiResponse

logger    = logging.getLogger(__name__)
_FONT_DIR = os.path.join(os.path.dirname(__file__), '..', 'fonts')
_FONT_URL = f"file://{os.path.abspath(os.path.join(_FONT_DIR, 'NotoSansBengali-Regular.ttf'))}"
_LOGO_URL = f"file://{os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'assets', 'logo.png'))}"
_BRAHMAN_LOGO_PATH = os.path.join(os.path.dirname(__file__), '..', 'assets', 'brahman.png')

SHOP_NAME_BN = 'পূজারিঘর'
SHOP_NAME_EN = 'PujariGhar'
SHOP_PHONE   = '01978604807'
SHOP_EMAIL   = 'pujarigharbd@gmail.com'
SHOP_WEB     = 'pujarighar.com'
SHOP_ADDRESS = 'Dhaka, Bangladesh'


def _qr_data_uri(url: str, center_logo: bool = False) -> str:
    qr = qrcode.QRCode(
        version=1,
        box_size=4,
        border=1,
        # A center logo covers part of the code, so this needs the highest
        # error-correction level (tolerates ~30% obstruction) to stay
        # scannable — same reasoning as the web QR cards' errorCorrectionLevel "H".
        error_correction=qrcode.constants.ERROR_CORRECT_H if center_logo else qrcode.constants.ERROR_CORRECT_M,
    )
    qr.add_data(url)
    qr.make(fit=True)
    img = qr.make_image(fill_color='black', back_color='white').convert('RGB')

    if center_logo and os.path.exists(_BRAHMAN_LOGO_PATH):
        logo = PILImage.open(_BRAHMAN_LOGO_PATH).convert('RGBA')
        # ~22% of the QR's width, matching the proportion used on the web's
        # QR promo cards — big enough to read, small enough to stay scannable.
        target = int(img.width * 0.22)
        logo.thumbnail((target, target), PILImage.LANCZOS)

        # Round white backdrop behind the logo (matches the circular badge
        # used on the web's QR cards) — a plain square left visible
        # corners poking into the QR's modules.
        pad = int(target * 0.18)
        backdrop_size = target + pad * 2
        backdrop = PILImage.new('RGBA', (backdrop_size, backdrop_size), (255, 255, 255, 255))
        backdrop.paste(logo, (pad, pad), logo)
        circle_mask = PILImage.new('L', (backdrop_size, backdrop_size), 0)
        ImageDraw.Draw(circle_mask).ellipse((0, 0, backdrop_size, backdrop_size), fill=255)
        backdrop.putalpha(circle_mask)

        pos = ((img.width - backdrop_size) // 2, (img.height - backdrop_size) // 2)
        img.paste(backdrop, pos, backdrop)

    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()


def _fmt(value) -> str:
    """Invoices never show decimal places — any fraction is rounded UP
    (never down, so a customer is never shown less than what they actually
    owe/paid) to the nearest whole taka."""
    try:
        v = Decimal(str(value)).quantize(Decimal('1'), rounding=ROUND_CEILING)
        return f'{v:,.0f}'
    except Exception:
        return '0'


def _price_rows(order: SalesOrder, t) -> tuple[list[tuple[str, str, str]], OrderPriceBreakdown]:
    """Totals rows (label, amount text, css class) for the challan — the same
    itemised breakdown the app and website show, so every printed row adds
    up exactly to the total. The grand total row is rendered by the caller."""
    b = order_price_breakdown(order)
    money = lambda n: f'৳ {n:,}'
    rows: list[tuple[str, str, str]] = []
    if b.product_discount > 0:
        rows.append((t('পণ্যের মূল্য', 'Regular price'), money(b.regular_total), ''))
        rows.append((t('পণ্যে ছাড়', 'Product discount'), '− ' + money(b.product_discount), 'disc'))
    rows.append((t('সাবটোটাল', 'Subtotal'), money(b.items_total), ''))
    if b.first_order_discount > 0:
        rows.append((t('প্রথম অর্ডার ছাড়', 'First-order discount'), '− ' + money(b.first_order_discount), 'disc'))
    if b.promo_discount > 0:
        code = f' ({b.promo_code})' if b.promo_code else ''
        rows.append((t('প্রোমো কোড', 'Promo code') + code, '− ' + money(b.promo_discount), 'disc'))
    if b.special_discount > 0:
        rows.append((t('বিশেষ ছাড়', 'Special discount'), '− ' + money(b.special_discount), 'disc'))
    if b.delivery > 0:
        rows.append((t('ডেলিভারি চার্জ', 'Delivery charge'), money(b.delivery), ''))
    if b.tax > 0:
        rows.append((t('ট্যাক্স', 'Tax'), money(b.tax), ''))
    if b.gateway_charge > 0:
        rows.append((t('পেমেন্ট গেটওয়ে চার্জ', 'Payment gateway charge'), money(b.gateway_charge), ''))
    if b.cashback_used > 0:
        rows.append((t('ক্যাশব্যাক ব্যবহৃত', 'Cashback used'), '− ' + money(b.cashback_used), 'disc'))
    if b.adjustment:
        sign = '+ ' if b.adjustment > 0 else '− '
        rows.append((t('সমন্বয়', 'Adjustment'), sign + money(abs(b.adjustment)), ''))
    return rows, b


PAGE_CSS = {
    'A4':      '@page { size: A4; margin: 0; }',
    'A5':      '@page { size: A5; margin: 0; }',
    'LETTER':  '@page { size: letter; margin: 0; }',
    'THERMAL': '@page { size: 80mm auto; margin: 0; }',
}

WIDE_BODY_PADDING = 'body { padding: 8mm 18mm 6mm; }'

THERMAL_BODY_CSS = """
    body { padding: 4mm 5mm 4mm; font-size: 8pt; }
    .hdr { flex-direction: column; align-items: center; text-align: center; gap: 2mm; }
    .hdr-left, .hdr-inv { text-align: center; }
    .hdr-inv .iw { font-size: 14pt; }
    .billing { flex-direction: column; gap: 2mm; }
    .bill-col { text-align: left !important; }
    .bill-divider { display: none; }
    .items-table { font-size: 8pt; }
    .items-table thead th { font-size: 7pt; }
    .totals-wrap { flex-direction: column; align-items: flex-start; gap: 2mm; }
    .totals-table-wrap { width: 100%; }
    .totals-qr img { width: 15mm; height: 15mm; }
    .footer { flex-direction: column; gap: 1mm; font-size: 7.5pt; }
"""


def _build_html(order: SalesOrder, lang: str, is_admin: bool = False, page_size: str = 'A5') -> str:
    isBn = lang == 'bn'

    def t(bn: str, en: str) -> str:
        return bn if isBn else en

    order_date = order.created_at.strftime('%d %b %Y')
    name       = (order.shipping_name_bn if isBn else order.shipping_name_en) or order.shipping_name_en or order.shipping_name_bn or ''
    addr       = (order.shipping_address_bn if isBn else order.shipping_address_en) or order.shipping_address_en or order.shipping_address_bn or ''
    location_parts = [p for p in [order.shipping_district, order.shipping_thana, order.shipping_post_code] if p]
    location   = ', '.join(location_parts)

    show_cashback      = not order.is_guest and (is_admin or order.status == 'DELIVERED')

    # Once paid, "Cash on Delivery" would contradict the Status stamp right next
    # to it (payment already collected, e.g. via mark-cod-paid before packing) —
    # show "Paid" there too, same word as the status stamp, instead of a method
    # label that implies payment is still pending.
    if order.payment_status == 'PAID':
        payment_label = t('পেইড', 'Paid')
    else:
        payment_label = t('ক্যাশ অন ডেলিভারি', 'Cash on Delivery') if order.payment_method == 'COD' else t('অনলাইন', 'Online')
    if order.payment_status == 'PAID':
        paid_stamp = f'<span class="stamp-paid">{t("পেইড","PAID")}</span>'
    elif order.payment_status == 'PARTIAL':
        paid_stamp = f'<span class="stamp-unpaid">{t("আংশিক পরিশোধিত","PARTLY PAID")}</span>'
    else:
        paid_stamp = f'<span class="stamp-unpaid">{t("অপরিশোধিত","UNPAID")}</span>'

    # ── Item rows ─────────────────────────────────────────────────────────────
    rows_html = ''
    for i, item in enumerate(order.items.all(), 1):
        item_name  = (item.product_name_bn if isBn else item.product_name_en) or item.product_name_bn
        qty        = int(float(item.quantity))
        unit_price = Decimal(str(item.unit_price))
        line_total = Decimal(str(item.line_total))
        orig_unit  = Decimal(str(item.original_unit_price)) if item.original_unit_price else unit_price
        is_pkg     = item.product.is_package

        pkg_badge = f'<span class="pkg-badge">{t("প্যাকেজ","PKG")}</span> ' if is_pkg else ''

        if orig_unit > unit_price:
            unit_cell = f'<s class="old-p">{_fmt(orig_unit)}</s> {_fmt(unit_price)}'
        else:
            unit_cell = _fmt(unit_price)
        amount_cell = _fmt(line_total)

        row_class = 'row-alt' if i % 2 == 0 else ''
        rows_html += f"""
        <tr class="{row_class}">
            <td class="tc sl">{i}</td>
            <td>{pkg_badge}{item_name}</td>
            <td class="tc">{qty}</td>
            <td class="tr">{unit_cell}</td>
            <td class="tr">{amount_cell}</td>
        </tr>"""

        if is_pkg:
            for pi in item.product.package_items.all():
                comp      = pi.component
                comp_name = (comp.name_bn if isBn else comp.name_en) or comp.name_bn
                comp_qty  = int(float(pi.quantity)) * qty
                rows_html += f"""
        <tr class="row-sub">
            <td></td>
            <td class="sub-item">↳ {comp_name}</td>
            <td class="tc sub-item">{comp_qty}</td>
            <td></td><td></td>
        </tr>"""

    # ── Totals rows ───────────────────────────────────────────────────────────
    price_rows, breakdown = _price_rows(order, t)
    totals_html = "".join(
        f"""
        <tr class="tot-row{' disc-row' if css == 'disc' else ''}">
            <td class="tot-label">{label}</td>
            <td class="tot-val">{amount}</td>
        </tr>"""
        for label, amount, css in price_rows
    )

    totals_html += f"""
        <tr class="grand-row">
            <td class="tot-label"><b>{t('সর্বমোট', 'Total Payable')}</b></td>
            <td class="tot-val grand-val">৳ {_fmt(order.grand_total)}</td>
        </tr>"""
    # Part paid in advance — show what's in and what the courier collects.
    if order.payment_status == 'PARTIAL':
        totals_html += f"""
        <tr>
            <td class="tot-label">{t('অগ্রিম পরিশোধিত', 'Paid in advance')}</td>
            <td class="tot-val">− ৳ {_fmt(order.amount_paid)}</td>
        </tr>
        <tr class="grand-row">
            <td class="tot-label"><b>{t('বাকি (ডেলিভারিতে দিন)', 'Due on delivery')}</b></td>
            <td class="tot-val grand-val">৳ {_fmt(order.amount_due)}</td>
        </tr>"""

    # ── Below-totals messages ─────────────────────────────────────────────────
    msg_parts = []
    if breakdown.total_savings > 0:
        savings = f'{breakdown.total_savings:,}'
        msg_parts.append(f'<div class="msg-savings">✓ {t(f"আপনি মোট ৳{savings} সাশ্রয় করেছেন এই অর্ডারে।", f"You saved ৳{savings} on this order.")}</div>')

    cb = Decimal(str(getattr(order, 'cashback_amount', 0) or 0))
    if cb > 0 and show_cashback:
        msg_parts.append(f'<div class="msg-cashback">★ {t(f"এই অর্ডারে ৳{_fmt(cb)} ক্যাশব্যাক অর্জিত — পরবর্তী অর্ডারে প্রযোজ্য।", f"৳{_fmt(cb)} cashback earned on this order — redeemable on next purchase.")}</div>')

    messages_html = ''
    if msg_parts:
        messages_html = '<div class="msg-block">' + ''.join(msg_parts) + '</div>'

    notes_html = ''
    note_text = (order.notes_bn if isBn else order.notes_en) or ''
    if note_text.strip():
        notes_html = f'<div class="note-block"><b>{t("নোট:","Note:")}</b> {note_text}</div>'

    qr_uri = _qr_data_uri(
        'https://play.google.com/store/apps/details?id=com.pujarighar.pujarighar_app',
        center_logo=True,
    )

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<style>
  @font-face {{
    font-family: 'NotoSansBengali';
    src: url('{_FONT_URL}') format('truetype');
  }}
  {PAGE_CSS.get(page_size, PAGE_CSS['A5'])}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: 'NotoSansBengali', Arial, sans-serif;
    font-size: 9.5pt;
    color: #1c1c1c;
    background: #fff;
    padding: 5mm 8mm 4mm;
  }}
  {THERMAL_BODY_CSS if page_size == 'THERMAL' else WIDE_BODY_PADDING if page_size in ('A4', 'LETTER') else ''}

  /* ── Top header ── */
  .hdr {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    padding-bottom: 2mm;
    border-bottom: 0.3mm dotted #aaa;
    margin-bottom: 2mm;
  }}
  .hdr-left {{ display: flex; align-items: center; }}
  .hdr-shop img  {{ height: 11mm; width: auto; object-fit: contain; display: block; }}
  .hdr-inv       {{ text-align: right; }}
  .hdr-inv .iw   {{ font-size: 20pt; font-weight: bold; letter-spacing: 1mm; color: #1c1c1c; line-height: 1; }}
  .hdr-inv .in   {{ font-size: 8.5pt; color: #888; margin-top: 1mm; }}

  /* ── Meta strip ── */
  .meta-strip {{
    display: flex;
    justify-content: space-between;
    margin-bottom: 2mm;
    align-items: baseline;
  }}
  .meta-cell {{ white-space: nowrap; }}
  .meta-cell .mc-lbl {{ font-size: 8.5pt; color: #999; }}
  .meta-cell .mc-val {{ font-size: 8.5pt; color: #1c1c1c; font-weight: 600; }}
  .stamp-paid   {{ font-size: 7.5pt; font-weight: bold; color: #166534; }}
  .stamp-unpaid {{ font-size: 7.5pt; font-weight: bold; color: #92400e; }}

  /* ── Billing ── */
  .billing {{
    display: flex;
    gap: 5mm;
    margin-bottom: 2mm;
    border-top: 0.25mm dotted #aaa;
    border-bottom: 0.25mm dotted #aaa;
    padding: 1.5mm 0;
  }}
  .bill-col {{ flex: 1; }}
  .bill-col .bc-lbl  {{ font-size: 7pt; text-transform: uppercase; letter-spacing: 0.4mm; color: #999; font-weight: bold; margin-bottom: 1mm; }}
  .bill-col .bc-name {{ font-size: 10pt; font-weight: bold; color: #1c1c1c; margin-bottom: 0.5mm; }}
  .bill-col .bc-info {{ font-size: 8.5pt; color: #555; line-height: 1.5; }}
  .bill-divider {{ width: 0.25mm; background: #ddd; }}

  /* ── Items table ── */
  .items-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 7pt;
  }}
  .items-table thead tr {{
    border-top: 0.3mm dotted #aaa;
    border-bottom: 0.3mm dotted #aaa;
  }}
  .items-table thead th {{
    padding: 1mm 1.5mm;
    font-size: 6.5pt;
    font-weight: bold;
    text-transform: uppercase;
    letter-spacing: 0.2mm;
    color: #333;
  }}
  .items-table tbody td {{
    padding: 0.8mm 1.5mm;
    border-bottom: 0.2mm dotted #eee;
    vertical-align: top;
  }}
  .row-alt td {{ background: none; }}
  .row-sub td {{ border-bottom: none; }}
  .sub-item  {{ font-size: 6.5pt; color: #aaa; padding-top: 0.1mm !important; padding-bottom: 0.1mm !important; }}
  .sl        {{ font-size: 6.5pt; color: #bbb; }}
  .tc {{ text-align: center; }}
  .tr {{ text-align: right; }}
  .pkg-badge {{
    font-size: 6.5pt; font-weight: bold;
    border: 0.2mm dotted #bbb; color: #777;
    padding: 0.2mm 1.2mm; border-radius: 0.6mm;
  }}
  .old-p {{ color: #bbb; text-decoration: line-through; font-size: 6pt; }}

  /* ── Totals ── */
  .totals-wrap {{
    display: flex;
    justify-content: space-between;
    align-items: center;
    border-top: 0.3mm dotted #aaa;
    padding-top: 2mm;
    margin-top: 0.5mm;
  }}
  .totals-qr img {{ width: 19mm; height: 19mm; display: block; }}
  .totals-qr p   {{ font-size: 7pt; color: #aaa; text-align: center; margin-top: 1mm; }}
  .totals-table-wrap {{ width: 72mm; }}
  .totals-table {{
    width: 100%;
    border-collapse: collapse;
    font-size: 7pt;
  }}
  .tot-row td {{ padding: 1.2mm 3mm; border-bottom: 0.2mm dotted #ddd; }}
  .tot-label {{ color: #555; text-align: right; }}
  .tot-val   {{ text-align: right; color: #222; white-space: nowrap; padding-left: 6mm; }}
  .disc-row td {{ color: #166534; font-weight: 600; }}
  .grand-row td {{
    border-top: 0.3mm dotted #aaa;
    border-bottom: none;
    padding: 2mm 3mm;
  }}
  .grand-val {{ font-weight: bold; font-size: 8pt; color: #1c1c1c; }}

  /* ── Messages ── */
  .msg-block {{
    margin-top: 2.5mm;
    text-align: center;
    border-top: 0.25mm dotted #ccc;
    padding-top: 2.5mm;
  }}
  .msg-savings  {{ font-size: 8.5pt; color: #166534; font-weight: 600; margin: 1mm 0; }}
  .msg-cashback {{ font-size: 8.5pt; color: #92400e; margin: 1mm 0; }}

  /* ── Notes ── */
  .note-block {{
    margin-top: 2.5mm;
    font-size: 8.5pt;
    color: #555;
    border-top: 0.25mm dotted #ccc;
    padding-top: 2.5mm;
  }}

  /* ── Footer ── */
  .footer {{
    margin-top: 0;
    padding-top: 0;
    display: flex;
    justify-content: space-between;
    align-items: flex-end;
    font-size: 8pt;
    color: #aaa;
  }}
  .footer .terms {{ line-height: 1.5; }}
  .footer .thank {{ font-size: 8.5pt; color: #888; font-style: italic; }}
</style>
</head>
<body>

<!-- Header -->
<div class="hdr">
  <div class="hdr-left">
    <div class="hdr-shop">
      <img src="{_LOGO_URL}" alt="{SHOP_NAME_EN}">
    </div>
  </div>
  <div class="hdr-inv">
    <div class="iw">{t('চালান', 'INVOICE')}</div>
    <div class="in"># {order.order_number}</div>
  </div>
</div>

<!-- Meta strip: date · payment · status -->
<div class="meta-strip">
  <span class="meta-cell"><span class="mc-lbl">{t('তারিখ:', 'Date:')} </span><span class="mc-val">{order_date}</span></span>
  <span class="meta-cell"><span class="mc-lbl">{t('পেমেন্ট:', 'Payment:')} </span><span class="mc-val">{payment_label}</span></span>
  <span class="meta-cell"><span class="mc-lbl">{t('স্ট্যাটাস:', 'Status:')} </span>{paid_stamp}</span>
</div>

<!-- Billing: From (left) | To (right) -->
<div class="billing">
  <div class="bill-col" style="text-align:left;">
    <div class="bc-lbl">{t('প্রেরক', 'From')}</div>
    <div class="bc-name">{SHOP_NAME_BN} <span style="font-size:9pt;font-weight:normal;color:#777;">/ {SHOP_NAME_EN}</span></div>
    <div class="bc-info">{SHOP_WEB} &nbsp;·&nbsp; {SHOP_EMAIL}</div>
    <div class="bc-info">{SHOP_ADDRESS}</div>
  </div>
  <div class="bill-divider"></div>
  <div class="bill-col" style="text-align:right;">
    <div class="bc-lbl">{t('গ্রাহক', 'Bill To')}</div>
    <div class="bc-name">{name}</div>
    <div class="bc-info">{order.shipping_phone}</div>
    {f'<div class="bc-info">{addr}</div>' if addr else ''}
    {f'<div class="bc-info">{location}</div>' if location else ''}
  </div>
</div>

<!-- Items -->
<table class="items-table">
  <thead>
    <tr>
      <th class="tc" style="width:8mm">#</th>
      <th style="text-align:left;">{t('পণ্য', 'Description')}</th>
      <th class="tc" style="width:14mm">{t('পরিমাণ', 'Qty')}</th>
      <th class="tr" style="width:28mm">{t('একক মূল্য', 'Unit Price')}</th>
      <th class="tr" style="width:28mm">{t('মোট', 'Amount')}</th>
    </tr>
  </thead>
  <tbody>
    {rows_html}
  </tbody>
</table>

<!-- Totals -->
<div class="totals-wrap">
  <div class="totals-qr">
    <img src="{qr_uri}" alt="QR">
    <p>{t('অ্যাপ ডাউনলোড', 'Download App')}</p>
  </div>
  <div class="totals-table-wrap">
    <table class="totals-table">
      <tbody>
        {totals_html}
      </tbody>
    </table>
  </div>
</div>

{messages_html}
{notes_html}

<!-- Footer -->
<div class="footer">
</div>

</body>
</html>"""


def _thermal_page_height(order: SalesOrder) -> str:
    mm = 85  # base: header + meta + separators + totals + footer
    for item in order.items.all():
        mm += 10  # item name line + qty×price line
        if item.product.is_package:
            mm += item.product.package_items.count() * 5
    # Base assumes ~3 totals rows; the itemised breakdown can print more.
    rows, _ = _price_rows(order, lambda bn, en: en)
    mm += 4 * max(0, len(rows) - 3)
    return f'{mm + 10}mm'  # +10mm buffer


def _build_thermal_html(order: SalesOrder, lang: str, is_admin: bool = False) -> str:  # noqa: ARG001
    isBn = lang == 'bn'
    page_height = _thermal_page_height(order)
    def t(bn, en): return bn if isBn else en

    order_date = order.created_at.strftime('%b %d, %Y  %I:%M %p')
    name = (order.shipping_name_bn if isBn else order.shipping_name_en) or order.shipping_name_en or order.shipping_name_bn or ''

    items_html = ''
    for i, item in enumerate(order.items.all(), 1):
        item_name  = (item.product_name_bn if isBn else item.product_name_en) or item.product_name_bn
        qty        = int(float(item.quantity))
        unit_price = Decimal(str(item.unit_price))
        line_total = Decimal(str(item.line_total))
        orig_unit  = Decimal(str(item.original_unit_price)) if item.original_unit_price else unit_price
        is_pkg     = item.product.is_package

        unit_display = f'<s style="color:#bbb;font-size:6.5pt;">{_fmt(orig_unit)}</s> {_fmt(unit_price)}' if orig_unit > unit_price else _fmt(unit_price)

        items_html += f"""
<div class="item">
  <div class="item-name">{i}. {item_name}</div>
  <div class="item-row"><span>{qty} &times; ৳ {unit_display}</span><span>৳ {_fmt(line_total)}</span></div>
</div>"""

        if is_pkg:
            for pi in item.product.package_items.all():
                comp      = pi.component
                comp_name = (comp.name_bn if isBn else comp.name_en) or comp.name_bn
                comp_qty  = int(float(pi.quantity)) * qty
                items_html += f'<div class="sub-item">↳ {comp_name} &times; {comp_qty}</div>'

    if order.payment_status == 'PAID':
        payment_label = t('পেইড', 'Paid')
    else:
        payment_label = t('ক্যাশ অন ডেলিভারি', 'Cash on Delivery') if order.payment_method == 'COD' else t('অনলাইন', 'Online')

    price_rows, breakdown = _price_rows(order, t)
    totals_html = ''.join(
        f'<div class="tot-row{" disc" if css == "disc" else ""}"><span>{label}</span><span>{amount}</span></div>'
        for label, amount, css in price_rows
    )

    paid_html = ''
    if order.payment_status == 'PAID':
        paid_html = f'<div class="tot-row"><span>{t("পেইড","Paid")}</span><span>৳ {_fmt(order.grand_total)}</span></div>'
    elif order.payment_status == 'PARTIAL':
        paid_html = (f'<div class="tot-row"><span>{t("অগ্রিম পরিশোধিত","Paid in advance")}</span><span>৳ {_fmt(order.amount_paid)}</span></div>'
                     f'<div class="tot-row grand"><span>{t("বাকি","Due")}</span><span>৳ {_fmt(order.amount_due)}</span></div>')

    msg_parts = []
    if breakdown.total_savings > 0:
        savings = f'{breakdown.total_savings:,}'
        msg_parts.append(f'<div class="msg-savings">✓ {t(f"আপনি মোট ৳{savings} সাশ্রয় করেছেন এই অর্ডারে।", f"You saved ৳{savings} on this order.")}</div>')

    cb = Decimal(str(getattr(order, 'cashback_amount', 0) or 0))
    if cb > 0 and not order.is_guest:
        msg_parts.append(f'<div class="msg-cashback">★ {t(f"এই অর্ডারে ৳{_fmt(cb)} ক্যাশব্যাক অর্জিত।", f"৳{_fmt(cb)} cashback earned on this order.")}</div>')

    messages_html = '<hr class="sep">' + ''.join(msg_parts) if msg_parts else ''

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<style>
  @font-face {{
    font-family: 'NotoSansBengali';
    src: url('{_FONT_URL}') format('truetype');
  }}
  @page {{ size: 80mm {page_height}; margin: 0; }}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: 'NotoSansBengali', 'Courier New', monospace;
    font-size: 8pt;
    color: #000;
    background: #fff;
    padding: 4mm 5mm 6mm;
    width: 80mm;
  }}
  .center  {{ text-align: center; }}
  .shop-name {{ font-weight: bold; font-size: 10pt; margin-bottom: 0.5mm; }}
  .shop-info {{ font-size: 7.5pt; color: #444; line-height: 1.6; }}
  .sep {{ border: none; border-top: 1px dashed #000; margin: 2.5mm 0; }}
  .meta-row {{ display: flex; justify-content: space-between; font-size: 7.5pt; margin: 1mm 0; }}
  .meta-label {{ color: #555; }}
  .meta-val   {{ color: #000; text-align: right; }}
  .item {{ margin: 1.5mm 0; }}
  .item-name {{ font-weight: normal; font-size: 8pt; }}
  .item-row  {{ display: flex; justify-content: space-between; font-size: 7.5pt; color: #333; margin-top: 0.3mm; }}
  .sub-item  {{ font-size: 6.5pt; color: #999; padding-left: 3mm; margin-top: 0.3mm; }}
  .tot-row   {{ display: flex; justify-content: space-between; font-size: 7.5pt; margin: 0.8mm 0; }}
  .disc      {{ color: #166534; font-weight: 600; }}
  .grand     {{ font-weight: bold; font-size: 10pt; margin: 1.5mm 0 0.5mm; }}
  .thank        {{ font-size: 7.5pt; font-style: italic; color: #555; }}
  .msg-savings  {{ font-size: 7.5pt; color: #166534; font-weight: 600; margin: 0.8mm 0; text-align: center; }}
  .msg-cashback {{ font-size: 7.5pt; color: #92400e; margin: 0.8mm 0; text-align: center; }}
</style>
</head>
<body>

<div class="center">
  <div class="shop-name">{SHOP_NAME_EN}</div>
  <div class="shop-info">{SHOP_ADDRESS}<br>{SHOP_EMAIL}</div>
</div>

<hr class="sep">

<div class="meta-row"><span class="meta-label">{t("চালান","Invoice")}</span><span class="meta-val">{order.order_number}</span></div>
<div class="meta-row"><span class="meta-label">{t("তারিখ","Date")}</span><span class="meta-val">{order_date}</span></div>
<div class="meta-row"><span class="meta-label">{t("গ্রাহক","Customer")}</span><span class="meta-val">{name}</span></div>
<div class="meta-row"><span class="meta-label">{t("পেমেন্ট","Payment")}</span><span class="meta-val">{payment_label}</span></div>

<hr class="sep">

{items_html}

<hr class="sep">

{totals_html}
<div class="tot-row grand"><span>{t("সর্বমোট","Total")}</span><span>৳ {_fmt(order.grand_total)}</span></div>
{paid_html}

{messages_html}

</body>
</html>"""


def _build_draft_bill_html(data: dict, lang: str, page_size: str = 'A5') -> str:
    """A draft/quote bill for whatever's currently in a POS cart — no
    SalesOrder exists yet at this point, so this is a deliberately simpler,
    standalone sibling of _build_html (no cashback/QR/package-sub-items,
    none of which apply before an order is actually placed), reusing the
    same fonts/page-size CSS so it reads as the same document family."""
    isBn = lang == 'bn'

    def t(bn: str, en: str) -> str:
        return bn if isBn else en

    from datetime import datetime
    bill_date = datetime.now().strftime('%d %b %Y, %I:%M %p')

    customer_name    = data.get('customer_name') or ''
    customer_phone   = data.get('customer_phone') or ''
    customer_address = data.get('customer_address') or ''

    rows_html = ''
    product_discount = Decimal('0')
    for i, item in enumerate(data.get('items', []), 1):
        name = str(item.get('name') or '')
        variant_label = str(item.get('variant_label') or '')
        qty = item.get('qty', 0)
        unit_price = Decimal(str(item.get('unit_price', 0)))
        line_total = Decimal(str(item.get('line_total', 0)))
        # original_unit_price is the item's pre-offer/discount base price
        # (product.unit_price, or a variant's own price_override) — sent
        # separately from unit_price (the already-discounted effective_price
        # actually charged) so an active product/variant discount shows up
        # here the same way it does on the real post-order invoice, instead
        # of silently vanishing into a lower per-unit price with no
        # indication a discount was ever applied.
        orig_raw = item.get('original_unit_price')
        orig_unit = Decimal(str(orig_raw)) if orig_raw is not None else unit_price
        if orig_unit > unit_price:
            product_discount += (orig_unit - unit_price) * Decimal(str(qty))
            unit_cell = f'<s style="color:#bbb;">{_fmt(orig_unit)}</s> {_fmt(unit_price)}'
        else:
            unit_cell = _fmt(unit_price)
        variant_html = f'<div class="sub-item">{variant_label}</div>' if variant_label else ''
        row_class = 'row-alt' if i % 2 == 0 else ''
        rows_html += f"""
        <tr class="{row_class}">
            <td class="tc sl">{i}</td>
            <td>{name}{variant_html}</td>
            <td class="tc">{qty}</td>
            <td class="tr">{unit_cell}</td>
            <td class="tr">{_fmt(line_total)}</td>
        </tr>"""

    subtotal        = Decimal(str(data.get('subtotal', 0)))
    manual_discount = Decimal(str(data.get('discount_amount', 0)))
    discount_amount = product_discount + manual_discount
    delivery_charge = Decimal(str(data.get('delivery_charge', 0)))
    grand_total     = Decimal(str(data.get('grand_total', 0)))

    totals_html = ''
    if discount_amount > 0:
        totals_html += f"""
        <tr class="tot-row">
            <td class="tot-label">{t('পণ্য মূল্য', 'Product Total')}</td>
            <td class="tot-val">৳ {_fmt(subtotal + product_discount)}</td>
        </tr>
        <tr class="tot-row disc-row">
            <td class="tot-label">{t('ছাড়', 'Discount')}</td>
            <td class="tot-val">− ৳ {_fmt(discount_amount)}</td>
        </tr>"""
    totals_html += f"""
        <tr class="tot-row">
            <td class="tot-label">{t('সাবটোটাল', 'Subtotal')}</td>
            <td class="tot-val">৳ {_fmt(subtotal - manual_discount)}</td>
        </tr>"""
    if delivery_charge > 0:
        totals_html += f"""
        <tr class="tot-row">
            <td class="tot-label">{t('ডেলিভারি চার্জ', 'Delivery Charge')}</td>
            <td class="tot-val">৳ {_fmt(delivery_charge)}</td>
        </tr>"""
    totals_html += f"""
        <tr class="grand-row">
            <td class="tot-label"><b>{t('সর্বমোট', 'Grand Total')}</b></td>
            <td class="tot-val grand-val">৳ {_fmt(grand_total)}</td>
        </tr>"""

    billing_html = ''
    if customer_name or customer_phone or customer_address:
        info_lines = ''
        if customer_phone:
            info_lines += f'{customer_phone}<br>'
        if customer_address:
            info_lines += customer_address
        billing_html = f"""
    <div class="billing">
      <div class="bill-col">
        <div class="bc-lbl">{t('গ্রাহক', 'Customer')}</div>
        <div class="bc-name">{customer_name or t('—','—')}</div>
        <div class="bc-info">{info_lines}</div>
      </div>
    </div>"""

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<style>
  @font-face {{
    font-family: 'NotoSansBengali';
    src: url('{_FONT_URL}') format('truetype');
  }}
  {PAGE_CSS.get(page_size, PAGE_CSS['A5'])}
  * {{ margin: 0; padding: 0; box-sizing: border-box; }}
  body {{
    font-family: 'NotoSansBengali', Arial, sans-serif;
    font-size: 9.5pt;
    color: #1c1c1c;
    background: #fff;
    padding: 5mm 8mm 4mm;
  }}
  {THERMAL_BODY_CSS if page_size == 'THERMAL' else WIDE_BODY_PADDING if page_size in ('A4', 'LETTER') else ''}
  .hdr {{ display: flex; justify-content: space-between; align-items: center; padding-bottom: 2mm; border-bottom: 0.3mm dotted #aaa; margin-bottom: 2mm; }}
  .hdr-shop img {{ height: 11mm; width: auto; object-fit: contain; display: block; }}
  .hdr-inv {{ text-align: right; }}
  .hdr-inv .iw {{ font-size: 16pt; font-weight: bold; letter-spacing: 0.5mm; color: #1c1c1c; line-height: 1; }}
  .hdr-inv .in {{ font-size: 8.5pt; color: #888; margin-top: 1mm; }}
  .billing {{ display: flex; gap: 5mm; margin-bottom: 2mm; border-top: 0.25mm dotted #aaa; border-bottom: 0.25mm dotted #aaa; padding: 1.5mm 0; }}
  .bill-col {{ flex: 1; }}
  .bill-col .bc-lbl {{ font-size: 7pt; text-transform: uppercase; letter-spacing: 0.4mm; color: #999; font-weight: bold; margin-bottom: 1mm; }}
  .bill-col .bc-name {{ font-size: 10pt; font-weight: bold; color: #1c1c1c; margin-bottom: 0.5mm; }}
  .bill-col .bc-info {{ font-size: 8.5pt; color: #555; line-height: 1.5; }}
  .items-table {{ width: 100%; border-collapse: collapse; font-size: 8pt; margin-top: 2mm; }}
  .items-table thead tr {{ border-top: 0.3mm dotted #aaa; border-bottom: 0.3mm dotted #aaa; }}
  .items-table thead th {{ padding: 1mm 1.5mm; font-size: 7pt; font-weight: bold; text-transform: uppercase; letter-spacing: 0.2mm; color: #333; }}
  .items-table tbody td {{ padding: 1mm 1.5mm; border-bottom: 0.2mm dotted #eee; vertical-align: top; }}
  .sub-item {{ font-size: 7pt; color: #aaa; }}
  .sl {{ font-size: 7pt; color: #bbb; }}
  .tc {{ text-align: center; }}
  .tr {{ text-align: right; }}
  .totals-wrap {{ display: flex; justify-content: flex-end; margin-top: 3mm; }}
  .totals-table-wrap {{ width: 60mm; }}
  .totals-table {{ width: 100%; border-collapse: collapse; font-size: 8.5pt; }}
  .tot-label {{ color: #666; padding: 0.8mm 0; }}
  .tot-val {{ text-align: right; padding: 0.8mm 0; }}
  .disc-row .tot-val {{ color: #b91c1c; }}
  .grand-row {{ border-top: 0.4mm solid #1c1c1c; }}
  .grand-row .tot-label, .grand-val {{ font-size: 11pt; font-weight: bold; padding-top: 1.5mm; }}
  .draft-note {{ text-align: center; font-size: 7.5pt; color: #999; margin-top: 6mm; }}
</style>
</head>
<body>
  <div class="hdr">
    <div class="hdr-shop"><img src="{_LOGO_URL}" alt="{SHOP_NAME_EN}"></div>
    <div class="hdr-inv">
      <div class="iw">{t('খসড়া বিল', 'DRAFT BILL')}</div>
      <div class="in">{bill_date}</div>
    </div>
  </div>

  {billing_html}

  <table class="items-table">
    <thead>
      <tr>
        <th class="tc">#</th>
        <th>{t('পণ্য', 'Item')}</th>
        <th class="tc">{t('পরিমাণ', 'Qty')}</th>
        <th class="tr">{t('দাম', 'Price')}</th>
        <th class="tr">{t('মোট', 'Total')}</th>
      </tr>
    </thead>
    <tbody>
      {rows_html}
    </tbody>
  </table>

  <div class="totals-wrap">
    <div class="totals-table-wrap">
      <table class="totals-table">
        {totals_html}
      </table>
    </div>
  </div>

  <div class="draft-note">
    {t('এটি একটি খসড়া বিল — এখনো অর্ডার তৈরি হয়নি। এটি কোনো সরকারি/অফিসিয়াল রসিদ নয়।',
       'This is a draft bill — no order has been placed yet. Not an official receipt.')}
  </div>
</body>
</html>"""


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('pos', 'create')])
def generate_pos_draft_bill(request):
    """PDF for whatever's currently in the POS cart, BEFORE the order is
    actually placed — no SalesOrder exists yet, so this takes the cart/
    customer snapshot straight from the request body instead of looking
    one up by id (see download_invoice, the equivalent for a real,
    already-placed order)."""
    lang = request.query_params.get('lang', 'bn')
    disposition = request.query_params.get('disposition', 'inline')

    allowed_sizes = {'A4', 'A5', 'LETTER', 'THERMAL'}
    param_size = request.query_params.get('page_size', '').upper()
    page_size = param_size if param_size in allowed_sizes else 'A5'

    try:
        html_str = _build_draft_bill_html(request.data, lang, page_size=page_size)
        font_config = FontConfiguration()
        pdf = WeasyHTML(string=html_str).write_pdf(font_config=font_config)
    except Exception as e:
        logger.error(f'POS draft bill PDF generation failed: {e}', exc_info=True)
        return ApiResponse(message='PDF generation failed', errors=str(e), status_code=500)

    response = HttpResponse(pdf, content_type='application/pdf')
    response['Content-Disposition'] = f'{disposition}; filename="draft-bill.pdf"'
    return response


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def download_invoice(request, pk):
    try:
        order = SalesOrder.objects.prefetch_related(
            'items__product__package_items__component',
        ).get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)

    role     = request.user.role.code
    is_admin = role not in ('CUSTOMER',)

    # Customers can only download their own orders
    if role == 'CUSTOMER' and order.customer != request.user:
        return ApiResponse(message='Permission denied', errors='Forbidden', status_code=403)

    lang        = request.query_params.get('lang', 'en')
    disposition = request.query_params.get('disposition', 'inline')

    allowed_sizes = {'A4', 'A5', 'LETTER', 'THERMAL'}
    param_size    = request.query_params.get('page_size', '').upper()
    page_size     = param_size if param_size in allowed_sizes else SiteSetting.get().invoice_page_size

    try:
        if page_size == 'THERMAL':
            html_str = _build_thermal_html(order, lang, is_admin=is_admin)
        else:
            html_str = _build_html(order, lang, is_admin=is_admin, page_size=page_size)
        font_config = FontConfiguration()
        pdf         = WeasyHTML(string=html_str).write_pdf(font_config=font_config)
    except Exception as e:
        logger.error(f'Invoice PDF generation failed: {e}', exc_info=True)
        return ApiResponse(message='PDF generation failed', errors=str(e), status_code=500)

    response = HttpResponse(pdf, content_type='application/pdf')
    filename = f'invoice-{order.order_number}.pdf'
    response['Content-Disposition'] = f'{disposition}; filename="{filename}"'
    return response
