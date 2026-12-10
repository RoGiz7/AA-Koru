from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ("koru_stats", "0067_sorteo_excluidos"),
    ]

    operations = [
        migrations.AlterField(
            model_name="raffleprize", name="origen",
            field=models.CharField(
                choices=[("aportacion", "De una aportación"), ("exclusivo", "Exclusivo (del CEO)"),
                         ("lote", "Lote equilibrado")],
                default="aportacion", max_length=15)),
        migrations.AddField(
            model_name="raffleprize", name="contenido",
            field=models.JSONField(blank=True, default=list,
                                   help_text="Lote: [{n, q, v, tid}] — lo que hay que meter en el contrato")),
        migrations.AddField(
            model_name="raffleprize", name="donantes",
            field=models.JSONField(blank=True, default=list,
                                   help_text="Lote: mains que aportaron algo dentro; no les puede tocar")),
        migrations.AddField(
            model_name="raffleprize", name="aportaciones",
            field=models.ManyToManyField(blank=True, related_name="lotes", to="koru_stats.giftcontribution",
                                         help_text="Lote: contratos cuyos objetos van aquí")),
    ]
