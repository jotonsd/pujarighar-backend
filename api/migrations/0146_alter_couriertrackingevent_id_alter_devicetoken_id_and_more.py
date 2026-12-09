# Phase 1 of the UUID -> BigAutoField PK migration (see
# /Users/jotonsutradhar/.claude/plans/moonlit-riding-rainbow.md): leaf
# tables with zero incoming foreign keys, used as a dry run of the
# renumbering recipe before touching anything with dependents.
#
# Django can't ALTER COLUMN a live PK from uuid to bigint in place (there's
# no sane implicit cast), so each table gets: add a bigint column, populate
# it deterministically from created_at order, swap it in for the old uuid
# column, then recreate the PK constraint + an owned sequence so future
# inserts auto-increment normally.

from django.db import migrations, models


def _renumber_sql(table):
    return f"""
        ALTER TABLE {table} ADD COLUMN id_new bigint;
        WITH ordered AS (
            SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM {table}
        )
        UPDATE {table} SET id_new = ordered.rn FROM ordered WHERE {table}.id = ordered.id;
        ALTER TABLE {table} DROP CONSTRAINT {table}_pkey;
        ALTER TABLE {table} DROP COLUMN id;
        ALTER TABLE {table} RENAME COLUMN id_new TO id;
        ALTER TABLE {table} ALTER COLUMN id SET NOT NULL;
        ALTER TABLE {table} ADD PRIMARY KEY (id);
        CREATE SEQUENCE {table}_id_seq OWNED BY {table}.id;
        SELECT setval('{table}_id_seq', COALESCE((SELECT MAX(id) FROM {table}), 0) + 1, false);
        ALTER TABLE {table} ALTER COLUMN id SET DEFAULT nextval('{table}_id_seq');
    """


# Reverse direction can't restore the original UUID values (that
# information is destroyed by design — see plan's "straight renumbering,
# accepted" decision), so reversing just gives the table a fresh uuid PK
# again rather than attempting to resurrect the old ones.
def _reverse_sql(table):
    return f"""
        ALTER TABLE {table} DROP CONSTRAINT {table}_pkey;
        ALTER TABLE {table} ALTER COLUMN id DROP DEFAULT;
        DROP SEQUENCE IF EXISTS {table}_id_seq;
        ALTER TABLE {table} ALTER COLUMN id TYPE uuid USING gen_random_uuid();
        ALTER TABLE {table} ALTER COLUMN id SET DEFAULT gen_random_uuid();
        ALTER TABLE {table} ADD PRIMARY KEY (id);
    """


_TABLES = {
    'couriertrackingevent': 'api_couriertrackingevent',
    'devicetoken':          'api_devicetoken',
    'notification':         'api_notification',
    'productview':          'api_productview',
    'searchlog':            'api_searchlog',
    'smslog':               'api_smslog',
    'whatsappconversation': 'api_whatsappconversation',
}


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0145_variant_deterministic_ordering'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(sql=_renumber_sql(table), reverse_sql=_reverse_sql(table))
                for table in _TABLES.values()
            ],
            state_operations=[
                migrations.AlterField(
                    model_name=model_name,
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                )
                for model_name in _TABLES
            ],
        ),
    ]
