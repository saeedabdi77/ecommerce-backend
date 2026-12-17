import uuid

from django.test import TestCase

from core.models import SiteSettings
from order.checkout import CheckoutError, _reserve_and_submit
from order.enums import DeliveryPricingStrategy, OrderStatus, SaleMethod
from order.forms import OrderForm
from order.models import DeliveryMethod, DeliveryPricing, Order, OrderItem, PaymentMethod
from order.serializers import SelectDeliveryAddressSerializer, SubmitOrderPaymentSerializer
from order.utilities import get_available_payment_methods, sync_draft_order
from product.enums import ProductState
from product.models import Brand, Category, Product, ProductType
from user.models import Address, City, Province, User


class DraftPriceSyncTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="Rings", slug="rings")
        brand = Brand.objects.create(name="Atashin", slug="atashin")
        self.product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="Ring",
            slug="ring",
            description="A ring",
            main_price=200,
            sell_price=150,
        )
        Product.objects.create(
            product_type=self.product_type,
            purchase_price=80,
            state=ProductState.IN_WAREHOUSE,
        )
        self.order = Order.objects.create(guest_uid=uuid.uuid4(), total_price=80)
        self.item = OrderItem.objects.create(
            order=self.order,
            product_type=self.product_type,
            price=80,
            count=1,
        )

    def test_draft_sync_copies_changed_sell_price_and_total(self):
        order = sync_draft_order(self.order)

        self.item.refresh_from_db()
        self.assertEqual(self.item.price, 150)
        self.assertEqual(order.total_price, 150)

    def test_unchanged_draft_price_does_not_write_item_or_total(self):
        self.item.price = 150
        self.item.save(update_fields=("price",))
        self.order.total_price = 150
        self.order.save(update_fields=("total_price",))

        self.item.refresh_from_db()
        self.order.refresh_from_db()
        item_updated_at = self.item.updated_at
        order_updated_at = self.order.updated_at

        sync_draft_order(self.order)

        self.item.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.item.updated_at, item_updated_at)
        self.assertEqual(self.order.updated_at, order_updated_at)
        self.assertEqual(self.item.price, 150)
        self.assertEqual(self.order.total_price, 150)

    def test_draft_sync_removes_inactive_product_and_deletes_empty_order(self):
        self.product_type.active = False
        self.product_type.save(update_fields=("active",))

        result = sync_draft_order(self.order)

        self.assertIsNone(result)
        self.assertFalse(Order.objects.filter(pk=self.order.pk).exists())
        self.assertFalse(OrderItem.objects.filter(pk=self.item.pk).exists())

    def test_draft_sync_drops_only_the_inactive_line(self):
        other_type = ProductType.objects.create(
            category=self.product_type.category,
            brand=self.product_type.brand,
            name="Necklace",
            slug="necklace",
            description="A necklace",
            main_price=90,
            sell_price=40,
        )
        Product.objects.create(
            product_type=other_type,
            purchase_price=20,
            state=ProductState.IN_WAREHOUSE,
        )
        other_item = OrderItem.objects.create(
            order=self.order,
            product_type=other_type,
            price=10,
            count=1,
        )
        self.product_type.active = False
        self.product_type.save(update_fields=("active",))

        order = sync_draft_order(self.order)

        self.assertFalse(OrderItem.objects.filter(pk=self.item.pk).exists())
        other_item.refresh_from_db()
        self.assertEqual(other_item.price, 40)
        self.assertEqual(order.total_price, 40)
        self.assertTrue(Order.objects.filter(pk=self.order.pk).exists())

    def test_submitted_order_keeps_inactive_product(self):
        self.order.status = OrderStatus.SUBMITTED
        self.order.save(update_fields=("status",))
        self.product_type.active = False
        self.product_type.save(update_fields=("active",))

        order = sync_draft_order(self.order)

        self.item.refresh_from_db()
        self.assertEqual(order.pk, self.order.pk)
        self.assertEqual(self.item.price, 80)
        self.assertEqual(self.order.total_price, 80)

    def test_submitted_order_keeps_item_price(self):
        self.order.status = OrderStatus.SUBMITTED
        self.order.save(update_fields=("status",))
        self.product_type.sell_price = 180
        self.product_type.save(update_fields=("sell_price",))

        sync_draft_order(self.order)

        self.item.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(self.item.price, 80)
        self.assertEqual(self.order.total_price, 80)


class DraftDeliverySyncTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="Rings", slug="rings-delivery")
        brand = Brand.objects.create(name="Atashin", slug="atashin-delivery")
        self.product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="Ring",
            slug="ring-delivery",
            description="A ring",
            main_price=200,
            sell_price=150,
        )
        Product.objects.create(
            product_type=self.product_type,
            purchase_price=80,
            state=ProductState.IN_WAREHOUSE,
        )
        user = User.objects.create_user(phone_number="09120000001")
        province = Province.objects.create(name="تهران")
        city = City.objects.create(province=province, name="تهران")
        address = Address.objects.create(user=user, city=city, address_detail="street")
        self.method = DeliveryMethod.objects.create(name="Post", is_active=True)
        self.pricing = DeliveryPricing.objects.create(
            delivery_method=self.method,
            strategy=DeliveryPricingStrategy.FIXED,
            price=30,
        )
        self.order = Order.objects.create(
            user=user,
            total_price=150,
            delivery_address=address,
            delivery_method=self.method,
            delivery_cost=10,
        )
        OrderItem.objects.create(
            order=self.order,
            product_type=self.product_type,
            price=150,
            count=1,
        )

    def test_draft_sync_updates_changed_delivery_price(self):
        order = sync_draft_order(self.order)

        self.assertEqual(order.delivery_method_id, self.method.id)
        self.assertEqual(order.delivery_cost, 30)
        self.assertEqual(order.payable_total, 180)

    def test_unchanged_delivery_cost_does_not_write_order(self):
        self.order.delivery_cost = 30
        self.order.save(update_fields=("delivery_cost",))
        self.order.refresh_from_db()
        updated_at = self.order.updated_at

        sync_draft_order(self.order)

        self.order.refresh_from_db()
        self.assertEqual(self.order.updated_at, updated_at)
        self.assertEqual(self.order.delivery_cost, 30)

    def test_draft_sync_clears_inactive_delivery_method(self):
        self.method.is_active = False
        self.method.save(update_fields=("is_active",))

        order = sync_draft_order(self.order)

        self.assertIsNotNone(order)
        self.assertIsNone(order.delivery_method_id)
        self.assertEqual(order.delivery_cost, 0)
        self.assertTrue(OrderItem.objects.filter(order=self.order).exists())

    def test_draft_sync_updates_cost_when_condition_still_matches(self):
        self.pricing.strategy = DeliveryPricingStrategy.BY_ORDER_TOTAL
        self.pricing.condition = {"min": 0, "max": 1000}
        self.pricing.price = 70
        self.pricing.save(update_fields=("strategy", "condition", "price"))

        order = sync_draft_order(self.order)

        self.assertEqual(order.delivery_method_id, self.method.id)
        self.assertEqual(order.delivery_cost, 70)

    def test_draft_sync_clears_method_when_condition_no_longer_matches(self):
        self.pricing.strategy = DeliveryPricingStrategy.BY_ORDER_TOTAL
        self.pricing.condition = {"min": 0, "max": 100}
        self.pricing.price = 70
        self.pricing.save(update_fields=("strategy", "condition", "price"))

        order = sync_draft_order(self.order)

        self.assertIsNone(order.delivery_method_id)
        self.assertEqual(order.delivery_cost, 0)

    def test_submitted_order_keeps_delivery_cost(self):
        self.order.status = OrderStatus.SUBMITTED
        self.order.save(update_fields=("status",))
        self.pricing.price = 90
        self.pricing.save(update_fields=("price",))
        self.method.is_active = False
        self.method.save(update_fields=("is_active",))

        order = sync_draft_order(self.order)

        self.assertEqual(order.delivery_method_id, self.method.id)
        self.assertEqual(order.delivery_cost, 10)


class OrderDollarPriceTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="Rings", slug="rings-dollar")
        brand = Brand.objects.create(name="Atashin", slug="atashin-dollar")
        self.product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="Ring",
            slug="ring-dollar",
            description="A ring",
            main_price=200,
            sell_price=150,
        )
        self.order = Order.objects.create(guest_uid=uuid.uuid4())
        self.item = OrderItem.objects.create(
            order=self.order,
            product_type=self.product_type,
            price=150,
            count=1,
        )
        self.settings = SiteSettings.objects.order_by("pk").first()
        if self.settings is None:
            self.settings = SiteSettings.objects.create(
                mediana_api_key="key",
                mediana_from_number="1000",
                dollar_price=85000,
            )
        else:
            self.settings.dollar_price = 85000
            self.settings.save(update_fields=("dollar_price",))

    def test_draft_item_does_not_store_dollar_price(self):
        self.item.refresh_from_db()
        self.assertIsNone(self.item.dollar_price)

    def test_submitting_order_stores_current_dollar_price(self):
        self.order.status = OrderStatus.SUBMITTED
        self.order.save(update_fields=("status",))

        self.item.refresh_from_db()
        self.assertEqual(self.item.dollar_price, 85000)

    def test_submitted_order_keeps_dollar_price_after_config_change(self):
        self.order.status = OrderStatus.SUBMITTED
        self.order.save(update_fields=("status",))
        self.settings.dollar_price = 91000
        self.settings.save(update_fields=("dollar_price",))

        self.item.refresh_from_db()
        self.assertEqual(self.item.dollar_price, 85000)

    def test_item_added_to_submitted_order_stores_current_dollar_price(self):
        self.order.status = OrderStatus.SUBMITTED
        self.order.save(update_fields=("status",))
        self.settings.dollar_price = 91000
        self.settings.save(update_fields=("dollar_price",))
        other_type = ProductType.objects.create(
            category=self.product_type.category,
            brand=self.product_type.brand,
            name="Necklace",
            slug="necklace-dollar",
            description="A necklace",
            main_price=300,
            sell_price=250,
        )

        item = OrderItem.objects.create(
            order=self.order,
            product_type=other_type,
            price=250,
            count=1,
        )

        self.assertEqual(item.dollar_price, 91000)
        self.item.refresh_from_db()
        self.assertEqual(self.item.dollar_price, 85000)


class PaymentMethodListTests(TestCase):
    def test_active_methods_are_listed_for_a_draft_order(self):
        PaymentMethod.objects.create(name="Card", code="card", description="Card", is_active=True)
        PaymentMethod.objects.create(name="Old", code="old", is_active=False)
        order = Order.objects.create(guest_uid=uuid.uuid4())

        codes = set(get_available_payment_methods(order).values_list("code", flat=True))

        self.assertIn("card", codes)
        self.assertNotIn("old", codes)


class SaleMethodTests(TestCase):
    def test_new_order_defaults_to_website(self):
        order = Order.objects.create(guest_uid=uuid.uuid4())

        self.assertEqual(order.sale_method, SaleMethod.WEBSITE)

    def test_order_form_saves_selected_sale_method(self):
        category = Category.objects.create(name="Rings", slug="rings-sale")
        brand = Brand.objects.create(name="Atashin", slug="atashin-sale")
        product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="Ring",
            slug="ring-sale",
            description="A ring",
            main_price=200,
            sell_price=150,
        )
        product = Product.objects.create(
            product_type=product_type,
            purchase_price=80,
            state=ProductState.IN_WAREHOUSE,
        )
        form = OrderForm(data={
            "status": OrderStatus.SUBMITTED,
            "sale_method": SaleMethod.IN_PERSON,
            "first_name": "مریم",
            "last_name": "رضایی",
            "buyer_phone": "09120000000",
            "products": [product.pk],
        })

        self.assertTrue(form.is_valid(), form.errors)
        order = form.save()
        self.assertEqual(order.sale_method, SaleMethod.IN_PERSON)
        self.assertEqual(order.get_sale_method_display(), "حضوری")


class AdminOrderRegistrationTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="Rings", slug="rings-admin")
        brand = Brand.objects.create(name="Atashin", slug="atashin-admin")
        self.product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="Ring",
            slug="ring-admin",
            description="A ring",
            main_price=200,
            sell_price=150,
        )
        self.ring = Product.objects.create(
            product_type=self.product_type,
            purchase_price=80,
            serial="RING-1",
            state=ProductState.IN_WAREHOUSE,
        )
        self.second_ring = Product.objects.create(
            product_type=self.product_type,
            purchase_price=80,
            serial="RING-2",
            state=ProductState.IN_WAREHOUSE,
        )

    def test_registers_order_without_user_and_marks_products_sold(self):
        form = OrderForm(data={
            "first_name": "مریم",
            "last_name": "رضایی",
            "buyer_phone": "09121234567",
            "buyer_address": "تهران",
            "sale_method": SaleMethod.IN_PERSON,
            "status": OrderStatus.PAID,
            "products": [self.ring.pk, self.second_ring.pk],
            "delivery_cost": 0,
        })

        self.assertTrue(form.is_valid(), form.errors)
        order = form.save()

        self.ring.refresh_from_db()
        self.second_ring.refresh_from_db()
        self.assertIsNone(order.user_id)
        self.assertEqual(order.buyer_label, "مریم رضایی — 09121234567")
        self.assertEqual(order.sale_method, SaleMethod.IN_PERSON)
        self.assertEqual(order.items.get().count, 2)
        self.assertEqual(order.total_price, 300)
        self.assertEqual(self.ring.state, ProductState.SOLD)
        self.assertEqual(self.second_ring.state, ProductState.SOLD)

    def test_requires_name_and_phone_when_user_is_missing(self):
        form = OrderForm(data={
            "sale_method": SaleMethod.PHONE,
            "status": OrderStatus.PAID,
            "products": [self.ring.pk],
            "delivery_cost": 0,
        })

        self.assertFalse(form.is_valid())
        self.assertIn("first_name", form.errors)

    def test_existing_user_does_not_need_a_name(self):
        user = User.objects.create(phone_number="09123334444", first_name="علی", last_name="احمدی")
        form = OrderForm(data={
            "user": user.pk,
            "sale_method": SaleMethod.WEBSITE,
            "status": OrderStatus.SUBMITTED,
            "products": [self.ring.pk],
            "delivery_cost": 0,
        })

        self.assertTrue(form.is_valid(), form.errors)
        order = form.save()

        self.ring.refresh_from_db()
        self.assertEqual(order.user_id, user.pk)
        self.assertEqual(order.buyer_label, "علی احمدی — 09123334444")
        self.assertEqual(self.ring.state, ProductState.RESERVED)

    def test_can_edit_order_names(self):
        order = Order.objects.create(
            first_name="مریم",
            last_name="رضایی",
            buyer_phone="09121234567",
            status=OrderStatus.PAID,
            sale_method=SaleMethod.IN_PERSON,
        )
        form = OrderForm(data={
            "first_name": "سارا",
            "last_name": "کریمی",
            "buyer_phone": "09121234567",
            "sale_method": SaleMethod.IN_PERSON,
            "status": OrderStatus.PAID,
            "delivery_cost": 0,
        }, instance=order)

        self.assertTrue(form.is_valid(), form.errors)
        order = form.save()

        self.assertEqual(order.first_name, "سارا")
        self.assertEqual(order.last_name, "کریمی")
        self.assertEqual(order.buyer_label, "سارا کریمی — 09121234567")


class SubmitOrderNameTests(TestCase):
    def setUp(self):
        category = Category.objects.create(name="Rings", slug="rings-names")
        brand = Brand.objects.create(name="Atashin", slug="atashin-names")
        product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="Ring",
            slug="ring-names",
            description="A ring",
            main_price=200,
            sell_price=150,
        )
        Product.objects.create(
            product_type=product_type,
            purchase_price=80,
            state=ProductState.IN_WAREHOUSE,
        )
        self.user = User.objects.create(phone_number="09120000099", first_name="پروفایل", last_name="قدیمی")
        province = Province.objects.create(name="تهران")
        city = City.objects.create(province=province, name="تهران")
        self.address = Address.objects.create(user=self.user, city=city, address_detail="street")
        method = DeliveryMethod.objects.create(name="Post", is_active=True)
        DeliveryPricing.objects.create(
            delivery_method=method,
            strategy=DeliveryPricingStrategy.FIXED,
            price=10,
        )
        self.order = Order.objects.create(
            user=self.user,
            total_price=150,
            delivery_address=self.address,
            delivery_method=method,
            delivery_cost=10,
        )
        OrderItem.objects.create(
            order=self.order,
            product_type=product_type,
            price=150,
            count=1,
        )

    def _address_serializer(self, data):
        return SelectDeliveryAddressSerializer(
            instance=self.order,
            data=data,
            context={"request": type("Request", (), {"user": self.user})()},
        )

    def test_address_requires_and_saves_sent_names(self):
        missing = self._address_serializer({"address_id": self.address.id})
        self.assertFalse(missing.is_valid())
        reasons = {item["reason"] for item in missing.error_list}
        self.assertIn("first_name", reasons)
        self.assertIn("last_name", reasons)

        blank = self._address_serializer({
            "address_id": self.address.id,
            "first_name": "   ",
            "last_name": "کریمی",
        })
        self.assertFalse(blank.is_valid())
        self.assertIn("first_name", {item["reason"] for item in blank.error_list})

        serializer = self._address_serializer({
            "address_id": self.address.id,
            "first_name": "  سارا  ",
            "last_name": "کریمی",
        })
        self.assertTrue(serializer.is_valid(), getattr(serializer, "error_list", serializer.errors))
        order = serializer.save()

        order.refresh_from_db()
        self.user.refresh_from_db()
        self.assertEqual(order.first_name, "سارا")
        self.assertEqual(order.last_name, "کریمی")
        self.assertEqual(order.buyer_label, "سارا کریمی — 09120000099")
        self.assertEqual(self.user.first_name, "پروفایل")

    def test_payment_uses_names_saved_with_address(self):
        self.order.first_name = "سارا"
        self.order.last_name = "کریمی"
        self.order.save(update_fields=("first_name", "last_name"))

        payment = SubmitOrderPaymentSerializer(data={"payment_method_id": 1})
        self.assertTrue(payment.is_valid(), getattr(payment, "errors", None))

        order = _reserve_and_submit(self.order.id)
        order.refresh_from_db()
        self.assertEqual(order.status, OrderStatus.SUBMITTED)
        self.assertEqual(order.first_name, "سارا")
        self.assertEqual(order.last_name, "کریمی")

    def test_payment_rejects_order_without_name(self):
        with self.assertRaises(CheckoutError) as raised:
            _reserve_and_submit(self.order.id)

        self.assertEqual(raised.exception.reason, "first_name")
        self.order.refresh_from_db()
        self.assertEqual(self.order.status, OrderStatus.DRAFT)
