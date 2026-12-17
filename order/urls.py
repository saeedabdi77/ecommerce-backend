from django.urls import path
from rest_framework import routers

from order.views import CartRetrieveView, CartItemViewSet, SelectDeliveryAddressView, DeliveryMethodListView, \
    SelectDeliveryMethodView, OrderConfigRetrieveView, PaymentMethodListView, SubmitOrderPaymentView, \
    ZarinpalCallbackView, TorobPayCallbackView, TorobPayEligibleView, TorobPayRequestView, TorobPayStatusView, \
    DigiPayCallbackView, DigiPayRequestView, DigiPayStatusView

urlpatterns = [
    path("config/", OrderConfigRetrieveView.as_view(), name="order-config"),
    path("cart/", CartRetrieveView.as_view()),
    path("delivery-address/", SelectDeliveryAddressView.as_view(), name="order-delivery-address"),
    path("delivery-methods/", DeliveryMethodListView.as_view(), name="delivery-method-list"),
    path("payment-methods/", PaymentMethodListView.as_view(), name="payment-method-list"),
    path("payment/", SubmitOrderPaymentView.as_view(), name="order-payment"),
    path("payments/zarinpal/callback/<str:db_alias>/", ZarinpalCallbackView.as_view(), name="zarinpal-callback"),
    path("payments/torobpay/eligible/", TorobPayEligibleView.as_view(), name="torobpay-eligible"),
    path("payments/torobpay/request/", TorobPayRequestView.as_view(), name="torobpay-request"),
    path("payments/torobpay/verify/", TorobPayStatusView.as_view(), name="torobpay-verify"),
    path("payments/torobpay/callback/<str:db_alias>/", TorobPayCallbackView.as_view(), name="torobpay-callback"),
    path("payments/digipay/request/", DigiPayRequestView.as_view(), name="digipay-request"),
    path("payments/digipay/verify/", DigiPayStatusView.as_view(), name="digipay-verify"),
    path("payments/digipay/callback/<str:db_alias>/", DigiPayCallbackView.as_view(), name="digipay-callback"),
    path("delivery-method/", SelectDeliveryMethodView.as_view(), name="order-delivery-method"),
]

router = routers.DefaultRouter()
router.register(r'cart/items', CartItemViewSet, basename='cart-item')
urlpatterns += router.urls
