from django.urls import path
from . import views
from .partner_api import admin_views as api_partner_admin

urlpatterns = [
    # ─── Auth ─────────────────────────────────────────────────────────────────
    path('auth/register/',       views.register,      name='auth-register'),
    path('auth/login/',          views.login,         name='auth-login'),
    path('auth/logout/',         views.logout,        name='auth-logout'),
    path('auth/token/refresh/',  views.token_refresh, name='auth-token-refresh'),
    path('auth/google/',          views.google_login,   name='auth-google'),
    path('auth/facebook/',        views.facebook_login, name='auth-facebook'),
    path('auth/forgot-password/', views.forgot_password, name='auth-forgot-password'),
    path('auth/reset-password/',  views.reset_password,  name='auth-reset-password'),

    # ─── Users ────────────────────────────────────────────────────────────────
    path('users/',                         views.list_users,           name='user-list'),
    path('users/me/',                      views.get_me,               name='user-me'),
    path('users/me/update/',               views.update_me,            name='user-me-update'),
    path('users/me/change-password/',      views.change_password,      name='user-change-password'),
    path('users/delivery-persons/',        views.list_delivery_persons,  name='delivery-persons'),
    path('users/lookup-by-phone/',         views.lookup_user_by_phone,   name='user-lookup-phone'),
    path('users/create/',                  views.create_user,          name='user-create'),
    path('users/<int:pk>/',               views.get_user,             name='user-detail'),
    path('users/<int:pk>/update/',        views.update_user,          name='user-update'),
    path('users/<int:pk>/delete/',        views.delete_user,          name='user-delete'),
    path('users/<int:pk>/hard-delete/',   views.hard_delete_user,     name='user-hard-delete'),
    path('users/<int:pk>/activate/',      views.activate_user,        name='user-activate'),
    path('users/<int:pk>/deactivate/',    views.deactivate_user,      name='user-deactivate'),
    path('users/<int:pk>/change-role/',   views.change_role,          name='user-change-role'),

    # ─── Categories ───────────────────────────────────────────────────────────
    path('categories/',             views.list_categories,  name='category-list'),
    path('categories/create/',      views.create_category,  name='category-create'),
    path('categories/<int:pk>/',   views.get_category,     name='category-detail'),
    path('categories/<int:pk>/update/', views.update_category, name='category-update'),
    path('categories/<int:pk>/delete/', views.delete_category, name='category-delete'),

    # ─── Brands ───────────────────────────────────────────────────────────────
    path('brands/',                      views.list_brands,   name='brand-list'),
    path('brands/create/',               views.create_brand,  name='brand-create'),
    path('brands/<int:pk>/',            views.get_brand,     name='brand-detail'),
    path('brands/<int:pk>/update/',     views.update_brand,  name='brand-update'),
    path('brands/<int:pk>/delete/',     views.delete_brand,  name='brand-delete'),

    # ─── Products ─────────────────────────────────────────────────────────────
    path('products/',                          views.list_products,         name='product-list'),
    path('products/create/',                   views.create_product,        name='product-create'),
    path('products/popular-by-category/',      views.popular_by_category,   name='popular-by-category'),
    path('products/recommended/',              views.get_recommended_products, name='product-recommended'),
    path('products/<int:pk>/similar/',        views.get_similar_products,  name='product-similar'),
    path('products/<int:pk>/',                views.get_product,           name='product-detail'),
    path('products/slug/<slug:slug>/',         views.get_product_by_slug,   name='product-detail-by-slug'),
    path('products/scan/',                     views.scan_product,          name='product-scan'),
    path('products/resolve-qr/',                views.resolve_qr_code,       name='product-resolve-qr'),
    path('products/<int:pk>/update/', views.update_product, name='product-update'),
    path('products/<int:pk>/delete/', views.delete_product, name='product-delete'),
    path('products/bulk-status/', views.bulk_update_product_status, name='product-bulk-status'),
    path('products/bulk-delete/', views.bulk_delete_products, name='product-bulk-delete'),
    path('products/qr/mark-printed/', views.mark_qr_printed, name='product-qr-mark-printed'),
    path('products/<int:pk>/images/', views.add_product_image, name='product-image-add'),
    path('products/<int:pk>/images/<int:image_id>/', views.delete_product_image, name='product-image-delete'),

    # ─── Stock ────────────────────────────────────────────────────────────────
    path('products/<int:pk>/stock/',          views.get_stock,          name='product-stock'),
    path('products/<int:pk>/stock/adjust/',   views.adjust_stock,       name='stock-adjust'),
    path('products/<int:pk>/stock/<int:movement_id>/update/', views.update_stock_movement, name='stock-movement-update'),
    path('reports/purchases/',                 views.get_purchase_report,        name='purchase-report'),
    path('reports/supplier-returns/',          views.get_supplier_return_report, name='supplier-return-report'),
    path('reports/income/',                    views.get_income_report,          name='income-report'),
    path('reports/expenses/',                  views.get_expense_report,         name='expense-report'),
    path('reports/sales/',                     views.get_sales_report,           name='sales-report'),
    path('reports/net-profit/',                views.get_net_profit_report,      name='net-profit-report'),
    path('reports/cashback-referral/',         views.get_cashback_referral_report, name='cashback-referral-report'),
    path('reports/operations/repeat-purchase/',      views.get_repeat_purchase_report,        name='ops-repeat-purchase'),
    path('reports/operations/stockout-frequency/',   views.get_stockout_frequency_report,      name='ops-stockout-frequency'),
    path('reports/operations/courier-fulfillment/',  views.get_courier_fulfillment_report,     name='ops-courier-fulfillment'),
    path('reports/operations/cod-vs-prepaid/',       views.get_cod_vs_prepaid_report,          name='ops-cod-vs-prepaid'),
    path('reports/operations/promo-margin/',         views.get_promo_margin_report,            name='ops-promo-margin'),
    path('reports/operations/payment-failures/',     views.get_payment_gateway_failure_report, name='ops-payment-failures'),
    path('reports/carts/',                     views.get_cart_report,            name='cart-report'),
    path('products/<int:pk>/package-items/',  views.list_package_items, name='package-items'),
    path('products/<int:pk>/package-items/add/', views.add_package_item, name='package-item-add'),
    path('products/<int:pk>/package-items/<int:item_id>/delete/', views.delete_package_item, name='package-item-delete'),

    # ─── Variants / attribute library ───────────────────────────────────────────
    path('attribute-types/',                   views.list_attribute_types,    name='attribute-type-list'),
    path('attribute-types/create/',            views.create_attribute_type,   name='attribute-type-create'),
    path('attribute-types/<uuid:pk>/',         views.attribute_type_detail,   name='attribute-type-detail'),
    path('attribute-values/',                  views.list_attribute_values,   name='attribute-value-list'),
    path('attribute-values/create/',           views.create_attribute_value,  name='attribute-value-create'),
    path('attribute-values/<uuid:pk>/',        views.attribute_value_detail,  name='attribute-value-detail'),
    path('products/<int:pk>/variants/generate/', views.generate_product_variants, name='product-variants-generate'),
    path('products/<int:pk>/variants/<int:variant_id>/', views.variant_detail, name='product-variant-detail'),

    # ─── Shipping Addresses ───────────────────────────────────────────────────
    path('shipping-addresses/',                        views.list_shipping_addresses,      name='shipping-address-list'),
    path('shipping-addresses/create/',                 views.create_shipping_address,      name='shipping-address-create'),
    path('shipping-addresses/<uuid:pk>/update/',       views.update_shipping_address,      name='shipping-address-update'),
    path('shipping-addresses/<uuid:pk>/delete/',       views.delete_shipping_address,      name='shipping-address-delete'),
    path('shipping-addresses/<uuid:pk>/set-default/',  views.set_default_shipping_address, name='shipping-address-set-default'),
    path('users/<int:user_id>/shipping-addresses/',                    views.admin_list_user_addresses,   name='admin-user-address-list'),
    path('users/<int:user_id>/shipping-addresses/create/',             views.admin_create_user_address,   name='admin-user-address-create'),
    path('users/<int:user_id>/shipping-addresses/<uuid:pk>/update/',   views.admin_update_user_address,   name='admin-user-address-update'),

    # ─── Cart ─────────────────────────────────────────────────────────────────
    path('cart/',                          views.get_cart,        name='cart'),
    path('cart/items/',                    views.add_to_cart,     name='cart-item-add'),
    path('cart/items/<uuid:item_id>/',     views.update_cart_item, name='cart-item-detail'),
    path('cart/clear/',                    views.clear_cart,      name='cart-clear'),
    path('cart/checkout/',                 views.checkout,        name='cart-checkout'),
    path('cart/guest-checkout/',           views.guest_checkout,  name='guest-checkout'),

    # ─── Payments (SSLCommerz callbacks) ─────────────────────────────────────
    path('payments/ipn/',     views.payment_ipn,     name='payment-ipn'),
    path('payments/success/', views.payment_success, name='payment-success'),
    path('payments/fail/',    views.payment_fail,    name='payment-fail'),
    path('payments/cancel/',  views.payment_cancel,  name='payment-cancel'),

    # ─── Orders ───────────────────────────────────────────────────────────────
    path('orders/track/',                          views.track_by_order_number, name='order-track-public'),
    path('orders/pos-create/',                   views.pos_create_order,   name='pos-create-order'),
    path('orders/lookup-by-phone/',              views.lookup_recent_order_by_phone, name='order-lookup-by-phone'),
    path('orders/pos-draft-bill/',               views.generate_pos_draft_bill, name='pos-draft-bill'),
    path('orders/',                              views.list_orders,        name='order-list'),
    path('orders/<str:pk>/',                    views.get_order,          name='order-detail'),
    path('orders/<str:pk>/tracking/',           views.get_order_tracking, name='order-tracking'),
    path('orders/<str:pk>/status-log/',         views.get_order_status_log, name='order-status-log'),
    path('orders/<str:pk>/activity/',           views.get_order_activity,   name='order-activity'),
    path('orders/<str:pk>/confirm/',            views.confirm_order,      name='order-confirm'),
    path('orders/<str:pk>/pack/',               views.pack_order,         name='order-pack'),
    path('orders/<str:pk>/assign-delivery/',    views.assign_delivery,    name='order-assign-delivery'),
    path('orders/<str:pk>/pick-up/',            views.pick_up_order,      name='order-pick-up'),
    path('orders/<str:pk>/dispatch/',           views.dispatch_order,     name='order-dispatch'),
    path('orders/<str:pk>/deliver/',            views.deliver_order,      name='order-deliver'),
    path('orders/<str:pk>/partial-deliver/',    views.partial_deliver_order, name='order-partial-deliver'),
    path('orders/<str:pk>/return/',             views.return_order,       name='order-return'),
    path('orders/<str:pk>/cancel/',             views.cancel_order,       name='order-cancel'),
    path('orders/<str:pk>/pay/',                views.pay_order,          name='order-pay'),
    path('orders/<str:pk>/mark-cod-paid/',      views.mark_cod_paid,      name='order-mark-cod-paid'),
    path('orders/<str:pk>/verify-manual-payment/', views.verify_manual_payment, name='order-verify-manual-payment'),
    path('orders/<str:pk>/reject-manual-payment/', views.reject_manual_payment, name='order-reject-manual-payment'),
    path('orders/<str:pk>/send-payment-link/',  views.send_payment_link,  name='order-send-payment-link'),
    path('orders/<str:pk>/payment-info/',       views.get_order_payment_info, name='order-payment-info'),
    path('orders/<str:pk>/resubmit-manual-payment/', views.resubmit_manual_payment, name='order-resubmit-manual-payment'),
    path('orders/<str:pk>/apply-discount/',     views.apply_discount,     name='order-apply-discount'),
    path('orders/<str:pk>/waive-delivery/',     views.waive_delivery_charge, name='order-waive-delivery'),
    path('orders/<str:pk>/restore-delivery/',   views.restore_delivery_charge, name='order-restore-delivery'),
    path('orders/<str:pk>/change-delivery-zone/', views.change_delivery_zone, name='order-change-delivery-zone'),
    path('orders/<str:pk>/exchange/',           views.create_exchange,    name='order-create-exchange'),
    path('orders/<str:pk>/courier/send/',       views.send_to_courier,    name='order-courier-send'),
    path('orders/<str:pk>/courier/status/',     views.courier_status,     name='order-courier-status'),
    path('orders/<str:pk>/update-shipping/',   views.update_shipping,    name='order-update-shipping'),
    path('orders/<str:pk>/detect-shipping-location/', views.detect_shipping_location, name='order-detect-shipping-location'),
    path('orders/<str:pk>/items/add/',                   views.add_order_item,    name='order-item-add'),
    path('orders/<str:pk>/items/<int:item_id>/update/', views.update_order_item, name='order-item-update'),
    path('orders/<str:pk>/items/<int:item_id>/delete/', views.delete_order_item, name='order-item-delete'),
    path('orders/<str:pk>/invoice/',            views.download_invoice,   name='order-invoice'),

    # ─── Suppliers ────────────────────────────────────────────────────────────
    path('suppliers/',                                              views.list_suppliers,           name='supplier-list'),
    path('suppliers/create/',                                       views.create_supplier,          name='supplier-create'),
    path('suppliers/<uuid:pk>/',                                    views.get_supplier,             name='supplier-detail'),
    path('suppliers/<uuid:pk>/update/',                             views.update_supplier,          name='supplier-update'),
    path('suppliers/<uuid:pk>/delete/',                             views.delete_supplier,          name='supplier-delete'),
    path('suppliers/<uuid:pk>/payments/',                           views.list_supplier_payments,   name='supplier-payment-list'),
    path('suppliers/<uuid:pk>/payments/create/',                    views.create_supplier_payment,  name='supplier-payment-create'),
    path('suppliers/<uuid:pk>/payments/<uuid:payment_pk>/delete/',  views.delete_supplier_payment,  name='supplier-payment-delete'),

    # ─── Partners ─────────────────────────────────────────────────────────────
    # Admin: partner API accounts (Dashboard → API Partners)
    path('api-partners/',                               api_partner_admin.list_api_partners,             name='api-partner-list'),
    path('api-partners/create/',                        api_partner_admin.create_api_partner,            name='api-partner-create'),
    path('api-partners/<uuid:pk>/update/',              api_partner_admin.update_api_partner,            name='api-partner-update'),
    path('api-partners/<uuid:pk>/reset-secret/',        api_partner_admin.reset_api_partner_secret,      name='api-partner-reset-secret'),
    path('api-partners/<uuid:pk>/reset-credentials/',   api_partner_admin.reset_api_partner_credentials, name='api-partner-reset-credentials'),
    path('api-partners/<uuid:pk>/reset-password/',      api_partner_admin.reset_api_partner_password,    name='api-partner-reset-password'),
    path('api-partners/<uuid:pk>/delete/',              api_partner_admin.delete_api_partner,            name='api-partner-delete'),
    path('api-partners/<uuid:pk>/commission/',          api_partner_admin.api_partner_commission,        name='api-partner-commission'),
    path('api-partners/<uuid:pk>/payouts/create/',      api_partner_admin.create_api_partner_payout,     name='api-partner-payout-create'),
    path('api-partners/<uuid:pk>/payouts/<uuid:payout_pk>/delete/', api_partner_admin.delete_api_partner_payout, name='api-partner-payout-delete'),
    path('partners/',                                                       views.list_partners,           name='partner-list'),
    path('partners/create/',                                                views.create_partner,          name='partner-create'),
    path('partners/<uuid:pk>/update/',                                      views.update_partner,          name='partner-update'),
    path('partners/<uuid:pk>/delete/',                                      views.delete_partner,          name='partner-delete'),
    path('partners/<uuid:pk>/payments/',                                    views.list_partner_payments,   name='partner-payment-list'),
    path('partners/<uuid:pk>/payments/create/',                             views.create_partner_payment,  name='partner-payment-create'),
    path('partners/<uuid:pk>/payments/<uuid:payment_pk>/update/',           views.update_partner_payment,  name='partner-payment-update'),
    path('partners/<uuid:pk>/payments/<uuid:payment_pk>/delete/',           views.delete_partner_payment,  name='partner-payment-delete'),

    # ─── Loan Investors ───────────────────────────────────────────────────────
    path('loans/',                                                          views.list_loan_investors,     name='loan-list'),
    path('loans/create/',                                                   views.create_loan_investor,    name='loan-create'),
    path('loans/<uuid:pk>/update/',                                         views.update_loan_investor,    name='loan-update'),
    path('loans/<uuid:pk>/delete/',                                         views.delete_loan_investor,    name='loan-delete'),
    path('loans/<uuid:pk>/payments/',                                       views.list_loan_payments,      name='loan-payment-list'),
    path('loans/<uuid:pk>/payments/create/',                                views.create_loan_payment,     name='loan-payment-create'),
    path('loans/<uuid:pk>/payments/<uuid:payment_pk>/delete/',              views.delete_loan_payment,     name='loan-payment-delete'),

    # ─── Accounting ───────────────────────────────────────────────────────────
    path('accounting/accounts/',                      views.list_accounts,         name='account-list'),
    path('accounting/accounts/create/',                views.create_account,        name='account-create'),
    path('accounting/accounts/<int:pk>/',             views.get_account,           name='account-detail'),
    path('accounting/accounts/<int:pk>/update/',      views.update_account,        name='account-update'),
    path('accounting/journal-entries/',                views.list_journal_entries,  name='journal-list'),
    path('accounting/journal-entries/create/',         views.create_manual_journal, name='journal-create'),
    path('accounting/journal-entries/<int:pk>/',      views.get_journal_entry,     name='journal-detail'),
    path('accounting/ledger/<int:account_id>/',       views.get_ledger,            name='ledger'),
    path('accounting/reports/trial-balance/',          views.get_trial_balance,     name='trial-balance'),
    path('accounting/reports/profit-loss/',            views.get_profit_loss,       name='profit-loss'),
    path('accounting/reports/sales-summary/',          views.get_sales_summary,     name='sales-summary'),

    # ─── Bayna Bookings ───────────────────────────────────────────────────────
    path('bayna/create/',              views.create_bayna_booking,   name='bayna-create'),
    path('bayna/',                     views.list_bayna_bookings,    name='bayna-list'),
    path('bayna/mine/',                views.list_my_bayna_bookings, name='bayna-mine'),
    path('bayna/<uuid:pk>/',           views.get_bayna_booking,      name='bayna-detail'),
    path('bayna/<uuid:pk>/update/',    views.update_bayna_booking,   name='bayna-update'),

    # ─── Dashboard ────────────────────────────────────────────────────────────
    path('dashboard/summary/', views.get_dashboard_summary, name='dashboard-summary'),
    path('dashboard/ai-summary/', views.get_dashboard_ai_summary, name='dashboard-ai-summary'),

    # ─── Banners ──────────────────────────────────────────────────────────────
    path('banners/',                  views.list_banners,     name='banner-list'),
    path('banners/all/',              views.list_all_banners, name='banner-list-all'),
    path('banners/create/',           views.create_banner,   name='banner-create'),
    path('banners/<uuid:pk>/update/', views.update_banner,   name='banner-update'),
    path('banners/<uuid:pk>/delete/', views.delete_banner,   name='banner-delete'),

    path('promo-popups/active/',          views.get_active_promo_popup,  name='promo-popup-active'),
    path('promo-popups/all/',             views.list_all_promo_popups,   name='promo-popup-list-all'),
    path('promo-popups/create/',          views.create_promo_popup,      name='promo-popup-create'),
    path('promo-popups/<uuid:pk>/update/', views.update_promo_popup,     name='promo-popup-update'),
    path('promo-popups/<uuid:pk>/delete/', views.delete_promo_popup,     name='promo-popup-delete'),

    # ─── Hero Slides ──────────────────────────────────────────────────────────
    path('hero-slides/',                  views.list_hero_slides,     name='hero-slide-list'),
    path('hero-slides/all/',              views.list_all_hero_slides, name='hero-slide-list-all'),
    path('hero-slides/create/',           views.create_hero_slide,    name='hero-slide-create'),
    path('hero-slides/<uuid:pk>/update/', views.update_hero_slide,    name='hero-slide-update'),
    path('hero-slides/<uuid:pk>/delete/', views.delete_hero_slide,    name='hero-slide-delete'),

    # ─── Promo Emails ─────────────────────────────────────────────────────────
    path('promo-emails/',                views.list_promo_emails,    name='promo-email-list'),
    path('promo-emails/audience/',       views.promo_email_audience, name='promo-email-audience'),
    path('promo-emails/create/',         views.create_promo_email,   name='promo-email-create'),
    path('promo-emails/<uuid:pk>/resend/', views.resend_promo_email, name='promo-email-resend'),

    # ─── Delivery Charges ─────────────────────────────────────────────────────
    path('delivery-charges/',        views.get_delivery_charges,    name='delivery-charges-get'),
    path('delivery-charges/update/', views.update_delivery_charges, name='delivery-charges-update'),

    # ─── Cashback Tiers ───────────────────────────────────────────────────────
    path('cashback/',              views.list_cashback_tiers,   name='cashback-list'),
    path('cashback/create/',       views.create_cashback_tier,  name='cashback-create'),
    path('cashback/<int:pk>/update/', views.update_cashback_tier, name='cashback-update'),
    path('cashback/<int:pk>/delete/', views.delete_cashback_tier, name='cashback-delete'),

    # ─── Discounts ────────────────────────────────────────────────────────────
    path('discounts/',                      views.list_discounts,   name='discount-list'),
    path('discounts/create/',               views.create_discount,  name='discount-create'),
    path('discounts/bulk-create/',          views.bulk_create_discount, name='discount-bulk-create'),
    path('discounts/<int:pk>/toggle/',     views.toggle_discount,  name='discount-toggle'),
    path('discounts/<int:pk>/update/',     views.update_discount,  name='discount-update'),
    path('discounts/bulk-update/',          views.bulk_update_discount, name='discount-bulk-update'),
    path('discounts/<int:pk>/delete/',     views.delete_discount,  name='discount-delete'),
    path('discounts/bulk-delete/',          views.bulk_delete_discount, name='discount-bulk-delete'),

    # ─── Notifications ────────────────────────────────────────────────────────
    path('notifications/',                      views.list_notifications,     name='notification-list'),
    path('notifications/all/',                  views.list_all_notifications, name='notification-list-all'),
    path('notifications/mark-all-read/',        views.mark_all_read,      name='notification-mark-all'),
    path('notifications/<int:pk>/mark-read/',  views.mark_one_read,      name='notification-mark-one'),

    # ─── Device tokens (mobile push) ────────────────────────────────────────────
    path('device-tokens/register/',   views.register_device_token,   name='device-token-register'),
    path('device-tokens/unregister/', views.unregister_device_token, name='device-token-unregister'),

    # ─── Promotional push (admin panel) ─────────────────────────────────────────
    path('promo-notifications/',      views.list_promo_pushes,     name='promo-push-list'),
    path('promo-notifications/send/', views.send_promo_push_view,  name='promo-push-send'),

    # ─── Social posts: Facebook Page + Instagram (admin panel) ─────────────────
    path('social-posts/',                              views.list_social_posts,           name='social-post-list'),
    path('social-posts/create/',                       views.create_social_post,          name='social-post-create'),
    path('social-posts/photo/<int:pk>/',              views.social_photo_file,           name='social-post-photo'),
    path('social-posts/sync/',                         views.sync_social_posts,           name='social-post-sync'),
    path('social-posts/connection/',                   views.social_connection_info,      name='social-post-connection'),
    path('social-posts/<uuid:pk>/cancel/',             views.cancel_social_post,          name='social-post-cancel'),
    path('social-posts/<uuid:pk>/story-media/',        views.social_story_media,          name='social-story-media'),
    path('social-posts/<uuid:pk>/retry/',              views.retry_social_post,           name='social-post-retry'),
    path('social-posts/<uuid:pk>/delete/<str:platform>/', views.delete_social_post_platform, name='social-post-delete-platform'),
    path('social-posts/<uuid:pk>/delete-facebook/',    views.delete_social_post_facebook, name='social-post-delete-facebook'),
    path('social-posts/<uuid:pk>/boost/',             views.boost_social_post,           name='social-post-boost'),
    path('social-ads/daily/',                         views.ads_account_daily,           name='social-ads-daily'),
    path('social-ads/account/',                       views.ads_account_info,            name='social-ads-account'),
    path('social-posts/ai-caption/',                  views.social_ai_caption,           name='social-ai-caption'),
    path('social-plan/',                              views.list_social_plan,            name='social-plan'),
    path('social-plan/create/',                       views.create_social_plan,          name='social-plan-create'),
    path('social-plan/approve/',                      views.approve_social_plan,         name='social-plan-approve'),
    path('social-plan/clear/',                        views.clear_social_plan,           name='social-plan-clear'),
    path('social-plan/<uuid:pk>/',                    views.social_plan_detail,          name='social-plan-detail'),
    path('social-plan/<uuid:pk>/write/',              views.write_social_plan,           name='social-plan-write'),
    path('social-images/',                            views.list_social_images,          name='social-images'),
    path('social-images/generate/',                   views.generate_social_image,       name='social-image-generate'),
    path('social-images/ideas/',                      views.suggest_image_prompts,       name='social-image-ideas'),
    path('social-images/<uuid:pk>/',                  views.social_image_detail,         name='social-image-detail'),
    path('social-images/<uuid:pk>/file/',             views.social_image_file,           name='social-image-file'),
    path('social-comments/',                          views.list_social_comments,        name='social-comments'),
    path('social-comments/ai-replies/',               views.suggest_comment_replies,     name='social-comment-ai-replies'),
    path('social-comments/post/<str:platform>/<str:post_id>/', views.social_post_comments, name='social-post-comments'),
    path('social-comments/<str:platform>/<str:comment_id>/reply/',  views.reply_social_comment,  name='social-comment-reply'),
    path('social-comments/<str:platform>/<str:comment_id>/hide/',   views.hide_social_comment,   name='social-comment-hide'),
    path('social-comments/<str:platform>/<str:comment_id>/delete/', views.delete_social_comment, name='social-comment-delete'),
    path('social-auto-reply/',                        views.social_auto_reply,           name='social-auto-reply'),
    path('social-auto-reply/log/',                    views.social_auto_reply_log,       name='social-auto-reply-log'),
    path('social-engagement/',                        views.social_engagement,           name='social-engagement'),
    path('social-insights/',                          views.social_insights,             name='social-insights'),
    path('social-templates/',                         views.social_templates,            name='social-templates'),
    path('social-templates/<uuid:pk>/',               views.social_template_detail,      name='social-template-detail'),
    path('social-ads/',                               views.list_social_ads,             name='social-ads'),
    path('social-ads/estimate/',                       views.ads_estimate,                name='social-ads-estimate'),
    path('social-ads/search/',                        views.ads_search,                  name='social-ads-search'),
    path('social-ads/campaigns/<str:campaign_id>/action/', views.social_ad_campaign_action, name='social-ad-campaign-action'),

    # ─── Marketing exports (admin panel) ────────────────────────────────────────
    path('marketing/product-images-zip/', views.export_product_images_zip, name='marketing-product-images-zip'),

    # ─── Reviews ──────────────────────────────────────────────────────────────
    path('reviews/',                            views.create_review,         name='review-create'),
    path('reviews/my-order/',                   views.my_order_reviews,      name='review-my-order'),
    path('reviews/pending/',                    views.list_pending_reviews,  name='review-pending'),
    path('reviews/<uuid:pk>/approve/',          views.approve_review,        name='review-approve'),
    path('reviews/<uuid:pk>/delete/',           views.delete_review,         name='review-delete'),
    path('products/<int:pk>/reviews/',         views.list_product_reviews,       name='product-reviews'),
    path('products/<int:pk>/eligible-order/', views.eligible_order_for_product, name='product-eligible-order'),

    # ─── Site Settings ─────────────────────────────────────────────────────────
    path('settings/',        views.get_site_settings,    name='site-settings'),
    path('settings/update/', views.update_site_settings, name='site-settings-update'),

    # ─── Payment Methods ───────────────────────────────────────────────────────
    path('payment-methods/',            views.list_payment_methods,   name='payment-methods'),
    path('payment-methods/create/',     views.create_payment_method,  name='payment-method-create'),
    path('payment-methods/<int:pk>/update/', views.update_payment_method, name='payment-method-update'),

    path('promo-codes/',            views.list_promo_codes,   name='promo-codes'),
    path('promo-codes/create/',     views.create_promo_code,  name='promo-code-create'),
    path('promo-codes/<int:pk>/update/', views.update_promo_code, name='promo-code-update'),
    path('promo-codes/preview/',    views.preview_promo_code, name='promo-code-preview'),
    path('promo-codes/active-website/', views.has_active_website_promo, name='promo-code-active-website'),

    # ─── Logs ──────────────────────────────────────────────────────────────────
    path('logs/',              views.list_log_files, name='log-list'),
    path('logs/<str:filename>/', views.get_log_file,  name='log-detail'),
    path('admin/clear-cache/', views.clear_cache,     name='admin-clear-cache'),

    # ─── Google Analytics / Search Console Integration ────────────────────────
    path('analytics/google/connect-url/', views.google_connect_url, name='analytics-google-connect-url'),
    path('analytics/google/callback/',    views.google_callback,    name='analytics-google-callback'),
    path('analytics/google/status/',      views.google_status,      name='analytics-google-status'),
    path('analytics/google/properties/',  views.google_properties,  name='analytics-google-properties'),
    path('analytics/google/select/',      views.google_select,      name='analytics-google-select'),
    path('analytics/google/disconnect/',  views.google_disconnect,  name='analytics-google-disconnect'),
    path('analytics/traffic/',            views.traffic_metrics,    name='analytics-traffic'),
    path('analytics/home-snapshot/',      views.home_snapshot,      name='analytics-home-snapshot'),
    path('analytics/realtime/',           views.realtime_metrics,   name='analytics-realtime'),
    path('analytics/sales/',              views.sales_metrics,      name='analytics-sales'),
    path('analytics/seo/',                views.seo_metrics,        name='analytics-seo'),
    path('analytics/seo/pagespeed/',          views.pagespeed_seo,         name='analytics-seo-pagespeed'),
    path('analytics/seo/pagespeed/refresh/',  views.pagespeed_seo_refresh, name='analytics-seo-pagespeed-refresh'),
    path('analytics/ai-citation/',            views.ai_citation_check,     name='analytics-ai-citation'),

    # ─── Courier ────────────────────────────────────────────────────────────────
    path('courier/providers/',                    views.providers,                 name='courier-providers'),
    path('courier/providers/<int:pk>/update/',    views.update_provider,           name='courier-provider-update'),
    path('courier/providers/<int:pk>/regenerate-webhook-secret/', views.regenerate_webhook_secret, name='courier-provider-regenerate-webhook-secret'),
    path('courier/providers/<int:pk>/logo/',      views.provider_logo,             name='courier-provider-logo'),
    path('courier/delivery-partners/',            views.delivery_partners,         name='courier-delivery-partners'),
    path('courier/providers/<int:pk>/balance/',   views.provider_balance,          name='courier-provider-balance'),
    path('courier/providers/<int:pk>/police-stations/', views.provider_police_stations, name='courier-provider-police-stations'),
    path('courier/consignments/',                  views.list_consignments,        name='courier-consignment-list'),
    path('courier/consignments/<int:pk>/',         views.get_consignment,          name='courier-consignment-detail'),
    path('courier/return-requests/',                views.list_return_requests,     name='courier-return-request-list'),
    path('courier/return-requests/create/',         views.create_return_request,    name='courier-return-request-create'),
    path('courier/return-requests/<uuid:pk>/',      views.get_return_request,       name='courier-return-request-detail'),
    path('courier/payments/',                       views.list_payments,            name='courier-payment-list'),
    path('courier/payments/<str:payment_id>/',      views.get_payment,              name='courier-payment-detail'),
    path('courier/webhooks/steadfast/',             views.steadfast_webhook,        name='courier-webhook-steadfast'),
    path('courier/webhooks/pathao/',                views.pathao_webhook,           name='courier-webhook-pathao'),
    path('courier/webhooks/carrybee/',              views.carrybee_webhook,         name='courier-webhook-carrybee'),
    path('whatsapp/webhook/',                       views.whatsapp_webhook,         name='whatsapp-webhook'),

    # ─── SMS ────────────────────────────────────────────────────────────────────
    path('sms/settings/',  views.get_sms_settings,    name='sms-settings-get'),
    path('sms/settings/update/', views.update_sms_settings, name='sms-settings-update'),
    path('sms/logs/',      views.list_sms_logs,       name='sms-logs'),
    path('sms/stats/',     views.get_sms_stats,       name='sms-stats'),
    path('sms/recipients/', views.list_sms_recipients, name='sms-recipients'),
    path('sms/bulk-send/', views.send_bulk_sms_view,  name='sms-bulk-send'),

    # ─── AI Support Chat ────────────────────────────────────────────────────────
    path('support/chat/', views.support_chat, name='support-chat'),
    path('support/chat/add-items/', views.support_chat_add_items, name='support-chat-add-items'),

    # ─── Blog ───────────────────────────────────────────────────────────────────
    path('blog/',                  views.list_blog_posts,      name='blog-list'),
    path('blog/all/',              views.list_all_blog_posts,  name='blog-list-all'),
    path('blog/create/',           views.create_blog_post,     name='blog-create'),
    path('blog/slug/<slug:slug>/', views.get_blog_post_by_slug, name='blog-detail-by-slug'),
    path('blog/<uuid:pk>/',        views.get_blog_post,        name='blog-detail'),
    path('blog/<uuid:pk>/update/', views.update_blog_post,     name='blog-update'),
    path('blog/<uuid:pk>/delete/', views.delete_blog_post,     name='blog-delete'),

    # ─── Roles & Permissions ─────────────────────────────────────────────────────
    path('roles/',                 views.list_roles,       name='roles-list'),
    path('roles/create/',          views.create_role,      name='roles-create'),
    path('roles/<int:pk>/update/', views.update_role,     name='roles-update'),
    path('roles/<int:pk>/delete/', views.delete_role,     name='roles-delete'),
    path('permissions/',           views.list_permissions, name='permissions-list'),
]
