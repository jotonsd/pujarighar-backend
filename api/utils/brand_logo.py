from django.conf import settings


def brand_logo_url(request) -> str:
    """Same logo the website navbar uses: the admin-uploaded Site Settings
    logo when set, else the website's bundled /assets/logo/pujarighar.png."""
    from api.models import SiteSetting
    try:
        logo = SiteSetting.get().logo
        if logo:
            return request.build_absolute_uri(logo.url)
    except Exception:
        pass
    return f"{settings.FRONTEND_URL.rstrip('/')}/assets/logo/pujarighar.png"
