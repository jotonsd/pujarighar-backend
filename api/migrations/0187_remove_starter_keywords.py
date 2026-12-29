# The Market Demand analyzer now finds its keywords from real Google/YouTube
# searches (discovery step), so the hand-written starter list from 0185 goes.
# A starter keyword Google's searches already confirmed (discovery hits) is
# kept and relabelled GOOGLE, so no real search evidence is lost.
# The "what people type" lists saved so far were raw autocomplete (names,
# places, song lines) — they are cleared; the next run fills them filtered.

from django.db import migrations


def remove_starter(apps, schema_editor):
    MarketKeyword = apps.get_model('api', 'MarketKeyword')
    for k in MarketKeyword.objects.filter(source='STARTER'):
        if (k.discovery or {}).get('hits'):
            k.source = 'GOOGLE'
            k.save(update_fields=['source'])
        else:
            k.delete()
    MarketKeyword.objects.update(related_queries=[], suggest_at=None)


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0186_market_demand_discovery'),
    ]

    operations = [
        migrations.RunPython(remove_starter, migrations.RunPython.noop),
    ]
