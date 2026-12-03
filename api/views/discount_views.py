import logging
from rest_framework import serializers as drf_serializers
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from api.models import Discount, Product
from api.permissions import has_permission
from api.utils.response import ApiResponse
from api.utils.pagination import paginate_queryset

logger = logging.getLogger(__name__)


class DiscountSerializer(drf_serializers.ModelSerializer):
    product_name_bn = drf_serializers.CharField(source='product.name_bn', read_only=True)
    product_name_en = drf_serializers.CharField(source='product.name_en', read_only=True)
    product_sku     = drf_serializers.CharField(source='product.sku', read_only=True)
    product_image   = drf_serializers.SerializerMethodField()

    class Meta:
        model  = Discount
        fields = ['id', 'product', 'product_name_bn', 'product_name_en', 'product_sku', 'product_image',
                  'discount_type', 'discount_value', 'scope', 'free_delivery', 'note', 'is_active',
                  'start_date', 'end_date', 'created_at']
        read_only_fields = ['id', 'created_at']

    def get_product_image(self, obj):
        image = obj.product.images.first()
        if not image:
            return None
        request = self.context.get('request')
        return request.build_absolute_uri(image.image.url) if request else image.image.url

    def validate(self, attrs):
        # discount_value defaults to 0 at the model level specifically so a
        # free_delivery-only promotion (no price cut) can be created — but
        # a discount that's neither a real price cut NOR free delivery
        # does nothing at all, which is almost certainly a mistake (an
        # empty discount-value field left blank), not an intentional
        # no-op discount. self.instance covers a partial update (PATCH)
        # that doesn't resend every field.
        discount_value = attrs.get('discount_value', getattr(self.instance, 'discount_value', None))
        free_delivery  = attrs.get('free_delivery', getattr(self.instance, 'free_delivery', False))
        if not free_delivery and (discount_value is None or discount_value <= 0):
            raise drf_serializers.ValidationError({
                'discount_value': 'শূন্যের বেশি একটি ছাড়ের পরিমাণ দিন, অথবা ফ্রি ডেলিভারি চালু করুন।',
            })
        return attrs


@api_view(['GET'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'view')])
def list_discounts(request):
    product_id = request.query_params.get('product')
    category_id = request.query_params.get('category')
    brand_id = request.query_params.get('brand')
    qs = Discount.objects.select_related('product').prefetch_related('product__images').order_by('-created_at')
    if product_id:
        qs = qs.filter(product_id=product_id)
    if category_id:
        qs = qs.filter(product__category_id=category_id)
    if brand_id:
        qs = qs.filter(product__brand_id=brand_id)
    page_data, pagination = paginate_queryset(qs, request)
    return ApiResponse(
        message="Discounts retrieved",
        data=DiscountSerializer(page_data, many=True, context={'request': request}).data,
        pagination=pagination,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'create')])
def create_discount(request):
    s = DiscountSerializer(data=request.data, context={'request': request})
    if not s.is_valid():
        return ApiResponse(message="Validation failed", errors=s.errors, status_code=422)
    discount = s.save()
    return ApiResponse(message="Discount created", data=DiscountSerializer(discount, context={'request': request}).data, status_code=201)


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'create')])
def bulk_create_discount(request):
    product_ids = request.data.get('product_ids')
    if not product_ids or not isinstance(product_ids, list):
        return ApiResponse(
            message="Validation failed",
            errors={'product_ids': 'Provide a non-empty list of product IDs'},
            status_code=422,
        )
    if not Product.objects.filter(id__in=product_ids).count() == len(set(product_ids)):
        return ApiResponse(message="Validation failed", errors={'product_ids': 'One or more products not found'}, status_code=422)

    shared = {k: request.data.get(k) for k in ('discount_type', 'discount_value', 'scope', 'free_delivery', 'note', 'start_date', 'end_date') if k in request.data}

    created, errors = [], {}
    for pid in product_ids:
        s = DiscountSerializer(data={**shared, 'product': pid}, context={'request': request})
        if s.is_valid():
            created.append(s.save())
        else:
            errors[pid] = s.errors

    return ApiResponse(
        message=f"{len(created)} discount(s) created" + (f", {len(errors)} failed" if errors else ""),
        data=DiscountSerializer(created, many=True, context={'request': request}).data,
        errors=errors or None,
        status_code=201 if created else 422,
    )


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'edit')])
def toggle_discount(request, pk):
    try:
        discount = Discount.objects.get(pk=pk)
        discount.is_active = not discount.is_active
        discount.save(update_fields=['is_active'])
        return ApiResponse(message="Updated", data=DiscountSerializer(discount, context={'request': request}).data)
    except Discount.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'edit')])
def update_discount(request, pk):
    try:
        discount = Discount.objects.get(pk=pk)
    except Discount.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)
    s = DiscountSerializer(discount, data=request.data, partial=True, context={'request': request})
    if not s.is_valid():
        return ApiResponse(message="Validation failed", errors=s.errors, status_code=422)
    s.save()
    return ApiResponse(message="Discount updated", data=DiscountSerializer(discount, context={'request': request}).data)


@api_view(['DELETE'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'delete')])
def delete_discount(request, pk):
    try:
        Discount.objects.get(pk=pk).delete()
        return ApiResponse(message="Deleted")
    except Discount.DoesNotExist:
        return ApiResponse(message="Not found", errors="Not found", status_code=404)


@api_view(['PATCH'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'edit')])
def bulk_update_discount(request):
    """Applies the same partial field changes to several discounts at once
    — e.g. extending the end_date or switching scope on a batch picked from
    the list page — mirroring bulk_create_discount's per-item validation
    loop so one invalid discount_value among the batch doesn't block the
    rest from updating."""
    ids = request.data.get('ids')
    if not ids or not isinstance(ids, list):
        return ApiResponse(
            message="Validation failed",
            errors={'ids': 'Provide a non-empty list of discount IDs'},
            status_code=422,
        )

    fields = {k: request.data.get(k) for k in ('discount_type', 'discount_value', 'scope', 'free_delivery', 'note', 'is_active', 'start_date', 'end_date') if k in request.data}
    if not fields:
        return ApiResponse(message="Validation failed", errors={'fields': 'Provide at least one field to update'}, status_code=422)

    discounts = list(Discount.objects.filter(id__in=ids))
    updated, errors = [], {}
    for discount in discounts:
        s = DiscountSerializer(discount, data=fields, partial=True, context={'request': request})
        if s.is_valid():
            s.save()
            updated.append(discount)
        else:
            errors[str(discount.id)] = s.errors

    return ApiResponse(
        message=f"{len(updated)} discount(s) updated" + (f", {len(errors)} failed" if errors else ""),
        data=DiscountSerializer(updated, many=True, context={'request': request}).data,
        errors=errors or None,
        status_code=200 if updated else 422,
    )


@api_view(['POST'])
@permission_classes([IsAuthenticated, has_permission('discounts', 'delete')])
def bulk_delete_discount(request):
    ids = request.data.get('ids')
    if not ids or not isinstance(ids, list):
        return ApiResponse(
            message="Validation failed",
            errors={'ids': 'Provide a non-empty list of discount IDs'},
            status_code=422,
        )
    deleted_count, _ = Discount.objects.filter(id__in=ids).delete()
    return ApiResponse(message=f"{deleted_count} discount(s) deleted", data={'deleted': deleted_count})
