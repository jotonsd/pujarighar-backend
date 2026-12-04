# Generated manually — seeds the Permission catalog for the new "Product
# Images Download" admin Marketing-menu page (bulk-select products, export
# all their images as one ZIP — for ad creatives). View-only, matching the
# other read/export-only marketing modules (hero_slider, banners, blog).

from uuid import uuid4
from django.db import migrations

NEW_PERMISSIONS = [
    ('marketing_image_export', 'view', 'পণ্যের ছবি ডাউনলোড', 'Product Images Download'),
]

ACTION_LABELS = {
    'view': ('দেখুন', 'View'),
}


def add_permissions(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, label_bn, label_en in NEW_PERMISSIONS:
        action_bn, action_en = ACTION_LABELS[action]
        Permission.objects.get_or_create(
            module=module, action=action,
            defaults={'id': uuid4(), 'label_bn': f'{label_bn} — {action_bn}', 'label_en': f'{label_en} — {action_en}'},
        )


def remove_permissions(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, _, _ in NEW_PERMISSIONS:
        Permission.objects.filter(module=module, action=action).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0135_add_net_profit_report_permission'),
    ]

    operations = [
        migrations.RunPython(add_permissions, remove_permissions),
    ]
