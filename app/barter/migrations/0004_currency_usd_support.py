# Generated manually for BRL/USD currency support and PTAX tracking.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("barter", "0003_barterorder_order_document"),
    ]

    operations = [
        migrations.RenameField(
            model_name="barterorder",
            old_name="package_value_brl",
            new_name="package_value",
        ),
        migrations.RenameField(
            model_name="barterorder",
            old_name="locked_price_per_bag_brl",
            new_name="locked_price_per_bag",
        ),
        migrations.RenameField(
            model_name="tradingcontract",
            old_name="price_per_bag_brl",
            new_name="price_per_bag",
        ),
        migrations.AddField(
            model_name="barterorder",
            name="currency",
            field=models.CharField(
                choices=[("BRL", "Real (R$)"), ("USD", "Dólar (US$)")],
                default="BRL",
                max_length=3,
                verbose_name="Moeda",
            ),
        ),
        migrations.AddField(
            model_name="tradingcontract",
            name="currency",
            field=models.CharField(
                choices=[("BRL", "Real (R$)"), ("USD", "Dólar (US$)")],
                default="BRL",
                max_length=3,
                verbose_name="Moeda",
            ),
        ),
        migrations.AddField(
            model_name="tradingsettlement",
            name="ptax_rate",
            field=models.DecimalField(
                blank=True,
                decimal_places=4,
                help_text="Opcional para contratos em dólar: taxa PTAX usada na conversão para R$.",
                max_digits=8,
                null=True,
                verbose_name="PTAX aplicada (R$/US$)",
            ),
        ),
        migrations.AlterField(
            model_name="barterorder",
            name="package_value",
            field=models.DecimalField(
                decimal_places=2, max_digits=14, verbose_name="Valor do pacote"
            ),
        ),
        migrations.AlterField(
            model_name="barterorder",
            name="locked_price_per_bag",
            field=models.DecimalField(
                decimal_places=2, max_digits=12, verbose_name="Preço travado por saca"
            ),
        ),
        migrations.AlterField(
            model_name="tradingcontract",
            name="price_per_bag",
            field=models.DecimalField(
                decimal_places=2, max_digits=12, verbose_name="Preço travado por saca"
            ),
        ),
    ]
