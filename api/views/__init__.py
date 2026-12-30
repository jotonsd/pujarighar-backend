from .auth_views import register, login, logout, token_refresh, google_login, facebook_login, forgot_password, reset_password
from .user_views import (
    list_users, create_user, get_user, update_user, delete_user, hard_delete_user,
    activate_user, deactivate_user, change_role,
    get_me, update_me, change_password,
    list_delivery_persons, lookup_user_by_phone,
)
from .product_views import (
    list_products, create_product, get_product, get_product_by_slug, update_product, delete_product,
    scan_product, resolve_qr_code,
    add_product_image, delete_product_image, popular_by_category, get_recommended_products,
    get_similar_products, bulk_update_product_status, bulk_delete_products,
    mark_qr_printed,
)
from .category_views import (
    list_categories, create_category, get_category, update_category, delete_category,
)
from .brand_views import (
    list_brands, create_brand, get_brand, update_brand, delete_brand,
)
from .stock_views import (
    get_stock, adjust_stock, update_stock_movement, get_purchase_report, get_supplier_return_report,
    list_package_items, add_package_item, delete_package_item,
)
from .variant_views import (
    list_attribute_types, create_attribute_type, attribute_type_detail,
    list_attribute_values, create_attribute_value, attribute_value_detail,
    generate_product_variants, variant_detail,
)
from .cart_views import (
    get_cart, add_to_cart, update_cart_item,
    clear_cart, checkout, get_cart_report,
)
from .guest_views import guest_checkout
from .shipping_views import (
    list_shipping_addresses, create_shipping_address,
    update_shipping_address, delete_shipping_address,
    set_default_shipping_address,
    admin_list_user_addresses, admin_create_user_address, admin_update_user_address,
)
from .payment_views import payment_ipn, payment_success, payment_fail, payment_cancel
from .order_views import (
    list_orders, get_order, get_order_tracking, get_order_status_log, get_order_activity,
    track_by_order_number,
    confirm_order, pack_order, assign_delivery, pick_up_order, dispatch_order,
    deliver_order, partial_deliver_order, return_order, start_return_order, receive_return_order, cancel_order, pay_order, pos_create_order,
    mark_cod_paid, track_order, add_order_payment, delete_order_payment, update_shipping, detect_shipping_location, apply_discount, add_order_item, update_order_item, delete_order_item,
    waive_delivery_charge, restore_delivery_charge, change_delivery_zone, lookup_recent_order_by_phone, get_sales_report, create_exchange,
    verify_manual_payment, reject_manual_payment, send_payment_link,
    get_order_payment_info, resubmit_manual_payment,
)
from .banner_views import list_banners, list_all_banners, create_banner, update_banner, delete_banner
from .promo_popup_views import (
    get_active_promo_popup, list_all_promo_popups, create_promo_popup, update_promo_popup, delete_promo_popup,
)
from .hero_slide_views import list_hero_slides, list_all_hero_slides, create_hero_slide, update_hero_slide, delete_hero_slide
from .accounting_views import (
    list_accounts, get_account, create_account, update_account,
    list_journal_entries, get_journal_entry,
    get_ledger,
    get_trial_balance, get_profit_loss, get_sales_summary,
    get_income_report, get_expense_report,
    get_dashboard_summary, get_dashboard_ai_summary, create_manual_journal,
    get_net_profit_report,
    get_cashback_referral_report,
    get_repeat_purchase_report, get_stockout_frequency_report, get_courier_fulfillment_report,
    get_cod_vs_prepaid_report, get_promo_margin_report, get_payment_gateway_failure_report,
)
from .notification_views import list_notifications, list_all_notifications, mark_all_read, mark_one_read
from .device_token_views import register_device_token, unregister_device_token
from .promo_push_views import list_promo_pushes, send_promo_push_view
from .social_post_views import (
    social_connection_info, list_social_posts, create_social_post,
    cancel_social_post, retry_social_post, social_photo_file, sync_social_posts, delete_social_post_facebook, delete_social_post_platform,
    ads_account_info, ads_account_daily, list_social_ads, ads_search, ads_estimate, boost_social_post, social_ad_campaign_action, social_adset_update, meta_pixel_overview,
)
from .social_plan_views import (
    list_social_plan, create_social_plan, social_plan_detail, write_social_plan, approve_social_plan, clear_social_plan,
)
from .social_image_views import list_social_images, generate_social_image, suggest_image_prompts, social_image_detail, social_image_file
from .marketing_export_views import export_product_images_zip
from .discount_views import list_discounts, create_discount, bulk_create_discount, toggle_discount, update_discount, bulk_update_discount, delete_discount, bulk_delete_discount
from .review_views import (
    create_review, list_product_reviews, my_order_reviews,
    eligible_order_for_product,
    list_pending_reviews, approve_review, delete_review,
)
from .invoice_views import download_invoice, generate_pos_draft_bill
from .delivery_charge_views import get_delivery_charges, update_delivery_charges, guess_delivery_zone
from .cashback_views import list_cashback_tiers, create_cashback_tier, update_cashback_tier, delete_cashback_tier
from .supplier_views import (
    list_suppliers, create_supplier, get_supplier, update_supplier, delete_supplier,
    list_supplier_payments, create_supplier_payment, delete_supplier_payment,
)
from .partner_views import list_partners, create_partner, update_partner, delete_partner, list_partner_payments, create_partner_payment, update_partner_payment, delete_partner_payment
from .loan_views import (
    list_loan_investors, create_loan_investor, update_loan_investor, delete_loan_investor,
    list_loan_payments, create_loan_payment, delete_loan_payment,
)
from .settings_views import get_site_settings, update_site_settings
from .payment_method_views import list_payment_methods, create_payment_method, update_payment_method
from .promo_code_views import list_promo_codes, create_promo_code, update_promo_code, preview_promo_code, has_active_website_promo
from .promo_email_views import list_promo_emails, promo_email_audience, create_promo_email, resend_promo_email
from .log_views import list_log_files, get_log_file, clear_cache
from .analytics_views import (
    google_connect_url, google_callback, google_status, google_properties,
    google_select, google_disconnect, traffic_metrics, home_snapshot, sales_metrics, seo_metrics,
    pagespeed_seo, pagespeed_seo_refresh, realtime_metrics, ai_citation_check,
    play_status, play_apps, play_select, play_vitals, play_stats, play_reviews, play_review_reply,
    play_releases, play_business,
)
from .courier_views import (
    providers, update_provider, regenerate_webhook_secret, provider_logo, delivery_partners,
    provider_balance, provider_police_stations,
    send_to_courier, courier_status, courier_cod_updated, list_consignments, get_consignment,
    create_return_request, get_return_request, list_return_requests,
    list_payments, get_payment, steadfast_webhook, pathao_webhook, carrybee_webhook,
)
from .whatsapp_views import whatsapp_webhook
from .blog_views import (
    list_blog_posts, list_all_blog_posts, get_blog_post_by_slug, get_blog_post,
    create_blog_post, update_blog_post, delete_blog_post,
)
from .blog_ai_views import (
    blog_ai_generate, blog_ai_cover, blog_ai_jobs, blog_ai_job, blog_ai_job_delete, blog_ai_job_choose_cover,
)
from .blog_facebook_views import blog_facebook_info, blog_facebook_caption, blog_facebook_share
from .role_views import (
    list_roles, list_permissions, create_role, update_role, delete_role,
)
from .bayna_views import (
    create_booking as create_bayna_booking,
    list_bookings as list_bayna_bookings,
    get_booking as get_bayna_booking,
    update_booking as update_bayna_booking,
    list_my_bookings as list_my_bayna_bookings,
)
from .sms_views import (
    get_sms_settings, update_sms_settings, list_sms_logs, get_sms_stats,
    list_sms_recipients, send_bulk_sms_view,
)
from .support_views import support_chat, support_chat_add_items
from .social_names_views import social_names, connect_social_names, facebook_page_webhook  # noqa: E402
from .social_auto_reply_views import social_auto_reply, social_auto_reply_log  # noqa: E402
from .social_engagement_views import (  # noqa: E402
    list_social_comments, social_story_media, social_post_comments, suggest_comment_replies, reply_social_comment, hide_social_comment, delete_social_comment,
    social_insights, social_engagement, social_templates, social_template_detail, social_ai_caption,
)
from .ad_tools_views import (
    duplicate_ad, festivals, festival_detail, plan_boost, cancel_planned_boost,
    ab_tests, stop_ab_test, ad_watch_events,
    custom_audiences, custom_audience_delete, audience_presets, audience_preset_delete,
    product_ad_text, product_ad_create, ad_preview, ad_advice, ad_advice_apply,
    custom_ad_media, custom_ad_video, custom_ad_text, custom_ad_create,
)

from .market_demand_views import (
    market_demand, market_demand_run, market_demand_offline, market_demand_planner,
    market_keywords, market_keyword_detail, market_festivals, market_festival_detail,
    market_festivals_ai, market_demand_stop, market_festivals_month, market_festivals_month_ai,
)
