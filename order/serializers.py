from django.db import transaction
from rest_framework import serializers

from core.base_serializers import CustomModelSerializer, CustomSerializer
from core.utilities import create_object
from order.models import Order, OrderItem, DeliveryMethod, OrderConfig, PaymentMethod
from order.utilities import get_or_create_draft_order, sync_draft_order, calculate_delivery_method_cost, \
    get_available_delivery_methods, append_registration_disabled_error, resolve_delivery_method_cost
from product.enums import ProductState
from product.models import ProductType
from user.models import Address
from user.serializers import GetAddressSerializer


class OrderConfigSerializer(CustomModelSerializer):
    class Meta:
        model = OrderConfig
        fields = ("registration_enabled",)


class OrderItemProductTypeSerializer(CustomModelSerializer):
    class Meta:
        model = ProductType
        fields = ("id", "name", "slug")


class OrderItemSerializer(CustomModelSerializer):
    product_type = OrderItemProductTypeSerializer()

    class Meta:
        model = OrderItem
        fields = ("id", "product_type", "count", "price")


class DeliveryMethodSerializer(CustomModelSerializer):
    class Meta:
        model = DeliveryMethod
        fields = ("id", "name", "description", "is_active", "is_tehran_city_only", "delivery_time")


class OrderRetrieveSerializer(CustomModelSerializer):
    clear_guest_uid = serializers.SerializerMethodField()
    items = OrderItemSerializer(many=True)
    delivery_address = GetAddressSerializer(read_only=True)
    delivery_method = DeliveryMethodSerializer(read_only=True)

    class Meta:
        model = Order
        fields = (
            "id",
            "guest_uid",
            "first_name",
            "last_name",
            "total_price",
            "delivery_cost",
            "payable_total",
            "admin_note",
            "clear_guest_uid",
            "items",
            "status",
            "delivery_address",
            "delivery_method",
        )

    def get_clear_guest_uid(self, obj):
        return bool(
            self.context["request"].query_params.get("guest_uid") and self.context["request"].user.is_authenticated)


class AddCartItemSerializer(CustomModelSerializer):
    product_type = serializers.PrimaryKeyRelatedField(queryset=ProductType.objects.filter(active=True), write_only=True)
    guest_uid = serializers.UUIDField(required=False, write_only=True)
    clear_guest_uid = serializers.SerializerMethodField()

    class Meta:
        model = OrderItem
        fields = ("id", "product_type", "guest_uid", "clear_guest_uid")

    def get_clear_guest_uid(self, obj):
        return getattr(self, "_clear_guest_uid", False)

    def validate_serializer(self, attrs, error_obj):
        if append_registration_disabled_error(error_obj):
            return attrs

        user = self.context["request"].user
        guest_uid = attrs.get("guest_uid")
        product_type = attrs.get("product_type")

        order = get_or_create_draft_order(user=user, guest_uid=guest_uid)

        if not order:
            error_obj.append_errors({
                "message": "ارسال شناسه کاربر یا شناسه مهمان الزامی است",
                "reason": "guest_uid"
            })
            return attrs

        order_item = order.items.filter(product_type=product_type).first()
        available_count = product_type.products.filter(state=ProductState.IN_WAREHOUSE).count()

        if order_item and order_item.count >= available_count:
            error_obj.append_errors({
                "message": "موجودی این محصول کافی نیست",
                "reason": "product_type"
            })
            sync_draft_order(order_item.order)

        elif not available_count:
            error_obj.append_errors({
                "message": "این محصول موجود نیست",
                "reason": "product_type"
            })
            sync_draft_order(order)

        attrs["order"] = order
        attrs["price"] = product_type.sell_price

        self._clear_guest_uid = bool(guest_uid and user and user.is_authenticated)

        return attrs

    @transaction.atomic
    def create(self, validated_data):
        order = validated_data["order"]
        product_type = validated_data["product_type"]

        order_item = order.items.filter(product_type=product_type).first()

        if order_item:
            order_item.count += 1
            order_item.save(update_fields=("count",))
        else:
            order_item = create_object(OrderItem, validated_data)

        sync_draft_order(order)

        return order_item


class SelectDeliveryAddressSerializer(CustomSerializer):
    address_id = serializers.IntegerField(write_only=True)
    first_name = serializers.CharField(max_length=150)
    last_name = serializers.CharField(max_length=150)

    def validate_first_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("نام الزامی است.")
        return value

    def validate_last_name(self, value):
        value = (value or "").strip()
        if not value:
            raise serializers.ValidationError("نام خانوادگی الزامی است.")
        return value

    def validate_serializer(self, attrs, error_obj):
        if append_registration_disabled_error(error_obj):
            return attrs

        if not Address.objects.filter(id=attrs["address_id"], user=self.context["request"].user).exists():
            error_obj.append_errors({"message": "آدرس معتبر نیست.", "reason": "address_id"})

        return attrs

    def update(self, instance, validated_data):
        instance.delivery_address_id = validated_data["address_id"]
        instance.delivery_method = None
        instance.delivery_cost = 0
        instance.first_name = validated_data["first_name"]
        instance.last_name = validated_data["last_name"]
        instance.save(update_fields=(
            "delivery_address",
            "delivery_method",
            "delivery_cost",
            "first_name",
            "last_name",
        ))
        return instance


class SubmitOrderPaymentSerializer(CustomSerializer):
    payment_method_id = serializers.IntegerField()


class PaymentMethodListSerializer(CustomModelSerializer):
    title = serializers.CharField(source="name", read_only=True)

    class Meta:
        model = PaymentMethod
        fields = ("id", "name", "title", "code", "description")


class DeliveryMethodListSerializer(CustomModelSerializer):
    cost = serializers.SerializerMethodField()

    class Meta:
        model = DeliveryMethod
        fields = ("id", "name", "description", "delivery_time", "cost")

    def get_cost(self, obj):
        return calculate_delivery_method_cost(self.context["order"], obj)


class SelectDeliveryMethodSerializer(CustomSerializer):
    delivery_method_id = serializers.IntegerField()

    def validate_serializer(self, attrs, error_obj):
        if append_registration_disabled_error(error_obj):
            return attrs

        order = self.instance

        if not order.delivery_address:
            error_obj.append_errors({"message": "ابتدا آدرس ارسال را انتخاب کنید.", "reason": "delivery_address"})
            return attrs

        delivery_method = get_available_delivery_methods(order).filter(id=attrs["delivery_method_id"]).first()

        if not delivery_method:
            error_obj.append_errors({"message": "روش ارسال معتبر نیست.", "reason": "delivery_method_id"})
            return attrs

        delivery_cost = resolve_delivery_method_cost(order, delivery_method)
        if delivery_cost is None:
            error_obj.append_errors({"message": "روش ارسال معتبر نیست.", "reason": "delivery_method_id"})
            return attrs

        attrs["delivery_method"] = delivery_method
        attrs["delivery_cost"] = delivery_cost
        return attrs

    def update(self, instance, validated_data):
        instance.delivery_method = validated_data["delivery_method"]
        instance.delivery_cost = validated_data["delivery_cost"]
        instance.save(update_fields=("delivery_method", "delivery_cost"))
        return instance
