"""AI pictures for Social Post → AI Media, made with Agnes AI's image API.

Only the scene is made by AI. The prompt always forbids text, since image
models misspell Bengali; the admin's headline, price and logo are drawn over
the picture in the browser.

The call takes 10-60 seconds, so it runs in a background thread and the page
polls the row's status. Nothing is posted from here: the admin sends a
finished picture to the normal post form.
"""
import base64
import logging
import threading
import time
from datetime import timedelta
from io import BytesIO
from uuid import uuid4

import requests
from django.core.files.base import ContentFile
from django.db import close_old_connections, connection
from django.utils import timezone
from PIL import Image

from api.models import SiteSetting, SocialImage
from api.services.social_post_service import to_jpeg

logger = logging.getLogger(__name__)

_URL = 'https://apihub.agnes-ai.com/v1/images/generations'
_MODEL = 'agnes-image-2.5-flash'
_TIMEOUT = (10, 150)
_TRIES = 3
_RETRY_WAIT = 8
_MAX_INPUT_SIDE = 1280
# A row still GENERATING after this was interrupted (server restart).
STUCK_AFTER = timedelta(minutes=10)
MAX_PER_DAY = 50

# 4:5 is Instagram's tallest feed photo, so no 3:4 here (it would get white bars).
RATIOS = ('1:1', '9:16', '16:9')

CUSTOM = 'CUSTOM'
STYLES = {
    'PUJA_ALTAR': 'on a beautifully decorated Bengali Hindu home puja altar, marigold garlands, lit oil lamps, soft incense smoke, warm golden light',
    'FESTIVAL':   'in a festive Bengali puja celebration setting, deep red and gold colours, marigold flowers and petals, glowing diyas, warm bokeh lights',
    'STUDIO':     'in a clean professional product studio, plain soft cream background, gentle shadow, even lighting',
    'TEMPLE':     'in the courtyard of a traditional Bengali temple at sunrise, soft morning light, peaceful devotional mood',
    'OFFER':      'as a premium sale poster background, rich deep red and gold, marigold flowers around the edges, dramatic warm light, uncluttered',
    CUSTOM:       '',
}


class ImageError(Exception):
    """Shown to the admin as it is."""


def build_prompt(row: SocialImage) -> str:
    parts = []
    scene = STYLES[row.style]
    if row.product_image_id:
        parts.append('Use the product in the given photo as the main subject. Keep the product exactly the same: '
                     'same shape, proportions, colour, material and details. Do not add or remove any part of it.')
        if row.product:
            parts.append(f'The product is: {row.product.name_en or row.product.name_bn}.')
        if scene:
            parts.append(f'Place it {scene}.')
    elif scene:
        parts.append(f'A scene {scene}.')
    if row.prompt:
        parts.append(f'Instruction from the shop owner (may be in Bengali): {row.prompt}')
    if row.text_space:
        parts.append('Keep the top third of the picture calm and empty, with the subject in the lower two thirds.')
    parts.append('Realistic, high quality product photography. Absolutely no text, letters, numbers, logos or watermarks anywhere.')
    return ' '.join(parts)


def _input_photo(row: SocialImage) -> str:
    with row.product_image.image.open('rb') as f:
        img = Image.open(BytesIO(to_jpeg(f.read())))
        img.thumbnail((_MAX_INPUT_SIDE, _MAX_INPUT_SIDE))
        buf = BytesIO()
        img.save(buf, 'JPEG', quality=90)
    return 'data:image/jpeg;base64,' + base64.b64encode(buf.getvalue()).decode()


def _request(row: SocialImage, key: str) -> bytes:
    extra = {'response_format': 'url'}
    if row.product_image_id:
        extra['image'] = [_input_photo(row)]
    body = {'model': _MODEL, 'prompt': build_prompt(row), 'size': '2K', 'ratio': row.ratio, 'extra_body': extra}
    for attempt in range(_TRIES):
        if attempt:
            time.sleep(_RETRY_WAIT * attempt)
        resp = requests.post(_URL, json=body, headers={'Authorization': f'Bearer {key}'}, timeout=_TIMEOUT)
        if resp.ok:
            url = resp.json()['data'][0]['url']
            photo = requests.get(url, timeout=60)
            photo.raise_for_status()
            return photo.content
        logger.warning(f'Agnes image API {resp.status_code}: {resp.text[:300]}')
        if resp.status_code in (401, 403):
            raise ImageError('Agnes API কী কাজ করছে না — সেটিংসে কী ঠিক আছে কি না দেখুন')
        if resp.status_code != 429 and resp.status_code < 500:
            raise ImageError('AI এই নির্দেশনা নেয়নি — লেখা বদলে আবার চেষ্টা করুন')
    raise ImageError('AI সার্ভার এখন ব্যস্ত — একটু পরে আবার চেষ্টা করুন')


def generate(pk) -> None:
    row = SocialImage.objects.select_related('product', 'product_image').filter(pk=pk).first()
    if not row:
        return
    error = ''
    try:
        data = to_jpeg(_request(row, SiteSetting.get().agnes_api_key))
        # Deleted while it was being made: don't leave a file behind.
        if not SocialImage.objects.filter(pk=pk).exists():
            return
        row.image.save(f'{uuid4().hex}.jpg', ContentFile(data), save=False)
    except ImageError as e:
        error = str(e)
    except requests.RequestException as e:
        logger.warning(f'AI image {pk} failed: {e}')
        error = 'AI সার্ভার থেকে উত্তর আসেনি — আবার চেষ্টা করুন'
    except Exception as e:
        logger.error(f'AI image {pk} failed: {e}', exc_info=True)
        error = 'ছবি তৈরি করা যায়নি — আবার চেষ্টা করুন'
    SocialImage.objects.filter(pk=pk).update(
        image=row.image.name or '', error=error, updated_at=timezone.now(),
        status=SocialImage.STATUS_FAILED if error else SocialImage.STATUS_READY,
    )


def generate_soon(row: SocialImage) -> None:
    def _run():
        close_old_connections()
        try:
            generate(row.pk)
        finally:
            connection.close()
    threading.Thread(target=_run, name='social-image', daemon=True).start()


def fail_stuck() -> None:
    SocialImage.objects.filter(
        status=SocialImage.STATUS_GENERATING, created_at__lt=timezone.now() - STUCK_AFTER,
    ).update(status=SocialImage.STATUS_FAILED, error='মাঝপথে থেমে গেছে — আবার চেষ্টা করুন')
