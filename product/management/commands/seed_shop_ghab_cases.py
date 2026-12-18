from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from config.middleware import _tenant_local
from order.enums import DeliveryPricingStrategy
from order.models import DeliveryMethod, DeliveryPricing
from product.enums import ProductState
from product.management.commands._phone_cases import PHONE_CASES
from product.models import Brand, Category, Product, ProductType

MAIN_PRICE = 1_550_000
SALE_PRICE = 1_300_000
SAMSUNG_SALE_PRICE = 1_200_000
CATEGORY_SLUG = "phone-case"
CATEGORY_NAME = "قاب گوشی"
DELIVERY_NAME = "ارسال به سراسر کشور"
DELIVERY_PRICE = 200_000
BRAND_NAMES = {
    "apple": "اپل",
    "samsung": "سامسونگ",
    "xiaomi": "شیائومی",
    "huawei": "هواوی",
    "other": "مدل دیگر",
}


def case_sale_price(brand_slug):
    if brand_slug == "samsung":
        return SAMSUNG_SALE_PRICE
    return SALE_PRICE


def case_name(model_name):
    return f"قاب {model_name}"


class Command(BaseCommand):
    help = "Seed shop-ghab phone-case product types and warehouse stock."

    def add_arguments(self, parser):
        parser.add_argument("--database", default="phone_case_db")
        parser.add_argument("--stock", type=int, default=100)

    def handle(self, *args, **options):
        database = options["database"]
        stock = options["stock"]
        if database not in settings.DATABASES:
            raise CommandError(f"Unknown database: {database}")
        if stock < 1:
            raise CommandError("--stock must be at least 1.")
        self._validate_cases()

        _tenant_local.db = database
        try:
            with transaction.atomic(using=database):
                category = self.seed_category(database)
                brands = self.seed_brands(database)
                created_types, stocked = self.seed_cases(database, category, brands, stock)
                self.seed_delivery(database)
        finally:
            if hasattr(_tenant_local, "db"):
                del _tenant_local.db

        self.stdout.write(self.style.SUCCESS(
            f'Seeded {len(PHONE_CASES)} phone cases into "{database}": '
            f"{created_types} new product types, {stocked} warehouse units added."
        ))

    def _validate_cases(self):
        seen = set()
        for brand_slug, slug, model_name in PHONE_CASES:
            if brand_slug not in BRAND_NAMES:
                raise CommandError(f"Unknown brand {brand_slug} for {slug}.")
            if not slug or len(slug) > 50 or slug in seen:
                raise CommandError(f"Invalid phone slug: {slug}")
            if not model_name.strip():
                raise CommandError(f"Missing model name for {slug}.")
            seen.add(slug)

    def seed_delivery(self, database):
        method, created = DeliveryMethod.objects.using(database).get_or_create(
            name=DELIVERY_NAME,
            defaults={
                "description": "ارسال به تمام شهرها",
                "is_active": True,
                "is_tehran_city_only": False,
            },
        )
        if not created and (not method.is_active or method.is_tehran_city_only):
            method.is_active = True
            method.is_tehran_city_only = False
            method.save(using=database, update_fields=["is_active", "is_tehran_city_only", "updated_at"])

        pricing, pricing_created = DeliveryPricing.objects.using(database).get_or_create(
            delivery_method=method,
            strategy=DeliveryPricingStrategy.FIXED,
            defaults={"price": DELIVERY_PRICE, "condition": {}},
        )
        if not pricing_created and pricing.price != DELIVERY_PRICE:
            pricing.price = DELIVERY_PRICE
            pricing.save(using=database, update_fields=["price", "updated_at"])
        self.stdout.write(
            f'Delivery {method.name} {"created" if created else "exists"} at {DELIVERY_PRICE}'
        )

    def seed_category(self, database):
        category, created = Category.objects.using(database).get_or_create(
            slug=CATEGORY_SLUG,
            defaults={"name": CATEGORY_NAME, "order": 10},
        )
        if not created and category.name != CATEGORY_NAME:
            category.name = CATEGORY_NAME
            category.save(using=database, update_fields=["name", "updated_at"])
        self.stdout.write(f'Category {category.name} {"created" if created else "exists"}')
        return category

    def seed_brands(self, database):
        brands = {}
        for slug, name in BRAND_NAMES.items():
            brand, created = Brand.objects.using(database).get_or_create(
                slug=slug,
                defaults={"name": name, "is_active": True},
            )
            if not created and (brand.name != name or not brand.is_active):
                brand.name = name
                brand.is_active = True
                brand.save(using=database, update_fields=["name", "is_active", "updated_at"])
            brands[slug] = brand
            self.stdout.write(f'Brand {name} {"created" if created else "exists"}')
        return brands

    def seed_cases(self, database, category, brands, stock):
        created_types = 0
        stocked = 0
        for brand_slug, slug, model_name in PHONE_CASES:
            name = case_name(model_name)
            sale_price = case_sale_price(brand_slug)
            description = f"قاب گوشی {model_name}"
            product_type, created = ProductType.objects.using(database).get_or_create(
                slug=slug,
                defaults={
                    "category": category,
                    "brand": brands[brand_slug],
                    "name": name,
                    "description": description,
                    "active": True,
                    "main_price": MAIN_PRICE,
                    "sell_price": sale_price,
                    "seo_title": name[:150],
                    "seo_description": description[:500],
                },
            )
            if created:
                created_types += 1
            else:
                product_type.category = category
                product_type.brand = brands[brand_slug]
                product_type.name = name
                product_type.description = description
                product_type.active = True
                product_type.main_price = MAIN_PRICE
                product_type.sell_price = sale_price
                product_type.seo_title = name[:150]
                product_type.seo_description = description[:500]
                product_type.save(using=database)

            stocked += self.top_up_stock(database, product_type, stock)
            self.stdout.write(f'Case {slug} {"created" if created else "updated"}')
        return created_types, stocked

    def top_up_stock(self, database, product_type, stock):
        current = Product.objects.using(database).filter(
            product_type=product_type,
            state=ProductState.IN_WAREHOUSE,
        ).count()
        missing = stock - current
        if missing <= 0:
            return 0

        now = timezone.now()
        Product.objects.using(database).bulk_create([
            Product(
                product_type=product_type,
                purchase_price=product_type.sell_price,
                serial=f"CASE-{product_type.slug}-{current + index}",
                state=ProductState.IN_WAREHOUSE,
                created_at=now,
                updated_at=now,
                is_deleted=False,
            )
            for index in range(1, missing + 1)
        ])
        return missing
