import base64
from unittest.mock import Mock, patch

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from order.checkout import CheckoutError, start_torobpay_request
from order.enums import OrderStatus, PaymentStatus
from order.models import Order, OrderItem, OrderItemProduct, Payment, PaymentMethod
from order.torobpay import (
    TorobPayClient,
    TorobPayConfirmation,
    TorobPayError,
    TorobPayPayment,
    clear_token_cache,
)
from product.enums import ProductState
from product.models import Brand, Category, Product, ProductType
from user.models import Address, City, Province, User


def json_response(payload, status_code=200):
    response = Mock(status_code=status_code)
    response.json.return_value = payload
    return response


class TorobPayClientTests(TestCase):
    def setUp(self):
        clear_token_cache()
        self.client = TorobPayClient(
            client_id="client-id",
            client_secret="client-secret",
            username="merchant",
            password="secret",
            base_url="https://cpg.torobpay.com/",
        )

    def test_token_is_cached_and_offer_uses_title_message(self):
        token = json_response({"access_token": "jwt-token"})
        eligible = json_response({
            "successful": True,
            "response": {
                "eligible": True,
                "title_message": "پرداخت اقساطی با ترب‌پی",
                "description": "خرید اعتباری",
            },
        })

        with patch.object(self.client.session, "request", side_effect=[token, eligible, eligible]) as request:
            first = self.client.eligible(300000)
            second = self.client.eligible(300000)

        self.assertTrue(first.eligible)
        self.assertEqual(first.title, "پرداخت اقساطی با ترب‌پی")
        self.assertTrue(second.eligible)
        self.assertEqual(request.call_count, 3)
        encoded = base64.b64encode(b"client-id:client-secret").decode()
        self.assertEqual(request.call_args_list[0].kwargs["headers"]["Authorization"], f"Basic {encoded}")
        self.assertEqual(request.call_args_list[1].kwargs["params"], {"amount": 300000})

    def test_gateway_error_uses_user_message(self):
        token = json_response({"access_token": "jwt-token"})
        failed = json_response({
            "successful": False,
            "error": {"code": 1005, "message": "invalid token", "user_message": "توکن نامعتبر است"},
        }, status_code=400)

        with patch.object(self.client.session, "request", side_effect=[token, failed]):
            with self.assertRaises(TorobPayError) as raised:
                self.client.verify_payment("bad-token")

        self.assertEqual(str(raised.exception), "توکن نامعتبر است")


@override_settings(
    TOROBPAY_CLIENT_ID="client-id",
    TOROBPAY_CLIENT_SECRET="client-secret",
    TOROBPAY_USERNAME="merchant",
    TOROBPAY_PASSWORD="secret",
    TOROBPAY_BASE_URL="https://cpg.torobpay.com",
    SHOP_PUBLIC_URL="https://shop.example",
)
class TorobPayCheckoutTests(TestCase):
    def setUp(self):
        clear_token_cache()
        self.user = User.objects.create(phone_number="09120000000")
        category = Category.objects.create(name="انگشتر", slug="rings-torob")
        brand = Brand.objects.create(name="آتشین", slug="atashin-torob")
        self.product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="انگشتر طلا",
            slug="ring-torob",
            description="انگشتر",
            main_price=30000,
            sell_price=25000,
        )
        self.product = Product.objects.create(
            product_type=self.product_type,
            purchase_price=10000,
            state=ProductState.RESERVED,
        )
        province = Province.objects.create(name="تهران")
        city = City.objects.create(province=province, name="تهران")
        self.address = Address.objects.create(
            user=self.user,
            city=city,
            address_detail="خیابان ولیعصر",
            postal_code="1234567890",
        )
        self.order = Order.objects.create(
            user=self.user,
            first_name="مریم",
            last_name="رضایی",
            status=OrderStatus.SUBMITTED,
            total_price=25000,
            delivery_cost=5000,
            delivery_address=self.address,
        )
        self.item = OrderItem.objects.create(
            order=self.order,
            product_type=self.product_type,
            price=25000,
            count=1,
        )
        OrderItemProduct.objects.create(order_item=self.item, product=self.product)
        self.method = PaymentMethod.objects.get(code="torobpay")
        self.request = RequestFactory().post("/payment/")
        self.request.db_alias = "default"
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_request_uses_stored_order_amount_in_rial(self):
        gateway = Mock()
        gateway.request_payment.return_value = TorobPayPayment("pay-token", "https://cpg.torobpay.com/pay")

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = self.api.post(
                reverse("torobpay-request"),
                {"orderId": self.order.id, "amount": 1, "items": [{"amount": 1}]},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"paymentUrl": "https://cpg.torobpay.com/pay"})
        payload = gateway.request_payment.call_args.args[0]
        self.assertEqual(payload["amount"], 300000)
        self.assertEqual(payload["customer_full_name"], "مریم رضایی")
        self.assertEqual(payload["registration_phone_number"], "09120000000")
        self.assertEqual(payload["cartList"][0]["cartItems"][0]["amount"], 250000)
        self.assertEqual(payload["cartList"][0]["cartItems"][0]["commissionType"], 0)
        self.assertNotIn("name_full_customer", payload)
        payment = Payment.objects.get(order=self.order)
        self.assertEqual(payment.gateway_token, "pay-token")
        self.assertEqual(payment.amount, 30000)
        self.assertEqual(self.order.status, OrderStatus.SUBMITTED)

    def test_request_requires_postal_code(self):
        self.address.postal_code = ""
        self.address.save(update_fields=("postal_code",))

        with self.assertRaises(CheckoutError) as raised:
            start_torobpay_request(self.user, self.order.id, self.request)

        self.assertEqual(raised.exception.reason, "postal_code")

    def test_callback_redirects_after_verify_and_settle(self):
        payment = self._pending_payment()
        gateway = Mock()
        gateway.verify_payment.return_value = TorobPayConfirmation("txn-verify")
        gateway.settle_payment.return_value = TorobPayConfirmation("txn-001")
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = self.api.post(url, {"transactionId": payment.gateway_transaction_id, "state": "OK", "amount": "300000"})
            repeated = self.api.get(reverse("torobpay-verify"), {"orderId": self.order.id})

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response["Location"],
            f"https://shop.example/payment/callback?method=torob&orderId={self.order.id}",
        )
        self.assertNotIn("pay-token", response["Location"])
        payment.refresh_from_db()
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.SUCCESS)
        self.assertEqual(payment.tracking_code, "txn-001")
        self.assertEqual(self.order.status, OrderStatus.PAID)
        self.assertEqual(self.product.state, ProductState.SOLD)
        self.assertEqual(repeated.status_code, 200)
        self.assertEqual(repeated.data["success"], True)
        self.assertEqual(repeated.data["refId"], "txn-001")
        gateway.verify_payment.assert_called_once()
        gateway.settle_payment.assert_called_once()

    def test_failed_callback_does_not_verify(self):
        payment = self._pending_payment()
        gateway = Mock()
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = self.api.post(url, {"transactionId": payment.gateway_transaction_id, "state": "FAILED", "amount": "300000"})

        self.assertEqual(response.status_code, 303)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.CANCELED)
        gateway.verify_payment.assert_not_called()
        gateway.settle_payment.assert_not_called()

    def test_verify_error_does_not_settle(self):
        payment = self._pending_payment()
        gateway = Mock()
        gateway.verify_payment.side_effect = TorobPayError("توکن نامعتبر است.", code=1005)
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = self.api.post(url, {"transactionId": payment.gateway_transaction_id, "state": "OK", "amount": "300000"})

        self.assertEqual(response.status_code, 303)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.FAILED)
        gateway.settle_payment.assert_not_called()

    def test_amount_mismatch_does_not_verify(self):
        payment = self._pending_payment()
        gateway = Mock()
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            self.api.post(url, {"transactionId": payment.gateway_transaction_id, "state": "OK", "amount": "10"})

        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.FAILED)
        gateway.verify_payment.assert_not_called()

    def _pending_payment(self):
        return Payment.objects.create(
            order=self.order,
            payment_method=self.method,
            amount=30000,
            status=PaymentStatus.PENDING,
            gateway_transaction_id="txn-local",
            gateway_token="pay-token",
        )
