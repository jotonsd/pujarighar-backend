import json
import logging
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny

from api.models import PaymentMethod, ManualPaymentProof
from api.serializers.guest_serializers import GuestCheckoutSerializer
from api.services.guest_service import GuestCheckoutService
from api.services.checkout_service import notify_admins_manual_payment
from api.services.sslcommerz_service import SSLCommerzService
from api.services import mail_service
from django.conf import settings as django_settings
from api.utils.response import ApiResponse

logger = logging.getLogger(__name__)
_svc = GuestCheckoutService()


@api_view(['POST'])
@permission_classes([AllowAny])
def guest_checkout(request):
    data = request.data
    # MANUAL_QR sends multipart/form-data (the receipt is a file), where
    # `items` can't be a nested array the way plain JSON allows — the
    # frontend sends it JSON-encoded as a single string field instead;
    # decode it back into a list before the serializer sees it. Converting
    # to a plain dict (not just a mutable QueryDict copy) matters here: DRF's
    # ListSerializer.get_value special-cases anything with a `getlist`
    # attribute (html.is_html_input) as an HTML multipart list — e.g.
    # items[0][product_id] — and would silently ignore our single
    # JSON-encoded `items` string, failing validation as "required" even
    # though it's right there. A normal JSON request (every other
    # payment_method) already has `items` as a real list and is left as-is.
    if isinstance(data.get('items'), str):
        try:
            items = json.loads(data['items'])
        except ValueError:
            return ApiResponse(message="Validation failed", errors={'items': 'Invalid items payload'}, status_code=422)
        data = {**data.dict(), 'items': items}
    serializer = GuestCheckoutSerializer(data=data)
    if not serializer.is_valid():
        return ApiResponse(
            message="Validation failed",
            errors=serializer.errors,
            status_code=422,
        )
    payment_method = serializer.validated_data.get('payment_method', 'COD')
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
        is_mobile_app = request.headers.get('X-Client-Platform') == 'mobile_app'

        if payment_method in ('COD', 'MANUAL_QR'):
            order = _svc.checkout(
                serializer.validated_data,
                is_mobile_app=is_mobile_app,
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
                mail_service.send_manual_payment_pending_customer(order)
            mail_service.send_order_created(order)
            data = {
                'order_number': order.order_number,
                'order_id':     str(order.id),
                'grand_total':  str(order.grand_total),
                'gateway_charge_amount': str(order.gateway_charge_amount),
                'status':       order.status,
            }
            return ApiResponse(message="Order placed successfully", data=data, status_code=201)

        # Online gateway — no order exists yet, same deferral as the
        # registered-customer checkout view (see cart_views.checkout).
        pending = _svc.initiate_online_checkout(serializer.validated_data, is_mobile_app=is_mobile_app)
        gateway_url = SSLCommerzService().initiate_payment_for_pending(pending, django_settings.BACKEND_URL)
        return ApiResponse(
            message="Proceed to payment",
            data={'gateway_url': gateway_url, 'grand_total': str(pending.grand_total)},
            status_code=201,
        )
    except Exception as e:
        logger.error(f"Guest checkout error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=400)
