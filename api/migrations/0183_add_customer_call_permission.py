# Seeds the Permission catalog for the admin "call customer" button (order
# list + order details): a tel: link that places the call through the
# computer's paired phone. View only; ADMIN always has it.

from django.db import migrations

NEW_PERMISSIONS = [
    ('customer_call', 'view', 'গ্রাহককে কল', 'Call Customer', 'কল বাটন', 'Call button'),
]


def add_permissions(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, label_bn, label_en, action_bn, action_en in NEW_PERMISSIONS:
        Permission.objects.get_or_create(
            module=module, action=action,
            defaults={'label_bn': f'{label_bn} — {action_bn}', 'label_en': f'{label_en} — {action_en}'},
        )


def remove_permissions(apps, schema_editor):
    Permission = apps.get_model('api', 'Permission')
    for module, action, *_ in NEW_PERMISSIONS:
        Permission.objects.filter(module=module, action=action).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0182_journal_paid_return'),
    ]

    operations = [
        migrations.RunPython(add_permissions, remove_permissions),
    ]
