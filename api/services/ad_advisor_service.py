"""Ad advisor (Ads Center → "AI পরামর্শ").

Looks at what the shop already knows, then prepares complete, ready-to-start
suggestions that the admin starts with one click (it never spends on its own):

* past ads: cost per result by goal, website orders per ad (ROAS)
* our posts' free engagement (best posts not yet boosted)
* product sales of the last 30 days, stock and photos
* Meta audiences that are ready (retargeting, lookalikes)
* the Pixel funnel, upcoming festivals
* how earlier suggestions that were started actually did

Rules pick the suggestions (works without AI); Gemini then writes the
analysis and the product-ad text. Only numbers, post text and product names
go to the AI — no customer data.
"""
import json
import logging
from datetime import timedelta
from decimal import ROUND_UP, Decimal

from django.db.models import Count, Sum
from django.utils import timezone

from api.models import AdAdvice, AdFestival, Product, SalesOrderItem, ScheduledBoost, SocialPost

logger = logging.getLogger(__name__)

DAYS = 5
DEFAULT_AUDIENCE = {
    'locations': [{'key': 'BD', 'name': 'Bangladesh', 'type': 'country'}],
    'age_min': 20, 'age_max': 60, 'genders': [], 'interests': [],
}
_DEAD = ('CANCELLED', 'RETURNING', 'RETURNED')


def _round_budget(v: Decimal) -> Decimal:
    return (v / 10).quantize(Decimal('1'), rounding=ROUND_UP) * 10


def _d(v) -> Decimal:
    try:
        return Decimal(str(v or 0))
    except Exception:  # noqa: BLE001
        return Decimal('0')


# ── Gathering ───────────────────────────────────────────────────────────────────

def _all_ads(problems: list) -> list[dict]:
    from api.services import social_ads_service as ads
    out, after = [], ''
    try:
        for _ in range(3):
            page = ads.list_ads('all', after=after, limit=50)
            out += page['ads']
            after = page.get('next') or ''
            if not after:
                break
    except Exception as e:  # noqa: BLE001
        problems.append(f'ads: {e}')
    return out


def _goal_stats(ads_list: list[dict]) -> dict:
    """Average cost per result per goal, from ads with enough results."""
    by: dict = {}
    for a in ads_list:
        i = a['insights']
        if i['results'] >= 5 and a['goal'] != 'REACH':
            g = by.setdefault(a['goal'], {'spend': Decimal('0'), 'results': 0, 'ads': 0})
            g['spend'] += _d(i['spend'])
            g['results'] += i['results']
            g['ads'] += 1
    return {k: {**v, 'avg_cpr': (v['spend'] / v['results']).quantize(Decimal('0.01'))} for k, v in by.items()}


def _top_products(days: int = 30, n: int = 5) -> list[dict]:
    since = timezone.now() - timedelta(days=days)
    rows = (SalesOrderItem.objects.filter(order__created_at__gte=since).exclude(order__status__in=_DEAD)
            .values('product_id').annotate(qty=Sum('quantity'), revenue=Sum('line_total'), orders=Count('order', distinct=True))
            .order_by('-qty')[:30])
    products = {p.id: p for p in Product.objects.filter(id__in=[r['product_id'] for r in rows], is_active=True).prefetch_related('images')}
    out = []
    for r in rows:
        p = products.get(r['product_id'])
        if not p or not p.images.all() or p.stock_on_hand <= 0:
            continue
        out.append({'id': p.id, 'name_bn': p.name_bn, 'name_en': p.name_en, 'qty': float(r['qty'] or 0),
                    'revenue': str(r['revenue'] or 0), 'orders': r['orders'], 'price': str(p.effective_price)})
        if len(out) >= n:
            break
    return out


def _post_candidates(boosted_story_ids: set, problems: list) -> list[dict]:
    from api.services.social_engagement_service import get_engagement
    since = timezone.now() - timedelta(days=45)
    posts = [p for p in SocialPost.objects.filter(post_type=SocialPost.TYPE_FEED, status=SocialPost.STATUS_PUBLISHED,
                                                   published_at__gte=since).order_by('-published_at')[:50]
             if ((p.results or {}).get('facebook') or {}).get('status') == 'ok' and (p.results['facebook'].get('ids') or [])]
    if not posts:
        return []
    fb_id = {p.id: p.results['facebook']['ids'][0] for p in posts}
    try:
        eng = get_engagement(list(fb_id.values()), []).get('facebook') or {}
    except Exception as e:  # noqa: BLE001
        problems.append(f'engagement: {e}')
        eng = {}
    out = []
    for p in posts:
        e = eng.get(fb_id[p.id]) or {}
        score = (e.get('total_reactions') or 0) + 3 * (e.get('comments') or 0) + 5 * (e.get('shares') or 0)
        out.append({'id': str(p.id), 'text': (p.message or '')[:160], 'score': score,
                    'reactions': e.get('total_reactions') or 0, 'comments': e.get('comments') or 0, 'shares': e.get('shares') or 0,
                    'boosted': fb_id[p.id] in boosted_story_ids, 'picture': e.get('picture') or ''})
    out.sort(key=lambda x: -x['score'])
    return out


def _best_setup(ads_list: list[dict], goal: str) -> tuple[dict, str]:
    """Audience (and message destination) of the cheapest past ad for a goal."""
    from api.services.social_ads_service import DESTINATIONS
    reverse = {v: k for k, v in DESTINATIONS.items()}
    good = [a for a in ads_list if a['goal'] == {'MESSAGES': 'CONVERSATIONS', 'TRAFFIC': 'LINK_CLICKS'}.get(goal, goal)
            and a['insights']['results'] >= 10 and a['insights']['cost_per_result']]
    if not good:
        return DEFAULT_AUDIENCE, 'MESSENGER_WHATSAPP'
    best = min(good, key=lambda a: _d(a['insights']['cost_per_result']))
    aud = best.get('audience') or {}
    keep = {k: aud[k] for k in ('locations', 'age_min', 'age_max', 'genders', 'interests',
                                 'custom_audiences', 'excluded_custom_audiences') if aud.get(k) is not None}
    if not keep.get('locations'):
        keep = DEFAULT_AUDIENCE
    return keep, reverse.get(best.get('destination') or '', 'MESSENGER_WHATSAPP')


# ── Suggestions ─────────────────────────────────────────────────────────────────

def _s(sid: str, kind: str, priority: int, title: tuple, why: tuple, action: dict, cost: Decimal | None = None) -> dict:
    return {'id': sid, 'kind': kind, 'priority': priority, 'title_bn': title[0], 'title_en': title[1],
            'why_bn': why[0], 'why_en': why[1], 'action': action,
            'cost': str(cost) if cost is not None else None, 'applied': None}


def build(user=None, with_ai: bool = True) -> AdAdvice:
    from api.services import ad_audience_service as aud
    from api.services import social_ads_service as ads

    problems: list[str] = []
    try:
        account = ads.get_account_info()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError(f'Could not reach the ad account: {e}')
    currency = account['currency']
    min_by_goal = {**{g: _d(account.get('min_daily_budget') or 126) for g in ('MESSAGES', 'TRAFFIC', 'ENGAGEMENT', 'REACH')},
                   **{g: _d(v) for g, v in (account.get('min_daily_by_goal') or {}).items()}}

    def daily(goal: str) -> Decimal:
        return max(_round_budget(min_by_goal.get(goal, Decimal('126')) * Decimal('1.1')), Decimal('150'))

    ads_list = _all_ads(problems)
    stats = _goal_stats(ads_list)
    boosted = {a['creative']['story_id'] for a in ads_list if a['creative']['story_id']}
    try:
        audiences = aud.list_all()
    except Exception as e:  # noqa: BLE001
        problems.append(f'audiences: {e}')
        audiences = []
    try:
        from api.services.meta_events_service import overview
        end = timezone.now()
        funnel = ((overview(end - timedelta(days=30), end).get('meta') or {}).get('totals') or {})
    except Exception as e:  # noqa: BLE001
        problems.append(f'pixel: {e}')
        funnel = {}
    products = _top_products()
    posts = _post_candidates(boosted, problems)
    upcoming = list(AdFestival.objects.filter(date__gte=timezone.localdate(), date__lte=timezone.localdate() + timedelta(days=21)))

    out: list[dict] = []
    active = [a for a in ads_list if a['effective_status'] == 'ACTIVE' and a['delivery'] != 'COMPLETED']

    # 1. Pause what is too expensive / brings nothing.
    for a in active:
        i, goal_stat = a['insights'], stats.get(a['goal'])
        spend = _d(i['spend'])
        if spend < 300 or a['goal'] == 'REACH':
            continue
        cpr = _d(i['cost_per_result']) if i['cost_per_result'] else None
        bad_cost = cpr and goal_stat and goal_stat['ads'] >= 2 and cpr >= goal_stat['avg_cpr'] * 2
        if (i['results'] == 0 or bad_cost) and not a['orders']['count']:
            why_bn = (f'৳{spend:,.0f} খরচ হয়েছে, কিন্তু কোনো ফল আসেনি।' if i['results'] == 0
                      else f'প্রতি ফলে ৳{cpr:,.0f} — আপনার গড় ৳{goal_stat["avg_cpr"]:,.0f}-এর দ্বিগুণের বেশি, আর কোনো অর্ডার আসেনি।')
            why_en = (f'Spent {currency} {spend:,.0f} with no results.' if i['results'] == 0
                      else f'{currency} {cpr:,.0f} per result — over 2× your average {goal_stat["avg_cpr"]:,.0f}, and no orders.')
            out.append(_s(f'pause:{a["id"]}', 'PAUSE', 90,
                          (f'"{(a["creative"]["body"] or a["name"])[:40]}" বন্ধ রাখুন', f'Pause "{(a["creative"]["body"] or a["name"])[:40]}"'),
                          (why_bn, why_en), {'type': 'pause', 'campaign_id': a['campaign']['id'], 'ad': a}))

    # 2. Give more money to what works (cheap results, or orders that pay back).
    for a in active:
        i, goal_stat = a['insights'], stats.get(a['goal'])
        spend = _d(i['spend'])
        cpr = _d(i['cost_per_result']) if i['cost_per_result'] else None
        roas = (_d(a['orders']['revenue']) / spend) if spend and a['orders']['count'] else Decimal('0')
        cheap = cpr and goal_stat and goal_stat['ads'] >= 2 and i['results'] >= 10 and cpr <= goal_stat['avg_cpr'] * Decimal('0.7')
        if not (cheap or (roas >= 3 and a['orders']['count'] >= 2)) or not a.get('budget') or not a.get('adset_id'):
            continue
        new = _round_budget(_d(a['budget']) * Decimal('1.3'))
        if roas >= 3:
            why = (f'৳{spend:,.0f} খরচে {a["orders"]["count"]}টি অর্ডার, ৳{_d(a["orders"]["revenue"]):,.0f} বিক্রি — খরচের {roas:.1f} গুণ।',
                   f'{a["orders"]["count"]} orders worth {currency} {_d(a["orders"]["revenue"]):,.0f} from {spend:,.0f} spent — {roas:.1f}× back.')
        else:
            why = (f'প্রতি ফলে ৳{cpr:,.0f} — আপনার গড় ৳{goal_stat["avg_cpr"]:,.0f}-এর চেয়ে অনেক সস্তা।',
                   f'{currency} {cpr:,.0f} per result — well below your average {goal_stat["avg_cpr"]:,.0f}.')
        out.append(_s(f'scale:{a["id"]}', 'SCALE', 85,
                      (f'বাজেট বাড়ান: ৳{_d(a["budget"]):,.0f} → ৳{new:,.0f}', f'Raise budget: {_d(a["budget"]):,.0f} → {new:,.0f}'),
                      why, {'type': 'budget', 'adset_id': a['adset_id'], 'budget': str(new), 'ad': a}))

    # 3. Boost the best post nobody paid for yet.
    fresh = [p for p in posts if not p['boosted'] and p['score'] >= 5][:2]
    audience, destination = _best_setup(ads_list, 'MESSAGES')
    for n, p in enumerate(fresh):
        budget = daily('MESSAGES')
        payload = {'post_id': p['id'], 'platform': 'facebook', 'goal': 'MESSAGES', 'destination': destination,
                   'budget_type': 'DAILY', 'budget': str(budget), 'days': DAYS, 'targeting': audience,
                   'placements': ['facebook', 'instagram']}
        out.append(_s(f'boost:{p["id"]}', 'BOOST_POST', 75 - n,
                      ('এই পোস্টটি মেসেজের জন্য বুস্ট করুন', 'Boost this post for messages'),
                      (f'বিনা খরচে {p["reactions"]} রিঅ্যাকশন, {p["comments"]} কমেন্ট, {p["shares"]} শেয়ার — মানুষ এটা পছন্দ করছে, তাই বুস্টে কম খরচে মেসেজ আসবে।',
                       f'{p["reactions"]} reactions, {p["comments"]} comments, {p["shares"]} shares for free — people like it, so boosting it should bring cheap messages.'),
                      {'type': 'boost_post', 'payload': payload, 'post': {'text': p['text'], 'picture': p['picture']}},
                      budget * DAYS))

    # 4. Product ad: retarget people who almost bought, or the bestsellers to everyone.
    ready = {a['kind']: a for a in audiences if a['ready'] and (a['size_lower'] or 0) >= 100}
    retarget = ready.get('WEB_CART') or ready.get('WEB_CHECKOUT') or ready.get('WEB_VIEWED')
    if products:
        picked = products[:5] if len(products) >= 2 else products[:1]
        targeting = dict(DEFAULT_AUDIENCE)
        if retarget:
            targeting['custom_audiences'] = [{'id': retarget['id'], 'name': retarget['name']}]
        if ready.get('WEB_BUYERS'):
            targeting['excluded_custom_audiences'] = [{'id': ready['WEB_BUYERS']['id'], 'name': ready['WEB_BUYERS']['name']}]
        budget = daily('TRAFFIC')
        names = ', '.join(p['name_bn'] for p in picked[:3])
        payload = {'product_ids': [p['id'] for p in picked], 'goal': 'TRAFFIC', 'budget_type': 'DAILY',
                   'budget': str(budget), 'days': DAYS, 'targeting': targeting, 'placements': ['facebook', 'instagram'],
                   'message': '', 'headline': ''}
        if retarget:
            title = ('যারা কিনতে গিয়েও কেনেননি, তাদের আবার দেখান', 'Win back people who almost bought')
            why = (f'"{retarget["name"]}" অডিয়েন্সে ~{retarget["size_lower"]} জন আছেন — এরা আগ্রহী, তাই অর্ডার সবচেয়ে সস্তায় আসে। দেখানো হবে: {names}।',
                   f'"{retarget["name"]}" has ~{retarget["size_lower"]} people who already showed interest — the cheapest orders usually come from them. Showing: {names}.')
        else:
            title = ('সবচেয়ে বেশি বিক্রি হওয়া পণ্যের বিজ্ঞাপন', 'Advertise your bestsellers')
            why = (f'গত ৩০ দিনে সবচেয়ে বেশি বিক্রি: {names}। যা বিক্রি হচ্ছে, সেটাই বিজ্ঞাপনে ভালো চলে।',
                   f'Your best sellers in the last 30 days: {names}. What already sells usually advertises best.')
        out.append(_s('products', 'PRODUCT_AD', 70, title, why,
                      {'type': 'product_ad', 'payload': payload, 'products': picked}, budget * DAYS))

    # 5. Audiences that make the above possible.
    kinds = {a['kind'] for a in audiences}
    if funnel.get('AddToCart', 0) >= 20 and 'WEB_CART' not in kinds:
        out.append(_s('aud:WEB_CART', 'AUDIENCE', 60, ('"কার্টে রেখেছেন, কেনেননি" অডিয়েন্স বানান', 'Create an "added to cart, didn\'t buy" audience'),
                      (f'গত ৩০ দিনে {funnel["AddToCart"]} বার কার্টে রাখা হয়েছে — এদের আবার বিজ্ঞাপন দেখালে সবচেয়ে সস্তায় বিক্রি আসে।',
                       f'{funnel["AddToCart"]} add-to-carts in 30 days — showing them ads again brings the cheapest sales.'),
                      {'type': 'audience', 'kind': 'WEB_CART', 'days': 30, 'name': 'কার্টে রেখেছেন, কেনেননি (30 দিন)'}))
    if 'PAGE_MESSAGED' not in kinds:
        out.append(_s('aud:PAGE_MESSAGED', 'AUDIENCE', 55, ('"পেজে মেসেজ দিয়েছেন" অডিয়েন্স বানান', 'Create a "messaged the Page" audience'),
                      ('যারা আগে মেসেজ দিয়েছেন, তারা আবার কেনার সম্ভাবনা বেশি — আর এদের থেকে সমমনা নতুন ক্রেতা খোঁজা যায়।',
                       'People who messaged before are likely to buy again — and they make a great lookalike source.'),
                      {'type': 'audience', 'kind': 'PAGE_MESSAGED', 'days': 365, 'name': 'পেজে মেসেজ দিয়েছেন (365 দিন)'}))
    lookalike_names = ' '.join(a['name'] for a in audiences if a['subtype'] == 'LOOKALIKE')
    for a in audiences:
        if a['subtype'] != 'LOOKALIKE' and a['ready'] and (a['size_lower'] or 0) >= 100 and a['name'] not in lookalike_names:
            out.append(_s(f'lal:{a["id"]}', 'LOOKALIKE', 50, (f'"{a["name"]}"-এর মতো নতুন মানুষ খুঁজুন', f'Find new people like "{a["name"]}"'),
                          (f'~{a["size_lower"]} জনের এই অডিয়েন্স থেকে Meta বাংলাদেশে ২% সমমনা মানুষ বের করবে — নতুন ক্রেতা পাওয়ার সবচেয়ে ভালো উপায়।',
                           f'From these ~{a["size_lower"]} people Meta finds the most similar 2% of Bangladesh — the best way to reach new buyers.'),
                          {'type': 'lookalike', 'origin_id': a['id'], 'percent': 2, 'name': f'সমমনা 2% — {a["name"]}'[:100]}))
            break

    # 6. Festivals coming up with nothing planned.
    for f in upcoming:
        if not ScheduledBoost.objects.filter(festival=f, status=ScheduledBoost.STATUS_PENDING).exists():
            days_left = (f.date - timezone.localdate()).days
            out.append(_s(f'fest:{f.id}', 'FESTIVAL', 80 if days_left <= 10 else 65,
                          (f'{f.name_bn}-এর বুস্ট প্ল্যান করুন ({days_left} দিন বাকি)', f'Plan boosts for {f.name_en or f.name_bn} ({days_left} days left)'),
                          ('পূজার জিনিস উৎসবের ১–২ সপ্তাহ আগে সবচেয়ে বেশি বিক্রি হয় — এখনই প্ল্যান না করলে সেই সময়টা চলে যাবে।',
                           'Puja items sell most 1–2 weeks before a festival — plan now or that window is missed.'),
                          {'type': 'festival', 'festival_id': str(f.id)}))

    out.sort(key=lambda x: -x['priority'])

    # How earlier started suggestions did (for the page and the AI).
    by_campaign = {a['campaign']['id']: a for a in ads_list}
    past = []
    for old in AdAdvice.objects.all()[:10]:
        for sug in old.suggestions:
            cid = (sug.get('applied') or {}).get('campaign_id')
            if cid and cid in by_campaign:
                a = by_campaign[cid]
                past.append({'title': sug['title_en'], 'kind': sug['kind'], 'spend': a['insights']['spend'],
                             'results': a['insights']['results'], 'cost_per_result': a['insights']['cost_per_result'],
                             'orders': a['orders']['count'], 'revenue': a['orders']['revenue'],
                             'goal_avg': str(stats.get(a['goal'], {}).get('avg_cpr') or '')})

    data = {
        'currency': currency,
        'last_30d': account.get('last_30d') or {},
        'goals': {k: {'avg_cost_per_result': str(v['avg_cpr']), 'ads': v['ads'], 'results': v['results'], 'spend': str(v['spend'])}
                  for k, v in stats.items()},
        'ads_count': len(ads_list), 'active_count': len(active),
        'ad_orders': sum(a['orders']['count'] for a in ads_list),
        'ad_revenue': str(sum((_d(a['orders']['revenue']) for a in ads_list), Decimal('0'))),
        'funnel_30d': funnel,
        'top_products': products,
        'top_posts': [{k: p[k] for k in ('text', 'reactions', 'comments', 'shares', 'boosted')} for p in posts[:5]],
        'audiences': [{'name': a['name'], 'kind': a['kind'], 'size': a['size_lower'], 'ready': a['ready']} for a in audiences],
        'past_suggestions': past,
        'problems': problems,
    }
    advice = AdAdvice(data=data, suggestions=out, created_by=user)
    if with_ai:
        try:
            _ai(advice)
        except Exception as e:  # noqa: BLE001 — the rules still stand without AI
            logger.warning(f'Ad advisor AI failed: {e}')
            advice.ai_error = str(e)[:500]
    _fallback_text(advice)
    advice.save()
    return advice


def _fallback_text(advice: AdAdvice) -> None:
    for s in advice.suggestions:
        p = s['action'].get('payload') or {}
        if s['kind'] == 'PRODUCT_AD' and not p.get('message'):
            p['message'] = ('🙏 পূজার প্রয়োজনীয় সামগ্রী এখন পূজারিঘরে।\n'
                            'সারা বাংলাদেশে হোম ডেলিভারি, ক্যাশ অন ডেলিভারি।\n'
                            '👉 "Shop now" চেপে এখনই অর্ডার করুন।')


def _ai(advice: AdAdvice) -> None:
    from api.services.blog_ai_service import _gemini
    product_sug = next((s for s in advice.suggestions if s['kind'] == 'PRODUCT_AD'), None)
    prompt = (
        'You are a Facebook/Instagram ads analyst for PujariGhar, a Bangladeshi online shop for puja and Hindu '
        'religious items (cash on delivery across Bangladesh). Money is in ' + advice.data['currency'] + '.\n'
        'Here is the shop\'s data as JSON (lifetime numbers per ad; "results" = messages for message ads, '
        'link clicks for traffic ads; orders are website orders matched to ads):\n'
        + json.dumps(advice.data, ensure_ascii=False, default=str)[:12000] + '\n\n'
        'Suggestions already chosen by rules: '
        + json.dumps([{'title': s['title_en'], 'why': s['why_en']} for s in advice.suggestions], ensure_ascii=False)[:3000] + '\n\n'
        'Write in natural Bangla:\n'
        '1. "analysis": 4–7 short bullet points: what is working, what is wasting money, and the most important '
        'next steps for more reach, messages and sales. Use the real numbers. If data is thin (few ads/orders), say so '
        'honestly and keep advice general. No made-up numbers.\n'
        + ('2. "product_message": Facebook ad primary text (2–4 short lines) for these products: '
           + ', '.join(p['name_bn'] for p in product_sug['action']['products']) + '. Respectful, no false claims, mention '
           'cash on delivery, end with "Shop now" চেপে অর্ডার করুন. Max 2 emoji. And "product_headline" under 40 characters.\n'
           if product_sug else '')
        + 'Reply as JSON: {"analysis": ["..."]' + (', "product_message": "...", "product_headline": "..."' if product_sug else '') + '}'
    )
    raw = _gemini(prompt, as_json=True, temperature=0.5)
    data = json.loads(raw[raw.find('{'): raw.rfind('}') + 1])
    advice.analysis = [str(x).strip() for x in (data.get('analysis') or []) if str(x).strip()][:8]
    if product_sug:
        pl = product_sug['action']['payload']
        pl['message'] = str(data.get('product_message') or '').strip()[:1500]
        pl['headline'] = str(data.get('product_headline') or '').strip()[:100]
