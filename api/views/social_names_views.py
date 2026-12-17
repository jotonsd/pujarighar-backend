"""Setting up and receiving the Facebook Page webhook that carries commenters' names."""
import logging

from django.conf import settings
from django.http import HttpResponse
from django.utils.crypto import constant_time_compare
from rest_framework.decorators import api_view, authentication_classes, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated

from api.models import SocialAutoReplyConfig, SocialCommenter
from api.permissions import IsAdmin
from api.services import social_names_service as sns
from api.services.social_post_service import MetaError
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)


def _serialize(cfg: SocialAutoReplyConfig) -> dict:
    return {
        'callback_url':   f'{settings.BACKEND_URL}/api/facebook/webhook/',
        'verify_token':   sns.verify_token(cfg),
        'has_app_secret': bool(cfg.webhook_app_secret),
        'last_at':        cfg.webhook_last_at.isoformat() if cfg.webhook_last_at else None,
        'last_named':     cfg.webhook_last_named,
        'names':          SocialCommenter.objects.count(),
    }


@api_view(['GET', 'PUT'])
@permission_classes([IsAuthenticated, IsAdmin])
def social_names(request):
    cfg = SocialAutoReplyConfig.get()
    if request.method == 'PUT':
        secret = str(request.data.get('app_secret') or '').strip()
        if not secret or len(secret) > 255:
            return ApiResponse(message='Invalid secret', errors='App Secret দিন', status_code=422)
        cfg.webhook_app_secret = secret
        cfg.save(update_fields=['webhook_app_secret'])
        logger.info(f'{request.user.email} set the Facebook webhook app secret')
    return ApiResponse(message='Commenter names', data=_serialize(cfg))


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdmin])
def connect_social_names(request):
    try:
        sns.connect()
    except MetaError as e:
        return ApiResponse(message='Meta refused the request', errors=str(e), status_code=502)
    except Exception as e:
        logger.error(f'Facebook webhook connect failed: {e}', exc_info=True)
        return ApiResponse(message='Could not reach Meta', errors='ফেসবুকে যুক্ত হওয়া যায়নি, আবার চেষ্টা করুন', status_code=502)
    logger.info(f'{request.user.email} connected the Facebook Page webhook')
    return ApiResponse(message='Connected', data=_serialize(SocialAutoReplyConfig.get()))


@api_view(['GET', 'POST'])
@authentication_classes([])  # Meta calls this; it is checked by token / signature instead
@permission_classes([AllowAny])
def facebook_page_webhook(request):
    cfg = SocialAutoReplyConfig.get()
    if request.method == 'GET':
        q = request.query_params
        if (q.get('hub.mode') == 'subscribe' and cfg.webhook_verify_token
                and constant_time_compare(q.get('hub.verify_token', ''), cfg.webhook_verify_token)):
            return HttpResponse(q.get('hub.challenge', ''), content_type='text/plain')
        return ApiResponse(message='Verification failed', errors='Invalid verify token', status_code=403)

    body = request.body  # before request.data, which uses up the stream
    if not sns.signed_by_meta(cfg, body, request.META.get('HTTP_X_HUB_SIGNATURE_256', '')):
        logger.warning('Facebook webhook rejected: signature mismatch')
        return ApiResponse(message='Invalid signature', errors='Unauthorized', status_code=401)
    try:
        sns.handle(request.data)
    except Exception as e:
        # Still 200: Meta repeats, and finally switches off, a webhook that keeps failing.
        logger.error(f'Facebook webhook error: {e}', exc_info=True)
    return ApiResponse(message='ok')
