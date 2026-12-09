# Phase 2 of the UUID -> BigAutoField PK migration (see
# /Users/jotonsutradhar/.claude/plans/moonlit-riding-rainbow.md): independent
# reference/catalog tables — Permission, Role, Brand, Category, Account,
# Discount. Unlike Phase 1's leaf tables, these have real incoming foreign
# keys (including two self-referential ones: Category.parent, Account.parent)
# that must be remapped in lockstep with each table's own renumbering, or
# every child row pointing at them would silently dangle.
#
# This is deliberately irreversible (no reverse_sql): a child table's FK
# column only ever holds the *new* bigint value once this runs, so there is
# no way back to the original UUIDs without restoring the pre-migration
# pg_dump backup. Running `migrate` backwards past this one will raise
# Django's IrreversibleError by design — that's the safety rail, not a bug.

from django.db import migrations, models


FORWARD_SQL = """
-- ── Stage 1: add + populate each parent's new bigint PK, deterministic order ──
ALTER TABLE api_permission ADD COLUMN id_new bigint;
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_permission)
UPDATE api_permission SET id_new = ordered.rn FROM ordered WHERE api_permission.id = ordered.id;

ALTER TABLE api_role ADD COLUMN id_new bigint;
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_role)
UPDATE api_role SET id_new = ordered.rn FROM ordered WHERE api_role.id = ordered.id;

ALTER TABLE api_brand ADD COLUMN id_new bigint;
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_brand)
UPDATE api_brand SET id_new = ordered.rn FROM ordered WHERE api_brand.id = ordered.id;

ALTER TABLE api_category ADD COLUMN id_new bigint;
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_category)
UPDATE api_category SET id_new = ordered.rn FROM ordered WHERE api_category.id = ordered.id;

ALTER TABLE api_account ADD COLUMN id_new bigint;
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY code) AS rn FROM api_account)
UPDATE api_account SET id_new = ordered.rn FROM ordered WHERE api_account.id = ordered.id;

ALTER TABLE api_discount ADD COLUMN id_new bigint;
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_discount)
UPDATE api_discount SET id_new = ordered.rn FROM ordered WHERE api_discount.id = ordered.id;

-- ── Stage 2: self-referential FKs — remap using the table's own old->new mapping ──
ALTER TABLE api_category ADD COLUMN parent_id_new bigint;
UPDATE api_category t SET parent_id_new = m.id_new FROM api_category m WHERE t.parent_id = m.id;

ALTER TABLE api_account ADD COLUMN parent_id_new bigint;
UPDATE api_account t SET parent_id_new = m.id_new FROM api_account m WHERE t.parent_id = m.id;

-- ── Stage 3: external child FK columns — remap using each parent's old->new mapping ──
ALTER TABLE api_user ADD COLUMN role_id_new bigint;
UPDATE api_user c SET role_id_new = p.id_new FROM api_role p WHERE c.role_id = p.id;

ALTER TABLE api_product ADD COLUMN brand_id_new bigint;
UPDATE api_product c SET brand_id_new = p.id_new FROM api_brand p WHERE c.brand_id = p.id;

ALTER TABLE api_product ADD COLUMN category_id_new bigint;
UPDATE api_product c SET category_id_new = p.id_new FROM api_category p WHERE c.category_id = p.id;

ALTER TABLE api_journalline ADD COLUMN account_id_new bigint;
UPDATE api_journalline c SET account_id_new = p.id_new FROM api_account p WHERE c.account_id = p.id;

ALTER TABLE api_role_permissions ADD COLUMN role_id_new bigint;
UPDATE api_role_permissions c SET role_id_new = p.id_new FROM api_role p WHERE c.role_id = p.id;

ALTER TABLE api_role_permissions ADD COLUMN permission_id_new bigint;
UPDATE api_role_permissions c SET permission_id_new = p.id_new FROM api_permission p WHERE c.permission_id = p.id;

-- Postgres won't let an ALTER TABLE take the lock it needs on a table that
-- still has pending deferred-constraint-trigger events queued up from the
-- UPDATEs above in this same transaction ("cannot ALTER TABLE because it
-- has pending trigger events") — forcing all deferred FK checks to run now
-- clears that before the DDL stage below.
SET CONSTRAINTS ALL IMMEDIATE;

-- ── Stage 4: drop FK constraints referencing the old uuid columns ──
ALTER TABLE api_category DROP CONSTRAINT api_category_parent_id_714127a8_fk_api_category_id;
ALTER TABLE api_account DROP CONSTRAINT api_account_parent_id_a129c6b9_fk_api_account_id;
ALTER TABLE api_user DROP CONSTRAINT api_user_role_id_0b60389b_fk_api_role_id;
ALTER TABLE api_product DROP CONSTRAINT api_product_brand_id_c4e9b7a1_fk_api_brand_id;
ALTER TABLE api_product DROP CONSTRAINT api_product_category_id_a2b9d1e7_fk_api_category_id;
ALTER TABLE api_journalline DROP CONSTRAINT api_journalline_account_id_8cbb4a68_fk_api_account_id;
ALTER TABLE api_role_permissions DROP CONSTRAINT api_role_permissions_role_id_af4358e3_fk_api_role_id;
ALTER TABLE api_role_permissions DROP CONSTRAINT api_role_permissions_permission_id_b6950ee3_fk_api_permi;
ALTER TABLE api_role_permissions DROP CONSTRAINT api_role_permissions_role_id_permission_id_40acfd15_uniq;

-- ── Stage 5/6: drop old PKs + old columns ──
ALTER TABLE api_permission DROP CONSTRAINT api_permission_pkey;
ALTER TABLE api_permission DROP COLUMN id;
ALTER TABLE api_role DROP CONSTRAINT api_role_pkey;
ALTER TABLE api_role DROP COLUMN id;
ALTER TABLE api_brand DROP CONSTRAINT api_brand_pkey;
ALTER TABLE api_brand DROP COLUMN id;
ALTER TABLE api_category DROP CONSTRAINT api_category_pkey;
ALTER TABLE api_category DROP COLUMN id;
ALTER TABLE api_category DROP COLUMN parent_id;
ALTER TABLE api_account DROP CONSTRAINT api_account_pkey;
ALTER TABLE api_account DROP COLUMN id;
ALTER TABLE api_account DROP COLUMN parent_id;
ALTER TABLE api_discount DROP CONSTRAINT api_discount_pkey;
ALTER TABLE api_discount DROP COLUMN id;
ALTER TABLE api_user DROP COLUMN role_id;
ALTER TABLE api_product DROP COLUMN brand_id;
ALTER TABLE api_product DROP COLUMN category_id;
ALTER TABLE api_journalline DROP COLUMN account_id;
ALTER TABLE api_role_permissions DROP COLUMN role_id;
ALTER TABLE api_role_permissions DROP COLUMN permission_id;

-- ── Stage 7: rename new columns into place ──
ALTER TABLE api_permission RENAME COLUMN id_new TO id;
ALTER TABLE api_role RENAME COLUMN id_new TO id;
ALTER TABLE api_brand RENAME COLUMN id_new TO id;
ALTER TABLE api_category RENAME COLUMN id_new TO id;
ALTER TABLE api_category RENAME COLUMN parent_id_new TO parent_id;
ALTER TABLE api_account RENAME COLUMN id_new TO id;
ALTER TABLE api_account RENAME COLUMN parent_id_new TO parent_id;
ALTER TABLE api_discount RENAME COLUMN id_new TO id;
ALTER TABLE api_user RENAME COLUMN role_id_new TO role_id;
ALTER TABLE api_product RENAME COLUMN brand_id_new TO brand_id;
ALTER TABLE api_product RENAME COLUMN category_id_new TO category_id;
ALTER TABLE api_journalline RENAME COLUMN account_id_new TO account_id;
ALTER TABLE api_role_permissions RENAME COLUMN role_id_new TO role_id;
ALTER TABLE api_role_permissions RENAME COLUMN permission_id_new TO permission_id;

-- ── Stage 8: NOT NULL where the original column required it ──
ALTER TABLE api_permission ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_role ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_brand ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_category ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_account ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_discount ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_user ALTER COLUMN role_id SET NOT NULL;
ALTER TABLE api_product ALTER COLUMN category_id SET NOT NULL;
ALTER TABLE api_journalline ALTER COLUMN account_id SET NOT NULL;
ALTER TABLE api_role_permissions ALTER COLUMN role_id SET NOT NULL;
ALTER TABLE api_role_permissions ALTER COLUMN permission_id SET NOT NULL;

-- ── Stage 9: PK constraints + owned sequences + defaults ──
ALTER TABLE api_permission ADD PRIMARY KEY (id);
CREATE SEQUENCE api_permission_id_seq OWNED BY api_permission.id;
SELECT setval('api_permission_id_seq', COALESCE((SELECT MAX(id) FROM api_permission), 0) + 1, false);
ALTER TABLE api_permission ALTER COLUMN id SET DEFAULT nextval('api_permission_id_seq');

ALTER TABLE api_role ADD PRIMARY KEY (id);
CREATE SEQUENCE api_role_id_seq OWNED BY api_role.id;
SELECT setval('api_role_id_seq', COALESCE((SELECT MAX(id) FROM api_role), 0) + 1, false);
ALTER TABLE api_role ALTER COLUMN id SET DEFAULT nextval('api_role_id_seq');

ALTER TABLE api_brand ADD PRIMARY KEY (id);
CREATE SEQUENCE api_brand_id_seq OWNED BY api_brand.id;
SELECT setval('api_brand_id_seq', COALESCE((SELECT MAX(id) FROM api_brand), 0) + 1, false);
ALTER TABLE api_brand ALTER COLUMN id SET DEFAULT nextval('api_brand_id_seq');

ALTER TABLE api_category ADD PRIMARY KEY (id);
CREATE SEQUENCE api_category_id_seq OWNED BY api_category.id;
SELECT setval('api_category_id_seq', COALESCE((SELECT MAX(id) FROM api_category), 0) + 1, false);
ALTER TABLE api_category ALTER COLUMN id SET DEFAULT nextval('api_category_id_seq');

ALTER TABLE api_account ADD PRIMARY KEY (id);
CREATE SEQUENCE api_account_id_seq OWNED BY api_account.id;
SELECT setval('api_account_id_seq', COALESCE((SELECT MAX(id) FROM api_account), 0) + 1, false);
ALTER TABLE api_account ALTER COLUMN id SET DEFAULT nextval('api_account_id_seq');

ALTER TABLE api_discount ADD PRIMARY KEY (id);
CREATE SEQUENCE api_discount_id_seq OWNED BY api_discount.id;
SELECT setval('api_discount_id_seq', COALESCE((SELECT MAX(id) FROM api_discount), 0) + 1, false);
ALTER TABLE api_discount ALTER COLUMN id SET DEFAULT nextval('api_discount_id_seq');

-- ── Stage 10: recreate FK constraints (same DEFERRABLE semantics as before) ──
ALTER TABLE api_category ADD CONSTRAINT api_category_parent_id_714127a8_fk_api_category_id
    FOREIGN KEY (parent_id) REFERENCES api_category(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_account ADD CONSTRAINT api_account_parent_id_a129c6b9_fk_api_account_id
    FOREIGN KEY (parent_id) REFERENCES api_account(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_user ADD CONSTRAINT api_user_role_id_0b60389b_fk_api_role_id
    FOREIGN KEY (role_id) REFERENCES api_role(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_product ADD CONSTRAINT api_product_brand_id_c4e9b7a1_fk_api_brand_id
    FOREIGN KEY (brand_id) REFERENCES api_brand(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_product ADD CONSTRAINT api_product_category_id_a2b9d1e7_fk_api_category_id
    FOREIGN KEY (category_id) REFERENCES api_category(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_journalline ADD CONSTRAINT api_journalline_account_id_8cbb4a68_fk_api_account_id
    FOREIGN KEY (account_id) REFERENCES api_account(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_role_permissions ADD CONSTRAINT api_role_permissions_role_id_af4358e3_fk_api_role_id
    FOREIGN KEY (role_id) REFERENCES api_role(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_role_permissions ADD CONSTRAINT api_role_permissions_permission_id_b6950ee3_fk_api_permi
    FOREIGN KEY (permission_id) REFERENCES api_permission(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_role_permissions ADD CONSTRAINT api_role_permissions_role_id_permission_id_40acfd15_uniq
    UNIQUE (role_id, permission_id);

-- ── Stage 11: recreate the plain btree indexes dropped along with the old columns ──
CREATE INDEX api_category_parent_id_714127a8 ON api_category USING btree (parent_id);
CREATE INDEX api_account_parent_id_a129c6b9 ON api_account USING btree (parent_id);
CREATE INDEX api_user_role_id_0b60389b ON api_user USING btree (role_id);
CREATE INDEX api_product_brand_id_c4e9b7a1 ON api_product USING btree (brand_id);
CREATE INDEX api_product_category_id_a2b9d1e7 ON api_product USING btree (category_id);
CREATE INDEX api_journalline_account_id_8cbb4a68 ON api_journalline USING btree (account_id);
CREATE INDEX api_role_permissions_role_id_af4358e3 ON api_role_permissions USING btree (role_id);
CREATE INDEX api_role_permissions_permission_id_b6950ee3 ON api_role_permissions USING btree (permission_id);
"""


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0146_alter_couriertrackingevent_id_alter_devicetoken_id_and_more'),
    ]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(sql=FORWARD_SQL, reverse_sql=None),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name=model_name,
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                )
                for model_name in ['account', 'brand', 'category', 'discount', 'permission', 'role']
            ],
        ),
    ]
