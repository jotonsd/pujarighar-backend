import logging

from rest_framework import serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated

from api.models import BlogAiJob, BlogPost, Product, SiteSetting
from api.permissions import has_permission
from api.services import blog_ai_service as svc
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)


class BlogAiJobSerializer(serializers.ModelSerializer):
    step_label = serializers.SerializerMethodField()
    post_title_bn = serializers.CharField(source='post.title_bn', read_only=True, default=None)
    post_title_en = serializers.CharField(source='post.title_en', read_only=True, default=None)
    post_cover = serializers.ImageField(source='post.cover_image', read_only=True, default=None)
    product_name_bn = serializers.CharField(source='product.name_bn', read_only=True, default=None)
    product_name_en = serializers.CharField(source='product.name_en', read_only=True, default=None)
    cover_urls = serializers.SerializerMethodField()

    class Meta:
        model = BlogAiJob
        fields = [
            'id', 'kind', 'topic', 'notes', 'status', 'step', 'step_label', 'detail', 'error', 'cover_error',
            'keywords', 'review_notes', 'geo_score', 'geo_breakdown',
            'word_count_bn', 'word_count_en', 'cover_size_kb', 'cover_urls', 'cover_choice',
            'post', 'post_title_bn', 'post_title_en', 'post_cover',
            'product', 'product_name_bn', 'product_name_en', 'created_at', 'updated_at',
        ]

    def get_cover_urls(self, obj):
        from django.core.files.storage import default_storage
        request = self.context.get('request')
        urls = []
        for path in obj.cover_options or []:
            url = default_storage.url(path)
            urls.append(request.build_absolute_uri(url) if request else url)
        return urls

    def get_step_label(self, obj):
        return svc.STEP_LABELS.get(obj.step, '')


def _ser(job, request):
    return BlogAiJobSerializer(job, context={'request': request}).data


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('blog', 'create')])
def blog_ai_generate(request):
    """Starts the full topic -> published-ready draft run in the background."""
    topic = str(request.data.get('topic', '')).strip()
    notes = str(request.data.get('notes', '')).strip()
    if len(topic) < 3:
        return ApiResponse(message='Validation failed', errors={'topic': 'বিষয় লিখুন'}, status_code=422)
    product = None
    product_id = request.data.get('product_id')
    if product_id:
        product = Product.objects.filter(pk=product_id, is_active=True).first()
        if not product:
            return ApiResponse(message='Validation failed', errors={'product_id': 'পণ্যটি পাওয়া যায়নি'}, status_code=422)
    keys = SiteSetting.get()
    if not keys.gemini_api_key and not keys.agnes_api_key:  # Agnes writes when Gemini can't
        return ApiResponse(message='Gemini API কী সেট করা নেই — সেটিংসে যোগ করুন', errors='gemini_key', status_code=400)
    svc.fail_stuck()
    if svc.used_today() >= svc.MAX_PER_DAY:
        return ApiResponse(message=f'আজকের সীমা ({svc.MAX_PER_DAY}টি) শেষ — কাল আবার চেষ্টা করুন', errors='limit', status_code=429)
    job = BlogAiJob.objects.create(
        kind=BlogAiJob.KIND_POST, topic=topic[:300], notes=notes[:2000], product=product,
        step='KEYWORDS', created_by=request.user,
    )
    svc.start(job)
    return ApiResponse(message='AI লেখা শুরু হয়েছে', data=_ser(job, request), status_code=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('blog', 'edit')])
def blog_ai_cover(request, pk):
    """(Re)makes the cover of an existing post; optional `prompt` describes the photo."""
    try:
        post = BlogPost.objects.get(pk=pk)
    except BlogPost.DoesNotExist:
        return ApiResponse(message='Blog post not found', errors='Not found', status_code=404)
    settings = SiteSetting.get()
    if not settings.agnes_api_key:
        return ApiResponse(message='Agnes API কী সেট করা নেই — সেটিংসে যোগ করুন', errors='agnes_key', status_code=400)
    prompt = str(request.data.get('prompt', '')).strip()
    if not prompt and not settings.gemini_api_key:
        return ApiResponse(message='ছবির বর্ণনা লিখুন (Gemini কী নেই)', errors={'prompt': 'required'}, status_code=422)
    svc.fail_stuck()
    if BlogAiJob.objects.filter(post=post, kind=BlogAiJob.KIND_COVER, status=BlogAiJob.STATUS_RUNNING).exists():
        return ApiResponse(message='এই পোস্টের কভার ইতিমধ্যে তৈরি হচ্ছে', errors='busy', status_code=409)
    # A post written about a product keeps using that product's real photo.
    source = BlogAiJob.objects.filter(post=post, kind=BlogAiJob.KIND_POST, product__isnull=False).first()
    job = BlogAiJob.objects.create(
        kind=BlogAiJob.KIND_COVER, post=post, product=source.product if source else None, topic=(post.title_bn or post.title_en)[:300],
        notes=prompt[:2000], step='COVER', created_by=request.user,
    )
    svc.start(job)
    return ApiResponse(message='কভার তৈরি শুরু হয়েছে', data=_ser(job, request), status_code=201)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('blog', 'view')])
def blog_ai_jobs(request):
    svc.fail_stuck()
    qs = BlogAiJob.objects.select_related('post', 'product')
    post_id = request.query_params.get('post')
    if post_id:
        qs = qs.filter(post_id=post_id)
    else:
        qs = qs.filter(kind=BlogAiJob.KIND_POST)
    jobs = qs[:15]
    return ApiResponse(
        message='AI jobs retrieved',
        data=BlogAiJobSerializer(jobs, many=True, context={'request': request}).data,
    )


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('blog', 'view')])
def blog_ai_job(request, pk):
    svc.fail_stuck()
    job = BlogAiJob.objects.select_related('post', 'product').filter(pk=pk).first()
    if not job:
        return ApiResponse(message='Not found', errors='Not found', status_code=404)
    return ApiResponse(message='AI job retrieved', data=_ser(job, request))


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('blog', 'edit')])
def blog_ai_job_choose_cover(request, pk):
    """Switch the post to another of the covers this run drew."""
    job = BlogAiJob.objects.select_related('post', 'product').filter(pk=pk).first()
    if not job or not job.post:
        return ApiResponse(message='Not found', errors='Not found', status_code=404)
    try:
        index = int(request.data.get('index'))
    except (TypeError, ValueError):
        return ApiResponse(message='Validation failed', errors={'index': 'required'}, status_code=422)
    try:
        svc.use_cover(job, index)
    except svc.BlogAiError as e:
        return ApiResponse(message=str(e), errors='not_found', status_code=422)
    except OSError:
        return ApiResponse(message='কভার ফাইলটি পাওয়া যায়নি', errors='missing', status_code=422)
    job.refresh_from_db()
    return ApiResponse(message='কভার বদলানো হয়েছে', data=_ser(job, request))


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('blog', 'create')])
def blog_ai_job_delete(_request, pk):
    """Removes the job row from the list (the post it made, if any, stays —
    with whichever cover is on it; the other options go)."""
    job = BlogAiJob.objects.filter(pk=pk).exclude(status=BlogAiJob.STATUS_RUNNING).first()
    if not job:
        return ApiResponse(message='Not found or still running', errors='Not found', status_code=404)
    svc.drop_cover_options(job)
    job.delete()
    return ApiResponse(message='Removed')
