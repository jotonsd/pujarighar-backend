import logging

from django.core.cache import cache
from google import genai
from google.genai import types

from api.models import SiteSetting

logger = logging.getLogger(__name__)

# Keyed by period + locale — an admin flipping between the date-range
# presets or refreshing the dashboard shouldn't re-spend a Gemini call for
# the exact same window; the underlying figures only change as new orders/
# journal lines land, so a short TTL is enough to stay fresh without
# re-summarizing on every page view.
_CACHE_TTL = 600


def is_configured() -> bool:
    return bool(SiteSetting.get().gemini_api_key)


_BN_DIGITS = str.maketrans('0123456789', '০১২৩৪৫৬৭৮৯')


def _format_money(value, is_bn: bool = False) -> str:
    # Converting Western->Bengali digits HERE (not leaving it to the model)
    # matters: asked to reply in Bengali, Gemini has to transliterate every
    # number in this prompt itself, and was observed doing that wrong on
    # real dashboard data — e.g. "৳61,180" came back as "৳1,180" in the
    # generated summary, silently dropping the leading digits. Handing it
    # an already-Bengali-digit string removes that entire failure mode:
    # there's nothing left to transliterate, only to copy verbatim (which
    # the prompt already tells it to do).
    try:
        formatted = f"{float(value):,.0f}"
    except (TypeError, ValueError):
        formatted = str(value)
    return formatted.translate(_BN_DIGITS) if is_bn else formatted


def _build_prompt(data: dict, locale: str) -> str:
    is_bn = locale == 'bn'

    def money(value) -> str:
        return _format_money(value, is_bn)

    def num(value) -> str:
        return str(value).translate(_BN_DIGITS) if is_bn else str(value)

    top_products = ', '.join(
        f"{(p['name_bn'] if is_bn else p['name_en'])} (৳{money(p['revenue'])})"
        for p in data.get('top_products', [])[:5]
    ) or ('নেই' if is_bn else 'none')

    status_lines = '\n'.join(
        f"- {s['status']}: {num(s['count'])}" for s in data.get('status_breakdown', []) if s['count'] > 0
    )

    lang_instruction = (
        'Reply ONLY in natural, conversational Bengali (বাংলা), written for a Bangladeshi small-business '
        'owner — not literal/robotic translation. Every number below is already written in Bengali digits '
        '(০-৯) — copy each one character-for-character exactly as given, never re-type or convert it '
        'yourself, and never drop or shorten any digits.'
        if is_bn else
        'Reply ONLY in natural English.'
    )

    return f"""You are a business analyst assistant for PujariGhar, a Bangladeshi religious/puja goods
e-commerce store. Summarize this admin dashboard snapshot into a short, plain-language briefing
(4-6 sentences, no headings, no markdown/bullets, just flowing text) that a busy shop owner can read
in 10 seconds. Call out what matters most: revenue/profit trend, BOTH this week's and this period's
order count and amount (two separate figures — never merge or drop one), anything that needs
attention (low stock, out of stock, pending orders, cash position, outstanding dues), and the
best-selling product if notable. Be specific with numbers (already formatted, use as-is). Do not
invent any numbers not given below.

IMPORTANT: "This week's recognized revenue" and "this period's order sales total" are DIFFERENT
kinds of figures, computed differently, and the period can fully contain the week yet still show a
SMALLER number — this is normal, not an error. Recognized revenue only counts money actually booked
(e.g. a Cash-on-Delivery order isn't counted here until it's marked paid), while the order sales
total counts every order's full value as soon as it's placed, paid or not. NEVER say one of these
numbers "should" be bigger than the other, never imply they're nested/comparable, and never describe
the smaller one as a problem just because it's smaller — mention them as two separate, differently-
defined figures. {lang_instruction}

Period revenue: ৳{money(data.get('this_month_revenue', '0'))}
Period expense: ৳{money(data.get('this_month_expense', '0'))}
Period profit: ৳{money(data.get('this_month_profit', '0'))}
Revenue change vs previous period: {num(data.get('revenue_change_pct'))}%
This week's orders: {num(data.get('week_orders', 0))} (recognized revenue so far — excludes any not-yet-paid COD orders: ৳{money(data.get('week_revenue', '0'))})
This period's orders: {num(data.get('this_month_orders', 0))} (total order sales value, paid or not: ৳{money(data.get('this_month_sales_amount', '0'))})
Pending orders: {num(data.get('pending_orders', 0))}
Low stock products: {num(data.get('low_stock_count', 0))}
Out of stock products: {num(data.get('out_of_stock_count', 0))}
Cash on hand: ৳{money(data.get('cash_on_hand', '0'))}
Supplier outstanding (owed to suppliers): ৳{money(data.get('supplier_outstanding', '0'))}
Loan outstanding: ৳{money(data.get('loan_outstanding', '0'))}
Top products by revenue: {top_products}
Order status breakdown:
{status_lines}
"""


def cache_key_for(period_from, period_to, locale: str) -> str:
    """Derived straight from the request's own from/to (not the resolved
    get_dashboard_summary() output) so the view can check the cache BEFORE
    paying for that function's own heavy DB work — see get_cached_summary."""
    return f'dashboard_ai_summary:{period_from}:{period_to}:{locale}'


def get_cached_summary(cache_key: str) -> str | None:
    return cache.get(cache_key)


def generate_dashboard_summary(data: dict, locale: str, cache_key: str) -> str:
    """Narrates an already-computed get_dashboard_summary() payload into a
    short plain-language briefing — purely a presentation layer over
    AccountingService's own numbers, never a separate source of truth, so a
    bad/missing Gemini response can only mean no summary text, not wrong
    figures anywhere else on the dashboard. Caller is expected to have
    already checked get_cached_summary(cache_key) first."""
    s = SiteSetting.get()
    if not s.gemini_api_key:
        raise RuntimeError('Gemini API key is not configured')

    # A bounded timeout so one overloaded ("high demand") Gemini attempt
    # fails fast instead of leaving the admin staring at a spinner for ~30s.
    client = genai.Client(api_key=s.gemini_api_key, http_options=types.HttpOptions(timeout=15000))
    model = s.gemini_model or 'gemini-3.1-flash-lite'
    response = client.models.generate_content(
        model=model,
        contents=[types.Content(role='user', parts=[types.Part(text=_build_prompt(data, locale))])],
    )
    summary = (response.text or '').strip()
    cache.set(cache_key, summary, _CACHE_TTL)
    return summary
