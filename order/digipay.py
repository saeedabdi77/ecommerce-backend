import base64
import re
import time

import requests


DIGIPAY_CODE = "digipay"
TICKET_TYPE = 11
CREDIT_PURCHASE_TYPE = 5
BNPL_PURCHASE_TYPE = 13
DELIVERY_PURCHASE_TYPES = (CREDIT_PURCHASE_TYPE, BNPL_PURCHASE_TYPE)
DURABLE_PRODUCT_TYPE = 1
TOKEN_EXPIRY_BUFFER_SECONDS = 60
_token_cache = {}


class DigiPayError(Exception):
    def __init__(self, message, *, code=None, status_code=None, response=None):
        super().__init__(message)
        self.code = code
        self.status_code = status_code
        self.response = response


class DigiPayTicket:
    def __init__(self, ticket, redirect_url):
        self.ticket = ticket
        self.redirect_url = redirect_url


class DigiPayVerification:
    def __init__(self, tracking_code, amount):
        self.tracking_code = tracking_code
        self.amount = amount


class DigiPayClient:
    def __init__(self, client_id, client_secret, username, password, base_url, timeout=15):
        if not all((client_id, client_secret, username, password, base_url)):
            raise DigiPayError("دیجی‌پی تنظیم نشده است.")

        self.client_id = client_id
        self.client_secret = client_secret
        self.username = username
        self.password = password
        self.timeout = timeout
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({"Accept": "application/json"})

    def create_ticket(self, amount, cell_number, provider_id, callback_url, basket):
        body = self._request(
            "POST",
            "/tickets/business",
            params={"type": TICKET_TYPE},
            json={
                "cellNumber": cell_number,
                "amount": amount,
                "providerId": provider_id,
                "callbackUrl": callback_url,
                "basketDetailsDto": basket,
            },
            bearer=True,
            upg=True,
        )
        redirect_url = body.get("redirectUrl")
        if not redirect_url:
            raise DigiPayError("دیجی‌پی لینک پرداخت برنگرداند.", response=body)
        return DigiPayTicket(ticket=str(body.get("ticket") or ""), redirect_url=redirect_url)

    def verify_purchase(self, purchase_type, tracking_code, provider_id):
        body = self._request(
            "POST",
            "/purchases/verify",
            params={"type": purchase_type},
            json={"trackingCode": tracking_code, "providerId": provider_id},
            bearer=True,
            upg=True,
        )
        confirmed = body.get("trackingCode") or tracking_code
        return DigiPayVerification(tracking_code=str(confirmed), amount=body.get("amount"))

    def deliver_purchase(self, purchase_type, tracking_code, invoice_number, products, delivery_date):
        self._request(
            "POST",
            "/purchases/deliver",
            params={"type": purchase_type},
            json={
                "deliveryDate": delivery_date,
                "invoiceNumber": invoice_number,
                "trackingCode": tracking_code,
                "products": products,
            },
            bearer=True,
            upg=True,
        )

    def access_token(self):
        now = time.monotonic()
        cached = _token_cache.get(self._cache_key())
        if cached and cached["expires_at"] > now:
            return cached["access_token"]

        if cached and cached.get("refresh_token"):
            try:
                token = self._fetch_token(refresh_token=cached["refresh_token"])
            except DigiPayError as exc:
                if exc.status_code != 401:
                    raise
                token = self._fetch_token()
        else:
            token = self._fetch_token()

        _token_cache[self._cache_key()] = token
        return token["access_token"]

    def _fetch_token(self, refresh_token=None):
        raw = f"{self.client_id}:{self.client_secret}".encode()
        basic = base64.b64encode(raw).decode()
        form = {"grant_type": "refresh_token", "refresh_token": refresh_token} if refresh_token else {
            "grant_type": "password",
            "username": self.username,
            "password": self.password,
        }
        body = self._request(
            "POST",
            "/oauth/token",
            data=form,
            headers={"Authorization": f"Basic {basic}"},
        )
        access_token = body.get("access_token")
        if not access_token:
            raise DigiPayError("توکن دیجی‌پی دریافت نشد.", response=body)
        try:
            expires_in = int(body.get("expires_in") or 3600)
        except (TypeError, ValueError):
            expires_in = 3600
        lifetime = max(expires_in - TOKEN_EXPIRY_BUFFER_SECONDS, 1)
        return {
            "access_token": access_token,
            "refresh_token": body.get("refresh_token") or "",
            "expires_at": time.monotonic() + lifetime,
        }

    def _cache_key(self):
        return (self.base_url, self.client_id, self.client_secret, self.username, self.password)

    def _invalidate_token(self):
        _token_cache.pop(self._cache_key(), None)

    def _request(self, method, path, *, json=None, data=None, params=None, bearer=False, upg=False, headers=None, _retried=False):
        request_headers = dict(headers or {})
        if upg:
            request_headers.setdefault("Agent", "WEB")
            request_headers.setdefault("Digipay-Version", "2022-02-02")
        if json is not None:
            request_headers.setdefault("Content-Type", "application/json; charset=UTF-8")
        if bearer:
            request_headers["Authorization"] = f"Bearer {self.access_token()}"

        try:
            response = self.session.request(
                method,
                f"{self.base_url}{path}",
                json=json,
                data=data,
                params=params,
                headers=request_headers,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise DigiPayError("ارتباط با دیجی‌پی برقرار نشد.") from exc

        try:
            body = response.json()
        except ValueError as exc:
            if response.status_code == 401:
                raise DigiPayError("اطلاعات ورود دیجی‌پی نامعتبر است.", status_code=401) from exc
            raise DigiPayError("پاسخ دیجی‌پی نامعتبر است.", status_code=response.status_code) from exc

        if not isinstance(body, dict):
            raise DigiPayError("پاسخ دیجی‌پی نامعتبر است.", status_code=response.status_code, response=body)

        if response.status_code == 401 and bearer and not _retried:
            self._invalidate_token()
            return self._request(
                method,
                path,
                json=json,
                data=data,
                params=params,
                bearer=bearer,
                upg=upg,
                headers=headers,
                _retried=True,
            )

        result = body.get("result") if isinstance(body.get("result"), dict) else None
        if response.status_code >= 400 or _result_failed(result):
            raise DigiPayError(
                _error_message(result, response.status_code),
                code=None if result is None else result.get("status"),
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
        raise DigiPayError("مبلغ دیجی‌پی نامعتبر است.") from exc
    if value < 0:
        raise DigiPayError("مبلغ دیجی‌پی نامعتبر است.")
    return value * 10


def normalize_cell_number(phone):
    digits = re.sub(r"\D", "", phone or "")
    if digits.startswith("0098"):
        digits = digits[4:]
    elif digits.startswith("98"):
        digits = digits[2:]
    if digits.startswith("9") and len(digits) == 10:
        digits = f"0{digits}"
    if not re.fullmatch(r"09\d{9}", digits or ""):
        raise DigiPayError("شماره موبایل دیجی‌پی نامعتبر است.")
    return digits


def pack_pending_reference(purchase_type, tracking_code):
    return f"{int(purchase_type)}:{tracking_code}"


def unpack_pending_reference(value):
    text = (value or "").strip()
    purchase_type, separator, tracking_code = text.partition(":")
    if not separator or not purchase_type.isdigit() or not tracking_code:
        return None
    return int(purchase_type), tracking_code


def credentials_ready():
    from django.conf import settings

    return all((
        (settings.DIGIPAY_CLIENT_ID or "").strip(),
        (settings.DIGIPAY_CLIENT_SECRET or "").strip(),
        (settings.DIGIPAY_USERNAME or "").strip(),
        (settings.DIGIPAY_PASSWORD or "").strip(),
        (settings.DIGIPAY_BASE_URL or "").strip(),
    ))


def get_digipay_client():
    from django.conf import settings

    if not credentials_ready():
        raise DigiPayError("دیجی‌پی تنظیم نشده است.")

    return DigiPayClient(
        client_id=settings.DIGIPAY_CLIENT_ID.strip(),
        client_secret=settings.DIGIPAY_CLIENT_SECRET.strip(),
        username=settings.DIGIPAY_USERNAME.strip(),
        password=settings.DIGIPAY_PASSWORD.strip(),
        base_url=settings.DIGIPAY_BASE_URL.strip(),
    )


def _result_failed(result):
    if result is None:
        return False
    try:
        return int(result.get("status")) != 0
    except (TypeError, ValueError):
        return True


def _error_message(result, status_code):
    if result and result.get("message"):
        return str(result["message"])
    if status_code == 401:
        return "اطلاعات ورود دیجی‌پی نامعتبر است."
    return f"درخواست دیجی‌پی ناموفق بود ({status_code})."
