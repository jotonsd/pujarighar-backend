"""AI post planner: fills a date range with draft posts (product, type, photos,
time), has Gemini write each one, and schedules them once someone approves.

Drafts are SocialPost rows with STATUS_DRAFT, so a plan survives a reload and
a second person can review it. The publisher only ever picks up SCHEDULED."""
import random
from datetime import datetime, timedelta

from django.conf import settings
from django.db.models import Prefetch
from django.utils import timezone

from api.models import Product, ProductImage, SocialPost
from api.services import social_engagement_service as ses
from api.services import social_post_service as sps

MAX_DAYS = 14
MAX_PER_DAY = 5
MAX_DRAFTS = 100
MAX_PHOTOS = 4
MIN_AHEAD = timedelta(minutes=2)
MAX_AHEAD = timedelta(days=60)

# Offer types the planner may use, and only when the admin typed the offer.
SALE_TYPES = ('FLASH_SALE', 'DHAMAKA', 'MONTH_END', 'YEAR_END', 'NEW_YEAR', 'FREE_DELIVERY', 'LAST_CHANCE', 'PROMO_CODE', 'APP_OFFER')


class PlanError(ValueError):
    """Message is shown to the admin as is."""


def in_stock_products(ids: list[int] | None) -> list[Product]:
    """Active, in stock and with at least one photo; `ids` None = every product."""
    qs = Product.objects.filter(is_active=True, images__isnull=False).distinct().prefetch_related(
        Prefetch('images', queryset=ProductImage.objects.order_by('order', 'id')))
    if ids is not None:
        qs = qs.filter(id__in=ids)
    products = [p for p in qs if p.stock_on_hand > 0]
    if ids is None:
        random.shuffle(products)
    else:
        products.sort(key=lambda p: ids.index(p.id))
    return products


def _abs(url: str) -> str:
    return url if url.startswith('http') else f'{settings.BACKEND_URL}{url}'


def create_drafts(*, user, start, end, times, platforms, product_ids, mix: bool, note: str, offer: dict | None) -> int:
    days = (end - start).days + 1
    if not 1 <= days <= MAX_DAYS:
        raise PlanError(f'১ থেকে {MAX_DAYS} দিনের মধ্যে বেছে নিন')
    tz = timezone.get_current_timezone()
    earliest = timezone.now() + timedelta(minutes=15)  # leaves time to review
    slots = [dt for d in range(days) for t in sorted(set(times))
             if (dt := datetime.combine(start + timedelta(days=d), t, tzinfo=tz)) >= earliest]
    if not slots:
        raise PlanError('বেছে নেওয়া সময়গুলো পার হয়ে গেছে, পরের সময় বা তারিখ দিন')
    if SocialPost.objects.filter(status=SocialPost.STATUS_DRAFT).count() + len(slots) > MAX_DRAFTS:
        raise PlanError(f'রিভিউ বাকি পোস্ট {MAX_DRAFTS}টির বেশি হবে, আগের প্ল্যান শিডিউল করুন বা মুছুন')
    products = in_stock_products(product_ids)
    if not products:
        raise PlanError('স্টকে আছে ও ছবি আছে এমন কোনো পণ্য পাওয়া যায়নি')

    used: dict[int, int] = {}
    drafts, n_product, n_soft = [], 0, 0
    for i, at in enumerate(slots):
        # Once every product had a turn they simply start again, so a
        # one-product campaign works too.
        product = products[i % len(products)]
        turn = used.get(product.id, 0)
        used[product.id] = turn + 1
        parts = [note]
        if mix and i % 3 == 2:
            kind = ses.SOFT_TYPES[n_soft % len(ses.SOFT_TYPES)]
            if kind == 'GREETING' and at.hour >= 11:  # "good morning" in the evening
                kind = 'DEVOTIONAL'
            n_soft += 1
        elif offer and offer['start'] <= at.date() <= offer['end']:
            kind = offer['type']
            parts.append(f"অফার: {offer['text']} (অফার চলবে {offer['start']:%d-%m-%Y} থেকে {offer['end']:%d-%m-%Y} পর্যন্ত)")
        else:
            cycle = ('PRODUCT', 'SEASONAL', 'COMBO' if product.is_package else 'HOW_TO')
            # With several products, shift by the product's own turn so it
            # doesn't get the same type every time it comes round.
            kind = cycle[(n_product + (turn if len(products) > 1 else 0)) % len(cycle)]
            n_product += 1
        soft = kind in ses.SOFT_TYPES
        images = list(product.images.all())
        k = turn % len(images)
        images = (images[k:] + images[:k])[:1 if soft else MAX_PHOTOS]
        drafts.append(SocialPost(
            product_ids=[product.id], platforms=platforms, post_type=SocialPost.TYPE_FEED,
            link='' if soft or not product.slug else f"{settings.FRONTEND_URL.rstrip('/')}/products/{product.slug}",
            images=[{'source': 'product', 'product_image_id': im.id, 'url': _abs(im.image.url)} for im in images],
            scheduled_at=at, is_scheduled=True, status=SocialPost.STATUS_DRAFT,
            ai_type=kind, ai_note='\n'.join(p for p in parts if p), posted_by=user,
        ))
    SocialPost.objects.bulk_create(drafts)
    return len(drafts)


def write_draft(post: SocialPost, instruction: str = '') -> str:
    """Have the AI (re)write one draft. Raises RuntimeError like generate_caption."""
    others = (SocialPost.objects.exclude(pk=post.pk).exclude(message='')
              .order_by('-updated_at').values_list('message', flat=True)[:15])
    text = ses.generate_caption(
        post.product_ids, '\n'.join(x for x in (post.ai_note, instruction.strip()) if x), '',
        post.platforms, post.link, post.ai_type, publish_at=post.scheduled_at,
        avoid=[m.strip().split('\n')[0][:120] for m in others],
    )
    SocialPost.objects.filter(pk=post.pk, status=SocialPost.STATUS_DRAFT).update(message=text, updated_at=timezone.now())
    return text


def problem_with(post: SocialPost) -> str:
    """Why this draft can't be scheduled yet ('' = ready)."""
    if not post.message.strip():
        return 'লেখা নেই'
    if post.scheduled_at - timezone.now() < MIN_AHEAD:
        return 'সময় পার হয়ে গেছে, নতুন সময় দিন'
    if sps._out_of_stock(post):
        return 'পণ্যটি এখন স্টকে নেই'
    if sps.IG in post.platforms:
        if sps.count_hashtags(post.message) > 30:
            return 'ইনস্টাগ্রামে সর্বোচ্চ ৩০টি হ্যাশট্যাগ'
        if len(post.message) > 2200:
            return 'ইনস্টাগ্রামে লেখা সর্বোচ্চ ২২০০ অক্ষর'
    return ''


def approve(ids: list[str], user) -> tuple[int, list[dict]]:
    """Schedule exactly the drafts the reviewer saw; ones with a problem stay drafts."""
    done, skipped = 0, []
    for post in SocialPost.objects.filter(pk__in=ids, status=SocialPost.STATUS_DRAFT).order_by('scheduled_at'):
        if reason := problem_with(post):
            skipped.append({'id': str(post.pk), 'reason': reason})
            continue
        done += SocialPost.objects.filter(pk=post.pk, status=SocialPost.STATUS_DRAFT).update(
            status=SocialPost.STATUS_SCHEDULED, posted_by=user, updated_at=timezone.now())
    return done, skipped
