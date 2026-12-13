from django.http import HttpResponse
from django.urls import path, include
from django.conf import settings
from django.conf.urls.static import static

from api.views.home_views import api_home
from api.views.short_link_views import resolve_short_link

urlpatterns = [
    path('', api_home, name='api-home'),
    # API host should never be indexed by search engines.
    path('robots.txt', lambda r: HttpResponse('User-agent: *\nDisallow: /\n', content_type='text/plain')),
    path('api/partner/v1/', include('api.partner_api.urls')),
    path('api/', include('api.urls')),
    path('t/<str:code>/', resolve_short_link, name='short-link'),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
