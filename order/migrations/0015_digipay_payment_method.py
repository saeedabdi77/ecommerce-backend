from django.db import migrations


def create_digipay_method(apps, schema_editor):
    PaymentMethod = apps.get_model('order', 'PaymentMethod')
    PaymentMethod.objects.get_or_create(
        code='digipay',
        defaults={
            'name': 'خرید اعتباری دیجی‌پی',
            'description': 'پرداخت اعتباری و اقساطی با دیجی‌پی',
            'is_active': False,
        },
    )


def remove_digipay_method(apps, schema_editor):
    PaymentMethod = apps.get_model('order', 'PaymentMethod')
    PaymentMethod.objects.filter(code='digipay', is_active=False).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0014_payment_gateway_token_torobpay_method'),
    ]

    operations = [
        migrations.RunPython(create_digipay_method, remove_digipay_method),
    ]
