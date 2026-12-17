import base64
from unittest.mock import Mock, patch

from django.test import RequestFactory, TestCase
from django.urls import reverse
from rest_framework.test import APIClient

from core.models import SiteSettings
from order.checkout import CheckoutError, _start_torobpay_payment
from order.enums import OrderStatus, PaymentStatus
from order.models import Order, OrderItem, OrderItemProduct, Payment, PaymentMethod
from order.torobpay import (
    TorobPayClient,
    TorobPayConfirmation,
    TorobPayError,
    TorobPayPayment,
    clear_token_cache,
    order_is_torobpay_eligible,
)
from order.utilities import get_available_payment_methods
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

    def test_token_is_cached_and_sent_as_bearer(self):
        token = json_response({"access_token": "jwt-token"})
        eligible = json_response({
            "successful": True,
            "response": {"eligible": True, "message_title": "ترب‌پی", "description": "اقساط"},
        })

        with patch.object(self.client.session, "request", side_effect=[token, eligible, eligible]) as request:
            self.assertTrue(self.client.eligible(300000))
            self.assertTrue(self.client.eligible(300000))

        self.assertEqual(request.call_count, 3)
        token_call = request.call_args_list[0]
        self.assertEqual(token_call.args[0], "POST")
        self.assertEqual(token_call.args[1], "https://cpg.torobpay.com/api/online/v1/oauth/token")
        encoded = base64.b64encode(b"client-id:client-secret").decode()
        self.assertEqual(token_call.kwargs["headers"]["Authorization"], f"Basic {encoded}")
        self.assertEqual(token_call.kwargs["json"], {"username": "merchant", "password": "secret"})
        self.assertEqual(
            request.call_args_list[1].kwargs["headers"]["Authorization"],
            "Bearer jwt-token",
        )
        self.assertEqual(request.call_args_list[1].kwargs["params"], {"amount": 300000})

    def test_request_verify_and_settle(self):
        token = json_response({"access_token": "jwt-token"})
        created = json_response({
            "successful": True,
            "response": {
                "paymentToken": "pay-token",
                "paymentPageUrl": "https://cpg.torobpay.com/pay?payment_token=pay-token",
            },
        })
        verified = json_response({"successful": True, "response": {"transactionId": "txn-verify"}})
        settled = json_response({"successful": True, "response": {"transactionId": "txn-001"}})

        with patch.object(self.client.session, "request", side_effect=[token, created, verified, settled]):
            payment = self.client.request_payment({"amount": 300000, "transactionId": "abc"})
            verification = self.client.verify_payment("pay-token")
            settlement = self.client.settle_payment("pay-token")

        self.assertEqual(payment.payment_token, "pay-token")
        self.assertEqual(payment.payment_page_url, "https://cpg.torobpay.com/pay?payment_token=pay-token")
        self.assertEqual(verification.transaction_id, "txn-verify")
        self.assertEqual(settlement.transaction_id, "txn-001")

    def test_gateway_error_uses_user_message(self):
        token = json_response({"access_token": "jwt-token"})
        failed = json_response({
            "successful": False,
            "error": {"code": 1005, "message": "invalid token", "user_message": "توکن نامعتبر است"},
        }, status_code=400)

        with patch.object(self.client.session, "request", side_effect=[token, failed]):
            with self.assertRaises(TorobPayError) as raised:
                self.client.verify_payment("bad-token")

        self.assertEqual(raised.exception.code, 1005)
        self.assertEqual(str(raised.exception), "توکن نامعتبر است")

    def test_ineligible_response_is_false(self):
        token = json_response({"access_token": "jwt-token"})
        eligible = json_response({"successful": True, "response": {"eligible": False}})

        with patch.object(self.client.session, "request", side_effect=[token, eligible]):
            self.assertFalse(self.client.eligible(300000))

    def test_missing_credentials_raise(self):
        with self.assertRaises(TorobPayError):
            TorobPayClient(
                client_id="",
                client_secret="secret",
                username="merchant",
                password="secret",
                base_url="https://cpg.torobpay.com",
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
        self.settings = SiteSettings.objects.order_by("pk").first()
        if self.settings is None:
            self.settings = SiteSettings.objects.create(
                mediana_api_key="key",
                mediana_from_number="1000",
            )
        self.settings.zarinpal_currency = "IRT"
        self.settings.torobpay_client_id = "client-id"
        self.settings.torobpay_client_secret = "client-secret"
        self.settings.torobpay_username = "merchant"
        self.settings.torobpay_password = "secret"
        self.settings.torobpay_base_url = "https://cpg.torobpay.com"
        self.settings.save()
        self.request = RequestFactory().post("/payment/")
        self.request.db_alias = "default"

    def test_start_payment_converts_toman_to_rial(self):
        gateway = Mock()
        gateway.request_payment.return_value = TorobPayPayment(
            "pay-token",
            "https://cpg.torobpay.com/pay",
        )

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            result = _start_torobpay_payment(self.order, self.method, self.request, self.user)

        payload = gateway.request_payment.call_args.args[0]
        self.assertEqual(payload["amount"], 300000)
        self.assertEqual(payload["paymentMethodTypeDto"], "ONLINE_CREDIT")
        self.assertEqual(payload["name_full_customer"], "مریم رضایی")
        self.assertEqual(payload["postalCode"], "1234567890")
        self.assertEqual(payload["city"], "تهران")
        self.assertEqual(payload["province"], "تهران")
        self.assertEqual(payload["number_phone_registration"], "09120000000")
        self.assertEqual(payload["cartList"][0]["shippingAmount"], 50000)
        self.assertEqual(payload["cartList"][0]["cartItems"][0]["amount"], 250000)
        self.assertEqual(payload["cartList"][0]["cartItems"][0]["category"], "انگشتر")
        self.assertEqual(payload["cartList"][0]["cartItems"][0]["commissionType"], 0)
        self.assertIn("/payments/torobpay/callback/default/", payload["returnURL"])
        self.assertEqual(result.payment_url, "https://cpg.torobpay.com/pay")
        self.assertEqual(result.payment.gateway_token, "pay-token")
        self.assertEqual(result.payment.amount, 30000)
        self.assertEqual(result.payment.gateway_transaction_id, payload["transactionId"])

    def test_start_requires_postal_code(self):
        self.address.postal_code = ""
        self.address.save(update_fields=("postal_code",))

        with self.assertRaises(CheckoutError) as raised:
            _start_torobpay_payment(self.order, self.method, self.request, self.user)

        self.assertEqual(raised.exception.reason, "postal_code")
        self.assertFalse(Payment.objects.filter(order=self.order).exists())

    def test_successful_callback_verifies_settles_and_marks_order_paid(self):
        payment = Payment.objects.create(
            order=self.order,
            payment_method=self.method,
            amount=30000,
            status=PaymentStatus.PENDING,
            gateway_transaction_id="txn-local",
            gateway_token="pay-token",
        )
        gateway = Mock()
        gateway.verify_payment.return_value = TorobPayConfirmation("txn-verify")
        gateway.settle_payment.return_value = TorobPayConfirmation("txn-001")
        api = APIClient()
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = api.post(url, {"transactionId": "txn-local", "state": "OK", "amount": "300000"})
            repeated = api.post(url, {"transactionId": "txn-local", "state": "OK", "amount": "300000"})

        self.assertEqual(response.status_code, 200)
        self.assertEqual(repeated.status_code, 200)
        payment.refresh_from_db()
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.SUCCESS)
        self.assertEqual(payment.tracking_code, "txn-001")
        self.assertEqual(self.order.status, OrderStatus.PAID)
        self.assertEqual(self.product.state, ProductState.SOLD)
        gateway.verify_payment.assert_called_once_with("pay-token")
        gateway.settle_payment.assert_called_once_with("pay-token")

    def test_failed_callback_cancels_without_verify(self):
        payment = Payment.objects.create(
            order=self.order,
            payment_method=self.method,
            amount=30000,
            status=PaymentStatus.PENDING,
            gateway_transaction_id="txn-local",
            gateway_token="pay-token",
        )
        gateway = Mock()
        api = APIClient()
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = api.post(url, {"transactionId": "txn-local", "state": "FAILED", "amount": "300000"})

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.CANCELED)
        self.assertEqual(self.order.status, OrderStatus.SUBMITTED)
        gateway.verify_payment.assert_not_called()
        gateway.settle_payment.assert_not_called()

    def test_callback_can_settle_after_verify_error(self):
        payment = Payment.objects.create(
            order=self.order,
            payment_method=self.method,
            amount=30000,
            status=PaymentStatus.PENDING,
            gateway_transaction_id="txn-local",
            gateway_token="pay-token",
        )
        gateway = Mock()
        gateway.verify_payment.side_effect = TorobPayError("وضعیت سفارش نامعتبر است.", code=1053)
        gateway.settle_payment.return_value = TorobPayConfirmation("txn-001")
        api = APIClient()
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = api.post(url, {"transactionId": "txn-local", "state": "OK", "amount": "300000"})

        self.assertEqual(response.status_code, 200)
        payment.refresh_from_db()
        self.order.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.SUCCESS)
        self.assertEqual(self.order.status, OrderStatus.PAID)
        gateway.settle_payment.assert_called_once_with("pay-token")

    def test_amount_mismatch_does_not_verify(self):
        payment = Payment.objects.create(
            order=self.order,
            payment_method=self.method,
            amount=30000,
            status=PaymentStatus.PENDING,
            gateway_transaction_id="txn-local",
            gateway_token="pay-token",
        )
        gateway = Mock()
        api = APIClient()
        url = reverse("torobpay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_torobpay_client", return_value=gateway):
            response = api.post(url, {"transactionId": "txn-local", "state": "OK", "amount": "10"})

        self.assertEqual(response.status_code, 400)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.FAILED)
        gateway.verify_payment.assert_not_called()

    def test_payment_list_hides_torobpay_until_eligible(self):
        self.method.is_active = True
        self.method.save(update_fields=("is_active",))
        PaymentMethod.objects.create(name="Card", code="card", is_active=True)
        self.settings.torobpay_client_id = ""
        self.settings.save(update_fields=("torobpay_client_id",))

        self.assertFalse(order_is_torobpay_eligible(self.order))
        hidden = set(get_available_payment_methods(self.order).values_list("code", flat=True))
        self.assertNotIn("torobpay", hidden)
        self.assertIn("card", hidden)

        self.settings.torobpay_client_id = "client-id"
        self.settings.save(update_fields=("torobpay_client_id",))
        gateway = Mock()
        gateway.eligible.return_value = True
        with patch("order.torobpay.get_torobpay_client", return_value=gateway):
            shown = set(get_available_payment_methods(self.order).values_list("code", flat=True))

        self.assertIn("torobpay", shown)
        self.assertIn("card", shown)
        gateway.eligible.assert_called_once_with(300000)
