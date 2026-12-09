# Phase 3 of the UUID -> BigAutoField PK migration (see
# /Users/jotonsutradhar/.claude/plans/moonlit-riding-rainbow.md): the core
# catalog graph — Product, ProductVariant, ProductVariantValue, ProductImage,
# ProductPackageItem, StockMovement. Bigger blast radius than Phases 1/2:
# besides the FKs between these six tables themselves (ProductVariant/
# ProductImage/ProductPackageItem/StockMovement/ProductVariantValue all FK
# into Product and/or ProductVariant), three other live tables outside this
# phase's own PK set hold FK columns into Product/ProductVariant that must
# be remapped in lockstep: CartItem, SalesOrderItem, Discount, Review, and
# ProductView.
#
# Same irreversible-by-design approach as Phase 2 (see that migration's
# docstring) — no reverse_sql. Roll back via the pre-migration pg_dump, not
# `migrate` backwards.

from django.db import migrations, models


FORWARD_SQL = """
-- ── Stage 0: add every new column a table needs in ONE ALTER TABLE each ──
-- Postgres blocks a further ALTER TABLE on a relation that still has
-- pending (queued, not-yet-fired) trigger events from an earlier UPDATE in
-- the same transaction ("cannot ALTER TABLE ... because it has pending
-- trigger events") — this bites as soon as a table gets a *second*
-- ADD COLUMN-then-UPDATE cycle, independently of the deferred-FK issue
-- fixed below. Consolidating every column a table needs into one ALTER
-- TABLE, before any UPDATE touches that table, avoids the interleaving.
ALTER TABLE api_product ADD COLUMN id_new bigint;
ALTER TABLE api_productvariant ADD COLUMN id_new bigint, ADD COLUMN product_id_new bigint;
ALTER TABLE api_productvariantvalue ADD COLUMN id_new bigint, ADD COLUMN variant_id_new bigint;
ALTER TABLE api_productimage ADD COLUMN id_new bigint, ADD COLUMN product_id_new bigint;
ALTER TABLE api_productpackageitem ADD COLUMN id_new bigint, ADD COLUMN package_id_new bigint, ADD COLUMN component_id_new bigint, ADD COLUMN component_variant_id_new bigint;
ALTER TABLE api_stockmovement ADD COLUMN id_new bigint, ADD COLUMN product_id_new bigint, ADD COLUMN variant_id_new bigint;
ALTER TABLE api_cartitem ADD COLUMN product_id_new bigint, ADD COLUMN variant_id_new bigint;
ALTER TABLE api_salesorderitem ADD COLUMN product_id_new bigint, ADD COLUMN variant_id_new bigint;
ALTER TABLE api_discount ADD COLUMN product_id_new bigint;
ALTER TABLE api_review ADD COLUMN product_id_new bigint;
ALTER TABLE api_productview ADD COLUMN product_id_new bigint;

-- ── Stage 1: populate each parent's new bigint PK, deterministic order ──
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_product)
UPDATE api_product SET id_new = ordered.rn FROM ordered WHERE api_product.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_productvariant)
UPDATE api_productvariant SET id_new = ordered.rn FROM ordered WHERE api_productvariant.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY variant_id, attribute_value_id, id) AS rn FROM api_productvariantvalue)
UPDATE api_productvariantvalue SET id_new = ordered.rn FROM ordered WHERE api_productvariantvalue.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_productimage)
UPDATE api_productimage SET id_new = ordered.rn FROM ordered WHERE api_productimage.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY package_id, component_id, component_variant_id, id) AS rn FROM api_productpackageitem)
UPDATE api_productpackageitem SET id_new = ordered.rn FROM ordered WHERE api_productpackageitem.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_stockmovement)
UPDATE api_stockmovement SET id_new = ordered.rn FROM ordered WHERE api_stockmovement.id = ordered.id;

-- ── Stage 2: child FK columns — remap using each parent's old->new mapping
-- (several of these child tables are themselves one of the 6 parents above;
-- that's fine, each already got its own id_new AND its own FK *_new
-- columns added together in Stage 0) ──
UPDATE api_productvariant c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_productimage c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_productpackageitem c SET package_id_new = p.id_new FROM api_product p WHERE c.package_id = p.id;
UPDATE api_productpackageitem c SET component_id_new = p.id_new FROM api_product p WHERE c.component_id = p.id;
UPDATE api_productpackageitem c SET component_variant_id_new = p.id_new FROM api_productvariant p WHERE c.component_variant_id = p.id;
UPDATE api_productvariantvalue c SET variant_id_new = p.id_new FROM api_productvariant p WHERE c.variant_id = p.id;
UPDATE api_stockmovement c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_stockmovement c SET variant_id_new = p.id_new FROM api_productvariant p WHERE c.variant_id = p.id;
UPDATE api_cartitem c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_cartitem c SET variant_id_new = p.id_new FROM api_productvariant p WHERE c.variant_id = p.id;
UPDATE api_salesorderitem c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_salesorderitem c SET variant_id_new = p.id_new FROM api_productvariant p WHERE c.variant_id = p.id;
UPDATE api_discount c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_review c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;
UPDATE api_productview c SET product_id_new = p.id_new FROM api_product p WHERE c.product_id = p.id;

-- Deferred FK triggers queued by the UPDATEs above would otherwise block
-- the ALTER TABLE/DROP COLUMN stage below ("cannot ALTER TABLE because it
-- has pending trigger events") — see Phase 2's migration for the same fix.
SET CONSTRAINTS ALL IMMEDIATE;

-- ── Stage 3: drop FK constraints + composite unique constraints + the one
-- composite plain index that reference a column about to be dropped (a
-- single-column index/constraint is dropped automatically by DROP COLUMN;
-- a composite one is not, and blocks the drop unless removed first) ──
ALTER TABLE api_productvariant DROP CONSTRAINT api_productvariant_product_id_bd663ca3_fk_api_product_id;
ALTER TABLE api_productimage DROP CONSTRAINT api_productimage_product_id_5020b937_fk_api_product_id;
ALTER TABLE api_productpackageitem DROP CONSTRAINT api_productpackageitem_package_id_30b9c21e_fk_api_product_id;
ALTER TABLE api_productpackageitem DROP CONSTRAINT api_productpackageitem_component_id_be3d39b6_fk_api_product_id;
ALTER TABLE api_productpackageitem DROP CONSTRAINT api_productpackageit_component_variant_id_7a220b32_fk_api_produ;
ALTER TABLE api_productpackageitem DROP CONSTRAINT api_productpackageitem_package_id_component_id__14b7b6b1_uniq;
ALTER TABLE api_productvariantvalue DROP CONSTRAINT api_productvariantva_variant_id_5ee635a4_fk_api_produ;
ALTER TABLE api_productvariantvalue DROP CONSTRAINT api_productvariantvalue_variant_id_attribute_val_2f64f622_uniq;
ALTER TABLE api_stockmovement DROP CONSTRAINT api_stockmovement_product_id_86957177_fk_api_product_id;
ALTER TABLE api_stockmovement DROP CONSTRAINT api_stockmovement_variant_id_6f0f95b3_fk_api_productvariant_id;
ALTER TABLE api_cartitem DROP CONSTRAINT api_cartitem_product_id_4699c5ae_fk_api_product_id;
ALTER TABLE api_cartitem DROP CONSTRAINT api_cartitem_variant_id_61fc2ab1_fk_api_productvariant_id;
ALTER TABLE api_salesorderitem DROP CONSTRAINT api_salesorderitem_product_id_bcf54c8d_fk_api_product_id;
ALTER TABLE api_salesorderitem DROP CONSTRAINT api_salesorderitem_variant_id_5b53552e_fk_api_productvariant_id;
ALTER TABLE api_discount DROP CONSTRAINT api_discount_product_id_e20ab2ff_fk_api_product_id;
ALTER TABLE api_review DROP CONSTRAINT api_review_product_id_78d61c8d_fk_api_product_id;
ALTER TABLE api_review DROP CONSTRAINT api_review_product_id_order_id_user_id_0836e5fb_uniq;
DROP INDEX api_review_product_8eedd2_idx;
ALTER TABLE api_productview DROP CONSTRAINT api_productview_product_id_89d9c556_fk_api_product_id;

-- ── Stage 4: drop old PKs + old columns ──
ALTER TABLE api_product DROP CONSTRAINT api_product_pkey;
ALTER TABLE api_product DROP COLUMN id;
ALTER TABLE api_productvariant DROP CONSTRAINT api_productvariant_pkey;
ALTER TABLE api_productvariant DROP COLUMN id;
ALTER TABLE api_productvariant DROP COLUMN product_id;
ALTER TABLE api_productvariantvalue DROP CONSTRAINT api_productvariantvalue_pkey;
ALTER TABLE api_productvariantvalue DROP COLUMN id;
ALTER TABLE api_productvariantvalue DROP COLUMN variant_id;
ALTER TABLE api_productimage DROP CONSTRAINT api_productimage_pkey;
ALTER TABLE api_productimage DROP COLUMN id;
ALTER TABLE api_productimage DROP COLUMN product_id;
ALTER TABLE api_productpackageitem DROP CONSTRAINT api_productpackageitem_pkey;
ALTER TABLE api_productpackageitem DROP COLUMN id;
ALTER TABLE api_productpackageitem DROP COLUMN package_id;
ALTER TABLE api_productpackageitem DROP COLUMN component_id;
ALTER TABLE api_productpackageitem DROP COLUMN component_variant_id;
ALTER TABLE api_stockmovement DROP CONSTRAINT api_stockmovement_pkey;
ALTER TABLE api_stockmovement DROP COLUMN id;
ALTER TABLE api_stockmovement DROP COLUMN product_id;
ALTER TABLE api_stockmovement DROP COLUMN variant_id;
ALTER TABLE api_cartitem DROP COLUMN product_id;
ALTER TABLE api_cartitem DROP COLUMN variant_id;
ALTER TABLE api_salesorderitem DROP COLUMN product_id;
ALTER TABLE api_salesorderitem DROP COLUMN variant_id;
ALTER TABLE api_discount DROP COLUMN product_id;
ALTER TABLE api_review DROP COLUMN product_id;
ALTER TABLE api_productview DROP COLUMN product_id;

-- ── Stage 5: rename new columns into place ──
ALTER TABLE api_product RENAME COLUMN id_new TO id;
ALTER TABLE api_productvariant RENAME COLUMN id_new TO id;
ALTER TABLE api_productvariant RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_productvariantvalue RENAME COLUMN id_new TO id;
ALTER TABLE api_productvariantvalue RENAME COLUMN variant_id_new TO variant_id;
ALTER TABLE api_productimage RENAME COLUMN id_new TO id;
ALTER TABLE api_productimage RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_productpackageitem RENAME COLUMN id_new TO id;
ALTER TABLE api_productpackageitem RENAME COLUMN package_id_new TO package_id;
ALTER TABLE api_productpackageitem RENAME COLUMN component_id_new TO component_id;
ALTER TABLE api_productpackageitem RENAME COLUMN component_variant_id_new TO component_variant_id;
ALTER TABLE api_stockmovement RENAME COLUMN id_new TO id;
ALTER TABLE api_stockmovement RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_stockmovement RENAME COLUMN variant_id_new TO variant_id;
ALTER TABLE api_cartitem RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_cartitem RENAME COLUMN variant_id_new TO variant_id;
ALTER TABLE api_salesorderitem RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_salesorderitem RENAME COLUMN variant_id_new TO variant_id;
ALTER TABLE api_discount RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_review RENAME COLUMN product_id_new TO product_id;
ALTER TABLE api_productview RENAME COLUMN product_id_new TO product_id;

-- ── Stage 6: NOT NULL where the original column required it ──
ALTER TABLE api_product ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_productvariant ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_productvariant ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_productvariantvalue ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_productvariantvalue ALTER COLUMN variant_id SET NOT NULL;
ALTER TABLE api_productimage ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_productimage ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_productpackageitem ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_productpackageitem ALTER COLUMN package_id SET NOT NULL;
ALTER TABLE api_productpackageitem ALTER COLUMN component_id SET NOT NULL;
ALTER TABLE api_stockmovement ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_stockmovement ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_cartitem ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_salesorderitem ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_discount ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_review ALTER COLUMN product_id SET NOT NULL;
ALTER TABLE api_productview ALTER COLUMN product_id SET NOT NULL;

-- ── Stage 7: PK constraints + owned sequences + defaults ──
ALTER TABLE api_product ADD PRIMARY KEY (id);
CREATE SEQUENCE api_product_id_seq OWNED BY api_product.id;
SELECT setval('api_product_id_seq', COALESCE((SELECT MAX(id) FROM api_product), 0) + 1, false);
ALTER TABLE api_product ALTER COLUMN id SET DEFAULT nextval('api_product_id_seq');

ALTER TABLE api_productvariant ADD PRIMARY KEY (id);
CREATE SEQUENCE api_productvariant_id_seq OWNED BY api_productvariant.id;
SELECT setval('api_productvariant_id_seq', COALESCE((SELECT MAX(id) FROM api_productvariant), 0) + 1, false);
ALTER TABLE api_productvariant ALTER COLUMN id SET DEFAULT nextval('api_productvariant_id_seq');

ALTER TABLE api_productvariantvalue ADD PRIMARY KEY (id);
CREATE SEQUENCE api_productvariantvalue_id_seq OWNED BY api_productvariantvalue.id;
SELECT setval('api_productvariantvalue_id_seq', COALESCE((SELECT MAX(id) FROM api_productvariantvalue), 0) + 1, false);
ALTER TABLE api_productvariantvalue ALTER COLUMN id SET DEFAULT nextval('api_productvariantvalue_id_seq');

ALTER TABLE api_productimage ADD PRIMARY KEY (id);
CREATE SEQUENCE api_productimage_id_seq OWNED BY api_productimage.id;
SELECT setval('api_productimage_id_seq', COALESCE((SELECT MAX(id) FROM api_productimage), 0) + 1, false);
ALTER TABLE api_productimage ALTER COLUMN id SET DEFAULT nextval('api_productimage_id_seq');

ALTER TABLE api_productpackageitem ADD PRIMARY KEY (id);
CREATE SEQUENCE api_productpackageitem_id_seq OWNED BY api_productpackageitem.id;
SELECT setval('api_productpackageitem_id_seq', COALESCE((SELECT MAX(id) FROM api_productpackageitem), 0) + 1, false);
ALTER TABLE api_productpackageitem ALTER COLUMN id SET DEFAULT nextval('api_productpackageitem_id_seq');

ALTER TABLE api_stockmovement ADD PRIMARY KEY (id);
CREATE SEQUENCE api_stockmovement_id_seq OWNED BY api_stockmovement.id;
SELECT setval('api_stockmovement_id_seq', COALESCE((SELECT MAX(id) FROM api_stockmovement), 0) + 1, false);
ALTER TABLE api_stockmovement ALTER COLUMN id SET DEFAULT nextval('api_stockmovement_id_seq');

-- ── Stage 8: recreate FK constraints (same DEFERRABLE semantics as before) ──
ALTER TABLE api_productvariant ADD CONSTRAINT api_productvariant_product_id_bd663ca3_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productimage ADD CONSTRAINT api_productimage_product_id_5020b937_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productpackageitem ADD CONSTRAINT api_productpackageitem_package_id_30b9c21e_fk_api_product_id
    FOREIGN KEY (package_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productpackageitem ADD CONSTRAINT api_productpackageitem_component_id_be3d39b6_fk_api_product_id
    FOREIGN KEY (component_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productpackageitem ADD CONSTRAINT api_productpackageit_component_variant_id_7a220b32_fk_api_produ
    FOREIGN KEY (component_variant_id) REFERENCES api_productvariant(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productpackageitem ADD CONSTRAINT api_productpackageitem_package_id_component_id__14b7b6b1_uniq
    UNIQUE (package_id, component_id, component_variant_id);
ALTER TABLE api_productvariantvalue ADD CONSTRAINT api_productvariantva_variant_id_5ee635a4_fk_api_produ
    FOREIGN KEY (variant_id) REFERENCES api_productvariant(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productvariantvalue ADD CONSTRAINT api_productvariantvalue_variant_id_attribute_val_2f64f622_uniq
    UNIQUE (variant_id, attribute_value_id);
ALTER TABLE api_stockmovement ADD CONSTRAINT api_stockmovement_product_id_86957177_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_stockmovement ADD CONSTRAINT api_stockmovement_variant_id_6f0f95b3_fk_api_productvariant_id
    FOREIGN KEY (variant_id) REFERENCES api_productvariant(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_cartitem ADD CONSTRAINT api_cartitem_product_id_4699c5ae_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_cartitem ADD CONSTRAINT api_cartitem_variant_id_61fc2ab1_fk_api_productvariant_id
    FOREIGN KEY (variant_id) REFERENCES api_productvariant(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_salesorderitem ADD CONSTRAINT api_salesorderitem_product_id_bcf54c8d_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_salesorderitem ADD CONSTRAINT api_salesorderitem_variant_id_5b53552e_fk_api_productvariant_id
    FOREIGN KEY (variant_id) REFERENCES api_productvariant(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_discount ADD CONSTRAINT api_discount_product_id_e20ab2ff_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_review ADD CONSTRAINT api_review_product_id_78d61c8d_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_review ADD CONSTRAINT api_review_product_id_order_id_user_id_0836e5fb_uniq
    UNIQUE (product_id, order_id, user_id);
ALTER TABLE api_productview ADD CONSTRAINT api_productview_product_id_89d9c556_fk_api_product_id
    FOREIGN KEY (product_id) REFERENCES api_product(id) DEFERRABLE INITIALLY DEFERRED;

-- ── Stage 9: recreate plain indexes dropped along with the old columns ──
CREATE INDEX api_productvariant_product_id_bd663ca3 ON api_productvariant USING btree (product_id);
CREATE INDEX api_productimage_product_id_5020b937 ON api_productimage USING btree (product_id);
CREATE INDEX api_productpackageitem_package_id_30b9c21e ON api_productpackageitem USING btree (package_id);
CREATE INDEX api_productpackageitem_component_id_be3d39b6 ON api_productpackageitem USING btree (component_id);
CREATE INDEX api_productpackageitem_component_variant_id_7a220b32 ON api_productpackageitem USING btree (component_variant_id);
CREATE INDEX api_productvariantvalue_variant_id_5ee635a4 ON api_productvariantvalue USING btree (variant_id);
CREATE INDEX api_stockmovement_product_id_86957177 ON api_stockmovement USING btree (product_id);
CREATE INDEX api_stockmovement_variant_id_6f0f95b3 ON api_stockmovement USING btree (variant_id);
CREATE INDEX api_cartitem_product_id_4699c5ae ON api_cartitem USING btree (product_id);
CREATE INDEX api_cartitem_variant_id_61fc2ab1 ON api_cartitem USING btree (variant_id);
CREATE INDEX api_salesorderitem_product_id_bcf54c8d ON api_salesorderitem USING btree (product_id);
CREATE INDEX api_salesorderitem_variant_id_5b53552e ON api_salesorderitem USING btree (variant_id);
CREATE INDEX api_discount_product_id_e20ab2ff ON api_discount USING btree (product_id);
CREATE INDEX api_review_product_id_78d61c8d ON api_review USING btree (product_id);
CREATE INDEX api_review_product_8eedd2_idx ON api_review USING btree (product_id, is_approved);
CREATE INDEX api_productview_product_id_89d9c556 ON api_productview USING btree (product_id);
"""


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0147_alter_account_id_alter_brand_id_alter_category_id_and_more'),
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
                for model_name in [
                    'product', 'productimage', 'productpackageitem',
                    'productvariant', 'productvariantvalue', 'stockmovement',
                ]
            ],
        ),
    ]
