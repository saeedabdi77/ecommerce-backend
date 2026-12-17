import base64
import time
from unittest.mock import Mock, patch

from django.test import RequestFactory, TestCase, override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from order.checkout import deliver_digipay_order
from order.digipay import (
    DigiPayClient,
    DigiPayError,
    DigiPayTicket,
    DigiPayVerification,
    clear_token_cache,
)
from order.enums import OrderStatus, PaymentStatus
from order.models import Order, OrderItem, OrderItemProduct, Payment, PaymentMethod
from product.enums import ProductState
from product.models import Brand, Category, Product, ProductType
from user.models import User


def json_response(payload, status_code=200):
    response = Mock(status_code=status_code)
    response.json.return_value = payload
    return response


class DigiPayClientTests(TestCase):
    def setUp(self):
        clear_token_cache()
        self.client = DigiPayClient(
            client_id="client-id",
            client_secret="client-secret",
            username="merchant",
            password="secret",
            base_url="https://api.mydigipay.com/digipay/api/",
        )

    def test_token_is_cached_and_ticket_uses_upg_headers(self):
        token = json_response({
            "access_token": "jwt-token",
            "refresh_token": "refresh-token",
            "expires_in": 3600,
        })
        ticket = json_response({
            "result": {"status": 0, "message": "عملیات با موفقیت انجام شد"},
            "ticket": "v2:abc",
            "redirectUrl": "https://www.mydigipay.com/web-pay/tgs/v2:abc",
        })

        with patch.object(self.client.session, "request", side_effect=[token, ticket, ticket]) as request:
            created = self.client.create_ticket(300000, "09120000000", "provider-1", "https://shop.example/cb", {})
            self.client.access_token()

        self.assertEqual(created.redirect_url, "https://www.mydigipay.com/web-pay/tgs/v2:abc")
        self.assertEqual(request.call_count, 2)
        encoded = base64.b64encode(b"client-id:client-secret").decode()
        self.assertEqual(request.call_args_list[0].kwargs["headers"]["Authorization"], f"Basic {encoded}")
        self.assertEqual(request.call_args_list[0].kwargs["data"]["grant_type"], "password")
        ticket_call = request.call_args_list[1]
        self.assertEqual(ticket_call.kwargs["params"], {"type": 11})
        self.assertEqual(ticket_call.kwargs["headers"]["Authorization"], "Bearer jwt-token")
        self.assertEqual(ticket_call.kwargs["headers"]["Agent"], "WEB")
        self.assertEqual(ticket_call.kwargs["headers"]["Digipay-Version"], "2022-02-02")

    def test_expired_token_is_refreshed(self):
        login = json_response({"access_token": "jwt-token", "refresh_token": "refresh-token", "expires_in": 3600})
        refreshed = json_response({"access_token": "new-token", "refresh_token": "refresh-2", "expires_in": 3600})

        with patch.object(self.client.session, "request", return_value=login):
            self.client.access_token()
        from order.digipay import _token_cache
        _token_cache[self.client._cache_key()]["expires_at"] = time.monotonic() - 1

        with patch.object(self.client.session, "request", return_value=refreshed) as request:
            token = self.client.access_token()

        self.assertEqual(token, "new-token")
        self.assertEqual(request.call_args.kwargs["data"]["grant_type"], "refresh_token")
        self.assertEqual(request.call_args.kwargs["data"]["refresh_token"], "refresh-token")

    def test_refresh_unauthorized_logs_in_again(self):
        login = json_response({"access_token": "jwt-token", "refresh_token": "refresh-token", "expires_in": 3600})
        unauthorized = json_response({"result": {"status": 401, "message": "منقضی"}}, status_code=401)
        fresh = json_response({"access_token": "fresh-token", "refresh_token": "refresh-2", "expires_in": 3600})

        with patch.object(self.client.session, "request", return_value=login):
            self.client.access_token()
        from order.digipay import _token_cache
        _token_cache[self.client._cache_key()]["expires_at"] = time.monotonic() - 1

        with patch.object(self.client.session, "request", side_effect=[unauthorized, fresh]) as request:
            token = self.client.access_token()

        self.assertEqual(token, "fresh-token")
        self.assertEqual(request.call_args_list[1].kwargs["data"]["grant_type"], "password")

    def test_gateway_error_uses_result_message(self):
        token = json_response({"access_token": "jwt-token", "expires_in": 3600})
        failed = json_response({
            "result": {"status": 1054, "message": "اطلاعات ورودی اشتباه می‌باشد"},
        }, status_code=422)

        with patch.object(self.client.session, "request", side_effect=[token, failed]):
            with self.assertRaises(DigiPayError) as raised:
                self.client.verify_purchase(5, "track", "provider-1")

        self.assertEqual(str(raised.exception), "اطلاعات ورودی اشتباه می‌باشد")
        self.assertEqual(raised.exception.code, 1054)


@override_settings(
    DIGIPAY_CLIENT_ID="client-id",
    DIGIPAY_CLIENT_SECRET="client-secret",
    DIGIPAY_USERNAME="merchant",
    DIGIPAY_PASSWORD="secret",
    DIGIPAY_BASE_URL="https://api.mydigipay.com/digipay/api",
    SHOP_PUBLIC_URL="https://shop.example",
)
class DigiPayCheckoutTests(TestCase):
    def setUp(self):
        clear_token_cache()
        self.user = User.objects.create(phone_number="09120000000")
        category = Category.objects.create(name="انگشتر", slug="rings-digipay")
        brand = Brand.objects.create(name="آتشین", slug="atashin-digipay")
        self.product_type = ProductType.objects.create(
            category=category,
            brand=brand,
            name="انگشتر طلا",
            slug="ring-digipay",
            description="انگشتر",
            main_price=30000,
            sell_price=25000,
        )
        self.product = Product.objects.create(
            product_type=self.product_type,
            purchase_price=10000,
            state=ProductState.RESERVED,
        )
        self.order = Order.objects.create(
            user=self.user,
            first_name="مریم",
            last_name="رضایی",
            status=OrderStatus.SUBMITTED,
            total_price=25000,
            delivery_cost=5000,
        )
        self.item = OrderItem.objects.create(
            order=self.order,
            product_type=self.product_type,
            price=25000,
            count=1,
        )
        OrderItemProduct.objects.create(order_item=self.item, product=self.product)
        self.method = PaymentMethod.objects.get(code="digipay")
        self.request = RequestFactory().post("/payment/")
        self.request.db_alias = "default"
        self.api = APIClient()
        self.api.force_authenticate(self.user)

    def test_request_uses_stored_order_amount_in_rial(self):
        gateway = Mock()
        gateway.create_ticket.return_value = DigiPayTicket("v2:abc", "https://www.mydigipay.com/pay")

        with patch("order.checkout.get_digipay_client", return_value=gateway):
            response = self.api.post(
                reverse("digipay-request"),
                {"orderId": self.order.id},
                format="json",
            )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data, {"paymentUrl": "https://www.mydigipay.com/pay"})
        payload = gateway.create_ticket.call_args.kwargs
        self.assertEqual(payload["amount"], 300000)
        self.assertEqual(payload["cell_number"], "09120000000")
        self.assertIn("/payments/digipay/callback/default/", payload["callback_url"])
        self.assertEqual(payload["basket"]["items"], [{
            "productCode": str(self.product_type.id),
            "brand": "آتشین",
            "productType": 1,
            "count": 1,
        }])
        payment = Payment.objects.get(order=self.order)
        self.assertEqual(payment.amount, 30000)
        self.assertEqual(payment.gateway_transaction_id, payload["provider_id"])

    def test_callback_verifies_and_redirects(self):
        payment = self._pending_payment()
        gateway = Mock()
        gateway.verify_purchase.return_value = DigiPayVerification("track-9", 300000)
        url = reverse("digipay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_digipay_client", return_value=gateway):
            response = self.api.post(url, {
                "providerId": payment.gateway_transaction_id,
                "amount": "300000",
                "trackingCode": "track-9",
                "result": "SUCCESS",
                "type": 5,
            }, format="json")
            repeated = self.api.get(reverse("digipay-verify"), {"orderId": self.order.id})

        self.assertEqual(response.status_code, 303)
        self.assertEqual(
            response["Location"],
            f"https://shop.example/payment/callback?method=digipay&orderId={self.order.id}",
        )
        payment.refresh_from_db()
        self.order.refresh_from_db()
        self.product.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.SUCCESS)
        self.assertEqual(payment.tracking_code, "track-9")
        self.assertEqual(payment.gateway_token, "5")
        self.assertEqual(self.order.status, OrderStatus.PAID)
        self.assertEqual(self.product.state, ProductState.SOLD)
        self.assertEqual(repeated.data, {"success": True, "refId": "track-9"})
        gateway.verify_purchase.assert_called_once_with(5, "track-9", payment.gateway_transaction_id)

    def test_failed_callback_does_not_verify(self):
        payment = self._pending_payment()
        gateway = Mock()
        url = reverse("digipay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_digipay_client", return_value=gateway):
            response = self.api.post(url, {
                "providerId": payment.gateway_transaction_id,
                "result": "FAILURE",
                "amount": "300000",
                "type": 5,
            }, format="json")

        self.assertEqual(response.status_code, 303)
        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.CANCELED)
        gateway.verify_purchase.assert_not_called()

    def test_amount_mismatch_does_not_verify(self):
        payment = self._pending_payment()
        gateway = Mock()
        url = reverse("digipay-callback", kwargs={"db_alias": "default"})

        with patch("order.checkout.get_digipay_client", return_value=gateway):
            self.api.post(url, {
                "providerId": payment.gateway_transaction_id,
                "amount": "10",
                "trackingCode": "track-9",
                "result": "SUCCESS",
                "type": 5,
            }, format="json")

        payment.refresh_from_db()
        self.assertEqual(payment.status, PaymentStatus.FAILED)
        gateway.verify_purchase.assert_not_called()

    def test_delivery_is_sent_only_for_credit_and_bnpl(self):
        payment = self._pending_payment()
        payment.status = PaymentStatus.SUCCESS
        payment.tracking_code = "track-9"
        payment.gateway_token = "5"
        payment.save(update_fields=("status", "tracking_code", "gateway_token"))
        self.order.status = OrderStatus.PAID
        self.order.save(update_fields=("status",))
        gateway = Mock()

        with patch("order.checkout.get_digipay_client", return_value=gateway):
            with self.captureOnCommitCallbacks(execute=True):
                self.order.status = OrderStatus.DELIVERED
                self.order.save(update_fields=("status",))

        gateway.deliver_purchase.assert_called_once()
        purchase_type, tracking_code, invoice_number, products, delivery_date = gateway.deliver_purchase.call_args.args
        self.assertEqual(purchase_type, 5)
        self.assertEqual(tracking_code, "track-9")
        self.assertEqual(invoice_number, str(self.order.tracking_code))
        self.assertEqual(products, ["انگشتر طلا"])
        self.assertIsInstance(delivery_date, int)

        payment.gateway_token = "11"
        payment.save(update_fields=("gateway_token",))
        gateway.reset_mock()
        with patch("order.checkout.get_digipay_client", return_value=gateway):
            deliver_digipay_order(self.order.id)
        gateway.deliver_purchase.assert_not_called()

    def _pending_payment(self):
        return Payment.objects.create(
            order=self.order,
            payment_method=self.method,
            amount=30000,
            status=PaymentStatus.PENDING,
            gateway_transaction_id="provider-1",
        )
