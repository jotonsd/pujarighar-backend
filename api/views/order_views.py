import logging
from decimal import Decimal
from django.conf import settings as django_settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import AllowAny, IsAuthenticated

from api.models import SalesOrder, OrderStatusLog, Product, PaymentMethod, ProductVariant, ManualPaymentProof
from api.serializers.guest_serializers import POSCheckoutSerializer
from api.services.guest_service import GuestCheckoutService
from api.services.sslcommerz_service import SSLCommerzService
from api.services.checkout_service import notify_admins_manual_payment, notify_customer_manual_payment_pending
from api.serializers.order_serializers import (
    SalesOrderSerializer, OrderStatusLogSerializer,
    OrderTrackingSerializer, AssignDeliverySerializer, OrderCancelSerializer,
    AddOrderItemSerializer, PartialDeliverSerializer, CreateExchangeSerializer,
    build_order_activity, _mask_name, _mask_phone,
)
from api.services.order_service import OrderService, can_use_qr_link, order_pk_filter
from api.services import mail_service
from api.services.address_location_service import detect_district_thana
from api.utils.response import ApiResponse, api_error
from api.utils.pagination import paginate_queryset
from api.permissions import IsAdminOrDelivery, has_permission

logger = logging.getLogger(__name__)
_svc = OrderService()


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('pos', 'create')])
def pos_create_order(request):
    serializer = POSCheckoutSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        customer_id = request.data.get('customer_id')
        customer = None
        if customer_id:
            try:
                from api.models import User as UserModel
                customer = UserModel.objects.get(pk=customer_id)
            except UserModel.DoesNotExist:
                pass
        d = serializer.validated_data
        order = GuestCheckoutService().checkout(
            d, customer=customer,
            discount_type=d.get('discount_type', 'NONE'),
            discount_value=d.get('discount_value', 0),
            is_pos=True,
        )
        order.created_by = request.user
        order.save(update_fields=['created_by'])
        order = _svc.confirm(order, request.user)
        mail_service.send_order_created(order)
        mail_service.send_order_confirmed(order)
        return ApiResponse(
            message="POS order created",
            data=SalesOrderSerializer(order, context={'request': request}).data,
            status_code=201,
        )
    except Exception as e:
        logger.error(f"POS create error: {e}", exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('pos', 'create')])
def lookup_recent_order_by_phone(request):
    """POS auto-fill fallback for repeat guest customers — see
    OrderService.find_recent_shipping_by_phone for why this is separate from
    lookup_user_by_phone (that one only finds registered accounts)."""
    phone = request.query_params.get('phone', '').strip()
    if not phone:
        return ApiResponse(message="Phone required", errors="phone param required", status_code=400)
    order = _svc.find_recent_shipping_by_phone(phone)
    if not order:
        return ApiResponse(message="Not found", errors="No past order with this phone", status_code=404)
    return ApiResponse(message="Order found", data={
        'name_bn':     order.shipping_name_bn,
        'name_en':     order.shipping_name_en,
        'phone':       order.shipping_phone,
        'address_bn':  order.shipping_address_bn,
        'address_en':  order.shipping_address_en,
        'district':    order.shipping_district,
        'thana':       order.shipping_thana,
        'post_code':   order.shipping_post_code,
    })


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def list_orders(request):
    try:
        qs = _svc.list_orders(request.user, request.query_params)
        page_data, pagination = paginate_queryset(qs, request)
        return ApiResponse(
            message="Orders retrieved successfully",
            data=SalesOrderSerializer(page_data, many=True, context={'request': request}).data,
            pagination=pagination,
        )
    except Exception as e:
        logger.error(f"List orders error: {e}", exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_order(request, pk):
    try:
        order = _svc.get_order(pk)
        role  = request.user.role.code
        if role == 'CUSTOMER' and order.customer != request.user:
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        if role == 'WAREHOUSE':
            pass
        if role == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        return ApiResponse(message="Order retrieved", data=SalesOrderSerializer(order, context={'request': request}).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_order_tracking(_request, pk):
    try:
        order = SalesOrder.objects.select_related('courier_consignment__provider').prefetch_related(
            'status_logs', 'delivery__delivery_person__profile'
        ).get(**order_pk_filter(pk))
        return ApiResponse(message="Tracking retrieved", data=OrderTrackingSerializer(order).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)


@api_view(['GET'])
@permission_classes([AllowAny])
def track_by_order_number(request):
    order_number = request.query_params.get('order_number', '').strip().upper()
    phone        = request.query_params.get('phone', '').strip()

    if not order_number or not phone:
        return ApiResponse(
            message="order_number and phone are required",
            errors="Missing params",
            status_code=400,
        )

    try:
        order = SalesOrder.objects.select_related('courier_consignment__provider').prefetch_related(
            'status_logs', 'delivery__delivery_person__profile'
        ).get(
            order_number__iexact=order_number,
            shipping_phone=phone,
        )
        return ApiResponse(message="Order found", data=OrderTrackingSerializer(order).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_order_status_log(request, pk):
    try:
        order = SalesOrder.objects.prefetch_related('delivery').get(**order_pk_filter(pk))
        role  = request.user.role.code
        if role == 'CUSTOMER' and order.customer != request.user:
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        if role == 'DELIVERY':
            if not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user:
                return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        if role == 'WAREHOUSE':
            pass
        logs = OrderStatusLog.objects.filter(order=order).order_by('changed_at')
        return ApiResponse(message="Status log retrieved", data=OrderStatusLogSerializer(logs, many=True).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)


@api_view(['GET'])
@permission_classes([IsAuthenticated])
def get_order_activity(request, pk):
    """Staff-only — who created this order and who actioned each status
    change, distinct from get_order_status_log above (which a CUSTOMER or
    DELIVERY rider can also reach for their own order, so it never carries
    staff names). Any role granted orders/view (e.g. a Manager) may see it."""
    user = request.user
    allowed = (user.role.code in ('ADMIN', 'WAREHOUSE')
               or user.role.permissions.filter(module='orders', action='view').exists())
    if not allowed:
        return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
    try:
        order = SalesOrder.objects.select_related('created_by__profile', 'created_by__role', 'courier_consignment__provider', 'courier_consignment__created_by__profile', 'courier_consignment__created_by__role').prefetch_related(
            'status_logs__changed_by__profile', 'status_logs__changed_by__role',
        ).get(**order_pk_filter(pk))
        return ApiResponse(message="Activity retrieved", data=build_order_activity(order))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def confirm_order(request, pk):
    try:
        order = _svc.get_order(pk)
        confirmed = _svc.confirm(order, request.user)
        mail_service.send_order_confirmed(confirmed)
        return ApiResponse(message="Order confirmed", data=SalesOrderSerializer(confirmed, context={'request': request}).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def pack_order(request, pk):
    try:
        order = _svc.get_order(pk)
        return ApiResponse(message="Order packed", data=SalesOrderSerializer(_svc.pack(order, request.user), context={'request': request}).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def assign_delivery(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    serializer = AssignDeliverySerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        delivery_person_id = serializer.validated_data.get('delivery_person_id')
        weight = serializer.validated_data.get('weight')
        note = serializer.validated_data.get('note', '')
        updated = _svc.assign_delivery(order, str(delivery_person_id) if delivery_person_id else None, request.user, weight, note)
        return ApiResponse(message="Delivery assigned", data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def pick_up_order(request, pk):
    try:
        order = _svc.get_order(pk)
        # Only the assigned delivery person is ownership-checked — admins can act on any order.
        if request.user.role.code == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        return ApiResponse(message="Order marked as picked up", data=SalesOrderSerializer(_svc.pick_up(order, request.user), context={'request': request}).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def dispatch_order(request, pk):
    try:
        order = _svc.get_order(pk)
        # Only the assigned delivery person is ownership-checked — admins can act on any order.
        if request.user.role.code == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        return ApiResponse(message="Order dispatched", data=SalesOrderSerializer(_svc.dispatch(order, request.user), context={'request': request}).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def deliver_order(request, pk):
    try:
        order = _svc.get_order(pk)
        if request.user.role.code == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        delivered = _svc.deliver(order, request.user)
        mail_service.send_order_delivered(delivered)
        return ApiResponse(message="Order delivered", data=SalesOrderSerializer(delivered, context={'request': request}).data)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def partial_deliver_order(request, pk):
    try:
        order = _svc.get_order(pk)
        if request.user.role.code == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)

    serializer = PartialDeliverSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        d = serializer.validated_data
        updated = _svc.partial_deliver(
            order, request.user, d['items'],
            d.get('note_bn', ''), d.get('note_en', ''),
        )
        return ApiResponse(
            message="Order marked as partially delivered",
            data=SalesOrderSerializer(updated, context={'request': request}).data,
        )
    except Exception as e:
        logger.error(f"Partial deliver error: {e}", exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def return_order(request, pk):
    try:
        order = _svc.get_order(pk)
        if request.user.role.code == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        note_bn = request.data.get('note_bn', '')
        note_en = request.data.get('note_en', '')
        returned = _svc.return_order(order, request.user, note_bn, note_en)
        mail_service.send_order_returned(returned)
        return ApiResponse(
            message="Order returned",
            data=SalesOrderSerializer(returned, context={'request': request}).data,
        )
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    except Exception as e:
        return api_error(e)


def _undelivered_return(request, pk, start: bool):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)
    if request.user.role.code == 'DELIVERY' and (not hasattr(order, 'delivery') or order.delivery.delivery_person != request.user):
        return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
    allowed = OrderService.UNDELIVERED_OUT_STATUSES + (() if start else ('RETURNING',))
    if order.status not in allowed:
        return ApiResponse(message="Not allowed now", errors="এই অবস্থায় ফেরত চিহ্নিত করা যাবে না", status_code=422)
    note = (request.data.get('note') or '').strip()[:300]
    try:
        if start:
            updated = _svc.start_return(order, request.user, note, note)
        else:
            updated = _svc.receive_return(order, request.user, note, note)
    except Exception as e:
        return api_error(e)
    return ApiResponse(
        message="Returning" if start else "Parcel received back",
        data=SalesOrderSerializer(updated, context={'request': request}).data,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def start_return_order(request, pk):
    """Delivery failed — the parcel is on its way back (no stock/money change yet)."""
    return _undelivered_return(request, pk, start=True)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def receive_return_order(request, pk):
    """An undelivered parcel is back with us: stock in, booked amounts reversed."""
    return _undelivered_return(request, pk, start=False)


@api_view(['POST'])
@permission_classes([IsAuthenticated, IsAdminOrDelivery])
def mark_cod_paid(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.mark_cod_paid(order, request.user)
        return ApiResponse(message='Payment recorded', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Mark COD paid error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def add_order_payment(request, pk):
    """Record part of the money (e.g. a bKash advance) on a COD order — admin only."""
    from api.services import order_payment_service as ops
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    d = request.data
    try:
        ops.add_payment(order, request.user, d.get('amount'), d.get('method') or 'BKASH',
                        d.get('reference') or '', d.get('note') or '', receipt=request.FILES.get('receipt'))
        order = _svc.get_order(pk)
        return ApiResponse(message='Payment recorded', data=SalesOrderSerializer(order, context={'request': request}).data)
    except Exception as e:
        return api_error(e)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def delete_order_payment(request, pk, payment_id):
    from api.models import OrderPayment
    from api.services import order_payment_service as ops
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    payment = OrderPayment.objects.filter(pk=payment_id, order=order).first()
    if not payment:
        return ApiResponse(message='Payment not found', errors='Not found', status_code=404)
    try:
        ops.remove_payment(payment, request.user)
        order = _svc.get_order(pk)
        return ApiResponse(message='Payment removed', data=SalesOrderSerializer(order, context={'request': request}).data)
    except Exception as e:
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def verify_manual_payment(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.verify_manual_payment(order, request.user)
        mail_service.send_order_confirmed(updated)
        return ApiResponse(message='Payment verified', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Verify manual payment error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def reject_manual_payment(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.reject_manual_payment(order, request.user, request.data.get('note', ''))
        return ApiResponse(message='Payment rejected', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Reject manual payment error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def send_payment_link(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    if order.payment_status == 'PAID':
        return ApiResponse(message='Order already paid', errors='Order already paid', status_code=422)
    if order.payment_status == 'PARTIAL':
        return ApiResponse(message='Partly paid order', errors='এই অর্ডারের কিছু টাকা আগেই নেওয়া হয়েছে — বাকিটা ডেলিভারিতে নিন', status_code=422)
    if order.status in ('CANCELLED', 'RETURNING', 'RETURNED'):
        return ApiResponse(message='Order is cancelled/returned', errors='Order is cancelled/returned', status_code=422)
    enabled = set(PaymentMethod.objects.filter(code__in=('MANUAL_QR', 'SSLCOMMERZ'), is_enabled=True).values_list('code', flat=True))
    # Which link to make. The admin picks when both are possible; otherwise an
    # order placed with Bangla QR re-pays there, and any other order (COD...)
    # uses the online gateway, or Bangla QR while the gateway is off.
    gateway = request.data.get('gateway')
    if order.payment_method == 'MANUAL_QR' or gateway not in ('MANUAL_QR', 'SSLCOMMERZ'):
        use_qr = order.payment_method == 'MANUAL_QR' or ('SSLCOMMERZ' not in enabled and can_use_qr_link(order))
    else:
        use_qr = gateway == 'MANUAL_QR'
    if use_qr and order.payment_method != 'MANUAL_QR' and not can_use_qr_link(order):
        return ApiResponse(
            message='Bangla QR link unavailable',
            errors={'message_bn': 'কুরিয়ারে দেওয়ার আগে অপরিশোধিত অর্ডারেই শুধু Bangla QR লিংক পাঠানো যায়',
                    'message_en': 'A Bangla QR link is only for unpaid orders not yet given to a courier'},
            status_code=422,
        )
    try:
        if use_qr:
            if 'MANUAL_QR' not in enabled:
                return ApiResponse(message='Bangla QR payment is disabled', errors='Bangla QR payment is disabled', status_code=422)
            # No gateway session to generate — the link is just the public
            # re-pay page, keyed by the order's own id, where the customer
            # sees the Bangla QR again and can upload a fresh receipt.
            # legacy_uuid (not the bigint pk) so the link can't be enumerated.
            locale = order.customer.preferred_language if (order.customer and order.customer.preferred_language) else 'bn'
            gateway_url = f'{django_settings.FRONTEND_URL}/{locale}/pay-qr/{order.legacy_uuid}'
            if order.payment_method != 'MANUAL_QR':
                SalesOrder.objects.filter(pk=order.pk).update(qr_link_sent_at=timezone.now())
        else:
            if 'SSLCOMMERZ' not in enabled:
                return ApiResponse(message='Online payment is disabled', errors='Online payment is disabled', status_code=422)
            gateway_url = SSLCommerzService().initiate_payment(order, django_settings.BACKEND_URL)
        # notify=false: admin just wants the link itself (e.g. to paste into
        # WhatsApp manually) — skip the SMS/email send entirely rather than
        # messaging the customer twice for one click.
        notify = str(request.data.get('notify', True)).lower() not in ('false', '0')
        if notify:
            mail_service.send_payment_link(order, gateway_url)
        return ApiResponse(
            message='Payment link sent' if notify else 'Payment link generated',
            data={'gateway_url': gateway_url},
        )
    except Exception as e:
        logger.error(f'Send payment link error: {e}', exc_info=True)
        return api_error(e)


def _accepts_qr_receipt(order) -> bool:
    if order.payment_method == 'MANUAL_QR':
        return order.payment_status == 'UNPAID' and order.status not in ('CANCELLED', 'RETURNING', 'RETURNED')
    return bool(order.qr_link_sent_at) and can_use_qr_link(order)


@api_view(['GET'])
@permission_classes([AllowAny])
def get_order_payment_info(_request, pk):
    """Public lookup for the Bangla QR re-pay page — same trust model as
    get_order_tracking (keyed by the order's id or legacy_uuid, no auth).
    Mirrors that endpoint's masking of customer name/phone (see
    _mask_name/_mask_phone) rather than exposing it raw, since this is
    reachable with just the order id."""
    try:
        order = SalesOrder.objects.select_related('manual_payment_proof').prefetch_related('items').get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    proof = getattr(order, 'manual_payment_proof', None)
    qr_method = PaymentMethod.objects.filter(code='MANUAL_QR').first()
    return ApiResponse(message='OK', data={
        'order_number': order.order_number,
        'created_at': order.created_at,
        'grand_total': str(order.grand_total),
        'subtotal': str(order.subtotal),
        'discount_amount': str(order.discount_amount),
        'delivery_charge': str(order.delivery_charge),
        'payment_method': order.payment_method,
        'payment_status': order.payment_status,
        'proof_status': proof.status if proof else None,
        # Can a receipt be sent now? False for a COD order nobody sent a QR
        # link for, or one already handed over for delivery.
        'qr_payable': _accepts_qr_receipt(order),
        'qr_link_sent': order.payment_method == 'MANUAL_QR' or bool(order.qr_link_sent_at),
        # False once admin disables Bangla QR in Settings — the page should
        # tell the customer manual payment isn't being accepted rather than
        # show a form that resubmit_manual_payment would reject anyway.
        'qr_enabled': bool(qr_method and qr_method.is_enabled),
        'qr_image': (django_settings.BACKEND_URL + qr_method.logo.url) if (qr_method and qr_method.logo) else None,
        'customer_name_bn': _mask_name(order.shipping_name_bn),
        'customer_name_en': _mask_name(order.shipping_name_en),
        'customer_phone': _mask_phone(order.shipping_phone),
        'items': [
            {
                'product_name_bn': item.product_name_bn,
                'product_name_en': item.product_name_en,
                'variant_label_bn': item.variant_label_bn,
                'variant_label_en': item.variant_label_en,
                'quantity': str(item.quantity),
                # Price before the product's own discount (null on old orders = no discount).
                'original_unit_price': str(item.original_unit_price) if item.original_unit_price is not None else None,
                'unit_price': str(item.unit_price),
                'line_total': str(item.line_total),
            }
            for item in order.items.all()
        ],
    })


@api_view(['POST'])
@permission_classes([AllowAny])
def resubmit_manual_payment(request, pk):
    """Lets a customer upload a receipt from the pay-qr page: again for a
    MANUAL_QR order whose payment was rejected, or for the first time on an
    unpaid COD/online order staff sent a Bangla QR link for. The latter becomes
    MANUAL_QR only now, so an ignored link changes nothing. Queued for review
    exactly like the original checkout submission."""
    try:
        order = SalesOrder.objects.select_related('manual_payment_proof').get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    if not _accepts_qr_receipt(order):
        return ApiResponse(
            message='Order is not awaiting payment',
            errors={'message_bn': 'এই অর্ডারে এখন Bangla QR পেমেন্ট নেওয়া যাচ্ছে না', 'message_en': 'This order is not awaiting a Bangla QR payment'},
            status_code=422,
        )
    qr_method = PaymentMethod.objects.filter(code='MANUAL_QR').first()
    if not (qr_method and qr_method.is_enabled):
        return ApiResponse(
            message='Manual payment unavailable',
            errors={'message_bn': 'আমরা বর্তমানে ম্যানুয়াল পেমেন্ট গ্রহণ করছি না', 'message_en': "We're not accepting manual payment currently"},
            status_code=422,
        )
    receipt = request.FILES.get('receipt_image')
    if not receipt:
        return ApiResponse(
            message='Receipt required',
            errors={'message_bn': 'পেমেন্ট রিসিট আপলোড করুন', 'message_en': 'Please upload your payment receipt'},
            status_code=422,
        )
    try:
        with transaction.atomic():
            # Locked and checked again: staff may be handing it to a courier right now.
            order = SalesOrder.objects.select_for_update().get(pk=order.pk)
            if not _accepts_qr_receipt(order):
                return ApiResponse(message='Order is not awaiting payment', errors='Order is not awaiting payment', status_code=422)
            defaults = {
                'receipt_image': receipt,
                'sender_number': (request.data.get('sender_number') or '').strip(),
                'status': 'PENDING',
                'admin_note': '',
                'reviewed_by': None,
                'reviewed_at': None,
            }
            if order.payment_method != 'MANUAL_QR':
                defaults['previous_payment_method'] = order.payment_method
            ManualPaymentProof.objects.update_or_create(order=order, defaults=defaults)
            order.payment_method = 'MANUAL_QR'
            order.payment_status = 'PENDING_VERIFICATION'
            order.save(update_fields=['payment_method', 'payment_status'])
        notify_admins_manual_payment(order)
        mail_service.send_manual_payment_pending(order)
        notify_customer_manual_payment_pending(order)
        mail_service.send_manual_payment_pending_customer(order)
        # Public endpoint: say it worked, without the customer's full details.
        return ApiResponse(message='Receipt submitted', data={'order_number': order.order_number, 'payment_status': order.payment_status})
    except Exception as e:
        logger.error(f'Resubmit manual payment error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def apply_discount(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.apply_discount(
            order,
            request.data.get('discount_type', ''),
            Decimal(str(request.data.get('discount_value', 0))),
            request.user,
        )
        return ApiResponse(message='Discount applied', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Apply discount error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def waive_delivery_charge(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.waive_delivery_charge(order, request.user)
        return ApiResponse(message='Delivery charge waived', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Waive delivery charge error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def restore_delivery_charge(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.restore_delivery_charge(order, request.user)
        return ApiResponse(message='Delivery charge added', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Restore delivery charge error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def change_delivery_zone(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        updated = _svc.change_delivery_zone(order, request.data.get('zone', ''), request.user)
        return ApiResponse(message='Delivery zone updated', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Change delivery zone error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def create_exchange(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)

    serializer = CreateExchangeSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message='Validation failed', errors=serializer.errors, status_code=422)
    d = serializer.validated_data

    try:
        replacement_items = [
            {
                'product': Product.objects.get(pk=ri['product_id']),
                'quantity': ri['quantity'],
                'variant': ProductVariant.objects.get(pk=ri['variant_id']) if ri.get('variant_id') else None,
            }
            for ri in d['replacement_items']
        ]
        original, new_order = _svc.create_exchange(
            order, request.user, d['returned_items'], replacement_items,
            d['delivery_charge_waived'], d.get('discount_type') or '', d.get('discount_value'),
            d.get('note_bn', ''), d.get('note_en', ''),
        )
        return ApiResponse(message='Exchange created', data={
            'original_order': SalesOrderSerializer(original, context={'request': request}).data,
            'new_order': SalesOrderSerializer(new_order, context={'request': request}).data,
        })
    except Exception as e:
        logger.error(f'Create exchange error: {e}', exc_info=True)
        return api_error(e)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def cancel_order(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)

    role = request.user.role.code
    if role == 'CUSTOMER':
        if order.customer != request.user:
            return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
        if order.status != 'PENDING':
            return ApiResponse(message="Only pending orders can be cancelled", errors="Invalid status", status_code=400)
    elif role not in ('ADMIN', 'WAREHOUSE'):
        return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)

    serializer = OrderCancelSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message="Validation failed", errors=serializer.errors, status_code=422)
    try:
        updated = _svc.cancel(order, request.user,
                              serializer.validated_data['note_bn'],
                              serializer.validated_data['note_en'])
        mail_service.send_order_cancelled(updated)
        return ApiResponse(message="Order cancelled", data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f"Cancel order error: {e}", exc_info=True)
        return api_error(e, locale_hint=request.LANGUAGE_CODE)


@api_view(['POST'])
@permission_classes([IsAuthenticated])
def pay_order(request, pk):
    """Lets a logged-in customer pay online for their own still-UNPAID
    order (e.g. they chose COD, then changed their mind before it's
    delivered) — reuses SSLCommerzService.initiate_payment on the
    already-existing order (unlike the normal checkout flow, which defers
    creating the order at all until payment confirms; there's nothing to
    defer here since the order already exists)."""
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message="Order not found", errors="Not found", status_code=404)

    if order.is_guest or order.customer != request.user:
        return ApiResponse(message="Permission denied", errors="Forbidden", status_code=403)
    if order.payment_status in ('PAID', 'PARTIAL'):
        return ApiResponse(message="Already paid", errors="This order is already paid", status_code=400)
    if order.status in ('CANCELLED', 'RETURNING', 'RETURNED', 'EXCHANGED'):
        return ApiResponse(message="Cannot pay for this order", errors="Invalid order status", status_code=400)

    payment_method = request.data.get('payment_method', 'SSLCOMMERZ')
    method = PaymentMethod.objects.filter(code=payment_method).first()
    if not method or not method.is_enabled:
        return ApiResponse(
            message="Payment method unavailable",
            errors="This payment method is currently disabled",
            status_code=422,
        )
    try:
        gateway_url = SSLCommerzService().initiate_payment(order, django_settings.BACKEND_URL)
        return ApiResponse(message="Proceed to payment", data={'gateway_url': gateway_url})
    except Exception as e:
        logger.error(f"Pay order error: {e}", exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


# Shipping address stays editable right up through being handed off for
# delivery (ASSIGNED — a delivery person or courier is picked, but hasn't
# physically picked the package up yet) — locked once PICKED, since that's
# the moment it's actually in transit and changing the destination no
# longer reflects where the package is actually headed.
_SHIPPING_EDITABLE_STATUSES = ('PENDING', 'CONFIRMED', 'PACKED', 'ASSIGNED')


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def update_shipping(request, pk):
    try:
        order = SalesOrder.objects.get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)

    if order.status not in _SHIPPING_EDITABLE_STATUSES:
        return ApiResponse(
            message='Shipping address can no longer be changed',
            errors='Order is already in transit or beyond',
            status_code=409,
        )

    allowed = [
        'shipping_name_bn', 'shipping_name_en', 'shipping_phone',
        'shipping_address_bn', 'shipping_address_en',
        'shipping_district', 'shipping_thana', 'shipping_post_code',
    ]
    fields = {k: v for k, v in request.data.items() if k in allowed}
    if not fields:
        return ApiResponse(message='No valid fields', errors='Provide at least one field', status_code=422)

    for k, v in fields.items():
        setattr(order, k, v)
    order.save(update_fields=list(fields.keys()))
    return ApiResponse(message='Shipping updated', data=SalesOrderSerializer(order, context={'request': request}).data)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def detect_shipping_location(request, pk):
    """Backs the shipping-address edit form's refresh button next to
    District/Thana — runs the order's own shipping address text through
    Gemini (see address_location_service.detect_district_thana) instead
    of asking the admin to type these in free-hand or pick from some
    separate location list."""
    try:
        order = SalesOrder.objects.get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)

    address = order.shipping_address_bn or order.shipping_address_en
    if not address:
        return ApiResponse(message='No address to detect from', errors='Shipping address is empty', status_code=422)

    try:
        result = detect_district_thana(address)
        return ApiResponse(message='Location detected', data=result)
    except Exception as e:
        logger.error(f'Detect shipping location error: {e}', exc_info=True)
        return ApiResponse(message=str(e), errors=str(e), status_code=400)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def add_order_item(request, pk):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)

    serializer = AddOrderItemSerializer(data=request.data)
    if not serializer.is_valid():
        return ApiResponse(message='Validation failed', errors=serializer.errors, status_code=422)
    d = serializer.validated_data

    try:
        product = Product.objects.get(pk=d['product_id'])
        variant = ProductVariant.objects.get(pk=d['variant_id']) if d.get('variant_id') else None
        updated = _svc.add_item(order, product, d['quantity'], request.user, variant=variant)
        return ApiResponse(message='Item added', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Add order item error: {e}', exc_info=True)
        return api_error(e)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def update_order_item(request, pk, item_id):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        item = order.items.select_related('product').get(pk=item_id)
    except order.items.model.DoesNotExist:
        return ApiResponse(message='Order item not found', errors='Not found', status_code=404)

    has_quantity = 'quantity' in request.data
    has_price    = 'unit_price' in request.data

    if not has_quantity and not has_price:
        return ApiResponse(message='Validation failed', errors='Nothing to update', status_code=422)

    try:
        if has_quantity:
            new_quantity = Decimal(str(request.data.get('quantity')))
        if has_price:
            new_unit_price = Decimal(str(request.data.get('unit_price')))
    except Exception:
        return ApiResponse(message='Validation failed', errors='Invalid quantity or price', status_code=422)

    try:
        updated = order
        if has_quantity:
            updated = _svc.update_item_quantity(order, item, new_quantity, request.user)
        if has_price:
            # Re-fetch — update_item_quantity (if it also ran above) already
            # saved/recalculated the order, so this must act on the same
            # in-memory item/order rather than stale pre-quantity-change state.
            item = order.items.select_related('product').get(pk=item_id)
            updated = _svc.update_item_price(order, item, new_unit_price, request.user)
        return ApiResponse(message='Item updated', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Update order item error: {e}', exc_info=True)
        return api_error(e)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('orders', 'edit')])
def delete_order_item(request, pk, item_id):
    try:
        order = _svc.get_order(pk)
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    try:
        item = order.items.select_related('product').get(pk=item_id)
    except order.items.model.DoesNotExist:
        return ApiResponse(message='Order item not found', errors='Not found', status_code=404)

    try:
        updated = _svc.delete_item(order, item, request.user)
        return ApiResponse(message='Item removed', data=SalesOrderSerializer(updated, context={'request': request}).data)
    except Exception as e:
        logger.error(f'Delete order item error: {e}', exc_info=True)
        return api_error(e)


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('reports_sales', 'view')])
def get_sales_report(request):
    data = _svc.get_sales_report({
        'from':            request.query_params.get('from', ''),
        'to':              request.query_params.get('to', ''),
        'status':          request.query_params.get('status', ''),
        'payment_status':  request.query_params.get('payment_status', ''),
        'payment_method':  request.query_params.get('payment_method', ''),
        # COGS/delivery-expense/profit are financial internals — same
        # admin-only gate as SalesOrderSerializer.get_net_profit, just
        # applied at the report level instead of per-order.
        'include_profit':  request.user.role.code == 'ADMIN',
    })
    return ApiResponse(message='Sales report retrieved', data=data)


@api_view(['POST'])
@permission_classes([AllowAny])
def track_order(request, pk):
    """The order-confirmation page reports a new website order once: which ad
    (if any) the customer came from, plus the Meta Purchase event. Needs the
    order number too, so a bare id isn't enough. See meta_events_service."""
    from api.services import meta_events_service as mes
    try:
        order = SalesOrder.objects.prefetch_related('items').get(**order_pk_filter(pk))
    except (SalesOrder.DoesNotExist, ValueError, ValidationError):
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    d = request.data
    if str(d.get('order_number') or '') != order.order_number or order.source != 'WEBSITE':
        return ApiResponse(message='Order not found', errors='Not found', status_code=404)
    if timezone.now() - order.created_at > mes.REPORT_WINDOW:
        return ApiResponse(message='Too late', errors='expired', status_code=410)
    fwd = request.META.get('HTTP_X_FORWARDED_FOR', '')
    ip = fwd.split(',')[0].strip() if fwd else request.META.get('REMOTE_ADDR', '')
    data = mes.record(
        order, attribution=d.get('attribution'), fbp=str(d.get('fbp') or ''), fbc=str(d.get('fbc') or ''),
        url=str(d.get('url') or ''), ip=ip, user_agent=request.META.get('HTTP_USER_AGENT', ''),
    )
    return ApiResponse(message='OK', data=data)

