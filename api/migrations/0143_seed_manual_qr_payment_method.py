from django.db import migrations


def seed(apps, schema_editor):
    PaymentMethod = apps.get_model('api', 'PaymentMethod')
    # is_integrated=True so an admin can flip is_enabled on entirely from
    # the Settings UI (update_payment_method refuses to enable a row whose
    # is_integrated is still False) — mirrors how COD/SSLCOMMERZ were seeded
    # in 0099_seed_payment_methods.py. Starts disabled until an admin
    # uploads a QR image (as the row's logo) and turns it on.
    PaymentMethod.objects.get_or_create(
        code='MANUAL_QR',
        defaults={
            'name_bn': 'Bangla QR পেমেন্ট', 'name_en': 'Bangla QR Payment',
            'is_enabled': False, 'is_integrated': True,
            'sort_order': 5,
        },
    )


def unseed(apps, schema_editor):
    PaymentMethod = apps.get_model('api', 'PaymentMethod')
    PaymentMethod.objects.filter(code='MANUAL_QR').delete()


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0142_alter_salesorder_payment_method_and_more'),
    ]

    operations = [
        migrations.RunPython(seed, unseed),
    ]
