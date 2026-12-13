# Seeds the Permission catalog for the admin "API Partners" page (Dashboard
# menu) — create/manage external partner API accounts and their credentials.
# Delete stays ADMIN-only (hardcoded in the view), same as other modules.


from django.db import migrations

NEW_PERMISSIONS = [
    ('api_partners', 'view',   'API পার্টনার', 'API Partners'),
    ('api_partners', 'create', 'API পার্টনার', 'API Partners'),
    ('api_partners', 'edit',   'API পার্টনার', 'API Partners'),
]

ACTION_LABELS = {
    'view':   ('দেখুন', 'View'),
    'create': ('তৈরি করুন', 'Create'),
    'edit':   ('সম্পাদনা', 'Edit'),
}


def add_permissions(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, label_bn, label_en in NEW_PERMISSIONS:
        action_bn, action_en = ACTION_LABELS[action]
        Permission.objects.get_or_create(
            module=module, action=action,
            defaults={'label_bn': f'{label_bn} — {action_bn}', 'label_en': f'{label_en} — {action_en}'},
        )


def remove_permissions(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, _, _ in NEW_PERMISSIONS:
        Permission.objects.filter(module=module, action=action).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0153_partner_api'),
    ]

    operations = [
        migrations.RunPython(add_permissions, remove_permissions),
    ]
