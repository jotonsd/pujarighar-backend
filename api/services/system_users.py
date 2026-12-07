"""Automated-actor accounts — stand in for `user` wherever a status change,
journal entry, or other audit-trailed action is triggered by something other
than a real staff member clicking a button, so the admin activity feed
(build_order_activity) correctly attributes it instead of misleadingly
picking whichever real admin account happens to be first in the DB.

One bot account per courier provider (so a Pathao/Steadfast/Carrybee webhook
shows up as that courier, not a random staff name), plus one generic "System"
account for anything automated that isn't courier-specific (e.g. an
SSLCommerz payment webhook auto-confirming a PENDING order). All live under
their own 'SYSTEM' role — deliberately NOT 'ADMIN', so they never show up in
any `role__code='ADMIN'` staff listing/notification-recipient query.
"""
from api.models import Role, User, Profile

_SYSTEM_EMAIL_DOMAIN = 'system.internal.pujarighar'


def _get_or_create_bot_user(slug: str, display_name_bn: str, display_name_en: str) -> User:
    role, _ = Role.objects.get_or_create(
        code='SYSTEM',
        defaults={'name_bn': 'সিস্টেম', 'name_en': 'System', 'is_system': True},
    )
    email = f'{slug}@{_SYSTEM_EMAIL_DOMAIN}'
    user, created = User.objects.get_or_create(
        email=email,
        defaults={'role': role, 'is_active': True},
    )
    if created:
        user.set_unusable_password()
        user.save(update_fields=['password'])
        # A post_save signal on User already created an empty Profile row —
        # fill it in rather than creating a second one.
        Profile.objects.filter(user=user).update(full_name_bn=display_name_bn, full_name_en=display_name_en)
    return user


def get_system_user() -> User:
    """Generic automated actor for anything not caused by a specific
    courier — e.g. an online payment webhook auto-confirming an order."""
    return _get_or_create_bot_user('system', 'সিস্টেম', 'System')


def get_courier_system_user(provider) -> User:
    """Per-provider automated actor — whichever courier's own webhook
    triggered this transition (Pathao/Steadfast/Carrybee/...), so the admin
    activity feed shows the real cause instead of an arbitrary admin."""
    return _get_or_create_bot_user(provider.code.lower(), provider.name, provider.name)
