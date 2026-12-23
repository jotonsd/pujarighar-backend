"""Background ad tools, driven by the once-a-minute heartbeat (api.health):

* Festival planner: starts ScheduledBoosts when their time comes (every minute).
* Ad watch (every 30 minutes): Telegram alerts for running ads — rejected or
  with issues, finished, account problems, cost per result jumping — and the
  two optional pause rules from Settings. Rules only ever PAUSE an ad; once a
  rule paused an ad it never touches that ad again, so resuming it by hand sticks.

Every alert/action is an AdWatchEvent with a unique key, so each happens once.
Several web workers each run the heartbeat; a cache lock keeps one runner.
"""
import html
import logging
import threading
from datetime import timedelta
from decimal import Decimal

from django.core.cache import cache
from django.db import IntegrityError, close_old_connections, connection, transaction
from django.utils import timezone

from api.models import AdWatchEvent, ScheduledBoost, SiteSetting
from api.services import social_ads_service as ads
from api.services.telegram_service import send_telegram_message

logger = logging.getLogger(__name__)

WATCH_EVERY = 30 * 60
SPIKE = Decimal('1.5')          # yesterday's cost per result ≥ 1.5 × the ad's own average
FINISHED_RECENT = timedelta(days=2)
WAIT_FOR_POST = timedelta(hours=6)  # a planned boost waits this long for its post to go live

_ISSUES = {'DISAPPROVED': 'বাতিল (রিজেক্ট) করেছে', 'WITH_ISSUES': 'সমস্যা পেয়েছে'}


def _record(key: str, kind: str, message: str, ad: dict | None = None, notify: bool = True) -> bool:
    """Saves the event once; True (and a Telegram message) only the first time."""
    try:
        with transaction.atomic():  # a duplicate must not break an outer transaction
            AdWatchEvent.objects.create(
                key=key[:160], kind=kind, message=message,
                ad_id=(ad or {}).get('id') or '', campaign_id=((ad or {}).get('campaign') or {}).get('id') or '',
            )
    except IntegrityError:
        return False
    if notify:
        send_telegram_message(message)
    return True


def _name(ad: dict) -> str:
    text = (ad.get('creative') or {}).get('body') or (ad.get('campaign') or {}).get('name') or ad.get('name') or ''
    text = text.strip().splitlines()[0] if text.strip() else ''
    return html.escape(text[:60])


def _tk(v) -> str:
    return f'৳{Decimal(str(v or 0)).quantize(Decimal("1"))}'


# ── Festival planner ────────────────────────────────────────────────────────────

def start_due_boosts() -> None:
    from api.services import ad_boost_runner as runner
    from api.models import SocialPost

    now = timezone.now()
    for sb in ScheduledBoost.objects.select_related('post', 'festival').filter(
            status=ScheduledBoost.STATUS_PENDING, start_at__lte=now)[:10]:
        if not cache.add(f'sched_boost:{sb.pk}', 1, 300):
            continue  # another worker has it
        post = sb.post
        festival = f' ({html.escape(sb.festival.name_bn)})' if sb.festival else ''
        try:
            media = runner.media_of(post, sb.platform)
        except runner.BoostError as e:
            waiting = post.status in (SocialPost.STATUS_SCHEDULED, SocialPost.STATUS_PUBLISHING)
            if e.title == 'Not live' and waiting and now - sb.start_at < WAIT_FOR_POST:
                cache.delete(f'sched_boost:{sb.pk}')
                continue  # post not published yet — try again next minute
            _fail(sb, e.detail, festival)
            continue
        try:
            c = runner.clean({**sb.payload, 'platform': sb.platform})
            campaign_id = runner.run(platform=sb.platform, media_id=media, label=runner.label_of(post), c=c)
        except runner.BoostError as e:
            _fail(sb, e.detail, festival)
            continue
        sb.status, sb.campaign_id, sb.error = ScheduledBoost.STATUS_DONE, campaign_id, ''
        sb.save(update_fields=['status', 'campaign_id', 'error', 'updated_at'])
        days = c['days'] or 'বন্ধ না করা পর্যন্ত'
        send_telegram_message(
            f'🚀 <b>পরিকল্পিত বুস্ট চালু হয়েছে</b>{festival}\n'
            f'{html.escape(runner.label_of(post)[:60])}\n'
            f'বাজেট {_tk(c["budget"])} {"প্রতিদিন" if c["budget_type"] == "DAILY" else "মোট"} · {days} দিন\n'
            f'Meta রিভিউ শেষে দেখানো শুরু হবে।')


def _fail(sb: ScheduledBoost, error: str, festival: str) -> None:
    sb.status, sb.error = ScheduledBoost.STATUS_FAILED, error[:1000]
    sb.save(update_fields=['status', 'error', 'updated_at'])
    send_telegram_message(f'❌ <b>পরিকল্পিত বুস্ট চালু করা যায়নি</b>{festival}\n{html.escape(error[:300])}')


# ── Ad watch ────────────────────────────────────────────────────────────────────

def _yesterday_by_ad(account: str, token: str) -> dict[str, dict]:
    rows = ads._get(f'{account}/insights', token, level='ad', date_preset='yesterday',
                    fields='ad_id,spend,actions', limit=500).get('data') or []
    return {r.get('ad_id'): r for r in rows}


def watch() -> None:
    s = SiteSetting.get()
    if not (s.meta_ad_account_id and s.meta_ads_access_token and s.facebook_page_id):
        return
    rules_on = bool(s.ads_rule_max_cost or s.ads_rule_no_result_after)
    if not (s.ads_alerts_enabled or rules_on):
        return
    today = timezone.localdate()
    account_id, token, _ = ads._ads_credentials()
    # Very first run: note what's already there without a burst of old alerts.
    quiet = not AdWatchEvent.objects.exists()

    info = ads.get_account_info()
    if s.ads_alerts_enabled and info['status'] != 'ACTIVE':
        _record(f'account:{info["status"]}:{today}', 'account',
                f'⚠️ <b>বিজ্ঞাপন অ্যাকাউন্টে সমস্যা</b>\nঅবস্থা: {html.escape(info["status"])}\n'
                f'পেমেন্ট বা অ্যাকাউন্ট ঠিক না করা পর্যন্ত কোনো বিজ্ঞাপন চলবে না।')

    page = ads.list_ads('all', limit=50)
    try:
        yesterday = _yesterday_by_ad(account_id, token)
    except Exception as e:  # noqa: BLE001 — spikes are a bonus; keep the rest going
        logger.info(f'Ad watch: yesterday insights unavailable: {e}')
        yesterday = {}

    for ad in page['ads']:
        status = ad.get('effective_status') or ''
        ins = ad['insights']
        spend, results = Decimal(ins['spend'] or 0), int(ins['results'] or 0)
        name = _name(ad)

        if s.ads_alerts_enabled:
            if status in _ISSUES:
                why = '\n'.join(html.escape(f) for f in ad.get('review_feedback') or [])[:400]
                _record(f'{ad["id"]}:issue:{status}', 'issue',
                        f'🚫 <b>Meta বিজ্ঞাপনটি {_ISSUES[status]}</b>\n{name}\n{why}', ad, notify=not quiet)
            if status == 'PENDING_BILLING_INFO':
                _record(f'billing:{today}', 'billing', '💳 <b>পেমেন্ট তথ্য দরকার</b>\nMeta বিজ্ঞাপন চালাতে পেমেন্ট পদ্ধতি ঠিক করতে বলছে।', ad)
            end = ads._parse_time(ad.get('end_time'))
            if ad.get('delivery') == 'COMPLETED' and end and timezone.now() - end < FINISHED_RECENT:
                _record(f'{ad["id"]}:done', 'done',
                        f'🏁 <b>বিজ্ঞাপন শেষ হয়েছে</b>\n{name}\nমোট খরচ {_tk(spend)} · ফলাফল {results}'
                        + (f' · প্রতিটি {_tk(ins["cost_per_result"])}' if ins.get('cost_per_result') else ''), ad,
                        notify=not quiet)
            y = yesterday.get(ad['id'])
            if y and results and spend >= s.ads_rule_max_cost_after:
                y_spend = Decimal(str(y.get('spend') or 0))
                y_results = ads._action(y.get('actions'), ins['result_type']) if ins['result_type'] != 'reach' else 0
                avg = spend / results
                if y_results and y_spend / y_results >= avg * SPIKE:
                    _record(f'{ad["id"]}:spike:{today}', 'spike',
                            f'📈 <b>খরচ হঠাৎ বেড়েছে</b>\n{name}\nগতকাল প্রতি ফলাফল {_tk(y_spend / y_results)}, '
                            f'গড়ে {_tk(avg)}। অডিয়েন্স বা পোস্ট বদলানোর কথা ভাবুন।', ad, notify=not quiet)

        if not rules_on or status != 'ACTIVE' or not (ad.get('campaign') or {}).get('id'):
            continue
        if AdWatchEvent.objects.filter(key=f'{ad["id"]}:paused').exists():
            continue  # a rule paused it once; the admin's later choice wins
        reason = ''
        if s.ads_rule_max_cost and results and spend >= s.ads_rule_max_cost_after \
                and spend / results > s.ads_rule_max_cost:
            reason = f'প্রতি ফলাফল {_tk(spend / results)} — আপনার সীমা {_tk(s.ads_rule_max_cost)}'
        elif s.ads_rule_no_result_after and not results and ins['result_type'] != 'reach' \
                and spend >= s.ads_rule_no_result_after:
            reason = f'{_tk(spend)} খরচ হয়েছে কিন্তু কোনো ফলাফল নেই'
        if reason:
            try:
                ads.set_campaign_status(ad['campaign']['id'], 'pause')
            except Exception as e:  # noqa: BLE001
                logger.warning(f'Ad watch: pausing {ad["id"]} failed: {e}')
                continue
            _record(f'{ad["id"]}:paused', 'paused',
                    f'⏸ <b>রুল অনুযায়ী বিজ্ঞাপন বন্ধ রাখা হয়েছে</b>\n{name}\n{reason}\n'
                    f'চাইলে বিজ্ঞাপন সেন্টার থেকে আবার চালু করতে পারেন — রুল আর এটাকে ধরবে না।', ad)


# ── Heartbeat entry ─────────────────────────────────────────────────────────────

def run_soon() -> None:
    """Called every minute by api.health; does nothing most minutes."""
    due_boosts = ScheduledBoost.objects.filter(status=ScheduledBoost.STATUS_PENDING, start_at__lte=timezone.now()).exists()
    watch_due = cache.add('ad_watch:tick', 1, WATCH_EVERY)
    if not (due_boosts or watch_due):
        return

    def _run():
        try:
            close_old_connections()
            if due_boosts:
                start_due_boosts()
            if watch_due:
                watch()
        except Exception as e:  # noqa: BLE001 — never kill the heartbeat
            logger.warning(f'Ad watch failed: {e}')
        finally:
            connection.close()
    threading.Thread(target=_run, name='ad-watch', daemon=True).start()
