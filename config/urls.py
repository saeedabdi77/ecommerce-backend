"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include
from django.views.generic import TemplateView
from django.conf import settings
from django.conf.urls.static import static

from rest_framework import permissions

from drf_yasg.views import get_schema_view
from drf_yasg import openapi

from decouple import config

from config.admin_sites import default_admin, test_admin, fix_bazi, shop_ghab, fashion_jewelry
from order.views import SubmitOrderPaymentView

VERSION = 1

schema_view = get_schema_view(
    openapi.Info(
        title="Snippets API",
        default_version=VERSION,
        description="Test description",
        terms_of_service="https://www.google.com/policies/terms/",
        contact=openapi.Contact(email="contact@snippets.local"),
        license=openapi.License(name="BSD License"),
    ),
    public=True,
    permission_classes=[permissions.AllowAny],
)

urlpatterns = [
    path(f"{config('ADMIN_URL')}/default/", default_admin.urls),
    path(f"{config('ADMIN_URL')}/test/", test_admin.urls),
    path(f"{config('ADMIN_URL')}/fix-bazi/", fix_bazi.urls),
    path(f"{config('ADMIN_URL')}/shop-ghab/", shop_ghab.urls),
    path(f"{config('ADMIN_URL')}/fashion-jewelry/", fashion_jewelry.urls),
    path(f'{config("SWAGGER_URL")}/', schema_view.with_ui('swagger', cache_timeout=0), name='schema-swagger-ui'),
    path(f"{config('MANAGER_URL')}/default/", include("core.manager.urls")),
    path(f"{config('MANAGER_URL')}/test/", include("core.manager.urls")),
    path(f"{config('MANAGER_URL')}/fix-bazi/", include("core.manager.urls")),
    path(f"{config('MANAGER_URL')}/shop-ghab/", include("core.manager.urls")),
    path(f"{config('MANAGER_URL')}/fashion-jewelry/", include("core.manager.urls")),
    path(f'api/v{VERSION}/product/', include('product.urls')),
    path(f'api/v{VERSION}/auth/', include('user.auth_urls')),
    path(f'api/v{VERSION}/user/', include('user.urls')),
    path(f'api/v{VERSION}/locations/', include('user.location_urls')),
    path(f'api/v{VERSION}/repair/', include('repair.urls')),
    path(f'api/v{VERSION}/installation/', include('installation.urls')),
    path(f'api/v{VERSION}/order/', include('order.urls')),
    path(f'api/v{VERSION}/shop/orders/', SubmitOrderPaymentView.as_view(), name='shop-orders'),
] + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
