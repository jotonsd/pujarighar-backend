# Admin's new Cmd/Ctrl+K order quick-search ORs across order_number/phone/
# name/address, icontains — the other three already had a pg_trgm GIN index
# (see 0118), shipping_address_bn was the one gap, since nothing searched it
# directly until now.

import django.contrib.postgres.indexes
from django.db import migrations


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0138_default_gemini_model_to_flash_lite'),
    ]

    operations = [
        migrations.AddIndex(
            model_name='salesorder',
            index=django.contrib.postgres.indexes.GinIndex(
                fields=['shipping_address_bn'], name='shipping_address_trgm', opclasses=['gin_trgm_ops'],
            ),
        ),
    ]
