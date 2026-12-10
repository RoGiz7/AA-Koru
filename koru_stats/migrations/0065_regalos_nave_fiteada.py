from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("koru_stats", "0064_paps_requeridas_corp"),
    ]

    operations = [
        migrations.AddField(
            model_name="giftcontributionitem", name="ensamblada",
            field=models.BooleanField(default=False, help_text="Nave montada (no empaquetada)")),
        migrations.AlterField(
            model_name="giftcontributionitem", name="es_bpc",
            field=models.BooleanField(default=False, help_text="raw_quantity -2 = copia de blueprint")),
        migrations.AddField(
            model_name="giftcontribution", name="nave_fiteada",
            field=models.BooleanField(
                default=False,
                help_text="Nave montada con módulos en el mismo contrato: valor conjunto casco + fiteo")),
    ]
