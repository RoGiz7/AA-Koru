from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("koru_stats", "0065_regalos_nave_fiteada"),
    ]

    operations = [
        migrations.AddField(
            model_name="giftcontribution", name="titulo",
            field=models.CharField(
                blank=True, default="", max_length=200,
                help_text="Lo que el donante escribió en la descripción del contrato")),
    ]
