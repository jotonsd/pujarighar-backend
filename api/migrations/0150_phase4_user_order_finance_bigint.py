# Phase 4 of the UUID -> BigAutoField PK migration (see
# /Users/jotonsutradhar/.claude/plans/moonlit-riding-rainbow.md): the
# order/commerce graph -- User, SalesOrder, SalesOrderItem, ExchangeItem,
# OrderStatusLog, PaymentTransaction, ManualPaymentProof, PendingCheckout,
# JournalEntry, JournalLine, CourierConsignment. Highest blast radius of
# any phase so far: 50 FK columns across ~30 child tables (including
# Django's own api_user_groups/api_user_user_permissions and the
# third-party token_blacklist_outstandingtoken from rest_framework_simplejwt),
# plus two self-referential FKs (SalesOrder.exchanged_from, User.referred_by).
#
# Order/finance models (everything except User) also get a legacy_uuid
# column populated from the old id before it's dropped, for support/audit
# lookups against old records -- NOT a live FK, just a historical pointer.
#
# Migrating User invalidates every existing session/JWT (the `sub` claim
# was the old UUID) -- every user, including admin, is logged out and must
# log in again. Expected, not accidental.
#
# Same irreversible-by-design approach as Phases 2/3 -- no reverse_sql.
# Roll back via the pre-migration pg_dump, not `migrate` backwards.

import uuid
from django.db import migrations, models


FORWARD_SQL = """
-- ── Stage 0: add every new column a table needs in ONE ALTER TABLE each ──
ALTER TABLE api_user ADD COLUMN id_new bigint, ADD COLUMN referred_by_id_new bigint;
ALTER TABLE api_salesorder ADD COLUMN id_new bigint, ADD COLUMN exchanged_from_id_new bigint, ADD COLUMN customer_id_new bigint, ADD COLUMN created_by_id_new bigint;
ALTER TABLE api_salesorderitem ADD COLUMN id_new bigint, ADD COLUMN order_id_new bigint;
ALTER TABLE api_exchangeitem ADD COLUMN id_new bigint, ADD COLUMN original_item_id_new bigint;
ALTER TABLE api_orderstatuslog ADD COLUMN id_new bigint, ADD COLUMN changed_by_id_new bigint, ADD COLUMN order_id_new bigint;
ALTER TABLE api_paymenttransaction ADD COLUMN id_new bigint, ADD COLUMN order_id_new bigint;
ALTER TABLE api_manualpaymentproof ADD COLUMN id_new bigint, ADD COLUMN reviewed_by_id_new bigint, ADD COLUMN order_id_new bigint;
ALTER TABLE api_pendingcheckout ADD COLUMN id_new bigint, ADD COLUMN user_id_new bigint, ADD COLUMN created_order_id_new bigint;
ALTER TABLE api_journalentry ADD COLUMN id_new bigint, ADD COLUMN created_by_id_new bigint;
ALTER TABLE api_journalline ADD COLUMN id_new bigint, ADD COLUMN journal_entry_id_new bigint;
ALTER TABLE api_courierconsignment ADD COLUMN id_new bigint, ADD COLUMN created_by_id_new bigint, ADD COLUMN order_id_new bigint;
ALTER TABLE api_baynabooking ADD COLUMN user_id_new bigint;
ALTER TABLE api_blogpost ADD COLUMN created_by_id_new bigint;
ALTER TABLE api_cart ADD COLUMN user_id_new bigint;
ALTER TABLE api_courierreturnrequest ADD COLUMN created_by_id_new bigint, ADD COLUMN consignment_id_new bigint;
ALTER TABLE api_couriertrackingevent ADD COLUMN consignment_id_new bigint;
ALTER TABLE api_deliveryassignment ADD COLUMN delivery_person_id_new bigint, ADD COLUMN order_id_new bigint;
ALTER TABLE api_deliverycharge ADD COLUMN updated_by_id_new bigint;
ALTER TABLE api_devicetoken ADD COLUMN user_id_new bigint;
ALTER TABLE api_exchange ADD COLUMN new_order_id_new bigint, ADD COLUMN created_by_id_new bigint, ADD COLUMN original_order_id_new bigint;
ALTER TABLE api_googleintegration ADD COLUMN connected_by_id_new bigint;
ALTER TABLE api_loanpayment ADD COLUMN created_by_id_new bigint;
ALTER TABLE api_notification ADD COLUMN user_id_new bigint;
ALTER TABLE api_productview ADD COLUMN user_id_new bigint;
ALTER TABLE api_profile ADD COLUMN user_id_new bigint;
ALTER TABLE api_promoemail ADD COLUMN sent_by_id_new bigint;
ALTER TABLE api_promopush ADD COLUMN sent_by_id_new bigint;
ALTER TABLE api_referralbonus ADD COLUMN order_id_new bigint, ADD COLUMN referrer_id_new bigint, ADD COLUMN referred_user_id_new bigint;
ALTER TABLE api_review ADD COLUMN order_id_new bigint, ADD COLUMN user_id_new bigint;
ALTER TABLE api_searchlog ADD COLUMN user_id_new bigint;
ALTER TABLE api_shippingaddress ADD COLUMN user_id_new bigint;
ALTER TABLE api_smslog ADD COLUMN order_id_new bigint;
ALTER TABLE api_stockmovement ADD COLUMN created_by_id_new bigint;
ALTER TABLE api_supplierpayment ADD COLUMN created_by_id_new bigint;
ALTER TABLE api_user_groups ADD COLUMN user_id_new bigint;
ALTER TABLE api_user_user_permissions ADD COLUMN user_id_new bigint;
ALTER TABLE token_blacklist_outstandingtoken ADD COLUMN user_id_new bigint;

-- ── Stage 1: populate each parent's new bigint PK, deterministic order ──
WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY date_joined, id) AS rn FROM api_user)
UPDATE api_user SET id_new = ordered.rn FROM ordered WHERE api_user.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_salesorder)
UPDATE api_salesorder SET id_new = ordered.rn FROM ordered WHERE api_salesorder.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY order_id, id) AS rn FROM api_salesorderitem)
UPDATE api_salesorderitem SET id_new = ordered.rn FROM ordered WHERE api_salesorderitem.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY exchange_id, id) AS rn FROM api_exchangeitem)
UPDATE api_exchangeitem SET id_new = ordered.rn FROM ordered WHERE api_exchangeitem.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY changed_at, id) AS rn FROM api_orderstatuslog)
UPDATE api_orderstatuslog SET id_new = ordered.rn FROM ordered WHERE api_orderstatuslog.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_paymenttransaction)
UPDATE api_paymenttransaction SET id_new = ordered.rn FROM ordered WHERE api_paymenttransaction.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_manualpaymentproof)
UPDATE api_manualpaymentproof SET id_new = ordered.rn FROM ordered WHERE api_manualpaymentproof.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_pendingcheckout)
UPDATE api_pendingcheckout SET id_new = ordered.rn FROM ordered WHERE api_pendingcheckout.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_journalentry)
UPDATE api_journalentry SET id_new = ordered.rn FROM ordered WHERE api_journalentry.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY journal_entry_id, id) AS rn FROM api_journalline)
UPDATE api_journalline SET id_new = ordered.rn FROM ordered WHERE api_journalline.id = ordered.id;

WITH ordered AS (SELECT id, ROW_NUMBER() OVER (ORDER BY created_at, id) AS rn FROM api_courierconsignment)
UPDATE api_courierconsignment SET id_new = ordered.rn FROM ordered WHERE api_courierconsignment.id = ordered.id;

-- ── Stage 2: populate every FK column's new value by joining old value to parent.id_new ──
UPDATE api_baynabooking c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_blogpost c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_cart c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_courierconsignment c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_courierconsignment c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_courierreturnrequest c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_courierreturnrequest c SET consignment_id_new = p.id_new FROM api_courierconsignment p WHERE c.consignment_id = p.id;
UPDATE api_couriertrackingevent c SET consignment_id_new = p.id_new FROM api_courierconsignment p WHERE c.consignment_id = p.id;
UPDATE api_deliveryassignment c SET delivery_person_id_new = p.id_new FROM api_user p WHERE c.delivery_person_id = p.id;
UPDATE api_deliveryassignment c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_deliverycharge c SET updated_by_id_new = p.id_new FROM api_user p WHERE c.updated_by_id = p.id;
UPDATE api_devicetoken c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_exchange c SET new_order_id_new = p.id_new FROM api_salesorder p WHERE c.new_order_id = p.id;
UPDATE api_exchange c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_exchange c SET original_order_id_new = p.id_new FROM api_salesorder p WHERE c.original_order_id = p.id;
UPDATE api_exchangeitem c SET original_item_id_new = p.id_new FROM api_salesorderitem p WHERE c.original_item_id = p.id;
UPDATE api_googleintegration c SET connected_by_id_new = p.id_new FROM api_user p WHERE c.connected_by_id = p.id;
UPDATE api_journalentry c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_journalline c SET journal_entry_id_new = p.id_new FROM api_journalentry p WHERE c.journal_entry_id = p.id;
UPDATE api_loanpayment c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_manualpaymentproof c SET reviewed_by_id_new = p.id_new FROM api_user p WHERE c.reviewed_by_id = p.id;
UPDATE api_manualpaymentproof c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_notification c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_orderstatuslog c SET changed_by_id_new = p.id_new FROM api_user p WHERE c.changed_by_id = p.id;
UPDATE api_orderstatuslog c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_paymenttransaction c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_pendingcheckout c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_pendingcheckout c SET created_order_id_new = p.id_new FROM api_salesorder p WHERE c.created_order_id = p.id;
UPDATE api_productview c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_profile c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_promoemail c SET sent_by_id_new = p.id_new FROM api_user p WHERE c.sent_by_id = p.id;
UPDATE api_promopush c SET sent_by_id_new = p.id_new FROM api_user p WHERE c.sent_by_id = p.id;
UPDATE api_referralbonus c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_referralbonus c SET referrer_id_new = p.id_new FROM api_user p WHERE c.referrer_id = p.id;
UPDATE api_referralbonus c SET referred_user_id_new = p.id_new FROM api_user p WHERE c.referred_user_id = p.id;
UPDATE api_review c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_review c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_salesorder c SET exchanged_from_id_new = p.id_new FROM api_salesorder p WHERE c.exchanged_from_id = p.id;
UPDATE api_salesorder c SET customer_id_new = p.id_new FROM api_user p WHERE c.customer_id = p.id;
UPDATE api_salesorder c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_salesorderitem c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_searchlog c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_shippingaddress c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_smslog c SET order_id_new = p.id_new FROM api_salesorder p WHERE c.order_id = p.id;
UPDATE api_stockmovement c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_supplierpayment c SET created_by_id_new = p.id_new FROM api_user p WHERE c.created_by_id = p.id;
UPDATE api_user c SET referred_by_id_new = p.id_new FROM api_user p WHERE c.referred_by_id = p.id;
UPDATE api_user_groups c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE api_user_user_permissions c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;
UPDATE token_blacklist_outstandingtoken c SET user_id_new = p.id_new FROM api_user p WHERE c.user_id = p.id;

-- ── populate legacy_uuid columns (order/finance models only) before dropping old id ──
UPDATE api_salesorder SET legacy_uuid = id;
UPDATE api_salesorderitem SET legacy_uuid = id;
UPDATE api_exchangeitem SET legacy_uuid = id;
UPDATE api_orderstatuslog SET legacy_uuid = id;
UPDATE api_paymenttransaction SET legacy_uuid = id;
UPDATE api_manualpaymentproof SET legacy_uuid = id;
UPDATE api_pendingcheckout SET legacy_uuid = id;
UPDATE api_journalentry SET legacy_uuid = id;
UPDATE api_journalline SET legacy_uuid = id;
UPDATE api_courierconsignment SET legacy_uuid = id;

SET CONSTRAINTS ALL IMMEDIATE;

-- ── Stage 3: drop old FK constraints, unique constraints, and each parent PK ──
ALTER TABLE api_baynabooking DROP CONSTRAINT api_baynabooking_user_id_0b1d4180_fk_api_user_id;
ALTER TABLE api_blogpost DROP CONSTRAINT api_blogpost_created_by_id_f1ecca53_fk_api_user_id;
ALTER TABLE api_cart DROP CONSTRAINT api_cart_user_id_79972181_fk_api_user_id;
ALTER TABLE api_courierconsignment DROP CONSTRAINT api_courierconsignment_created_by_id_85b0a6e5_fk_api_user_id;
ALTER TABLE api_courierconsignment DROP CONSTRAINT api_courierconsignment_order_id_15453d05_fk_api_salesorder_id;
ALTER TABLE api_courierreturnrequest DROP CONSTRAINT api_courierreturnrequest_created_by_id_6af38776_fk_api_user_id;
ALTER TABLE api_courierreturnrequest DROP CONSTRAINT api_courierreturnreq_consignment_id_09911761_fk_api_couri;
ALTER TABLE api_couriertrackingevent DROP CONSTRAINT api_couriertrackinge_consignment_id_c85fefb4_fk_api_couri;
ALTER TABLE api_deliveryassignment DROP CONSTRAINT api_deliveryassignme_delivery_person_id_a99234b4_fk_api_user_;
ALTER TABLE api_deliveryassignment DROP CONSTRAINT api_deliveryassignment_order_id_dc58ca55_fk_api_salesorder_id;
ALTER TABLE api_deliverycharge DROP CONSTRAINT api_deliverycharge_updated_by_id_9122c767_fk_api_user_id;
ALTER TABLE api_devicetoken DROP CONSTRAINT api_devicetoken_user_id_01d93e62_fk_api_user_id;
ALTER TABLE api_exchange DROP CONSTRAINT api_exchange_new_order_id_c402ae6b_fk_api_salesorder_id;
ALTER TABLE api_exchange DROP CONSTRAINT api_exchange_created_by_id_e0061bf3_fk_api_user_id;
ALTER TABLE api_exchange DROP CONSTRAINT api_exchange_original_order_id_1fb9371e_fk_api_salesorder_id;
ALTER TABLE api_exchangeitem DROP CONSTRAINT api_exchangeitem_original_item_id_db6383e8_fk_api_sales;
ALTER TABLE api_googleintegration DROP CONSTRAINT api_googleintegration_connected_by_id_9de05bf9_fk_api_user_id;
ALTER TABLE api_journalentry DROP CONSTRAINT api_journalentry_created_by_id_27bc058a_fk_api_user_id;
ALTER TABLE api_journalline DROP CONSTRAINT api_journalline_journal_entry_id_97461ad3_fk_api_journ;
ALTER TABLE api_loanpayment DROP CONSTRAINT api_loanpayment_created_by_id_80ea9c08_fk_api_user_id;
ALTER TABLE api_manualpaymentproof DROP CONSTRAINT api_manualpaymentproof_reviewed_by_id_0a5b378e_fk_api_user_id;
ALTER TABLE api_manualpaymentproof DROP CONSTRAINT api_manualpaymentproof_order_id_5c92ed6f_fk_api_salesorder_id;
ALTER TABLE api_notification DROP CONSTRAINT api_notification_user_id_6cede59e_fk_api_user_id;
ALTER TABLE api_orderstatuslog DROP CONSTRAINT api_orderstatuslog_changed_by_id_d358e39a_fk_api_user_id;
ALTER TABLE api_orderstatuslog DROP CONSTRAINT api_orderstatuslog_order_id_d52d9f49_fk_api_salesorder_id;
ALTER TABLE api_paymenttransaction DROP CONSTRAINT api_paymenttransaction_order_id_e8e5a318_fk_api_salesorder_id;
ALTER TABLE api_pendingcheckout DROP CONSTRAINT api_pendingcheckout_user_id_61f9447f_fk_api_user_id;
ALTER TABLE api_pendingcheckout DROP CONSTRAINT api_pendingcheckout_created_order_id_168cc227_fk_api_sales;
ALTER TABLE api_productview DROP CONSTRAINT api_productview_user_id_72ce8f4c_fk_api_user_id;
ALTER TABLE api_profile DROP CONSTRAINT api_profile_user_id_41309820_fk_api_user_id;
ALTER TABLE api_promoemail DROP CONSTRAINT api_promoemail_sent_by_id_4a1bff57_fk_api_user_id;
ALTER TABLE api_promopush DROP CONSTRAINT api_promopush_sent_by_id_435fbb75_fk_api_user_id;
ALTER TABLE api_referralbonus DROP CONSTRAINT api_referralbonus_order_id_a82d82d1_fk_api_salesorder_id;
ALTER TABLE api_referralbonus DROP CONSTRAINT api_referralbonus_referrer_id_47deb16b_fk_api_user_id;
ALTER TABLE api_referralbonus DROP CONSTRAINT api_referralbonus_referred_user_id_e216ffb8_fk_api_user_id;
ALTER TABLE api_review DROP CONSTRAINT api_review_order_id_403ff645_fk_api_salesorder_id;
ALTER TABLE api_review DROP CONSTRAINT api_review_user_id_8bf97ad4_fk_api_user_id;
ALTER TABLE api_salesorder DROP CONSTRAINT api_salesorder_exchanged_from_id_69cca87a_fk_api_salesorder_id;
ALTER TABLE api_salesorder DROP CONSTRAINT api_salesorder_customer_id_f3a75dd2_fk_api_user_id;
ALTER TABLE api_salesorder DROP CONSTRAINT api_salesorder_created_by_id_b660a2fe_fk_api_user_id;
ALTER TABLE api_salesorderitem DROP CONSTRAINT api_salesorderitem_order_id_025e0791_fk_api_salesorder_id;
ALTER TABLE api_searchlog DROP CONSTRAINT api_searchlog_user_id_b83708da_fk_api_user_id;
ALTER TABLE api_shippingaddress DROP CONSTRAINT api_shippingaddress_user_id_aab6f3a7_fk_api_user_id;
ALTER TABLE api_smslog DROP CONSTRAINT api_smslog_order_id_3e21e5d4_fk_api_salesorder_id;
ALTER TABLE api_stockmovement DROP CONSTRAINT api_stockmovement_created_by_id_9ef31483_fk_api_user_id;
ALTER TABLE api_supplierpayment DROP CONSTRAINT api_supplierpayment_created_by_id_e60e6f2e_fk_api_user_id;
ALTER TABLE api_user DROP CONSTRAINT api_user_referred_by_id_a851dc47_fk_api_user_id;
ALTER TABLE api_user_groups DROP CONSTRAINT api_user_groups_user_id_a5ff39fa_fk_api_user_id;
ALTER TABLE api_user_user_permissions DROP CONSTRAINT api_user_user_permissions_user_id_f3945d65_fk_api_user_id;
ALTER TABLE token_blacklist_outstandingtoken DROP CONSTRAINT token_blacklist_outs_user_id_83bc629a_fk_api_user_;

ALTER TABLE api_cart DROP CONSTRAINT api_cart_user_id_key;
ALTER TABLE api_profile DROP CONSTRAINT api_profile_user_id_key;
ALTER TABLE api_deliveryassignment DROP CONSTRAINT api_deliveryassignment_order_id_key;
ALTER TABLE api_user_groups DROP CONSTRAINT api_user_groups_user_id_group_id_9c7ddfb5_uniq;
ALTER TABLE api_user_user_permissions DROP CONSTRAINT api_user_user_permissions_user_id_permission_id_a06dd704_uniq;
ALTER TABLE api_paymenttransaction DROP CONSTRAINT api_paymenttransaction_order_id_key;
ALTER TABLE api_referralbonus DROP CONSTRAINT api_referralbonus_referrer_id_referred_user_id_1e63f817_uniq;
ALTER TABLE api_courierconsignment DROP CONSTRAINT api_courierconsignment_order_id_key;
ALTER TABLE api_exchange DROP CONSTRAINT api_exchange_new_order_id_key;
ALTER TABLE api_pendingcheckout DROP CONSTRAINT api_pendingcheckout_created_order_id_key;
ALTER TABLE api_manualpaymentproof DROP CONSTRAINT api_manualpaymentproof_order_id_key;
ALTER TABLE api_review DROP CONSTRAINT api_review_product_id_order_id_user_id_0836e5fb_uniq;

ALTER TABLE api_user DROP CONSTRAINT api_user_pkey;
ALTER TABLE api_salesorder DROP CONSTRAINT api_salesorder_pkey;
ALTER TABLE api_salesorderitem DROP CONSTRAINT api_salesorderitem_pkey;
ALTER TABLE api_exchangeitem DROP CONSTRAINT api_exchangeitem_pkey;
ALTER TABLE api_orderstatuslog DROP CONSTRAINT api_orderstatuslog_pkey;
ALTER TABLE api_paymenttransaction DROP CONSTRAINT api_paymenttransaction_pkey;
ALTER TABLE api_manualpaymentproof DROP CONSTRAINT api_manualpaymentproof_pkey;
ALTER TABLE api_pendingcheckout DROP CONSTRAINT api_pendingcheckout_pkey;
ALTER TABLE api_journalentry DROP CONSTRAINT api_journalentry_pkey;
ALTER TABLE api_journalline DROP CONSTRAINT api_journalline_pkey;
ALTER TABLE api_courierconsignment DROP CONSTRAINT api_courierconsignment_pkey;

-- ── Stage 4: drop old columns ──
ALTER TABLE api_user DROP COLUMN id;
ALTER TABLE api_salesorder DROP COLUMN id;
ALTER TABLE api_salesorderitem DROP COLUMN id;
ALTER TABLE api_exchangeitem DROP COLUMN id;
ALTER TABLE api_orderstatuslog DROP COLUMN id;
ALTER TABLE api_paymenttransaction DROP COLUMN id;
ALTER TABLE api_manualpaymentproof DROP COLUMN id;
ALTER TABLE api_pendingcheckout DROP COLUMN id;
ALTER TABLE api_journalentry DROP COLUMN id;
ALTER TABLE api_journalline DROP COLUMN id;
ALTER TABLE api_courierconsignment DROP COLUMN id;
ALTER TABLE api_baynabooking DROP COLUMN user_id;
ALTER TABLE api_blogpost DROP COLUMN created_by_id;
ALTER TABLE api_cart DROP COLUMN user_id;
ALTER TABLE api_courierconsignment DROP COLUMN created_by_id;
ALTER TABLE api_courierconsignment DROP COLUMN order_id;
ALTER TABLE api_courierreturnrequest DROP COLUMN created_by_id;
ALTER TABLE api_courierreturnrequest DROP COLUMN consignment_id;
ALTER TABLE api_couriertrackingevent DROP COLUMN consignment_id;
ALTER TABLE api_deliveryassignment DROP COLUMN delivery_person_id;
ALTER TABLE api_deliveryassignment DROP COLUMN order_id;
ALTER TABLE api_deliverycharge DROP COLUMN updated_by_id;
ALTER TABLE api_devicetoken DROP COLUMN user_id;
ALTER TABLE api_exchange DROP COLUMN new_order_id;
ALTER TABLE api_exchange DROP COLUMN created_by_id;
ALTER TABLE api_exchange DROP COLUMN original_order_id;
ALTER TABLE api_exchangeitem DROP COLUMN original_item_id;
ALTER TABLE api_googleintegration DROP COLUMN connected_by_id;
ALTER TABLE api_journalentry DROP COLUMN created_by_id;
ALTER TABLE api_journalline DROP COLUMN journal_entry_id;
ALTER TABLE api_loanpayment DROP COLUMN created_by_id;
ALTER TABLE api_manualpaymentproof DROP COLUMN reviewed_by_id;
ALTER TABLE api_manualpaymentproof DROP COLUMN order_id;
ALTER TABLE api_notification DROP COLUMN user_id;
ALTER TABLE api_orderstatuslog DROP COLUMN changed_by_id;
ALTER TABLE api_orderstatuslog DROP COLUMN order_id;
ALTER TABLE api_paymenttransaction DROP COLUMN order_id;
ALTER TABLE api_pendingcheckout DROP COLUMN user_id;
ALTER TABLE api_pendingcheckout DROP COLUMN created_order_id;
ALTER TABLE api_productview DROP COLUMN user_id;
ALTER TABLE api_profile DROP COLUMN user_id;
ALTER TABLE api_promoemail DROP COLUMN sent_by_id;
ALTER TABLE api_promopush DROP COLUMN sent_by_id;
ALTER TABLE api_referralbonus DROP COLUMN order_id;
ALTER TABLE api_referralbonus DROP COLUMN referrer_id;
ALTER TABLE api_referralbonus DROP COLUMN referred_user_id;
ALTER TABLE api_review DROP COLUMN order_id;
ALTER TABLE api_review DROP COLUMN user_id;
ALTER TABLE api_salesorder DROP COLUMN exchanged_from_id;
ALTER TABLE api_salesorder DROP COLUMN customer_id;
ALTER TABLE api_salesorder DROP COLUMN created_by_id;
ALTER TABLE api_salesorderitem DROP COLUMN order_id;
ALTER TABLE api_searchlog DROP COLUMN user_id;
ALTER TABLE api_shippingaddress DROP COLUMN user_id;
ALTER TABLE api_smslog DROP COLUMN order_id;
ALTER TABLE api_stockmovement DROP COLUMN created_by_id;
ALTER TABLE api_supplierpayment DROP COLUMN created_by_id;
ALTER TABLE api_user DROP COLUMN referred_by_id;
ALTER TABLE api_user_groups DROP COLUMN user_id;
ALTER TABLE api_user_user_permissions DROP COLUMN user_id;
ALTER TABLE token_blacklist_outstandingtoken DROP COLUMN user_id;

-- ── Stage 5: rename new columns into place ──
ALTER TABLE api_user RENAME COLUMN id_new TO id;
ALTER TABLE api_salesorder RENAME COLUMN id_new TO id;
ALTER TABLE api_salesorderitem RENAME COLUMN id_new TO id;
ALTER TABLE api_exchangeitem RENAME COLUMN id_new TO id;
ALTER TABLE api_orderstatuslog RENAME COLUMN id_new TO id;
ALTER TABLE api_paymenttransaction RENAME COLUMN id_new TO id;
ALTER TABLE api_manualpaymentproof RENAME COLUMN id_new TO id;
ALTER TABLE api_pendingcheckout RENAME COLUMN id_new TO id;
ALTER TABLE api_journalentry RENAME COLUMN id_new TO id;
ALTER TABLE api_journalline RENAME COLUMN id_new TO id;
ALTER TABLE api_courierconsignment RENAME COLUMN id_new TO id;
ALTER TABLE api_baynabooking RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_blogpost RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_cart RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_courierconsignment RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_courierconsignment RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_courierreturnrequest RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_courierreturnrequest RENAME COLUMN consignment_id_new TO consignment_id;
ALTER TABLE api_couriertrackingevent RENAME COLUMN consignment_id_new TO consignment_id;
ALTER TABLE api_deliveryassignment RENAME COLUMN delivery_person_id_new TO delivery_person_id;
ALTER TABLE api_deliveryassignment RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_deliverycharge RENAME COLUMN updated_by_id_new TO updated_by_id;
ALTER TABLE api_devicetoken RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_exchange RENAME COLUMN new_order_id_new TO new_order_id;
ALTER TABLE api_exchange RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_exchange RENAME COLUMN original_order_id_new TO original_order_id;
ALTER TABLE api_exchangeitem RENAME COLUMN original_item_id_new TO original_item_id;
ALTER TABLE api_googleintegration RENAME COLUMN connected_by_id_new TO connected_by_id;
ALTER TABLE api_journalentry RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_journalline RENAME COLUMN journal_entry_id_new TO journal_entry_id;
ALTER TABLE api_loanpayment RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_manualpaymentproof RENAME COLUMN reviewed_by_id_new TO reviewed_by_id;
ALTER TABLE api_manualpaymentproof RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_notification RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_orderstatuslog RENAME COLUMN changed_by_id_new TO changed_by_id;
ALTER TABLE api_orderstatuslog RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_paymenttransaction RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_pendingcheckout RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_pendingcheckout RENAME COLUMN created_order_id_new TO created_order_id;
ALTER TABLE api_productview RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_profile RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_promoemail RENAME COLUMN sent_by_id_new TO sent_by_id;
ALTER TABLE api_promopush RENAME COLUMN sent_by_id_new TO sent_by_id;
ALTER TABLE api_referralbonus RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_referralbonus RENAME COLUMN referrer_id_new TO referrer_id;
ALTER TABLE api_referralbonus RENAME COLUMN referred_user_id_new TO referred_user_id;
ALTER TABLE api_review RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_review RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_salesorder RENAME COLUMN exchanged_from_id_new TO exchanged_from_id;
ALTER TABLE api_salesorder RENAME COLUMN customer_id_new TO customer_id;
ALTER TABLE api_salesorder RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_salesorderitem RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_searchlog RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_shippingaddress RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_smslog RENAME COLUMN order_id_new TO order_id;
ALTER TABLE api_stockmovement RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_supplierpayment RENAME COLUMN created_by_id_new TO created_by_id;
ALTER TABLE api_user RENAME COLUMN referred_by_id_new TO referred_by_id;
ALTER TABLE api_user_groups RENAME COLUMN user_id_new TO user_id;
ALTER TABLE api_user_user_permissions RENAME COLUMN user_id_new TO user_id;
ALTER TABLE token_blacklist_outstandingtoken RENAME COLUMN user_id_new TO user_id;

-- ── Stage 6: NOT NULL where required ──
ALTER TABLE api_user ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_salesorder ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_salesorderitem ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_exchangeitem ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_orderstatuslog ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_paymenttransaction ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_manualpaymentproof ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_pendingcheckout ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_journalentry ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_journalline ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_courierconsignment ALTER COLUMN id SET NOT NULL;
ALTER TABLE api_cart ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE api_courierconsignment ALTER COLUMN order_id SET NOT NULL;
ALTER TABLE api_courierreturnrequest ALTER COLUMN consignment_id SET NOT NULL;
ALTER TABLE api_couriertrackingevent ALTER COLUMN consignment_id SET NOT NULL;
ALTER TABLE api_deliveryassignment ALTER COLUMN order_id SET NOT NULL;
ALTER TABLE api_exchange ALTER COLUMN new_order_id SET NOT NULL;
ALTER TABLE api_exchange ALTER COLUMN created_by_id SET NOT NULL;
ALTER TABLE api_exchange ALTER COLUMN original_order_id SET NOT NULL;
ALTER TABLE api_exchangeitem ALTER COLUMN original_item_id SET NOT NULL;
ALTER TABLE api_journalentry ALTER COLUMN created_by_id SET NOT NULL;
ALTER TABLE api_journalline ALTER COLUMN journal_entry_id SET NOT NULL;
ALTER TABLE api_loanpayment ALTER COLUMN created_by_id SET NOT NULL;
ALTER TABLE api_manualpaymentproof ALTER COLUMN order_id SET NOT NULL;
ALTER TABLE api_notification ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE api_orderstatuslog ALTER COLUMN changed_by_id SET NOT NULL;
ALTER TABLE api_orderstatuslog ALTER COLUMN order_id SET NOT NULL;
ALTER TABLE api_paymenttransaction ALTER COLUMN order_id SET NOT NULL;
ALTER TABLE api_profile ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE api_referralbonus ALTER COLUMN referrer_id SET NOT NULL;
ALTER TABLE api_referralbonus ALTER COLUMN referred_user_id SET NOT NULL;
ALTER TABLE api_review ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE api_salesorderitem ALTER COLUMN order_id SET NOT NULL;
ALTER TABLE api_shippingaddress ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE api_stockmovement ALTER COLUMN created_by_id SET NOT NULL;
ALTER TABLE api_supplierpayment ALTER COLUMN created_by_id SET NOT NULL;
ALTER TABLE api_user_groups ALTER COLUMN user_id SET NOT NULL;
ALTER TABLE api_user_user_permissions ALTER COLUMN user_id SET NOT NULL;

-- ── Stage 7: PK + sequence + default for each parent ──
ALTER TABLE api_user ADD PRIMARY KEY (id);
CREATE SEQUENCE api_user_id_seq OWNED BY api_user.id;
SELECT setval('api_user_id_seq', COALESCE((SELECT MAX(id) FROM api_user), 0) + 1, false);
ALTER TABLE api_user ALTER COLUMN id SET DEFAULT nextval('api_user_id_seq');
ALTER TABLE api_salesorder ADD PRIMARY KEY (id);
CREATE SEQUENCE api_salesorder_id_seq OWNED BY api_salesorder.id;
SELECT setval('api_salesorder_id_seq', COALESCE((SELECT MAX(id) FROM api_salesorder), 0) + 1, false);
ALTER TABLE api_salesorder ALTER COLUMN id SET DEFAULT nextval('api_salesorder_id_seq');
ALTER TABLE api_salesorderitem ADD PRIMARY KEY (id);
CREATE SEQUENCE api_salesorderitem_id_seq OWNED BY api_salesorderitem.id;
SELECT setval('api_salesorderitem_id_seq', COALESCE((SELECT MAX(id) FROM api_salesorderitem), 0) + 1, false);
ALTER TABLE api_salesorderitem ALTER COLUMN id SET DEFAULT nextval('api_salesorderitem_id_seq');
ALTER TABLE api_exchangeitem ADD PRIMARY KEY (id);
CREATE SEQUENCE api_exchangeitem_id_seq OWNED BY api_exchangeitem.id;
SELECT setval('api_exchangeitem_id_seq', COALESCE((SELECT MAX(id) FROM api_exchangeitem), 0) + 1, false);
ALTER TABLE api_exchangeitem ALTER COLUMN id SET DEFAULT nextval('api_exchangeitem_id_seq');
ALTER TABLE api_orderstatuslog ADD PRIMARY KEY (id);
CREATE SEQUENCE api_orderstatuslog_id_seq OWNED BY api_orderstatuslog.id;
SELECT setval('api_orderstatuslog_id_seq', COALESCE((SELECT MAX(id) FROM api_orderstatuslog), 0) + 1, false);
ALTER TABLE api_orderstatuslog ALTER COLUMN id SET DEFAULT nextval('api_orderstatuslog_id_seq');
ALTER TABLE api_paymenttransaction ADD PRIMARY KEY (id);
CREATE SEQUENCE api_paymenttransaction_id_seq OWNED BY api_paymenttransaction.id;
SELECT setval('api_paymenttransaction_id_seq', COALESCE((SELECT MAX(id) FROM api_paymenttransaction), 0) + 1, false);
ALTER TABLE api_paymenttransaction ALTER COLUMN id SET DEFAULT nextval('api_paymenttransaction_id_seq');
ALTER TABLE api_manualpaymentproof ADD PRIMARY KEY (id);
CREATE SEQUENCE api_manualpaymentproof_id_seq OWNED BY api_manualpaymentproof.id;
SELECT setval('api_manualpaymentproof_id_seq', COALESCE((SELECT MAX(id) FROM api_manualpaymentproof), 0) + 1, false);
ALTER TABLE api_manualpaymentproof ALTER COLUMN id SET DEFAULT nextval('api_manualpaymentproof_id_seq');
ALTER TABLE api_pendingcheckout ADD PRIMARY KEY (id);
CREATE SEQUENCE api_pendingcheckout_id_seq OWNED BY api_pendingcheckout.id;
SELECT setval('api_pendingcheckout_id_seq', COALESCE((SELECT MAX(id) FROM api_pendingcheckout), 0) + 1, false);
ALTER TABLE api_pendingcheckout ALTER COLUMN id SET DEFAULT nextval('api_pendingcheckout_id_seq');
ALTER TABLE api_journalentry ADD PRIMARY KEY (id);
CREATE SEQUENCE api_journalentry_id_seq OWNED BY api_journalentry.id;
SELECT setval('api_journalentry_id_seq', COALESCE((SELECT MAX(id) FROM api_journalentry), 0) + 1, false);
ALTER TABLE api_journalentry ALTER COLUMN id SET DEFAULT nextval('api_journalentry_id_seq');
ALTER TABLE api_journalline ADD PRIMARY KEY (id);
CREATE SEQUENCE api_journalline_id_seq OWNED BY api_journalline.id;
SELECT setval('api_journalline_id_seq', COALESCE((SELECT MAX(id) FROM api_journalline), 0) + 1, false);
ALTER TABLE api_journalline ALTER COLUMN id SET DEFAULT nextval('api_journalline_id_seq');
ALTER TABLE api_courierconsignment ADD PRIMARY KEY (id);
CREATE SEQUENCE api_courierconsignment_id_seq OWNED BY api_courierconsignment.id;
SELECT setval('api_courierconsignment_id_seq', COALESCE((SELECT MAX(id) FROM api_courierconsignment), 0) + 1, false);
ALTER TABLE api_courierconsignment ALTER COLUMN id SET DEFAULT nextval('api_courierconsignment_id_seq');

-- ── Stage 8: recreate FK constraints ──
ALTER TABLE api_baynabooking ADD CONSTRAINT api_baynabooking_user_id_0b1d4180_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_blogpost ADD CONSTRAINT api_blogpost_created_by_id_f1ecca53_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_cart ADD CONSTRAINT api_cart_user_id_79972181_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_courierconsignment ADD CONSTRAINT api_courierconsignment_created_by_id_85b0a6e5_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_courierconsignment ADD CONSTRAINT api_courierconsignment_order_id_15453d05_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_courierreturnrequest ADD CONSTRAINT api_courierreturnrequest_created_by_id_6af38776_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_courierreturnrequest ADD CONSTRAINT api_courierreturnreq_consignment_id_09911761_fk_api_couri
    FOREIGN KEY (consignment_id) REFERENCES api_courierconsignment(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_couriertrackingevent ADD CONSTRAINT api_couriertrackinge_consignment_id_c85fefb4_fk_api_couri
    FOREIGN KEY (consignment_id) REFERENCES api_courierconsignment(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_deliveryassignment ADD CONSTRAINT api_deliveryassignme_delivery_person_id_a99234b4_fk_api_user_
    FOREIGN KEY (delivery_person_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_deliveryassignment ADD CONSTRAINT api_deliveryassignment_order_id_dc58ca55_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_deliverycharge ADD CONSTRAINT api_deliverycharge_updated_by_id_9122c767_fk_api_user_id
    FOREIGN KEY (updated_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_devicetoken ADD CONSTRAINT api_devicetoken_user_id_01d93e62_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_exchange ADD CONSTRAINT api_exchange_new_order_id_c402ae6b_fk_api_salesorder_id
    FOREIGN KEY (new_order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_exchange ADD CONSTRAINT api_exchange_created_by_id_e0061bf3_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_exchange ADD CONSTRAINT api_exchange_original_order_id_1fb9371e_fk_api_salesorder_id
    FOREIGN KEY (original_order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_exchangeitem ADD CONSTRAINT api_exchangeitem_original_item_id_db6383e8_fk_api_sales
    FOREIGN KEY (original_item_id) REFERENCES api_salesorderitem(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_googleintegration ADD CONSTRAINT api_googleintegration_connected_by_id_9de05bf9_fk_api_user_id
    FOREIGN KEY (connected_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_journalentry ADD CONSTRAINT api_journalentry_created_by_id_27bc058a_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_journalline ADD CONSTRAINT api_journalline_journal_entry_id_97461ad3_fk_api_journ
    FOREIGN KEY (journal_entry_id) REFERENCES api_journalentry(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_loanpayment ADD CONSTRAINT api_loanpayment_created_by_id_80ea9c08_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_manualpaymentproof ADD CONSTRAINT api_manualpaymentproof_reviewed_by_id_0a5b378e_fk_api_user_id
    FOREIGN KEY (reviewed_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_manualpaymentproof ADD CONSTRAINT api_manualpaymentproof_order_id_5c92ed6f_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_notification ADD CONSTRAINT api_notification_user_id_6cede59e_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_orderstatuslog ADD CONSTRAINT api_orderstatuslog_changed_by_id_d358e39a_fk_api_user_id
    FOREIGN KEY (changed_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_orderstatuslog ADD CONSTRAINT api_orderstatuslog_order_id_d52d9f49_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_paymenttransaction ADD CONSTRAINT api_paymenttransaction_order_id_e8e5a318_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_pendingcheckout ADD CONSTRAINT api_pendingcheckout_user_id_61f9447f_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_pendingcheckout ADD CONSTRAINT api_pendingcheckout_created_order_id_168cc227_fk_api_sales
    FOREIGN KEY (created_order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_productview ADD CONSTRAINT api_productview_user_id_72ce8f4c_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_profile ADD CONSTRAINT api_profile_user_id_41309820_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_promoemail ADD CONSTRAINT api_promoemail_sent_by_id_4a1bff57_fk_api_user_id
    FOREIGN KEY (sent_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_promopush ADD CONSTRAINT api_promopush_sent_by_id_435fbb75_fk_api_user_id
    FOREIGN KEY (sent_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_referralbonus ADD CONSTRAINT api_referralbonus_order_id_a82d82d1_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_referralbonus ADD CONSTRAINT api_referralbonus_referrer_id_47deb16b_fk_api_user_id
    FOREIGN KEY (referrer_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_referralbonus ADD CONSTRAINT api_referralbonus_referred_user_id_e216ffb8_fk_api_user_id
    FOREIGN KEY (referred_user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_review ADD CONSTRAINT api_review_order_id_403ff645_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_review ADD CONSTRAINT api_review_user_id_8bf97ad4_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_salesorder ADD CONSTRAINT api_salesorder_exchanged_from_id_69cca87a_fk_api_salesorder_id
    FOREIGN KEY (exchanged_from_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_salesorder ADD CONSTRAINT api_salesorder_customer_id_f3a75dd2_fk_api_user_id
    FOREIGN KEY (customer_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_salesorder ADD CONSTRAINT api_salesorder_created_by_id_b660a2fe_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_salesorderitem ADD CONSTRAINT api_salesorderitem_order_id_025e0791_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_searchlog ADD CONSTRAINT api_searchlog_user_id_b83708da_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_shippingaddress ADD CONSTRAINT api_shippingaddress_user_id_aab6f3a7_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_smslog ADD CONSTRAINT api_smslog_order_id_3e21e5d4_fk_api_salesorder_id
    FOREIGN KEY (order_id) REFERENCES api_salesorder(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_stockmovement ADD CONSTRAINT api_stockmovement_created_by_id_9ef31483_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_supplierpayment ADD CONSTRAINT api_supplierpayment_created_by_id_e60e6f2e_fk_api_user_id
    FOREIGN KEY (created_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_user ADD CONSTRAINT api_user_referred_by_id_a851dc47_fk_api_user_id
    FOREIGN KEY (referred_by_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_user_groups ADD CONSTRAINT api_user_groups_user_id_a5ff39fa_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE api_user_user_permissions ADD CONSTRAINT api_user_user_permissions_user_id_f3945d65_fk_api_user_id
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;
ALTER TABLE token_blacklist_outstandingtoken ADD CONSTRAINT token_blacklist_outs_user_id_83bc629a_fk_api_user_
    FOREIGN KEY (user_id) REFERENCES api_user(id) DEFERRABLE INITIALLY DEFERRED;

-- ── Stage 8b: recreate unique constraints ──
ALTER TABLE api_cart ADD CONSTRAINT api_cart_user_id_key UNIQUE (user_id);
ALTER TABLE api_profile ADD CONSTRAINT api_profile_user_id_key UNIQUE (user_id);
ALTER TABLE api_deliveryassignment ADD CONSTRAINT api_deliveryassignment_order_id_key UNIQUE (order_id);
ALTER TABLE api_user_groups ADD CONSTRAINT api_user_groups_user_id_group_id_9c7ddfb5_uniq UNIQUE (user_id, group_id);
ALTER TABLE api_user_user_permissions ADD CONSTRAINT api_user_user_permissions_user_id_permission_id_a06dd704_uniq UNIQUE (user_id, permission_id);
ALTER TABLE api_paymenttransaction ADD CONSTRAINT api_paymenttransaction_order_id_key UNIQUE (order_id);
ALTER TABLE api_referralbonus ADD CONSTRAINT api_referralbonus_referrer_id_referred_user_id_1e63f817_uniq UNIQUE (referrer_id, referred_user_id);
ALTER TABLE api_courierconsignment ADD CONSTRAINT api_courierconsignment_order_id_key UNIQUE (order_id);
ALTER TABLE api_exchange ADD CONSTRAINT api_exchange_new_order_id_key UNIQUE (new_order_id);
ALTER TABLE api_pendingcheckout ADD CONSTRAINT api_pendingcheckout_created_order_id_key UNIQUE (created_order_id);
ALTER TABLE api_manualpaymentproof ADD CONSTRAINT api_manualpaymentproof_order_id_key UNIQUE (order_id);
ALTER TABLE api_review ADD CONSTRAINT api_review_product_id_order_id_user_id_0836e5fb_uniq UNIQUE (product_id, order_id, user_id);

-- ── Stage 9: recreate plain btree indexes ──
CREATE INDEX api_baynabooking_user_id_0b1d4180 ON api_baynabooking USING btree (user_id);
CREATE INDEX api_blogpost_created_by_id_f1ecca53 ON api_blogpost USING btree (created_by_id);
CREATE INDEX api_courierconsignment_created_by_id_85b0a6e5 ON api_courierconsignment USING btree (created_by_id);
CREATE INDEX api_courierreturnrequest_created_by_id_6af38776 ON api_courierreturnrequest USING btree (created_by_id);
CREATE INDEX api_courierreturnrequest_consignment_id_09911761 ON api_courierreturnrequest USING btree (consignment_id);
CREATE INDEX api_couriertrackingevent_consignment_id_c85fefb4 ON api_couriertrackingevent USING btree (consignment_id);
CREATE INDEX api_deliveryassignment_delivery_person_id_a99234b4 ON api_deliveryassignment USING btree (delivery_person_id);
CREATE INDEX api_deliverycharge_updated_by_id_9122c767 ON api_deliverycharge USING btree (updated_by_id);
CREATE INDEX api_devicetoken_user_id_01d93e62 ON api_devicetoken USING btree (user_id);
CREATE INDEX api_exchange_created_by_id_e0061bf3 ON api_exchange USING btree (created_by_id);
CREATE INDEX api_exchange_original_order_id_1fb9371e ON api_exchange USING btree (original_order_id);
CREATE INDEX api_exchangeitem_original_item_id_db6383e8 ON api_exchangeitem USING btree (original_item_id);
CREATE INDEX api_googleintegration_connected_by_id_9de05bf9 ON api_googleintegration USING btree (connected_by_id);
CREATE INDEX api_journalentry_created_by_id_27bc058a ON api_journalentry USING btree (created_by_id);
CREATE INDEX api_journalline_journal_entry_id_97461ad3 ON api_journalline USING btree (journal_entry_id);
CREATE INDEX api_loanpayment_created_by_id_80ea9c08 ON api_loanpayment USING btree (created_by_id);
CREATE INDEX api_manualpaymentproof_reviewed_by_id_0a5b378e ON api_manualpaymentproof USING btree (reviewed_by_id);
CREATE INDEX api_notification_user_id_6cede59e ON api_notification USING btree (user_id);
CREATE INDEX api_orderstatuslog_changed_by_id_d358e39a ON api_orderstatuslog USING btree (changed_by_id);
CREATE INDEX api_orderstatuslog_order_id_d52d9f49 ON api_orderstatuslog USING btree (order_id);
CREATE INDEX api_pendingcheckout_user_id_61f9447f ON api_pendingcheckout USING btree (user_id);
CREATE INDEX api_productview_user_id_72ce8f4c ON api_productview USING btree (user_id);
CREATE INDEX api_promoemail_sent_by_id_4a1bff57 ON api_promoemail USING btree (sent_by_id);
CREATE INDEX api_promopush_sent_by_id_435fbb75 ON api_promopush USING btree (sent_by_id);
CREATE INDEX api_referralbonus_order_id_a82d82d1 ON api_referralbonus USING btree (order_id);
CREATE INDEX api_referralbonus_referrer_id_47deb16b ON api_referralbonus USING btree (referrer_id);
CREATE INDEX api_referralbonus_referred_user_id_e216ffb8 ON api_referralbonus USING btree (referred_user_id);
CREATE INDEX api_review_order_id_403ff645 ON api_review USING btree (order_id);
CREATE INDEX api_review_user_id_8bf97ad4 ON api_review USING btree (user_id);
CREATE INDEX api_salesorder_exchanged_from_id_69cca87a ON api_salesorder USING btree (exchanged_from_id);
CREATE INDEX api_salesorder_customer_id_f3a75dd2 ON api_salesorder USING btree (customer_id);
CREATE INDEX api_salesorder_created_by_id_b660a2fe ON api_salesorder USING btree (created_by_id);
CREATE INDEX api_salesorderitem_order_id_025e0791 ON api_salesorderitem USING btree (order_id);
CREATE INDEX api_searchlog_user_id_b83708da ON api_searchlog USING btree (user_id);
CREATE INDEX api_shippingaddress_user_id_aab6f3a7 ON api_shippingaddress USING btree (user_id);
CREATE INDEX api_smslog_order_id_3e21e5d4 ON api_smslog USING btree (order_id);
CREATE INDEX api_stockmovement_created_by_id_9ef31483 ON api_stockmovement USING btree (created_by_id);
CREATE INDEX api_supplierpayment_created_by_id_e60e6f2e ON api_supplierpayment USING btree (created_by_id);
CREATE INDEX api_user_referred_by_id_a851dc47 ON api_user USING btree (referred_by_id);
CREATE INDEX api_user_groups_user_id_a5ff39fa ON api_user_groups USING btree (user_id);
CREATE INDEX api_user_user_permissions_user_id_f3945d65 ON api_user_user_permissions USING btree (user_id);
CREATE INDEX token_blacklist_outstandingtoken_user_id_83bc629a ON token_blacklist_outstandingtoken USING btree (user_id);"""


class Migration(migrations.Migration):

    dependencies = [
        ('api', '0149_reference_id_to_charfield'),
    ]

    operations = [
        migrations.AddField(
            model_name='salesorder',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='salesorderitem',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='exchangeitem',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='orderstatuslog',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='paymenttransaction',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='manualpaymentproof',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='pendingcheckout',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='journalentry',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='journalline',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.AddField(
            model_name='courierconsignment',
            name='legacy_uuid',
            field=models.UUIDField(blank=True, editable=False, null=True, unique=True),
        ),
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(sql=FORWARD_SQL, reverse_sql=None),
            ],
            state_operations=[
                migrations.AlterField(
                    model_name='user',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='salesorder',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='salesorderitem',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='exchangeitem',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='orderstatuslog',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='paymenttransaction',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='manualpaymentproof',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='pendingcheckout',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='journalentry',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='journalline',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
                migrations.AlterField(
                    model_name='courierconsignment',
                    name='id',
                    field=models.BigAutoField(primary_key=True, serialize=False),
                ),
            ],
        ),
    ]
