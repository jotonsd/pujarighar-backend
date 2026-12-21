"""Share a published blog post to the shop's Facebook Page, from the admin blog
list. It goes through the normal Social Post system (Marketing -> Social Post),
so it shows up there too, can be scheduled, retried and deleted like any post.

Two styles:
  link  : a link post — Facebook draws the preview card itself (cover image,
          title, description from the article's Open Graph tags), and the whole
          card is clickable, so it brings the most visitors to the website.
  photo : the cover goes up as a photo with the caption; the link sits in the
          text (Facebook ignores `link` on photo posts). A bigger picture in
          the feed, but the link is only text.
"""
import logging
import re

from django.conf import settings
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import BlogPost, SocialPost
from api.permissions import has_permission
from api.services import social_post_service as sps
from api.utils.response import ApiResponse
from api.views.social_post_views import MAX_SCHEDULE_AHEAD, MIN_SCHEDULE_AHEAD, _serialize

logger = logging.getLogger(__name__)


def _blog_url(post: BlogPost, locale: str) -> str:
    base = settings.FRONTEND_URL.rstrip('/')
    prefix = '/en' if locale == 'en' else ''  # Bangla is the default locale: no prefix
    return f'{base}{prefix}/blog/{post.slug}'


def _get(pk) -> BlogPost | None:
    return BlogPost.objects.filter(pk=pk).first()


def _plain(html: str) -> str:
    return re.sub(r'\s+', ' ', re.sub(r'<[^>]+>', ' ', html or '')).strip()


def _default_caption(post: BlogPost, locale: str) -> str:
    bn = locale != 'en'
    title = (post.title_bn if bn else post.title_en) or post.title_bn or post.title_en
    desc = (post.meta_description_bn if bn else post.meta_description_en) or _plain(post.body_bn if bn else post.body_en)[:200]
    more = '👉 পুরো লেখাটি পড়ুন:' if bn else '👉 Read the full article:'
    return f'{title}\n\n{desc}\n\n{more}'


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def blog_facebook_info(request, pk):
    """What the share dialog needs: links, a ready caption, and earlier shares."""
    post = _get(pk)
    if not post:
        return ApiResponse(message='Post not found', errors='Not found', status_code=404)
    links = {loc: _blog_url(post, loc) for loc in ('bn', 'en')} if post.slug else {}
    shares = SocialPost.objects.filter(link__in=list(links.values())).order_by('-created_at')[:10] if links else []
    try:
        sps._credentials()  # only checks the Page ID + token are saved — no call to Meta
        connected = True
    except sps.MetaError:
        connected = False
    return ApiResponse(message='Facebook share info', data={
        'can_share': post.is_active and bool(post.slug),
        'is_published': post.is_active,
        'links': links,
        'captions': {loc: _default_caption(post, loc) for loc in ('bn', 'en')},
        'has_cover': bool(post.cover_image),
        'facebook_connected': connected,
        'shares': [_serialize(s) for s in shares],
    })


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def blog_facebook_caption(request, pk):
    """A fresh AI-written Facebook caption (Gemini, Agnes if Gemini fails)."""
    from api.services import blog_ai_service as ai

    post = _get(pk)
    if not post:
        return ApiResponse(message='Post not found', errors='Not found', status_code=404)
    locale = 'en' if request.data.get('locale') == 'en' else 'bn'
    bn = locale == 'bn'
    title = post.title_bn if bn else post.title_en
    body = _plain(post.body_bn if bn else post.body_en)[:2500]
    lang = 'natural, warm Bangla' if bn else 'natural English for Bangladeshi readers'
    prompt = f"""Write a Facebook Page post for {ai.SHOP}, sharing our new blog article.
Title: "{title}". Article: {body}
Rules: {lang}; 60-110 words; start with a hook line (a question or a striking fact from the article);
2-3 short lines on what the reader will learn; a friendly call to read the full article (the link is added
automatically after your text — do not write any URL); 2-4 relevant emojis; end with 3-5 hashtags including
#পূজারিঘর. No prices, no made-up facts, respectful about religion. Output ONLY the post text."""
    try:
        text = ai._gemini(prompt, temperature=0.8).strip().strip('"')
    except ai.BlogAiError as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=400)
    except Exception as e:  # noqa: BLE001
        logger.warning(f'Blog Facebook caption failed: {e}')
        return ApiResponse(message='AI caption failed', errors=str(e), status_code=502)
    text = re.sub(r'https?://\S+', '', text).strip()
    return ApiResponse(message='Caption written', data={'message': text})


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('social_posts', 'create')])
def blog_facebook_share(request, pk):
    post = _get(pk)
    if not post:
        return ApiResponse(message='Post not found', errors='Not found', status_code=404)
    if not post.is_active or not post.slug:
        return ApiResponse(message='Publish the post first',
                           errors='খসড়া পোস্ট শেয়ার করা যায় না — আগে প্রকাশ করুন', status_code=422)
    d = request.data
    locale = 'en' if d.get('locale') == 'en' else 'bn'
    message = (d.get('message') or '').strip()
    style = 'photo' if d.get('style') == 'photo' else 'link'
    if style == 'photo' and not post.cover_image:
        return ApiResponse(message='No cover image', errors='কভার ছবি নেই — লিংক পোস্ট ব্যবহার করুন', status_code=422)

    now = timezone.now()
    scheduled_at, is_scheduled = now, False
    raw_when = (d.get('scheduled_at') or '').strip()
    if raw_when:
        scheduled_at = parse_datetime(raw_when)
        if not scheduled_at or timezone.is_naive(scheduled_at):
            return ApiResponse(message='Invalid schedule time', errors='সময় ঠিক নেই', status_code=422)
        if not (MIN_SCHEDULE_AHEAD <= scheduled_at - now <= MAX_SCHEDULE_AHEAD):
            return ApiResponse(message='Invalid schedule time', errors='২ মিনিট থেকে ৬০ দিনের মধ্যে সময় দিন', status_code=422)
        is_scheduled = True

    images = []
    if style == 'photo':
        # A copy: the Social Post system deletes its uploads once published.
        with post.cover_image.open('rb') as f:
            data = f.read()
        path = sps.save_upload(sps.to_jpeg(data), 'blog-cover.jpg')
        images = [{'source': 'upload', 'path': path, 'url': request.build_absolute_uri(sps.default_storage.url(path))}]

    social = SocialPost.objects.create(
        message=message, link=_blog_url(post, locale), post_type=SocialPost.TYPE_FEED,
        platforms=[SocialPost.PLATFORM_FACEBOOK], images=images,
        scheduled_at=scheduled_at, is_scheduled=is_scheduled, posted_by=request.user,
    )
    if not is_scheduled:
        sps.publish_soon()
    logger.info(f'Blog {post.pk} shared to Facebook as social post {social.id} by {request.user.email} ({style}, {locale})')
    return ApiResponse(message='Scheduled' if is_scheduled else 'Publishing', data=_serialize(social), status_code=201)
