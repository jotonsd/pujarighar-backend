"""Partner API — /api/partner/v1/.

A small, stable, versioned API for external businesses: browse brands,
categories and products, and place / list / view / cancel their own orders.
Kept separate from the internal /api/ endpoints the website and app use, so
those can keep changing without breaking a partner's integration.

Auth: client_id + client_secret → POST auth/token/ → `Authorization: Bearer
<token>` (see auth.py, keys.py). Docs at docs/ behind a partner portal login
(portal.py). Accounts are managed by admins from the dashboard
(Dashboard → API Partners) — see admin_views.py.
"""
