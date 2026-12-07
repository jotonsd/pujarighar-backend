import logging
from decimal import ROUND_CEILING, Decimal

import requests

from api.models import CourierConsignment, CourierProvider, SalesOrder
from api.utils.crypto import decrypt_token
from api.utils.phone import to_local_bd_phone
from .base import BaseCourierService

logger = logging.getLogger(__name__)

TIMEOUT = 30


class CarrybeeCourierService(BaseCourierService):
    """Carrybee's Delivery API — static Client-ID/Client-Secret/Client-Context
    headers on every request (no OAuth token flow, unlike Pathao), reusing
    CourierProvider's api_key/secret_key fields for the first two and the
    Carrybee-specific client_context_encrypted field for the third.
    city_id/zone_id/area_id are optional on order creation (same as Pathao's
    own create_order, which also omits them) — recipient_address free text
    is enough for both providers in practice."""

    def __init__(self, provider: CourierProvider):
        self.provider = provider
        self.base_url = (provider.base_url or 'https://sandbox.carrybee.com').rstrip('/')
        self.client_id = decrypt_token(provider.api_key_encrypted)
        self.client_secret = decrypt_token(provider.secret_key_encrypted)
        self.client_context = decrypt_token(provider.client_context_encrypted)

    def _headers(self) -> dict:
        return {
            'Client-ID': self.client_id,
            'Client-Secret': self.client_secret,
            'Client-Context': self.client_context,
            'Content-Type': 'application/json',
        }

    def _request(self, method: str, path: str, **kwargs) -> dict:
        url = f'{self.base_url}{path}'
        try:
            resp = requests.request(method, url, headers=self._headers(), timeout=TIMEOUT, **kwargs)
            resp.raise_for_status()
            return resp.json()
        except requests.HTTPError:
            detail = resp.text[:300]
            try:
                body = resp.json()
                message = body.get('message') or str(body)
                causes = body.get('causes')
                detail = f'{message} — {causes}' if causes else message
            except ValueError:
                pass
            logger.error(f'Carrybee request failed: {method} {url} — {resp.status_code} {detail}', exc_info=True)
            raise Exception(f'Carrybee rejected the request ({resp.status_code}): {detail}')
        except requests.RequestException as e:
            logger.error(f'Carrybee request failed: {method} {url} — {e}', exc_info=True)
            raise Exception('Carrybee is unreachable right now. Please try again.')

    def create_order(self, order: SalesOrder, weight=None, note=None) -> dict:
        if not self.provider.store_id:
            raise Exception('Carrybee store_id is not configured for this provider — set it in courier provider settings first.')

        name = order.shipping_name_en or order.shipping_name_bn or 'Customer'
        address_parts = [
            order.shipping_address_en or order.shipping_address_bn or '',
            order.shipping_thana, order.shipping_district, order.shipping_post_code,
        ]
        address = ', '.join(p for p in address_parts if p)
        # Every amount in this codebase is ceiled, never floored/truncated —
        # same reasoning as pathao.py/steadfast.py's own create_order.
        raw_amount = order.grand_total if (order.payment_method == 'COD' and order.payment_status == 'UNPAID') else Decimal('0')
        collectable_amount = int(raw_amount.quantize(Decimal('1'), rounding=ROUND_CEILING))
        items = order.items.select_related('product').all()
        item_description = ', '.join(
            (i.product_name_en or i.product_name_bn) for i in items
        )
        # Carrybee wants grams, 1–25000 — Product.weight_kg is stored in kg.
        item_weight_g = int(Decimal(str(weight)) * 1000) if weight else 500

        payload = {
            'store_id': self.provider.store_id,
            'merchant_order_id': order.order_number,
            'delivery_type': 1,  # Normal
            'product_type': 1,   # Parcel
            'recipient_phone': to_local_bd_phone(order.shipping_phone),
            'recipient_name': name,
            'recipient_address': address,
            'special_instruction': note or order.notes_en or order.notes_bn or '',
            'product_description': item_description,
            'item_weight': item_weight_g,
            'item_quantity': items.count() or 1,
            'collectable_amount': collectable_amount,
        }
        result = self._request('POST', '/api/v2/orders', json=payload)
        data = result.get('data', {}).get('order', {})

        # Normalized to the same {'consignment': {...}} envelope Steadfast/
        # Pathao return, so CourierService.send_order's unwrap logic works
        # unchanged for every provider.
        return {
            'consignment': {
                'consignment_id': data.get('consignment_id', ''),
                'tracking_code':  data.get('consignment_id', ''),
                'status':         'Pending',
                'cod_amount':     str(data.get('collectable_amount', collectable_amount)),
            },
            'carrybee_response': result,
        }

    def check_status(self, consignment: CourierConsignment) -> dict:
        result = self._request('GET', f'/api/v2/orders/{consignment.consignment_id}/details')
        data = result.get('data', {})
        return {
            'status': data.get('transfer_status', consignment.status),
            'carrybee_response': result,
        }

    def get_balance(self) -> dict:
        raise NotImplementedError('Carrybee does not provide a balance API')

    # ── Location lookups ─────────────────────────────────────────────────
    # Not part of BaseCourierService (Carrybee-specific, like Pathao's own
    # list_cities/list_zones/list_areas) — order creation itself doesn't
    # require these (city_id/zone_id/area_id are optional per Carrybee's
    # docs), kept only for a future address-picker UI if one gets built.

    def list_cities(self) -> list:
        result = self._request('GET', '/api/v2/cities')
        return result.get('data', {}).get('cities', [])

    def list_zones(self, city_id) -> list:
        result = self._request('GET', f'/api/v2/cities/{city_id}/zones')
        return result.get('data', {}).get('zones', [])

    def list_areas(self, city_id, zone_id) -> list:
        result = self._request('GET', f'/api/v2/cities/{city_id}/zones/{zone_id}/areas')
        return result.get('data', {}).get('areas', [])
