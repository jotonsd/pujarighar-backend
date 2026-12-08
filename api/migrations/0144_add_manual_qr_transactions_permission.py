# Generated manually — seeds the Permission catalog for the new "Bangla QR
# Transactions" Finance-menu report page. View-only, same shape as the
# reports_* modules — no create/edit/delete endpoint exists for this report;
# verifying/rejecting a receipt still goes through the existing
# orders.edit-gated verify/reject-manual-payment endpoints.

from uuid import uuid4
from django.db import migrations

NEW_PERMISSIONS = [
    ('manual_qr_transactions', 'view', 'Bangla QR ট্রানজেকশন', 'Bangla QR Transactions'),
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
        ('api', '0143_seed_manual_qr_payment_method'),
    ]

    operations = [
        migrations.RunPython(add_permissions, remove_permissions),
    ]
