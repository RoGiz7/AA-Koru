from django.db import models
from django.contrib.auth.models import User
from django.utils import timezone


class General(models.Model):
    class Meta:
        managed = False
        default_permissions = ()
        permissions = (
            ("basic_access",        "Puede ver Estadísticas y Mi Dashboard"),
            ("corp_finance_access", "Puede ver Finanzas Corp"),
            ("moon_tax_access",     "Puede ver Tax Lunas"),
            ("moon_tax_admin",      "Puede gestionar tax de lunas"),
            ("pvp_access",          "Puede ver estadísticas PvP detalladas"),
            ("fc_access",           "Puede ver panel FC/Director"),
            ("auditor_access",      "Puede ver el panel Auditor (seguridad)"),
            ("auditor_admin",       "Puede configurar el Auditor y revisar/descartar alertas"),
            ("auditor_corp_health",  "Puede ver el panel de Salud de Corp (Directores/CEO)"),
            ("tickets_reclutamiento",   "Tickets: ve Reclutamiento"),
            ("tickets_directores",      "Tickets: ve A Directores"),
            ("tickets_asuntos_internos","Tickets: ve Asuntos Internos"),
            ("tickets_it",              "Tickets: ve IT y Soporte"),
            ("tickets_soporte",         "Tickets: ve solo Soporte (ayudantes)"),
            ("tickets_admin",           "Tickets: ve todos los tipos"),
            ("gift_access",   "Regalos: ve lo suyo (Mi aportación)"),
            ("gift_manage",   "Regalos: gestiona aportaciones, sorteos y entregas"),
            ("gift_ceo",      "Regalos: monta los sorteos especiales del CEO"),
            ("recruit_apply",  "Reclutamiento: puede enviar una solicitud"),
            ("recruit_manage", "Reclutamiento: gestiona solicitudes y entrevista"),
            ("paps_access",  "PAPs: ve el cumplimiento de la alianza"),
            ("paps_admin",   "PAPs: importa ficheros y clasifica flotas"),
            ("paps_regimen", "PAPs: marca los meses de paz o guerra"),
        )


class TrackedCorporation(models.Model):
    corporation_id   = models.PositiveIntegerField(unique=True, help_text="EVE Online Corporation ID")
    corporation_name = models.CharField(max_length=100, help_text="Nombre descriptivo")
    is_active        = models.BooleanField(default=True)

    class Meta:
        verbose_name        = "Corp rastreada"
        verbose_name_plural = "Corps rastreadas"
        ordering            = ["corporation_name"]

    def __str__(self):
        return f"{self.corporation_name} ({self.corporation_id})"


class MoonTaxConfig(models.Model):
    tag               = models.CharField(max_length=100, default="default", unique=True)
    ubiquitous_rate   = models.DecimalField(max_digits=5, decimal_places=2, default=5.00)
    common_rate       = models.DecimalField(max_digits=5, decimal_places=2, default=8.00)
    uncommon_rate     = models.DecimalField(max_digits=5, decimal_places=2, default=12.00)
    rare_rate         = models.DecimalField(max_digits=5, decimal_places=2, default=18.00)
    exceptional_rate  = models.DecimalField(max_digits=5, decimal_places=2, default=25.00)
    is_active         = models.BooleanField(default=True)
    period_desde      = models.CharField(
        max_length=7, default="2026-07",
        help_text="Primer período que se cobra (YYYY-MM). El minado anterior NO genera deuda: "
                  "aplicar las tasas de hoy a minado viejo produce cifras sin sentido. "
                  "Arranca en 2026-07 porque la fractura #190 se repartio entre julio y agosto.")
    updated_at        = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Configuración de tax lunar"
        verbose_name_plural = "Configuración de tax lunar"

    def __str__(self):
        return (f"{self.tag} — U:{self.ubiquitous_rate}% C:{self.common_rate}% "
                f"UC:{self.uncommon_rate}% R:{self.rare_rate}% E:{self.exceptional_rate}%")

    @property
    def rates_by_group(self):
        return {
            1884: float(self.ubiquitous_rate)  / 100,
            1920: float(self.common_rate)      / 100,
            1921: float(self.uncommon_rate)    / 100,
            1922: float(self.rare_rate)        / 100,
            1923: float(self.exceptional_rate) / 100,
        }


class MoonTaxPayment(models.Model):
    character_id   = models.IntegerField(db_index=True)
    character_name = models.CharField(max_length=100)
    period         = models.CharField(max_length=7, db_index=True)
    isk_owed       = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    is_paid        = models.BooleanField(default=False, db_index=True)
    paid_by        = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="moon_tax_payments_approved"
    )
    paid_at        = models.DateTimeField(null=True, blank=True)
    notes          = models.TextField(blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)
    updated_at     = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Tax lunar — pago"
        verbose_name_plural = "Tax lunar — pagos"
        unique_together     = ("character_id", "period")
        ordering            = ["-period", "character_name"]

    def __str__(self):
        estado = "✅ PAGADO" if self.is_paid else "⏳ PENDIENTE"
        return f"{self.character_name} | {self.period} | {self.isk_owed} ISK | {estado}"


# ---------------------------------------------------------------------------
# Tablas resumen — pre-agregadas por Celery, consultadas por las vistas
# ---------------------------------------------------------------------------

class CharacterMonthlySummary(models.Model):
    """
    Totales por personaje principal por mes.
    Populated by: tasks.aggregate_monthly_summary (Celery)
    """
    main_character_id   = models.IntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    corporation_id      = models.IntegerField(db_index=True, default=0)
    period              = models.CharField(max_length=7, db_index=True)

    # Minería
    mining_units             = models.BigIntegerField(default=0)
    mining_m3                = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    mining_isk               = models.DecimalField(max_digits=20, decimal_places=2, default=0,
                                                   help_text="ISK a precio raw (market sell)")
    mining_isk_compressed    = models.DecimalField(max_digits=20, decimal_places=2, default=0,
                                                   help_text="ISK si se vendiera comprimido")
    mining_isk_reprocessed   = models.DecimalField(max_digits=20, decimal_places=2, default=0,
                                                   help_text="ISK si se reprocesara al 85%")

    # Wallet
    bounty_isk = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    ess_isk    = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Resumen mensual por personaje"
        verbose_name_plural = "Resúmenes mensuales por personaje"
        constraints = [
            models.UniqueConstraint(
                fields=["main_character_id", "period"],
                name="unique_char_monthly_summary",
            ),
        ]
        indexes = [
            models.Index(fields=["period", "corporation_id"], name="koru_cms_period_corp"),
            models.Index(fields=["period", "mining_isk"],     name="koru_cms_period_mining"),
            models.Index(fields=["period", "bounty_isk"],     name="koru_cms_period_bounty"),
        ]

    def __str__(self):
        return f"{self.main_character_name} | {self.period}"

    @property
    def total_isk(self):
        return self.mining_isk + self.bounty_isk + self.ess_isk


class CharacterMonthlyOre(models.Model):
    """
    Desglose de tipos de ore por personaje principal por mes.
    Populated by: tasks.aggregate_monthly_ore (Celery)
    """
    main_character_id = models.IntegerField(db_index=True)
    corporation_id    = models.IntegerField(db_index=True, default=0)
    period            = models.CharField(max_length=7, db_index=True)

    type_id   = models.IntegerField()
    type_name = models.CharField(max_length=100)
    quantity  = models.BigIntegerField(default=0)
    m3        = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    isk             = models.DecimalField(max_digits=20, decimal_places=2, default=0,
                                          help_text="ISK a precio raw (market sell)")
    isk_compressed  = models.DecimalField(max_digits=20, decimal_places=2, default=0,
                                          help_text="ISK si se vendiera comprimido")
    isk_reprocessed = models.DecimalField(max_digits=20, decimal_places=2, default=0,
                                          help_text="ISK si se reprocesara al 85%")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Ore mensual por personaje"
        verbose_name_plural = "Ore mensuales por personaje"
        constraints = [
            models.UniqueConstraint(
                fields=["main_character_id", "period", "type_id"],
                name="unique_char_monthly_ore",
            ),
        ]
        indexes = [
            models.Index(fields=["period", "corporation_id", "type_id"], name="koru_cmo_period_corp_type"),
        ]

    def __str__(self):
        return f"{self.main_character_id} | {self.period} | {self.type_name}"


# ---------------------------------------------------------------------------
# Precios de ore — actualizados periódicamente desde Fuzzwork Market API
# ---------------------------------------------------------------------------

class OreMarketPrice(models.Model):
    """
    Precio de mercado de cada tipo de ore, en tres modalidades de valoración.
    Todos los precios son ISK por unidad de ore SIN comprimir (normalizados).
    Populated by: tasks.update_ore_prices (Celery, diario)
    """
    type_id   = models.IntegerField(unique=True, db_index=True)
    type_name = models.CharField(max_length=100)

    price_raw          = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    price_compressed   = models.DecimalField(max_digits=20, decimal_places=4, default=0)
    price_reprocessed  = models.DecimalField(max_digits=20, decimal_places=4, default=0)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Precio de ore"
        verbose_name_plural = "Precios de ore"
        ordering            = ["type_name"]

    def __str__(self):
        return f"{self.type_name} — raw:{self.price_raw} | comp:{self.price_compressed} | repr:{self.price_reprocessed}"


# ---------------------------------------------------------------------------
# PvP mensual — pre-agregado desde aastatistics_zkillmonth
# ---------------------------------------------------------------------------

class CharacterMonthlyPvp(models.Model):
    """
    Estadísticas PvP mensuales por personaje principal.
    Fuente: aastatistics_zkillmonth (zKill API)
    Populated by: tasks.aggregate_character_monthly_pvp (Celery)
    """
    main_character_id   = models.IntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    corporation_id      = models.IntegerField(db_index=True, default=0)
    period              = models.CharField(max_length=7, db_index=True)

    ships_destroyed = models.IntegerField(default=0)
    ships_lost      = models.IntegerField(default=0)
    isk_destroyed   = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    isk_lost        = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    # Detalle de participación (desde ESI attackers[])
    final_blows     = models.IntegerField(default=0)   # tiros de gracia
    participations  = models.IntegerField(default=0)   # killmails donde aparece como atacante
    solo_kills      = models.IntegerField(default=0)   # kills en solitario (zkb.solo)
    top_damage_kills = models.IntegerField(default=0)  # kills donde hizo más daño (sin ser final blow)
    damage_dealt    = models.BigIntegerField(default=0) # daño total infligido

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "PvP mensual por personaje"
        verbose_name_plural = "PvP mensuales por personaje"
        constraints = [
            models.UniqueConstraint(
                fields=["main_character_id", "period"],
                name="unique_char_monthly_pvp",
            ),
        ]
        indexes = [
            models.Index(fields=["period", "corporation_id"],  name="koru_pvp_period_corp"),
            models.Index(fields=["period", "isk_destroyed"],   name="koru_pvp_period_isk"),
            models.Index(fields=["period", "ships_destroyed"], name="koru_pvp_period_ships"),
        ]

    def __str__(self):
        return f"{self.main_character_name} | {self.period} | {self.ships_destroyed}K/{self.ships_lost}D"

    @property
    def isk_efficiency(self):
        total = self.isk_destroyed + self.isk_lost
        if not total:
            return 0.0
        return float(self.isk_destroyed / total * 100)

    @property
    def kd_ratio(self):
        if not self.ships_lost:
            return float(self.ships_destroyed)
        return float(self.ships_destroyed / self.ships_lost)


class CharacterKillRecord(models.Model):
    """Registro individual de killmail — kills y losses por personaje."""

    main_character_id   = models.BigIntegerField(db_index=True)
    main_character_name = models.CharField(max_length=255, default="")
    killmail_id         = models.BigIntegerField()
    period              = models.CharField(max_length=7, db_index=True)  # "2026-05"
    is_loss             = models.BooleanField(default=False)
    ship_type_id        = models.IntegerField(default=0)   # nave víctima (kills) o nave propia (losses)
    ship_name           = models.CharField(max_length=255, default="")
    value_isk           = models.FloatField(default=0.0)
    kill_date           = models.DateField(null=True, blank=True)
    final_blow          = models.BooleanField(default=False)
    solo                = models.BooleanField(default=False)
    # Datos del enemigo (solo en losses: el piloto que dio el final blow)
    enemy_char_id       = models.BigIntegerField(null=True, blank=True, db_index=True)
    enemy_char_name     = models.CharField(max_length=255, default="", blank=True)
    enemy_corp_id       = models.IntegerField(null=True, blank=True, db_index=True)
    enemy_corp_name     = models.CharField(max_length=255, default="", blank=True)
    # Hora EVE (UTC) del killmail — para heatmap de actividad
    kill_hour           = models.SmallIntegerField(null=True, blank=True)  # 0-23
    # Datos de la víctima (en KILLS: para detectar awox = matar a propio/blue)
    victim_corp_id      = models.IntegerField(null=True, blank=True, db_index=True)
    victim_corp_name    = models.CharField(max_length=255, default="", blank=True)
    victim_alliance_id  = models.IntegerField(null=True, blank=True, db_index=True)
    # ★ Quien iba DENTRO. Sin esto un awox no se distingue de matar a tu propio
    # alt, y una baliza o un MTU (que no llevan piloto) parecian awox.
    victim_char_id      = models.BigIntegerField(null=True, blank=True, db_index=True)

    class Meta:
        verbose_name        = "Registro killmail"
        verbose_name_plural = "Registros killmail"
        unique_together = ("main_character_id", "killmail_id")
        indexes = [
            models.Index(fields=["main_character_id", "period", "is_loss"],
                         name="koru_killrec_char_period_loss"),
        ]

    def __str__(self):
        t = "Loss" if self.is_loss else "Kill"
        return f"{self.main_character_name} | {t} | {self.killmail_id}"

    @property
    def zkill_url(self):
        return f"https://zkillboard.com/kill/{self.killmail_id}/"

    @property
    def ship_image_url(self):
        return f"https://images.evetech.net/types/{self.ship_type_id}/render?size=64"


# ---------------------------------------------------------------------------
# Auditor — detección de patrones/comportamiento (Fase 1)
# ---------------------------------------------------------------------------

class AuditorConfig(models.Model):
    """Umbrales, pesos y listas de standings — singleton por 'tag'."""
    tag = models.CharField(max_length=50, default="default", unique=True)

    # Pesos de dimensión (0–1, idealmente suman 1) — prioridad al comportamiento
    w_pvp        = models.DecimalField(max_digits=4, decimal_places=2, default=0.25)
    w_ciclo      = models.DecimalField(max_digits=4, decimal_places=2, default=0.20)
    w_espias     = models.DecimalField(max_digits=4, decimal_places=2, default=0.20)
    w_fuga       = models.DecimalField(max_digits=4, decimal_places=2, default=0.15)
    w_huecos     = models.DecimalField(max_digits=4, decimal_places=2, default=0.10)
    w_financiero = models.DecimalField(max_digits=4, decimal_places=2, default=0.10)

    # Umbrales de nivel (0–100)
    umbral_amarillo = models.IntegerField(default=30)
    umbral_naranja  = models.IntegerField(default=60)
    umbral_rojo     = models.IntegerField(default=80)

    # Parámetros de señales
    token_stale_dias     = models.IntegerField(default=7,  help_text="Días sin sync de wallet/assets = token stale")
    inactividad_dias     = models.IntegerField(default=14, help_text="Días sin last_known_login = inactivo")
    donacion_externa_min = models.BigIntegerField(default=500_000_000, help_text="ISK mínimo de donación externa para señal")

    # Standings — cacheados por sync_blue_standings() desde los States del core de AA
    blue_alliance_ids  = models.JSONField(default=list, blank=True)  # State "Aliados"
    blue_corp_ids      = models.JSONField(default=list, blank=True)
    own_alliance_ids   = models.JSONField(default=list, blank=True)  # States propios (Miembros/Academy)
    own_corp_ids       = models.JSONField(default=list, blank=True)
    # IDs de States a considerar (configurable de cara a plugin)
    blue_state_ids     = models.JSONField(default=list, blank=True)  # p.ej. [7]
    own_state_ids      = models.JSONField(default=list, blank=True)  # p.ej. [2, 4]

    # Assets/staging (se usa en Fase 2)
    staging_location_ids = models.JSONField(default=list, blank=True)

    # Calibración: True = sin push a Discord (solo dashboard)
    modo_calibracion  = models.BooleanField(default=True)
    calibracion_hasta = models.DateField(null=True, blank=True)

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Configuración del Auditor"
        verbose_name_plural = "Configuración del Auditor"

    def __str__(self):
        modo = "CALIBRACIÓN" if self.modo_calibracion else "ACTIVO"
        return f"AuditorConfig[{self.tag}] — {modo}"


class AuditorRiskScore(models.Model):
    """Score de riesgo por personaje principal por periodo, recalculado por Celery."""
    main_character_id   = models.IntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    corporation_id      = models.IntegerField(db_index=True, default=0)
    period              = models.CharField(max_length=7, db_index=True)  # YYYY-MM

    score_pvp        = models.IntegerField(default=0)
    score_ciclo      = models.IntegerField(default=0)
    score_espias     = models.IntegerField(default=0)
    score_fuga       = models.IntegerField(default=0)
    score_huecos     = models.IntegerField(default=0)
    score_financiero = models.IntegerField(default=0)
    risk_total       = models.IntegerField(default=0, db_index=True)
    nivel            = models.CharField(max_length=10, default="verde")  # verde/amarillo/naranja/rojo

    detalle     = models.JSONField(default=dict, blank=True)  # señales disparadas + valores
    computed_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Score de riesgo (Auditor)"
        verbose_name_plural = "Scores de riesgo (Auditor)"
        constraints = [
            models.UniqueConstraint(
                fields=["main_character_id", "period"],
                name="unique_auditor_score",
            ),
        ]
        indexes = [
            models.Index(fields=["period", "risk_total"],     name="koru_aud_period_risk"),
            models.Index(fields=["period", "corporation_id"], name="koru_aud_period_corp"),
        ]

    def __str__(self):
        return f"{self.main_character_name} | {self.period} | {self.risk_total} ({self.nivel})"


class AuditorExclusion(models.Model):
    """
    Un falso positivo que un director ha marcado a mano.

    ★ El sistema no puede saber que «Uomaa Po» es un alt sin registrar, ni que
    aquella Apocalypse fue un duelo pactado. Una persona sí. Sin esto, la misma
    señal falsa vuelve cada mes y la gente aprende a no mirar el Auditor.

    Se guarda QUIÉN y POR QUÉ: marcar algo como falso positivo es una decisión,
    y tiene que poder revisarse.
    """
    TIPO_ALT  = "alt"     # destinatario de donaciones que es alt suyo sin registrar
    TIPO_KILL = "kill"    # killmail que no es awox (duelo, acuerdo…)
    TIPOS = [(TIPO_ALT, "Alt sin registrar"), (TIPO_KILL, "Kill que no es awox")]

    main_character_id = models.BigIntegerField(db_index=True)
    tipo        = models.CharField(max_length=10, choices=TIPOS)
    objetivo_id = models.BigIntegerField(help_text="character_id del destinatario o killmail_id")
    etiqueta    = models.CharField(max_length=150, blank=True, default="",
                                   help_text="Nombre o nave, para leerlo sin buscar el id")
    motivo      = models.CharField(max_length=300)
    creado_por  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="auditor_exclusiones")
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Auditor — falso positivo marcado"
        verbose_name_plural = "Auditor — falsos positivos marcados"
        ordering            = ["-created_at"]
        constraints = [
            models.UniqueConstraint(fields=["main_character_id", "tipo", "objetivo_id"],
                                    name="uniq_auditor_exclusion"),
        ]

    def __str__(self):
        return f"{self.main_character_id} · {self.tipo} · {self.etiqueta or self.objetivo_id}"


class AuditorAlert(models.Model):
    """Evento de alerta — el 'aviso' que se revisa y se acusa de recibo."""
    main_character_id   = models.IntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    # ⚠ `period` es el periodo en que se vio POR PRIMERA VEZ, no «la alerta de
    # ese mes». Hasta 0.49 había una alerta por piloto, código Y MES: un piloto
    # inactivo desde junio generaba cinco alertas idénticas, y ninguna se
    # cerraba al desaparecer el motivo. Medido el 24/10/2026: 369 alertas para
    # 224 situaciones reales, y **ni una sola** cerrada en cinco meses.
    period    = models.CharField(max_length=7, db_index=True)
    visto_en  = models.CharField(max_length=7, blank=True, default="", db_index=True,
                                 help_text="Último periodo en que la señal seguía disparando")
    veces     = models.IntegerField(default=1, help_text="Periodos en que ha disparado")

    familia   = models.CharField(max_length=20)   # pvp/ciclo/espias/fuga/huecos/financiero
    codigo    = models.CharField(max_length=50)   # p.ej. "token_caido"
    severidad = models.CharField(max_length=10, default="warn")  # info/warn/critico
    titulo    = models.CharField(max_length=200)
    detalle   = models.JSONField(default=dict, blank=True)

    # abierta / revisada / descartada / resuelta
    # ★ «resuelta» la pone el sistema cuando el motivo deja de dispararse: es
    # lo que permite VACIAR la lista. «revisada» y «descartada» las pone una
    # persona y son decisiones suyas — el sistema no las toca.
    estado    = models.CharField(max_length=15, default="abierta", db_index=True)
    resuelta_en = models.CharField(max_length=7, blank=True, default="",
                                   help_text="Periodo en que dejó de dispararse")

    revisada_por  = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="auditor_alerts_revisadas",
    )
    revisada_at   = models.DateTimeField(null=True, blank=True)
    nota_revision = models.TextField(blank=True)
    created_at    = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name        = "Alerta del Auditor"
        verbose_name_plural = "Alertas del Auditor"
        ordering = ["-created_at"]
        constraints = [
            # ⚠ SIN `period`. Una situación es una alerta, se repita los meses
            # que se repita. Con el periodo dentro, la lista solo podía crecer.
            models.UniqueConstraint(
                fields=["main_character_id", "codigo"],
                name="unique_auditor_alert_code",
            ),
        ]
        indexes = [
            models.Index(fields=["estado", "severidad"], name="koru_alert_estado_sev"),
        ]

    def __str__(self):
        return f"[{self.severidad}] {self.main_character_name} | {self.codigo} | {self.estado}"


# ---------------------------------------------------------------------------
# Auditor — Fase 2: precios generales, snapshots y ciclo de vida
# ---------------------------------------------------------------------------

class KoruMarketPrice(models.Model):
    """Precio de mercado general por type_id (CCP ESI /markets/prices/ o Fuzzwork).
    Sustituye a eveuniverse_evemarketprice para valorar assets de cualquier tipo."""
    type_id        = models.IntegerField(unique=True, db_index=True)
    type_name      = models.CharField(max_length=255, default="", blank=True)
    average_price  = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    adjusted_price = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    updated_at     = models.DateTimeField(auto_now=True)

    # --- Jita (The Forge / Jita 4-4), para valorar regalos --------------------
    # `average_price` de la ESI NO es precio vendible: para un BPO es su valor
    # base, y por eso valorar assets con el a pelo inflo 610 B el patrimonio en
    # koru-desktop. Estas columnas traen el mercado REAL y se usan para los
    # rangos; `average_price` se queda al lado como contraste para la regla de
    # desviacion.
    jita_buy_max   = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True,
                                         help_text="Mejor orden de compra en Jita: lo que te darian por el")
    jita_sell_min  = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True,
                                         help_text="Orden de venta mas barata en Jita: lo que costaria comprarlo")
    jita_percentil = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True,
                                         help_text="Percentil 5% de venta. Se usa en vez del minimo pelado: "
                                                   "una sola orden troll de 1 ISK no debe decidir un rango")
    jita_ordenes   = models.IntegerField(null=True, blank=True, help_text="Numero de ordenes de venta detras del precio")
    jita_volumen   = models.BigIntegerField(null=True, blank=True, help_text="Unidades a la venta. Si es menor que lo regalado, el precio no aguanta")
    jita_fuente    = models.CharField(max_length=30, blank=True, default="", help_text="fuzzwork / esi")
    jita_consultado_en = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name        = "Precio de mercado (Koru)"
        verbose_name_plural = "Precios de mercado (Koru)"

    def __str__(self):
        return f"{self.type_id} — {self.average_price}"


class CharacterValueSnapshot(models.Model):
    """Foto diaria de patrimonio (assets) y balance líquido por personaje.
    Base de las señales de liquidación / caída de patrimonio (Financiero/Fuga)."""
    character_id      = models.IntegerField(db_index=True)   # eveonline_evecharacter.character_id (EVE)
    main_character_id = models.IntegerField(db_index=True)
    snapshot_date     = models.DateField(db_index=True)
    asset_value       = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    wallet_balance    = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    item_count        = models.BigIntegerField(default=0)

    class Meta:
        verbose_name        = "Snapshot de patrimonio"
        verbose_name_plural = "Snapshots de patrimonio"
        constraints = [
            models.UniqueConstraint(fields=["character_id", "snapshot_date"],
                                    name="unique_value_snapshot"),
        ]
        indexes = [
            models.Index(fields=["main_character_id", "snapshot_date"], name="koru_valsnap_main_date"),
        ]

    def __str__(self):
        return f"{self.character_id} | {self.snapshot_date} | {self.asset_value}"


class CharacterOwnershipSnapshot(models.Model):
    """Foto diaria de ownership — al comparar días detecta PJ borrados y cambios de main."""
    snapshot_date     = models.DateField(db_index=True)
    character_id      = models.IntegerField(db_index=True)   # EVE character_id
    character_name    = models.CharField(max_length=100, default="")
    main_character_id = models.IntegerField(default=0)
    corporation_id    = models.IntegerField(default=0)

    class Meta:
        verbose_name        = "Snapshot de ownership"
        verbose_name_plural = "Snapshots de ownership"
        constraints = [
            models.UniqueConstraint(fields=["snapshot_date", "character_id"],
                                    name="unique_ownership_snapshot"),
        ]

    def __str__(self):
        return f"{self.snapshot_date} | {self.character_id}"


class CharacterLifecycleEvent(models.Model):
    """Evento de ciclo de vida derivado del diff de ownership / estados."""
    character_id      = models.IntegerField(db_index=True)
    character_name    = models.CharField(max_length=100, default="")
    main_character_id = models.IntegerField(db_index=True, default=0)
    evento  = models.CharField(max_length=30)  # entro_corp/salio_corp/borrado_auth/cambio_main
    fecha   = models.DateTimeField(db_index=True)
    estado_anterior = models.CharField(max_length=50, blank=True, default="")
    estado_nuevo    = models.CharField(max_length=50, blank=True, default="")
    notas   = models.TextField(blank=True, default="")

    class Meta:
        verbose_name        = "Evento de ciclo de vida"
        verbose_name_plural = "Eventos de ciclo de vida"
        ordering = ["-fecha"]
        indexes = [
            models.Index(fields=["main_character_id", "fecha"], name="koru_lifecycle_main"),
        ]

    def __str__(self):
        return f"{self.fecha:%Y-%m-%d} | {self.character_name} | {self.evento}"


# ---------------------------------------------------------------------------
# Tickets — espejo de Baserow (koru_tickets, T1)
# ---------------------------------------------------------------------------

class TicketsConfig(models.Model):
    """Config del sync de tickets desde Baserow (token, url) — singleton."""
    tag             = models.CharField(max_length=50, default="default", unique=True)
    baserow_base_url = models.CharField(max_length=255, default="https://rekipiloto.sinzg.synology.me")
    baserow_token    = models.CharField(max_length=255, blank=True, default="", help_text="Token de Baserow (solo lectura)")

    # ★ Koru NO escribe en Baserow. Le pide a n8n que escriba.
    #
    # La decision de junio fue «un unico dueño por dato»: Baserow es la fuente
    # de verdad del ticket operativo y lo escribe n8n. Si Koru hiciera PATCH
    # directo serian dos sistemas escribiendo la misma fila —justo lo que se
    # decidio evitar— y ademas Discord no se enteraria: reclamarias un ticket en
    # la web y en el canal seguiria figurando sin reclamar.
    n8n_webhook_url    = models.CharField(
        max_length=300, blank=True, default="",
        help_text="Webhook de n8n que recibe las acciones desde la web (vacío = la web no escribe)")
    n8n_webhook_secret = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Se manda en la cabecera X-Koru-Token; el webhook lo comprueba")

    # ★ Los estados que admite cada tabla NO se escriben a mano aqui: los lee
    # `sync_tickets` de Baserow. Un select de Baserow solo acepta sus propias
    # opciones, asi que una lista escrita a mano se desincroniza el dia que
    # alguien añada un estado alli — y el fallo saldria al guardar, en la cara
    # del director, sin que nadie entienda por que.
    # Forma: {"503": ["Pendiente", "Resuelto", ...], ...}
    estados_por_tabla = models.JSONField(default=dict, blank=True)

    enabled          = models.BooleanField(default=True)
    updated_at       = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Configuración de Tickets"
        verbose_name_plural = "Configuración de Tickets"

    def __str__(self):
        return f"TicketsConfig[{self.tag}] — {'ON' if self.enabled else 'OFF'}"


class Ticket(models.Model):
    """Espejo unificado de un ticket de Baserow (cualquier tabla)."""

    TIPO_CHOICES = (
        ("reclutamiento", "Reclutamiento"),
        ("directores",    "A Directores"),
        ("asuntos",       "Asuntos Internos"),
        ("it",            "A IT"),
        ("soporte",       "A Soporte"),
    )

    tipo             = models.CharField(max_length=20, db_index=True, choices=TIPO_CHOICES)
    baserow_table_id = models.IntegerField(db_index=True)
    baserow_row_id   = models.IntegerField()

    numero           = models.CharField(max_length=30, blank=True, default="")   # "Nº"
    discord_ticket   = models.CharField(max_length=30, blank=True, default="")   # "Nº Ticket Discord"
    fecha            = models.DateField(null=True, blank=True)
    estado           = models.CharField(max_length=50, blank=True, default="")
    tipo_detalle     = models.CharField(max_length=100, blank=True, default="")  # el "Tipo" select de Baserow
    asunto           = models.TextField(blank=True, default="")

    main_character_name = models.CharField(max_length=100, blank=True, default="", db_index=True)
    main_character_id   = models.IntegerField(default=0, db_index=True)           # resuelto vía AA
    claim_name          = models.CharField(max_length=100, blank=True, default="")

    # ★ Quien lo cogio, resuelto al MAIN contra el Auth. El rol no se guarda
    # aqui a proposito: quien puede coger que ticket lo decide AA con sus
    # grupos, y duplicarlo en una tabla a mano solo garantiza que los dos
    # registros se desincronicen en cuanto alguien cambie de puesto.
    claim_main_id       = models.IntegerField(default=0, db_index=True)

    # ⚠ La fecha de cierre se saca a columna en vez de dejarla en `extra`
    # porque CADA TABLA la llama distinto —«Fecha cierre» en reclutamiento,
    # «Fecha resolución» en directores, el ultimo «Check …» en auditorias— y
    # agregar tiempos escarbando un JSON por fila no escala ni se puede indexar.
    fecha_cierre        = models.DateField(null=True, blank=True, db_index=True)

    alerta_peligro   = models.BooleanField(default=False)
    visible_piloto   = models.BooleanField(default=False)  # flag "Visible para piloto" (solo Directores)

    extra            = models.JSONField(default=dict, blank=True)  # campos específicos (checks auditoría, fase, etc.)
    synced_at        = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Ticket (espejo)"
        verbose_name_plural = "Tickets (espejo)"
        ordering = ["-fecha", "-baserow_row_id"]
        constraints = [
            models.UniqueConstraint(fields=["baserow_table_id", "baserow_row_id"],
                                    name="unique_ticket_baserow"),
        ]
        indexes = [
            models.Index(fields=["tipo", "estado"],          name="koru_ticket_tipo_estado"),
            models.Index(fields=["main_character_id", "tipo"], name="koru_ticket_main_tipo"),
        ]

    def __str__(self):
        return f"[{self.tipo}] {self.numero} | {self.main_character_name} | {self.estado}"


# ---------------------------------------------------------------------------
# Auditor — Directores/CEO (D1): salud de corp longitudinal
# ---------------------------------------------------------------------------

class CorpHealthSnapshot(models.Model):
    """Foto mensual agregada de la salud de la corp (una fila por periodo)."""
    period                = models.CharField(max_length=7, unique=True, db_index=True)  # YYYY-MM
    n_miembros            = models.IntegerField(default=0)   # mains activos en el periodo
    altas                 = models.IntegerField(default=0)
    bajas                 = models.IntegerField(default=0)
    neto                  = models.IntegerField(default=0)
    churn_pct             = models.DecimalField(max_digits=6, decimal_places=2, default=0)
    antiguedad_media_dias = models.IntegerField(default=0)
    n_verde               = models.IntegerField(default=0)
    n_amarillo            = models.IntegerField(default=0)
    n_naranja             = models.IntegerField(default=0)
    n_rojo                = models.IntegerField(default=0)
    cobertura_pct         = models.DecimalField(max_digits=5, decimal_places=2, default=0)
    participacion_media   = models.DecimalField(max_digits=8, decimal_places=2, default=0)
    incidentes            = models.IntegerField(default=0)   # awox/espias confirmados (fase Casos)
    indice_salud          = models.IntegerField(default=0)   # 0-100 compuesto
    detalle               = models.JSONField(default=dict, blank=True)
    computed_at           = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Salud de corp (snapshot)"
        verbose_name_plural = "Salud de corp (snapshots)"
        ordering = ["period"]

    def __str__(self):
        return f"{self.period} | {self.n_miembros} miembros | salud {self.indice_salud}"


class CohortRetention(models.Model):
    """Retencion por cohorte de entrada: de los que entraron en 'cohorte', cuantos siguen a +N meses."""
    cohorte      = models.CharField(max_length=7, db_index=True)  # mes de entrada YYYY-MM
    offset_meses = models.IntegerField()                          # 0,1,3,6,12
    base         = models.IntegerField(default=0)
    retenidos    = models.IntegerField(default=0)

    class Meta:
        verbose_name        = "Retencion por cohorte"
        verbose_name_plural = "Retencion por cohorte"
        ordering = ["cohorte", "offset_meses"]
        constraints = [
            models.UniqueConstraint(fields=["cohorte", "offset_meses"], name="uniq_cohort_offset"),
        ]

    def __str__(self):
        return f"{self.cohorte} +{self.offset_meses}m: {self.retenidos}/{self.base}"


class RecruitmentLink(models.Model):
    """Reclutador -> recluta, derivado del espejo de tickets de reclutamiento (D2)."""
    recluta_main_id = models.IntegerField(unique=True, db_index=True)
    recluta_name    = models.CharField(max_length=100, default="", blank=True)
    reclutador_name = models.CharField(max_length=100, default="", blank=True, db_index=True)
    fecha           = models.DateField(null=True, blank=True)
    ticket_numero   = models.CharField(max_length=50, blank=True, default="")

    class Meta:
        verbose_name        = "Enlace de reclutamiento"
        verbose_name_plural = "Enlaces de reclutamiento"
        ordering = ["-fecha"]

    def __str__(self):
        return f"{self.reclutador_name} -> {self.recluta_name}"


class SocialEdge(models.Model):
    """Arista de co-actividad entre dos mains (volaron en el mismo killmail) — D3."""
    main_a_id   = models.IntegerField(db_index=True)   # canónico: a < b
    main_b_id   = models.IntegerField(db_index=True)
    main_a_name = models.CharField(max_length=100, default="", blank=True)
    main_b_name = models.CharField(max_length=100, default="", blank=True)
    ventana     = models.CharField(max_length=20, default="90d", db_index=True)
    peso        = models.IntegerField(default=0)
    ultima_vez  = models.DateField(null=True, blank=True)

    class Meta:
        verbose_name        = "Arista social"
        verbose_name_plural = "Aristas sociales"
        ordering = ["-peso"]
        constraints = [
            models.UniqueConstraint(fields=["main_a_id", "main_b_id", "ventana"], name="uniq_social_edge"),
        ]
        indexes = [models.Index(fields=["ventana", "peso"], name="koru_edge_ventana_peso")]

    def __str__(self):
        return f"{self.main_a_name} <-> {self.main_b_name} ({self.peso})"


# ---------------------------------------------------------------------------
# Tax lunar — control de contratos (F1: ingesta)
#
# Diseño en `Auth Reki/koru-tax-contratos-diseno.md`. Puntos clave:
#   - La deteccion PROPONE, el director DISPONE. Nada se da por pagado solo.
#   - Al validar se CONGELA una foto: los contratos de EVE se borran (ya hay
#     81.530 en estado `deleted`), asi que un saldo calculado en vivo haria
#     reaparecer como morosos a quienes si pagaron.
#   - Libro de saldos por piloto y mineral, no un contrato = un mes.
# ---------------------------------------------------------------------------

class MoonTaxRecipient(models.Model):
    """
    Destinatarios validos de un contrato de tax lunar.

    CONFIGURABLE A PROPOSITO, no una constante en el codigo: en la BD conviven
    contratos `item_exchange` a precio 0 dirigidos a Goonswarm Federation
    (1354830081), que NO son el tax de Rekium. Si el comparador no filtrase por
    destinatario, daria por pagada la deuda a quien pago en otro sitio.
    """
    entity_id   = models.BigIntegerField(unique=True, help_text="ID de la corp o personaje que recibe los contratos")
    entity_name = models.CharField(max_length=100, blank=True, default="")
    is_active   = models.BooleanField(default=True, db_index=True)
    expected_location_id = models.BigIntegerField(
        null=True, blank=True,
        help_text="Ubicacion donde se espera la entrega. Si el contrato viene de otro sitio se marca para revisar. "
                  "Vacio = no se comprueba.")
    expected_location_name = models.CharField(max_length=150, blank=True, default="")
    notes       = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        verbose_name        = "Tax lunar — destinatario válido"
        verbose_name_plural = "Tax lunar — destinatarios válidos"
        ordering            = ["entity_name"]

    def __str__(self):
        estado = "activo" if self.is_active else "inactivo"
        return f"{self.entity_name or self.entity_id} ({estado})"


class MoonTaxContract(models.Model):
    """
    Foto de un contrato detectado, ya deduplicado.

    OJO con `corptools_corporatecontract`: cada contrato esta repetido una vez
    por corp que lo ve (la PK `id` es varchar = corporation_id + contract_id),
    y sus items tambien. Hay que deduplicar por `contract_id` o cada piloto
    parecera haber pagado el doble. Ademas `issuer_id` vale 0 en TODAS las
    filas: el emisor sale de `issuer_name_id`.
    """
    ESTADO_DETECTADO  = "detectado"
    ESTADO_REVISAR    = "revisar"
    ESTADO_DESCARTADO = "descartado"
    ESTADOS = [
        (ESTADO_DETECTADO,  "Detectado"),
        (ESTADO_REVISAR,    "Revisar"),
        (ESTADO_DESCARTADO, "Descartado"),
    ]

    contract_id     = models.BigIntegerField(unique=True, db_index=True)

    issuer_id       = models.BigIntegerField(db_index=True, help_text="De issuer_name_id; issuer_id viene a 0 siempre")
    issuer_name     = models.CharField(max_length=100, blank=True, default="")
    main_char_id    = models.BigIntegerField(null=True, blank=True, db_index=True, help_text="Main al que se imputa; el emisor puede ser un alt")
    main_name       = models.CharField(max_length=100, blank=True, default="")

    assignee_id     = models.BigIntegerField(db_index=True)
    # Quien lo acepto en el juego. A diferencia de `issuer_id` (que vale 0 en las
    # 263.729 filas), `acceptor_id` SI trae el id de EVE correcto: de 167.595
    # contratos `finished`, ninguno lo tiene vacio ni sin fecha.
    acceptor_id     = models.BigIntegerField(null=True, blank=True, db_index=True)
    acceptor_name   = models.CharField(max_length=100, blank=True, default="")
    price           = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    reward          = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    volume          = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    contract_type   = models.CharField(max_length=20, blank=True, default="")
    esi_status      = models.CharField(max_length=25, blank=True, default="", help_text="status de la ESI: outstanding / finished / deleted...")

    start_location_id   = models.BigIntegerField(null=True, blank=True)
    start_location_name = models.CharField(max_length=150, blank=True, default="")

    date_issued     = models.DateTimeField(null=True, blank=True, db_index=True)
    date_accepted   = models.DateTimeField(null=True, blank=True)
    date_completed  = models.DateTimeField(null=True, blank=True)

    estado          = models.CharField(max_length=20, choices=ESTADOS, default=ESTADO_DETECTADO, db_index=True)

    # Banderas de anomalia -> el sistema marca, el director resuelve
    tiene_bruto     = models.BooleanField(default=False, help_text="Trae mineral sin comprimir (no se acepta: transporte inviable)")
    ubicacion_rara  = models.BooleanField(default=False, help_text="Entregado fuera de la ubicacion esperada")
    cobra_isk       = models.BooleanField(default=False, help_text="price o reward distintos de cero")
    items_ajenos    = models.BooleanField(default=False, help_text="Trae cosas que no son mineral lunar")
    aviso           = models.CharField(max_length=250, blank=True, default="")

    detected_at     = models.DateTimeField(auto_now_add=True)
    updated_at      = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Tax lunar — contrato"
        verbose_name_plural = "Tax lunar — contratos"
        ordering            = ["-date_issued"]
        indexes = [
            models.Index(fields=["main_char_id", "date_issued"], name="koru_mtc_main_fecha"),
            models.Index(fields=["estado", "date_issued"],       name="koru_mtc_estado_fecha"),
        ]

    @property
    def tiene_anomalias(self):
        return any([self.tiene_bruto, self.ubicacion_rara, self.cobra_isk, self.items_ajenos])

    def __str__(self):
        return f"#{self.contract_id} · {self.main_name or self.issuer_name} · {self.esi_status}"


class MoonTaxContractItem(models.Model):
    """Un ítem del contrato. `quantity`, nunca `raw_quantity` (ese marca copia/original de BPO)."""
    contract     = models.ForeignKey(MoonTaxContract, on_delete=models.CASCADE, related_name="items")
    type_id      = models.BigIntegerField(db_index=True)
    type_name    = models.CharField(max_length=150, blank=True, default="")
    quantity     = models.BigIntegerField(default=0)
    group_id     = models.IntegerField(null=True, blank=True, db_index=True)
    is_compressed = models.BooleanField(default=False)
    base_type_id = models.BigIntegerField(null=True, blank=True, db_index=True,
                                          help_text="Mineral base al que corresponde (comprime 1:1)")
    base_name    = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        verbose_name        = "Tax lunar — ítem de contrato"
        verbose_name_plural = "Tax lunar — ítems de contrato"
        ordering            = ["-quantity"]
        constraints = [
            models.UniqueConstraint(fields=["contract", "type_id"], name="uniq_mtc_item"),
        ]

    def __str__(self):
        return f"{self.type_name} x{self.quantity:,}"


class MoonTaxLedger(models.Model):
    """
    Libro de saldos por piloto, período y mineral base.

    NO se empareja un contrato con un mes: se acumula lo que debe contra lo que
    ha entregado. Asi el sistema absorbe solo pagar dos meses juntos, partir el
    pago en varios contratos, pagar de mas o pagar en nombre de un alt.

    `validado` congela la fila: a partir de ahi es un asiento contable y deja de
    recalcularse aunque el contrato desaparezca de la ESI.
    """
    main_char_id  = models.BigIntegerField(db_index=True)
    main_name     = models.CharField(max_length=100, blank=True, default="")
    period        = models.CharField(max_length=7, db_index=True, help_text="YYYY-MM")

    base_type_id  = models.BigIntegerField(db_index=True)
    base_name     = models.CharField(max_length=150, blank=True, default="")
    group_id      = models.IntegerField(null=True, blank=True)

    unidades_minadas = models.BigIntegerField(default=0)
    tasa             = models.DecimalField(max_digits=5, decimal_places=2, default=0, help_text="% aplicado")
    debe             = models.BigIntegerField(default=0, help_text="Comprimidos adeudados (el mineral lunar comprime 1:1)")
    entregado        = models.BigIntegerField(default=0, help_text="Comprimidos detectados en contratos")

    validado      = models.BooleanField(default=False, db_index=True)
    validado_por  = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                      related_name="moon_tax_ledger_validado")
    validado_at   = models.DateTimeField(null=True, blank=True)
    saldo_cerrado = models.BigIntegerField(default=0, help_text="Lo que el director dejo pendiente al validar; es esto lo que arrastra")
    notes         = models.TextField(blank=True, default="", help_text="Por que se acepto o no una compensacion entre minerales")

    created_at    = models.DateTimeField(auto_now_add=True)
    updated_at    = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Tax lunar — saldo"
        verbose_name_plural = "Tax lunar — saldos"
        ordering            = ["-period", "main_name", "base_name"]
        constraints = [
            models.UniqueConstraint(fields=["main_char_id", "period", "base_type_id"], name="uniq_mtl_saldo"),
        ]
        indexes = [
            models.Index(fields=["period", "validado"], name="koru_mtl_periodo_val"),
        ]

    @property
    def pendiente(self):
        """Lo que falta por entregar. Si esta validado manda el saldo que fijo el director."""
        if self.validado:
            return self.saldo_cerrado
        return max(self.debe - self.entregado, 0)

    def __str__(self):
        return f"{self.main_name} · {self.period} · {self.base_name}: {self.entregado:,}/{self.debe:,}"


class MoonFuelSnapshot(models.Model):
    """
    Foto diaria del combustible de una estructura.

    El consumo NO se declara: se DERIVA de datos que corptools ya tiene.

        consumo (bloques/hora) = bloques en el hangar / horas hasta fuel_expires

    Verificado el 2026-08-04 contra las tres Athanor de Rekium: las tres dan
    5,01 bloques/hora de forma independiente. Y se autocorrige solo — si apagan
    un servicio, `fuel_expires` se mueve y el consumo recalculado baja.

    Se guarda una foto AL DIA porque el combustible es un dato del momento: sin
    histórico no se puede imputar coste a una fractura pasada.
    """
    structure_id    = models.BigIntegerField(db_index=True)
    structure_name  = models.CharField(max_length=150, blank=True, default="")
    corporation_id  = models.IntegerField(null=True, blank=True, db_index=True)
    fecha           = models.DateField(db_index=True)

    fuel_type_id    = models.IntegerField(null=True, blank=True)
    fuel_type_name  = models.CharField(max_length=100, blank=True, default="")
    bloques         = models.BigIntegerField(default=0)
    fuel_expires    = models.DateTimeField(null=True, blank=True)

    horas_restantes = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    consumo_hora    = models.DecimalField(max_digits=10, decimal_places=3, default=0,
                                          help_text="Bloques/hora derivados")
    precio_bloque   = models.DecimalField(max_digits=16, decimal_places=2, default=0)
    coste_hora      = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    coste_dia       = models.DecimalField(max_digits=20, decimal_places=2, default=0)

    servicios       = models.CharField(max_length=255, blank=True, default="",
                                       help_text="Servicios online; explican el consumo")
    state           = models.CharField(max_length=25, blank=True, default="")
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Luna — foto de combustible"
        verbose_name_plural = "Luna — fotos de combustible"
        ordering            = ["-fecha", "structure_name"]
        constraints = [
            models.UniqueConstraint(fields=["structure_id", "fecha"], name="uniq_moon_fuel_dia"),
        ]
        indexes = [
            models.Index(fields=["fecha", "structure_id"], name="koru_mfs_fecha_str"),
        ]

    @property
    def coste_mes(self):
        return self.coste_dia * 30

    def __str__(self):
        return f"{self.structure_name or self.structure_id} · {self.fecha} · {self.consumo_hora} bl/h"


class MoonAllianceFee(models.Model):
    """
    Lo que la alianza cobra a la corp por CADA fractura.

    Es un coste real que no sale de ninguna API: lo declara un director. Se
    imputa por fractura, no por mes.

    `structure_id` vacio = tarifa por DEFECTO para todas las lunas. Una fila con
    structure_id concreto la sobrescribe (las alianzas suelen cobrar segun el
    tipo de luna). `valid_from` permite subir la tarifa sin reescribir el pasado.
    """
    structure_id     = models.BigIntegerField(
        null=True, blank=True, db_index=True,
        help_text="Vacio = tarifa por defecto para todas las lunas")
    structure_name   = models.CharField(max_length=150, blank=True, default="")
    isk_por_fractura = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    valid_from       = models.DateField(
        help_text="Desde cuando aplica. Las fracturas anteriores usan la tarifa vigente entonces.")
    notes            = models.CharField(max_length=200, blank=True, default="")
    created_at       = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Luna — tarifa de alianza"
        verbose_name_plural = "Luna — tarifas de alianza"
        ordering            = ["-valid_from", "structure_name"]
        constraints = [
            models.UniqueConstraint(fields=["structure_id", "valid_from"],
                                    name="uniq_moon_fee_desde"),
        ]

    def __str__(self):
        quien = self.structure_name or self.structure_id or "todas las lunas"
        return f"{quien} · {self.isk_por_fractura} ISK/fractura desde {self.valid_from}"


# ---------------------------------------------------------------------------
# Regalos de la fiesta — R1: aportaciones, valoracion y rangos
#
# Diseno completo en `Auth Reki/koru-regalos-navidad-diseno.md`. Los tres
# principios que vienen del tax lunar y aqui valen igual:
#   - La deteccion propone, el director dispone: el sistema estima y marca,
#     nunca decide cuanto vale un regalo.
#   - Al validar se congela una foto. Los contratos de EVE se borran (81.530
#     en `deleted`), asi que nada se recalcula en vivo.
#   - Resolver siempre a main: quien contrata sera un alt la mitad de las veces.
#
# Y el cuarto, propio de este modulo: el SORTEO es independiente de la
# APORTACION. Por eso aqui no hay nada de sorteos; eso es R3.
# ---------------------------------------------------------------------------

class GiftCampaign(models.Model):
    """Una fiesta. Acota la ventana en la que un contrato o una donacion cuentan."""
    ESTADO_BORRADOR = "borrador"
    ESTADO_ABIERTA  = "abierta"
    ESTADO_CERRADA  = "cerrada"
    ESTADOS = [
        (ESTADO_BORRADOR, "Borrador"),
        (ESTADO_ABIERTA,  "Abierta"),
        (ESTADO_CERRADA,  "Cerrada"),
    ]

    # Que precio de Jita manda para los rangos. Por defecto el de venta: para un
    # regalo es lo mas honesto, porque es lo que se ahorra quien lo recibe.
    PRECIO_SELL = "jita_sell"
    PRECIO_BUY  = "jita_buy"
    PRECIO_MODOS = [
        (PRECIO_SELL, "Jita sell (lo que costaria comprarlo)"),
        (PRECIO_BUY,  "Jita buy (lo que te darian por el)"),
    ]

    nombre        = models.CharField(max_length=120, unique=True)
    estado        = models.CharField(max_length=20, choices=ESTADOS, default=ESTADO_BORRADOR, db_index=True)
    ventana_desde = models.DateTimeField(help_text="Las aportaciones anteriores a esta fecha no se detectan")
    ventana_hasta = models.DateTimeField(help_text="Ni las posteriores")
    fecha_evento  = models.DateField(null=True, blank=True, help_text="El dia de la fiesta")

    precio_modo        = models.CharField(max_length=20, choices=PRECIO_MODOS, default=PRECIO_SELL)
    usar_percentil     = models.BooleanField(default=True, help_text="Usar el percentil 5% en vez del minimo pelado")
    spread_max_pct     = models.DecimalField(max_digits=6, decimal_places=2, default=60.00,
                                             help_text="Spread buy/sell por encima del cual se marca para valorar a mano")
    desviacion_max_pct = models.DecimalField(max_digits=6, decimal_places=2, default=200.00,
                                             help_text="Desviacion frente a average_price por encima de la cual se marca")

    notes      = models.CharField(max_length=250, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Regalos — campaña"
        verbose_name_plural = "Regalos — campañas"
        ordering            = ["-ventana_desde"]

    def __str__(self):
        return f"{self.nombre} ({self.estado})"


class GiftRecipient(models.Model):
    """
    A donde hay que aportar para que cuente.

    CONFIGURABLE A PROPOSITO, igual que en el tax lunar: con el id en el codigo,
    el dia que cambie quien recoge esto se rompe en silencio.

    Ojo con el ISK: tiene que entrar en la cartera de la CORP. Si alguien dona a
    la cartera personal de un director, el corp audit de corptools no lo ve.
    """
    campaign    = models.ForeignKey(GiftCampaign, on_delete=models.CASCADE, related_name="recipients",
                                    null=True, blank=True,
                                    help_text="Vacio = vale para todas las campañas")
    entity_id   = models.BigIntegerField(db_index=True, help_text="ID de la corp o personaje que recibe")
    entity_name = models.CharField(max_length=100, blank=True, default="")
    is_active   = models.BooleanField(default=True, db_index=True)

    acepta_contratos = models.BooleanField(default=True)
    acepta_isk       = models.BooleanField(default=True)
    wallet_division  = models.IntegerField(null=True, blank=True,
                                           help_text="Division de la cartera de corp donde cuentan las donaciones. Vacio = cualquiera")

    expected_location_id   = models.BigIntegerField(null=True, blank=True,
                                                    help_text="Donde se espera el contrato. Vacio = no se comprueba")
    expected_location_name = models.CharField(max_length=150, blank=True, default="")
    notes       = models.CharField(max_length=200, blank=True, default="")

    class Meta:
        verbose_name        = "Regalos — destinatario válido"
        verbose_name_plural = "Regalos — destinatarios válidos"
        ordering            = ["entity_name"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "entity_id"], name="uniq_gift_recipient"),
        ]

    def __str__(self):
        estado = "activo" if self.is_active else "inactivo"
        return f"{self.entity_name or self.entity_id} ({estado})"


class GiftTier(models.Model):
    """
    Rango de aportacion. El umbral se mide sobre la SUMA de lo aportado por el
    main (alts incluidos, ya resueltos).

    `papeletas` solo se usa si el sorteo decide ponderar por rango; un sorteo
    plano da una por cabeza. Esa decision es de R3, aqui solo se guarda.
    """
    campaign     = models.ForeignKey(GiftCampaign, on_delete=models.CASCADE, related_name="tiers")
    nombre       = models.CharField(max_length=60)
    umbral_min   = models.DecimalField(max_digits=22, decimal_places=2, default=0,
                                       help_text="Valor minimo aportado (ISK) para entrar en este rango")
    papeletas    = models.PositiveIntegerField(default=1)
    orden        = models.PositiveIntegerField(default=0, help_text="De menor a mayor")
    color        = models.CharField(max_length=20, blank=True, default="", help_text="Clase o hex para la UI")

    class Meta:
        verbose_name        = "Regalos — rango"
        verbose_name_plural = "Regalos — rangos"
        ordering            = ["campaign", "orden"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "orden"],  name="uniq_gift_tier_orden"),
            models.UniqueConstraint(fields=["campaign", "nombre"], name="uniq_gift_tier_nombre"),
        ]

    def __str__(self):
        return f"{self.nombre} (desde {self.umbral_min})"


class GiftContribution(models.Model):
    """
    Lo que ha aportado una persona: un contrato de items o una donacion de ISK.

    Las trampas de `corptools_corporatecontract` son las mismas del tax lunar:
    cada contrato esta repetido una vez por corp que lo ve (deduplicar por
    `contract_id`), `issuer_id` vale 0 en TODAS las filas (el emisor sale de
    `issuer_name_id`) y `raw_quantity` negativo marca copia de blueprint.

    Para el ISK la cosa es mas limpia: en
    `corptools_corporationwalletjournalentry` el `first_party_id` SI viene
    relleno, y `entry_id` es la clave natural para no contar dos veces en una
    reingesta.
    """
    ORIGEN_CONTRATO = "contrato"
    ORIGEN_ISK      = "isk"
    ORIGENES = [
        (ORIGEN_CONTRATO, "Contrato de ítems"),
        (ORIGEN_ISK,      "Donación de ISK"),
    ]

    ESTADO_DETECTADA  = "detectada"
    ESTADO_VALIDADA   = "validada"
    ESTADO_REVISAR    = "revisar"
    ESTADO_DESCARTADA = "descartada"
    ESTADOS = [
        (ESTADO_DETECTADA,  "Detectada"),
        (ESTADO_VALIDADA,   "Validada"),
        (ESTADO_REVISAR,    "Revisar"),
        (ESTADO_DESCARTADA, "Descartada"),
    ]

    campaign     = models.ForeignKey(GiftCampaign, on_delete=models.CASCADE, related_name="contributions")
    origen       = models.CharField(max_length=15, choices=ORIGENES, db_index=True)

    # ★ Clave de deduplicacion: "c:<contract_id>" o "w:<entry_id>".
    # Se hace asi y NO con dos UniqueConstraint condicionales sobre contract_id /
    # entry_id porque MariaDB no soporta indices parciales: Django lo avisa en
    # `manage.py check` y NO crea la restriccion, asi que la unicidad se quedaria
    # en el aire justo donde mas duele (reingesta que cuenta dos veces el mismo
    # regalo). Con una sola clave de texto, la BD si la garantiza.
    fuente_key   = models.CharField(max_length=40, db_index=True,
                                    help_text='"c:<contract_id>" para contratos, "w:<entry_id>" para donaciones')

    donante_id   = models.BigIntegerField(db_index=True, help_text="Personaje que aporto (puede ser un alt)")
    donante_name = models.CharField(max_length=100, blank=True, default="")
    main_char_id = models.BigIntegerField(null=True, blank=True, db_index=True)
    main_name    = models.CharField(max_length=100, blank=True, default="")

    # --- Foto del contrato (origen = contrato) -------------------------------
    contract_id         = models.BigIntegerField(null=True, blank=True, db_index=True)
    assignee_id         = models.BigIntegerField(null=True, blank=True, db_index=True)
    acceptor_id         = models.BigIntegerField(null=True, blank=True)
    acceptor_name       = models.CharField(max_length=100, blank=True, default="")
    contract_type       = models.CharField(max_length=20, blank=True, default="")
    esi_status          = models.CharField(max_length=25, blank=True, default="")
    price               = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    reward              = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    volume              = models.DecimalField(max_digits=20, decimal_places=2, default=0)
    start_location_id   = models.BigIntegerField(null=True, blank=True)
    start_location_name = models.CharField(max_length=150, blank=True, default="")

    # --- Foto de la donacion (origen = isk) ----------------------------------
    entry_id        = models.BigIntegerField(null=True, blank=True, db_index=True,
                                             help_text="entry_id del journal: clave para no contar dos veces")
    wallet_division = models.IntegerField(null=True, blank=True)
    reason          = models.CharField(max_length=500, blank=True, default="",
                                       help_text="Lo que escribio el donante. Se enseña, no filtra: medio mundo lo deja vacio")

    fecha        = models.DateTimeField(null=True, blank=True, db_index=True, help_text="date_issued o date del journal")

    # --- Valoracion ----------------------------------------------------------
    # Se guardan los DOS numeros a proposito: el que dijo el mercado y el que
    # dijo una persona. Para los rangos manda el ajustado si existe, y la
    # pantalla enseña los dos para que se vea que hubo una decision humana.
    valor_estimado   = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    valor_ajustado   = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True)
    valor_fuente     = models.CharField(max_length=40, blank=True, default="",
                                        help_text="jita_sell / jita_buy / percentil / isk / manual")
    valor_consultado_en = models.DateTimeField(null=True, blank=True,
                                               help_text="Cuando se pregunto el precio. NO se recalcula: el precio justo es el del momento en que se aporto")

    estado       = models.CharField(max_length=20, choices=ESTADOS, default=ESTADO_DETECTADA, db_index=True)

    # --- Banderas: el sistema marca y explica, el director resuelve -----------
    requiere_valoracion = models.BooleanField(default=False, help_text="Algo no cuadra con el precio de mercado")
    ubicacion_rara      = models.BooleanField(default=False)
    cobra_isk           = models.BooleanField(default=False, help_text="price o reward distintos de cero")
    sin_main            = models.BooleanField(default=False, help_text="El donante no resuelve a ningun main")
    nave_fiteada        = models.BooleanField(
        default=False, help_text="Nave montada con módulos en el mismo contrato: valor conjunto casco + fiteo")
    titulo              = models.CharField(
        max_length=200, blank=True, default="",
        help_text="Lo que el donante escribió en la descripción del contrato")
    aviso               = models.CharField(max_length=250, blank=True, default="")

    # ★ Llego al PERSONAJE de alguien (el CEO), no a la corp. A esa persona le
    # llega de todo —ventas, pagos, traspasos—, asi que no cuenta para rangos,
    # bote ni premios hasta que un director la valida a mano.
    personal            = models.BooleanField(default=False, db_index=True,
                                              help_text="Recibido en un personaje, no en la corp: no cuenta hasta validarlo")

    validado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="gift_contributions_validadas")
    validado_en  = models.DateTimeField(null=True, blank=True)
    nota         = models.TextField(blank=True, default="", help_text="Por que se ajusto el valor o se valido asi")

    detected_at  = models.DateTimeField(auto_now_add=True)
    updated_at   = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Regalos — aportación"
        verbose_name_plural = "Regalos — aportaciones"
        ordering            = ["-fecha"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "fuente_key"], name="uniq_gift_fuente"),
        ]
        indexes = [
            models.Index(fields=["campaign", "main_char_id"], name="koru_gift_camp_main"),
            models.Index(fields=["campaign", "estado"],       name="koru_gift_camp_estado"),
        ]

    @property
    def valor_final(self):
        return self.valor_ajustado if self.valor_ajustado is not None else self.valor_estimado

    @property
    def tiene_anomalias(self):
        return any([self.requiere_valoracion, self.ubicacion_rara, self.cobra_isk, self.sin_main])

    @property
    def cuenta(self):
        """Si suma para rangos, bote y premios."""
        if self.estado == self.ESTADO_DESCARTADA:
            return False
        return (not self.personal) or self.estado == self.ESTADO_VALIDADA

    @classmethod
    def que_cuentan(cls, qs):
        """
        El mismo criterio que `cuenta`, para un queryset.

        ★ Usar SIEMPRE esto y no `.exclude(estado=DESCARTADA)` a pelo: lo
        personal sin validar es «lo que le llego al CEO», no «lo que se regalo».
        """
        from django.db.models import Q
        return (qs.exclude(estado=cls.ESTADO_DESCARTADA)
                  .filter(Q(personal=False) | Q(estado=cls.ESTADO_VALIDADA)))

    def __str__(self):
        quien = self.main_name or self.donante_name or self.donante_id
        return f"{quien} · {self.get_origen_display()} · {self.valor_final}"


class GiftContributionItem(models.Model):
    """
    Un item del regalo. `quantity`, nunca `raw_quantity`.

    ★ `es_bpc`: un BPC NO se vende en el mercado (solo por contrato) y ADEMAS
    comparte typeID con su BPO, asi que preguntar precio por typeID le pone a la
    copia el precio del original. Eso infló 610 B el patrimonio en koru-desktop.
    El chivato en los items de contrato es el `raw_quantity` NEGATIVO. Un BPC
    va SIEMPRE a valoracion manual, nunca hereda precio.
    """
    contribution = models.ForeignKey(GiftContribution, on_delete=models.CASCADE, related_name="items")
    type_id      = models.BigIntegerField(db_index=True)
    type_name    = models.CharField(max_length=150, blank=True, default="")
    quantity     = models.BigIntegerField(default=0)
    group_id     = models.IntegerField(null=True, blank=True, db_index=True)
    category_id  = models.IntegerField(null=True, blank=True, db_index=True, help_text="9 = Blueprints")
    es_bpc       = models.BooleanField(default=False, help_text="raw_quantity -2 = copia de blueprint")
    # 0.71: nave MONTADA (raw_quantity -1 en una nave). Se valora a Jita como
    # cualquier casco; lo que cambia es que el contrato puede traer su fiteo.
    ensamblada   = models.BooleanField(default=False, help_text="Nave montada (no empaquetada)")

    precio_unitario = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True)
    valor_linea     = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    precio_fuente   = models.CharField(max_length=40, blank=True, default="")

    requiere_valoracion = models.BooleanField(default=False)
    motivo              = models.CharField(max_length=150, blank=True, default="",
                                           help_text="sin_ordenes / volumen_corto / spread / desviacion / bpc / categoria")

    class Meta:
        verbose_name        = "Regalos — ítem aportado"
        verbose_name_plural = "Regalos — ítems aportados"
        ordering            = ["-valor_linea"]
        constraints = [
            models.UniqueConstraint(fields=["contribution", "type_id"], name="uniq_gift_item"),
        ]

    def __str__(self):
        return f"{self.type_name} x{self.quantity:,}"


# ---------------------------------------------------------------------------
# Regalos — R3: sorteos
#
# ★ EL PRINCIPIO QUE ORDENA TODO ESTO: el sorteo es INDEPENDIENTE de la
# aportacion. Un sorteo no es "la lista de quien aporto": es un conjunto de
# PARTICIPANTES y una bolsa de PREMIOS, y cada uno de los dos se llena por
# filtro o a mano, indistintamente.
#
# Por eso las ruletas especiales del CEO —nombres elegidos por el, regalos
# exclusivos que no salen de nadie— no necesitan nada aparte: son un sorteo con
# roster manual y premios de origen `exclusivo`. Si esto se hubiera modelado
# como "sorteo = los que aportaron", habria que romperlo a martillazos.
#
# Y el roster se CONGELA al cerrar: si se recalculara en vivo, alguien que
# aporte entre dos tiradas apareceria a mitad del sorteo.
# ---------------------------------------------------------------------------

class RaffleRosterFilter(models.Model):
    """
    Preset de filtros para construir un roster, reutilizable entre sorteos.

    `spec` guarda los criterios en JSON (valor minimo aportado, states, corps,
    PvP del periodo, tax al dia...). El constructor los aplica, ENSEÑA a quien
    saca, y solo al fijar se escriben las filas de RaffleEntrant.
    """
    nombre     = models.CharField(max_length=80, unique=True)
    spec       = models.JSONField(default=dict)
    notes      = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Regalos — filtro de roster"
        verbose_name_plural = "Regalos — filtros de roster"
        ordering            = ["nombre"]

    def __str__(self):
        return self.nombre


class Raffle(models.Model):
    """
    Un sorteo: participantes congelados x bolsa de premios congelada.

    ★ LIMPIEZA DEMOSTRABLE. Al cerrar se genera una semilla y se publica su
    HASH; al sortear se guarda la semilla en claro. Cualquiera puede recomputar
    el resultado desde semilla + roster + bolsa y comprobar que nadie toco nada.
    Eso vale mas que la animacion: un sorteo discutible es peor que no tenerlo.

    El ganador se decide SIEMPRE en el servidor. La ruleta solo anima un
    resultado ya decidido; si lo eligiera el navegador, cualquiera con la
    consola abierta podria discutirlo.
    """
    TIPO_COMUNITARIO = "comunitario"
    TIPO_ESPECIAL    = "especial"
    TIPOS = [
        (TIPO_COMUNITARIO, "Comunitario"),
        (TIPO_ESPECIAL,    "Especial del CEO"),
    ]

    ESTADO_BORRADOR = "borrador"
    ESTADO_CERRADO  = "cerrado"
    ESTADO_SORTEADO = "sorteado"
    ESTADO_ANULADO  = "anulado"
    ESTADOS = [
        (ESTADO_BORRADOR, "Borrador"),
        (ESTADO_CERRADO,  "Cerrado (semilla publicada)"),
        (ESTADO_SORTEADO, "Sorteado"),
        (ESTADO_ANULADO,  "Anulado"),
    ]

    campaign = models.ForeignKey(GiftCampaign, on_delete=models.CASCADE, related_name="raffles")
    nombre   = models.CharField(max_length=120)
    tipo     = models.CharField(max_length=20, choices=TIPOS, default=TIPO_COMUNITARIO, db_index=True)
    estado   = models.CharField(max_length=20, choices=ESTADOS, default=ESTADO_BORRADOR, db_index=True)
    orden    = models.PositiveIntegerField(default=0, help_text="Orden en el que se celebran")

    # Reglas, por sorteo
    ponderar_por_rango = models.BooleanField(
        default=True, help_text="Mas aportacion = mas papeletas. Desactivado: una por cabeza")
    excluir_propio_regalo = models.BooleanField(
        default=True, help_text="Que no te toque lo que tu aportaste (solo aplica a los comunitarios)")
    permitir_repetir_ganador = models.BooleanField(
        default=False, help_text="Si una persona puede llevarse mas de un premio del mismo sorteo")
    reparto_completo = models.BooleanField(
        default=True,
        help_text="Todos los nombres reciben regalo y ningún regalo se queda sin dueño. Hacen falta "
                  "al menos tantos regalos como nombres; si sobran, a algunos les tocan dos. "
                  "Con esto activo no se usan papeletas ni «repetir ganador»")
    # ★ (0.76) Quitados a mano. Sin esto, volver a pulsar «Fijar roster» los
    # metía otra vez. Sus regalos SÍ entran en la bolsa: la bolsa va por el
    # rango del donante, no por quién juega.
    excluidos = models.JSONField(
        default=list, blank=True,
        help_text="Quitados a mano del roster: [{id, nombre}]. «Fijar roster» ya no los vuelve a "
                  "meter; sus regalos sí entran en la bolsa")

    # Limpieza demostrable
    semilla      = models.CharField(max_length=64, blank=True, default="",
                                    help_text="En claro solo despues de sortear")
    semilla_hash = models.CharField(max_length=64, blank=True, default="",
                                    help_text="SHA-256 de la semilla, publicado AL CERRAR")
    cerrado_en   = models.DateTimeField(null=True, blank=True)
    sorteado_en  = models.DateTimeField(null=True, blank=True)

    anulado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="raffles_anulados")
    anulado_en  = models.DateTimeField(null=True, blank=True)
    motivo_anulacion = models.CharField(max_length=250, blank=True, default="")

    creado_por = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                   related_name="raffles_creados")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Regalos — sorteo"
        verbose_name_plural = "Regalos — sorteos"
        ordering            = ["campaign", "orden", "id"]
        constraints = [
            models.UniqueConstraint(fields=["campaign", "nombre"], name="uniq_raffle_nombre"),
        ]

    @property
    def editable(self):
        """Mientras esta en borrador se puede tocar el roster y la bolsa."""
        return self.estado == self.ESTADO_BORRADOR

    def __str__(self):
        return f"{self.nombre} ({self.get_estado_display()})"


class RaffleEntrant(models.Model):
    """
    Un participante, congelado.

    `origen` distingue quien entro por filtro de quien entro a mano por
    MERITOS: la transparencia de por que esta cada nombre es lo que evita que
    el sorteo huela mal, asi que la insignia en pantalla es parte del diseño y
    no un adorno. El motivo es OBLIGATORIO en los manuales.
    """
    ORIGEN_FILTRO = "filtro"
    ORIGEN_MANUAL = "manual"
    ORIGENES = [
        (ORIGEN_FILTRO, "Por filtro"),
        (ORIGEN_MANUAL, "A mano (méritos)"),
    ]

    raffle       = models.ForeignKey(Raffle, on_delete=models.CASCADE, related_name="entrants")
    main_char_id = models.BigIntegerField(db_index=True)
    main_name    = models.CharField(max_length=100, blank=True, default="")
    origen       = models.CharField(max_length=10, choices=ORIGENES, default=ORIGEN_FILTRO)
    motivo       = models.CharField(max_length=200, blank=True, default="",
                                    help_text="Obligatorio si entra a mano: por que esta aqui")
    papeletas    = models.PositiveIntegerField(default=1)
    rango_nombre = models.CharField(max_length=60, blank=True, default="",
                                    help_text="Rango congelado al fijar el roster")
    # Alguien de fuera: ni en la corp ni en el Auth, metido a dedo y resuelto
    # contra ESI. Lleva insignia propia en pantalla porque meter a un ajeno es
    # justo la decision que mas conviene que se vea.
    externo        = models.BooleanField(default=False, db_index=True,
                                         help_text="No existe en Alliance Auth: resuelto contra ESI")
    verificado_esi = models.DateTimeField(null=True, blank=True,
                                          help_text="Cuando se contrasto el nombre con ESI")
    valor_aportado = models.DecimalField(max_digits=22, decimal_places=2, default=0)
    anadido_por  = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True,
                                     related_name="raffle_entrants_anadidos")
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Regalos — participante"
        verbose_name_plural = "Regalos — participantes"
        ordering            = ["main_name"]
        constraints = [
            models.UniqueConstraint(fields=["raffle", "main_char_id"], name="uniq_raffle_entrant"),
        ]

    def __str__(self):
        return f"{self.main_name} x{self.papeletas}"


class RafflePrize(models.Model):
    """
    Un premio de la bolsa.

    Dos origenes que conviven en el mismo sorteo:
      - `aportacion`: sale de una GiftContribution. Arrastra donante y valor.
        Un regalo solo puede estar en UNA bolsa (de ahi el OneToOne), o se
        sortearia dos veces lo mismo y quedaria feo en directo.
      - `exclusivo`: NO viene de ningun miembro. Lo pone el CEO. No requiere
        contrato previo ni aportacion detectada: es la via de las especiales.
    """
    ORIGEN_APORTACION = "aportacion"
    ORIGEN_EXCLUSIVO  = "exclusivo"
    ORIGEN_LOTE       = "lote"
    ORIGENES = [
        (ORIGEN_APORTACION, "De una aportación"),
        (ORIGEN_EXCLUSIVO,  "Exclusivo (del CEO)"),
        (ORIGEN_LOTE,       "Lote equilibrado"),
    ]

    raffle       = models.ForeignKey(Raffle, on_delete=models.CASCADE, related_name="prizes")
    origen       = models.CharField(max_length=15, choices=ORIGENES, default=ORIGEN_APORTACION)
    contribution = models.OneToOneField(GiftContribution, on_delete=models.SET_NULL,
                                        null=True, blank=True, related_name="prize")
    descripcion  = models.CharField(max_length=200, blank=True, default="")
    valor        = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True,
                                       help_text="Opcional en los exclusivos: enseñarlo invita a comparar")
    donante_name = models.CharField(max_length=100, blank=True, default="")
    orden        = models.PositiveIntegerField(default=0, help_text="Orden en que se sortea")

    # ★ (0.79) LOTES EQUILIBRADOS. Un lote mezcla objetos de varios contratos:
    # `contenido` dice qué lleva (lo que Sata mete en el contrato de entrega),
    # `donantes` quién aportó algo dentro (a esos no les puede tocar) y
    # `aportaciones` qué contratos quedan ocupados en esta bolsa.
    contenido    = models.JSONField(default=list, blank=True,
                                    help_text="Lote: [{n, q, v, tid}] — lo que hay que meter en el contrato")
    donantes     = models.JSONField(default=list, blank=True,
                                    help_text="Lote: mains que aportaron algo dentro; no les puede tocar")
    aportaciones = models.ManyToManyField(GiftContribution, blank=True, related_name="lotes",
                                          help_text="Lote: contratos cuyos objetos van aquí")

    # ★ EL FONDO. El ISK que aporta la gente NO es un premio: es un bote con el
    # que el CEO compra naves, y con el que el armador nivela los lotes. Este
    # campo dice CUANTO de este premio salio de ese bote.
    #
    # Es decimal y no un booleano a proposito: un lote lleva objetos MAS ISK de
    # mortero, asi que la parte pagada con el fondo es parcial. Con un si/no
    # habria que mentir en un sentido o en el otro.
    #
    # ⚠ Y es lo que evita CONTAR DOS VECES: comprar con el fondo es un TRASPASO,
    # no valor nuevo. Ese ISK ya se conto cuando entro como aportacion, asi que
    # no vuelve a sumar al total de la fiesta.
    isk_del_fondo = models.DecimalField(
        max_digits=22, decimal_places=2, default=0,
        help_text="Cuanto de este premio salio del fondo (ISK aportado). 0 = lo puso alguien de su bolsillo")

    # Para enseñar el render de EVE en la ruleta. Se intenta adivinar del texto
    # al crear el premio, y si no sale se puede poner a mano desde el admin.
    type_id = models.BigIntegerField(
        null=True, blank=True,
        help_text="type_id de EVE para la imagen del premio. Vacio = se enseña un icono generico")

    class Meta:
        verbose_name        = "Regalos — premio"
        verbose_name_plural = "Regalos — premios"
        ordering            = ["raffle", "orden", "id"]

    @property
    def etiqueta(self):
        if self.descripcion:
            return self.descripcion
        if self.contribution_id:
            return str(self.contribution)
        return f"Premio #{self.pk}"

    def __str__(self):
        return self.etiqueta


class RaffleDraw(models.Model):
    """
    El resultado de una tirada. Reproducible desde la semilla.

    `hash_usado` guarda el SHA-256 de "<semilla>:<premio_id>:<intento>" que
    decidio esta tirada: con eso, mas el roster y la bolsa congelados,
    cualquiera reproduce el sorteo entero sin fiarse de nosotros ni de Python.
    """
    raffle  = models.ForeignKey(Raffle, on_delete=models.CASCADE, related_name="draws")
    prize   = models.OneToOneField(RafflePrize, on_delete=models.CASCADE, related_name="draw")
    entrant = models.ForeignKey(RaffleEntrant, on_delete=models.CASCADE, related_name="draws")
    orden   = models.PositiveIntegerField(default=0)
    hash_usado = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Regalos — resultado de sorteo"
        verbose_name_plural = "Regalos — resultados de sorteo"
        ordering            = ["raffle", "orden"]

    def __str__(self):
        return f"{self.entrant.main_name} ← {self.prize.etiqueta}"


class GiftDelivery(models.Model):
    """
    La ENTREGA de un premio: lo que pasa despues de que la ruleta pare (R5).

    Va aparte de `RaffleDraw` a proposito. La tirada es un hecho sellado —
    semilla, hash, orden— y no se toca nunca mas; la entrega es lo contrario:
    cambia de estado, se corrige, se reabre. Mezclarlas acabaria con alguien
    editando una fila que presume de ser reproducible.

    LA MAQUINA DE ESTADOS

        asignado ──> detectado ──> aceptado ──> cerrado
            └──────────> a_mano ───────────────┘

    Los dos pasos del medio NO los teclea nadie: salen de los contratos que ya
    sincroniza corptools. `a_mano` es la via de escape para lo que no pasa por
    un contrato (ISK transferido, algo dado en una fleet, un trade directo), y
    por eso pide motivo.

    ★ EL TITULO DEL CONTRATO ES LA CLAVE. Emparejar por contenido es imposible:
    un premio puede ser un lote de cosas sueltas, o ISK, o una nave con fitting.
    Lo que si es fiable es pedirle al director que ponga `Yoiul #<id>` en el
    titulo del contrato. Si lo pone, el emparejamiento es exacto; si no, se
    propone por descarte y lo confirma un humano. Nunca se cierra solo a ciegas.
    """
    ESTADO_ASIGNADO  = "asignado"
    ESTADO_DETECTADO = "detectado"
    ESTADO_ACEPTADO  = "aceptado"
    ESTADO_CERRADO   = "cerrado"
    ESTADO_A_MANO    = "a_mano"
    ESTADOS = [
        (ESTADO_ASIGNADO,  "Pendiente de enviar"),
        (ESTADO_DETECTADO, "Contrato puesto"),
        (ESTADO_ACEPTADO,  "Contrato aceptado"),
        (ESTADO_CERRADO,   "Cerrado"),
        (ESTADO_A_MANO,    "Entregado a mano"),
    ]

    draw = models.OneToOneField(RaffleDraw, on_delete=models.CASCADE, related_name="delivery")
    estado = models.CharField(max_length=12, choices=ESTADOS, default=ESTADO_ASIGNADO, db_index=True)

    # El contrato que lleva el premio, cuando lo hay
    contract_id   = models.BigIntegerField(null=True, blank=True, db_index=True)
    contract_para = models.BigIntegerField(
        null=True, blank=True,
        help_text="A que personaje se puso el contrato: puede ser un alt del ganador")
    # ⚠ Se guarda COMO SE EMPAREJO, no solo que se emparejo: cuando dentro de un
    # año alguien pregunte por que este premio consta entregado, la respuesta no
    # puede ser "lo dijo el programa".
    emparejado_por = models.CharField(
        max_length=16, blank=True, default="",
        help_text="titulo | descarte | manual")

    detectado_en = models.DateTimeField(null=True, blank=True)
    aceptado_en  = models.DateTimeField(null=True, blank=True)
    cerrado_en   = models.DateTimeField(null=True, blank=True)

    nota = models.TextField(blank=True, default="")
    por_usuario = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Regalos — entrega"
        verbose_name_plural = "Regalos — entregas"
        ordering            = ["draw"]

    def __str__(self):
        return f"{self.draw} [{self.get_estado_display()}]"

    @property
    def titulo_sugerido(self):
        """Lo que el director debe escribir en el titulo del contrato."""
        return f"Yoiul #{self.draw_id}"

    @property
    def entregado(self):
        return self.estado in (self.ESTADO_ACEPTADO, self.ESTADO_CERRADO, self.ESTADO_A_MANO)


# ---------------------------------------------------------------------------
# Reclutamiento dentro del Auth
# ---------------------------------------------------------------------------
#
# ★ POR QUE EXISTE ESTO. Hasta ahora la solicitud vivia en una tabla de Baserow
# y se cruzaba con el Auth POR EL NOMBRE del personaje. Ese cruce es la fuente
# de la mitad de los fallos: en 12 de los ultimos 36 tickets el campo «Main»
# llego vacio, y con el vacio W4 reventaba antes de crear la auditoria, asi que
# el reclutador pulsaba «aprobar» y no pasaba nada.
#
# Aqui el solicitante ES un usuario del Auth. No hay nombre que casar: hay un
# `user_id`. El problema no se arregla, deja de poder existir.
#
# ⚠ Y el requisito de registrarse antes de solicitar es DELIBERADO, no una
# limitacion tecnica: quien solo quiere preguntar tiene el canal de bienvenida
# de Discord, abierto. El formulario es para quien ya ha decidido entrar.


class RecruitApplication(models.Model):
    """Una solicitud de ingreso, con su cadena de aprobaciones."""

    # Los estados son los MISMOS que venian usandose en Baserow. No se
    # aprovecha la migracion para renombrarlos: el historico de 573 solicitudes
    # se compara con esto, y un cambio de etiquetas lo parte en dos.
    NUEVO        = "nuevo"
    EN_CURSO     = "en_curso"
    PASA_CORP    = "pasa_corp"
    PASA_ACADEMIA = "pasa_academia"
    RECHAZADO    = "rechazado"
    SE_MARCHO    = "se_marcho"
    OTRA_CORP    = "otra_corp"
    ARCHIVADO    = "archivado"

    ESTADOS = (
        (NUEVO,         "Nuevo"),
        (EN_CURSO,      "En curso"),
        (PASA_CORP,     "Pasa a Corp"),
        (PASA_ACADEMIA, "Pasa a Academia"),
        (RECHAZADO,     "Rechazado"),
        (SE_MARCHO,     "Se marchó"),
        (OTRA_CORP,     "Fue a otra corp"),
        (ARCHIVADO,     "Archivado"),
    )

    # ★ Los que cierran la solicitud. Se declara aqui y no se deduce en cada
    # pantalla: ayer descubrimos que «cerrado» se calculaba distinto en tres
    # sitios y ninguno coincidia.
    CERRADOS = (PASA_CORP, PASA_ACADEMIA, RECHAZADO, SE_MARCHO, OTRA_CORP, ARCHIVADO)

    # ⚠ SET_NULL y NO cascade. Con cascade, borrar el usuario del Auth se
    # llevaba por delante su solicitud entera — justo cuando mas falta hace, que
    # es cuando alguien se marcha o se le echa y hay que explicar que paso.
    # El «quien» no depende de esta relacion: vive en las dos columnas de abajo.
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="solicitudes_rekium")

    # ★ Copia del personaje principal EN EL MOMENTO DE SOLICITAR, en texto
    # plano. Si se borra el personaje del Auth, o el usuario cambia de main, la
    # ficha sigue diciendo de quien era. Una relacion aqui se quedaria en nada.
    main_character_id   = models.BigIntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)

    estado = models.CharField(max_length=20, choices=ESTADOS, default=NUEVO, db_index=True)

    respuestas = models.JSONField(default=dict, blank=True,
                                  help_text="Lo que contestó el solicitante, tal cual")

    # ★ RETRATO DEL PILOTO AL SOLICITAR: SP, corps, antiguedad, kills. Se guarda
    # aunque todo eso este en corptools, porque corptools refleja el AHORA y
    # dentro de un año nadie podra responder «¿que vimos cuando le aceptamos?».
    # Esa pregunta es justo la que se hace cuando algo sale mal.
    instantanea    = models.JSONField(default=dict, blank=True)
    instantanea_en = models.DateTimeField(null=True, blank=True)

    # Salida del Discord detectada por el AA (0.62). Si está puesto, la
    # solicitud la cerró el AA y se reabre sola si vuelve antes de archivarse.
    salio_discord_en      = models.DateTimeField(null=True, blank=True)
    estado_antes_de_salir = models.CharField(max_length=20, blank=True, default="")

    # --- La cadena de aprobaciones -----------------------------------------
    # ⚠ Cada paso guarda QUIEN y CUANDO en su propia columna. La tentacion es
    # un solo campo «fase» que se va pisando, y es justo lo que dejo 282 de 353
    # tickets de Directores sin rastro de quien los cerro ni cuando.
    ok_reclutadores_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ok_reclutadores_en  = models.DateTimeField(null=True, blank=True)

    ok_asuntos_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ok_asuntos_en  = models.DateTimeField(null=True, blank=True)

    ok_directores_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    ok_directores_en  = models.DateTimeField(null=True, blank=True)

    # Quien la lleva. Puede cambiar; lo que no cambia es quien aprobó cada paso.
    claim_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    claim_en  = models.DateTimeField(null=True, blank=True)

    motivo_cierre = models.TextField(blank=True, default="",
                                     help_text="Por qué acabó así. Obligatorio al rechazar")
    cerrada_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    fecha_cierre = models.DateTimeField(null=True, blank=True, db_index=True)

    # ⚠ El canal nace AL ENVIAR, no al aprobar: la entrevista es el primer
    # filtro, asi que el reclutador necesita poder hablar con la persona antes
    # de decidir. Pero se crea EN SEGUNDO PLANO, no durante el envio: si Discord
    # tarda o falla, la solicitud ya esta guardada y nadie pierde el formulario
    # que acaba de rellenar. Vacio = todavia no se ha creado, o fallo y hay que
    # reintentarlo; eso se ve en la pantalla del reclutador.
    discord_channel_id = models.CharField(max_length=30, blank=True, default="")
    discord_error      = models.CharField(max_length=250, blank=True, default="")

    # ★ LA ENTREVISTA, CON SU HORA. No es una aprobacion ni un permiso: es el
    # momento en que alguien HABLO con la persona. Sirve para medir cuanto se
    # tarda desde que entra una solicitud hasta que alguien la atiende, que es
    # el numero que de verdad dice si reclutamiento va bien.
    #
    # ⚠ Lo que NO prueba: si se pulsa esto y el OK seguido, la hora solo dice
    # que alguien pulso dos botones. Marcarla al terminar la charla y no al
    # aprobar es un habito, no algo que el codigo pueda garantizar.
    entrevista_en  = models.DateTimeField(null=True, blank=True)
    entrevista_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    entrevista_nota = models.TextField(
        blank=True, default="",
        help_text="Lo que salió de la entrevista. Se guarda como nota del staff")

    # ⚠ LA INVITACION NO ES UNA APROBACION, ES UNA TAREA. No dice «me parece
    # bien», dice «ya esta hecho». Se guarda aparte de los OK a proposito: si
    # se mezclaran, el expediente no distinguiria quien DECIDIO de quien HIZO.
    invitacion_en  = models.DateTimeField(null=True, blank=True)
    invitacion_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    # ★ LA CONVERSACION, GUARDADA ANTES DE BORRAR EL CANAL. El expediente
    # justifica su existencia por conservar QUE SE HABLO; una solicitud cerrada
    # sin la entrevista dentro es media solicitud. Y el canal de Discord es
    # desechable solo si esto existe antes.
    #
    # Mismo formato que el bot viejo —«[24/10/2026, 12:47:31] Fulano: …»— para
    # que el visor de conversaciones de Koru lo pinte sin tocar nada.
    transcripcion = models.TextField(blank=True, default="")
    transcrita_en = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Reclutamiento — solicitud"
        verbose_name_plural = "Reclutamiento — solicitudes"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["estado", "-created_at"], name="koru_sol_estado_fecha"),
        ]

    def __str__(self):
        return f"{self.main_character_name} [{self.get_estado_display()}]"

    @property
    def abierta(self):
        return self.estado not in self.CERRADOS

    @property
    def fase(self):
        """En qué punto de la cadena está, para pintarlo sin repetir ifs."""
        if not self.abierta:
            return "cerrada"
        if self.invitacion_en:
            return "esperando_entrada"
        if self.ok_directores_en:
            return "invitacion"
        if self.ok_asuntos_en:
            return "directores"
        if self.ok_reclutadores_en:
            return "asuntos"
        if not self.entrevista_en:
            return "entrevista"
        return "reclutadores"


class RecruitNote(models.Model):
    """Una nota del staff en la solicitud. Las notas no se borran ni se editan."""

    # ⚠ Sin edicion a proposito. Esto es el expediente de una persona: si una
    # nota se puede reescribir despues, deja de servir para explicar por que se
    # decidio lo que se decidio.
    # ★ QUIEN PUEDE LEERLA. Sin esto, una nota de Asuntos Internos del tipo
    # «tiene un alt en una corp con la que tuvimos un problema, lo estamos
    # mirando» la leeria el reclutador de turno — que puede ser alguien que
    # entro hace dos meses, o que conoce al solicitante. Una investigacion que
    # el investigado puede acabar sabiendo deja de ser una investigacion.
    #
    # ⚠ Las reservadas NO se enseñan NI SE INSINUAN a quien no puede leerlas:
    # «hay algo que no puedo ver» ya es informacion, y quien escribe no deberia
    # tener que calcular si el hueco delata algo.
    TODOS     = "staff"
    RESERVADA = "reservada"
    VISIBILIDAD = (
        (TODOS,     "Todo el staff de reclutamiento"),
        (RESERVADA, "Solo Asuntos Internos y Dirección"),
    )

    solicitud = models.ForeignKey(RecruitApplication, on_delete=models.CASCADE,
                                  related_name="notas")
    visibilidad = models.CharField(max_length=10, choices=VISIBILIDAD, default=TODOS,
                                   db_index=True)
    autor = models.ForeignKey(User, null=True, blank=True,
                              on_delete=models.SET_NULL, related_name="+")
    autor_nombre = models.CharField(max_length=100, blank=True, default="",
                                    help_text="Main de quien escribió, congelado")
    texto = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Reclutamiento — nota"
        verbose_name_plural = "Reclutamiento — notas"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.autor_nombre}: {self.texto[:40]}"


class AuditCheck(models.Model):
    """
    Un punto de la auditoría de Asuntos Internos, editable desde el admin.

    ★ POR QUE EDITABLE. La lista de hoy —Auth, Personajes, Zkill, SP, Omega,
    ISK, Assets— sale de la tabla 1702 de Baserow. Mañana os cuelan a alguien
    por un hueco que nadie habia mirado y hay que añadir un punto. Eso no
    deberia necesitar un despliegue.
    """

    # Lo que el sistema puede responder solo. La clave de aqui es la que
    # `auditoria.calcular()` sabe resolver; `MANUAL` es «lo mira una persona».
    MANUAL     = ""
    AUTH       = "auth"
    PERSONAJES = "personajes"
    SP         = "sp"
    ISK        = "isk"
    ASSETS     = "assets"
    CONTACTOS  = "contactos"
    ACTIVIDAD  = "actividad"
    FUENTES = (
        (MANUAL,     "Lo mira una persona"),
        (AUTH,       "Automático — registro en Auth y tokens"),
        (PERSONAJES, "Automático — sus personajes y en qué corp está cada uno"),
        (SP,         "Automático — skill points"),
        (ISK,        "Automático — saldo de cartera"),
        (ASSETS,     "Automático — número de assets"),
        (CONTACTOS,  "Automático — contactos del personaje"),
        (ACTIVIDAD,  "Automático — último login y total de logins"),
    )

    # ⚠ La clave NO se cambia una vez hay auditorias hechas con ella: es lo que
    # las enlaza. Si hace falta otro punto, se crea nuevo y se desactiva el
    # viejo — asi las fichas antiguas siguen teniendo sentido.
    clave = models.SlugField(max_length=40, unique=True,
                             help_text="Identificador interno. No lo cambies si ya hay auditorías hechas")
    etiqueta = models.CharField(max_length=200, help_text="Lo que lee el auditor")
    ayuda    = models.CharField(max_length=250, blank=True, default="",
                                help_text="Qué hay que mirar exactamente. Opcional")
    fuente   = models.CharField(max_length=20, choices=FUENTES, blank=True, default=MANUAL,
                                help_text="Si el sistema puede responderlo, sale ya resuelto")

    # Una plantilla de URL con {nombre} y {id} del personaje. Para zkillboard y
    # cualquier otra herramienta de fuera: el auditor pincha en vez de buscar.
    enlace = models.CharField(
        max_length=300, blank=True, default="",
        help_text="Enlace externo, con {nombre} o {id}. Ej: https://zkillboard.com/character/{id}/")

    # ★ Obligatorio significa que BLOQUEA el OK de Asuntos Internos. No es
    # desconfianza: quien lleva veinte auditorias da por hecho que miro algo
    # que no miro, y el sistema es el unico que se acuerda.
    obligatorio = models.BooleanField(
        default=True, help_text="Si está marcado, no se puede dar el OK dejándolo pendiente")
    orden  = models.IntegerField(default=0, help_text="De menor a mayor")
    activo = models.BooleanField(
        default=True,
        help_text="Desactívalo en vez de borrarlo: las auditorías antiguas lo siguen necesitando")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Reclutamiento — punto de auditoría"
        verbose_name_plural = "Reclutamiento — puntos de auditoría"
        ordering = ["orden", "id"]

    def __str__(self):
        return f"{self.orden}. {self.etiqueta}" + ("" if self.activo else " (inactivo)")


class RecruitCheck(models.Model):
    """
    Cómo quedó un punto de auditoría en una solicitud concreta.

    ⚠ TRES ESTADOS, NO UNA CASILLA. Con un sí/no, el auditor que tiene una
    sospecha blanda marca que sí, porque tampoco es un «no» — y esa sospecha se
    pierde justo antes de que Dirección decida. «Duda» existe para que quede
    escrita.
    """

    PENDIENTE = "pendiente"
    OK        = "ok"
    DUDA      = "duda"
    PROBLEMA  = "problema"
    NO_APLICA = "na"
    ESTADOS = (
        (PENDIENTE, "Sin mirar"),
        (OK,        "Correcto"),
        (DUDA,      "Duda"),
        (PROBLEMA,  "Problema"),
        (NO_APLICA, "No aplica"),
    )
    # Lo que NO deja dar el OK si el punto es obligatorio.
    SIN_RESOLVER = (PENDIENTE,)

    solicitud = models.ForeignKey(RecruitApplication, on_delete=models.CASCADE,
                                  related_name="checks")
    # Se guarda la clave y la etiqueta DE ENTONCES, no una FK: si mañana se
    # reescribe el punto, la auditoria de hace seis meses tiene que seguir
    # diciendo lo que decia cuando se hizo.
    clave    = models.SlugField(max_length=40, db_index=True)
    etiqueta = models.CharField(max_length=200, blank=True, default="")

    estado = models.CharField(max_length=10, choices=ESTADOS, default=PENDIENTE, db_index=True)
    nota   = models.TextField(blank=True, default="",
                              help_text="Por qué. Se lee como las notas reservadas")

    # ★ EL DATO QUE SE VIO, CONGELADO. corptools se actualiza solo: dentro de
    # seis meses el saldo y los SP seran otros, y la auditoria tiene que poder
    # explicar que se miro ENTONCES, no lo que hay hoy.
    valor = models.TextField(blank=True, default="")

    por        = models.ForeignKey(User, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    por_nombre = models.CharField(max_length=100, blank=True, default="",
                                  help_text="Main de quien lo marcó, congelado")
    en = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name        = "Reclutamiento — check de una solicitud"
        verbose_name_plural = "Reclutamiento — checks de solicitudes"
        unique_together = [("solicitud", "clave")]
        ordering = ["id"]

    def __str__(self):
        return f"{self.solicitud_id} · {self.clave} = {self.estado}"


class RecruitQuestion(models.Model):
    """Una pregunta del formulario de solicitud, editable desde el admin."""

    TEXTO  = "texto"
    LARGA  = "larga"
    OPCION = "opcion"
    TIPOS = (
        (TEXTO,  "Una línea"),
        (LARGA,  "Varias líneas"),
        (OPCION, "Elegir de una lista"),
    )

    # ⚠ La clave NO se cambia una vez hay respuestas guardadas con ella: es lo
    # que las enlaza. Si hace falta otra pregunta, se crea nueva y se desactiva
    # la vieja — asi las fichas antiguas siguen teniendo sentido.
    clave = models.SlugField(max_length=40, unique=True,
                             help_text="Identificador interno. No lo cambies si ya hay respuestas")
    etiqueta = models.CharField(max_length=200, help_text="La pregunta tal como la lee el piloto")
    ayuda    = models.CharField(max_length=250, blank=True, default="",
                                help_text="Texto pequeño debajo. Opcional")
    tipo     = models.CharField(max_length=10, choices=TIPOS, default=TEXTO)
    opciones = models.JSONField(default=list, blank=True,
                                help_text='Solo para "Elegir de una lista". Ej: ["Sí", "No"]')
    obligatoria = models.BooleanField(default=True)
    orden    = models.IntegerField(default=0, help_text="De menor a mayor")

    # ★ Desactivar en vez de borrar. Borrar una pregunta no borra las respuestas
    # que ya se dieron, pero si deja la ficha sin saber a que contestaban.
    activa   = models.BooleanField(default=True,
                                   help_text="Desactívala en vez de borrarla: las fichas antiguas la siguen necesitando")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Reclutamiento — pregunta"
        verbose_name_plural = "Reclutamiento — preguntas del formulario"
        ordering = ["orden", "id"]

    def __str__(self):
        return f"{self.orden}. {self.etiqueta}" + ("" if self.activa else " (inactiva)")


class RecruitConfig(models.Model):
    """Dónde y con qué permisos nacen los canales de reclutamiento."""

    # ⚠ Nada de esto va en el código. Una categoría o un rol de Discord cambian
    # sin avisar, y cada cambio no puede ser un despliegue.
    tag = models.CharField(max_length=20, default="default", unique=True)

    activo = models.BooleanField(
        default=False,
        help_text="Mientras esté apagado, la solicitud se guarda pero no se crea canal")

    categoria_id = models.CharField(
        max_length=30, blank=True, default="",
        help_text="Id de la categoría de Discord donde van los canales de reclutamiento")
    prefijo_canal = models.CharField(
        max_length=30, default="reclutamiento-",
        help_text="Delante del nombre del piloto")

    # ★ Lista de ids de rol que PUEDEN ver el canal. Se guarda como lista para
    # no tener que tocar el modelo cada vez que aparezca un rol nuevo.
    roles_ver = models.JSONField(
        default=list, blank=True,
        help_text='Ids de los roles que ven el canal. Ej: ["954100891844231238"]')

    avisar_en = models.CharField(
        max_length=30, blank=True, default="",
        help_text="Canal donde avisar de que hay solicitud nueva. Opcional")

    # ⚠ SIN MENCION NO HAY AVISO. Un canal privado recien creado aparece en la
    # lista de Discord y ya esta: ni al piloto ni a los reclutadores les salta
    # nada. Mencionar al rol en el primer mensaje es lo que convierte el canal
    # en algo que alguien abre.
    rol_avisar = models.CharField(
        max_length=30, blank=True, default="",
        help_text="Rol al que mencionar cuando entra una solicitud. Vacío = no mencionar a nadie")

    # ★ A QUIEN LE TOCA DESPUES. Dar un OK y que nadie se entere de que ahora
    # le toca a otro es como no darlo: la solicitud se queda parada esperando a
    # alguien que no sabe que la espera.
    rol_asuntos = models.CharField(
        max_length=30, blank=True, default="",
        help_text="A quién avisar cuando reclutadores dan su OK")
    rol_directores = models.CharField(
        max_length=30, blank=True, default="",
        help_text="A quién avisar cuando Asuntos Internos da su OK")
    rol_invitacion = models.CharField(
        max_length=30, blank=True, default="",
        help_text="A quién avisar cuando Dirección da su OK (los que mandan la invitación)")

    # ⚠ UN CANAL POR PASO, Y NO ES COMODIDAD. Avisar en el canal de
    # reclutadores de que Asuntos Internos tiene algo que revisar es contarles
    # que hay una revision en curso — justo lo que se protege con las notas
    # reservadas. Cada aviso va donde solo lo ve quien debe.
    canal_asuntos = models.CharField(
        max_length=30, blank=True, default="",
        help_text="Dónde avisar de que le toca a Asuntos Internos. Vacío = no avisar")
    canal_directores = models.CharField(
        max_length=30, blank=True, default="",
        help_text="Dónde avisar de que le toca a Dirección. Vacío = no avisar")
    canal_invitacion = models.CharField(
        max_length=30, blank=True, default="",
        help_text="Dónde avisar de que falta mandar la invitación. Vacío = no avisar")

    # ⚠ CUAL ES LA ACADEMIA. Sin esto no se puede distinguir «Pasa a Corp» de
    # «Pasa a Academia» al detectar la entrada, y adivinarlo por el nombre
    # seria inventarse el resultado de una solicitud.
    corp_academia_id = models.CharField(
        max_length=20, blank=True, default="",
        help_text="Id de la corp Academia. Si el piloto entra ahí, la solicitud "
                  "se cierra como «Pasa a Academia» en vez de «Pasa a Corp»")

    # ★ Detectar la entrada y cerrar solo. El dato lo pone el juego, no una
    # casilla que alguien se puede olvidar de marcar.
    cerrar_al_entrar = models.BooleanField(
        default=True,
        help_text="Cerrar la solicitud sola cuando el piloto entre en una corp rastreada")

    exigir_entrevista = models.BooleanField(
        default=True,
        help_text="No dejar dar el OK de reclutadores sin haber marcado la entrevista")

    # --- Quién aprueba cada paso -------------------------------------------
    #
    # ★ CONFIGURABLE, Y CON VARIOS GRUPOS POR PASO. En n8n esto era una sola
    # comprobación para todos los botones: cualquiera de los cinco roles podía
    # pulsar cualquier paso. La cadena existía como secuencia, no como reparto
    # de autoridad, y entonces el registro de «quién aprobó» dice quién pulsó,
    # no quién tenía potestad.
    #
    # Se usan GRUPOS DE AA, no roles de Discord: aquí manda el Auth y los roles
    # de Discord salen de él. Un sitio donde decidirlo, no dos.
    #
    # ⚠ Una lista VACÍA no significa «todos»: significa sin configurar, y
    # entonces solo un superusuario puede dar ese paso. Que un paso sin definir
    # lo pueda dar cualquiera es la clase de descuido que no se nota hasta que
    # alguien aprueba algo que no le tocaba.
    grupos_reclutadores = models.ManyToManyField(
        "auth.Group", blank=True, related_name="+",
        verbose_name="Paso 1 · Reclutadores",
        help_text="Grupos que pueden dar el OK de reclutadores")
    grupos_asuntos = models.ManyToManyField(
        "auth.Group", blank=True, related_name="+",
        verbose_name="Paso 2 · Asuntos Internos",
        help_text="Grupos que pueden dar el OK de Asuntos Internos")
    grupos_directores = models.ManyToManyField(
        "auth.Group", blank=True, related_name="+",
        verbose_name="Paso 3 · Directores",
        help_text="Grupos que pueden dar el OK de Dirección")
    grupos_invitacion = models.ManyToManyField(
        "auth.Group", blank=True, related_name="+",
        verbose_name="Paso 4 · Marcar la invitación enviada",
        help_text="Grupos que mandan la invitación in-game y la marcan")
    grupos_rechazo = models.ManyToManyField(
        "auth.Group", blank=True, related_name="+",
        verbose_name="Rechazar o cerrar",
        help_text="Grupos que pueden rechazar una solicitud o cerrarla")

    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Reclutamiento — configuración"
        verbose_name_plural = "Reclutamiento — configuración"

    def __str__(self):
        return "Reclutamiento" + ("" if self.activo else " (apagado)")


# ---------------------------------------------------------------------------
# Tickets del AA (0.55): Directores, IT y Soporte. Ver `tickets.py`.
# ---------------------------------------------------------------------------

TICKET_TIPOS = (
    ("directores", "A Directores"),
    ("it",         "A IT"),
    ("soporte",    "A Soporte"),
    ("asuntos",    "Asuntos Internos"),
    ("alts",       "Alts a la corp"),
)


class TicketTipoConfig(models.Model):
    """
    Cómo se comporta cada tipo de ticket. Lo que en n8n eran workflows
    distintos, aquí es una fila: un motor, tres configuraciones.

    ⚠ NACE APAGADO. Cada tipo se enciende cuando se apague su workflow en n8n;
    si los dos estuvieran vivos a la vez, un piloto podría abrir el mismo
    problema por dos sitios y el staff atendería uno sin saber del otro.
    """
    tipo   = models.CharField(max_length=20, choices=TICKET_TIPOS, unique=True)
    activo = models.BooleanField(default=False,
                                 help_text="Apagado: el formulario no acepta tickets de este tipo")
    orden  = models.PositiveSmallIntegerField(default=0, help_text="Orden en la pantalla de elegir")
    titulo = models.CharField(max_length=60)
    descripcion = models.CharField(max_length=250, blank=True, default="",
                                   help_text="Una línea para que el piloto sepa si es aquí")
    solo_miembros = models.BooleanField(
        default=False,
        help_text="Solo quien tiene acceso a Mi Dashboard (miembros y Academy) puede abrirlo")
    categorias = models.JSONField(
        default=list, blank=True,
        help_text='Opciones del desplegable «Tipo». Ej: ["Consulta", "Queja"]. Vacío = sin desplegable')
    max_abiertos = models.PositiveSmallIntegerField(
        default=2, help_text="Tickets abiertos a la vez por persona en este tipo. Frena el spam")

    categoria_id  = models.CharField(max_length=30, blank=True, default="",
                                     help_text="Categoría de Discord donde nacen los canales")
    prefijo_canal = models.CharField(max_length=30, default="ticket-")
    roles_ver     = models.JSONField(default=list, blank=True,
                                     help_text='Roles de Discord que ven el canal. Ej: ["954100891844231238"]')
    rol_avisar    = models.CharField(max_length=30, blank=True, default="",
                                     help_text="Rol al que mencionar al abrir. Vacío = nadie")
    avisar_en     = models.CharField(max_length=30, blank=True, default="",
                                     help_text="Canal donde avisar de cada ticket nuevo. Opcional")
    invitar_piloto = models.BooleanField(default=True,
                                         help_text="Meter al piloto en el canal de su ticket")
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Tickets — configuración por tipo"
        verbose_name_plural = "Tickets — configuración por tipo"
        ordering = ["orden", "tipo"]

    def __str__(self):
        return self.titulo + ("" if self.activo else " (apagado)")


class KoruTicket(models.Model):
    """Un ticket abierto desde el AA. El espejo de Baserow (`Ticket`) es el archivo."""

    ABIERTO   = "abierto"
    EN_CURSO  = "en_curso"
    ESPERANDO = "esperando"
    RESUELTO  = "resuelto"
    CERRADO   = "cerrado"
    ESTADOS = (
        (ABIERTO,   "Abierto"),
        (EN_CURSO,  "En curso"),
        (ESPERANDO, "Esperando al piloto"),
        (RESUELTO,  "Resuelto"),
        (CERRADO,   "Cerrado sin más"),
    )
    CERRADOS = (RESUELTO, CERRADO)

    tipo = models.CharField(max_length=20, choices=TICKET_TIPOS, db_index=True)

    # ⚠ SET_NULL: borrar el usuario no se lleva el ticket. Quién era vive en
    # las columnas de texto de abajo, congeladas al abrir.
    user = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                             related_name="koru_tickets")
    main_character_id   = models.BigIntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    discord_uid = models.CharField(max_length=30, blank=True, default="")

    # ★ En una AUDITORÍA el piloto es el auditado (`user`), no quien la abre.
    # Quién la abrió va aquí, y de qué ticket viene, si viene de uno: es lo que
    # en n8n hacía D2 y se perdía en cuanto el canal se borraba.
    abierto_por = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="+")
    relacionado = models.ForeignKey("self", null=True, blank=True, on_delete=models.SET_NULL,
                                    related_name="derivados")

    categoria   = models.CharField(max_length=60, blank=True, default="")
    asunto      = models.CharField(max_length=200)
    descripcion = models.TextField(blank=True, default="")

    estado = models.CharField(max_length=20, choices=ESTADOS, default=ABIERTO, db_index=True)

    claim_por = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    claim_en  = models.DateTimeField(null=True, blank=True)
    cerrado_por  = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    fecha_cierre = models.DateTimeField(null=True, blank=True, db_index=True)
    resolucion   = models.TextField(blank=True, default="", help_text="Qué se hizo. Obligatorio al cerrar")

    discord_channel_id = models.CharField(max_length=30, blank=True, default="")
    discord_error      = models.CharField(max_length=250, blank=True, default="")
    transcripcion = models.TextField(blank=True, default="")
    transcrita_en = models.DateTimeField(null=True, blank=True)
    # Sala con implicados (0.57): canal APARTE donde el staff habla con los
    # pilotos que invite. El canal del ticket sigue siendo solo del staff.
    sala_channel_id    = models.CharField(max_length=30, blank=True, default="")
    sala_transcripcion = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        verbose_name        = "Tickets — ticket del AA"
        verbose_name_plural = "Tickets — tickets del AA"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["tipo", "estado"], name="koru_kt_tipo_estado")]

    def __str__(self):
        return f"{self.numero} {self.main_character_name}: {self.asunto[:40]}"

    @property
    def numero(self):
        from .tickets import numero
        return numero(self)

    @property
    def abierto(self):
        return self.estado not in self.CERRADOS


class KoruTicketNote(models.Model):
    """Nota del staff. No se edita ni se borra, y el piloto no la ve."""
    ticket = models.ForeignKey(KoruTicket, on_delete=models.CASCADE, related_name="notas")
    autor = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    autor_nombre = models.CharField(max_length=100, blank=True, default="")
    texto = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Tickets — nota"
        verbose_name_plural = "Tickets — notas"
        ordering = ["created_at"]

    def __str__(self):
        return f"{self.autor_nombre}: {self.texto[:40]}"


class TicketAlt(models.Model):
    """
    Un alt que el piloto pide meter en la corp, dentro de un ticket «alts».

    ★ Cada alt se decide por separado: es normal aprobar dos y dejar uno.
    ★ DENTRO no lo marca nadie: lo ve el AA preguntando a ESI dónde está el
    personaje. Por eso el ticket se puede cerrar solo.
    """
    PENDIENTE, APROBADO, RECHAZADO, DENTRO = "pendiente", "aprobado", "rechazado", "dentro"
    ESTADOS = (
        (PENDIENTE, "Pendiente"),
        (APROBADO,  "Aprobado — falta que entre"),
        (RECHAZADO, "Rechazado"),
        (DENTRO,    "Ya en la corp"),
    )

    ticket = models.ForeignKey(KoruTicket, on_delete=models.CASCADE, related_name="alts")
    character_id  = models.BigIntegerField()
    nombre        = models.CharField(max_length=100)
    corp_al_pedir = models.CharField(max_length=100, blank=True, default="")
    estado = models.CharField(max_length=12, choices=ESTADOS, default=PENDIENTE, db_index=True)
    motivo = models.TextField(blank=True, default="")
    por        = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    por_nombre = models.CharField(max_length=100, blank=True, default="")
    en         = models.DateTimeField(null=True, blank=True)
    dentro_en  = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name        = "Tickets — alt pedido"
        verbose_name_plural = "Tickets — alts pedidos"
        ordering = ["nombre"]
        constraints = [
            models.UniqueConstraint(fields=["ticket", "character_id"], name="uniq_ticket_alt"),
        ]

    def __str__(self):
        return f"{self.ticket_id} · {self.nombre} · {self.estado}"


class KoruTicketInvitado(models.Model):
    """
    Un piloto al que el staff ha metido en la sala de un ticket de Directores
    o de Asuntos Internos.

    ★ Estar invitado NO da nada en el Auth: no es el dueño del ticket, así que
    no le sale en «Mis tickets» y la ficha le da 403. Solo ve la sala de
    Discord mientras siga invitado.
    Retirar no borra la fila: queda quién entró, quién le metió y cuándo salió.
    """
    ticket = models.ForeignKey(KoruTicket, on_delete=models.CASCADE, related_name="invitados")
    user   = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    main_character_id = models.BigIntegerField(null=True, blank=True)
    nombre      = models.CharField(max_length=100, blank=True, default="")
    discord_uid = models.CharField(max_length=30)
    invitado_por        = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    invitado_por_nombre = models.CharField(max_length=100, blank=True, default="")
    invitado_en         = models.DateTimeField(auto_now_add=True)
    retirado_en         = models.DateTimeField(null=True, blank=True)
    retirado_por_nombre = models.CharField(max_length=100, blank=True, default="")

    class Meta:
        verbose_name        = "Tickets — piloto invitado"
        verbose_name_plural = "Tickets — pilotos invitados"
        ordering = ["invitado_en"]

    def __str__(self):
        return f"{self.ticket_id} · {self.nombre}"

    @property
    def activo(self):
        return self.retirado_en is None


def _almacen_adjuntos():
    """
    Dónde se guardan los adjuntos de los tickets: `KORU_ADJUNTOS_DIR` en
    local.py, o `koru_adjuntos/` junto al proyecto.

    ⚠ NO es MEDIA: no lo sirve nginx. Se descarga por una vista que mira los
    permisos del ticket, porque son capturas de conversaciones privadas.
    """
    import os

    from django.conf import settings
    from django.core.files.storage import FileSystemStorage

    ruta = getattr(settings, "KORU_ADJUNTOS_DIR", "") or os.path.join(
        str(getattr(settings, "BASE_DIR", "") or os.getcwd()), "koru_adjuntos")
    return FileSystemStorage(location=ruta)


class KoruTicketAdjunto(models.Model):
    """
    Un fichero subido al canal (o a la sala) de un ticket, descargado al AA
    ANTES de borrar el canal: el enlace de Discord caduca y con el canal se va.

    `orden` es la posición del adjunto en la transcripción de su `origen`: así
    se casa cada «[ADJUNTO: image.png]» con SU fichero aunque todos se llamen
    image.png, que es lo que pasa con cada captura pegada.
    """
    ORIGENES = (("canal", "Canal del ticket"), ("sala", "Sala con implicados"))
    IMAGENES = (".png", ".jpg", ".jpeg", ".gif", ".webp")

    ticket  = models.ForeignKey(KoruTicket, on_delete=models.CASCADE, related_name="adjuntos")
    origen  = models.CharField(max_length=10, choices=ORIGENES, default="canal")
    orden   = models.PositiveIntegerField(default=0)
    nombre  = models.CharField(max_length=200, blank=True, default="")
    autor   = models.CharField(max_length=100, blank=True, default="")
    fichero = models.FileField(storage=_almacen_adjuntos, max_length=300, blank=True)
    tam     = models.PositiveIntegerField(default=0)
    error   = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name        = "Tickets — adjunto"
        verbose_name_plural = "Tickets — adjuntos"
        ordering = ["origen", "orden"]

    def __str__(self):
        return f"{self.ticket_id} · {self.origen} · {self.nombre}"

    @property
    def es_imagen(self):
        return (self.nombre or "").lower().endswith(self.IMAGENES)


class TicketCheck(models.Model):
    """
    Un punto de la checklist en una auditoría de Asuntos Internos.

    Mismos puntos (`AuditCheck`) y mismos estados que la auditoría dentro del
    reclutamiento: una auditoría es la misma tarea venga de donde venga.
    """
    ticket   = models.ForeignKey(KoruTicket, on_delete=models.CASCADE, related_name="checks")
    clave    = models.SlugField(max_length=40, db_index=True)
    etiqueta = models.CharField(max_length=200, blank=True, default="")
    estado   = models.CharField(max_length=10, choices=RecruitCheck.ESTADOS,
                                default=RecruitCheck.PENDIENTE, db_index=True)
    nota     = models.TextField(blank=True, default="")
    # El valor que se VIO al marcar, congelado: corptools cambia solo.
    valor    = models.TextField(blank=True, default="")
    por        = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    por_nombre = models.CharField(max_length=100, blank=True, default="")
    en         = models.DateTimeField(null=True, blank=True)

    class Meta:
        verbose_name        = "Tickets — punto de auditoría"
        verbose_name_plural = "Tickets — puntos de auditoría"
        constraints = [
            models.UniqueConstraint(fields=["ticket", "clave"], name="uniq_ticket_check"),
        ]

    def __str__(self):
        return f"{self.ticket_id} · {self.clave} · {self.estado}"



# ---------------------------------------------------------------------------
# Rastro de personajes (0.61)
# ---------------------------------------------------------------------------

class KoruVinculo(models.Model):
    """
    «Este personaje es (o fue) de este main». Una fila por pareja.

    ★ POR QUÉ EXISTE. Alliance Auth borra la relación personaje→usuario cuando
    alguien quita un alt o se borra la cuenta, y con ella el único dato que
    une a un alt con la persona. Si mañana ese alt aparece en una corp
    hostil, nadie podría decir de quién era. Esta tabla no se borra nunca.

    ⚠ `user_id` es un entero y NO una ForeignKey a propósito: con FK, al
    borrar la cuenta se quedaría vacío justo cuando más falta hace.
    """
    character_id        = models.BigIntegerField(db_index=True)
    character_name      = models.CharField(max_length=100, db_index=True)
    main_character_id   = models.BigIntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    user_id             = models.IntegerField(null=True, blank=True, db_index=True)
    corp_name           = models.CharField(max_length=100, blank=True, default="")
    activo        = models.BooleanField(default=True, db_index=True)
    primero_visto = models.DateTimeField(auto_now_add=True)
    ultimo_visto  = models.DateTimeField(null=True, blank=True)
    quitado_en    = models.DateTimeField(null=True, blank=True)
    motivo        = models.CharField(max_length=20, blank=True, default="")

    class Meta:
        verbose_name        = "Rastro — vínculo personaje/main"
        verbose_name_plural = "Rastro — vínculos personaje/main"
        constraints = [
            models.UniqueConstraint(fields=["character_id", "main_character_id"], name="uniq_koru_vinculo"),
        ]

    def __str__(self):
        return f"{self.character_name} → {self.main_character_name}{'' if self.activo else ' (ya no)'}"


class KoruVinculoEvento(models.Model):
    """Cada alta y cada baja de un vínculo, con el motivo. Tampoco se borra."""
    ALTA, BAJA = "alta", "baja"
    character_id        = models.BigIntegerField(db_index=True)
    character_name      = models.CharField(max_length=100)
    main_character_id   = models.BigIntegerField(db_index=True)
    main_character_name = models.CharField(max_length=100)
    user_id             = models.IntegerField(null=True, blank=True, db_index=True)
    evento = models.CharField(max_length=5, choices=((ALTA, "Alta"), (BAJA, "Baja")))
    motivo = models.CharField(max_length=20, blank=True, default="")
    en     = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        verbose_name        = "Rastro — evento"
        verbose_name_plural = "Rastro — eventos"
        ordering = ["-en"]

    def __str__(self):
        return f"{self.en:%Y-%m-%d} {self.evento} {self.character_name} ({self.main_character_name})"


# ---------------------------------------------------------------------------
# PAPs de la alianza (fleets.gnf.lt) — ver koru_stats/paps.py para el porqué
# de cada decisión: ahí está medido por qué el JSON manda sobre el CSV y por
# qué las actividades se calculan restando en vez de sumando.
# ---------------------------------------------------------------------------

class PapFleetType(models.Model):
    """Catálogo de tipos de flota. Qué cuenta para el filtro lo dice ESTA tabla.

    ★ El importador APRENDE: una flota desconocida entra SIN CLASIFICAR y espera
    a que alguien decida. Nunca da por hecho que no cuenta, porque eso rebajaría
    el cumplimiento de alguien en silencio.
    """

    ESTRATEGICA = "estrategica"
    ACTIVIDAD = "actividad"
    SIN = "sin"
    CATEGORIAS = [
        (ESTRATEGICA, "Estratégica — cuenta para el filtro"),
        (ACTIVIDAD, "Actividad — no obligatoria"),
        (SIN, "Sin clasificar"),
    ]

    nombre = models.CharField(max_length=80, unique=True)
    categoria = models.CharField(max_length=12, choices=CATEGORIAS, default=SIN)
    es_corp = models.BooleanField(
        default=False, help_text="Cuenta aparte como asistencia a flotas de la corp.")
    declarada_por_alianza = models.BooleanField(
        default=False,
        help_text="La categoría la dio la propia fuente (isStrategic del JSON o el "
                  "sufijo :strategic del CSV). Lo que diga la alianza pisa lo puesto a mano.")

    class Meta:
        verbose_name = "PAPs · tipo de flota"
        verbose_name_plural = "PAPs · tipos de flota"
        ordering = ["categoria", "nombre"]

    def __str__(self):
        return f"{self.nombre} ({self.get_categoria_display()})"


class PapPeriod(models.Model):
    """Un mes importado. El régimen decide cuántas estratégicas se piden."""

    PAZ = "paz"
    GUERRA = "guerra"
    REGIMENES = [(PAZ, "Paz"), (GUERRA, "Guerra")]
    EXIGIDAS = {PAZ: 5, GUERRA: 10}

    anio = models.PositiveSmallIntegerField()
    mes = models.PositiveSmallIntegerField()
    origen = models.CharField(
        max_length=8, default="csv",
        help_text="json = API de la web (completo). csv = exportación (se deja gente fuera).")
    regimen = models.CharField(max_length=8, choices=REGIMENES, default=PAZ)
    requeridas = models.PositiveSmallIntegerField(
        default=5,
        help_text="Estratégicas de ALIANZA exigidas ese mes. Se pone sola al cambiar el "
                  "régimen, pero se puede tocar si un mes concreto fue distinto.")
    requeridas_corp = models.PositiveSmallIntegerField(
        default=5,
        help_text="PAPs de flotas de CORP exigidas ese mes. No la toca el régimen: la paz "
                  "y la guerra las declara la alianza, y lo que Rekium pide a los suyos es "
                  "decisión de Rekium. Se cambia a mano cuando un mes lo pida.")
    fichero = models.CharField(max_length=160, blank=True)
    fichero_hash = models.CharField(max_length=64, blank=True, db_index=True)
    importado_en = models.DateTimeField(auto_now=True)
    importado_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    filas = models.PositiveIntegerField(default=0)
    sin_casar = models.PositiveIntegerField(default=0)
    avisos = models.TextField(blank=True)

    class Meta:
        verbose_name = "PAPs · mes"
        verbose_name_plural = "PAPs · meses"
        unique_together = [("anio", "mes")]
        ordering = ["-anio", "-mes"]

    def __str__(self):
        return self.periodo

    @property
    def periodo(self):
        return f"{self.anio:04d}-{self.mes:02d}"

    def aplicar_regimen(self):
        self.requeridas = self.EXIGIDAS.get(self.regimen, 5)


class PapMonthly(models.Model):
    """Lo de una persona en un mes.

    ⚠ `actividades` NO es la suma de las flotas de paz: una misma PAP puede
    llevar dos tags y se contaría dos veces. Es Total − estratégicas.
    """

    periodo = models.ForeignKey(PapPeriod, on_delete=models.CASCADE, related_name="lineas")
    account_name = models.CharField(max_length=100, db_index=True)
    main_character_id = models.PositiveIntegerField(default=0, db_index=True)
    main_character_name = models.CharField(max_length=100, blank=True)
    total = models.PositiveIntegerField(default=0)
    estrategicas = models.PositiveIntegerField(default=0)
    estrategicas_declaradas = models.IntegerField(
        null=True, blank=True,
        help_text="La cifra que dio la fuente. Si está puesta, manda: reclasificar "
                  "una flota a mano no mejora un dato que viene de la alianza.")
    actividades = models.PositiveIntegerField(default=0)
    corp = models.PositiveIntegerField(default=0)
    fc = models.PositiveIntegerField(
        default=0, help_text="PAPs sacando flota. Va aparte porque no suma al total: "
                             "quien saca una flota también participa en ella.")
    logi = models.PositiveIntegerField(
        default=0, help_text="PAPs anclando logi. En Rekium casi no se usa: 4 en tres años.")
    sin_clasificar = models.PositiveIntegerField(
        default=0, help_text="PAPs en flotas que nadie ha clasificado todavía.")
    cuadra = models.BooleanField(
        default=True,
        help_text="La suma del desglose coincide con el total. Si está en falso, "
                  "el fichero traía algo que no supimos leer.")

    class Meta:
        verbose_name = "PAPs · línea mensual"
        verbose_name_plural = "PAPs · líneas mensuales"
        unique_together = [("periodo", "account_name")]
        ordering = ["-estrategicas", "-total"]
        indexes = [models.Index(fields=["main_character_id", "periodo"],
                                name="koru_pap_main_periodo")]

    def __str__(self):
        return f"{self.account_name} {self.periodo.periodo}: {self.estrategicas}/{self.total}"

    @property
    def cumple(self):
        return self.estrategicas >= self.periodo.requeridas

    @property
    def dudoso(self):
        """No llega, pero tiene PAPs sin clasificar que podrían cambiarlo.

        Se distingue de un «no cumple» limpio a propósito: acusar a alguien de
        no llegar cuando la duda es NUESTRA sería injusto.
        """
        return (not self.cumple
                and self.sin_clasificar > 0
                and self.estrategicas + self.sin_clasificar >= self.periodo.requeridas)

    @property
    def faltan(self):
        return max(self.periodo.requeridas - self.estrategicas, 0)

    @property
    def cumple_corp(self):
        """★ Se mide APARTE, no suma al filtro de la alianza.

        La alianza pide estratégicas y las flotas de corp no lo son. Pero el
        74% de las PAPs de la gente que no llega al listón son de corp: sin
        esta segunda medida, la pantalla parece una lista de vagos y es
        justo al revés para dos de cada tres.
        """
        return self.corp >= self.periodo.requeridas_corp

    @property
    def faltan_corp(self):
        return max(self.periodo.requeridas_corp - self.corp, 0)


class PapMonthlyDetalle(models.Model):
    """El desglose de una línea, en tres dimensiones.

    ⚠ `flota` es la que hace falta de verdad: sin ella, clasificar una flota
    obligaría a reimportar todos los ficheros. `rol` solo lo trae el JSON y
    `nave` solo el CSV — ninguna fuente da las dos.
    """

    FLOTA = "flota"
    NAVE = "nave"
    ROL = "rol"
    FC = "fc"
    LOGI = "logi"
    DIMENSIONES = [(FLOTA, "Flota"), (NAVE, "Grupo de nave"), (ROL, "Rol de flota"),
                   (FC, "Flota sacada"), (LOGI, "Logi anclada")]

    fila = models.ForeignKey(PapMonthly, on_delete=models.CASCADE, related_name="detalles")
    dimension = models.CharField(max_length=6, choices=DIMENSIONES)
    nombre = models.CharField(max_length=80)
    paps = models.PositiveIntegerField(default=0)

    class Meta:
        verbose_name = "PAPs · desglose"
        verbose_name_plural = "PAPs · desglose"
        ordering = ["dimension", "-paps", "nombre"]
        indexes = [models.Index(fields=["fila", "dimension"],
                                name="koru_pap_fila_dim")]

    def __str__(self):
        return f"{self.nombre}: {self.paps}"


class PapAccountAlias(models.Model):
    """Atar a mano un nombre del fichero con un personaje del Auth.

    Hace falta para los que se cambiaron el nombre y para los que no están en
    el Auth. Lo que se ate aquí manda sobre la búsqueda automática.
    """

    account_name = models.CharField(max_length=100, unique=True)
    main_character_id = models.PositiveIntegerField(default=0)
    main_character_name = models.CharField(max_length=100, blank=True)
    nota = models.CharField(max_length=200, blank=True)
    creado_en = models.DateTimeField(auto_now_add=True)
    creado_por = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.SET_NULL, related_name="+")

    class Meta:
        verbose_name = "PAPs · nombre atado"
        verbose_name_plural = "PAPs · nombres atados"
        ordering = ["account_name"]

    def __str__(self):
        return f"{self.account_name} → {self.main_character_name or self.main_character_id}"
