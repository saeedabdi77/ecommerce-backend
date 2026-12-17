import logging
import uuid
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.urls import reverse
from django.utils import timezone

from config.middleware import _tenant_local
from order.enums import OrderStatus, PaymentStatus
from order.models import Order, OrderItemProduct, Payment, PaymentMethod
from order.utilities import (
    ORDER_REGISTRATION_DISABLED_MESSAGE,
    get_available_payment_methods,
    get_draft_order,
    is_order_registration_enabled,
    sync_draft_order,
)
from order.digipay import (
    DELIVERY_PURCHASE_TYPES,
    DIGIPAY_CODE,
    DURABLE_PRODUCT_TYPE,
    DigiPayError,
    amount_to_rial as digipay_amount_to_rial,
    get_digipay_client,
    normalize_cell_number,
    pack_pending_reference,
    unpack_pending_reference,
)
from order.torobpay import TOROBPAY_CODE, TorobPayError, amount_to_rial, get_torobpay_client
from order.zarinpal import ZarinpalError, get_zarinpal_client
from product.enums import ProductState
from product.models import Product

ZARINPAL_CODE = "zarinpal"
logger = logging.getLogger(__name__)


def _db_alias():
    return getattr(_tenant_local, "db", "default")


def _atomic():
    return transaction.atomic(using=_db_alias())


class CheckoutError(Exception):
    def __init__(self, message, reason):
        super().__init__(message)
        self.message = message
        self.reason = reason


class PaymentStart:
    def __init__(self, order, payment, payment_url):
        self.order = order
        self.payment = payment
        self.payment_url = payment_url


def start_order_payment(user, payment_method_id, request):
    order = get_draft_order(user)
    if order is None:
        raise CheckoutError("سبد خرید پیدا نشد.", "order")

    if not is_order_registration_enabled():
        raise CheckoutError(ORDER_REGISTRATION_DISABLED_MESSAGE, "registration_enabled")

    method = _payment_method(order, payment_method_id)
    order = _reserve_and_submit(order.id)
    if order is None:
        raise CheckoutError("سبد خرید پیدا نشد.", "order")
    return _create_gateway_payment(order, method, request, user)


def _reserve_and_submit(order_id):
    with _atomic():
        order = Order.objects.select_for_update().filter(pk=order_id, status=OrderStatus.DRAFT).first()
        if order is None:
            return Order.objects.filter(pk=order_id, status=OrderStatus.SUBMITTED).first()

        if not (order.first_name or "").strip() or not (order.last_name or "").strip():
            raise CheckoutError("نام و نام خانوادگی را همراه آدرس ارسال کنید.", "first_name")

        order = sync_draft_order(order)
        if order is None:
            raise CheckoutError("سبد خرید خالی است.", "order")

        _require_delivery(order)
        if order.payable_total <= 0:
            raise CheckoutError("مبلغ سفارش نامعتبر است.", "amount")

        _reserve_products(order)
        order.status = OrderStatus.SUBMITTED
        order.save(update_fields=("status",))
        return order


def _require_delivery(order):
    if not order.delivery_address_id:
        raise CheckoutError("ابتدا آدرس ارسال را انتخاب کنید.", "delivery_address")
    if not order.delivery_method_id:
        raise CheckoutError("ابتدا روش ارسال را انتخاب کنید.", "delivery_method")


def _payment_method(order, payment_method_id):
    method = get_available_payment_methods(order).filter(id=payment_method_id).first()
    if method is None:
        raise CheckoutError("روش پرداخت معتبر نیست.", "payment_method_id")
    if method.code not in PAYMENT_GATEWAYS:
        raise CheckoutError("روش پرداخت پشتیبانی نمی‌شود.", "payment_method_id")
    return method


def _reserve_products(order):
    items = order.items.select_related("product_type").order_by("id")
    for item in items:
        products = list(
            Product.objects.select_for_update()
            .filter(product_type_id=item.product_type_id, state=ProductState.IN_WAREHOUSE)
            .order_by("id")[:item.count]
        )
        if len(products) < item.count:
            raise CheckoutError("موجودی این محصول کافی نیست.", "product_type")

        for product in products:
            OrderItemProduct.objects.create(order_item=item, product=product)
        Product.objects.filter(pk__in=[product.pk for product in products]).update(state=ProductState.RESERVED)


def _create_gateway_payment(order, method, request, user):
    start_gateway = PAYMENT_GATEWAYS.get(method.code)
    if start_gateway is None:
        raise CheckoutError("روش پرداخت پشتیبانی نمی‌شود.", "payment_method_id")
    return start_gateway(order, method, request, user)


def _start_zarinpal_payment(order, method, request, user):
    client = get_zarinpal_client()
    requested = client.request_payment(
        amount=order.payable_total,
        description=f"سفارش {order.tracking_code}",
        callback_url=_zarinpal_callback_url(request),
        mobile=getattr(user, "phone_number", None) or None,
        email=getattr(user, "email", None) or None,
        order_id=order.tracking_code,
    )

    payment = Payment.objects.create(
        order=order,
        payment_method=method,
        amount=order.payable_total,
        status=PaymentStatus.PENDING,
        gateway_transaction_id=requested.authority,
    )
    return PaymentStart(order=order, payment=payment, payment_url=requested.payment_url)


PAYMENT_GATEWAYS = {
    ZARINPAL_CODE: _start_zarinpal_payment,
}


def start_torobpay_request(user, order_id, request):
    try:
        order_id = int(order_id)
    except (TypeError, ValueError) as exc:
        raise CheckoutError("سفارش پیدا نشد.", "orderId") from exc

    order = Order.objects.filter(pk=order_id, user=user).first()
    if order is None:
        raise CheckoutError("سفارش پیدا نشد.", "orderId")
    if order.status == OrderStatus.PAID:
        raise CheckoutError("این سفارش قبلاً پرداخت شده است.", "orderId")
    if order.status == OrderStatus.DRAFT:
        if not is_order_registration_enabled():
            raise CheckoutError(ORDER_REGISTRATION_DISABLED_MESSAGE, "registration_enabled")
        order = _reserve_and_submit(order.id)
        if order is None:
            raise CheckoutError("سبد خرید پیدا نشد.", "orderId")
    elif order.status != OrderStatus.SUBMITTED:
        raise CheckoutError("این سفارش قابل پرداخت نیست.", "orderId")

    order = (
        Order.objects.select_related("delivery_address__city__province", "user")
        .prefetch_related("items__product_type__category")
        .get(pk=order.pk)
    )
    address = order.delivery_address
    detail = (address.address_detail or "").strip() if address is not None else ""
    postal_code = (address.postal_code or "").strip() if address is not None else ""
    if not detail or address is None or address.city_id is None or address.city.province_id is None:
        raise CheckoutError("برای پرداخت با ترب‌پی آدرس را کامل کنید.", "address")
    if not postal_code:
        raise CheckoutError("برای پرداخت با ترب‌پی کد پستی را در آدرس وارد کنید.", "postal_code")

    full_name = f"{(order.first_name or '').strip()} {(order.last_name or '').strip()}".strip()
    if not full_name:
        raise CheckoutError("نام و نام خانوادگی را همراه آدرس ارسال کنید.", "first_name")
    phone = (getattr(user, "phone_number", None) or order.buyer_phone or "").strip()
    if not phone:
        raise CheckoutError("شماره موبایل خریدار لازم است.", "mobile")

    amount_rial = amount_to_rial(order.payable_total)
    cart_items = []
    for item in order.items.all():
        category = ""
        if item.product_type_id and item.product_type.category_id:
            category = item.product_type.category.name
        cart_items.append({
            "id": str(item.product_type_id),
            "name": item.product_type.name,
            "count": item.count,
            "amount": amount_to_rial(item.price),
            "category": category or "other",
            "commissionType": 0,
        })
    if not cart_items:
        raise CheckoutError("سبد خرید خالی است.", "order")

    method = _torobpay_method()
    transaction_id = uuid.uuid4().hex
    payment = Payment.objects.create(
        order=order,
        payment_method=method,
        amount=order.payable_total,
        status=PaymentStatus.PENDING,
        gateway_transaction_id=transaction_id,
    )
    try:
        requested = get_torobpay_client().request_payment({
            "amount": amount_rial,
            "paymentMethodTypeDto": "ONLINE_CREDIT",
            "returnURL": _torobpay_callback_url(request),
            "transactionId": transaction_id,
            "mobile": phone,
            "cartList": [{
                "cartId": str(order.pk),
                "totalAmount": amount_rial,
                "taxAmount": 0,
                "shippingAmount": amount_to_rial(order.delivery_cost or 0),
                "isTaxIncluded": True,
                "isShipmentIncluded": True,
                "cartItems": cart_items,
            }],
            "address": detail,
            "postalCode": postal_code,
            "customer_full_name": full_name,
            "city": address.city.name,
            "province": address.city.province.name,
            "registration_phone_number": phone,
        })
    except TorobPayError:
        _mark_payment_failed(payment.id)
        raise

    payment.gateway_token = requested.payment_token
    payment.save(update_fields=("gateway_token",))
    return PaymentStart(order=order, payment=payment, payment_url=requested.payment_page_url)


def _torobpay_method():
    method = PaymentMethod.objects.filter(code=TOROBPAY_CODE).first()
    if method is None:
        raise CheckoutError("روش پرداخت ترب‌پی پیدا نشد.", "payment")
    return method


def _torobpay_callback_url(request):
    db_alias = getattr(request, "db_alias", None) or "default"
    return request.build_absolute_uri(reverse("torobpay-callback", kwargs={"db_alias": db_alias}))


def _zarinpal_callback_url(request):
    db_alias = getattr(request, "db_alias", None) or "default"
    return request.build_absolute_uri(reverse("zarinpal-callback", kwargs={"db_alias": db_alias}))


def handle_torobpay_callback(db_alias, transaction_id, gateway_state, gateway_amount):
    if db_alias not in settings.DATABASES:
        raise CheckoutError("فروشگاه نامعتبر است.", "tenant")
    if not transaction_id:
        raise CheckoutError("شناسه پرداخت ارسال نشده است.", "transactionId")

    _tenant_local.db = db_alias
    payment = (
        Payment.objects.filter(gateway_transaction_id=transaction_id)
        .select_related("order")
        .first()
    )
    if payment is None:
        raise CheckoutError("پرداخت پیدا نشد.", "transactionId")
    if payment.status == PaymentStatus.SUCCESS and payment.order.status == OrderStatus.PAID:
        return payment
    if (gateway_state or "").strip().upper() != "OK":
        _mark_payment_canceled(payment.id)
        payment.refresh_from_db()
        return payment
    return _confirm_torobpay_payment(payment, gateway_amount)


def read_torobpay_payment(user, order_id):
    try:
        order_id = int(order_id)
    except (TypeError, ValueError) as exc:
        raise CheckoutError("سفارش پیدا نشد.", "orderId") from exc
    order = Order.objects.filter(pk=order_id, user=user).first()
    if order is None:
        raise CheckoutError("سفارش پیدا نشد.", "orderId")
    payment = (
        order.payments.filter(payment_method__code=TOROBPAY_CODE)
        .order_by("-id")
        .first()
    )
    if payment is None:
        return {"success": False, "message": "پرداختی برای این سفارش ثبت نشده است."}
    if payment.status == PaymentStatus.PENDING and payment.gateway_token:
        age = timezone.now() - payment.created_at
        if age <= timedelta(minutes=10):
            _confirm_torobpay_payment(payment, amount_to_rial(payment.amount))
            payment.refresh_from_db()
    return _torobpay_status_payload(payment)


def _confirm_torobpay_payment(payment, gateway_amount):
    payment = Payment.objects.select_related("order").get(pk=payment.pk)
    if payment.status == PaymentStatus.SUCCESS and payment.order.status == OrderStatus.PAID:
        return payment
    if payment.status != PaymentStatus.PENDING:
        return payment
    if not payment.gateway_token:
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    try:
        reported = int(gateway_amount)
    except (TypeError, ValueError):
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    if reported != amount_to_rial(payment.amount):
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment

    if not _goods_are_deliverable(payment.order):
        _undo_undeliverable_payment(payment)
        payment.refresh_from_db()
        return payment

    client = get_torobpay_client()
    try:
        verification = client.verify_payment(payment.gateway_token)
    except TorobPayError as exc:
        if exc.code is not None:
            _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    try:
        settlement = client.settle_payment(payment.gateway_token)
    except TorobPayError:
        payment.refresh_from_db()
        return payment
    return finalize_successful_payment(payment.id, settlement.transaction_id or verification.transaction_id)


def _undo_undeliverable_payment(payment):
    client = get_torobpay_client()
    within_revert_window = timezone.now() - payment.created_at < timedelta(minutes=30)
    try:
        if within_revert_window:
            client.revert_payment(payment.gateway_token)
        else:
            client.cancel_payment(payment.gateway_token)
    except TorobPayError:
        _mark_payment_failed(payment.id)
        return
    _mark_payment_canceled(payment.id)


def _goods_are_deliverable(order):
    items = list(order.items.all())
    if not items:
        return False
    for item in items:
        reserved = OrderItemProduct.objects.filter(
            order_item=item,
            product__state=ProductState.RESERVED,
        ).count()
        if reserved < item.count:
            return False
    return True


def _torobpay_status_payload(payment):
    payment.refresh_from_db()
    order = payment.order
    if payment.status == PaymentStatus.SUCCESS and order.status == OrderStatus.PAID:
        payload = {"success": True}
        if payment.tracking_code:
            payload["refId"] = payment.tracking_code
        return payload
    return {"success": False, "message": "پرداخت انجام نشد."}


def start_digipay_request(user, order_id, request):
    try:
        order_id = int(order_id)
    except (TypeError, ValueError) as exc:
        raise CheckoutError("سفارش پیدا نشد.", "orderId") from exc

    order = Order.objects.filter(pk=order_id, user=user).first()
    if order is None:
        raise CheckoutError("سفارش پیدا نشد.", "orderId")
    if order.status == OrderStatus.PAID:
        raise CheckoutError("این سفارش قبلاً پرداخت شده است.", "orderId")
    if order.status == OrderStatus.DRAFT:
        if not is_order_registration_enabled():
            raise CheckoutError(ORDER_REGISTRATION_DISABLED_MESSAGE, "registration_enabled")
        order = _reserve_and_submit(order.id)
        if order is None:
            raise CheckoutError("سبد خرید پیدا نشد.", "orderId")
    elif order.status != OrderStatus.SUBMITTED:
        raise CheckoutError("این سفارش قابل پرداخت نیست.", "orderId")

    order = Order.objects.prefetch_related("items__product_type__brand").get(pk=order.pk)
    phone = (getattr(user, "phone_number", None) or order.buyer_phone or "").strip()
    try:
        cell_number = normalize_cell_number(phone)
    except DigiPayError as exc:
        raise CheckoutError(str(exc), "mobile") from exc

    amount_rial = digipay_amount_to_rial(order.payable_total)
    basket_items = []
    for item in order.items.all():
        brand = "other"
        if item.product_type_id and item.product_type.brand_id:
            brand = item.product_type.brand.name
        basket_items.append({
            "productCode": str(item.product_type_id),
            "brand": brand,
            "productType": DURABLE_PRODUCT_TYPE,
            "count": item.count,
        })
    if not basket_items:
        raise CheckoutError("سبد خرید خالی است.", "order")

    method = _digipay_method()
    provider_id = uuid.uuid4().hex
    payment = Payment.objects.create(
        order=order,
        payment_method=method,
        amount=order.payable_total,
        status=PaymentStatus.PENDING,
        gateway_transaction_id=provider_id,
    )
    try:
        ticket = get_digipay_client().create_ticket(
            amount=amount_rial,
            cell_number=cell_number,
            provider_id=provider_id,
            callback_url=_digipay_callback_url(request),
            basket={"basketId": str(order.pk)[:30], "items": basket_items},
        )
    except DigiPayError:
        _mark_payment_failed(payment.id)
        raise

    return PaymentStart(order=order, payment=payment, payment_url=ticket.redirect_url)


def _digipay_method():
    method = PaymentMethod.objects.filter(code=DIGIPAY_CODE).first()
    if method is None:
        raise CheckoutError("روش پرداخت دیجی‌پی پیدا نشد.", "payment")
    return method


def _digipay_callback_url(request):
    db_alias = getattr(request, "db_alias", None) or "default"
    return request.build_absolute_uri(reverse("digipay-callback", kwargs={"db_alias": db_alias}))


def handle_digipay_callback(db_alias, provider_id, gateway_amount, tracking_code, gateway_result, purchase_type):
    if db_alias not in settings.DATABASES:
        raise CheckoutError("فروشگاه نامعتبر است.", "tenant")
    if not provider_id:
        raise CheckoutError("شناسه پرداخت ارسال نشده است.", "providerId")

    _tenant_local.db = db_alias
    payment = (
        Payment.objects.filter(gateway_transaction_id=str(provider_id))
        .select_related("order")
        .first()
    )
    if payment is None:
        raise CheckoutError("پرداخت پیدا نشد.", "providerId")
    if payment.status == PaymentStatus.SUCCESS and payment.order.status == OrderStatus.PAID:
        return payment

    result = (gateway_result or "").strip().upper()
    if result == "FAILURE" or not (tracking_code or "").strip():
        _mark_payment_canceled(payment.id)
        payment.refresh_from_db()
        return payment
    return _confirm_digipay_payment(payment, gateway_amount, str(tracking_code).strip(), purchase_type)


def read_digipay_payment(user, order_id):
    try:
        order_id = int(order_id)
    except (TypeError, ValueError) as exc:
        raise CheckoutError("سفارش پیدا نشد.", "orderId") from exc
    order = Order.objects.filter(pk=order_id, user=user).first()
    if order is None:
        raise CheckoutError("سفارش پیدا نشد.", "orderId")
    payment = (
        order.payments.filter(payment_method__code=DIGIPAY_CODE)
        .order_by("-id")
        .first()
    )
    if payment is None:
        return {"success": False, "message": "پرداختی برای این سفارش ثبت نشده است."}
    pending = unpack_pending_reference(payment.gateway_token)
    if payment.status == PaymentStatus.PENDING and pending is not None:
        age = timezone.now() - payment.created_at
        if age <= timedelta(minutes=3):
            purchase_type, tracking_code = pending
            _confirm_digipay_payment(payment, digipay_amount_to_rial(payment.amount), tracking_code, purchase_type)
            payment.refresh_from_db()
    return _digipay_status_payload(payment)


def _confirm_digipay_payment(payment, gateway_amount, tracking_code, purchase_type):
    payment = Payment.objects.select_related("order").get(pk=payment.pk)
    if payment.status == PaymentStatus.SUCCESS and payment.order.status == OrderStatus.PAID:
        return payment
    if payment.status != PaymentStatus.PENDING:
        return payment
    try:
        reported = int(gateway_amount)
        purchase_type = int(purchase_type)
    except (TypeError, ValueError):
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    if reported != digipay_amount_to_rial(payment.amount):
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    if not _goods_are_deliverable(payment.order):
        _mark_payment_canceled(payment.id)
        payment.refresh_from_db()
        return payment

    payment.gateway_token = pack_pending_reference(purchase_type, tracking_code)
    payment.save(update_fields=("gateway_token",))
    try:
        verification = get_digipay_client().verify_purchase(
            purchase_type,
            tracking_code,
            payment.gateway_transaction_id,
        )
    except DigiPayError as exc:
        if exc.code is not None:
            _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    try:
        verified_amount = None if verification.amount is None else int(verification.amount)
    except (TypeError, ValueError):
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment
    if verified_amount is not None and verified_amount != reported:
        _mark_payment_failed(payment.id)
        payment.refresh_from_db()
        return payment

    payment = finalize_successful_payment(payment.id, verification.tracking_code)
    payment.gateway_token = str(purchase_type)
    payment.save(update_fields=("gateway_token",))
    return payment


def _digipay_status_payload(payment):
    payment.refresh_from_db()
    order = payment.order
    if payment.status == PaymentStatus.SUCCESS and order.status == OrderStatus.PAID:
        payload = {"success": True}
        if payment.tracking_code:
            payload["refId"] = payment.tracking_code
        return payload
    return {"success": False, "message": "پرداخت انجام نشد."}


def deliver_digipay_order(order_id):
    payment = (
        Payment.objects.filter(
            order_id=order_id,
            payment_method__code=DIGIPAY_CODE,
            status=PaymentStatus.SUCCESS,
        )
        .select_related("order")
        .order_by("-id")
        .first()
    )
    if payment is None or not payment.tracking_code:
        return
    try:
        purchase_type = int(payment.gateway_token)
    except (TypeError, ValueError):
        return
    if purchase_type not in DELIVERY_PURCHASE_TYPES:
        return

    order = payment.order
    products = [
        item.product_type.name
        for item in order.items.select_related("product_type")
        if item.product_type_id
    ]
    if not products:
        return
    try:
        get_digipay_client().deliver_purchase(
            purchase_type,
            payment.tracking_code,
            str(order.tracking_code),
            products,
            int(timezone.now().timestamp() * 1000),
        )
    except DigiPayError:
        logger.exception("DigiPay delivery failed for order %s", order_id)


def handle_zarinpal_callback(db_alias, authority, gateway_status):
    if db_alias not in settings.DATABASES:
        raise CheckoutError("فروشگاه نامعتبر است.", "tenant")
    if not authority:
        raise CheckoutError("شناسه پرداخت ارسال نشده است.", "authority")

    _tenant_local.db = db_alias
    payment = Payment.objects.filter(gateway_transaction_id=authority).select_related("order").first()
    if payment is None:
        raise CheckoutError("پرداخت پیدا نشد.", "authority")

    if payment.status == PaymentStatus.SUCCESS and payment.order.status == OrderStatus.PAID:
        return payment

    if gateway_status == "NOK":
        _mark_payment_canceled(payment.id)
        payment.refresh_from_db()
        return payment

    if gateway_status != "OK":
        raise CheckoutError("وضعیت پرداخت نامعتبر است.", "status")

    try:
        verification = get_zarinpal_client().verify_payment(payment.amount, authority)
    except ZarinpalError as exc:
        if exc.code is not None:
            _mark_payment_failed(payment.id)
        raise

    return finalize_successful_payment(payment.id, verification.ref_id)


def finalize_successful_payment(payment_id, ref_id):
    with _atomic():
        payment = Payment.objects.select_for_update().select_related("order").get(pk=payment_id)
        order = Order.objects.select_for_update().get(pk=payment.order_id)

        if payment.status == PaymentStatus.SUCCESS and order.status == OrderStatus.PAID:
            return payment

        if order.status != OrderStatus.SUBMITTED:
            _store_paid_payment(payment, ref_id)
            payment.order = order
            return payment

        _store_paid_payment(payment, ref_id)
        order.status = OrderStatus.PAID
        order.save(update_fields=("status",))

        product_ids = OrderItemProduct.objects.filter(order_item__order=order).values_list("product_id", flat=True)
        Product.objects.filter(pk__in=product_ids, state=ProductState.RESERVED).update(state=ProductState.SOLD)
        payment.order = order
        return payment


def _store_paid_payment(payment, ref_id):
    if payment.status == PaymentStatus.SUCCESS:
        return
    payment.status = PaymentStatus.SUCCESS
    payment.paid_at = timezone.now()
    if ref_id not in (None, ""):
        payment.tracking_code = str(ref_id)
    payment.save(update_fields=("status", "paid_at", "tracking_code"))


def _mark_payment_canceled(payment_id):
    _mark_payment_status(payment_id, PaymentStatus.CANCELED)


def _mark_payment_failed(payment_id):
    _mark_payment_status(payment_id, PaymentStatus.FAILED)


def _mark_payment_status(payment_id, status):
    with _atomic():
        payment = Payment.objects.select_for_update().get(pk=payment_id)
        if payment.status != PaymentStatus.PENDING:
            return
        payment.status = status
        payment.save(update_fields=("status",))
