from django.conf import settings
from django.db import transaction
from django.shortcuts import get_object_or_404
from drf_yasg.utils import swagger_auto_schema
from drf_yasg import openapi

from django.http import Http404, HttpResponse
from rest_framework import status
from rest_framework.decorators import action
from rest_framework.exceptions import ValidationError
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from core.base_views import CustomRetrieveAPIView, CustomCreateListUpdateDestroyViewSet, CustomUpdateAPIView, \
    CustomListAPIView, CustomCreateAPIView
from order.checkout import (
    CheckoutError,
    handle_digipay_callback,
    handle_torobpay_callback,
    handle_zarinpal_callback,
    read_digipay_payment,
    read_torobpay_payment,
    start_order_payment,
    start_digipay_request,
    start_torobpay_request,
)
from order.enums import PaymentStatus
from order.models import OrderConfig, OrderItem, PaymentMethod
from order.serializers import OrderRetrieveSerializer, AddCartItemSerializer, SelectDeliveryAddressSerializer, \
    DeliveryMethodListSerializer, SelectDeliveryMethodSerializer, OrderConfigSerializer, PaymentMethodListSerializer, \
    SubmitOrderPaymentSerializer
from order.utilities import sync_draft_order, get_draft_order, get_available_delivery_methods, get_order_config
from order.digipay import DigiPayError
from order.torobpay import TorobPayError, check_eligibility
from order.zarinpal import ZarinpalError


class OrderConfigRetrieveView(CustomRetrieveAPIView):
    serializer_class = OrderConfigSerializer
    permission_classes = [AllowAny]

    def get_object(self):
        return get_order_config() or OrderConfig()


class CartRetrieveView(CustomRetrieveAPIView):
    serializer_class = OrderRetrieveSerializer

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                name='guest_uid',
                in_=openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False
            )
        ]
    )
    def get(self, request, *args, **kwargs):
        return super().get(request, *args, **kwargs)

    def get_object(self):
        guest_uid = self.request.query_params.get('guest_uid')
        user = self.request.user

        draft_order = get_draft_order(user, guest_uid)

        if not draft_order:
            raise Http404

        draft_order = sync_draft_order(draft_order)

        if not draft_order:
            raise Http404

        return draft_order


class CartItemViewSet(CustomCreateListUpdateDestroyViewSet):
    http_method_names = ("post", "delete")

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                name="guest_uid",
                in_=openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False
            )
        ]
    )
    def destroy(self, request, *args, **kwargs):
        instance = self.get_object()
        order = instance.order

        with transaction.atomic():
            instance.force_delete()
            sync_draft_order(order)

        return Response(
            {"message": "Instance delete successfully"},
            status=status.HTTP_204_NO_CONTENT
        )

    @swagger_auto_schema(
        manual_parameters=[
            openapi.Parameter(
                name="guest_uid",
                in_=openapi.IN_QUERY,
                type=openapi.TYPE_STRING,
                format=openapi.FORMAT_UUID,
                required=False
            )
        ]
    )
    @action(detail=True, methods=("delete",))
    def decrease(self, request, *args, **kwargs):
        instance = self.get_object()
        order = instance.order

        with transaction.atomic():
            instance.count -= 1

            if instance.count <= 0:
                instance.force_delete()
            else:
                instance.save(update_fields=("count",))

            sync_draft_order(order)

        return Response(
            {"message": "Item decreased successfully"},
            status=status.HTTP_204_NO_CONTENT
        )

    def get_object(self):
        guest_uid = self.request.query_params.get("guest_uid")
        user = self.request.user
        pk = self.kwargs["pk"]

        draft_order = get_draft_order(user, guest_uid)

        if draft_order:
            return get_object_or_404(OrderItem, order=draft_order, id=pk)

        raise Http404

    def get_serializer_class(self):
        if self.request.method == "POST":
            return AddCartItemSerializer


class SelectDeliveryAddressView(CustomUpdateAPIView):
    serializer_class = SelectDeliveryAddressSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["put"]

    def get_object(self):
        order = get_draft_order(self.request.user)

        if not order:
            raise Http404

        return order


class PaymentMethodListView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        _ensure_digipay_method()
        _ensure_torobpay_method()
        methods = PaymentMethod.objects.filter(is_active=True).order_by("id")
        data = list(PaymentMethodListSerializer(methods, many=True).data)
        return Response({
            "message": "Instances listed successfully",
            "results": data,
            "data": data,
        })


def _ensure_digipay_method():
    method, _created = PaymentMethod.objects.get_or_create(
        code="digipay",
        defaults={
            "name": "خرید اعتباری دیجی‌پی",
            "description": "پرداخت اعتباری و اقساطی با دیجی‌پی",
            "is_active": True,
        },
    )
    if not method.is_active:
        method.is_active = True
        method.save(update_fields=("is_active",))


def _ensure_torobpay_method():
    method, _created = PaymentMethod.objects.get_or_create(
        code="torobpay",
        defaults={
            "name": "خرید اعتباری ترب‌پی",
            "description": "پرداخت اقساطی با ترب‌پی",
            "is_active": True,
        },
    )
    if not method.is_active:
        method.is_active = True
        method.save(update_fields=("is_active",))


class DeliveryMethodListView(CustomListAPIView):
    serializer_class = DeliveryMethodListSerializer
    permission_classes = [IsAuthenticated]

    def get_queryset(self):
        order = get_draft_order(self.request.user)

        if not order:
            raise Http404

        order = sync_draft_order(order)

        if not order:
            raise Http404

        if not order.delivery_address:
            raise ValidationError({
                "message": "Invalid inputs",
                "details": [{"message": "ابتدا آدرس ارسال را انتخاب کنید.", "reason": "delivery_address"}],
            })

        self.order = order
        return get_available_delivery_methods(order)

    def get_serializer_context(self):
        context = super().get_serializer_context()
        context["order"] = self.order
        return context


class SubmitOrderPaymentView(CustomCreateAPIView):
    serializer_class = SubmitOrderPaymentSerializer
    permission_classes = [IsAuthenticated]

    def post(self, request, *args, **kwargs):
        serializer = self.get_serializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            result = start_order_payment(
                user=request.user,
                payment_method_id=serializer.validated_data["payment_method_id"],
                request=request,
            )
        except CheckoutError as exc:
            raise ValidationError({
                "message": "Invalid inputs",
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        except (ZarinpalError, TorobPayError) as exc:
            raise ValidationError({
                "message": "Invalid inputs",
                "details": [{"message": str(exc), "reason": "payment"}],
            })

        return Response(
            {
                "message": "انتقال به درگاه پرداخت",
                "data": {
                    "order_id": result.order.id,
                    "tracking_code": result.order.tracking_code,
                    "payment_id": result.payment.id,
                    "amount": result.payment.amount,
                    "payment_url": result.payment_url,
                },
            },
            status=status.HTTP_201_CREATED,
        )


class TorobPayEligibleView(APIView):
    permission_classes = [AllowAny]

    def get(self, request):
        return Response(check_eligibility(request.query_params.get("amount")))


class TorobPayRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            result = start_torobpay_request(
                user=request.user,
                order_id=request.data.get("orderId"),
                request=request,
            )
        except CheckoutError as exc:
            raise ValidationError({
                "message": exc.message,
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        except TorobPayError as exc:
            raise ValidationError({
                "message": str(exc),
                "details": [{"message": str(exc), "reason": "payment"}],
            })
        return Response({"paymentUrl": result.payment_url})


class TorobPayCallbackView(APIView):
    permission_classes = [AllowAny]

    def post(self, request, db_alias):
        try:
            payment = handle_torobpay_callback(
                db_alias=db_alias,
                transaction_id=request.data.get("transactionId"),
                gateway_state=request.data.get("state"),
                gateway_amount=request.data.get("amount"),
            )
        except CheckoutError as exc:
            raise ValidationError({
                "message": exc.message,
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        except TorobPayError as exc:
            raise ValidationError({
                "message": str(exc),
                "details": [{"message": str(exc), "reason": "payment"}],
            })
        return _torobpay_shop_redirect(payment.order_id)


class TorobPayStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            payload = read_torobpay_payment(request.user, request.query_params.get("orderId"))
        except CheckoutError as exc:
            raise ValidationError({
                "message": exc.message,
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        return Response(payload)


def _torobpay_shop_redirect(order_id):
    return _shop_payment_redirect(order_id, "torob")


class DigiPayRequestView(APIView):
    permission_classes = [IsAuthenticated]

    def post(self, request):
        try:
            result = start_digipay_request(
                user=request.user,
                order_id=request.data.get("orderId"),
                request=request,
            )
        except CheckoutError as exc:
            raise ValidationError({
                "message": exc.message,
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        except DigiPayError as exc:
            raise ValidationError({
                "message": str(exc),
                "details": [{"message": str(exc), "reason": "payment"}],
            })
        return Response({"paymentUrl": result.payment_url})


class DigiPayCallbackView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, db_alias):
        return self._callback(db_alias, request.query_params)

    def post(self, request, db_alias):
        return self._callback(db_alias, request.data)

    def _callback(self, db_alias, source):
        try:
            payment = handle_digipay_callback(
                db_alias=db_alias,
                provider_id=source.get("providerId"),
                gateway_amount=source.get("amount"),
                tracking_code=source.get("trackingCode"),
                gateway_result=source.get("result"),
                purchase_type=source.get("type"),
            )
        except CheckoutError as exc:
            raise ValidationError({
                "message": exc.message,
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        except DigiPayError as exc:
            raise ValidationError({
                "message": str(exc),
                "details": [{"message": str(exc), "reason": "payment"}],
            })
        return _shop_payment_redirect(payment.order_id, "digipay")


class DigiPayStatusView(APIView):
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            payload = read_digipay_payment(request.user, request.query_params.get("orderId"))
        except CheckoutError as exc:
            raise ValidationError({
                "message": exc.message,
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        return Response(payload)


def _shop_payment_redirect(order_id, method):
    base = (getattr(settings, "SHOP_PUBLIC_URL", "") or "").strip().rstrip("/")
    if not base:
        return Response({"orderId": order_id, "method": method})
    response = HttpResponse(status=303)
    response["Location"] = f"{base}/payment/callback?method={method}&orderId={order_id}"
    return response


class ZarinpalCallbackView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, db_alias):
        try:
            payment = handle_zarinpal_callback(
                db_alias=db_alias,
                authority=request.query_params.get("Authority"),
                gateway_status=request.query_params.get("Status"),
            )
        except CheckoutError as exc:
            raise ValidationError({
                "message": "Invalid inputs",
                "details": [{"message": exc.message, "reason": exc.reason}],
            })
        except ZarinpalError as exc:
            raise ValidationError({
                "message": "Invalid inputs",
                "details": [{"message": str(exc), "reason": "payment"}],
            })

        paid = payment.status == PaymentStatus.SUCCESS
        return Response({
            "message": "پرداخت با موفقیت انجام شد." if paid else "پرداخت انجام نشد.",
            "data": {
                "order_id": payment.order_id,
                "tracking_code": payment.order.tracking_code,
                "payment_id": payment.id,
                "ref_id": payment.tracking_code,
                "status": payment.order.status if paid else payment.status,
            },
        })


class SelectDeliveryMethodView(CustomUpdateAPIView):
    serializer_class = SelectDeliveryMethodSerializer
    permission_classes = [IsAuthenticated]
    http_method_names = ["put"]

    def get_object(self):
        order = get_draft_order(self.request.user)

        if not order:
            raise Http404

        order = sync_draft_order(order)

        if not order:
            raise Http404

        return order
