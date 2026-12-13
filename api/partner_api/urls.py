from django.urls import path

from api.partner_api import portal, views

urlpatterns = [
    # Browser portal (session login) — documentation
    path('login/',                      portal.login,         name='partner-login'),
    path('logout/',                     portal.logout,        name='partner-logout'),
    path('docs/',                       portal.docs,          name='partner-docs'),
    # API (client credentials → Bearer token)
    path('auth/token/',                 views.token,          name='partner-token'),
    path('brands/',                     views.brands,         name='partner-brands'),
    path('categories/',                 views.categories,     name='partner-categories'),
    path('products/',                   views.products,       name='partner-products'),
    path('products/<str:id_or_slug>/',  views.product_detail, name='partner-product-detail'),
    path('orders/',                     views.orders,         name='partner-orders'),
    path('orders/<str:key>/',           views.order_detail,   name='partner-order-detail'),
    path('orders/<str:key>/cancel/',    views.cancel_order,   name='partner-order-cancel'),
]
