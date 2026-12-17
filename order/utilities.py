from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q

from order.enums import OrderStatus, DeliveryPricingStrategy
from order.models import Order, OrderItem, OrderItemProduct, DeliveryMethod, OrderConfig, PaymentMethod
from order.torobpay import TOROBPAY_CODE, order_is_torobpay_eligible
from product.enums import ProductState
from product.models import Product

ORDER_REGISTRATION_DISABLED_MESSAGE = "ثبت سفارش در حال حاضر غیرفعال است."


def get_order_config():
    return OrderConfig.objects.first()


def is_order_registration_enabled():
    config = get_order_config()
    return True if config is None else config.registration_enabled


def append_registration_disabled_error(error_obj):
    if is_order_registration_enabled():
        return False

    error_obj.append_errors({
        "message": ORDER_REGISTRATION_DISABLED_MESSAGE,
        "reason": "registration_enabled",
    })
    return True


def get_or_create_draft_order(user=None, guest_uid=None):
    draft_order = get_draft_order(user, guest_uid)
    if draft_order:
        return draft_order

    if not is_order_registration_enabled():
        return None

    if user and user.is_authenticated:
        return Order.objects.create(user=user)
    elif guest_uid:
        return Order.objects.create(guest_uid=guest_uid)

    return None


def sync_order_item_quantity(order_item, *, is_draft=False):
    if is_draft and not order_item.product_type.active:
        order_item.force_delete()
        return None

    available_count = order_item.product_type.products.filter(state=ProductState.IN_WAREHOUSE).count()

    if available_count == 0:
        order_item.force_delete()
        return None

    update_fields = []

    if order_item.count > available_count:
        order_item.count = available_count
        update_fields.append("count")

    if is_draft and order_item.price != order_item.product_type.sell_price:
        order_item.price = order_item.product_type.sell_price
        update_fields.append("price")

    if update_fields:
        order_item.save(update_fields=update_fields)

    return order_item


def sync_draft_order(order):
    is_draft = order.status == OrderStatus.DRAFT
    items = OrderItem.objects.filter(order=order).select_related("product_type")

    for item in items:
        sync_order_item_quantity(item, is_draft=is_draft)

    if not OrderItem.objects.filter(order=order).exists():
        order.force_delete()
        return None

    order.calculate_total_price()
    if is_draft:
        sync_draft_delivery(order)
    return order


def get_draft_order(user=None, guest_uid=None):
    with transaction.atomic():
        if user and user.is_authenticated:
            user_order = Order.objects.filter(user=user, status=OrderStatus.DRAFT).first()

            if not guest_uid:
                return user_order

            guest_order = Order.objects.filter(guest_uid=guest_uid, user__isnull=True, status=OrderStatus.DRAFT).first()

            if not guest_order:
                return user_order

            if not user_order:
                guest_order.user = user
                guest_order.guest_uid = None
                guest_order.save(update_fields=("user", "guest_uid"))
                sync_draft_order(guest_order)
                return guest_order

            user_items = {item.product_type_id: item for item in user_order.items.all()}

            for guest_item in guest_order.items.all():
                user_item = user_items.get(guest_item.product_type_id)

                if user_item:
                    user_item.count += guest_item.count
                    user_item.save(update_fields=("count",))
                else:
                    guest_item.order = user_order
                    guest_item.save(update_fields=("order",))

            guest_order.force_delete()
            sync_draft_order(user_order)

            return user_order

        if guest_uid:
            return Order.objects.filter(guest_uid=guest_uid, user__isnull=True, status=OrderStatus.DRAFT).first()

        return None


def get_available_payment_methods(order):
    if order is None:
        return PaymentMethod.objects.none()

    methods = PaymentMethod.objects.filter(is_active=True)
    if methods.filter(code=TOROBPAY_CODE).exists() and not order_is_torobpay_eligible(order):
        methods = methods.exclude(code=TOROBPAY_CODE)
    return methods


def get_available_delivery_methods(order):
    is_tehran = order.delivery_address.city.name == "تهران"

    return DeliveryMethod.objects.filter(is_active=True).filter(
        Q(is_tehran_city_only=False) | Q(is_tehran_city_only=is_tehran))


def resolve_delivery_method_cost(order, delivery_method):
    pricings = delivery_method.pricings.all()

    for pricing in pricings:
        if pricing.strategy == DeliveryPricingStrategy.FIXED:
            return pricing.price

        if pricing.strategy == DeliveryPricingStrategy.BY_ORDER_TOTAL:
            min_price = pricing.condition.get("min", 0)
            max_price = pricing.condition.get("max")

            if order.total_price >= min_price and (
                max_price is None or order.total_price <= max_price
            ):
                return pricing.price

        if pricing.strategy == DeliveryPricingStrategy.BY_WEIGHT:
            weight = sum(
                item.product_type.weight * item.count
                for item in order.items.select_related("product_type")
            )

            min_weight = pricing.condition.get("min", 0)
            max_weight = pricing.condition.get("max")

            if weight >= min_weight and (
                max_weight is None or weight <= max_weight
            ):
                return pricing.price

        if pricing.strategy == DeliveryPricingStrategy.BY_LOCATION:
            if order.delivery_address.city_id in pricing.condition.get("city_ids", []):
                return pricing.price

        # if pricing.strategy == DeliveryPricingStrategy.BY_DISTANCE:
        #     if not order.delivery_address:
        #         continue
        #
        #     distance = calculate_distance(order)
        #
        #     max_distance = pricing.condition.get("max")
        #
        #     if max_distance is None or distance <= max_distance:
        #         return pricing.price

    return None


def calculate_delivery_method_cost(order, delivery_method):
    cost = resolve_delivery_method_cost(order, delivery_method)
    if cost is None:
        return 0
    return cost


def stock_state_for_order_status(status):
    if status == OrderStatus.SUBMITTED:
        return ProductState.RESERVED
    if status in (OrderStatus.PAID, OrderStatus.SHIPPED, OrderStatus.DELIVERED):
        return ProductState.SOLD
    return None


def register_order_products(order, products):
    product_ids = [product.pk for product in products]
    if not product_ids:
        return order

    using = order._state.db
    with transaction.atomic(using=using):
        locked = list(
            Product.objects.using(using)
            .select_for_update()
            .filter(pk__in=product_ids)
            .select_related("product_type")
            .order_by("id")
        )
        if len(locked) != len(set(product_ids)) or any(product.state != ProductState.IN_WAREHOUSE for product in locked):
            raise ValidationError("فقط کالای موجود در انبار را می‌توان به سفارش اضافه کرد.")

        grouped = defaultdict(list)
        for product in locked:
            grouped[product.product_type_id].append(product)

        for units in grouped.values():
            product_type = units[0].product_type
            item = OrderItem.objects.using(using).create(
                order=order,
                product_type=product_type,
                price=product_type.sell_price,
                count=len(units),
            )
            OrderItemProduct.objects.using(using).bulk_create([
                OrderItemProduct(order_item=item, product=unit)
                for unit in units
            ])

        target = stock_state_for_order_status(order.status)
        if target is not None:
            Product.objects.using(using).filter(pk__in=product_ids).update(state=target)

    order.calculate_total_price()
    return order


def clear_draft_delivery(order):
    if order.delivery_method_id is None and order.delivery_cost == 0:
        return

    order.delivery_method = None
    order.delivery_cost = 0
    order.save(update_fields=("delivery_method", "delivery_cost"))


def sync_draft_delivery(order):
    if not order.delivery_method_id:
        return

    if not order.delivery_address_id:
        clear_draft_delivery(order)
        return

    method = order.delivery_method
    if not get_available_delivery_methods(order).filter(pk=method.pk).exists():
        clear_draft_delivery(order)
        return

    cost = resolve_delivery_method_cost(order, method)
    if cost is None:
        clear_draft_delivery(order)
        return

    if order.delivery_cost != cost:
        order.delivery_cost = cost
        order.save(update_fields=("delivery_cost",))