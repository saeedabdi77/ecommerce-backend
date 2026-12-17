import base64
import time

import requests


TOROBPAY_CODE = "torobpay"
MIN_AMOUNT_RIAL = 200_000
MAX_AMOUNT_RIAL = 1_000_000_000
TOKEN_TTL_SECONDS = 50 * 60
_token_cache = {}


class TorobPayError(Exception):
    def __init__(self, message, *, code=None, status_code=None, response=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.response = response


class TorobPayPayment:
    def __init__(self, payment_token, payment_page_url):
        self.payment_token = payment_token
        self.payment_page_url = payment_page_url


class TorobPayConfirmation:
    def __init__(self, transaction_id):
        self.transaction_id = transaction_id


class TorobPayOffer:
    def __init__(self, eligible, title="", description=""):
        self.eligible = eligible
        self.title = title
        self.description = description


class TorobPayClient:
    def __init__(self, client_id, client_secret, username, password, base_url, timeout=15):
        if not all((client_id, client_secret, username, password, base_url)):
            raise TorobPayError("ترب‌پی تنظیم نشده است.")

        self.client_id = client_id
        self.client_secret = client_secret
        self.username = username
        self.password = password
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "Content-Type": "application/json",
        })

    def eligible(self, amount_rial):
        body = self._request(
            "GET",
            "/api/online/offer/v1/eligible",
            params={"amount": amount_rial},
            bearer=True,
        )
        response = body.get("response") if isinstance(body.get("response"), dict) else {}
        return TorobPayOffer(
            eligible=bool(response.get("eligible")),
            title=str(response.get("title_message") or ""),
            description=str(response.get("description") or ""),
        )

    def request_payment(self, payload):
        body = self._request("POST", "/api/online/payment/v1/token", json=payload, bearer=True)
        response = body.get("response") if isinstance(body.get("response"), dict) else {}
        payment_token = response.get("paymentToken")
        payment_page_url = response.get("paymentPageUrl")
        if not payment_token or not payment_page_url:
            raise TorobPayError("ترب‌پی لینک پرداخت برنگرداند.", response=body)
        return TorobPayPayment(payment_token=payment_token, payment_page_url=payment_page_url)

    def verify_payment(self, payment_token):
        return self._confirm("/api/online/payment/v1/verify", payment_token)

    def settle_payment(self, payment_token):
        return self._confirm("/api/online/payment/v1/settle", payment_token)

    def revert_payment(self, payment_token):
        return self._confirm("/api/online/payment/v1/revert", payment_token)

    def cancel_payment(self, payment_token):
        return self._confirm("/api/online/payment/v1/cancel", payment_token)

    def _confirm(self, path, payment_token):
        body = self._request("POST", path, json={"paymentToken": payment_token}, bearer=True)
        response = body.get("response") if isinstance(body.get("response"), dict) else {}
        return TorobPayConfirmation(str(response.get("transactionId") or ""))

    def access_token(self):
        now = time.monotonic()
        cached = _token_cache.get(self._cache_key())
        if cached and cached[1] > now:
            return cached[0]

        token = self._fetch_token()
        _token_cache[self._cache_key()] = (token, now + TOKEN_TTL_SECONDS)
        return token

    def _fetch_token(self):
        raw = f"{self.client_id}:{self.client_secret}".encode()
        basic = base64.b64encode(raw).decode()
        body = self._request(
            "POST",
            "/api/online/v1/oauth/token",
            json={"username": self.username, "password": self.password},
            headers={"Authorization": f"Basic {basic}"},
        )
        token = body.get("access_token")
        nested = body.get("response")
        if not token and isinstance(nested, dict):
            token = nested.get("access_token")
        if not token:
            raise TorobPayError("توکن ترب‌پی دریافت نشد.", response=body)
        return token

    def _cache_key(self):
        return (self.base_url, self.client_id, self.client_secret, self.username, self.password)

    def _request(self, method, path, *, json=None, params=None, bearer=False, headers=None):
        request_headers = dict(headers or {})
        if bearer:
            request_headers["Authorization"] = f"Bearer {self.access_token()}"

        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                params=params,
                headers=request_headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise TorobPayError("ارتباط با ترب‌پی برقرار نشد.") from exc

        try:
            body = response.json()
        except ValueError as exc:
            raise TorobPayError(
                "پاسخ ترب‌پی نامعتبر است.",
                status_code=response.status_code,
            ) from exc

        if not isinstance(body, dict):
            raise TorobPayError("پاسخ ترب‌پی نامعتبر است.", status_code=response.status_code, response=body)

        if response.status_code >= 400 or body.get("successful") is False:
            error = body.get("error") if isinstance(body.get("error"), dict) else {}
            raise TorobPayError(
                _error_message(error, response.status_code),
                code=error.get("code"),
                status_code=response.status_code,
                response=body,
            )

        return body


def clear_token_cache():
    _token_cache.clear()


def amount_to_rial(amount):
    try:
        value = int(amount)
    except (TypeError, ValueError) as exc:
        raise TorobPayError("مبلغ ترب‌پی نامعتبر است.") from exc
    if value < 0:
        raise TorobPayError("مبلغ ترب‌پی نامعتبر است.")
    return value * 10


def credentials_ready():
    from django.conf import settings

    return all((
        (settings.TOROBPAY_CLIENT_ID or "").strip(),
        (settings.TOROBPAY_CLIENT_SECRET or "").strip(),
        (settings.TOROBPAY_USERNAME or "").strip(),
        (settings.TOROBPAY_PASSWORD or "").strip(),
        (settings.TOROBPAY_BASE_URL or "").strip(),
    ))


def get_torobpay_client():
    from django.conf import settings

    if not credentials_ready():
        raise TorobPayError("ترب‌پی تنظیم نشده است.")

    return TorobPayClient(
        client_id=settings.TOROBPAY_CLIENT_ID.strip(),
        client_secret=settings.TOROBPAY_CLIENT_SECRET.strip(),
        username=settings.TOROBPAY_USERNAME.strip(),
        password=settings.TOROBPAY_PASSWORD.strip(),
        base_url=settings.TOROBPAY_BASE_URL.strip(),
    )


def check_eligibility(amount_toman):
    if not credentials_ready():
        return {"eligible": False}
    try:
        amount_rial = amount_to_rial(amount_toman)
    except TorobPayError:
        return {"eligible": False}
    if amount_rial < MIN_AMOUNT_RIAL or amount_rial > MAX_AMOUNT_RIAL:
        return {"eligible": False}
    try:
        offer = get_torobpay_client().eligible(amount_rial)
    except TorobPayError:
        return {"eligible": False}
    if not offer.eligible:
        return {"eligible": False}
    result = {"eligible": True}
    if offer.title:
        result["title"] = offer.title
    if offer.description:
        result["description"] = offer.description
    return result


def _error_message(error, status_code):
    if error.get("user_message"):
        return str(error["user_message"])
    if error.get("message"):
        return str(error["message"])
    return f"درخواست ترب‌پی ناموفق بود ({status_code})."
