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


def _format_money(value: str) -> str:
    try:
        return f"{float(value):,.0f}"
    except (TypeError, ValueError):
        return str(value)


def _build_prompt(data: dict, locale: str) -> str:
    is_bn = locale == 'bn'
    top_products = ', '.join(
        f"{(p['name_bn'] if is_bn else p['name_en'])} (৳{_format_money(p['revenue'])})"
        for p in data.get('top_products', [])[:5]
    ) or ('নেই' if is_bn else 'none')

    status_lines = '\n'.join(
        f"- {s['status']}: {s['count']}" for s in data.get('status_breakdown', []) if s['count'] > 0
    )

    lang_instruction = (
        'Reply ONLY in natural, conversational Bengali (বাংলা), written for a Bangladeshi small-business '
        'owner — not literal/robotic translation.'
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
invent any numbers not given below. {lang_instruction}

Period revenue: ৳{_format_money(data.get('this_month_revenue', '0'))}
Period expense: ৳{_format_money(data.get('this_month_expense', '0'))}
Period profit: ৳{_format_money(data.get('this_month_profit', '0'))}
Revenue change vs previous period: {data.get('revenue_change_pct')}%
This week's orders: {data.get('week_orders', 0)} (৳{_format_money(data.get('week_revenue', '0'))})
This period's orders: {data.get('this_month_orders', 0)} (৳{_format_money(data.get('this_month_sales_amount', '0'))})
Pending orders: {data.get('pending_orders', 0)}
Low stock products: {data.get('low_stock_count', 0)}
Out of stock products: {data.get('out_of_stock_count', 0)}
Cash on hand: ৳{_format_money(data.get('cash_on_hand', '0'))}
Supplier outstanding (owed to suppliers): ৳{_format_money(data.get('supplier_outstanding', '0'))}
Loan outstanding: ৳{_format_money(data.get('loan_outstanding', '0'))}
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
    model = s.gemini_model or 'gemini-3.6-flash'
    response = client.models.generate_content(
        model=model,
        contents=[types.Content(role='user', parts=[types.Part(text=_build_prompt(data, locale))])],
    )
    summary = (response.text or '').strip()
    cache.set(cache_key, summary, _CACHE_TTL)
    return summary
