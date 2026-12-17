from django.db import migrations, models


def create_torobpay_method(apps, schema_editor):
    PaymentMethod = apps.get_model('order', 'PaymentMethod')
    PaymentMethod.objects.get_or_create(
        code='torobpay',
        defaults={
            'name': 'خرید اعتباری ترب‌پی',
            'description': 'پرداخت اقساطی با ترب‌پی',
            'is_active': False,
        },
    )


def remove_torobpay_method(apps, schema_editor):
    PaymentMethod = apps.get_model('order', 'PaymentMethod')
    PaymentMethod.objects.filter(code='torobpay', is_active=False).delete()


class Migration(migrations.Migration):

    dependencies = [
        ('order', '0013_order_name_nullable'),
    ]

    operations = [
        migrations.AddField(
            model_name='payment',
            name='gateway_token',
            field=models.CharField(blank=True, default='', max_length=200, verbose_name='توکن درگاه'),
        ),
        migrations.RunPython(create_torobpay_method, remove_torobpay_method),
    ]
