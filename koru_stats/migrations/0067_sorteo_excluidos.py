from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("koru_stats", "0066_regalos_titulo_contrato"),
    ]

    operations = [
        migrations.AddField(
            model_name="raffle", name="excluidos",
            field=models.JSONField(
                blank=True, default=list,
                help_text="Quitados a mano del roster: [{id, nombre}]. «Fijar roster» ya no los vuelve a "
                          "meter; sus regalos sí entran en la bolsa")),
    ]
