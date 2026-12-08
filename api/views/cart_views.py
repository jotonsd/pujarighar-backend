import logging
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated

from api.models import CartItem, PaymentMethod, ManualPaymentProof
from api.serializers.cart_serializers import CartSerializer, AddToCartSerializer, UpdateCartItemSerializer
from api.services.cart_service import CartService
from api.services.checkout_service import CheckoutService, notify_admins_manual_payment, notify_customer_manual_payment_pending
from api.services.sslcommerz_service import SSLCommerzService
from api.services import mail_service
from django.conf import settings as django_settings
from api.serializers.order_serializers import SalesOrderSerializer
from api.utils.response import ApiResponse
from api.permissions import IsCustomer, has_permission

logger = logging.getLogger(__name__)
_cart_svc     = CartService()
_checkout_svc = CheckoutService()


@api_view(['GET'])
@permission_classes([IsAuthenticated, IsCustomer])
def get_cart(request):
    cart = _cart_svc.get_or_create_cart(request.user)
    return ApiResponse(message="Cart retrieved", data=CartSerializer(cart, context={'request': request}).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsCustomer])
def add_to_cart(request):
    serializer = AddToCartSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        cart = _cart_svc.add_item(
            request.user,
            serializer.validated_data['product'],
            serializer.validated_data['quantity'],
            variant=serializer.validated_data.get('variant'),
        )
        return ApiResponse(message="Item added to cart", data=CartSerializer(cart, context={'request': request}).data, status_code=201)
    except DRFValidationError as e:
        # str(e) on a DRF ValidationError stringifies the raw Python dict
        # of ErrorDetail objects (e.g. "{'message_bn': ErrorDetail(...)}"),
        # which is what a client would otherwise show verbatim in a toast
        # instead of the clean message_bn/message_en it's built from —
        # pass e.detail through as the errors payload instead so callers
        # can pick message_bn/message_en back out of it, same as every
        # other validation error path in this API.
        return ApiResponse(message="Validation failed", errors=e.detail, status_code=422)
    except Exception as e:
        logger.error(f"Add to cart error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


@api_view(['PATCH', 'DELETE'])
@permission_classes([IsAuthenticated, IsCustomer])
def update_cart_item(request, item_id):
    if request.method == 'DELETE':
        _cart_svc.remove_item(str(item_id))
        return ApiResponse(message="Item removed from cart")

    # PATCH — update quantity
    serializer = UpdateCartItemSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        cart    = _cart_svc.get_or_create_cart(request.user)
        updated = _cart_svc.update_item(cart, str(item_id), serializer.validated_data['quantity'])
        return ApiResponse(message="Cart item updated", data=CartSerializer(updated, context={'request': request}).data)
    except CartItem.DoesNotExist:
        return ApiResponse(message="Item not found", errors="Not found", status_code=404)
    except DRFValidationError as e:
        return ApiResponse(message="Validation failed", errors=e.detail, status_code=422)
    except Exception as e:
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


# Kept as a no-op alias so the __init__.py import doesn't break
remove_cart_item = update_cart_item


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, IsCustomer])
def clear_cart(request):
    cart = _cart_svc.get_or_create_cart(request.user)
    _cart_svc.clear_cart(cart)
    return ApiResponse(message="Cart cleared")


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsCustomer])
def checkout(request):
    payment_method      = request.data.get('payment_method', 'COD')
    shipping_address_id = request.data.get('shipping_address_id') or None
    delivery_zone       = request.data.get('delivery_zone') or None
    notes_bn            = (request.data.get('notes_bn') or '').strip()
    promo_code          = (request.data.get('promo_code') or '').strip()
    # The Flutter app sends this on every request (see mobile-app's
    # ApiClient) — lets admin distinguish app orders from website ones in
    # the order list, same as POS/AI_CHATBOT are already distinguished.
    source = 'MOBILE_APP' if request.headers.get('X-Client-Platform') == 'mobile_app' else 'WEBSITE'
    method = PaymentMethod.objects.filter(code=payment_method).first()
    if not method or not method.is_enabled:
        return ApiResponse(
            message="Payment method unavailable",
            errors="This payment method is currently disabled",
            status_code=422,
        )
    if payment_method == 'MANUAL_QR' and not request.FILES.get('receipt_image'):
        return ApiResponse(
            message="Receipt required",
            errors={'message_bn': 'পেমেন্ট রিসিট আপলোড করুন', 'message_en': 'Please upload your payment receipt'},
            status_code=422,
        )
    try:
        if payment_method in ('COD', 'MANUAL_QR'):
            order = _checkout_svc.checkout(
                request.user,
                payment_method=payment_method,
                shipping_address_id=shipping_address_id,
                delivery_zone=delivery_zone,
                source=source,
                notes_bn=notes_bn,
                promo_code=promo_code,
                payment_status='PENDING_VERIFICATION' if payment_method == 'MANUAL_QR' else 'UNPAID',
            )
            if payment_method == 'MANUAL_QR':
                ManualPaymentProof.objects.create(
                    order=order,
                    receipt_image=request.FILES['receipt_image'],
                    sender_number=(request.data.get('sender_number') or '').strip(),
                )
                notify_admins_manual_payment(order)
                mail_service.send_manual_payment_pending(order)
                notify_customer_manual_payment_pending(order)
                mail_service.send_manual_payment_pending_customer(order)
            mail_service.send_order_created(order)
            return ApiResponse(
                message="Order placed successfully",
                data=SalesOrderSerializer(order).data,
                status_code=status.HTTP_201_CREATED,
            )

        # Online gateway — no order exists yet. It's only created once
        # SSLCommerzService.confirm_payment sees payment actually succeed
        # (see CheckoutService.initiate_online_checkout's docstring for
        # why: backing out of the gateway page this way leaves no
        # abandoned order and the cart untouched).
        pending = _checkout_svc.initiate_online_checkout(
            request.user,
            payment_method=payment_method,
            shipping_address_id=shipping_address_id,
            delivery_zone=delivery_zone,
            source=source,
            notes_bn=notes_bn,
            promo_code=promo_code,
        )
        gateway_url = SSLCommerzService().initiate_payment_for_pending(pending, django_settings.BACKEND_URL)
        return ApiResponse(
            message="Proceed to payment",
            data={'gateway_url': gateway_url, 'grand_total': str(pending.grand_total)},
            status_code=status.HTTP_201_CREATED,
        )
    except DRFValidationError as e:
        return ApiResponse(message="Validation failed", errors=e.detail, status_code=422)
    except Exception as e:
        logger.error(f"Checkout error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('reports_carts', 'view')])
def get_cart_report(request):
    data = _cart_svc.get_cart_report({'search': request.query_params.get('search', '')})
    return ApiResponse(message='Cart report retrieved', data=data)
