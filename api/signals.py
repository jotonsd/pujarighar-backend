import logging

from django.db import transaction
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver
from api.models import (
    Banner, BlogPost, HeroSlide, ProductImage, Profile, PromoPopup, SocialPost, User,
)

logger = logging.getLogger(__name__)


@receiver(post_save, sender=User)
def create_profile(sender, instance, created, **kwargs):
    if created:
        Profile.objects.create(user=instance)


# The photo field of every model whose file goes away together with its row.
_PHOTO_FIELDS = {
    ProductImage: 'image',
    Banner:       'image',
    HeroSlide:    'image',
    PromoPopup:   'image',
    BlogPost:     'cover_image',
}


def _photo_still_needed(name: str) -> bool:
    """Another row uses the same file, or a post that hasn't gone out yet links to it."""
    if any(model.objects.filter(**{field: name}).exists() for model, field in _PHOTO_FIELDS.items()):
        return True
    waiting = SocialPost.objects.filter(
        status__in=[SocialPost.STATUS_DRAFT, SocialPost.STATUS_SCHEDULED, SocialPost.STATUS_PUBLISHING],
    ).values_list('images', flat=True)
    return any((item.get('url') or '').endswith(f'/{name}') for images in waiting for item in images)


def delete_photo_file(sender, instance, **kwargs):
    """Also runs for the photos of a deleted product (cascade)."""
    photo = getattr(instance, _PHOTO_FIELDS[sender])
    if not photo:
        return
    name, storage = photo.name, photo.storage

    def remove():
        # The row is already gone: a file problem must not fail the request.
        try:
            if not _photo_still_needed(name):
                storage.delete(name)
        except Exception as e:
            logger.warning(f'Could not delete photo file {name}: {e}')

    # Only once the delete is really saved; a rolled-back delete keeps its photo.
    transaction.on_commit(remove)


for _model in _PHOTO_FIELDS:
    post_delete.connect(delete_photo_file, sender=_model, dispatch_uid=f'delete_photo_file_{_model.__name__}')
