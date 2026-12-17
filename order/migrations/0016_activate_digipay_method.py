from django.db import migrations


def activate_digipay(apps, schema_editor):
    PaymentMethod = apps.get_model('order', 'PaymentMethod')
    PaymentMethod.objects.update_or_create(
        code='digipay',
        defaults={
            'name': 'خرید اعتباری دیجی‌پی',
            'description': 'پرداخت اعتباری و اقساطی با دیجی‌پی',
            'is_active': True,
        },
    )


def deactivate_digipay(apps, schema_editor):
    PaymentMethod = apps.get_model('order', 'PaymentMethod')
    PaymentMethod.objects.filter(code='digipay').update(is_active=False)


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0015_digipay_payment_method'),
    ]

    operations = [
        migrations.RunPython(activate_digipay, deactivate_digipay),
    ]
