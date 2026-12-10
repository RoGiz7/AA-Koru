import json
import logging
import unicodedata
import calendar
from decimal import Decimal
from datetime import date, datetime

from django.contrib.auth.decorators import login_required, permission_required
from django.core.cache import cache
from django.db import connection
from django.db.models import F, Sum
from django.shortcuts import render

from .models import CharacterMonthlyOre, CharacterMonthlySummary, CharacterMonthlyPvp, CharacterKillRecord, TrackedCorporation

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

class _DecimalEncoder(json.JSONEncoder):
    def default(self, obj):
        if isinstance(obj, Decimal):
            return float(obj)
        return super().default(obj)


def _fetchall(cursor):
    columns = [col[0] for col in cursor.description]
    return [dict(zip(columns, row)) for row in cursor.fetchall()]


def _to_json(data):
    return json.dumps(data, cls=_DecimalEncoder)


def _rango_mes(año, mes):
    inicio = date(año, mes, 1)
    fin = date(año + 1, 1, 1) if mes == 12 else date(año, mes + 1, 1)
    return str(inicio), str(fin)


def _get_periodos():
    periodos = []
    hoy = datetime.now()
    for i in range(36):
        mes  = hoy.month - i
        anio = hoy.year
        while mes <= 0:
            mes  += 12
            anio -= 1
        periodos.append({
            "valor": f"{anio}-{mes:02d}",
            "label": date(anio, mes, 1).strftime("%B %Y"),
            "anio":  anio,
        })
    return periodos


def _get_periodos_con_datos(tipo="general"):
    """Devuelve solo los períodos YYYY-MM que tienen datos reales.

    Resultado cacheado 10 minutos — los períodos disponibles cambian
    como mucho una vez al mes (cuando corptools importa datos nuevos).
    """
    cache_key = f"koru_periodos_{tipo}"
    cached = cache.get(cache_key)
    if cached is not None:
        return cached

    try:
        with connection.cursor() as cursor:
            if tipo == "luna":
                cursor.execute("""
                    SELECT DISTINCT DATE_FORMAT(ml.date, '%Y-%m') AS periodo
                    FROM corptools_characterminingledger ml
                    JOIN eve_sde_itemtype it ON it.id = ml.type_name_id
                    JOIN eve_sde_itemgroup ig ON ig.id = it.group_id
                    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
                    ORDER BY periodo DESC
                """)
            elif tipo == "corp":
                cursor.execute("""
                    SELECT DISTINCT DATE_FORMAT(date, '%Y-%m') AS periodo
                    FROM corptools_corporationwalletjournalentry
                    WHERE amount > 0
                    ORDER BY periodo DESC
                """)
            elif tipo == "pvp":
                rows = list(
                    CharacterMonthlyPvp.objects
                    .values_list("period", flat=True)
                    .distinct()
                    .order_by("-period")
                )
                cache.set(cache_key, _build_periodos_list(rows), timeout=600)
                return cache.get(cache_key)
            else:
                # Consulta rápida sobre tabla pre-agregada (índice simple vs scan corptools)
                rows = list(
                    CharacterMonthlySummary.objects
                    .values_list("period", flat=True)
                    .distinct()
                    .order_by("-period")
                )
                cache.set(cache_key, _build_periodos_list(rows), timeout=600)
                return cache.get(cache_key)
            rows = [row[0] for row in cursor.fetchall()]
    except Exception:
        rows = []

    periodos = []
    for valor in rows:
        try:
            anio = int(valor[:4])
            mes  = int(valor[5:7])
            periodos.append({
                "valor": valor,
                "label": date(anio, mes, 1).strftime("%B"),
                "anio":  anio,
                "mes":   mes,
            })
        except (ValueError, IndexError):
            continue

    cache.set(cache_key, periodos, timeout=600)  # 10 minutos
    return periodos


def _build_periodos_list(valores):
    """Convierte lista de strings 'YYYY-MM' en la estructura que usa _build_selector_context."""
    periodos = []
    for valor in valores:
        try:
            anio = int(valor[:4])
            mes  = int(valor[5:7])
            periodos.append({"valor": valor, "label": date(anio, mes, 1).strftime("%B"), "anio": anio, "mes": mes})
        except (ValueError, IndexError):
            continue
    return periodos


def _build_selector_context(periodos_datos, periodo_sel, anio_sel):
    """Contexto para el selector de dos niveles año/mes."""
    años = sorted(set(p["anio"] for p in periodos_datos), reverse=True)
    meses_por_anio = {}
    for p in periodos_datos:
        meses_por_anio.setdefault(p["anio"], []).append(p)

    return {
        "años_disponibles":  años,
        "meses_por_anio":    meses_por_anio,
        "anio_sel":          anio_sel,
        "periodo_sel":       periodo_sel,
        "periodos_json":     json.dumps({
            str(anio): [
                {"valor": p["valor"], "label": p["label"]}
                for p in meses
            ]
            for anio, meses in meses_por_anio.items()
        }),
    }


def _parse_periodo(request):
    hoy = datetime.now()
    raw = request.GET.get("periodo", "")
    try:
        anio = int(raw[:4])
        mes  = int(raw[5:7])
        if not (1 <= mes <= 12 and 2020 <= anio <= hoy.year):
            raise ValueError
    except (ValueError, IndexError):
        mes, anio = hoy.month, hoy.year
    inicio, fin = _rango_mes(anio, mes)
    return mes, anio, inicio, fin, f"{anio}-{mes:02d}"


def _get_corp_ids():
    """Lee las corp IDs activas configuradas en el admin.

    Resultado cacheado 5 minutos — cambia solo cuando un admin
    activa o desactiva una corp en el panel.
    """
    cached = cache.get("koru_corp_ids")
    if cached is not None:
        return cached
    ids = list(
        TrackedCorporation.objects
        .filter(is_active=True)
        .values_list("corporation_id", flat=True)
    )
    result = ids if ids else [0]  # 0 no dará resultados si no hay corps configuradas
    cache.set("koru_corp_ids", result, timeout=300)  # 5 minutos
    return result


def _corp_filter_sql(inicio, fin):
    """
    Devuelve el fragmento SQL y parámetros para filtrar
    personajes que estaban en las corps rastreadas durante el período.
    Se usa como JOIN en las queries principales.
    """
    sql = """
        JOIN alumni_charactercorporationhistory h
            ON h.character_id = up.main_character_id
            AND h.corporation_id IN ({placeholders})
            AND h.start_date < %s
        LEFT JOIN alumni_charactercorporationhistory next_h
            ON next_h.character_id = h.character_id
            AND next_h.record_id = (
                SELECT MIN(record_id)
                FROM alumni_charactercorporationhistory
                WHERE character_id = h.character_id
                AND record_id > h.record_id
            )
    """
    return sql, " AND (next_h.start_date IS NULL OR next_h.start_date >= %s)"


# ---------------------------------------------------------------------------
# Helpers ORM — leen de tablas pre-agregadas (sin JOINs pesados)
# ---------------------------------------------------------------------------

def _summary_top_mineros(corp_ids, period, limit=10):
    """Top mineros del período desde CharacterMonthlySummary."""
    qs = (CharacterMonthlySummary.objects
          .filter(period=period, corporation_id__in=corp_ids)
          .order_by("-mining_isk_reprocessed")[:limit])
    return [
        {
            "nombre":              r.main_character_name,
            "char_id":             r.main_character_id,
            "total_unidades":      int(r.mining_units),
            "total_m3":            float(r.mining_m3),
            "total_isk":           float(r.mining_isk),
            "total_isk_compressed":  float(r.mining_isk_compressed),
            "total_isk_reprocessed": float(r.mining_isk_reprocessed),
        }
        for r in qs
    ]


def _summary_top_bounties(corp_ids, period, limit=10):
    """Top bounties (bounty + ESS) del período desde CharacterMonthlySummary."""
    # Usamos combined_isk para evitar conflicto con @property total_isk del modelo
    qs = (CharacterMonthlySummary.objects
          .filter(period=period, corporation_id__in=corp_ids)
          .annotate(combined_isk=F("bounty_isk") + F("ess_isk"))
          .order_by("-combined_isk")[:limit])
    return [
        {
            "nombre":    r.main_character_name,
            "char_id":   r.main_character_id,
            "total_isk": float(r.combined_isk),
        }
        for r in qs
    ]


def _summary_ore_breakdown_corp(corp_ids, period):
    """Desglose de ore de la corp desde CharacterMonthlyOre."""
    rows = (CharacterMonthlyOre.objects
            .filter(period=period, corporation_id__in=corp_ids)
            .values("type_name", "type_id")
            .annotate(
                unidades=Sum("quantity"),
                m3_total=Sum("m3"),
                isk_estimado=Sum("isk"),
                isk_comp=Sum("isk_compressed"),
                isk_repr=Sum("isk_reprocessed"),
            )
            .order_by("-m3_total"))
    return [
        {
            "ore":          r["type_name"],
            "type_id":      r["type_id"],
            "unidades":     r["unidades"],
            "m3_total":     float(r["m3_total"] or 0),
            "isk_estimado": float(r["isk_estimado"] or 0),
            "isk_comp":     float(r["isk_comp"] or 0),
            "isk_repr":     float(r["isk_repr"] or 0),
        }
        for r in rows
    ]


def _summary_tendencias_mineria(corp_ids, n_months=6):
    """Tendencias de minería+bounties de los últimos N meses desde CharacterMonthlySummary."""
    hoy = datetime.now()
    periods = []
    for i in range(n_months):
        mes  = hoy.month - i
        anio = hoy.year
        if mes <= 0:
            mes  += 12
            anio -= 1
        periods.append(f"{anio}-{mes:02d}")

    rows = (CharacterMonthlySummary.objects
            .filter(period__in=periods, corporation_id__in=corp_ids)
            .values("period")
            .annotate(
                unidades=Sum("mining_units"),
                isk_mineria=Sum("mining_isk"),
                isk_bounties=Sum(F("bounty_isk") + F("ess_isk")),
            )
            .order_by("period"))
    return [dict(r) for r in rows]




def _summary_top_pvp(corp_ids, period, limit=10):
    """Top PvP del período por ISK destruido, desde CharacterMonthlyPvp."""
    qs = (CharacterMonthlyPvp.objects
          .filter(period=period, corporation_id__in=corp_ids)
          .order_by("-isk_destroyed")[:limit])
    return [
        {
            "nombre":         r.main_character_name,
            "char_id":        r.main_character_id,
            "ships_destroyed": r.ships_destroyed,
            "ships_lost":      r.ships_lost,
            "isk_destroyed":  float(r.isk_destroyed),
            "isk_lost":       float(r.isk_lost),
            "isk_efficiency": round(r.isk_efficiency, 1),
        }
        for r in qs
    ]


def _summary_pvp_tendencias(corp_ids, n_months=6):
    """Tendencia PvP mensual de los últimos N meses."""
    from datetime import datetime as dt
    hoy = dt.now()
    periods = []
    for i in range(n_months):
        mes  = hoy.month - i
        anio = hoy.year
        if mes <= 0:
            mes  += 12
            anio -= 1
        periods.append(f"{anio}-{mes:02d}")

    rows = (CharacterMonthlyPvp.objects
            .filter(period__in=periods, corporation_id__in=corp_ids)
            .values("period")
            .annotate(
                total_ships_destroyed=Sum("ships_destroyed"),
                total_ships_lost=Sum("ships_lost"),
                total_isk_destroyed=Sum("isk_destroyed"),
                total_isk_lost=Sum("isk_lost"),
                total_participations=Sum("participations"),
                total_solo_kills=Sum("solo_kills"),
                total_final_blows=Sum("final_blows"),
            )
            .order_by("period"))
    return [dict(r) for r in rows]

# ---------------------------------------------------------------------------
# SQL base — el filtro de corp se inyecta dinámicamente
# (se mantienen para corp_dashboard y vistas que no tienen tablas resumen)
# ---------------------------------------------------------------------------

def _build_top_mineros(corp_ids, inicio, fin):
    placeholders = ",".join(["%s"] * len(corp_ids))
    sql = f"""
        SELECT main_ec.character_name AS nombre, main_ec.character_id AS char_id,
               SUM(ml.quantity) AS total_unidades,
               ROUND(SUM(ml.quantity * it.volume), 2) AS total_m3,
               ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS total_isk
        FROM corptools_characterminingledger ml
        JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id
        JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
        JOIN authentication_characterownership co      ON co.character_id = ec.id
        JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
        JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
        JOIN eve_sde_itemtype it ON it.id = ml.type_name_id
        LEFT JOIN koru_stats_oremarketprice omp ON omp.type_id = ml.type_name_id
        WHERE ml.date >= %s AND ml.date < %s
          AND ec.corporation_id IN ({placeholders})
        GROUP BY main_ec.id, main_ec.character_name, main_ec.character_id
        ORDER BY total_isk DESC LIMIT 10
    """
    return sql, [inicio, fin] + corp_ids


def _build_top_bounties(corp_ids, inicio, fin):
    placeholders = ",".join(["%s"] * len(corp_ids))
    sql = f"""
        SELECT main_ec.character_name AS nombre, main_ec.character_id AS char_id,
               SUM(wj.amount) AS total_isk
        FROM corptools_characterwalletjournalentry wj
        JOIN corptools_characteraudit          cau     ON cau.id          = wj.character_id
        JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
        JOIN authentication_characterownership co      ON co.character_id = ec.id
        JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
        JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
        WHERE wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
          AND wj.amount > 0
          AND wj.date >= %s AND wj.date < %s
          AND ec.corporation_id IN ({placeholders})
        GROUP BY main_ec.id, main_ec.character_name, main_ec.character_id
        ORDER BY total_isk DESC LIMIT 10
    """
    return sql, [inicio, fin] + corp_ids


def _build_ore_breakdown_corp(corp_ids, inicio, fin):
    placeholders = ",".join(["%s"] * len(corp_ids))
    sql = f"""
        SELECT it.name AS ore,
               SUM(ml.quantity) AS unidades,
               ROUND(SUM(ml.quantity * it.volume), 2) AS m3_total,
               ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS isk_estimado
        FROM corptools_characterminingledger ml
        JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id
        JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
        JOIN authentication_characterownership co      ON co.character_id = ec.id
        JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
        JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
        JOIN eve_sde_itemtype it ON it.id = ml.type_name_id
        LEFT JOIN koru_stats_oremarketprice omp ON omp.type_id = ml.type_name_id
        WHERE ml.date >= %s AND ml.date < %s
          AND ec.corporation_id IN ({placeholders})
        GROUP BY it.id, it.name, it.volume
        ORDER BY m3_total DESC
    """
    return sql, [inicio, fin] + corp_ids


SQL_MINING_PERSONAL = """
    SELECT ec.character_name AS nombre, ec.character_id AS char_id,
           SUM(ml.quantity)                                                    AS total_unidades,
           ROUND(SUM(ml.quantity * COALESCE(it.volume, 0)), 2)                 AS total_m3,
           ROUND(SUM(ml.quantity * COALESCE(orp.price_raw, 0)), 2)             AS isk_raw,
           ROUND(SUM(ml.quantity * COALESCE(orp.price_compressed, 0)), 2)      AS isk_comp,
           ROUND(SUM(ml.quantity * COALESCE(orp.price_reprocessed, 0)), 2)     AS isk_repr
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    JOIN eve_sde_itemtype                  it  ON it.id           = ml.type_name_id
    LEFT JOIN koru_stats_oremarketprice    orp ON orp.type_id     = ml.type_name_id
    WHERE up.main_character_id = %s AND ml.date >= %s AND ml.date < %s
    GROUP BY ec.id, ec.character_name, ec.character_id
    ORDER BY isk_repr DESC
"""

SQL_BOUNTIES_DIARIOS = """
    SELECT DATE(wj.date) AS dia, SUM(wj.amount) AS total_isk
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit          cau ON cau.id          = wj.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    WHERE up.main_character_id = %s
      AND wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
      AND wj.amount > 0
      AND wj.date >= %s AND wj.date < %s
    GROUP BY DATE(wj.date) ORDER BY dia ASC
"""

SQL_ORE_BREAKDOWN_PERSONAL = """
    SELECT it.name AS ore,
           SUM(ml.quantity) AS unidades,
           ROUND(SUM(ml.quantity * it.volume), 2) AS m3_total,
           ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS isk_estimado
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    JOIN eve_sde_itemtype                  it  ON it.id           = ml.type_name_id
    LEFT JOIN koru_stats_oremarketprice   omp ON omp.type_id = ml.type_name_id
    WHERE up.main_character_id = %s AND ml.date >= %s AND ml.date < %s
    GROUP BY it.id, it.name, it.volume
    ORDER BY m3_total DESC
"""


# ---------------------------------------------------------------------------
# Views
# ---------------------------------------------------------------------------

def _add_comparativa(actual, anterior, campo):
    """Añade delta % vs mes anterior a cada fila del top."""
    ant_map = {r["nombre"]: float(r[campo] or 0) for r in anterior}
    result = []
    for r in actual:
        r = dict(r)
        val_act = float(r.get(campo) or 0)
        val_ant = ant_map.get(r["nombre"], 0)
        if val_ant > 0:
            delta = ((val_act - val_ant) / val_ant) * 100
            r["delta"]      = round(delta, 1)
            r["delta_pct"]  = round(abs(delta), 1)
            r["delta_dir"]  = "up" if delta >= 0 else "down"
        else:
            r["delta"]      = None
            r["delta_pct"]  = None
            r["delta_dir"]  = "new"
        result.append(r)
    return result


def _mes_anterior(anio, mes):
    """Devuelve inicio y fin del mes anterior."""
    if mes == 1:
        return _rango_mes(anio - 1, 12)
    return _rango_mes(anio, mes - 1)


@permission_required("koru_stats.basic_access")
def dashboard(request):
    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    periodos_datos = _get_periodos_con_datos("general")
    selector_ctx   = _build_selector_context(periodos_datos, periodo_sel, anio)
    corp_ids   = _get_corp_ids()
    corp_names = list(TrackedCorporation.objects.filter(is_active=True).values_list("corporation_name", flat=True))

    # Mes anterior para comparativa
    if mes == 1:
        period_ant = f"{anio - 1}-12"
    else:
        period_ant = f"{anio}-{mes - 1:02d}"

    top_mineros, top_bounties, ore_breakdown = [], [], []
    top_mineros_ant, top_bounties_ant = [], []
    error_mineros = error_bounties = error_ore = False

    # ── Top mineros y bounties — ORM sobre CharacterMonthlySummary (sin JOINs) ──
    try:
        top_mineros     = _summary_top_mineros(corp_ids, periodo_sel)
        top_mineros_ant = _summary_top_mineros(corp_ids, period_ant)
    except Exception as e:
        logger.error("koru_stats top_mineros: %s", e)
        error_mineros = True

    try:
        top_bounties     = _summary_top_bounties(corp_ids, periodo_sel)
        top_bounties_ant = _summary_top_bounties(corp_ids, period_ant)
    except Exception as e:
        logger.error("koru_stats top_bounties: %s", e)
        error_bounties = True

    # ── Ore breakdown — ORM sobre CharacterMonthlyOre ──
    try:
        ore_breakdown = _summary_ore_breakdown_corp(corp_ids, periodo_sel)
    except Exception as e:
        logger.error("koru_stats ore_breakdown: %s", e)
        error_ore = True

    total_m3      = sum(float(r["m3_total"] or 0) for r in ore_breakdown)
    total_isk_ore = sum(float(r["isk_estimado"] or 0) for r in ore_breakdown)
    top_ore_chart = sorted(ore_breakdown, key=lambda r: float(r["isk_estimado"] or 0), reverse=True)[:8]

    # ── Tendencias — minería desde CharacterMonthlySummary, bounties desde corp wallet ──
    tendencias_bounties = []
    try:
        tendencias_mineria = _summary_tendencias_mineria(corp_ids)
    except Exception as e:
        logger.error("koru_stats tendencias_mineria: %s", e)
        tendencias_mineria = []

    # ── Top PvP — desde CharacterMonthlyPvp ──
    top_pvp = []
    error_pvp = False
    pvp_tend  = []
    try:
        top_pvp  = _summary_top_pvp(corp_ids, periodo_sel)
        pvp_tend = _summary_pvp_tendencias(corp_ids)
    except Exception as e:
        logger.error("koru_stats top_pvp: %s", e)
        error_pvp = True

    # ── KPI agregados corp ──
    total_isk_mining   = sum(float(r.get("total_isk", 0) or 0) for r in top_mineros)
    total_isk_bounties = sum(float(r.get("total_isk", 0) or 0) for r in top_bounties)
    pvp_agg = CharacterMonthlyPvp.objects.filter(
        period=periodo_sel, corporation_id__in=corp_ids
    ).aggregate(
        k=Sum("ships_destroyed"), d=Sum("ships_lost"),
        id=Sum("isk_destroyed"),  il=Sum("isk_lost"),
    )
    total_pvp_kills = int(pvp_agg["k"] or 0)
    total_pvp_deaths = int(pvp_agg["d"] or 0)
    _pvp_id = float(pvp_agg["id"] or 0)
    _pvp_il = float(pvp_agg["il"] or 0)
    corp_pvp_eff = round(_pvp_id / (_pvp_id + _pvp_il) * 100, 1) if (_pvp_id + _pvp_il) else 0.0

    # ── Tendencias combinadas ──
    periodos_tend = [r["period"] for r in tendencias_mineria]
    min_by_period  = {r["period"]: float(r["isk_mineria"]  or 0) for r in tendencias_mineria}
    bou_by_period  = {r["period"]: float(r["isk_bounties"] or 0) for r in tendencias_mineria}
    uni_by_period  = {r["period"]: int(r["unidades"]       or 0) for r in tendencias_mineria}
    pvp_by_period  = {r["period"]: float(r["total_isk_destroyed"] or 0) for r in pvp_tend}
    # unión de todos los períodos
    all_periods = sorted(set(periodos_tend) | set(pvp_by_period.keys()))

    context = {
        "mes":               date(anio, mes, 1).strftime("%B %Y"),
        **selector_ctx,
        "corp_names":        corp_names,
        "top_mineros":       _add_comparativa(top_mineros, top_mineros_ant, "total_isk"),
        "top_bounties":      _add_comparativa(top_bounties, top_bounties_ant, "total_isk"),
        "ore_breakdown":     ore_breakdown,
        "total_m3":          total_m3,
        "total_isk_ore":     total_isk_ore,
        "error_mineros":     error_mineros,
        "error_bounties":    error_bounties,
        "error_ore":         error_ore,
        # KPI cards
        "total_isk_mining":    total_isk_mining,
        "total_isk_bounties":  total_isk_bounties,
        "total_pvp_kills":     total_pvp_kills,
        "total_pvp_deaths":    total_pvp_deaths,
        "corp_pvp_eff":        corp_pvp_eff,
        # Charts individuales
        "chart_mineros":  _to_json({
            "labels":    [r["nombre"] for r in top_mineros],
            "unidades":  [int(r["total_unidades"]) for r in top_mineros],
            "m3":        [float(r["total_m3"] or 0) for r in top_mineros],
            "isk":       [float(r["total_isk"] or 0) for r in top_mineros],
            "isk_comp":  [float(r.get("total_isk_compressed", 0) or 0) for r in top_mineros],
            "isk_repr":  [float(r.get("total_isk_reprocessed", 0) or 0) for r in top_mineros],
        }),
        "chart_bounties": _to_json({"labels": [r["nombre"] for r in top_bounties], "data": [float(Decimal(str(r["total_isk"]))) for r in top_bounties]}),
        "chart_ore":      _to_json({"labels": [r["ore"] for r in top_ore_chart], "data": [float(r["isk_estimado"] or 0) for r in top_ore_chart]}),
        # Chart combinado tendencia (todos los períodos)
        "chart_tendencia_combinada": _to_json({
            "labels":   all_periods,
            "mineria":  [min_by_period.get(p, 0) / 1e9  for p in all_periods],
            "bounties": [bou_by_period.get(p, 0) / 1e9  for p in all_periods],
            "pvp":      [pvp_by_period.get(p, 0) / 1e9  for p in all_periods],
        }),
        "top_pvp":     top_pvp,
        "error_pvp":   error_pvp,
        "chart_pvp": _to_json({
            "labels":          [r["nombre"] for r in top_pvp],
            "isk_destroyed":   [r["isk_destroyed"] for r in top_pvp],
            "ships_destroyed": [r["ships_destroyed"] for r in top_pvp],
        }),
    }
    # PAPs: solo si ese mes está importado. `top_estrategicas` devuelve None
    # si no lo está, y la plantilla no pinta la tarjeta — un mes sin PAPs no es
    # un mes en el que nadie voló.
    from . import paps as _paps
    context["paps_top"] = _paps.top_estrategicas(periodo_sel)
    context["puede_paps"] = request.user.has_perm("koru_stats.paps_access")

    return render(request, "koru_stats/dashboard.html", context)


@permission_required("koru_stats.basic_access")
def mi_dashboard(request):
    try:
        main = request.user.profile.main_character
    except Exception:
        main = None

    if not main:
        return render(request, "koru_stats/mi_dashboard.html", {"sin_main": True})

    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    periodos_datos = _get_periodos_con_datos("general")
    selector_ctx   = _build_selector_context(periodos_datos, periodo_sel, anio)

    mining_personal, bounties_diarios, ore_breakdown = [], [], []
    error_mining = error_bounties = error_ore = False

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MINING_PERSONAL, [main.id, inicio, fin])
            mining_personal = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats mining personal: %s", e)
        error_mining = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_BOUNTIES_DIARIOS, [main.id, inicio, fin])
            bounties_diarios = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats bounties diarios: %s", e)
        error_bounties = True

    try:
        # ORM sobre CharacterMonthlyOre — sin JOINs
        # main.character_id = EVE Online ID (el que guardamos en tasks.py)
        # main.id = Django PK (diferente)
        ore_rows = (CharacterMonthlyOre.objects
                    .filter(main_character_id=main.character_id, period=periodo_sel)
                    .order_by("-m3"))
        ore_breakdown = [
            {
                "ore":          r.type_name,
                "type_id":      r.type_id,
                "unidades":     int(r.quantity),
                "m3_total":     float(r.m3),
                "isk_estimado": float(r.isk),
                "isk_comp":     float(r.isk_compressed),
                "isk_repr":     float(r.isk_reprocessed),
            }
            for r in ore_rows
        ]
    except Exception as e:
        logger.error("koru_stats ore_breakdown personal: %s", e)
        error_ore = True

    # ── PvP personal — desde CharacterMonthlyPvp ──
    pvp_personal = None
    pvp_tendencia = []
    error_pvp_personal = False
    try:
        pvp_personal = CharacterMonthlyPvp.objects.filter(
            main_character_id=main.character_id, period=periodo_sel
        ).first()
        # Historial últimos 6 meses para gráfica
        from datetime import datetime as dt
        hoy = dt.now()
        pvp_periods = []
        for i in range(6):
            ms = hoy.month - i; ay = hoy.year
            if ms <= 0: ms += 12; ay -= 1
            pvp_periods.append(f"{ay}-{ms:02d}")
        pvp_tendencia = list(
            CharacterMonthlyPvp.objects
            .filter(main_character_id=main.character_id, period__in=pvp_periods)
            .order_by("period")
            .values("period", "ships_destroyed", "ships_lost", "isk_destroyed", "isk_lost")
        )
    except Exception as e:
        logger.error("koru_stats pvp_personal: %s", e)
        error_pvp_personal = True

    pvp_kills  = []
    pvp_losses = []
    try:
        pvp_kills = list(
            CharacterKillRecord.objects
            .filter(main_character_id=main.character_id, period=periodo_sel, is_loss=False)
            .order_by("-kill_date", "-killmail_id")
            .values("killmail_id", "ship_type_id", "ship_name", "value_isk", "kill_date", "final_blow", "solo")
        )
        pvp_losses = list(
            CharacterKillRecord.objects
            .filter(main_character_id=main.character_id, period=periodo_sel, is_loss=True)
            .order_by("-kill_date", "-killmail_id")
            .values("killmail_id", "ship_type_id", "ship_name", "value_isk", "kill_date")
        )
    except Exception as e:
        logger.error("koru_stats kill_records: %s", e)

    mining_sistemas, bounties_sistemas = [], []
    error_mining_sis = error_bounties_sis = False
    bounties_desglose = {"bounties_directos": 0, "ess_pagos": 0, "total": 0}

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MINING_POR_SISTEMA, [main.id, inicio, fin])
            mining_sistemas = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats mining_sistemas: %s", e)
        error_mining_sis = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_BOUNTIES_POR_SISTEMA, [main.id, inicio, fin])
            bounties_sistemas = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats bounties_sistemas: %s", e)
        error_bounties_sis = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_BOUNTIES_DESGLOSE, [main.id, inicio, fin])
            row = cursor.fetchone()
            if row:
                bounties_desglose = {
                    "bounties_directos": float(row[0] or 0),
                    "ess_pagos":         float(row[1] or 0),
                    "total":             float(row[2] or 0),
                }
    except Exception as e:
        logger.error("koru_stats bounties_desglose: %s", e)


    # ── Wallet personal por categorías ─────────────────────────────────────
    ingresos_personal, gastos_personal = [], []
    balance_personal = 0
    total_ing_p = total_gas_p = 0
    ingresos_donut, gastos_donut = [], []
    error_wallet_personal = False
    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_PERSONAL_WALLET_INCOME, [main.id, inicio, fin])
            rows_ing = _fetchall(cursor)
        ingresos_personal = _categorize_wallet(rows_ing, PERSONAL_INCOME_CATEGORIES)

        with connection.cursor() as cursor:
            cursor.execute(SQL_PERSONAL_WALLET_EXPENSE, [main.id, inicio, fin])
            rows_gas = _fetchall(cursor)
        gastos_personal = _categorize_wallet(rows_gas, PERSONAL_EXPENSE_CATEGORIES)

        total_ing_p = sum(r["total"] for r in ingresos_personal)
        total_gas_p = sum(r["total"] for r in gastos_personal)
        balance_personal = round(total_ing_p - total_gas_p, 2)

        ingresos_donut = [{"cat": r["categoria"], "total": r["total"]} for r in ingresos_personal]
        gastos_donut   = [{"cat": r["categoria"], "total": r["total"]} for r in gastos_personal]

        # Comparativa vs mes anterior
        inicio_ant, fin_ant = _mes_anterior(anio, mes)
        with connection.cursor() as cursor:
            cursor.execute(SQL_PERSONAL_WALLET_INCOME, [main.id, inicio_ant, fin_ant])
            rows_ing_ant = _fetchall(cursor)
        ing_ant = _categorize_wallet(rows_ing_ant, PERSONAL_INCOME_CATEGORIES)

        with connection.cursor() as cursor:
            cursor.execute(SQL_PERSONAL_WALLET_EXPENSE, [main.id, inicio_ant, fin_ant])
            rows_gas_ant = _fetchall(cursor)
        gas_ant = _categorize_wallet(rows_gas_ant, PERSONAL_EXPENSE_CATEGORIES)

        # Comparativa por categoría (usa "categoria" como clave, no "nombre")
        ing_ant_map = {r["categoria"]: r["total"] for r in ing_ant}
        for r in ingresos_personal:
            val_ant = ing_ant_map.get(r["categoria"], 0)
            if val_ant > 0:
                r["delta"] = round(((r["total"] - val_ant) / val_ant) * 100, 1)
            else:
                r["delta"] = None

        gas_ant_map = {r["categoria"]: r["total"] for r in gas_ant}
        for r in gastos_personal:
            val_ant = gas_ant_map.get(r["categoria"], 0)
            if val_ant > 0:
                r["delta"] = round(((r["total"] - val_ant) / val_ant) * 100, 1)
            else:
                r["delta"] = None

        total_ing_p_ant  = sum(r["total"] for r in ing_ant)
        total_gas_p_ant  = sum(r["total"] for r in gas_ant)
        balance_p_ant    = round(total_ing_p_ant - total_gas_p_ant, 2)

    except Exception as e:
        logger.error("koru_stats wallet personal: %s", e)
        error_wallet_personal = True
        total_ing_p_ant = total_gas_p_ant = balance_p_ant = 0
    # ── Mes anterior: minería + bounties desde CharacterMonthlySummary ──
    anio_ant, mes_ant = (anio, mes - 1) if mes > 1 else (anio - 1, 12)
    periodo_ant = f"{anio_ant}-{mes_ant:02d}"
    try:
        summary_ant = CharacterMonthlySummary.objects.filter(
            main_character_id=main.character_id, period=periodo_ant
        ).first()
        mining_isk_ore_repr_ant = float(summary_ant.mining_isk_reprocessed) if summary_ant else 0
        mining_isk_ore_comp_ant = float(summary_ant.mining_isk_compressed)  if summary_ant else 0
        mining_isk_ore_raw_ant  = float(summary_ant.mining_isk)             if summary_ant else 0
        total_bounties_ant      = float((summary_ant.bounty_isk or 0) + (summary_ant.ess_isk or 0)) if summary_ant else 0
    except Exception as e:
        logger.error("koru_stats summary_ant personal: %s", e)
        mining_isk_ore_repr_ant = mining_isk_ore_comp_ant = mining_isk_ore_raw_ant = total_bounties_ant = 0

    # ensure wallet-ant totals exist even if wallet block errored
    if "total_ing_p_ant" not in dir():
        total_ing_p_ant = total_gas_p_ant = balance_p_ant = 0

    total_minado   = sum(int(r["total_unidades"]) for r in mining_personal)
    total_bounties = sum(float(Decimal(str(r["total_isk"]))) for r in bounties_diarios)
    total_m3       = sum(float(r["m3_total"] or 0) for r in ore_breakdown)
    total_isk_ore      = sum(float(r["isk_estimado"] or 0) for r in ore_breakdown)
    total_isk_ore_comp = sum(float(r["isk_comp"]     or 0) for r in ore_breakdown)
    total_isk_ore_repr = sum(float(r["isk_repr"]     or 0) for r in ore_breakdown)
    top_ore_chart  = sorted(ore_breakdown, key=lambda r: float(r["isk_estimado"] or 0), reverse=True)[:8]

    context = {
        "main":              main,
        "mes":               date(anio, mes, 1).strftime("%B %Y"),
        **selector_ctx,
        "mining_personal":   mining_personal,
        "bounties_diarios":  bounties_diarios,
        "ore_breakdown":     ore_breakdown,
        "total_minado":      total_minado,
        "total_bounties":    total_bounties,
        "total_m3":          total_m3,
        "total_isk_ore":      total_isk_ore,
        "total_isk_ore_comp": total_isk_ore_comp,
        "total_isk_ore_repr": total_isk_ore_repr,
        "error_mining":       error_mining,
        "error_bounties":    error_bounties,
        "error_ore":         error_ore,
        "chart_mining_personal": _to_json({
            "labels":   [r["nombre"]          for r in mining_personal],
            "unidades": [int(r["total_unidades"] or 0) for r in mining_personal],
            "m3":       [float(r["total_m3"]    or 0) for r in mining_personal],
            "isk":      [float(r["isk_raw"]     or 0) for r in mining_personal],
            "isk_comp": [float(r["isk_comp"]    or 0) for r in mining_personal],
            "isk_repr": [float(r["isk_repr"]    or 0) for r in mining_personal],
        }),
        "chart_bounties_dia":    _to_json({"labels": [str(r["dia"]) for r in bounties_diarios], "data": [float(Decimal(str(r["total_isk"]))) for r in bounties_diarios]}),
        "chart_ore":             _to_json({"labels": [r["ore"] for r in top_ore_chart], "data": [float(r["isk_estimado"] or 0) for r in top_ore_chart]}),
        "mining_sistemas":       mining_sistemas,
        "bounties_sistemas":     bounties_sistemas,
        "error_mining_sis":      error_mining_sis,
        "error_bounties_sis":    error_bounties_sis,
        "chart_mining_sis":      _to_json({"labels": [r["sistema"] for r in mining_sistemas], "data": [float(r["isk_estimado"] or 0) for r in mining_sistemas]}),
        "chart_bounties_sis":    _to_json({"labels": [r["sistema"] for r in bounties_sistemas], "data": [float(Decimal(str(r["total_isk"]))) for r in bounties_sistemas]}),
        "bounties_desglose":     bounties_desglose,
        "ingresos_personal":     ingresos_personal,
        "gastos_personal":       gastos_personal,
        "total_ingresos_p":      total_ing_p,
        "total_gastos_p":        total_gas_p,
        "balance_personal":      balance_personal,
        "balance_personal_json": json.dumps(float(balance_personal)),
        "total_ing_p_ant":        total_ing_p_ant,
        "total_gas_p_ant":        total_gas_p_ant,
        "balance_p_ant":          balance_p_ant,
        "mining_isk_ore_repr_ant": mining_isk_ore_repr_ant,
        "mining_isk_ore_comp_ant": mining_isk_ore_comp_ant,
        "mining_isk_ore_raw_ant":  mining_isk_ore_raw_ant,
        "total_bounties_ant":      total_bounties_ant,
        "error_wallet_personal": error_wallet_personal,
        "chart_ingresos_p":      _to_json({"labels": [r["cat"] for r in ingresos_donut], "data": [r["total"] for r in ingresos_donut]}),
        "chart_gastos_p":        _to_json({"labels": [r["cat"] for r in gastos_donut],   "data": [r["total"] for r in gastos_donut]}),
        "pvp_personal":        pvp_personal,
        "pvp_tendencia":       pvp_tendencia,
        "pvp_kills":           pvp_kills,
        "pvp_losses":          pvp_losses,
        "error_pvp_personal":  error_pvp_personal,
        "chart_pvp_personal":  _to_json({
            "labels":          [r["period"] for r in pvp_tendencia],
            "isk_destroyed":   [float(r["isk_destroyed"] or 0) for r in pvp_tendencia],
            "isk_lost":        [float(r["isk_lost"] or 0) for r in pvp_tendencia],
            "ships_destroyed": [int(r["ships_destroyed"] or 0) for r in pvp_tendencia],
            "ships_lost":      [int(r["ships_lost"] or 0) for r in pvp_tendencia],
        }),
    }

    # Mis tickets — visibilidad: tipos de cara al piloto + Directores con flag; NUNCA Asuntos Internos
    from django.db.models import Q as _Q
    from .models import Ticket as _Ticket
    _vis = _Q(tipo__in=["reclutamiento", "it", "soporte"]) | _Q(tipo="directores", visible_piloto=True)
    context["mis_tickets"] = list(
        _Ticket.objects.filter(_vis, main_character_id=main.character_id)
        .order_by("-fecha")
        .values("tipo", "numero", "estado", "tipo_detalle", "asunto", "fecha", "discord_ticket")[:100]
    )

    # Los tickets que ya nacen en el Auth (0.60). Los de arriba son el
    # histórico de Baserow; estos son los de ahora.
    from django.conf import settings as _settings
    from .models import KoruTicket as _KoruTicket
    context["mis_tickets_aa"] = list(
        _KoruTicket.objects.filter(user=request.user).exclude(tipo="asuntos")
        .only("id", "tipo", "categoria", "asunto", "estado", "created_at", "discord_channel_id")
        .order_by("-created_at")[:20])
    context["guild_id"] = str(getattr(_settings, "DISCORD_GUILD_ID", "") or "")

    context["mt"] = _moon_tax_mi_ctx(request)

    # PAPs de la alianza: se enseñan al dueño de la cuenta sin pedir permiso
    # extra. `paps_access` es para ver el cumplimiento de LOS DEMÁS; lo tuyo
    # es tuyo.
    from . import paps as _paps
    context["paps"] = _paps.historial_piloto(getattr(main, "character_id", 0))

    return render(request, "koru_stats/mi_dashboard.html", context)


# ---------------------------------------------------------------------------
# Queries adicionales para mi_dashboard ampliado
# ---------------------------------------------------------------------------

SQL_MINING_POR_SISTEMA = """
    SELECT ms.name AS sistema,
           ms.security_status AS sec,
           SUM(ml.quantity)                                                    AS unidades,
           ROUND(SUM(ml.quantity * COALESCE(it.volume, 0)), 2)                 AS m3_total,
           ROUND(SUM(ml.quantity * COALESCE(orp.price_raw, 0)), 2)             AS isk_estimado,
           ROUND(SUM(ml.quantity * COALESCE(orp.price_compressed, 0)), 2)      AS isk_comp,
           ROUND(SUM(ml.quantity * COALESCE(orp.price_reprocessed, 0)), 2)     AS isk_repr
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    JOIN corptools_mapsystem               ms  ON ms.system_id    = ml.system_id
    JOIN eve_sde_itemtype                  it  ON it.id           = ml.type_name_id
    LEFT JOIN koru_stats_oremarketprice    orp ON orp.type_id     = ml.type_name_id
    WHERE up.main_character_id = %s
      AND ml.date >= %s AND ml.date < %s
    GROUP BY ms.system_id, ms.name, ms.security_status
    ORDER BY isk_repr DESC
"""

SQL_BOUNTIES_POR_SISTEMA = """
    SELECT ms.name AS sistema,
           ms.security_status AS sec,
           SUM(wj.amount) AS total_isk,
           COUNT(*) AS entradas
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit          cau ON cau.id          = wj.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    JOIN corptools_mapsystem               ms  ON ms.system_id    = wj.context_id
    WHERE up.main_character_id = %s
      AND wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
      AND wj.amount > 0
      AND wj.date >= %s AND wj.date < %s
    GROUP BY ms.system_id, ms.name, ms.security_status
    ORDER BY total_isk DESC
"""

SQL_BOUNTIES_DESGLOSE = """
    SELECT
        SUM(CASE WHEN wj.ref_type = 'bounty_prizes'      THEN wj.amount ELSE 0 END) AS bounties_directos,
        SUM(CASE WHEN wj.ref_type = 'ess_escrow_transfer' THEN wj.amount ELSE 0 END) AS ess_pagos,
        SUM(wj.amount) AS total
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit          cau ON cau.id          = wj.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    WHERE up.main_character_id = %s
      AND wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
      AND wj.amount > 0
      AND wj.date >= %s AND wj.date < %s
"""


# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Mi Dashboard — wallet personal por categoría
# ---------------------------------------------------------------------------
SQL_PERSONAL_WALLET = """
    SELECT wj.ref_type,
           ROUND(SUM(wj.amount), 2) AS total
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit          cau ON cau.id          = wj.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    WHERE up.main_character_id = %s
      AND wj.date >= %s AND wj.date < %s
    GROUP BY wj.ref_type
    ORDER BY ABS(SUM(wj.amount)) DESC
"""

SQL_PERSONAL_WALLET_INCOME = """
    SELECT wj.ref_type,
           ROUND(SUM(wj.amount), 2) AS total
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit          cau ON cau.id          = wj.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    WHERE up.main_character_id = %s
      AND wj.date >= %s AND wj.date < %s
      AND wj.amount > 0
    GROUP BY wj.ref_type
    ORDER BY SUM(wj.amount) DESC
"""

SQL_PERSONAL_WALLET_EXPENSE = """
    SELECT wj.ref_type,
           ROUND(SUM(wj.amount), 2) AS total
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit          cau ON cau.id          = wj.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    JOIN authentication_characterownership co  ON co.character_id = ec.id
    JOIN authentication_userprofile        up  ON up.user_id      = co.user_id
    WHERE up.main_character_id = %s
      AND wj.date >= %s AND wj.date < %s
      AND wj.amount < 0
    GROUP BY wj.ref_type
    ORDER BY SUM(wj.amount) ASC
"""

# Corp Dashboard — queries
# ---------------------------------------------------------------------------

SQL_CORP_RESUMEN = """
    SELECT ref_type,
           SUM(amount)  AS total,
           COUNT(*)     AS entradas
    FROM corptools_corporationwalletjournalentry
    WHERE amount > 0
      AND date >= %s AND date < %s
    GROUP BY ref_type
    ORDER BY total DESC
    LIMIT 15
"""

SQL_CORP_TOP_CONTRIBUIDORES = """
    SELECT main_ec.character_name AS nombre,
           main_ec.character_id   AS char_id,
           SUM(wj.amount)         AS total_tax,
           SUM(CASE WHEN wj.ref_type = 'bounty_prizes'       THEN wj.amount ELSE 0 END) AS bounties,
           SUM(CASE WHEN wj.ref_type = 'ess_escrow_transfer' THEN wj.amount ELSE 0 END) AS ess,
           SUM(CASE WHEN wj.ref_type = 'player_donation'     THEN wj.amount ELSE 0 END) AS donaciones
    FROM corptools_corporationwalletjournalentry wj
    JOIN eveonline_evecharacter            ec      ON ec.character_id  = wj.second_party_id
    JOIN authentication_characterownership co      ON co.character_id  = ec.id
    JOIN authentication_userprofile        up      ON up.user_id       = co.user_id
    JOIN eveonline_evecharacter            main_ec ON main_ec.id       = up.main_character_id
    WHERE wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer', 'player_donation')
      AND wj.amount > 0
      AND wj.date >= %s AND wj.date < %s
      AND wj.second_party_id != 98176563
    GROUP BY main_ec.id, main_ec.character_name, main_ec.character_id
    ORDER BY total_tax DESC
    LIMIT 500
"""

SQL_CORP_INGRESOS_DIARIOS = """
    SELECT DATE(date) AS dia,
           SUM(CASE WHEN ref_type IN ('bounty_prizes','ess_escrow_transfer') THEN amount ELSE 0 END) AS bounties,
           SUM(CASE WHEN ref_type = 'industry_job_tax'       THEN amount ELSE 0 END) AS industry,
           SUM(CASE WHEN ref_type = 'corporate_reward_payout' THEN amount ELSE 0 END) AS ded,
           SUM(CASE WHEN ref_type = 'player_donation'         THEN amount ELSE 0 END) AS donaciones,
           SUM(amount) AS total
    FROM corptools_corporationwalletjournalentry
    WHERE amount > 0
      AND date >= %s AND date < %s
    GROUP BY DATE(date)
    ORDER BY dia ASC
"""

SQL_CORP_TOP_SISTEMAS = """
    SELECT ms.name AS sistema,
           ms.security_status AS sec,
           SUM(wj.amount) AS total_isk,
           COUNT(DISTINCT wj.second_party_id) AS pilotos
    FROM corptools_corporationwalletjournalentry wj
    JOIN corptools_mapsystem ms ON ms.system_id = wj.context_id
    WHERE wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
      AND wj.amount > 0
      AND wj.date >= %s AND wj.date < %s
    GROUP BY ms.system_id, ms.name, ms.security_status
    ORDER BY total_isk DESC
    LIMIT 500
"""

# Etiquetas legibles para ref_type
REF_TYPE_LABELS = {
    'bounty_prizes':              'Bounties',
    'ess_escrow_transfer':        'ESS Pagos',
    'industry_job_tax':           'Tax Industria',
    'corporate_reward_payout':    'DED / Incursiones',
    'daily_goal_payouts':         'Daily Goals',
    'player_donation':            'Movimientos de Wallet',
    'market_transaction':         'Mercado',
    'reprocessing_tax':           'Tax Reprocesado',
    'office_rental_fee':          'Alquiler Oficinas',
    'contract_price_payment_corp':'Contratos Corp',
    'jump_clone_activation_fee':  'Jump Clones',
    'project_discovery_reward':   'Project Discovery',
    'agent_mission_reward':       'Misiones Agente',
}


@permission_required("koru_stats.corp_finance_access")
def corp_dashboard(request):
    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    periodos_datos = _get_periodos_con_datos("corp")
    corp_names = list(TrackedCorporation.objects.filter(is_active=True).values_list("corporation_name", flat=True))
    selector_ctx   = _build_selector_context(periodos_datos, periodo_sel, anio)
    inicio_ant, fin_ant = _mes_anterior(anio, mes)
    resumen, contribuidores, ingresos_diarios, top_sistemas = [], [], [], []
    corp_ingresos_cat, corp_gastos_cat = [], []
    error_resumen = error_contrib = error_diarios = error_sistemas = False

    try:
        sql, params = _build_corp_wallet_by_category(inicio, fin, only_income=True)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            rows = _fetchall(cursor)
            corp_ingresos_cat = _categorize_wallet(rows, CORP_INCOME_CATEGORIES, True)
    except Exception as e:
        logger.error("koru_stats corp_ingresos_cat: %s", e)

    try:
        sql, params = _build_corp_wallet_by_category(inicio, fin, only_income=False)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            rows = _fetchall(cursor)
            corp_gastos_cat = _categorize_wallet(rows, CORP_EXPENSE_CATEGORIES, False)
    except Exception as e:
        logger.error("koru_stats corp_gastos_cat: %s", e)

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_CORP_RESUMEN, [inicio, fin])
            rows = _fetchall(cursor)
            resumen = [
                {**r, "label": REF_TYPE_LABELS.get(r["ref_type"], r["ref_type"])}
                for r in rows
            ]
    except Exception as e:
        logger.error("koru_stats corp_resumen: %s", e)
        error_resumen = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_CORP_TOP_CONTRIBUIDORES, [inicio, fin])
            contribuidores = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats corp_contribuidores: %s", e)
    contribuidores_ant = []
    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_CORP_TOP_CONTRIBUIDORES, [inicio_ant, fin_ant])
            contribuidores_ant = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats corp_contribuidores_ant: %s", e)
        error_contrib = True

    # Totales mes anterior para deltas %
    corp_ingresos_cat_ant, corp_gastos_cat_ant = [], []
    try:
        sql, params = _build_corp_wallet_by_category(inicio_ant, fin_ant, only_income=True)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            corp_ingresos_cat_ant = _categorize_wallet(_fetchall(cursor), CORP_INCOME_CATEGORIES, True)
    except Exception as e:
        logger.error("koru_stats corp_ingresos_ant: %s", e)
    try:
        sql, params = _build_corp_wallet_by_category(inicio_ant, fin_ant, only_income=False)
        with connection.cursor() as cursor:
            cursor.execute(sql, params)
            corp_gastos_cat_ant = _categorize_wallet(_fetchall(cursor), CORP_EXPENSE_CATEGORIES, False)
    except Exception as e:
        logger.error("koru_stats corp_gastos_ant: %s", e)

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_CORP_INGRESOS_DIARIOS, [inicio, fin])
            ingresos_diarios = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats corp_ingresos_diarios: %s", e)
        error_diarios = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_CORP_TOP_SISTEMAS, [inicio, fin])
            top_sistemas = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats corp_top_sistemas: %s", e)
        error_sistemas = True

    total_ingresos = sum(float(r["total"] or 0) for r in resumen)
    total_bounties_corp = sum(
        float(r["total"] or 0) for r in resumen
        if r["ref_type"] in ("bounty_prizes", "ess_escrow_transfer")
    )
    total_donaciones = sum(
        float(r["total"] or 0) for r in resumen
        if r["ref_type"] == "player_donation"
    )
    total_industry_corp = sum(
        float(r["total"] or 0) for r in resumen
        if r["ref_type"] == "industry_job_tax"
    )

    context = {
        "mes":              date(anio, mes, 1).strftime("%B %Y"),
        "periodo_sel":      periodo_sel,
        **selector_ctx,
        "corp_names":       corp_names,
        "corp_ingresos_cat": corp_ingresos_cat,
        "corp_gastos_cat":   corp_gastos_cat,
        "total_ingresos_cat":     sum(c["total"] for c in corp_ingresos_cat),
        "total_gastos_cat":       sum(c["total"] for c in corp_gastos_cat),
        "total_ingresos_cat_ant": sum(c["total"] for c in corp_ingresos_cat_ant),
        "total_gastos_cat_ant":   sum(c["total"] for c in corp_gastos_cat_ant),
        "resumen":          resumen,
        "contribuidores":   _add_comparativa(contribuidores, contribuidores_ant, "total_tax"),
        "ingresos_diarios": ingresos_diarios,
        "top_sistemas":     top_sistemas,
        "chart_top_sistemas": _to_json({
            "labels": [r["sistema"] for r in top_sistemas[:10]],
            "data":   [float(r["total_isk"] or 0) for r in top_sistemas[:10]],
        }),
        "total_ingresos":   total_ingresos,
        "total_bounties_corp": total_bounties_corp,
        "total_donaciones":    total_donaciones,
        "total_industry_corp": total_industry_corp,
        "error_resumen":    error_resumen,
        "error_contrib":    error_contrib,
        "error_diarios":    error_diarios,
        "error_sistemas":   error_sistemas,
        "chart_resumen": _to_json({
            "labels": [r["label"] for r in resumen[:8]],
            "data":   [float(r["total"] or 0) for r in resumen[:8]],
        }),
        "chart_contrib": _to_json({
            "labels":   [r["nombre"] for r in contribuidores],
            "bounties": [float(r["bounties"] or 0) for r in contribuidores],
            "ess":      [float(r["ess"] or 0) for r in contribuidores],
        }),
        "chart_diarios": _to_json({
            "labels":     [str(r["dia"]) for r in ingresos_diarios],
            "bounties":   [float(r["bounties"]   or 0) for r in ingresos_diarios],
            "industry":   [float(r["industry"]   or 0) for r in ingresos_diarios],
            "ded":        [float(r["ded"]        or 0) for r in ingresos_diarios],
            "donaciones": [float(r["donaciones"] or 0) for r in ingresos_diarios],
        }),
    }
    return render(request, "koru_stats/corp_dashboard.html", context)


# ---------------------------------------------------------------------------
# Moon Dashboard — constantes y queries
# ---------------------------------------------------------------------------

MOON_ORE_GROUPS = {
    1884: "Ubiquitous",
    1920: "Common",
    1921: "Uncommon",
    1922: "Rare",
    1923: "Exceptional",
}

MOON_ORE_COLORS = {
    1884: "#10b981",  # verde  — Ubiquitous
    1920: "#3b82f6",  # azul   — Common
    1921: "#8b5cf6",  # morado — Uncommon
    1922: "#f59e0b",  # naranja— Rare
    1923: "#ef4444",  # rojo   — Exceptional
}

SQL_MOON_CORP_RESUMEN = """
    SELECT ig.id   AS group_id,
           ig.name AS tier,
           SUM(ml.quantity) AS unidades,
           ROUND(SUM(ml.quantity * it.volume), 2) AS m3_total,
           ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS isk_estimado
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
    JOIN authentication_characterownership co      ON co.character_id = ec.id
    JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
    JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
    JOIN eve_sde_itemtype                  it      ON it.id           = ml.type_name_id
    JOIN eve_sde_itemgroup                 ig      ON ig.id           = it.group_id
    LEFT JOIN koru_stats_oremarketprice   omp     ON omp.type_id = ml.type_name_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND ml.date >= %s AND ml.date < %s
    GROUP BY ig.id, ig.name
    ORDER BY ig.id
"""

SQL_MOON_POR_PILOTO = """
    SELECT main_ec.character_name AS nombre,
           main_ec.character_id   AS char_id,
           main_ec.id             AS main_id,
           ig.id                  AS group_id,
           ig.name                AS tier,
           SUM(ml.quantity)       AS unidades,
           ROUND(SUM(ml.quantity * it.volume), 2) AS m3_total,
           ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS isk_estimado
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
    JOIN authentication_characterownership co      ON co.character_id = ec.id
    JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
    JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
    JOIN eve_sde_itemtype                  it      ON it.id           = ml.type_name_id
    JOIN eve_sde_itemgroup                 ig      ON ig.id           = it.group_id
    LEFT JOIN koru_stats_oremarketprice   omp     ON omp.type_id = ml.type_name_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND ml.date >= %s AND ml.date < %s
    GROUP BY main_ec.id, main_ec.character_name, main_ec.character_id, ig.id, ig.name
    ORDER BY main_ec.character_name, ig.id
"""

SQL_MOON_DETALLE_ORE = """
    SELECT main_ec.character_name AS nombre,
           main_ec.character_id   AS char_id,
           it.name                AS ore,
           ig.id                  AS group_id,
           ig.name                AS tier,
           SUM(ml.quantity)       AS unidades,
           ROUND(SUM(ml.quantity * it.volume), 2) AS m3_total,
           ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS isk_estimado
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
    JOIN authentication_characterownership co      ON co.character_id = ec.id
    JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
    JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
    JOIN eve_sde_itemtype                  it      ON it.id           = ml.type_name_id
    JOIN eve_sde_itemgroup                 ig      ON ig.id           = it.group_id
    LEFT JOIN koru_stats_oremarketprice   omp     ON omp.type_id = ml.type_name_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND ml.date >= %s AND ml.date < %s
    GROUP BY main_ec.id, main_ec.character_name, main_ec.character_id, it.id, it.name, ig.id, ig.name
    ORDER BY main_ec.character_name, ig.id, isk_estimado DESC
"""



# Ratio de compresion del MINERAL LUNAR: 1 unidad cruda -> 1 comprimido.
#
# OJO: NO es 100:1. El `portion_size = 100` del SDE es el tamano de tanda para
# REPROCESAR, no el ratio de compresion; confundirlos hacia que el contrato
# pidiera el 1% de lo debido. Verificado por cuatro vias (2026-08-04):
#   1. Volumen: cruda 10 m3 -> comprimida 0,1 m3 = 100x. Con 100:1 saldria
#      10.000x, que ningun mineral de EVE hace.
#   2. Precios: el sell del comprimido (~685 Coesite) coincide con el valor
#      reprocesado de UNA unidad cruda (653). Con 100:1 estaria 95x por debajo.
#   3. La calculadora de la alianza (evehaklabs.cloud) hace 1:1 explicito.
#   4. Cordura: 426 comprimidos valian 0,3 M ISK para un tax de decenas de M.
COMPRESION_LUNAR = 1

# Paleta para las barras apiladas por mineral. Se asigna por orden alfabetico
# para que un mismo mineral tenga siempre el mismo color entre periodos.
ORE_PALETTE = [
    "#22c55e", "#8b5cf6", "#f59e0b", "#06b6d4", "#ef4444",
    "#ec4899", "#84cc16", "#3b82f6", "#f97316", "#14b8a6",
    "#a855f7", "#eab308", "#10b981", "#6366f1", "#fb7185",
]
VOLUMEN_COMPRIMIDO_M3 = 0.1


def _generar_contrato_comprimidos(nombre, detalle_ores, rates, period_str):
    """
    Genera el texto copy-paste del contrato de comprimidos para un piloto.

    El tax se define sobre UNIDADES de mineral (el ISK es solo informativo), y
    el mineral lunar comprime 1:1, asi que las unidades adeudadas son
    directamente los comprimidos a entregar.

    Se agrega PRIMERO por tipo de mineral, sumando todos los alts, y solo
    despues se aplica la tasa: redondear fila a fila (alt x mineral) perdia
    unidades por truncamiento.

    Redondeo por "resto mayor" (Hare) dentro de cada tier: se redondea el TOTAL
    del tier hacia arriba y el sobrante se asigna a los minerales con mayor
    parte fraccionaria. Nunca se cobra de menos, sin penalizar a quien mina
    poco y variado.
    """
    import math

    # 1) Agregar por mineral (todos los alts juntos)
    por_ore = {}
    for r in detalle_ores:
        acc = por_ore.setdefault(r["ore"], {
            "group_id": int(r["group_id"]), "unidades": 0, "isk": 0.0,
        })
        acc["unidades"] += int(r["unidades"])
        acc["isk"]      += float(r["isk_estimado"] or 0)

    # 2) Agrupar por tier: el redondeo se decide a nivel de tier
    por_tier = {}
    for ore, acc in por_ore.items():
        por_tier.setdefault(acc["group_id"], {})[ore] = acc

    comprimidos     = {}
    detalle         = {}     # por mineral: unidades minadas y comprimidos adeudados
    total_isk       = 0.0   # tax teorico en ISK (informativo)
    valor_entregado = 0.0

    for gid, ores in por_tier.items():
        tasa = rates.get(gid, 0)
        if not tasa:
            continue

        # unidades adeudadas == comprimidos a entregar (ratio 1:1)
        exacto   = {o: a["unidades"] * tasa / COMPRESION_LUNAR
                    for o, a in ores.items()}
        objetivo = int(math.ceil(sum(exacto.values())))
        asignado = {o: int(math.floor(v)) for o, v in exacto.items()}

        falta = objetivo - sum(asignado.values())
        if falta > 0:
            orden = sorted(exacto.items(), key=lambda x: -(x[1] - math.floor(x[1])))
            for o, _ in orden[:falta]:
                asignado[o] += 1

        for ore, n in asignado.items():
            acc = ores[ore]
            total_isk += acc["isk"] * tasa
            if n <= 0:
                continue
            precio_unit      = (acc["isk"] / acc["unidades"]) if acc["unidades"] else 0.0
            valor_entregado += n * COMPRESION_LUNAR * precio_unit
            comp_name = "Compressed {}".format(ore)
            comprimidos[comp_name] = comprimidos.get(comp_name, 0) + n
            detalle[ore] = {
                "group_id": gid,
                "unidades": acc["unidades"],
                "comp":     n,
                "isk":      acc["isk"],
            }

    if not comprimidos:
        return None

    total_comp = sum(comprimidos.values())

    # Texto para copiar en el contrato de EVE
    lineas = ["=== Tax Lunar Rekium \u2014 {} \u2014 {} ===".format(nombre, period_str)]
    for comp_name in sorted(comprimidos.keys()):
        lineas.append("{}: {:,}".format(comp_name, comprimidos[comp_name]))
    lineas.append("--- {:,} comprimidos \u2014 {:,.1f} m3 \u2014 ref. {:.2f} M ISK ---".format(
        total_comp, total_comp * VOLUMEN_COMPRIMIDO_M3, valor_entregado / 1e6))

    return {
        "texto":           "\n".join(lineas),
        "comprimidos":     comprimidos,
        "detalle":         detalle,
        "total_comp":      total_comp,
        "unidades_tax":    total_comp * COMPRESION_LUNAR,
        "m3":              round(total_comp * VOLUMEN_COMPRIMIDO_M3, 2),
        "total_isk":       total_isk,
        "valor_entregado": valor_entregado,
        "desvio_isk":      valor_entregado - total_isk,
    }

@permission_required("koru_stats.moon_tax_access")
def moon_dashboard(request):
    from .models import MoonTaxConfig, MoonTaxPayment
    from django.utils import timezone

    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    periodos_datos = _get_periodos_con_datos("luna")
    selector_ctx   = _build_selector_context(periodos_datos, periodo_sel, anio)

    # Config de tax activa
    tax_config = MoonTaxConfig.objects.filter(is_active=True).first()
    rates = tax_config.rates_by_group if tax_config else {g: 0 for g in MOON_ORE_GROUPS}

    resumen_tier, datos_piloto, detalle_ore = [], [], []
    error = False

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_CORP_RESUMEN, [inicio, fin])
            resumen_tier = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_corp_resumen: %s", e)
        error = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_POR_PILOTO, [inicio, fin])
            datos_piloto = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_por_piloto: %s", e)
        error = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_DETALLE_ORE, [inicio, fin])
            detalle_ore = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_detalle_ore: %s", e)
        error = True

    # Agrupar por piloto y calcular tax
    pilotos = {}
    for r in datos_piloto:
        nombre  = r["nombre"]
        char_id = r["char_id"]
        main_id = r["main_id"]
        gid     = r["group_id"]
        isk     = float(r["isk_estimado"] or 0)
        tasa    = rates.get(gid, 0)
        tax     = isk * tasa

        if nombre not in pilotos:
            pilotos[nombre] = {
                "nombre":   nombre,
                "char_id":  char_id,
                "main_id":  main_id,
                "tiers":    {},
                "total_isk": 0,
                "total_tax": 0,
            }
        pilotos[nombre]["tiers"][gid] = {
            "tier":      MOON_ORE_GROUPS[gid],
            "unidades":  int(r["unidades"]),
            "m3":        float(r["m3_total"] or 0),
            "isk":       isk,
            "tasa":      tasa * 100,
            "tax":       tax,
        }
        pilotos[nombre]["total_isk"] += isk
        pilotos[nombre]["total_tax"] += tax

    pilotos_list = sorted(pilotos.values(), key=lambda x: x["total_tax"], reverse=True)

    # Crear/actualizar registros de MoonTaxPayment
    if pilotos_list and tax_config:
        period_str = f"{anio}-{mes:02d}"
        for p in pilotos_list:
            if p["total_tax"] > 0:
                MoonTaxPayment.objects.update_or_create(
                    character_id=p["main_id"],
                    period=period_str,
                    defaults={
                        "character_name": p["nombre"],
                        "isk_owed":       round(p["total_tax"], 2),
                    }
                )

    # Cargar estado de pagos
    period_str = f"{anio}-{mes:02d}"
    payments = {
        p.character_id: p
        for p in MoonTaxPayment.objects.filter(period=period_str)
    }

    for p in pilotos_list:
        pmt = payments.get(p["main_id"])
        p["is_paid"]    = pmt.is_paid if pmt else False
        p["paid_by"]    = pmt.paid_by.username if (pmt and pmt.paid_by) else None
        p["paid_at"]    = pmt.paid_at if pmt else None
        p["payment_id"] = pmt.id if pmt else None
        p["notes"]      = pmt.notes if pmt else ""

    # KPIs globales
    total_isk_moon = sum(float(r["isk_estimado"] or 0) for r in resumen_tier)
    total_tax_mes  = sum(p["total_tax"] for p in pilotos_list)
    total_pagado   = sum(p["total_tax"] for p in pilotos_list if p["is_paid"])
    total_pendiente= total_tax_mes - total_pagado

    # Detalle ore agrupado por piloto
    detalle_por_piloto = {}
    for r in detalle_ore:
        nombre = r["nombre"]
        if nombre not in detalle_por_piloto:
            detalle_por_piloto[nombre] = []
        detalle_por_piloto[nombre].append(r)
    # Generar contratos (detalle_por_piloto ya disponible)
    for p in pilotos_list:
        ores_piloto = detalle_por_piloto.get(p["nombre"], [])
        p["contrato"] = _generar_contrato_comprimidos(p["nombre"], ores_piloto, rates, period_str)

    context = {
        "mes":               date(anio, mes, 1).strftime("%B %Y"),
        **selector_ctx,
        "tax_config":        tax_config,
        "resumen_tier":      resumen_tier,
        "pilotos_list":      pilotos_list,
        "detalle_por_piloto": detalle_por_piloto,
        "total_isk_moon":    total_isk_moon,
        "total_tax_mes":     total_tax_mes,
        "total_pagado":      total_pagado,
        "total_pendiente":   total_pendiente,
        "por_luna":          por_luna,
        "moon_ore_groups":   MOON_ORE_GROUPS,
        "moon_ore_colors":   MOON_ORE_COLORS,
        "can_manage_tax":    request.user.has_perm("koru_stats.moon_tax_admin"),
        "chart_tier": _to_json({
            "labels": [MOON_ORE_GROUPS[int(r["group_id"])] for r in resumen_tier],
            "data":   [float(r["isk_estimado"] or 0) for r in resumen_tier],
            "colors": [MOON_ORE_COLORS[int(r["group_id"])] for r in resumen_tier],
        }),
        "chart_pilotos": _to_json({
            "labels": [p["nombre"] for p in pilotos_list[:10]],
            "data":   [round(p["total_tax"], 2) for p in pilotos_list[:10]],
        }),
    }
    return render(request, "koru_stats/moon_dashboard.html", context)


@permission_required("koru_stats.moon_tax_admin")
def moon_mark_paid(request, payment_id):
    from .models import MoonTaxPayment
    from django.utils import timezone
    from django.shortcuts import redirect, get_object_or_404

    if request.method != "POST":
        return redirect("koru_stats:moon_dashboard")

    payment = get_object_or_404(MoonTaxPayment, id=payment_id)
    periodo = request.POST.get("periodo", "")

    if not payment.is_paid:
        payment.is_paid  = True
        payment.paid_by  = request.user
        payment.paid_at  = timezone.now()
        payment.notes    = request.POST.get("notes", "")
        payment.save()

    return redirect(f"{request.build_absolute_uri('/koru/lunas/')}?periodo={periodo}")


# ---------------------------------------------------------------------------
# Moon Dashboard v2 — basado en moons_miningobservation (lunas de Rekium)
# ---------------------------------------------------------------------------

# Modos de valoración del ISK mostrado. El tax se calcula SIEMPRE sobre
# unidades, así que esto es solo informativo: cambia la columna que se pinta,
# nunca cuántas piedras debe el piloto.
PRECIO_MODOS = {
    "repro": ("price_reprocessed", "85%",         "Valor de los minerales al reprocesar al 85%"),
    "comp":  ("price_compressed",  "Comprimido",  "Valor de mercado del mineral comprimido"),
    "raw":   ("price_raw",         "Bruto",       "Valor de mercado del mineral sin comprimir"),
}
PRECIO_MODO_DEFAULT = "repro"


def _precio_modo(request):
    """Devuelve (modo, columna) validados contra la lista blanca PRECIO_MODOS."""
    modo = request.GET.get("precio", PRECIO_MODO_DEFAULT)
    if modo not in PRECIO_MODOS:
        modo = PRECIO_MODO_DEFAULT
    return modo, PRECIO_MODOS[modo][0]


SQL_MOON_OBS_RESUMEN = """
    SELECT
        ig.id   AS group_id,
        ig.name AS tier,
        SUM(mo.quantity)                                               AS unidades,
        ROUND(SUM(mo.quantity * it.volume), 2)                         AS m3_total,
        ROUND(SUM(mo.quantity * COALESCE(omp.{px}, 0)), 2)    AS isk_estimado
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype              it  ON it.id           = mo.type_id
    JOIN eve_sde_itemgroup             ig  ON ig.id           = it.group_id
    LEFT JOIN koru_stats_oremarketprice omp ON omp.type_id = mo.type_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND mo.last_updated >= %s AND mo.last_updated < %s
    GROUP BY ig.id, ig.name
    ORDER BY ig.id
"""

SQL_MOON_OBS_POR_PILOTO = """
    SELECT
        COALESCE(main_ec.character_name, en.name)       AS main_nombre,
        COALESCE(main_ec.character_id, mo.character_id) AS main_char_id,
        en.name                                          AS alt_nombre,
        mo.character_id                                  AS alt_char_id,
        mo.recorded_corporation_id                       AS corp_id,
        corp_en.name                                     AS corp_nombre,
        CASE WHEN mo.recorded_corporation_id = %s THEN 1 ELSE 0 END AS es_rekium,
        ig.id                                            AS group_id,
        ig.name                                          AS tier,
        SUM(mo.quantity)                                 AS unidades,
        ROUND(SUM(mo.quantity * it.volume), 2)           AS m3_total,
        ROUND(SUM(mo.quantity * COALESCE(omp.{px}, 0)), 2) AS isk_estimado
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype                it      ON it.id           = mo.type_id
    JOIN eve_sde_itemgroup               ig      ON ig.id           = it.group_id
    LEFT JOIN koru_stats_oremarketprice omp     ON omp.type_id = mo.type_id
    LEFT JOIN corptools_evename          en      ON en.eve_id       = mo.character_id
    LEFT JOIN corptools_evename          corp_en ON corp_en.eve_id  = mo.recorded_corporation_id
    LEFT JOIN eveonline_evecharacter     ec      ON ec.character_id = mo.character_id
    LEFT JOIN authentication_characterownership co ON co.character_id = ec.id
    LEFT JOIN authentication_userprofile up      ON up.user_id      = co.user_id
    LEFT JOIN eveonline_evecharacter     main_ec ON main_ec.id      = up.main_character_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND mo.last_updated >= %s AND mo.last_updated < %s
    GROUP BY main_ec.character_id, main_ec.character_name,
             mo.character_id, en.name, mo.recorded_corporation_id,
             corp_en.name, ig.id, ig.name
    ORDER BY es_rekium DESC, main_nombre, alt_nombre, ig.id
"""

SQL_MOON_OBS_DETALLE_ORE = """
    SELECT
        en.name                                                            AS nombre,
        mo.character_id                                                    AS char_id,
        mo.recorded_corporation_id                                         AS corp_id,
        CASE WHEN mo.recorded_corporation_id = %s THEN 1 ELSE 0 END       AS es_rekium,
        it.name                                                            AS ore,
        ig.id                                                              AS group_id,
        ig.name                                                            AS tier,
        SUM(mo.quantity)                                                   AS unidades,
        ROUND(SUM(mo.quantity * it.volume), 2)                             AS m3_total,
        ROUND(SUM(mo.quantity * COALESCE(omp.{px}, 0)), 2)        AS isk_estimado
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype              it       ON it.id           = mo.type_id
    JOIN eve_sde_itemgroup             ig       ON ig.id           = it.group_id
    LEFT JOIN koru_stats_oremarketprice omp    ON omp.type_id = mo.type_id
    LEFT JOIN corptools_evename        en       ON en.eve_id       = mo.character_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND mo.last_updated >= %s AND mo.last_updated < %s
    GROUP BY mo.character_id, en.name, mo.recorded_corporation_id,
             it.id, it.name, ig.id, ig.name
    ORDER BY es_rekium DESC, isk_estimado DESC
"""

SQL_MOON_OBS_PERIODOS = """
    SELECT DISTINCT DATE_FORMAT(mo.last_updated, '%Y-%m') AS periodo
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype  it ON it.id  = mo.type_id
    JOIN eve_sde_itemgroup ig ON ig.id  = it.group_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
    ORDER BY periodo DESC
"""


def _aware(valor):
    """
    Normaliza a datetime *aware*.

    Dos fuentes de naive en este modulo, y mezclarlas con `timezone.now()`
    lanza TypeError:
      - el cursor crudo devuelve datetimes naive aunque USE_TZ=True
      - `_rango_mes()` devuelve CADENAS ('2026-08-01'), no fechas
    """
    from django.utils import timezone

    if valor is None:
        return None
    if isinstance(valor, str):
        try:
            valor = datetime.fromisoformat(valor)
        except ValueError:
            return None
    elif isinstance(valor, date) and not isinstance(valor, datetime):
        valor = datetime(valor.year, valor.month, valor.day)
    if timezone.is_naive(valor):
        valor = timezone.make_aware(valor, timezone.get_default_timezone())
    return valor


def _dia(valor):
    """
    Trunca a medianoche.

    `moons_miningobservation.last_updated` tiene granularidad de DIA (todos los
    registros van a las 00:00). Comparar ese sello contra la hora exacta de
    llegada de la fractura (p.ej. 21:01) descarta el dia entero en silencio: en
    agosto-2026 se perdian 8.214.060 m3, justo el registro del 31 de julio.
    """
    if valor is None:
        return None
    return valor.replace(hour=0, minute=0, second=0, microsecond=0)


def _naive(valor):
    """Vuelta a naive local: los parametros de las SQL crudas van sin tz."""
    from django.utils import timezone
    if valor is None:
        return None
    return timezone.make_naive(valor) if timezone.is_aware(valor) else valor


SQL_FRACTURAS = """
    SELECT f.id, f.structure_id, f.arrival_time, it.name AS ore, fo.total_m3
    FROM moons_moonfrack f
    JOIN moons_frackore  fo ON fo.frack_id = f.id
    LEFT JOIN eve_sde_itemtype it ON it.id = fo.ore_id
    WHERE f.structure_id IN ({ids})
    ORDER BY f.arrival_time DESC
"""

SQL_MINADO_VENTANA = """
    SELECT it.name AS ore, ROUND(SUM(mo.quantity * it.volume), 2) AS m3
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype it ON it.id = mo.type_id
    WHERE mo.structure_id = %s
      AND mo.last_updated >= %s AND mo.last_updated < %s
    GROUP BY it.name
"""


def _base_ore(nombre, bases):
    """
    'Lavish Chromite' -> 'Chromite'. Se deriva del NOMBRE: una variante termina
    con el de su mineral base. Sin listas fijas de prefijos, que CCP anade
    variantes nuevas cada pocos anos.
    """
    if nombre in bases:
        return nombre
    for b in bases:
        if nombre.endswith(" " + b):
            return b
    return nombre


def _fracturas_por_estructura(structure_ids, inicio_periodo, fin_periodo):
    """
    {structure_id: [fractura, ...]} con el aprovechamiento por mineral.

    A cada fractura se le imputa lo minado entre SU llegada y la de la
    siguiente, no lo del mes natural: asi el porcentaje no depende de donde
    caiga el corte del periodo.

    OJO: el rendimiento de `moons_frackore` es la ESTIMACION de la notificacion
    por mineral BASE. Las variantes (Brimful, Lavish) se agrupan con su base,
    pero el reparto no es exacto y un mineral puede pasar del 100%.
    """
    from django.utils import timezone

    if not structure_ids:
        return {}

    ph = ",".join(["%s"] * len(set(structure_ids)))
    with connection.cursor() as cursor:
        cursor.execute(SQL_FRACTURAS.format(ids=ph), list(set(structure_ids)))
        filas = _fetchall(cursor)

    fracks = {}
    for r in filas:
        f = fracks.setdefault(int(r["id"]), {
            "id": int(r["id"]), "structure_id": int(r["structure_id"]),
            "arrival": _aware(r["arrival_time"]), "ores": {},
        })
        if r["ore"]:
            f["ores"][r["ore"]] = float(r["total_m3"] or 0)

    por_str = {}
    for f in fracks.values():
        por_str.setdefault(f["structure_id"], []).append(f)

    ahora  = timezone.now()
    inicio = _aware(inicio_periodo)
    tope   = _aware(fin_periodo) or ahora
    salida = {}

    for sid, lista in por_str.items():
        lista = [f for f in lista if f["arrival"]]
        lista.sort(key=lambda x: x["arrival"], reverse=True)
        out = []
        proxima = None
        for f in lista:                        # futuras: la mas cercana
            if f["arrival"] > ahora and (proxima is None or f["arrival"] < proxima):
                proxima = f["arrival"]

        llegadas = [f for f in lista if f["arrival"] <= tope]
        for i, f in enumerate(lista):
            if f["arrival"] > tope:
                continue                       # todavia no ha llegado
            # Por DIA, no por hora: ver _dia(). El dia de la llegada se imputa
            # entero a la fractura nueva; con sellos diarios no se puede afinar mas.
            desde = _dia(f["arrival"])
            hasta = _dia(lista[i - 1]["arrival"]) if i > 0 else ahora

            with connection.cursor() as cursor:
                cursor.execute(SQL_MINADO_VENTANA, [sid, _naive(desde), _naive(hasta)])
                minado_raw = {r["ore"]: float(r["m3"] or 0) for r in _fetchall(cursor)}

            bases = set(f["ores"].keys())
            minado = {}
            for nombre, m3 in minado_raw.items():
                b = _base_ore(nombre, bases)
                minado[b] = minado.get(b, 0.0) + m3

            detalle, td, tm = [], 0.0, 0.0
            for ore, disp in sorted(f["ores"].items(), key=lambda x: -x[1]):
                m = minado.get(ore, 0.0)
                td += disp
                tm += m
                detalle.append({
                    "ore": ore, "disponible": disp, "minado": m,
                    "perdido": max(disp - m, 0),
                    "pct": round(100 * m / disp, 1) if disp else 0,
                })

            # ¿su ventana de minado solapa el periodo seleccionado?
            en_periodo = bool(inicio and tope and desde < tope and hasta > inicio)
            desborda   = bool(inicio and tope and (desde < inicio or hasta > tope))

            out.append({
                "id": f["id"], "arrival": f["arrival"], "hasta": hasta,
                "detalle": detalle, "disponible": td, "minado": tm,
                "perdido": max(td - tm, 0),
                "pct": round(100 * tm / td, 1) if td else 0,
                "abierta": bool(llegadas and f["id"] == llegadas[0]["id"]),
                "en_periodo": en_periodo,
                "desborda": desborda,
            })
            if len(out) >= 4:
                break

        # Resumen para la fila plegada: solo las fracturas del periodo
        delp = [f for f in out if f["en_periodo"]] or out[:1]
        rd = sum(f["disponible"] for f in delp)
        rm = sum(f["minado"] for f in delp)
        ultima = llegadas[0]["arrival"] if llegadas else None
        salida[sid] = {
            "proxima": proxima,
            "ultima":  ultima,
            "dias_sin_fractura": round((ahora - ultima).total_seconds() / 86400, 1) if ultima else None,
            "lista":   out,
            "n":       len(delp),
            "fechas":  [f["arrival"] for f in delp],
            "disponible": rd,
            "minado":  rm,
            "perdido": max(rd - rm, 0),
            "pct":     round(100 * rm / rd, 1) if rd else 0,
        }
    return salida


def _build_chart_rekium(pilotos):
    """
    Barras apiladas: una barra por piloto, un segmento por mineral.

    Devuelve dos series con la MISMA estructura para poder alternar en el
    cliente sin recargar: `comp` (comprimidos adeudados, el criterio real del
    tax) y `unidades` (mineral extraido).
    """
    ores = sorted({o for p in pilotos for o in (p.get("contrato") or {}).get("detalle", {})})
    colores = {o: ORE_PALETTE[i % len(ORE_PALETTE)] for i, o in enumerate(ores)}

    series = {"comp": {}, "unidades": {}}
    for o in ores:
        for clave in series:
            series[clave][o] = []
        for p in pilotos:
            det = (p.get("contrato") or {}).get("detalle", {}).get(o, {})
            series["comp"][o].append(det.get("comp", 0))
            series["unidades"][o].append(det.get("unidades", 0))

    return {
        "labels":   [p["nombre"] for p in pilotos],
        "ores":     ores,
        "colors":   [colores[o] for o in ores],
        "comp":     [series["comp"][o] for o in ores],
        "unidades": [series["unidades"][o] for o in ores],
    }


@permission_required("koru_stats.moon_tax_access")
def moon_dashboard_v2(request):
    from .models import MoonTaxConfig, MoonTaxPayment
    from django.utils import timezone

    # Períodos disponibles en moons_miningobservation
    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_OBS_PERIODOS)
            periodos_raw = [row[0] for row in cursor.fetchall()]
    except Exception:
        periodos_raw = []

    periodos_datos = []
    for valor in periodos_raw:
        try:
            anio = int(valor[:4])
            mes  = int(valor[5:7])
            periodos_datos.append({
                "valor": valor,
                "label": date(anio, mes, 1).strftime("%B"),
                "anio":  anio,
                "mes":   mes,
            })
        except (ValueError, IndexError):
            continue

    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)

    # Si el período seleccionado no tiene datos, usar el más reciente
    if periodo_sel not in [p["valor"] for p in periodos_datos] and periodos_datos:
        periodo_sel = periodos_datos[0]["valor"]
        anio = int(periodo_sel[:4])
        mes  = int(periodo_sel[5:7])
        inicio, fin = _rango_mes(anio, mes)

    selector_ctx = _build_selector_context(periodos_datos, periodo_sel, anio)

    # Corp IDs de Rekium (de TrackedCorporation)
    corp_ids = _get_corp_ids()
    rekium_corp_id = corp_ids[0] if corp_ids else 98176563

    tax_config = MoonTaxConfig.objects.filter(is_active=True).first()
    rates = tax_config.rates_by_group if tax_config else {g: 0 for g in MOON_ORE_GROUPS}

    # Modo de valoración del ISK mostrado (solo informativo; el tax va por unidades)
    precio_modo, px_col = _precio_modo(request)

    resumen_tier, datos_piloto, detalle_ore, por_luna = [], [], [], []
    error = False

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_OBS_POR_LUNA.format(px=px_col), [inicio, fin])
            por_luna = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_obs_por_luna: %s", e)

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_OBS_RESUMEN.format(px=px_col), [inicio, fin])
            resumen_tier = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_obs_resumen: %s", e)
        error = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_OBS_POR_PILOTO.format(px=px_col), [rekium_corp_id, inicio, fin])
            datos_piloto = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_obs_piloto: %s", e)
        error = True

    try:
        with connection.cursor() as cursor:
            cursor.execute(SQL_MOON_OBS_DETALLE_ORE.format(px=px_col), [rekium_corp_id, inicio, fin])
            detalle_ore = _fetchall(cursor)
    except Exception as e:
        logger.error("koru_stats moon_obs_detalle: %s", e)
        error = True

    # Separar miembros (agrupados por main) y externos
    rekium   = {}  # key: main_char_id
    externos = {}  # key: alt_char_id

    for r in datos_piloto:
        gid  = int(r["group_id"])
        isk  = float(r["isk_estimado"] or 0)
        tasa = rates.get(gid, 0)
        tax  = isk * tasa

        if r["es_rekium"]:
            main_id   = r["main_char_id"]
            main_nombre = r["main_nombre"] or f"Unknown ({main_id})"
            alt_id    = r["alt_char_id"]
            alt_nombre = r["alt_nombre"] or f"Unknown ({alt_id})"

            if main_id not in rekium:
                rekium[main_id] = {
                    "nombre":    main_nombre,
                    "char_id":   r["main_char_id"],
                    "corp_id":   r["corp_id"],
                    "tiers":     {},
                    "alts":      {},
                    "total_isk": 0,
                    "total_tax": 0,
                }

            # Acumular por tier del main
            if gid not in rekium[main_id]["tiers"]:
                rekium[main_id]["tiers"][gid] = {
                    "tier":     MOON_ORE_GROUPS[gid],
                    "unidades": 0, "m3": 0, "isk": 0,
                    "tasa":     tasa * 100, "tax": 0,
                }
            rekium[main_id]["tiers"][gid]["unidades"] += int(r["unidades"])
            rekium[main_id]["tiers"][gid]["m3"]       += float(r["m3_total"] or 0)
            rekium[main_id]["tiers"][gid]["isk"]      += isk
            rekium[main_id]["tiers"][gid]["tax"]      += tax
            rekium[main_id]["total_isk"] += isk
            rekium[main_id]["total_tax"] += tax

            # Acumular por alt
            if alt_id not in rekium[main_id]["alts"]:
                rekium[main_id]["alts"][alt_id] = {
                    "nombre":    alt_nombre,
                    "char_id":   alt_id,
                    "es_main":   alt_id == main_id,
                    "tiers":     {},
                    "total_isk": 0,
                }
            if gid not in rekium[main_id]["alts"][alt_id]["tiers"]:
                rekium[main_id]["alts"][alt_id]["tiers"][gid] = {
                    "tier": MOON_ORE_GROUPS[gid], "unidades": 0, "isk": 0,
                }
            rekium[main_id]["alts"][alt_id]["tiers"][gid]["unidades"] += int(r["unidades"])
            rekium[main_id]["alts"][alt_id]["tiers"][gid]["isk"]      += isk
            rekium[main_id]["alts"][alt_id]["total_isk"]              += isk

        else:
            alt_id  = r["alt_char_id"]
            nombre  = r["alt_nombre"] or f"Unknown ({alt_id})"
            if alt_id not in externos:
                externos[alt_id] = {
                    "nombre":      nombre,
                    "char_id":     alt_id,
                    "corp_id":     r["corp_id"],
                    "corp_nombre": r["corp_nombre"] or "Unknown",
                    "tiers":       {},
                    "total_isk":   0,
                    "total_tax":   0,
                }
            if gid not in externos[alt_id]["tiers"]:
                externos[alt_id]["tiers"][gid] = {
                    "tier": MOON_ORE_GROUPS[gid], "unidades": 0, "isk": 0, "tasa": 0, "tax": 0,
                }
            externos[alt_id]["tiers"][gid]["unidades"] += int(r["unidades"])
            externos[alt_id]["tiers"][gid]["isk"]      += isk
            externos[alt_id]["total_isk"]              += isk

    rekium_list   = sorted(rekium.values(),   key=lambda x: x["total_tax"],  reverse=True)
    externos_list = sorted(externos.values(), key=lambda x: x["total_isk"], reverse=True)

    # Detalle ore por piloto
    detalle_por_piloto = {}
    for r in detalle_ore:
        cid = r["char_id"]
        if cid not in detalle_por_piloto:
            detalle_por_piloto[cid] = []
        detalle_por_piloto[cid].append(r)

    # Tax payments
    period_str = f"{anio}-{mes:02d}"
    if rekium_list and tax_config:
        for p in rekium_list:
            if p["total_tax"] > 0:
                # Intentar resolver main character
                MoonTaxPayment.objects.update_or_create(
                    character_id=p["char_id"],
                    period=period_str,
                    defaults={
                        "character_name": p["nombre"],
                        "isk_owed":       round(p["total_tax"], 2),
                    }
                )

    payments = {
        p.character_id: p
        for p in MoonTaxPayment.objects.filter(period=period_str)
    }

    for p in rekium_list:
        pmt = payments.get(p["char_id"])
        p["is_paid"]    = pmt.is_paid if pmt else False
        p["paid_by"]    = pmt.paid_by.username if (pmt and pmt.paid_by) else None
        p["paid_at"]    = pmt.paid_at if pmt else None
        p["payment_id"] = pmt.id if pmt else None
        p["notes"]      = pmt.notes if pmt else ""
        # Contrato con todos los ores de todos los alts del main
        todos_ores = []
        for alt_id in p["alts"]:
            todos_ores.extend(detalle_por_piloto.get(alt_id, []))
        p["contrato"] = _generar_contrato_comprimidos(
            p["nombre"], todos_ores, rates, period_str
        )

    # KPIs. El tax va por UNIDADES de mineral: los comprimidos mandan y el ISK
    # es el complemento. (El mineral lunar comprime 1:1, ver COMPRESION_LUNAR.)
    total_unidades_moon = sum(int(r["unidades"] or 0) for r in resumen_tier)
    total_m3_moon       = sum(float(r["m3_total"] or 0) for r in resumen_tier)
    total_isk_moon      = sum(float(r["isk_estimado"] or 0) for r in resumen_tier)

    # Comprimidos adeudados por tier, para la tabla y el donut
    for r in resumen_tier:
        tasa = rates.get(int(r["group_id"]), 0)
        r["tasa_pct"]    = round(tasa * 100, 2)
        r["comprimidos"] = int(round(int(r["unidades"] or 0) * tasa / COMPRESION_LUNAR))

    def _comp(p):
        return (p.get("contrato") or {}).get("total_comp", 0)

    # Reordenar por comprimidos: es el criterio real del tax, no el ISK
    rekium_list.sort(key=lambda p: (-_comp(p), -p["total_tax"]))

    total_comp_mes       = sum(_comp(p) for p in rekium_list)
    total_comp_pagado    = sum(_comp(p) for p in rekium_list if p["is_paid"])
    total_comp_pendiente = total_comp_mes - total_comp_pagado

    total_tax_mes   = sum(p["total_tax"] for p in rekium_list)
    total_pagado    = sum(p["total_tax"] for p in rekium_list if p["is_paid"])
    total_pendiente = total_tax_mes - total_pagado
    total_isk_ext   = sum(p["total_isk"] for p in externos_list)

    context = {
        "mes":               date(anio, mes, 1).strftime("%B %Y"),
        **selector_ctx,
        "tax_config":        tax_config,
        "resumen_tier":      resumen_tier,
        "rekium_list":       rekium_list,
        "externos_list":     externos_list,
        "detalle_por_piloto": detalle_por_piloto,
        "total_isk_moon":    total_isk_moon,
        "total_unidades_moon":  total_unidades_moon,
        "total_m3_moon":        total_m3_moon,
        "total_comp_mes":       total_comp_mes,
        "total_comp_pagado":    total_comp_pagado,
        "total_comp_pendiente": total_comp_pendiente,
        "total_tax_mes":     total_tax_mes,
        "total_pagado":      total_pagado,
        "total_pendiente":   total_pendiente,
        "total_isk_ext":     total_isk_ext,
        "por_luna":          por_luna,
        "fracturas":         _fracturas_por_estructura(
                                 [r.get("structure_id") for r in por_luna if r.get("structure_id")],
                                 inicio, fin),
        "moon_ore_groups":   MOON_ORE_GROUPS,
        "moon_ore_colors":   MOON_ORE_COLORS,
        "can_manage_tax":    request.user.has_perm("koru_stats.moon_tax_admin"),
        "precio_modo":       precio_modo,
        "precio_label":      PRECIO_MODOS[precio_modo][1],
        "precio_modos":      [
            {"clave": k, "label": v[1], "help": v[2], "activo": k == precio_modo}
            for k, v in PRECIO_MODOS.items()
        ],
        "chart_tier": _to_json({
            "labels": [MOON_ORE_GROUPS[int(r["group_id"])] for r in resumen_tier],
            "data":   [int(r["unidades"] or 0) for r in resumen_tier],
            "isk":    [float(r["isk_estimado"] or 0) for r in resumen_tier],
            "colors": [MOON_ORE_COLORS[int(r["group_id"])] for r in resumen_tier],
        }),
        "chart_rekium": _to_json(_build_chart_rekium(rekium_list[:10])),
    }
    return render(request, "koru_stats/moon_dashboard_v2.html", context)

SQL_MOON_OBS_POR_LUNA = """
    SELECT
        COALESCE(mn.name, el.location_name,
                 CONCAT('Structure ', mo.structure_id))                   AS luna,
        mo.structure_id,
        COUNT(DISTINCT mo.character_id)                                    AS mineros,
        SUM(mo.quantity)                                                   AS unidades,
        ROUND(SUM(mo.quantity * it.volume), 2)                             AS m3_total,
        ROUND(SUM(mo.quantity * COALESCE(omp.{px}, 0)), 2)        AS isk_estimado
    FROM moons_miningobservation mo
    LEFT JOIN corptools_mapsystemmoon    mn  ON mn.moon_id      = mo.moon_id
    LEFT JOIN corptools_evelocation      el  ON el.location_id  = mo.structure_id
    JOIN eve_sde_itemtype               it  ON it.id            = mo.type_id
    JOIN eve_sde_itemgroup              ig  ON ig.id            = it.group_id
    LEFT JOIN koru_stats_oremarketprice omp ON omp.type_id = mo.type_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND mo.last_updated >= %s AND mo.last_updated < %s
    GROUP BY mo.structure_id, mn.name, el.location_name
    ORDER BY isk_estimado DESC
"""


# ---------------------------------------------------------------------------
# Tendencias históricas — últimos 6 meses
# ---------------------------------------------------------------------------

SQL_TENDENCIAS_MINERIA = """
    SELECT
        DATE_FORMAT(ml.date, '%%Y-%%m') AS periodo,
        SUM(ml.quantity) AS unidades,
        ROUND(SUM(ml.quantity * COALESCE(omp.price_raw, 0)), 2) AS isk_mineria
    FROM corptools_characterminingledger ml
    JOIN corptools_characteraudit          cau ON cau.id          = ml.character_id
    JOIN eveonline_evecharacter            ec  ON ec.id           = cau.character_id
    LEFT JOIN koru_stats_oremarketprice   omp ON omp.type_id = ml.type_name_id
    WHERE ml.date >= DATE_SUB(CURDATE(), INTERVAL 6 MONTH)
      AND ec.corporation_id IN ({placeholders})
    GROUP BY DATE_FORMAT(ml.date, '%%Y-%%m')
    ORDER BY periodo ASC
"""

SQL_TENDENCIAS_BOUNTIES = """
    SELECT
        DATE_FORMAT(wj.date, '%%Y-%%m') AS periodo,
        ROUND(SUM(wj.amount), 2) AS isk_bounties
    FROM corptools_corporationwalletjournalentry wj
    WHERE wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
      AND wj.amount > 0
      AND wj.date >= DATE_SUB(CURDATE(), INTERVAL 6 MONTH)
    GROUP BY DATE_FORMAT(wj.date, '%%Y-%%m')
    ORDER BY periodo ASC
"""


# ---------------------------------------------------------------------------
# Corp — Ingresos y Gastos por categoría
# ---------------------------------------------------------------------------

CORP_INCOME_CATEGORIES = {
    "Bounties y ESS":    ["bounty_prizes", "ess_escrow_transfer"],
    "Recompensas":       ["daily_goal_payouts", "corporate_reward_payout", "project_discovery_reward", "agent_mission_reward", "agent_mission_time_bonus_reward", "freelance_jobs_reward"],
    "Movimientos de Wallet": ["player_donation"],
    "Mercado":           ["market_transaction", "market_escrow", "reprocessing_tax"],
    "Tax Industria":     ["industry_job_tax"],
    "Contratos":         ["contract_price_payment_corp"],
    "Clones":            ["jump_clone_activation_fee", "jump_clone_installation_fee"],
    "Wallet Corp":       ["corporation_account_withdrawal"],
}

CORP_EXPENSE_CATEGORIES = {
    "Retiradas Wallet":  ["corporation_account_withdrawal"],
    "Oficinas":          ["office_rental_fee"],
    "Industria":         ["manufacturing", "reaction", "copying"],
    "Mercado":           ["market_escrow", "contract_brokers_fee_corp", "brokers_fee", "transaction_tax"],
    "Alianza":           ["alliance_maintainance_fee"],
    "Contratos":         ["contract_price_payment_corp"],
}

PERSONAL_INCOME_CATEGORIES = {
    "Bounties y ESS":    ["bounty_prizes", "ess_escrow_transfer"],
    "Mercado":           ["market_transaction", "contract_price", "market_escrow"],
    "Movimientos de Wallet": ["player_donation"],
    "Misiones":          ["agent_mission_reward", "agent_mission_time_bonus_reward"],
    "Recompensas":       ["daily_goal_payouts", "corporate_reward_payout", "project_discovery_reward"],
    "Industria":         ["manufacturing"],
    "Seguros":           ["insurance"],
}

PERSONAL_EXPENSE_CATEGORIES = {
    "Impuestos Mercado": ["transaction_tax", "brokers_fee", "market_provider_tax"],
    "Industria":         ["manufacturing", "industry_job_tax"],
    "Planetaria":        ["planetary_export_tax", "planetary_import_tax", "planetary_construction"],
    "Contratos":         ["contract_brokers_fee", "contract_price"],
    "Skills":            ["skill_purchase"],
    "Viajes":            ["structure_gate_jump", "jump_clone_activation_fee"],
    "Donaciones":        ["player_donation"],
    "Seguros":           ["insurance"],
}


def _build_corp_wallet_by_category(inicio, fin, only_income=True):
    """Agrupa el wallet de corp por categoría de ref_type."""
    sign = "> 0" if only_income else "< 0"
    sql = f"""
        SELECT ref_type,
               ROUND(SUM(amount), 2) AS total
        FROM corptools_corporationwalletjournalentry
        WHERE date >= %s AND date < %s
          AND amount {sign}
        GROUP BY ref_type
        ORDER BY ABS(SUM(amount)) DESC
    """
    return sql, [inicio, fin]


def _build_personal_wallet_by_category(corp_ids, inicio, fin, only_income=True):
    """Agrupa el wallet personal por categoría filtrando por miembros de corp."""
    placeholders = ",".join(["%s"] * len(corp_ids))
    sign = "> 0" if only_income else "< 0"
    sql = f"""
        SELECT wj.ref_type,
               ROUND(SUM(wj.amount), 2) AS total
        FROM corptools_characterwalletjournalentry wj
        JOIN corptools_characteraudit          cau     ON cau.id          = wj.character_id
        JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id
        JOIN authentication_characterownership co      ON co.character_id = ec.id
        JOIN authentication_userprofile        up      ON up.user_id      = co.user_id
        JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id
        JOIN alumni_charactercorporationhistory h
            ON h.character_id = up.main_character_id
            AND h.corporation_id IN ({placeholders})
            AND h.start_date < %s
        LEFT JOIN alumni_charactercorporationhistory next_h
            ON next_h.character_id = h.character_id
            AND next_h.record_id = (
                SELECT MIN(record_id) FROM alumni_charactercorporationhistory
                WHERE character_id = h.character_id AND record_id > h.record_id
            )
        WHERE wj.date >= %s AND wj.date < %s
          AND wj.amount {sign}
          AND (next_h.start_date IS NULL OR next_h.start_date >= %s)
        GROUP BY wj.ref_type
        ORDER BY ABS(SUM(wj.amount)) DESC
    """
    return sql, corp_ids + [fin, inicio, fin, inicio]


def _categorize_wallet(rows, categories, only_income=True):
    """Agrupa filas de ref_type en categorías definidas."""
    # Mapa ref_type → total
    by_type = {r["ref_type"]: abs(float(r["total"] or 0)) for r in rows}

    result = []
    used = set()
    for cat_name, ref_types in categories.items():
        total = sum(by_type.get(rt, 0) for rt in ref_types)
        if total > 0:
            result.append({
                "categoria": cat_name,
                "total":     round(total, 2),
                "detalle":   [
                    {"ref_type": rt, "total": by_type[rt]}
                    for rt in ref_types if rt in by_type and by_type[rt] > 0
                ]
            })
            used.update(ref_types)

    # Otros — ref_types no categorizados
    # Otros — ref_types no categorizados
    otros = sum(v for k, v in by_type.items() if k not in used)
    if otros > 0:
        result.append({
            "categoria": "Otros",
            "total":     round(otros, 2),
            "detalle":   [
                {"ref_type": k, "total": v}
                for k, v in by_type.items() if k not in used
            ]
        })

    return sorted(result, key=lambda x: x["total"], reverse=True)


# ---------------------------------------------------------------------------
# Panel PvP / FC — requiere permiso pvp_access o fc_access
# ---------------------------------------------------------------------------

@permission_required("koru_stats.pvp_access")
def pvp_dashboard(request):
    """
    Dashboard PvP detallado. Disponible para usuarios con pvp_access (o fc_access).
    Muestra: top killers, ISK efficiency ranking, tendencia histórica.
    """
    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    periodos_datos = _get_periodos_con_datos("pvp")
    selector_ctx   = _build_selector_context(periodos_datos, periodo_sel, anio)
    corp_ids   = _get_corp_ids()
    corp_names = list(TrackedCorporation.objects.filter(is_active=True).values_list("corporation_name", flat=True))

    # Top killers por ISK destroyed
    top_isk_destroyed  = []
    top_ships_killed   = []
    top_efficiency     = []
    top_participations = []
    top_solo           = []
    top_damage         = []
    pvp_tendencia      = []
    error_pvp          = False

    if mes == 1:
        period_ant = f"{anio - 1}-12"
    else:
        period_ant = f"{anio}-{mes - 1:02d}"

    try:
        # Top por ISK destroyed
        top_isk_destroyed = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids)
            .order_by("-isk_destroyed")[:15]
            .values("main_character_name", "main_character_id",
                    "ships_destroyed", "ships_lost", "isk_destroyed", "isk_lost")
        )
        for r in top_isk_destroyed:
            total = float(r["isk_destroyed"] or 0) + float(r["isk_lost"] or 0)
            r["isk_efficiency"] = round(float(r["isk_destroyed"] or 0) / total * 100, 1) if total else 0.0
            r["isk_destroyed"]  = float(r["isk_destroyed"] or 0)
            r["isk_lost"]       = float(r["isk_lost"] or 0)

        # Top por ships killed
        top_ships_killed = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids)
            .order_by("-ships_destroyed")[:15]
            .values("main_character_name", "main_character_id",
                    "ships_destroyed", "ships_lost", "isk_destroyed")
        )
        for r in top_ships_killed:
            r["isk_destroyed"] = float(r["isk_destroyed"] or 0)

        # Top por final blows (tiros de gracia)
        top_final_blows = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids, final_blows__gt=0)
            .order_by("-final_blows")[:15]
            .values("main_character_name", "main_character_id",
                    "final_blows", "participations", "solo_kills", "ships_destroyed")
        )

        # Top ISK efficiency (mínimo 5 kills para contar)
        top_efficiency = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids,
                    ships_destroyed__gte=5)
            .order_by("-isk_destroyed")
        )
        eff_list = []
        for r in top_efficiency:
            total = r.isk_destroyed + r.isk_lost
            eff_pct = round(float(r.isk_destroyed) / float(total) * 100, 1) if total else 0.0
            eff_list.append({
                "main_character_name": r.main_character_name,
                "main_character_id":   r.main_character_id,
                "eff_pct":             eff_pct,
                "ships_destroyed":     r.ships_destroyed,
                "isk_destroyed":       float(r.isk_destroyed),
                "isk_lost":            float(r.isk_lost),
            })
        eff_list.sort(key=lambda r: r["eff_pct"], reverse=True)
        top_efficiency = eff_list[:10]

        # Top por participaciones
        top_participations = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids, participations__gt=0)
            .order_by("-participations")[:15]
            .values("main_character_name", "main_character_id",
                    "participations", "ships_destroyed", "final_blows", "solo_kills")
        )

        # Top por solo kills
        top_solo = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids, solo_kills__gt=0)
            .order_by("-solo_kills")[:15]
            .values("main_character_name", "main_character_id",
                    "solo_kills", "ships_destroyed", "isk_destroyed")
        )
        for r in top_solo:
            r["isk_destroyed"] = float(r["isk_destroyed"] or 0)

        # Top por daño infligido
        top_damage = list(
            CharacterMonthlyPvp.objects
            .filter(period=periodo_sel, corporation_id__in=corp_ids, damage_dealt__gt=0)
            .order_by("-damage_dealt")[:15]
            .values("main_character_name", "main_character_id",
                    "damage_dealt", "participations", "top_damage_kills", "final_blows")
        )
        for r in top_damage:
            r["damage_dealt"] = int(r["damage_dealt"] or 0)

        # Tendencia mensual agregada de la corp
        pvp_tendencia = _summary_pvp_tendencias(corp_ids)

    except Exception as e:
        logger.error("koru_stats pvp_dashboard: %s", e)
        error_pvp = True

    # Totales del mes (agregado directo de DB)
    totals = {}
    try:
        agg = (CharacterMonthlyPvp.objects
               .filter(period=periodo_sel, corporation_id__in=corp_ids)
               .aggregate(
                   k=Sum("ships_destroyed"), d=Sum("ships_lost"),
                   id=Sum("isk_destroyed"),  il=Sum("isk_lost"),
                   pa=Sum("participations"), so=Sum("solo_kills"),
                   fb=Sum("final_blows"),
               ))
        total_isk_all = float(agg["id"] or 0) + float(agg["il"] or 0)
        totals = {
            "total_kills":          int(agg["k"]  or 0),
            "total_deaths":         int(agg["d"]  or 0),
            "total_isk_destroyed":  float(agg["id"] or 0),
            "total_isk_lost":       float(agg["il"] or 0),
            "total_participations": int(agg["pa"] or 0),
            "total_solo_kills":     int(agg["so"] or 0),
            "total_final_blows":    int(agg["fb"] or 0),
            "corp_efficiency":      round(float(agg["id"] or 0) / total_isk_all * 100, 1) if total_isk_all else 0.0,
        }
    except Exception:
        pass

    # Kill feed paginado + top enemigos
    KF_PAGE_SIZE = 25
    kf_page      = max(1, int(request.GET.get("kf_page", 1)))
    kill_feed    = []
    top_enemies  = {"corps": [], "pilotos": []}
    kf_has_next  = False
    kf_has_prev  = kf_page > 1
    try:
        char_ids = list(_get_corp_main_char_ids(corp_ids))
        if char_ids:
            qs_feed = (CharacterKillRecord.objects
                       .filter(main_character_id__in=char_ids, period=periodo_sel)
                       .order_by("-kill_date", "-killmail_id"))
            offset      = (kf_page - 1) * KF_PAGE_SIZE
            kill_feed   = list(qs_feed[offset:offset + KF_PAGE_SIZE + 1].values(
                "killmail_id", "main_character_name", "main_character_id",
                "is_loss", "ship_type_id", "ship_name", "value_isk",
                "kill_date", "final_blow", "solo",
                "enemy_char_name", "enemy_corp_name",
            ))
            kf_has_next = len(kill_feed) > KF_PAGE_SIZE
            kill_feed   = kill_feed[:KF_PAGE_SIZE]
    except Exception as e:
        logger.error("koru_stats pvp kill_feed: %s", e)
    try:
        top_enemies = _summary_top_enemies(corp_ids, periodo_sel)
    except Exception as e:
        logger.error("koru_stats pvp top_enemies: %s", e)

    # Tab Actividad
    daily_activity  = []
    hourly_activity = []
    try:
        daily_activity  = _pvp_daily_activity(corp_ids, periodo_sel)
        hourly_activity = _pvp_hourly_activity(corp_ids, periodo_sel)
    except Exception as e:
        logger.error("koru_stats pvp activity: %s", e)

    # Tab Piloto
    pilot_list  = []
    pilot_stats = None
    pilot_name  = (request.GET.get("pilot") or request.GET.get("piloto") or "").strip()
    try:
        pilot_list = _pvp_pilot_list(corp_ids)
    except Exception as e:
        logger.error("koru_stats pvp pilot_list: %s", e)
    if pilot_name:
        try:
            match = next((p for p in pilot_list
                          if p["main_character_name"].lower() == pilot_name.lower()), None)
            if match:
                pilot_stats = _pvp_pilot_stats(match["main_character_id"])
                pilot_stats["name"] = match["main_character_name"]
                pilot_stats["char_id"] = match["main_character_id"]
        except Exception as e:
            logger.error("koru_stats pvp pilot_stats: %s", e)

    context = {
        "mes":                date(anio, mes, 1).strftime("%B %Y"),
        "periodo_sel":        periodo_sel,
        **selector_ctx,
        "corp_names":         corp_names,
        "kill_feed":          kill_feed,
        "top_enemies":        top_enemies,
        "kf_page":            kf_page,
        "kf_has_next":        kf_has_next,
        "kf_has_prev":        kf_has_prev,
        "daily_activity":     daily_activity,
        "hourly_activity":    hourly_activity,
        "pilot_list":         pilot_list,
        "pilot_stats":        pilot_stats,
        "pilot_name":         pilot_name,
        "chart_daily": _to_json({
            "labels": [r["date"] for r in daily_activity],
            "kills":  [r["kills"]  for r in daily_activity],
            "losses": [r["losses"] for r in daily_activity],
        }),
        "chart_hourly": _to_json({
            "labels": [f"{h:02d}:00" for h in range(24)],
            "kills":  [hourly_activity[h]["kills"]  if len(hourly_activity) == 24 else 0 for h in range(24)],
            "losses": [hourly_activity[h]["losses"] if len(hourly_activity) == 24 else 0 for h in range(24)],
        }),
        "chart_pilot_monthly": _to_json({
            "labels":  [r["period"] for r in (pilot_stats["monthly"] if pilot_stats else [])],
            "kills":   [int(r["ships_destroyed"] or 0) for r in (pilot_stats["monthly"] if pilot_stats else [])],
            "losses":  [int(r["ships_lost"] or 0) for r in (pilot_stats["monthly"] if pilot_stats else [])],
        }),
        "top_isk_destroyed":  top_isk_destroyed,
        "top_ships_killed":   top_ships_killed,
        "top_final_blows":    top_final_blows,
        "top_ships_killed":   top_ships_killed,
        "top_efficiency":     top_efficiency,
        "top_participations": top_participations,
        "top_solo":           top_solo,
        "top_damage":         top_damage,
        "pvp_tendencia":      pvp_tendencia,
        "totals":             totals,
        "error_pvp":          error_pvp,
        "is_fc":              request.user.has_perm("koru_stats.fc_access"),
        "chart_top_isk": _to_json({
            "labels": [r["main_character_name"] for r in top_isk_destroyed[:10]],
            "data":   [r["isk_destroyed"] for r in top_isk_destroyed[:10]],
        }),
        "chart_top_participations": _to_json({
            "labels": [r["main_character_name"] for r in top_participations[:10]],
            "data":   [int(r["participations"] or 0) for r in top_participations[:10]],
        }),
        "chart_tendencia_pvp": _to_json({
            "labels":          [r["period"] for r in pvp_tendencia],
            "isk_destroyed":   [float(r["total_isk_destroyed"] or 0) for r in pvp_tendencia],
            "isk_lost":        [float(r["total_isk_lost"] or 0) for r in pvp_tendencia],
            "ships_destroyed": [int(r["total_ships_destroyed"] or 0) for r in pvp_tendencia],
            "ships_lost":      [int(r["total_ships_lost"] or 0) for r in pvp_tendencia],
            "participations":  [int(r["total_participations"] or 0) for r in pvp_tendencia],
            "solo_kills":      [int(r["total_solo_kills"] or 0) for r in pvp_tendencia],
        }),
    }
    return render(request, "koru_stats/pvp_dashboard.html", context)



# ---------------------------------------------------------------------------
# Kill feed corp + Top enemigos
# ---------------------------------------------------------------------------

def _get_corp_main_char_ids(corp_ids):
    """Devuelve set de main_character_id para miembros de las corps dadas."""
    if not corp_ids:
        return set()
    ph = ",".join(["%s"] * len(corp_ids))
    sql = (
        "SELECT DISTINCT main_ec.character_id"
        " FROM eveonline_evecharacter          ec"
        " JOIN authentication_characterownership co      ON co.character_id = ec.id"
        " JOIN authentication_userprofile        up      ON up.user_id      = co.user_id"
        " JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id"
        " WHERE ec.corporation_id IN (" + ph + ")"
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, corp_ids)
            return {row[0] for row in cursor.fetchall()}
    except Exception as exc:
        logger.error("koru _get_corp_main_char_ids: %s", exc)
        return set()


def _corp_kill_feed(corp_ids, limit=50):
    """Ultimos kills y losses de todos los miembros de la corp."""
    char_ids = list(_get_corp_main_char_ids(corp_ids))
    if not char_ids:
        return []
    return list(
        CharacterKillRecord.objects
        .filter(main_character_id__in=char_ids)
        .order_by("-kill_date", "-killmail_id")
        .values(
            "killmail_id", "main_character_name", "main_character_id",
            "is_loss", "ship_type_id", "ship_name", "value_isk",
            "kill_date", "final_blow", "solo",
            "enemy_char_name", "enemy_corp_name",
        )[:limit]
    )


def _summary_top_enemies(corp_ids, period, limit=10):
    """Top corps y pilotos enemigos que mas kills tienen contra nuestra corp."""
    from django.db.models import Count, Sum as DjSum
    char_ids = list(_get_corp_main_char_ids(corp_ids))
    if not char_ids:
        return {"corps": [], "pilotos": []}

    qs_base = CharacterKillRecord.objects.filter(
        main_character_id__in=char_ids,
        is_loss=True,
        period=period,
    )

    top_corps = list(
        qs_base
        .exclude(enemy_corp_id__isnull=True)
        .values("enemy_corp_id", "enemy_corp_name")
        .annotate(kills=Count("killmail_id"), isk_destruido=DjSum("value_isk"))
        .order_by("-kills")[:limit]
    )
    top_pilotos = list(
        qs_base
        .exclude(enemy_char_id__isnull=True)
        .values("enemy_char_id", "enemy_char_name")
        .annotate(kills=Count("killmail_id"), isk_destruido=DjSum("value_isk"))
        .order_by("-kills")[:limit]
    )
    return {"corps": top_corps, "pilotos": top_pilotos}


# ---------------------------------------------------------------------------
# Export CSV
# ---------------------------------------------------------------------------

import csv as _csv
from django.http import HttpResponse as _HttpResponse


# ⚠ El CSV lleva LOS MISMOS DATOS que su pantalla, asi que pide EL MISMO
# permiso. Sin esto el permiso se saltaba usando la URL de al lado: la pantalla
# exigia su permiso y el export, pegado a ella, solo pedia estar logueado.
@login_required
@permission_required("koru_stats.basic_access")
def export_csv_summary(request):
    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    corp_ids = _get_active_corp_ids()
    qs = (CharacterMonthlySummary.objects
          .filter(period=periodo_sel, corporation_id__in=corp_ids)
          .order_by("-mining_isk"))

    response = _HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="resumen_{periodo_sel}.csv"'
    response.write("\ufeff")
    writer = _csv.writer(response)
    writer.writerow([
        "Piloto", "Corp ID", "Periodo",
        "Mining ISK Raw", "Mining ISK Compressed", "Mining ISK Reprocessed",
        "Mining m3", "Mining Unidades",
        "Bounties ISK", "ESS ISK",
    ])
    for r in qs:
        writer.writerow([
            r.main_character_name, r.corporation_id, r.period,
            round(float(r.mining_isk or 0), 0),
            round(float(r.mining_isk_compressed or 0), 0),
            round(float(r.mining_isk_reprocessed or 0), 0),
            round(float(r.mining_m3 or 0), 2),
            r.mining_units or 0,
            round(float(r.bounty_isk or 0), 0),
            round(float(r.ess_isk or 0), 0),
        ])
    return response


# ⚠ El CSV lleva LOS MISMOS DATOS que su pantalla, asi que pide EL MISMO
# permiso. Sin esto el permiso se saltaba usando la URL de al lado: la pantalla
# exigia su permiso y el export, pegado a ella, solo pedia estar logueado.
@login_required
@permission_required("koru_stats.pvp_access")
def export_csv_pvp(request):
    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    corp_ids = _get_active_corp_ids()
    qs = (CharacterMonthlyPvp.objects
          .filter(period=periodo_sel, corporation_id__in=corp_ids)
          .order_by("-isk_destroyed"))

    response = _HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="pvp_{periodo_sel}.csv"'
    response.write("\ufeff")
    writer = _csv.writer(response)
    writer.writerow([
        "Piloto", "Corp ID", "Periodo",
        "Ships Destroyed", "Ships Lost",
        "ISK Destroyed", "ISK Lost", "ISK Efficiency %",
        "Final Blows", "Participations", "Solo Kills",
        "Top Damage Kills", "Damage Dealt",
    ])
    for r in qs:
        writer.writerow([
            r.main_character_name, r.corporation_id, r.period,
            r.ships_destroyed or 0, r.ships_lost or 0,
            round(float(r.isk_destroyed or 0), 0),
            round(float(r.isk_lost or 0), 0),
            round(r.isk_efficiency, 1),
            r.final_blows or 0, r.participations or 0, r.solo_kills or 0,
            r.top_damage_kills or 0,
            round(float(r.damage_dealt or 0), 0),
        ])
    return response


# ⚠ El CSV lleva LOS MISMOS DATOS que su pantalla, asi que pide EL MISMO
# permiso. Sin esto el permiso se saltaba usando la URL de al lado: la pantalla
# exigia su permiso y el export, pegado a ella, solo pedia estar logueado.
@login_required
@permission_required("koru_stats.basic_access")
def export_csv_ore(request):
    mes, anio, inicio, fin, periodo_sel = _parse_periodo(request)
    corp_ids = _get_active_corp_ids()

    # Nombre de piloto desde summary (CharacterMonthlyOre no tiene main_character_name)
    name_map = dict(
        CharacterMonthlySummary.objects
        .filter(period=periodo_sel, corporation_id__in=corp_ids)
        .values_list("main_character_id", "main_character_name")
    )

    qs = (CharacterMonthlyOre.objects
          .filter(period=periodo_sel, corporation_id__in=corp_ids)
          .order_by("main_character_id", "type_name"))

    response = _HttpResponse(content_type="text/csv; charset=utf-8")
    response["Content-Disposition"] = f'attachment; filename="mining_detalle_{periodo_sel}.csv"'
    response.write("\ufeff")
    writer = _csv.writer(response)
    writer.writerow([
        "Piloto", "Corp ID", "Periodo",
        "Tipo Recurso", "Cantidad", "m3",
        "ISK Raw", "ISK Compressed", "ISK Reprocessed",
    ])
    for r in qs:
        writer.writerow([
            name_map.get(r.main_character_id, str(r.main_character_id)),
            r.corporation_id, r.period,
            r.type_name, r.quantity or 0,
            round(float(r.m3 or 0), 2),
            round(float(r.isk or 0), 0),
            round(float(r.isk_compressed or 0), 0),
            round(float(r.isk_reprocessed or 0), 0),
        ])
    return response


# ---------------------------------------------------------------------------
# Actividad PvP — datos para tab Actividad y tab Piloto
# ---------------------------------------------------------------------------

def _pvp_daily_activity(corp_ids, period):
    """Kills y losses por día del período para todos los miembros de la corp."""
    from django.db.models import Count
    char_ids = list(_get_corp_main_char_ids(corp_ids))
    if not char_ids:
        return []
    rows = (CharacterKillRecord.objects
            .filter(main_character_id__in=char_ids, period=period)
            .exclude(kill_date__isnull=True)
            .values("kill_date", "is_loss")
            .annotate(count=Count("killmail_id"))
            .order_by("kill_date"))
    # Pivotar: {date: {kills, losses}}
    pivot = {}
    for r in rows:
        d = str(r["kill_date"])
        if d not in pivot:
            pivot[d] = {"date": d, "kills": 0, "losses": 0}
        if r["is_loss"]:
            pivot[d]["losses"] += r["count"]
        else:
            pivot[d]["kills"] += r["count"]
    return sorted(pivot.values(), key=lambda x: x["date"])


def _pvp_hourly_activity(corp_ids, period):
    """Actividad total por hora EVE (0-23) para el período."""
    from django.db.models import Count
    char_ids = list(_get_corp_main_char_ids(corp_ids))
    if not char_ids:
        return [{"hour": h, "kills": 0, "losses": 0} for h in range(24)]
    rows = (CharacterKillRecord.objects
            .filter(main_character_id__in=char_ids, period=period)
            .exclude(kill_hour__isnull=True)
            .values("kill_hour", "is_loss")
            .annotate(count=Count("killmail_id")))
    pivot = {h: {"hour": h, "kills": 0, "losses": 0} for h in range(24)}
    for r in rows:
        h = r["kill_hour"]
        if h is not None and 0 <= h <= 23:
            if r["is_loss"]:
                pivot[h]["losses"] += r["count"]
            else:
                pivot[h]["kills"] += r["count"]
    return [pivot[h] for h in range(24)]


def _pvp_pilot_list(corp_ids):
    """Lista de pilotos (main chars) de la corp con datos PvP — para autocomplete.
    Usa CharacterKillRecord como fuente primaria (siempre tiene datos tras fetch_pvp).
    Fallback a CharacterMonthlyPvp si no hay kill records.
    """
    char_ids = list(_get_corp_main_char_ids(corp_ids))
    if not char_ids:
        return []
    # Fuente primaria: CharacterKillRecord (se rellena antes que los agregados)
    rows = list(
        CharacterKillRecord.objects
        .filter(main_character_id__in=char_ids)
        .exclude(main_character_name="")
        .values("main_character_id", "main_character_name")
        .distinct()
        .order_by("main_character_name")
    )
    if rows:
        # Dedup por main_character_id (puede haber duplicados con distinto nombre)
        seen = {}
        for r in rows:
            seen.setdefault(r["main_character_id"], r)
        return sorted(seen.values(), key=lambda x: x["main_character_name"])
    # Fallback
    return list(
        CharacterMonthlyPvp.objects
        .filter(corporation_id__in=corp_ids)
        .values("main_character_id", "main_character_name")
        .distinct()
        .order_by("main_character_name")
    )


def _pvp_pilot_stats(main_char_id, n_months=6):
    """Stats PvP de un piloto: resumen por mes + kill feed reciente."""
    from django.db.models import Sum as DjSum
    from datetime import datetime as dt
    hoy = dt.now()
    periods = []
    for i in range(n_months):
        m = hoy.month - i
        y = hoy.year
        if m <= 0:
            m += 12
            y -= 1
        periods.append(f"{y}-{m:02d}")

    monthly = list(
        CharacterMonthlyPvp.objects
        .filter(main_character_id=main_char_id, period__in=periods)
        .order_by("period")
        .values("period", "ships_destroyed", "ships_lost",
                "isk_destroyed", "isk_lost", "final_blows",
                "participations", "solo_kills")
    )

    totals = CharacterMonthlyPvp.objects.filter(
        main_character_id=main_char_id, period__in=periods
    ).aggregate(
        k=DjSum("ships_destroyed"), d=DjSum("ships_lost"),
        id=DjSum("isk_destroyed"),  il=DjSum("isk_lost"),
        fb=DjSum("final_blows"),    pa=DjSum("participations"),
        so=DjSum("solo_kills"),
    )
    total_isk = float(totals["id"] or 0) + float(totals["il"] or 0)
    summary = {
        "total_kills":    int(totals["k"]  or 0),
        "total_losses":   int(totals["d"]  or 0),
        "isk_destroyed":  float(totals["id"] or 0),
        "isk_lost":       float(totals["il"] or 0),
        "final_blows":    int(totals["fb"] or 0),
        "participations": int(totals["pa"] or 0),
        "solo_kills":     int(totals["so"] or 0),
        "isk_efficiency": round(float(totals["id"] or 0) / total_isk * 100, 1) if total_isk else 0.0,
    }

    feed = list(
        CharacterKillRecord.objects
        .filter(main_character_id=main_char_id, period__in=periods)
        .order_by("-kill_date", "-killmail_id")
        .values("killmail_id", "is_loss", "ship_type_id", "ship_name",
                "value_isk", "kill_date", "final_blow", "solo",
                "enemy_char_name", "enemy_corp_name")[:30]
    )

    return {"monthly": monthly, "summary": summary, "feed": feed}


# ---------------------------------------------------------------------------
# Auditor — dashboard (Fase 1: Tab Semáforo)
# ---------------------------------------------------------------------------

# Cuanto tiene que subir el riesgo para merecer una mirada. Por debajo de esto
# es ruido del propio calculo, y llenar la lista de gente que no ha hecho nada
# es la forma mas rapida de que nadie se la lea.
SALTO_MINIMO = 10
# Un piloto sin dato del mes pasado no tiene salto; si ademas aparece alto, se
# enseña como «nuevo», que es otra cosa.
SALTO_NUEVO_MINIMO = 30


@permission_required("koru_stats.auditor_access")
def auditor_dashboard(request):
    from .models import AuditorConfig, AuditorRiskScore, AuditorAlert

    periodos = list(
        AuditorRiskScore.objects.values_list("period", flat=True)
        .distinct().order_by("-period")
    )
    sel = request.GET.get("periodo", "")
    if sel not in periodos:
        sel = periodos[0] if periodos else _parse_periodo(request)[4]

    scores = list(AuditorRiskScore.objects.filter(period=sel).order_by("-risk_total"))

    DIMS = [
        ("score_pvp", "PvP"), ("score_ciclo", "Ciclo"), ("score_espias", "Espías"),
        ("score_fuga", "Fuga"), ("score_huecos", "Huecos"), ("score_financiero", "Financ."),
    ]
    rows = []
    dist = {"verde": 0, "amarillo": 0, "naranja": 0, "rojo": 0}
    for s in scores:
        dist[s.nivel] = dist.get(s.nivel, 0) + 1
        rows.append({
            "id": s.main_character_id,
            "name": s.main_character_name,
            "total": s.risk_total,
            "nivel": s.nivel,
            "dims": [getattr(s, f) for f, _ in DIMS],
            "detalle": s.detalle or {},
        })

    top = [{"name": r["name"], "total": r["total"], "nivel": r["nivel"]} for r in rows[:15]]

    # ★ QUIEN HA SUBIDO, QUE NO ES LO MISMO QUE QUIEN ESTA ALTO.
    # Ordenar por riesgo absoluto pone arriba siempre a la misma gente: quien
    # lleva cuatro meses en 70 ya se miro y se decidio. La noticia es el que
    # paso de 20 a 55 este mes — y ese, en una tabla ordenada por total,
    # aparece enterrado a media tabla.
    anterior = ""
    if sel in periodos:
        i = periodos.index(sel)
        if i + 1 < len(periodos):
            anterior = periodos[i + 1]      # `periodos` va de mas nuevo a mas viejo

    antes = {}
    if anterior:
        for a in AuditorRiskScore.objects.filter(period=anterior):
            antes[a.main_character_id] = a

    subidas = []
    for sc in scores:
        prev = antes.get(sc.main_character_id)
        if prev is None:
            # Sin dato del mes pasado no hay salto que medir. Si encima el
            # riesgo es alto, se marca como «nuevo»: es otra cosa, y hay que
            # poder distinguirla de una subida.
            if anterior and sc.risk_total >= SALTO_NUEVO_MINIMO:
                subidas.append({"id": sc.main_character_id, "name": sc.main_character_name,
                                "antes": None, "ahora": sc.risk_total, "delta": sc.risk_total,
                                "nivel": sc.nivel, "nuevo": True, "motivo": ""})
            continue

        delta = sc.risk_total - prev.risk_total
        if delta < SALTO_MINIMO:
            continue

        # Que dimension explica el salto. Sin esto el auditor ve «subio 35» y
        # tiene que abrir la ficha solo para saber por donde mirar.
        motivo, peor = "", 0
        for campo, etiqueta in DIMS:
            d = getattr(sc, campo) - getattr(prev, campo)
            if d > peor:
                motivo, peor = etiqueta, d
        subidas.append({"id": sc.main_character_id, "name": sc.main_character_name,
                        "antes": prev.risk_total, "ahora": sc.risk_total, "delta": delta,
                        "nivel": sc.nivel, "nuevo": False, "motivo": motivo})

    subidas.sort(key=lambda x: -x["delta"])

    for row in rows:
        prev = antes.get(row["id"])
        row["delta"] = (row["total"] - prev.risk_total) if prev else None

    cfg = AuditorConfig.objects.filter(tag="default").first()

    context = {
        "periodos": periodos,
        "periodo_sel": sel,
        "dim_labels": [l for _, l in DIMS],
        "rows": rows,
        "rows_json": _to_json(rows),
        "dim_labels_json": _to_json([l for _, l in DIMS]),
        "dist": dist,
        "dist_json": _to_json(dist),
        "top_json": _to_json(top),
        "total_miembros": len(rows),
        "modo_calibracion": cfg.modo_calibracion if cfg else True,
        "calibracion_hasta": cfg.calibracion_hasta if cfg else None,
        "alerts_abiertas": AuditorAlert.objects.filter(estado="abierta").count(),
        "subidas": subidas,
        "periodo_anterior": anterior,
        "en_rojo": dist.get("rojo", 0) + dist.get("naranja", 0),
    }
    return render(request, "koru_stats/auditor_dashboard.html", context)


# ---------------------------------------------------------------------------
# Auditor — Ficha de auditoría del piloto (Fase 3)
# ---------------------------------------------------------------------------

@permission_required("koru_stats.auditor_access")
def auditor_pilot(request, main_id):
    return _auditor_pilot(request, main_id)


def _nivel_dim(score):
    return "rojo" if score >= 70 else "naranja" if score >= 40 else "amarillo" if score >= 15 else "verde"


def _auditor_porque(latest):
    """Una tarjeta por dimension: nota, color y la frase que la explica."""
    if not latest:
        return []
    d = latest.detalle or {}
    actual = d.get("_periodo_actual") is not False
    millones = lambda v: f"{(v or 0) / 1e6:,.0f} M".replace(",", ".")
    out = []

    def add(clave, nombre, icono, score, texto):
        out.append({"clave": clave, "nombre": nombre, "icono": icono, "score": int(score or 0),
                    "nivel": _nivel_dim(int(score or 0)), "texto": texto})

    # PvP
    a, b, p = d.get("awox_kills", 0), d.get("blue_kills", 0), d.get("awox_pods", 0)
    if a or b:
        partes = []
        if a: partes.append(f"{a} nave(s) de los nuestros")
        if b: partes.append(f"{b} de blues")
        txt = "Awox: " + " y ".join(partes) + "."
        if p: txt += f" Y {p} pod(s), que no puntúan."
    elif d.get("isk_efficiency") is not None:
        txt = f"Eficiencia {d['isk_efficiency']}% con {d.get('ships_lost', '?')} naves perdidas."
        if p: txt += f" {p} pod(s) de los nuestros, no puntúan."
    else:
        txt = "Sin actividad PvP relevante."
    add("pvp", "PvP", "fa-crosshairs", latest.score_pvp, txt)

    # Espías
    if (d.get("losses") or 0) >= 3 and d.get("top_enemy_losses"):
        txt = (f"{d['losses']} pérdidas, {d['top_enemy_losses']} ante "
               f"{d.get('top_enemy_corp_name') or 'la misma corp'}.")
        if d.get("cuota_corp_top") is not None:
            txt += f" Al resto de la corp le pasa en el {d['cuota_corp_top']}% de sus pérdidas."
    else:
        txt = f"{d.get('losses') or 0} pérdidas; hacen falta 3 para valorar."
    add("espias", "Espías", "fa-user-secret", latest.score_espias, txt)

    # Financiero
    partes = []
    if d.get("donacion_externa"):
        partes.append(f"Donó {millones(d['donacion_externa'])} a gente de fuera.")
    if d.get("caida_patrimonio_pct"):
        partes.append(f"Su patrimonio cayó un {d['caida_patrimonio_pct']}%.")
    add("financiero", "Dinero", "fa-coins", latest.score_financiero,
        " ".join(partes) or "Sin movimientos raros.")

    # Ciclo
    evs = d.get("eventos_ciclo") or []
    add("ciclo", "Ciclo", "fa-arrows-rotate", latest.score_ciclo,
        ("Eventos: " + ", ".join(evs) + ".") if evs else "Sin entradas ni salidas.")

    # Fuga y Huecos: solo el mes en curso
    if not actual:
        add("fuga", "Fuga", "fa-door-open", latest.score_fuga, "Solo se mide en el mes en curso.")
        add("huecos", "Huecos", "fa-eye-slash", latest.score_huecos, "Solo se mide en el mes en curso.")
    else:
        dl = d.get("dias_sin_login")
        add("fuga", "Fuga", "fa-door-open", latest.score_fuga,
            ("Sin dato de conexión." if dl is None else f"Última conexión hace {dl} días.")
            + " No suma al riesgo.")
        add("huecos", "Huecos", "fa-eye-slash", latest.score_huecos,
            f"{d.get('chars_ciegos') or 0} de {d.get('n_chars') or 0} personajes sin datos al día.")
    return out


def _auditor_pilot(request, main_id):
    from datetime import date, timedelta
    from django.db.models import Sum, Count, Q
    from .models import (AuditorConfig, AuditorRiskScore, AuditorAlert,
                         CharacterMonthlyPvp, CharacterKillRecord,
                         CharacterValueSnapshot, CharacterLifecycleEvent)
    main_id = int(main_id)

    # --- Personajes del piloto (main + alts) ---
    SQL_ALTS = (
        "FROM eveonline_evecharacter main_ec "
        "JOIN authentication_userprofile up ON up.main_character_id = main_ec.id "
        "JOIN authentication_characterownership co ON co.user_id = up.user_id "
        "JOIN eveonline_evecharacter ec ON ec.id = co.character_id ")
    with connection.cursor() as cur:
        cur.execute(
            "SELECT ec.character_id, ec.character_name, ec.corporation_id " + SQL_ALTS +
            "WHERE main_ec.character_id = %s ORDER BY (ec.character_id=%s) DESC, ec.character_name",
            [main_id, main_id])
        alts = _fetchall(cur)
    main_row = next((a for a in alts if a["character_id"] == main_id), (alts[0] if alts else None))
    main_name = main_row["character_name"] if main_row else f"#{main_id}"
    corp_id = main_row["corporation_id"] if main_row else 0
    corp_name, alli_id, alli_name = "", None, ""
    if corp_id:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT eci.corporation_name, eai.alliance_id, eai.alliance_name "
                "FROM eveonline_evecorporationinfo eci "
                "LEFT JOIN eveonline_eveallianceinfo eai ON eai.id = eci.alliance_id "
                "WHERE eci.corporation_id = %s",
                [corp_id])
            fila = cur.fetchone()
            if fila:
                corp_name, alli_id, alli_name = fila[0] or "", fila[1], fila[2] or ""

    # --- Cobertura: salud de token por alt ---
    with connection.cursor() as cur:
        cur.execute(
            "SELECT ec.character_id, ec.character_name, ec.corporation_id, "
            "       cau.last_known_login, cau.balance, cau.active, "
            "       DATEDIFF(NOW(), cau.last_known_login)   AS dias_login "
            + SQL_ALTS +
            "LEFT JOIN corptools_characteraudit cau ON cau.character_id = ec.id "
            "WHERE main_ec.character_id = %s ORDER BY ec.character_name", [main_id])
        cobertura = _fetchall(cur)

    # --- Riesgo: historial + radar (último periodo) ---
    scores = list(AuditorRiskScore.objects.filter(main_character_id=main_id).order_by("period"))
    risk_hist = [{"period": s.period, "risk": s.risk_total, "nivel": s.nivel} for s in scores]
    # Dos años de ceros no cuentan nada: se empieza en el primer mes con señal,
    # enseñando como minimo los ultimos seis.
    primero = next((i for i, h in enumerate(risk_hist) if h["risk"] > 0), len(risk_hist))
    risk_hist = risk_hist[max(0, min(primero, len(risk_hist) - 6)):]
    latest = scores[-1] if scores else None
    radar = None
    if latest:
        radar = [latest.score_pvp, latest.score_ciclo, latest.score_espias,
                 latest.score_fuga, latest.score_huecos, latest.score_financiero]

    # --- Alertas del piloto ---
    alerts = list(AuditorAlert.objects.filter(main_character_id=main_id).order_by("-created_at")[:50])
    has_pvp_alert = any(a.familia in ("pvp", "espias") and a.estado == "abierta" for a in alerts)

    # --- Financiero (últimos 6 meses) ---
    desde = date.today() - timedelta(days=180)
    SQL_WJ = (
        "FROM corptools_characterwalletjournalentry wj "
        "JOIN corptools_characteraudit cau ON cau.id = wj.character_id "
        "JOIN eveonline_evecharacter ec ON ec.id = cau.character_id "
        "JOIN authentication_characterownership co ON co.character_id = ec.id "
        "JOIN authentication_userprofile up ON up.user_id = co.user_id "
        "JOIN eveonline_evecharacter main_ec ON main_ec.id = up.main_character_id ")
    with connection.cursor() as cur:
        cur.execute(
            "SELECT wj.ref_type, ROUND(SUM(wj.amount),2) AS total, COUNT(*) AS n " + SQL_WJ +
            "WHERE main_ec.character_id=%s AND wj.date>=%s "
            "GROUP BY wj.ref_type ORDER BY ABS(SUM(wj.amount)) DESC", [main_id, desde])
        wallet_cats = _fetchall(cur)
    with connection.cursor() as cur:
        cur.execute(
            "SELECT wj.second_party_id AS party_id, "
            "COALESCE(rc.character_name, rco.corporation_name) AS party_name, "
            "ROUND(SUM(ABS(wj.amount)),2) AS total, COUNT(*) AS n " + SQL_WJ +
            "LEFT JOIN eveonline_evecharacter rc ON rc.character_id = wj.second_party_id "
            "LEFT JOIN eveonline_evecorporationinfo rco ON rco.corporation_id = wj.second_party_id "
            "WHERE main_ec.character_id=%s AND wj.ref_type='player_donation' AND wj.amount<0 AND wj.date>=%s "
            "GROUP BY wj.second_party_id, party_name ORDER BY total DESC LIMIT 60", [main_id, desde])
        donaciones_todas = _fetchall(cur)

    # ★ Pasarse ISK entre tus alts NO es donar. Antes salian mezclados y el
    # primero de la lista solia ser el propio piloto donandose a si mismo.
    ids_propios = {a["character_id"] for a in alts}
    sin_nombre = [d["party_id"] for d in donaciones_todas if not d["party_name"] and d["party_id"]]
    if sin_nombre:
        with connection.cursor() as cur:
            cur.execute("SELECT eve_id, name FROM corptools_evename WHERE eve_id IN ("
                        + ",".join(["%s"] * len(sin_nombre)) + ")", sin_nombre)
            nombres = {int(i): n for i, n in cur.fetchall() if n}
        for d in donaciones_todas:
            if not d["party_name"]:
                d["party_name"] = nombres.get(int(d["party_id"] or 0), "")
    from .models import AuditorExclusion
    marcas = {(m.tipo, int(m.objetivo_id)): m
              for m in AuditorExclusion.objects.filter(main_character_id=main_id).select_related("creado_por")}
    donaciones_out = [d for d in donaciones_todas if d["party_id"] not in ids_propios][:20]
    for d in donaciones_out:
        d["marca"] = marcas.get(("alt", int(d["party_id"] or 0)))
    propias = [d for d in donaciones_todas if d["party_id"] in ids_propios]
    donaciones_propias = {"total": sum(float(d["total"] or 0) for d in propias),
                          "n": sum(int(d["n"] or 0) for d in propias)}

    # --- Patrimonio + balance en el tiempo (snapshots) ---
    val = (CharacterValueSnapshot.objects.filter(main_character_id=main_id)
           .values("snapshot_date").annotate(bal=Sum("wallet_balance"), ass=Sum("asset_value"))
           .order_by("snapshot_date"))
    patrimonio_hist = [{"date": v["snapshot_date"].isoformat(),
                        "balance": float(v["bal"] or 0), "assets": float(v["ass"] or 0)} for v in val]

    # --- PvP resumen ---
    pt = CharacterMonthlyPvp.objects.filter(main_character_id=main_id).aggregate(
        k=Sum("ships_destroyed"), d=Sum("ships_lost"), idk=Sum("isk_destroyed"),
        il=Sum("isk_lost"), part=Sum("participations"), solo=Sum("solo_kills"))
    isk_d = float(pt["idk"] or 0); isk_l = float(pt["il"] or 0)
    pvp_summary = {
        "kills": int(pt["k"] or 0), "losses": int(pt["d"] or 0),
        "participations": int(pt["part"] or 0), "solo": int(pt["solo"] or 0),
        "isk_destroyed": isk_d, "isk_lost": isk_l,
        "eff": round(isk_d / (isk_d + isk_l) * 100, 1) if (isk_d + isk_l) else 0.0,
    }
    cfg = AuditorConfig.objects.filter(tag="default").first()
    awox_corps = set((cfg.own_corp_ids or []) + (cfg.blue_corp_ids or [])) if cfg else set()
    awox_allis = set((cfg.own_alliance_ids or []) + (cfg.blue_alliance_ids or [])) if cfg else set()
    awox_kills = []
    if awox_corps or awox_allis:
        q = Q()
        if awox_corps:
            q |= Q(victim_corp_id__in=awox_corps)
        if awox_allis:
            q |= Q(victim_alliance_id__in=awox_allis)
        from .tasks import awox_reales, _get_active_corp_ids
        crudas = (CharacterKillRecord.objects.filter(q, main_character_id=main_id, is_loss=False)
                  .order_by("-kill_date").values(
                      "killmail_id", "victim_corp_id", "victim_corp_name", "main_character_id",
                      "ship_type_id", "victim_char_id", "victim_alliance_id",
                      "ship_name", "value_isk", "kill_date")[:200])
        # Mismo criterio que el score: si la ficha enseñara balizas como awox,
        # contradiria al numero que tiene encima.
        own_corps = set(cfg.own_corp_ids or []) | set(_get_active_corp_ids() or [])
        own_allis = set(cfg.own_alliance_ids or [])
        orden = {"awox": 0, "blue": 1, "pod": 2}
        awox_kills = sorted([dict(f, tipo=tipo) for f, tipo in awox_reales(crudas, own_corps, own_allis)],
                            key=lambda k: orden[k["tipo"]])[:50]

    # --- PvP detalle: siempre, ahora vive en su propia pestaña ---
    kill_feed = list(CharacterKillRecord.objects.filter(main_character_id=main_id)
                     .order_by("-kill_date", "-killmail_id").values(
                         "killmail_id", "is_loss", "ship_name", "ship_type_id", "value_isk", "kill_date",
                         "enemy_char_id", "enemy_char_name", "enemy_corp_id", "enemy_corp_name",
                         "victim_corp_id", "victim_corp_name")[:50])
    top_enemies = list(CharacterKillRecord.objects.filter(
        main_character_id=main_id, is_loss=True, enemy_corp_id__isnull=False)
        .values("enemy_corp_id", "enemy_corp_name").annotate(n=Count("id")).order_by("-n")[:10])

    # --- Ciclo de vida ---
    ciclo = list(CharacterLifecycleEvent.objects.filter(main_character_id=main_id)
                 .order_by("-fecha").values(
                     "fecha", "evento", "character_name", "estado_anterior", "estado_nuevo", "notas")[:50])

    # --- Tickets del piloto (T2) --------------------------------------------
    # ★ Este era el premio de tener el espejo de tickets: ver los Asuntos
    # Internos de un piloto AL LADO de su riesgo. Hasta ahora había que abrir
    # otra pantalla y buscarlo por nombre, que es justo el momento en el que se
    # deja de mirar.
    #
    # ⚠ Se respeta el mismo permiso que en la pantalla de tickets: estar en el
    # Auditor no da derecho a leer Asuntos Internos. Sin permiso no se consulta
    # siquiera, para que no haya forma de deducir nada por lo que falta.
    tickets_piloto, tickets_resumen = [], []
    permitidos = _tickets_allowed(request.user)
    if permitidos:
        from .models import Ticket
        # ★ Por TODOS sus personajes, no solo el main: el campo Main de Baserow
        # lleva a veces el alt con el que abrió el ticket.
        ids_piloto = [a["character_id"] for a in alts] or [main_id]
        qs = (Ticket.objects
              .filter(main_character_id__in=ids_piloto, tipo__in=permitidos)
              .order_by("-fecha", "-baserow_row_id"))
        tickets_piloto = list(qs[:40])
        tickets_resumen = list(qs.values("tipo").annotate(n=Count("id")).order_by("-n"))

    # --- Abrir auditoria desde aqui (K2) ------------------------------------
    # ★ El boton cierra el bucle: el Auditor DETECTA y desde la misma pantalla
    # se ABRE el caso. Hasta ahora habia que irse a Discord, acordarse del
    # comando y volver a escribir el nombre a mano.
    #
    # ⚠ Hace falta permiso de Asuntos Internos, no solo del Auditor: ver el
    # riesgo de alguien y abrirle un expediente no son la misma autoridad.
    from django.urls import reverse as _reverse
    auditoria_abierta = None
    auditoria_url = ""
    puede_auditar = "asuntos" in permitidos and _webhook_puesto()
    if puede_auditar:
        auditoria_abierta = next(
            (t for t in tickets_piloto
             if t.tipo == "asuntos" and not t.fecha_cierre), None)
        if auditoria_abierta:
            auditoria_url = _reverse("koru_stats:ticket_detail", args=[auditoria_abierta.pk])
    # ★ 0.56: con Asuntos Internos en el AA, manda la auditoría de aquí.
    from . import tickets as _motor
    from .models import KoruTicket as _KT
    _cfg_ai = _motor.config("asuntos")
    if _cfg_ai and _cfg_ai.activo:
        puede_auditar = _motor.puede_auditar(request.user)
        auditoria_abierta = (_KT.objects.filter(tipo="asuntos", main_character_id=main_id)
                             .exclude(estado__in=_KT.CERRADOS).first())
        auditoria_url = (_reverse("koru_stats:koruticket_ficha", args=[auditoria_abierta.id])
                         if auditoria_abierta else "")

    # --- El «por qué»: la explicación de cada nota, en la ficha y no solo en
    # la ventanita del panel. Es lo primero que se lee.
    porque = _auditor_porque(latest)
    # ★ Lo que asusta es el CAMBIO, no el número: alguien que siempre ha estado
    # en 30 preocupa menos que alguien que pasa de 0 a 30.
    previo = scores[-2] if len(scores) >= 2 else None
    if previo:
        campos = {"pvp": "score_pvp", "espias": "score_espias", "financiero": "score_financiero",
                  "ciclo": "score_ciclo", "fuga": "score_fuga", "huecos": "score_huecos"}
        for d in porque:
            d["delta"] = d["score"] - int(getattr(previo, campos[d["clave"]]) or 0)
        latest_delta = latest.risk_total - previo.risk_total
    else:
        latest_delta = None
    alertas_abiertas = [a for a in alerts if a.estado == "abierta"]
    for k in awox_kills:
        k["marca"] = marcas.get(("kill", int(k["killmail_id"])))
    n_awox = sum(1 for k in awox_kills if k["tipo"] == "awox" and not k["marca"])
    sc = {d["clave"]: d["score"] for d in porque}

    # Rastro de personajes (0.61)
    from datetime import timedelta as _td
    from django.utils import timezone as _tz
    from . import vinculos as _vinculos
    rastro_perdidos, rastro_eventos = _vinculos.de_main(main_id)
    _hace30 = _tz.now() - _td(days=30)
    rastro_reciente = [v for v in rastro_perdidos
                       if v.motivo in _vinculos.SOSPECHOSOS and v.quitado_en and v.quitado_en >= _hace30]

    context = {
        "rastro_perdidos": rastro_perdidos, "rastro_eventos": rastro_eventos,
        "rastro_reciente": rastro_reciente,
        "porque": porque, "alertas_abiertas": alertas_abiertas, "n_awox": n_awox,
        "latest_delta": latest_delta, "previo": previo,
        "marcas": list(marcas.values()),
        "aviso_pvp": bool(n_awox) or sc.get("pvp", 0) >= 40 or sc.get("espias", 0) >= 40,
        "aviso_dinero": sc.get("financiero", 0) >= 40,
        "aviso_personajes": sc.get("huecos", 0) >= 40 or sc.get("ciclo", 0) >= 40 or bool(rastro_reciente),
        "main_id": main_id, "main_name": main_name, "corp_id": corp_id,
        "corp_name": corp_name, "alli_id": alli_id, "alli_name": alli_name,
        "donaciones_propias": donaciones_propias,
        "alts": alts, "cobertura": cobertura,
        "tickets_piloto": tickets_piloto, "tickets_resumen": tickets_resumen,
        "puede_auditar": puede_auditar, "auditoria_abierta": auditoria_abierta,
        "auditoria_url": auditoria_url,
        "latest": latest, "radar_json": _to_json(radar) if radar else "null",
        "risk_hist": risk_hist, "risk_hist_json": _to_json(risk_hist),
        "alerts": alerts,
        "wallet_cats": wallet_cats, "donaciones_out": donaciones_out,
        "patrimonio_hist": patrimonio_hist, "patrimonio_json": _to_json(patrimonio_hist),
        "pvp_summary": pvp_summary, "awox_kills": awox_kills,
        "has_pvp_alert": has_pvp_alert, "kill_feed": kill_feed, "top_enemies": top_enemies,
        "ciclo": ciclo,
    }
    return render(request, "koru_stats/auditor_pilot.html", context)


# ---------------------------------------------------------------------------
# Auditor — Abrir auditoria de Asuntos Internos (K2)
# ---------------------------------------------------------------------------

@permission_required("koru_stats.auditor_access")
def auditor_rastro(request):
    """
    «¿De quién era este personaje?». Busca en el rastro aunque la cuenta ya no
    exista, y enseña las bajas de los últimos 30 días.
    """
    from datetime import timedelta
    from django.utils import timezone

    from .models import KoruVinculo, KoruVinculoEvento
    from . import vinculos

    q = (request.GET.get("q") or "").strip()
    resultados = []
    if len(q) >= 3:
        filtro = KoruVinculo.objects.filter(character_name__icontains=q)
        if q.isdigit():
            filtro = filtro | KoruVinculo.objects.filter(character_id=int(q))
        resultados = list(filtro.order_by("character_name", "-activo")[:100])
    bajas = list(KoruVinculoEvento.objects
                 .filter(evento=KoruVinculoEvento.BAJA, motivo__in=vinculos.SOSPECHOSOS,
                         en__gte=timezone.now() - timedelta(days=30))
                 .order_by("-en")[:200])
    return render(request, "koru_stats/auditor_rastro.html", {
        "q": q, "resultados": resultados, "bajas": bajas,
        "total": KoruVinculo.objects.count(),
    })


@permission_required("koru_stats.auditor_access")
def auditor_marcar(request, main_id):
    """
    Marca (o desmarca) un falso positivo y manda recalcular.

    Marcar pide motivo: es una decisión que alguien puede preguntar dentro de
    tres meses, y «porque sí» no se puede revisar.
    """
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from .models import AuditorExclusion
    from .tasks import recalcular_auditor

    main_id = int(main_id)
    if request.method != "POST":
        return redirect(reverse("koru_stats:auditor_pilot", args=[main_id]))

    tipo = request.POST.get("tipo")
    ancla = "#dinero" if tipo == AuditorExclusion.TIPO_ALT else "#pvp"
    destino = reverse("koru_stats:auditor_pilot", args=[main_id]) + ancla
    try:
        objetivo = int(request.POST.get("objetivo") or 0)
    except ValueError:
        objetivo = 0
    if tipo not in (AuditorExclusion.TIPO_ALT, AuditorExclusion.TIPO_KILL) or not objetivo:
        messages.error(request, "Petición incompleta.")
        return redirect(destino)

    if request.POST.get("accion") == "quitar":
        AuditorExclusion.objects.filter(main_character_id=main_id, tipo=tipo, objetivo_id=objetivo).delete()
        messages.info(request, "Marca quitada. La nota se recalcula en un momento.")
    else:
        motivo = (request.POST.get("motivo") or "").strip()
        if len(motivo) < 5:
            messages.error(request, "Hace falta un motivo: alguien preguntará por qué.")
            return redirect(destino)
        AuditorExclusion.objects.update_or_create(
            main_character_id=main_id, tipo=tipo, objetivo_id=objetivo,
            defaults={"motivo": motivo[:300], "creado_por": request.user,
                      "etiqueta": (request.POST.get("etiqueta") or "")[:150]})
        messages.success(request, "Marcado como falso positivo. La nota se recalcula en un momento.")

    recalcular_auditor.delay()
    return redirect(destino)


@permission_required("koru_stats.auditor_access")
def auditor_abrir_auditoria(request, main_id):
    """
    Abre una auditoria de Asuntos Internos para este piloto desde el Auditor.

    No escribe nada: se lo pide a n8n (K1 -> K2), que crea el canal en Discord
    y la ficha en Baserow. Lo que se vea aqui entra luego por `sync_tickets`,
    como todo lo demas.

    ⚠ DOS permisos, no uno: `auditor_access` para estar en esta pantalla y
    `tickets_asuntos_internos` para abrir el expediente. Ver el riesgo de
    alguien y abrirle un caso no son la misma autoridad.
    """
    from django.contrib import messages
    from django.http import HttpResponseForbidden
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import tickets_write

    main_id = int(main_id)
    destino = reverse("koru_stats:auditor_pilot", args=[main_id])

    # ★ 0.56: con Asuntos Internos encendido en el AA, la auditoría nace aquí
    # y no en n8n (K1/K2). Apagado, sigue el camino de siempre.
    from . import tickets as motor
    cfg_ai = motor.config("asuntos")
    if cfg_ai and cfg_ai.activo:
        if not motor.puede_auditar(request.user):
            return HttpResponseForbidden("Abrir una auditoría es cosa de Asuntos Internos o Dirección.")
        if request.method != "POST":
            return redirect(destino)
        motivo = (request.POST.get("motivo") or "").strip()
        if len(motivo) < 10:
            messages.error(request, "Cuenta en una línea por qué hay que auditarle.")
            return redirect(destino)
        aud, creada = motor.abrir_auditoria(main_id, motivo, request.user,
                                            riesgo=request.POST.get("riesgo") or None)
        if not aud:
            messages.error(request, "No encuentro a ese piloto en el Auth.")
            return redirect(destino)
        if creada:
            messages.success(request, f"Auditoría {aud.numero} abierta. Su canal no incluye al piloto.")
        else:
            messages.info(request, f"Ya había una auditoría abierta: {aud.numero}.")
        return redirect(reverse("koru_stats:koruticket_ficha", args=[aud.id]))

    if "asuntos" not in _tickets_allowed(request.user):
        return HttpResponseForbidden(
            "Abrir una auditoria necesita permiso de Asuntos Internos.")
    if request.method != "POST":
        return redirect(destino)

    nombre = (request.POST.get("piloto") or "").strip()
    if not nombre:
        with connection.cursor() as cur:
            cur.execute("SELECT character_name FROM eveonline_evecharacter "
                        "WHERE character_id = %s", [main_id])
            fila = cur.fetchone()
        nombre = (fila[0] if fila else "") or ""
    if not nombre:
        messages.error(request, "No se encontró el nombre de ese piloto.")
        return redirect(destino)

    try:
        datos = tickets_write.abrir_auditoria(
            main_id, nombre,
            request.POST.get("motivo"),
            request.user,
            riesgo=request.POST.get("riesgo") or None,
            alerta=request.POST.get("alerta") or "",
        )
        canal = datos.get("canal_nombre") or datos.get("canal") or ""
        messages.success(
            request,
            "Auditoría abierta" + (f" en #{canal}" if canal else "") +
            ". La ficha aparecerá aquí en la próxima sincronización de tickets.")
    except tickets_write.SinConfigurar as e:
        messages.warning(request, str(e))
    except ValueError as e:
        messages.error(request, str(e))

    return redirect(destino)



# ---------------------------------------------------------------------------
# Reclutamiento — el asistente del solicitante
# ---------------------------------------------------------------------------
#
# ★ UN ASISTENTE Y NO UN FORMULARIO SUELTO. Pedirle a alguien que registre sus
# personajes por ESI y vincule Discord ANTES de dejarle solicitar es una barrera
# que se nota. Guiarle paso a paso, diciendo en cada punto que falta y por que,
# convierte esa barrera en un camino. El requisito es el mismo; la sensacion no.
#
# ⚠ Registrar personajes y vincular Discord son PANTALLAS DE AA, no nuestras.
# El piloto sale a ellas y vuelve. Por eso cada paso se verifica contra la base
# al volver, en vez de fiarnos de que diga que ya lo hizo.

PASO_PERSONAJE = "personaje"
PASO_ALTS      = "alts"
PASO_DISCORD   = "discord"
PASO_FORM      = "formulario"


def _estado_registro(user):
    """Que tiene ya este usuario. Todo verificado contra la base."""
    datos = {"main_id": 0, "main_nombre": "", "personajes": 0,
             "discord": "", "discord_uid": ""}
    with connection.cursor() as cur:
        cur.execute(
            "SELECT mc.character_id, mc.character_name "
            "FROM authentication_userprofile up "
            "LEFT JOIN eveonline_evecharacter mc ON mc.id = up.main_character_id "
            "WHERE up.user_id = %s", [user.id])
        fila = cur.fetchone()
        if fila and fila[0]:
            datos["main_id"], datos["main_nombre"] = int(fila[0]), fila[1] or ""

        cur.execute("SELECT COUNT(*) FROM authentication_characterownership WHERE user_id = %s",
                    [user.id])
        datos["personajes"] = int(cur.fetchone()[0] or 0)

        # El modulo de Discord puede no estar instalado; no es motivo para que
        # el asistente reviente.
        try:
            cur.execute("SELECT uid, username FROM discord_discorduser WHERE user_id = %s",
                        [user.id])
            fila = cur.fetchone()
            if fila:
                datos["discord_uid"] = str(fila[0] or "")
                datos["discord"] = fila[1] or ""
        except Exception:
            pass
    return datos


def _paso_actual(datos, salto_alts):
    """El primer paso que falta. Los alts se pueden saltar; lo demas no."""
    if not datos["main_id"]:
        return PASO_PERSONAJE
    if datos["personajes"] < 2 and not salto_alts:
        return PASO_ALTS
    if not datos["discord_uid"]:
        return PASO_DISCORD
    return PASO_FORM


@login_required
def koru_panel(request, area):
    """
    Un panel con las pantallas de Koru de esa área.

    ⚠ Sin `permission_required`: el panel en sí no enseña datos, solo enlaces,
    y cada tarjeta ya se filtra por lo que el usuario puede abrir. Poner aquí
    un permiso dejaría fuera justo a quien tiene uno solo de los de dentro.
    """
    from django.http import Http404
    from django.shortcuts import render

    from . import paneles

    if area not in paneles.PANELES:
        raise Http404("Ese panel no existe")

    titulo, subtitulo = paneles.PANELES[area]
    return render(request, "koru_stats/panel.html", {
        "titulo": titulo,
        "subtitulo": subtitulo,
        "tarjetas": paneles.tarjetas_de(request.user, area),
    })


@login_required
def recruit_wizard(request):
    """El camino del solicitante, de registrarse a enviar la solicitud."""
    from .models import RecruitApplication
    from . import recruit

    datos = _estado_registro(request.user)

    # ★ Si ya tiene una solicitud en marcha NO se le enseña el formulario otra
    # vez: se le enseña en que punto esta. Dos solicitudes abiertas de la misma
    # persona son dos reclutadores haciendo el mismo trabajo sin saberlo.
    abierta = (RecruitApplication.objects
               .filter(user=request.user)
               .exclude(estado__in=RecruitApplication.CERRADOS)
               .order_by("-created_at").first())
    if abierta:
        return render(request, "koru_stats/recruit_enviada.html",
                      {"solicitud": abierta, "ya_estaba": True})

    ultima = (RecruitApplication.objects.filter(user=request.user)
              .order_by("-created_at").first())

    salto_alts = request.GET.get("sin_alts") == "1"
    paso = _paso_actual(datos, salto_alts)

    return render(request, "koru_stats/recruit_wizard.html", {
        "datos": datos,
        "paso": paso,
        "preguntas": recruit.preguntas_activas() if paso == PASO_FORM else [],
        # Si solicito antes y le dijeron que no, se le dice: callarselo y
        # dejarle rellenar otra vez seria hacerle perder el tiempo.
        "ultima_cerrada": ultima if (ultima and not ultima.abierta) else None,
    })


@login_required
def recruit_enviar(request):
    """Recibe el formulario y crea la solicitud."""
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from .models import RecruitApplication
    from . import recruit

    destino = reverse("koru_stats:recruit_wizard")
    if request.method != "POST":
        return redirect(destino)

    datos = _estado_registro(request.user)
    # ⚠ Se vuelve a comprobar AQUI, no solo al pintar el formulario: entre que
    # se cargo la pagina y se envio pudo cambiar cualquier cosa, y el POST es lo
    # unico que de verdad crea la solicitud.
    if _paso_actual(datos, True) != PASO_FORM:
        messages.warning(request, "Antes de solicitar hay que terminar el registro.")
        return redirect(destino)

    if (RecruitApplication.objects.filter(user=request.user)
            .exclude(estado__in=RecruitApplication.CERRADOS).exists()):
        return redirect(destino)

    respuestas, errores = recruit.limpiar_respuestas(request.POST)
    if errores:
        for e in errores:
            messages.error(request, e)
        return redirect(destino)

    solicitud = RecruitApplication.objects.create(
        user=request.user,
        main_character_id=datos["main_id"],
        main_character_name=datos["main_nombre"],
        respuestas=respuestas,
    )

    # El retrato y el canal de Discord van en segundo plano: si Discord tarda o
    # falla, la solicitud YA esta guardada y nadie pierde lo que acaba de
    # escribir. Lo que falle se ve luego en la pantalla del reclutador.
    try:
        from .tasks import recruit_preparar
        recruit_preparar.delay(solicitud.id)
    except Exception as exc:
        logger.error("koru recruit: no se pudo encolar la preparacion de %s: %s",
                     solicitud.id, exc)

    logger.info("koru recruit: %s (%s) envia solicitud %s",
                datos["main_nombre"], request.user, solicitud.id)
    return redirect(reverse("koru_stats:recruit_enviada"))


@login_required
def recruit_enviada(request):
    """La pantalla de «ya esta». Enseña en que punto va."""
    from django.shortcuts import redirect
    from django.urls import reverse

    from .models import RecruitApplication

    solicitud = (RecruitApplication.objects.filter(user=request.user)
                 .order_by("-created_at").first())
    if not solicitud:
        return redirect(reverse("koru_stats:recruit_wizard"))
    return render(request, "koru_stats/recruit_enviada.html", {"solicitud": solicitud})



# ---------------------------------------------------------------------------
# Reclutamiento — la pantalla del staff
# ---------------------------------------------------------------------------

def _ve_reclutamiento(user):
    """
    Quien puede ENTRAR aqui. Distinto de quien puede aprobar.

    ★ Ver y aprobar no son lo mismo: Asuntos Internos tiene que poder leer la
    ficha antes de dar su paso, y Direccion igual. Si entrar exigiera el permiso
    de gestionar, los pasos 2 y 3 no podrian ni mirar lo que tienen que aprobar.
    """
    from . import recruit

    if not user.is_authenticated:
        return False
    if user.is_superuser or user.has_perm("koru_stats.recruit_manage"):
        return True
    mios = set(user.groups.values_list("name", flat=True))
    for paso in recruit.PASOS:
        if mios & set(recruit.quien_puede(paso)):
            return True
    return False


@login_required
def recruit_lista(request):
    """Las solicitudes, las abiertas primero."""
    from django.http import HttpResponseForbidden

    from .models import RecruitApplication

    if not _ve_reclutamiento(request.user):
        return HttpResponseForbidden("No tienes acceso a reclutamiento.")

    # ⚠ «todas» y «abiertas» NO son estados, son filtros. Tratar «todas» como
    # un valor de la columna dejaba la lista vacia justo al pulsar el boton que
    # promete enseñarlo todo.
    estado = request.GET.get("estado") or "abiertas"
    qs = RecruitApplication.objects.all()
    if estado == "abiertas":
        qs = qs.exclude(estado__in=RecruitApplication.CERRADOS)
    elif estado != "todas":
        qs = qs.filter(estado=estado)

    solicitudes = list(qs.order_by("-created_at")[:200])

    # ★ El contador de abiertas va SIEMPRE, filtres lo que filtres: es el numero
    # que dice si hay gente esperando, y esconderlo detras de un filtro es como
    # no tenerlo.
    abiertas = (RecruitApplication.objects
                .exclude(estado__in=RecruitApplication.CERRADOS).count())

    return render(request, "koru_stats/recruit_lista.html", {
        "solicitudes": solicitudes,
        "abiertas": abiertas,
        "estado": estado,
        "estados": RecruitApplication.ESTADOS,
    })


@login_required
def recruit_ficha(request, sol_id):
    """Todo lo que el reclutador necesita de una solicitud."""
    from django.http import Http404, HttpResponseForbidden

    from .models import RecruitApplication
    from . import recruit

    if not _ve_reclutamiento(request.user):
        return HttpResponseForbidden("No tienes acceso a reclutamiento.")

    sol = RecruitApplication.objects.filter(id=sol_id).first()
    if not sol:
        raise Http404("Solicitud no encontrada")

    # Para cada paso: si ya esta dado, si le toca ahora, y si YO puedo darlo.
    # El motivo se enseña tal cual cuando no puedo: saber a quien avisar vale
    # mas que un boton gris sin explicacion.
    cadena = []
    for clave, etiqueta, dado_en, dado_por in (
            ("entrevista", "Entrevista", sol.entrevista_en, sol.entrevista_por),
            ("reclutadores", "Reclutadores", sol.ok_reclutadores_en, sol.ok_reclutadores_por),
            ("asuntos", "Asuntos Internos", sol.ok_asuntos_en, sol.ok_asuntos_por),
            ("directores", "Dirección", sol.ok_directores_en, sol.ok_directores_por),
            ("invitacion", "Invitación in-game", sol.invitacion_en, sol.invitacion_por)):
        # La entrevista la marca quien luego da el OK de reclutadores: es la
        # misma gente y el mismo momento del proceso.
        ok, motivo = recruit.puede(
            request.user, "reclutadores" if clave == "entrevista" else clave)
        cadena.append({
            "clave": clave, "etiqueta": etiqueta,
            "dado_en": dado_en, "dado_por": dado_por,
            "es_el_turno": (sol.fase == clave),
            "puedo": ok, "motivo": motivo,
            "quien": recruit.quien_puede(clave),
        })

    puedo_rechazar, motivo_rechazo = recruit.puede(request.user, "rechazo")

    from .models import RecruitCheck, RecruitNote
    reservadas = recruit.lee_reservadas(request.user)
    notas = sol.notas.all().select_related("autor")
    if not reservadas:
        notas = notas.exclude(visibilidad=RecruitNote.RESERVADA)

    # El enlace al canal necesita el guild, que no esta en el retrato: sale de
    # la configuracion del Auth, que es donde vive.
    from django.conf import settings

    return render(request, "koru_stats/recruit_ficha.html", {
        "sol": sol,
        "guild_id": str(getattr(settings, "DISCORD_GUILD_ID", "") or ""),
        "respuestas": recruit.para_leer(sol.respuestas),
        "retrato": sol.instantanea or {},
        "cadena": cadena,
        "puedo_rechazar": puedo_rechazar,
        "motivo_rechazo": motivo_rechazo,
        # ⚠ Las reservadas se FILTRAN en la consulta, no se esconden en la
        # plantilla: lo que no se puede leer no debe ni llegar a la pagina.
        "notas": notas,
        "puedo_reservar": reservadas,
        # Se pinta con el mismo visor que las transcripciones de los tickets:
        # mismo formato, mismo codigo.
        "conversacion": _conversacion_de(sol.transcripcion, sol.main_character_name),
        "finales": [(c, n) for c, n in RecruitApplication.ESTADOS
                    if c in RecruitApplication.CERRADOS],
        # ⚠ La pestaña de auditoría NO LLEGA A LA PÁGINA si no puede verla.
        # Misma regla que las notas reservadas: un reclutador no debe ver ni
        # que existe, porque «hay una pestaña que no puedo abrir» ya es
        # información sobre una investigación en curso.
        "checks": recruit.checks_de(sol) if reservadas else None,
        # Para el contador de la pestaña: cuántos obligatorios faltan por mirar.
        "checks_faltan": len(recruit.checks_pendientes(sol)) if reservadas else 0,
        "puedo_auditar": recruit.puede(request.user, "asuntos")[0],
        "estados_check": RecruitCheck.ESTADOS,
    })


@login_required
def recruit_accion(request, sol_id):
    """Reclamar, aprobar un paso, dejar una nota o cerrar."""
    from django.contrib import messages
    from django.http import Http404, HttpResponseForbidden
    from django.shortcuts import redirect
    from django.urls import reverse
    from django.utils import timezone

    from .models import RecruitApplication, RecruitNote
    from . import recruit

    if not _ve_reclutamiento(request.user):
        return HttpResponseForbidden("No tienes acceso a reclutamiento.")

    sol = RecruitApplication.objects.filter(id=sol_id).first()
    if not sol:
        raise Http404("Solicitud no encontrada")

    destino = reverse("koru_stats:recruit_ficha", args=[sol.id])
    if request.method != "POST":
        return redirect(destino)

    accion = request.POST.get("accion") or ""
    quien = _quien_main(request.user)

    if accion == "reclamar":
        sol.claim_por, sol.claim_en = request.user, timezone.now()
        if sol.estado == RecruitApplication.NUEVO:
            sol.estado = RecruitApplication.EN_CURSO
        sol.save(update_fields=["claim_por", "claim_en", "estado", "updated_at"])
        _avisar_canal(sol, f"✋ **{quien}** se encarga de esta solicitud.")
        messages.success(request, f"La llevas tú, {quien}.")

    elif accion == "nota":
        texto = (request.POST.get("texto") or "").strip()
        if not texto:
            messages.error(request, "La nota estaba vacía.")
        else:
            # Solo quien puede LEER reservadas puede escribirlas. Si no,
            # cualquiera podria esconder una nota a quien tiene que verla.
            pedida = request.POST.get("visibilidad") or RecruitNote.TODOS
            if pedida == RecruitNote.RESERVADA and not recruit.lee_reservadas(request.user):
                pedida = RecruitNote.TODOS
            RecruitNote.objects.create(solicitud=sol, autor=request.user,
                                       autor_nombre=quien, texto=texto[:5000],
                                       visibilidad=pedida)
            messages.success(
                request,
                "Nota reservada guardada." if pedida == RecruitNote.RESERVADA
                else "Nota guardada.")

    elif accion == "check":
        ok, msg = recruit.marcar_check(
            sol, request.user,
            request.POST.get("clave") or "",
            request.POST.get("estado") or "",
            request.POST.get("nota") or "")
        (messages.success if ok else messages.error)(request, msg)
        # ⚠ No se avisa al canal del solicitante de los checks. Es el canal
        # donde está ÉL: contarle ahí que Asuntos Internos acaba de marcar
        # algo como «duda» sería enseñarle la investigación.
        destino += "#auditoria"

    elif accion == "aprobar":
        paso = request.POST.get("paso") or ""
        ok, msg = recruit.aprobar(sol, request.user, paso)
        if not ok:
            messages.error(request, msg)
        else:
            etiquetas = {"reclutadores": "Reclutadores",
                         "asuntos": "Asuntos Internos", "directores": "Dirección"}
            siguiente = {"reclutadores": "Ahora lo revisa Asuntos Internos.",
                         "asuntos": "Ahora lo ve Dirección.",
                         "directores": "Solo falta mandar la invitación in-game."}
            _avisar_canal(
                sol,
                f"✅ **{etiquetas.get(paso, paso)}** dan su OK — {quien}.\n"
                f"{siguiente.get(paso, '')}",
                mencionar=True, rol_siguiente=paso)
            # La tarea, al canal de staff: el piloto no entra ahí.
            if paso in recruit.SIGUIENTE_ROL:
                _tarea_al_staff(sol, paso, quien)
            messages.success(request, msg)

    elif accion == "cerrar":
        estado = request.POST.get("estado") or ""
        texto = (request.POST.get("motivo") or "").strip()
        ok, msg = recruit.cerrar(sol, request.user, estado, texto)
        if not ok:
            messages.error(request, msg)
        else:
            messages.success(request, msg)

            # ★ CERRAR NO BORRA EL CANAL. Son dos decisiones distintas y una
            # de ellas no tiene vuelta atrás. Al piloto se le avisa de que
            # tiene un día antes de que el canal desaparezca: si quiere copiar
            # algo, preguntar o despedirse, puede. Borrarlo en el mismo
            # segundo en que se le dice que no es innecesariamente brusco.
            _avisar_canal(
                sol, f"📁 **Tu solicitud se ha cerrado** como "
                     f"«{sol.get_estado_display()}».\n{texto}\n\n"
                     f"Este canal se borrará dentro de **24 horas**. "
                     f"Si necesitas algo de aquí, cópialo antes.",
                mencionar=True)

    elif accion == "entrevista":
        # ★ La logica vive en `recruit`, y la llaman la web y el cog de Discord.
        # Dos implementaciones se desincronizan en la primera modificacion.
        ok, msg = recruit.marcar_entrevista(sol, request.user,
                                            request.POST.get("nota"))
        if ok:
            _avisar_canal(sol, f"🎙️ **Entrevista hecha** por {quien}.")
            messages.success(request, msg)
        else:
            messages.error(request, msg)

    elif accion == "invitacion":
        # ⚠ Esto NO es una aprobacion: es «ya esta hecho». Por eso no entra en
        # la cadena de OK y tiene su propio grupo — el expediente tiene que
        # distinguir quien DECIDIO de quien EJECUTO.
        ok, msg = recruit.marcar_invitacion(sol, request.user)
        if not ok:
            messages.error(request, msg)
        else:
            _avisar_canal(
                sol, f"📨 **Invitación enviada** por {quien}. "
                     f"Acéptala desde el juego; en cuanto entres lo vemos aquí.",
                mencionar=True)
            messages.success(request, msg)

    elif accion == "reabrir":
        # ★ SOLO MIENTRAS EL CANAL VIVA. Reabrir una solicitud ya archivada
        # dejaria un expediente abierto sin sitio donde hablar, y crear un canal
        # nuevo sobrescribiria la transcripcion del primero — que es perder
        # justo lo que esto existe para guardar. Cerrar por error se detecta en
        # minutos, asi que la ventana de 24 h cubre el caso real.
        ok, motivo = recruit.puede(request.user, "rechazo")
        if not ok:
            messages.error(request, motivo)
        elif sol.abierta:
            messages.info(request, "Esta solicitud ya está abierta.")
        elif not sol.discord_channel_id:
            messages.error(
                request,
                "Su canal ya se archivó y se borró, así que no se puede reabrir. "
                "El piloto puede enviar una solicitud nueva: la antigua queda "
                "aquí con su conversación.")
        else:
            # ⚠ El cierre NO se borra en silencio: queda escrito en una nota.
            # Limpiar los campos sin mas dejaria la ficha como si nunca se
            # hubiera cerrado, y eso es falso — el error tambien es historia.
            antes = sol.get_estado_display()
            RecruitNote.objects.create(
                solicitud=sol, autor=request.user, autor_nombre=quien,
                texto=(f"Reabierta por {quien}. Estaba cerrada como «{antes}»"
                       + (f": {sol.motivo_cierre}" if sol.motivo_cierre else "") + "."))

            sol.estado = RecruitApplication.EN_CURSO
            sol.motivo_cierre = ""
            sol.cerrada_por = None
            sol.fecha_cierre = None
            sol.save()

            _avisar_canal(
                sol, f"↩️ **Tu solicitud se ha reabierto** por {quien}. "
                     f"Seguimos donde lo dejamos; este canal ya no se borrará.",
                mencionar=True)
            messages.success(request, f"Reabierta. Estaba cerrada como «{antes}».")

    elif accion == "archivar":
        # Mismo permiso que cerrar: quien decide el final decide el archivo.
        ok, motivo = recruit.puede(request.user, "rechazo")
        if not ok:
            messages.error(request, motivo)
        elif sol.abierta:
            messages.error(request, "Primero hay que cerrar la solicitud.")
        elif not sol.discord_channel_id:
            messages.info(request, "Esta solicitud ya no tiene canal.")
        else:
            try:
                resultado = recruit.archivar_canal(sol)
                messages.success(request, f"Canal guardado y borrado ({resultado}).")
            except Exception as exc:
                logger.error("koru recruit: archivar %s: %s", sol.id, exc)
                messages.warning(
                    request,
                    "No se pudo guardar la conversación, así que el canal NO se ha "
                    "borrado. Míralo antes de borrarlo a mano.")

    return redirect(destino)


def _tarea_al_staff(sol, paso, quien):
    """
    Avisa en el canal de STAFF de que hay algo esperando, con el enlace directo.

    ★ EN EL CANAL DE STAFF Y NO EN EL DEL PILOTO. Un mensaje de canal lo ve
    todo el que entra, y en el canal de la solicitud está también el
    solicitante: ahí no se le puede poner a nadie una tarea «en privado».
    Discord solo tiene mensajes efímeros como respuesta a un botón o un
    comando, que es lo que se descartó.
    #
    ★ Y es MEJOR que un efímero: un efímero desaparece y solo lo ve quien
    pulsó. Esto se queda, así que subiendo un poco se ve todo lo pendiente —
    una lista de tareas en un sitio que ya miran.
    """
    from django.conf import settings

    from .models import RecruitConfig
    from . import discordapi, recruit

    cfg = RecruitConfig.objects.filter(tag="default").first()
    if not cfg:
        return

    # ⚠ CADA PASO A SU CANAL. Mandar al canal de reclutadores que Asuntos
    # Internos tiene algo pendiente les cuenta que hay una revisión en marcha.
    canal = {"reclutadores": cfg.canal_asuntos,
             "asuntos": cfg.canal_directores,
             "directores": cfg.canal_invitacion}.get(paso, "")
    if not canal:
        return

    campo = recruit.SIGUIENTE_ROL.get(paso)
    rol = getattr(cfg, campo, "") if campo else ""
    quienes = {"reclutadores": "Asuntos Internos", "asuntos": "Dirección",
               "directores": "quien manda las invitaciones"}

    base = str(getattr(settings, "SITE_URL", "") or "").rstrip("/")
    enlace = f"{base}/koru/reclutamiento/gestion/{sol.id}/" if base else ""

    texto = (f"{'<@&' + str(rol) + '> ' if rol else ''}"
             f"📋 **{sol.main_character_name}** espera a {quienes.get(paso, 'alguien')}"
             f" — {quien} acaba de dar su OK."
             + (f"\n{enlace}" if enlace else ""))
    try:
        discordapi.publicar(canal, texto)
    except Exception as exc:
        logger.warning("koru recruit: no se pudo avisar al staff: %s", exc)


def _conversacion_de(texto, nombre_piloto=""):
    """
    Pasa «[24/10/2026, 12:47:31] Fulano: lo que dijo» a globos de chat.

    ⚠ ESTO ESTA DUPLICADO con el parser de `ticket_detail`, y es a sabiendas:
    unificarlos hoy, al final de una sesion larga, arriesga la pantalla de
    tickets que ya funciona. Si se toca el formato, hay que tocar los dos — y
    lo suyo es unificarlos con calma.
    """
    import re as _re

    LINEA = _re.compile(
        r"^\[(\d{1,2}/\d{1,2}/\d{4}),\s*(\d{1,2}:\d{2}(?::\d{2})?)\]\s*([^:]{1,60}?):\s?(.*)$")
    ADJ = _re.compile(r"\[ADJUNTO:\s*([^\]]+)\]")

    # Las menciones se archivan como ids («<@&951128547316076614>») porque es
    # lo que manda Discord. Se traducen AQUI, al mostrar, no al guardar: asi
    # el historico ya archivado tambien se arregla y un rol renombrado sale
    # con su nombre de hoy. Si Discord no responde, se ven los ids: feo, pero
    # la ficha se abre igual.
    try:
        from . import discordapi
        texto = discordapi.resolver_menciones(texto)
    except Exception as exc:
        logger.debug("koru recruit: no se pudieron traducir menciones: %s", exc)

    piloto = (nombre_piloto or "").strip().lower()
    fuera = []
    for linea in (texto or "").splitlines():
        m = LINEA.match(linea)
        if not m:
            if fuera and linea.strip():
                fuera[-1]["texto"] += "\n" + linea
            continue
        dia, hora, autor, cuerpo = m.groups()
        autor = autor.strip()
        adjuntos = [a.strip() for a in ADJ.findall(cuerpo)]
        cuerpo = ADJ.sub("", cuerpo).strip()
        fuera.append({
            "autor": autor, "dia": dia, "hora": hora, "texto": cuerpo,
            "adjuntos": adjuntos,
            # Aqui si sabemos quien es el piloto: es el de la solicitud.
            "del_piloto": autor.lower() == piloto,
        })
    return fuera


def _avisar_canal(sol, texto, mencionar=False, rol_siguiente=""):
    """
    Una linea en el canal del solicitante contando lo que acaba de pasar.

    ★ Si no, el reclutador que esta trabajando EN DISCORD no se entera de que
    alguien reclamo la solicitud o dio un paso desde la web. Es el mismo fallo
    que arreglamos en los tickets viejos: reclamabas en Koru y en el canal
    seguia figurando sin reclamar.

    ⚠ Nunca revienta la accion: que no se pueda avisar no deshace lo que ya
    se hizo, y la solicitud es la fuente de verdad, no el canal.
    """
    if not sol.discord_channel_id:
        return
    try:
        from . import discordapi, recruit

        if rol_siguiente:
            # ★ Se menciona a QUIEN LE TOCA AHORA, no a quien acaba de actuar.
            from .models import RecruitConfig
            cfg = RecruitConfig.objects.filter(tag="default").first()
            campo = recruit.SIGUIENTE_ROL.get(rol_siguiente)
            rol = getattr(cfg, campo, "") if (cfg and campo) else ""
            if rol:
                texto = f"<@&{rol}> " + texto

        if mencionar:
            # ★ Al piloto se le MENCIONA en lo que le afecta, para que le salte
            # la notificacion. Un cambio en su solicitud que solo ve quien ya
            # estaba mirando el canal no es un aviso, es un apunte.
            uid = recruit.uid_piloto(sol)
            if uid:
                texto = f"<@{uid}> " + texto
        discordapi.publicar(sol.discord_channel_id, texto)
    except Exception as exc:
        logger.warning("koru recruit: no se pudo avisar en el canal %s: %s",
                       sol.discord_channel_id, exc)


def _quien_main(user):
    """El nombre del main de quien actua, para dejarlo escrito."""
    with connection.cursor() as cur:
        cur.execute(
            "SELECT mc.character_name FROM authentication_userprofile up "
            "JOIN eveonline_evecharacter mc ON mc.id = up.main_character_id "
            "WHERE up.user_id = %s", [user.id])
        fila = cur.fetchone()
    return (fila[0] if fila else "") or str(user)


# ---------------------------------------------------------------------------
# Koru — Tickets (staff, por rol)
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Ficheros de un ticket — servidos CON permiso
# ---------------------------------------------------------------------------
#
# ★ EL PROBLEMA: los adjuntos y las transcripciones viven en la media de
# Baserow, y esa URL la abre CUALQUIERA que la tenga, sin pasar por ningun
# permiso. Una transcripcion de Asuntos Internos reenviada por error se lee
# entera desde un navegador anonimo. La ficha comprueba el permiso; el fichero
# que la ficha enlaza, no.
#
# ⚠ LA VISTA NO ACEPTA UNA URL. Acepta el ID del ticket y un INDICE dentro de
# los ficheros de ESE ticket. Si aceptara una URL seria un proxy abierto: le
# pasas cualquier direccion y mi servidor te la trae, con mi IP y saltandose lo
# que haya delante.
#
# ⚠ Y LAS TRANSCRIPCIONES SON HTML. Servirlas desde auth.everekium.com sin mas
# convierte un agujero de lectura en uno de ejecucion: el javascript que
# llevaran dentro correria con NUESTRO origen, con la sesion del que mira. Por
# eso toda respuesta sale con `Content-Security-Policy: sandbox`, que obliga al
# navegador a tratarla como de un origen aislado.

FICHEROS_MAX = 25 * 1024 * 1024        # mas que esto no lo sube nadie por Discord
FICHEROS_ESPERA = 20                   # segundos


def _ficheros_de(ticket):
    """
    Los ficheros de un ticket, SIEMPRE en el mismo orden.

    El orden es el contrato entre la ficha y la descarga: la plantilla enlaza
    por indice y la vista resuelve por indice. Por eso vive en una sola
    funcion y no copiada en dos sitios.
    """
    extra = ticket.extra or {}
    fuera = []
    # ⚠ El campo «Transcripción» de Baserow guarda la CONVERSACION Y LAS
    # IMAGENES en la misma lista —W5 escribe los adjuntos ahi mismo—, asi que
    # coger el primer fichero y meterlo en el iframe enseñaba una foto en vez de
    # la charla. La conversacion es el que es HTML; el resto son adjuntos.
    def _es_conversacion(nombre, url):
        # ⚠ El PDF cuenta. Los tickets viejos no tienen texto: la conversacion
        # es un PDF o una captura que generaba MEE6 y se archivaba a mano. Si se
        # queda fuera, esos tickets pierden su transcripcion de la vista.
        bajo = (str(nombre) + " " + str(url)).lower()
        return any(e in bajo for e in (".html", ".htm", ".txt", ".pdf"))

    for clave in ("Transcripción", "Transcripción Auditoría", "Archivo"):
        val = extra.get(clave)
        if isinstance(val, list):
            for f in val:
                if isinstance(f, dict) and f.get("url"):
                    nombre = f.get("name") or clave
                    fuera.append({"name": nombre, "url": f["url"], "clave": clave,
                                  "transcripcion": (clave != "Archivo"
                                                    and _es_conversacion(nombre, f["url"]))})
    for clave, val in extra.items():
        if clave in ("Transcripción", "Transcripción Auditoría", "Archivo"):
            continue
        if isinstance(val, list) and val and isinstance(val[0], dict) and "url" in val[0]:
            for f in val:
                if f.get("url"):
                    fuera.append({"name": f.get("name") or clave, "url": f["url"],
                                  "clave": clave, "transcripcion": False})
    for i, f in enumerate(fuera):
        bajo = (f["name"] + " " + f["url"]).lower()
        f["idx"] = i
        f["is_img"] = any(e in bajo for e in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"))
    return fuera


@login_required
def ticket_fichero(request, ticket_id, idx):
    """Sirve el fichero `idx` de ese ticket, si quien lo pide puede verlo."""
    import mimetypes

    import requests

    from django.http import (Http404, HttpResponseForbidden,
                             HttpResponseServerError, StreamingHttpResponse)

    from .models import Ticket

    t = Ticket.objects.filter(id=ticket_id).first()
    if not t:
        raise Http404("Ticket no encontrado")
    # ★ El MISMO permiso que la ficha. Si no puedes ver el ticket, no puedes
    # ver lo que cuelga de el; era justo esa diferencia la que abria el agujero.
    if t.tipo not in _tickets_allowed(request.user):
        return HttpResponseForbidden("No tienes permiso para ver este tipo de ticket.")

    ficheros = _ficheros_de(t)
    try:
        f = ficheros[int(idx)]
    except (ValueError, IndexError):
        raise Http404("Ese ticket no tiene ese fichero")

    try:
        r = requests.get(f["url"], stream=True, timeout=FICHEROS_ESPERA)
    except requests.RequestException as exc:
        logger.error("koru ticket_fichero: no se pudo traer %s: %s", f["url"], exc)
        return HttpResponseServerError("No se pudo recuperar el fichero.")
    if r.status_code >= 400:
        logger.warning("koru ticket_fichero: el origen devolvio %s", r.status_code)
        raise Http404("El fichero ya no esta disponible")

    tipo_mime = (mimetypes.guess_type(f["name"])[0]
                 or r.headers.get("Content-Type", "application/octet-stream")).split(";")[0]

    def _trozos():
        enviado = 0
        for trozo in r.iter_content(64 * 1024):
            enviado += len(trozo)
            if enviado > FICHEROS_MAX:
                logger.warning("koru ticket_fichero: %s pasa de %s bytes, se corta",
                               f["name"], FICHEROS_MAX)
                break
            yield trozo
        r.close()

    resp = StreamingHttpResponse(_trozos(), content_type=tipo_mime)
    # Las transcripciones e imagenes se ven dentro de la ficha; lo demas se baja.
    verlo_dentro = f["is_img"] or tipo_mime in ("text/html", "text/plain", "application/pdf")
    nombre = f["name"].replace('"', "")
    resp["Content-Disposition"] = (
        'inline' if verlo_dentro else 'attachment') + f'; filename="{nombre}"'
    # ★ Las tres que importan: sandbox aisla el HTML del adjunto de nuestro
    # origen, nosniff impide que el navegador lo reinterprete, y no-store evita
    # que una transcripcion de Asuntos Internos quede en la cache de un proxy.
    resp["Content-Security-Policy"] = "sandbox"
    resp["X-Content-Type-Options"] = "nosniff"
    resp["Cache-Control"] = "private, no-store"
    return resp


def _webhook_puesto():
    """¿Esta configurado el webhook de n8n? Si no, la web no escribe."""
    from .models import TicketsConfig
    cfg = TicketsConfig.objects.filter(tag="default").first()
    return bool(cfg and cfg.enabled and cfg.n8n_webhook_url)


def _tickets_allowed(user):
    """Tipos de ticket que el usuario puede ver según sus permisos."""
    if user.has_perm("koru_stats.tickets_admin"):
        return {"reclutamiento", "directores", "asuntos", "it", "soporte"}
    allowed = set()
    if user.has_perm("koru_stats.tickets_reclutamiento"):
        allowed.add("reclutamiento")
    if user.has_perm("koru_stats.tickets_directores"):
        allowed.add("directores")
    if user.has_perm("koru_stats.tickets_asuntos_internos"):
        allowed.add("asuntos")
    if user.has_perm("koru_stats.tickets_it"):
        allowed.update({"it", "soporte"})
    if user.has_perm("koru_stats.tickets_soporte"):
        allowed.add("soporte")
    return allowed


@login_required
def tickets_dashboard(request):
    from django.db.models import Count
    from .models import Ticket

    allowed = _tickets_allowed(request.user)
    if not allowed:
        return render(request, "koru_stats/tickets_dashboard.html", {"sin_acceso": True})

    tipo_sel   = request.GET.get("tipo", "")
    estado_sel = request.GET.get("estado", "")
    q          = request.GET.get("q", "").strip()

    base_qs = Ticket.objects.filter(tipo__in=allowed)
    qs = base_qs
    if tipo_sel in allowed:
        qs = qs.filter(tipo=tipo_sel)
    if estado_sel:
        qs = qs.filter(estado=estado_sel)
    if q:
        qs = qs.filter(main_character_name__icontains=q)

    por_tipo = list(base_qs.values("tipo").annotate(n=Count("id")).order_by("tipo"))
    estados = list(base_qs.exclude(estado="").values_list("estado", flat=True).distinct().order_by("estado"))
    total = qs.count()
    tickets = list(qs.order_by("-fecha", "-baserow_row_id")[:300].values(
        "id", "tipo", "numero", "discord_ticket", "main_character_name", "main_character_id",
        "estado", "tipo_detalle", "asunto", "claim_name", "fecha", "alerta_peligro", "visible_piloto"))

    # ★ Los tickets abiertos desde el AA, encima del archivo de Baserow. Los
    # abiertos primero: es la cola de trabajo.
    from .models import KoruTicket
    from . import tickets as motor
    nuevos = list(KoruTicket.objects.filter(tipo__in=motor.tipos_que_gestiona(request.user))
                  .select_related("claim_por").order_by("-created_at")[:200])
    nuevos.sort(key=lambda k: (not k.abierto, -k.created_at.timestamp()))
    nuevos = nuevos[:40]

    context = {
        "allowed": sorted(allowed), "por_tipo": por_tipo, "estados": estados,
        "tipo_sel": tipo_sel, "estado_sel": estado_sel, "q": q,
        "tickets": tickets, "total": total, "nuevos": nuevos,
    }
    return render(request, "koru_stats/tickets_dashboard.html", context)


@login_required
def ticket_detail(request, ticket_id):
    from django.http import HttpResponseForbidden, Http404
    from .models import Ticket

    t = Ticket.objects.filter(id=ticket_id).first()
    if not t:
        raise Http404("Ticket no encontrado")
    if t.tipo not in _tickets_allowed(request.user):
        return HttpResponseForbidden("No tienes permiso para ver este tipo de ticket.")

    extra = t.extra or {}
    TRANSCRIPT_KEYS = ("Transcripción", "Transcripción Auditoría")
    SKIP = {
        "id", "order", "Main", "Claim", "Discord", "Personaje", "Usuario Discord",
        "Nº", "Número", "Nº Ticket Discord", "Fecha", "Estado", "Tipo", "Asunto",
        "Notas", "Alerta/Peligro", "Visible para piloto", "Última modificación",
        "Transcripción", "Transcripción texto", "Transcripción Auditoría",
        "Discord Channel ID", "Discord Guild ID", "ID Discord",
        "Interaction ID", "Message ID", "Canal Discord", "Canal Auditoría",
    }
    campos = []
    adjuntos = []
    for k, v in extra.items():
        if k in SKIP or v in (None, "", [], {}):
            continue
        if isinstance(v, list) and v and isinstance(v[0], dict) and "url" in v[0]:
            for f in v:
                if f.get("url"):
                    nm = f.get("name") or k
                    low = (nm + " " + f["url"]).lower()
                    is_img = any(e in low for e in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp"))
                    adjuntos.append({"name": nm, "url": f["url"], "is_img": is_img})
            continue
        if isinstance(v, list):
            v = ", ".join(str(x.get("value", x)) if isinstance(x, dict) else str(x) for x in v)
        elif isinstance(v, dict):
            v = v.get("value", str(v))
        campos.append({"k": k, "v": v})

    # ★ Ni la transcripcion ni los adjuntos se enlazan ya a Baserow: van por
    # `ticket_fichero`, que comprueba el permiso. La URL cruda no llega a la
    # plantilla, asi que no puede acabar en el historial del navegador ni
    # copiada en un mensaje.
    from django.urls import reverse as _reverse
    ficheros = _ficheros_de(t)
    for f in ficheros:
        f["url"] = _reverse("koru_stats:ticket_fichero", args=[t.id, f["idx"]])
    transcripcion_files = [f for f in ficheros if f["transcripcion"]]
    adjuntos = [f for f in ficheros if not f["transcripcion"]]

    notas = extra.get("Notas", "") or ""
    transcripcion_texto = extra.get("Transcripción texto") or extra.get("Transcripción Auditoría") or ""

    # Sustituir usuarios/IDs de Discord por el nombre del main (si lo conocemos)
    dmap = {}
    try:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT LOWER(du.username), du.uid, mc.character_name "
                "FROM discord_discorduser du "
                "JOIN authentication_userprofile up ON up.user_id = du.user_id "
                "JOIN eveonline_evecharacter mc ON mc.id = up.main_character_id")
            for uname, uid, cname in cur.fetchall():
                if uname:
                    dmap[uname] = cname
                if uid:
                    dmap[str(uid)] = cname
    except Exception:
        dmap = {}

    import re as _re

    def _sub_discord(text):
        if not text or not dmap:
            return text
        return _re.sub(r"[A-Za-z0-9_.\\-]{3,}",
                       lambda m: dmap.get(m.group(0).lower(), m.group(0)), text)

    notas = _sub_discord(notas)
    transcripcion_texto = _sub_discord(transcripcion_texto)
    if t.asunto:
        t.asunto = _sub_discord(t.asunto)
    for cd in campos:
        if isinstance(cd.get("v"), str):
            cd["v"] = _sub_discord(cd["v"])

    # --- La conversacion, pintada aqui -------------------------------------
    #
    # ★ Hasta ahora la charla se enseñaba metiendo el fichero del bot en un
    # iframe: HTML ajeno dentro de nuestra pagina, y encima mal formateado. Pero
    # la conversacion tambien viene en texto, con un formato muy regular:
    #
    #     [20/10/2026, 19:31:28] equinoxprox: hola
    #     [20/10/2026, 19:31:28] ultramaxed: [ADJUNTO: image.png] https://cdn…
    #
    # Asi que se parsea y se pinta con las plantillas de Koru. Se gana el
    # formato, y se pierde el iframe: deja de haber HTML de fuera en la ficha.
    #
    # ⚠ Los nombres ya vienen pasados por `_sub_discord`, asi que donde el Auth
    # conoce al usuario sale su MAIN y no su alias de Discord.
    LINEA_MSG = _re.compile(
        r"^\[(\d{1,2}/\d{1,2}/\d{4}),\s*(\d{1,2}:\d{2}(?::\d{2})?)\]\s*([^:]{1,60}?):\s?(.*)$")
    ADJUNTO = _re.compile(r"\[ADJUNTO:\s*([^\]]+)\]\s*(\S+)?")

    # ⚠ Los enlaces de Discord CADUCAN —acaban en «?ex=…&is=…&hm=…» y mueren a
    # las pocas horas—, asi que en una transcripcion de hace meses estan todos
    # muertos. Pero W5 guardo una copia de cada adjunto en el ticket: si el
    # nombre casa, se enlaza NUESTRA copia, que ni caduca ni se sirve sin permiso.
    copias = {}
    for f in ficheros:
        copias.setdefault(str(f["name"]).strip().lower(), f["url"])

    # ★ QUIEN VA A CADA LADO. La primera version comparaba el autor con el main
    # del ticket y mandaba TODO al lado del staff: el solicitante de un
    # reclutamiento no esta en el Auth todavia, asi que su nombre de Discord no
    # se resuelve a ningun main y nunca casaba.
    #
    # La regla que si funciona es la inversa: a quien el Auth CONOCE —porque
    # `_sub_discord` le ha puesto su nombre de personaje— es de los nuestros; el
    # que sigue con su alias de Discord es el que viene de fuera.
    def _llano(x):
        x = unicodedata.normalize("NFKD", str(x or "").strip().lower())
        return "".join(c for c in x if not unicodedata.combining(c))

    # ★ QUIEN ES STAFF, sacado de los datos en vez de adivinado. La primera
    # regla fue «si el Auth lo conoce, es de los nuestros», y se cayo en cuanto
    # aparecio un solicitante que YA estaba registrado: sus dos interlocutores
    # acababan del mismo lado.
    #
    # Lo que de verdad distingue a un reclutador de quien abre el ticket es que
    # el reclutador RECLAMA tickets, decenas; el solicitante, ninguno. Esa lista
    # ya esta en el espejo, asi que no hay que mantener ninguna aparte: se cae
    # sola cuando alguien deja el puesto.
    plantilla = cache.get("koru_tickets_staff")
    if plantilla is None:
        plantilla = {_llano(c) for c in Ticket.objects
                     .exclude(claim_name="")
                     .values_list("claim_name", flat=True).distinct() if c}
        cache.set("koru_tickets_staff", plantilla, 900)

    # ⚠ NO SIEMPRE VIENE EN EL MISMO CAMPO. En Soporte la charla acaba en
    # «Notas», no en «Transcripción texto», asi que mirar solo un campo dejaba
    # esos tickets con el volcado crudo. Se decide por el FORMATO, no por el
    # nombre del campo: si las lineas empiezan por «[fecha, hora] alguien:», es
    # una conversacion venga de donde venga.
    def _parsear(texto):
        # Mismo criterio que en reclutamiento: las menciones se traducen al
        # MOSTRAR, no al guardar, para que el historico ya archivado tambien
        # salga con nombres y un rol renombrado salga con el de hoy.
        try:
            from . import discordapi
            texto = discordapi.resolver_menciones(texto)
        except Exception as exc:
            logger.debug("koru tickets: no se tradujeron menciones: %s", exc)

        quien_pide = _llano(t.main_character_name)
        fuera = []
        for linea in (texto or "").splitlines():
            m = LINEA_MSG.match(linea)
            if not m:
                # Una linea que no empieza por fecha es continuacion de la
                # anterior: los mensajes de varias lineas llegan asi.
                if fuera and linea.strip():
                    fuera[-1]["texto"] += "\n" + linea
                continue
            dia, hora, autor, cuerpo = m.groups()
            autor = autor.strip()
            adj = []
            for nombre, url in ADJUNTO.findall(cuerpo):
                nombre = nombre.strip()
                adj.append({"name": nombre,
                            "url": copias.get(nombre.lower()) or url or "",
                            "copia": nombre.lower() in copias})
            cuerpo = ADJUNTO.sub("", cuerpo).strip()
            # Restos del formato de Discord: la mencion queda «<@Reclutador>»
            # porque se sustituye el id pero no los simbolos, y los emojis
            # propios vienen como «<:nombre:861047786194731008>».
            cuerpo = _re.sub(r"<@!?&?([^>]{1,60})>", r"@\1", cuerpo)
            cuerpo = _re.sub(r"<a?:([A-Za-z0-9_]{1,40}):\d+>", r":\1:", cuerpo)
            fuera.append({
                "autor": autor, "dia": dia, "hora": hora, "texto": cuerpo,
                "adjuntos": adj,
                # El piloto a un lado y el staff al otro, como una conversacion.
                # Quien figura como piloto del ticket va siempre a su lado,
                # aunque ademas sea staff —en una auditoria lo es—. Luego, el
                # que reclama tickets es de los nuestros. Y a quien no sabemos
                # situar se le trata como el que viene de fuera: si nos
                # equivocamos ahi, al menos no le colocamos en el mostrador.
                "del_piloto": (_llano(autor) == quien_pide
                               or (_llano(autor) != _llano(t.claim_name)
                                   and _llano(autor) not in plantilla)),
            })
        return fuera

    conversacion = _parsear(transcripcion_texto)
    # ★ Dos mensajes como minimo antes de dar unas notas por conversacion: una
    # nota suelta que empiece por una fecha no lo es, y pintarla como un chat de
    # un solo globo seria peor que dejarla como esta.
    conversacion_de_notas = False
    if len(conversacion) < 2:
        desde_notas = _parsear(notas)
        if len(desde_notas) >= 2:
            conversacion, conversacion_de_notas = desde_notas, True

    # ★ Las imagenes que viven DENTRO del texto de la transcripcion. Discord las
    # pega como una URL cruda larguisima, que ocupaba dos lineas y no se podia
    # ni pinchar; siendo la prueba de la auditoria, merece verse.
    #
    # ⚠ Se mira la ruta ANTES del «?»: los enlaces de Discord acaban en
    # «?ex=…&is=…&hm=…», asi que comprobar la extension sobre la URL entera no
    # reconoceria ni un png.
    trans_imgs = []
    if transcripcion_texto:
        vistas = set()
        for u in _re.findall(r"https?://[^\s<>\"']+", transcripcion_texto):
            u = u.rstrip(".,);]")
            ruta = u.split("?", 1)[0].lower()
            if u not in vistas and ruta.endswith(
                    (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp")):
                vistas.add(u)
                trans_imgs.append(u)

    # ⚠ El boton «Ficha Auditor» mandaba a /auditor/piloto/<main_character_id>/,
    # pero ese id es el del personaje que figura en Baserow, que MUCHAS VECES es
    # un alt. El Auditor espera el id del MAIN, asi que el enlace llevaba a una
    # ficha vacia y parecia que el piloto no tenia historial. Se resuelve aqui.
    from . import tickets_write

    auditor_main_id = 0
    if t.main_character_id:
        with connection.cursor() as cur:
            cur.execute(
                "SELECT main_ec.character_id "
                "FROM eveonline_evecharacter ec "
                "JOIN authentication_characterownership co ON co.character_id = ec.id "
                "JOIN authentication_userprofile        up ON up.user_id      = co.user_id "
                "JOIN eveonline_evecharacter       main_ec ON main_ec.id      = up.main_character_id "
                "WHERE ec.character_id = %s", [t.main_character_id])
            fila = cur.fetchone()
        # Si no se resuelve, se deja el que habia: peor es no ofrecer el enlace
        auditor_main_id = int(fila[0]) if fila else t.main_character_id

    context = {
        "t": t,
        "campos": campos,
        "adjuntos": adjuntos,
        "transcripcion_files": transcripcion_files,
        "notas": notas,
        "transcripcion_texto": transcripcion_texto,
        "conversacion": conversacion,
        "conversacion_de_notas": conversacion_de_notas,
        "trans_imgs": trans_imgs,
        "auditor_main_id": auditor_main_id,
        # El boton solo se ofrece si hay webhook puesto y el ticket no esta ya
        # reclamado: un boton que no va a funcionar es peor que no tenerlo.
        "puede_reclamar": bool(_webhook_puesto()) and not t.claim_name,
        # Los estados los dice Baserow, no nosotros; sin webhook no se ofrecen
        "estados": tickets_write.estados_posibles(t) if _webhook_puesto() else [],
    }
    return render(request, "koru_stats/ticket_detail.html", context)


@login_required
def ticket_reclamar(request, ticket_id):
    """
    Reclamar un ticket desde la web (T3).

    ⚠ El permiso se comprueba AQUI, con los grupos de AA, no en n8n: el ticket
    guarda quién lo cogió, y quién puede cogerlo lo decide el Auth. n8n solo
    verifica que la llamada viene de Koru.
    """
    from django.contrib import messages
    from django.http import HttpResponseForbidden, Http404
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import tickets_write
    from .models import Ticket

    t = Ticket.objects.filter(id=ticket_id).first()
    if not t:
        raise Http404("Ticket no encontrado")
    if t.tipo not in _tickets_allowed(request.user):
        return HttpResponseForbidden("No tienes permiso para este tipo de ticket.")

    destino = reverse("koru_stats:ticket_detail", args=[t.id])
    if request.method != "POST":
        return redirect(destino)

    try:
        quien = tickets_write.reclamar(t, request.user)
        messages.success(
            request,
            f"Pedido a n8n: el ticket queda a nombre de {quien}. "
            f"Aparecerá aquí en la próxima sincronización.")
    except tickets_write.SinConfigurar as e:
        messages.warning(request, str(e))
    except ValueError as e:
        messages.error(request, str(e))

    return redirect(destino)


@login_required
def ticket_estado(request, ticket_id):
    """Cambiar el estado de un ticket desde la web (T3)."""
    from django.contrib import messages
    from django.http import HttpResponseForbidden, Http404
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import tickets_write
    from .models import Ticket

    t = Ticket.objects.filter(id=ticket_id).first()
    if not t:
        raise Http404("Ticket no encontrado")
    if t.tipo not in _tickets_allowed(request.user):
        return HttpResponseForbidden("No tienes permiso para este tipo de ticket.")

    destino = reverse("koru_stats:ticket_detail", args=[t.id])
    if request.method != "POST":
        return redirect(destino)

    try:
        estado = tickets_write.cambiar_estado(t, request.POST.get("estado"), request.user)
        messages.success(
            request,
            f"Pedido a n8n: el ticket pasa a «{estado}». "
            f"Se verá aquí en la próxima sincronización.")
    except tickets_write.SinConfigurar as e:
        messages.warning(request, str(e))
    except ValueError as e:
        messages.error(request, str(e))

    return redirect(destino)


@login_required
def tickets_stats(request):
    from collections import Counter
    from datetime import date
    from django.db.models import Count
    from .models import Ticket

    allowed = _tickets_allowed(request.user)
    if not allowed:
        return render(request, "koru_stats/tickets_stats.html", {"sin_acceso": True})

    base = Ticket.objects.filter(tipo__in=allowed)

    por_tipo = list(base.values("tipo").annotate(n=Count("id")).order_by("-n"))

    mes_counter = Counter()
    for f in base.exclude(fecha__isnull=True).values_list("fecha", flat=True):
        mes_counter[f.strftime("%Y-%m")] += 1
    meses = sorted(mes_counter.keys())[-12:]
    por_mes = [{"mes": m, "n": mes_counter[m]} for m in meses]

    # --- Carga por staff, resuelta a la PERSONA ------------------------------
    # ★ Antes se agrupaba por el nombre tal cual salia del Claim, asi que quien
    # coge tickets con dos personajes distintos aparecia como dos personas y su
    # carga real quedaba partida por la mitad. Ahora se agrupa por el main.
    claim_counter = Counter()
    sin_resolver = Counter()
    for mid, cn in base.exclude(claim_name="").values_list("claim_main_id", "claim_name"):
        if mid:
            claim_counter[mid] += 1
        else:
            sin_resolver[cn] += 1

    nombres_claim = {}
    if claim_counter:
        ph = ",".join(["%s"] * len(claim_counter))
        with connection.cursor() as cur:
            cur.execute("SELECT character_id, character_name FROM eveonline_evecharacter "
                        "WHERE character_id IN (" + ph + ")", list(claim_counter))
            nombres_claim = {int(i): n for i, n in cur.fetchall()}
    por_claim = [{"claim": nombres_claim.get(mid, f"#{mid}"), "n": n}
                 for mid, n in claim_counter.most_common(15)]
    # Los que no se pudieron resolver NO se esconden: se enseñan aparte con su
    # nombre crudo, que es lo que delata un Claim mal escrito en Baserow.
    por_claim += [{"claim": cn + " (sin casar)", "n": n} for cn, n in sin_resolver.most_common(5)]
    por_claim.sort(key=lambda x: -x["n"])

    # --- Tiempos de resolucion (T2) ------------------------------------------
    # ★ Se da la MEDIANA, no la media. Un ticket que se quedo abierto seis meses
    # porque nadie lo cerro en Baserow arrastra la media y hace parecer que se
    # tarda el triple de lo que se tarda. La mediana aguanta esa basura.
    #
    # ⚠ Los dias NEGATIVOS (cierre anterior a la apertura) se apartan y se
    # cuentan: no son tiempos, son datos mal metidos, y mezclarlos con los
    # buenos solo sirve para que el numero salga mas bonito de lo que es.
    def _minutos_auditoria(extra):
        """
        Minutos entre el primer y el ultimo «Check …» de una auditoria.

        ★ En DIAS esto siempre daba 0, y con razon: una auditoria se hace del
        tiron —los checks van de las 0:42 a las 0:48— asi que la unica unidad
        que dice algo aqui son los minutos. La hora viene en el mismo texto del
        check, solo habia que dejar de tirarla.
        """
        import re as _re
        from datetime import datetime as _dt

        def _marcas(texto):
            fuera = []
            for m in _re.finditer(
                    r"(\d{1,2})/(\d{1,2})/(\d{4}),?\s+(\d{1,2}):(\d{2}):(\d{2})",
                    str(texto or "")):
                try:
                    fuera.append(_dt(int(m.group(3)), int(m.group(2)), int(m.group(1)),
                                     int(m.group(4)), int(m.group(5)), int(m.group(6))))
                except ValueError:
                    continue
            return fuera

        extra = extra or {}
        checks = []
        for k, val in extra.items():
            if k.startswith("Check ") and isinstance(val, str):
                checks.extend(_marcas(val))
        if not checks:
            return None

        # ★ El final NO es el ultimo check: el asunto trae «Aprobado por … ·
        # 21/10/2026, 0:54:14», seis minutos despues. Parando en el check, esa
        # auditoria salia de 5,3 minutos cuando duro 11,5.
        finales = checks + _marcas(extra.get("Asunto"))
        inicio, fin = min(checks), max(finales)
        if fin <= inicio:
            return None
        return (fin - inicio).total_seconds() / 60.0

    tiempos, auditorias_reparto = [], []
    for tipo in sorted(allowed):
        qs = Ticket.objects.filter(tipo=tipo)
        tot = qs.count()
        if not tot:
            continue

        # ⚠ Las auditorias se miden en MINUTOS, no en dias: en dias todas valen
        # 0 y la fila entera no dice nada. Van por su camino.
        if tipo == "asuntos":
            mins = [m for m in (_minutos_auditoria(e)
                                for e in qs.values_list("extra", flat=True)) if m is not None]
            mins.sort()
            n = len(mins)

            # ★ EL REPARTO, no solo la mediana. Con mediana 1 min y P90 280 no
            # hay «una duracion tipica»: hay DOS poblaciones metidas en la misma
            # fila, y un numero del medio las tapa las dos. Los tramos las
            # enseñan, y de paso dicen cuantas estan a medio rellenar.
            tramos = [("menos de 1 min", 0, 1), ("1 – 10 min", 1, 10),
                      ("10 – 60 min", 10, 60), ("más de 1 h", 60, None)]
            reparto = []
            for etiqueta, desde, hasta in tramos:
                cuantas = sum(1 for m in mins
                              if m >= desde and (hasta is None or m < hasta))
                reparto.append({"tramo": etiqueta, "n": cuantas,
                                "pct": round(cuantas * 100 / n, 1) if n else 0})
            sin_medir = tot - n
            if sin_medir:
                reparto.append({"tramo": "sin marcas suficientes", "n": sin_medir,
                                "pct": round(sin_medir * 100 / tot, 1)})
            auditorias_reparto = reparto
            tiempos.append({
                "tipo": tipo, "total": tot, "cerrados": n,
                "pct_cerrado": round(n * 100 / tot, 1),
                "unidad": "min", "dormida": False, "ultima": None,
                # Las auditorias se miden por sus propias marcas, no por un
                # campo de cierre: aqui no hay recorte que aplicar.
                "medible_desde": None, "total_rango": tot,
                "cerrados_rango": n, "sin_rastro": 0,
                "mediana": round(mins[n // 2]) if n else None,
                "p90": round(mins[min(n - 1, int(n * 0.9))]) if n else None,
                "media": round(sum(mins) / n, 1) if n else None,
                "raros": 0,
            })
            continue

        dias, raros = [], 0
        for f, fc in (qs.exclude(fecha__isnull=True).exclude(fecha_cierre__isnull=True)
                        .values_list("fecha", "fecha_cierre")):
            d = (fc - f).days
            if d < 0:
                raros += 1
            else:
                dias.append(d)
        dias.sort()
        n = len(dias)
        # ★ Una tabla sin tickets nuevos en mucho tiempo no es un problema de
        # gestion, es una tabla jubilada: «A IT» lleva desde mayo de 2025 sin
        # uno. Enseñarla con 0% cerrados junto a las vivas hace pensar que hay
        # 150 tickets abandonados. Se marca; esconderla seria peor.
        ultima = qs.order_by("-fecha").values_list("fecha", flat=True).first()
        dormida = bool(ultima and (date.today() - ultima).days > 180)

        # ★ «% cerrados» sobre TODO el historico MIENTE cuando el campo de
        # cierre se añadio a mitad de camino. Directores salia al 9,6% y no es
        # que no cierre: es que antes de marzo de 2026 no habia donde apuntarlo
        # —282 de sus 353 no tienen ni estado—. El ticket se cerraba en Discord,
        # se borraba el canal, y la fila se quedaba igual.
        #
        # Asi que el porcentaje se calcula SOLO desde que hay rastro de cierre,
        # y la pantalla dice desde cuando. Lo anterior no desaparece: sigue en
        # el total, en el volumen por mes y en los tiempos.
        medible_desde = (qs.exclude(fecha_cierre__isnull=True)
                           .order_by("fecha_cierre")
                           .values_list("fecha_cierre", flat=True).first())
        if medible_desde:
            # ⚠ El denominador son los ABIERTOS desde esa fecha, no los cerrados
            # desde esa fecha: si no, el porcentaje seria siempre 100.
            en_rango = qs.filter(fecha__gte=medible_desde)
            tot_rango = en_rango.count()
            cerrados_rango = en_rango.exclude(fecha_cierre__isnull=True).count()
            pct_cerrado = round(cerrados_rango * 100 / tot_rango, 1) if tot_rango else None
        else:
            # Sin una sola fecha de cierre no hay nada que medir, y un 0% ahi
            # se lee como «no cierran nunca», que es justo lo contrario.
            tot_rango = cerrados_rango = 0
            pct_cerrado = None

        tiempos.append({
            "tipo": tipo, "total": tot, "cerrados": n,
            "pct_cerrado": pct_cerrado,
            "medible_desde": medible_desde,
            "total_rango": tot_rango, "cerrados_rango": cerrados_rango,
            "sin_rastro": tot - tot_rango,
            "unidad": "d",
            "dormida": dormida, "ultima": ultima,
            "mediana": dias[n // 2] if n else None,
            "p90": dias[min(n - 1, int(n * 0.9))] if n else None,
            "media": round(sum(dias) / n, 1) if n else None,
            "raros": raros,
        })

    # --- Clasificar los ESTADOS de reclutamiento -----------------------------
    #
    # ★ El embudo se montaba sobre el campo `Fase` y sumaba 165 de 573, porque
    # ese campo casi nadie lo rellena. El que SI esta relleno es `Estado` — los
    # 573 tienen uno. Lo que pasa es que `Estado` mezcla tres cosas distintas:
    # donde esta la solicitud, como acabo, y si esta cerrada.
    #
    # Se clasifican aqui en vez de partir el campo en Baserow y migrar 573
    # filas: los valores ya se distinguen solos, asi que no hace falta tocar
    # nada alli. El campo `Fase` queda de adorno; no se borra, solo se deja de
    # usar.
    #
    # ⚠ Se compara SIN acentos y en minusculas: en Baserow conviven «Se marcho»
    # y «Se marchó» segun quien creara la opcion.
    import unicodedata as _ud

    def _norm(x):
        x = _ud.normalize("NFKD", str(x or "").strip().lower())
        return "".join(c for c in x if not _ud.combining(c))

    FASES = {
        "nuevo", "formulario pendiente", "verificando",
        "con reclutadores", "con asuntos internos", "con directores",
    }
    RESULTADOS = {
        "pasa a corp": "Pasa a Corp",
        "pasa a academia": "Pasa a Academia",
        "rechazado": "Rechazado",
        "se marcho": "Se marchó",
        "fue a otra corp": "Fue a otra corp",
    }
    CIERRE = {"completado", "archivado"}

    # --- Embudo de reclutamiento: en que fase esta cada uno ------------------
    #
    # ⚠ Dos cosas hacian que este grafico mintiera por omision:
    #
    #   1. La mayoria de solicitudes NO tiene «Fase» —se rellena desde cierto
    #      punto del proceso— y al no pintarlas el embudo parecia casi vacio.
    #      Ahora hay una barra «(sin fase)» para que las partes sumen el total.
    #   2. «Archivado», «Completado» y «Rechazado» no son fases, son FINALES.
    #      Mezclados con «Con Reclutadores» aplastan la escala y esconden lo
    #      unico accionable: cuanta gente hay esperando ahora mismo.
    #
    # Se separan en dos listas: las vivas, que es donde se actua, y las
    # terminadas, que son historia.
    fases, fases_fin, fases_vivas_n = [], [], 0
    resultados = []
    if "reclutamiento" in allowed:
        vivas, finales, salidas = Counter(), Counter(), Counter()
        for est in Ticket.objects.filter(tipo="reclutamiento").values_list("estado", flat=True):
            crudo = (est or "").strip()
            n = _norm(crudo)
            if n in FASES:
                vivas[crudo] += 1
            elif n in RESULTADOS:
                salidas[RESULTADOS[n]] += 1
                finales[crudo] += 1
            elif n in CIERRE:
                finales[crudo] += 1
            else:
                # ⚠ Un estado que no sabemos clasificar NO se esconde: sale
                # aparte. Si alguien añade una opcion en Baserow, esto lo canta
                # en vez de tragarselo en silencio.
                finales[crudo or "(sin estado)"] += 1

        fases      = [{"fase": k, "n": v} for k, v in vivas.most_common(20)]
        fases_fin  = [{"fase": k, "n": v} for k, v in finales.most_common(20)]
        resultados = [{"resultado": k, "n": v} for k, v in salidas.most_common(20)]
        fases_vivas_n = sum(f["n"] for f in fases)

    recl = None
    if "reclutamiento" in allowed:
        rq = Ticket.objects.filter(tipo="reclutamiento")
        total = 0
        estado_c = Counter(); fuente = Counter(); pais = Counter(); exp = Counter()
        auth_ok = disc_ok = aprob = rech = 0

        def _g(e, *keys):
            for k in keys:
                v = (e.get(k) or "")
                if isinstance(v, str):
                    v = v.strip()
                    if v:
                        return v
            return ""

        for t in rq.values("estado", "extra"):
            e = t["extra"] or {}
            total += 1
            est = (t["estado"] or "").strip()
            if est:
                estado_c[est] += 1
            le = est.lower()
            if "pasa a corp" in le or "aceptad" in le or "miembro" in le:
                aprob += 1
            if "rechaz" in le:
                rech += 1
            f = _g(e, "1- ¿Dónde nos conociste?")
            if f:
                fuente[f[:40]] += 1
            p = _g(e, "2- ¿De qué país eres?")
            if p:
                pais[p[:30]] += 1
            x = _g(e, "3- ¿Cuánto llevas en EVE?", "3- ¿Cuánto tiempo de juego tienes?")
            if x:
                exp[x[:30]] += 1
            if e.get("Auth registrado") in (True, "true", "True", 1):
                auth_ok += 1
            if e.get("Discord vinculado") in (True, "true", "True", 1):
                disc_ok += 1

        recl = {
            "total": total, "aprob": aprob, "rech": rech,
            "tasa_acept": round(aprob / total * 100, 1) if total else 0,
            "auth_ok": auth_ok, "disc_ok": disc_ok,
        }
        recl_charts = {
            "estado": estado_c.most_common(10),
            "fuente": fuente.most_common(10),
            "pais": pais.most_common(12),
            "exp": exp.most_common(10),
        }
    else:
        recl_charts = None

    context = {
        "allowed": sorted(allowed),
        "por_tipo_json": _to_json(por_tipo),
        "por_mes_json": _to_json(por_mes),
        "por_claim_json": _to_json(por_claim),
        "tiempos": tiempos,
        "auditorias_reparto": auditorias_reparto,
        "auditorias_reparto_json": _to_json(auditorias_reparto),
        "fases_json": _to_json(fases),
        "fases": fases,
        "fases_fin": fases_fin,
        "fases_vivas_n": fases_vivas_n,
        "resultados": resultados,
        "resultados_json": _to_json(resultados),
        "recl": recl,
        "recl_charts_json": _to_json(recl_charts) if recl_charts else "null",
    }
    return render(request, "koru_stats/tickets_stats.html", context)


# ---------------------------------------------------------------------------
# Auditor — Directores/CEO (D1): Salud de corp
# ---------------------------------------------------------------------------

# Días sin conectarse a partir de los cuales un piloto entra en la lista de
# inactivos. 60 es un mes y pico de margen: en EVE la gente se va de vacaciones
# y vuelve, y una lista de bajas con gente de vacaciones no se usa dos veces.
INACTIVO_DIAS = 60

# ⚠ Pregunta por el MAIN pero mira TODOS sus personajes: alguien que juega a
# diario con un alt no está inactivo aunque su main lleve meses sin entrar.
# Mirar solo el main daría bajas equivocadas.
SQL_INACTIVOS = """
SELECT mec.character_id     AS main_id,
       mec.character_name   AS main_name,
       mec.corporation_name AS corp,
       MAX(cau.last_known_login) AS ultimo,
       COUNT(DISTINCT ec.id)     AS n_chars
FROM authentication_userprofile up
JOIN eveonline_evecharacter mec ON mec.id = up.main_character_id
JOIN authentication_characterownership co ON co.user_id = up.user_id
JOIN eveonline_evecharacter ec  ON ec.id = co.character_id
LEFT JOIN corptools_characteraudit cau ON cau.character_id = ec.id
WHERE mec.corporation_id IN %s
GROUP BY mec.character_id, mec.character_name, mec.corporation_name
"""


def _inactivos():
    """
    Quién lleva mucho sin conectarse, y cuánto.

    ★ VA EN SALUD DE CORP, NO EN EL AUDITOR. Son dos acciones distintas: una
    alerta del Auditor dice «investiga esto»; esto dice «decide si le das de
    baja». Mientras estuvieron juntas, dieciséis bajas pendientes le quitaban
    sitio a un awox en la misma lista.
    """
    from datetime import date

    from .models import TrackedCorporation

    corps = list(TrackedCorporation.objects.filter(is_active=True)
                 .values_list("corporation_id", flat=True))
    if not corps:
        return []

    with connection.cursor() as cur:
        cur.execute(SQL_INACTIVOS, [tuple(corps)])
        filas = _fetchall(cur)

    hoy = date.today()
    fuera = []
    for f in filas:
        ultimo = f.get("ultimo")
        if ultimo is None:
            # Sin dato de login no se afirma que esté inactivo: se dice que no
            # se sabe, que es otra cosa y se trata distinto.
            fuera.append({"id": f["main_id"], "name": f["main_name"], "corp": f["corp"],
                          "dias": None, "ultimo": None, "n_chars": f["n_chars"]})
            continue
        dias = (hoy - ultimo.date()).days
        if dias >= INACTIVO_DIAS:
            fuera.append({"id": f["main_id"], "name": f["main_name"], "corp": f["corp"],
                          "dias": dias, "ultimo": ultimo, "n_chars": f["n_chars"]})

    # Lo que se sabe primero; los «sin dato», al final.
    fuera.sort(key=lambda x: (x["dias"] is None, -(x["dias"] or 0)))
    return fuera


@permission_required("koru_stats.auditor_corp_health")
def corp_health_dashboard(request):
    from .models import CorpHealthSnapshot, CohortRetention

    snaps = list(CorpHealthSnapshot.objects.order_by("period"))
    serie = {
        "periods":       [s.period for s in snaps],
        "n_miembros":    [s.n_miembros for s in snaps],
        "altas":         [s.altas for s in snaps],
        "bajas":         [s.bajas for s in snaps],
        "neto":          [s.neto for s in snaps],
        "indice":        [s.indice_salud for s in snaps],
        "churn":         [float(s.churn_pct) for s in snaps],
        "cobertura":     [float(s.cobertura_pct) for s in snaps],
        "participacion": [float(s.participacion_media) for s in snaps],
        "verde":         [s.n_verde for s in snaps],
        "amarillo":      [s.n_amarillo for s in snaps],
        "naranja":       [s.n_naranja for s in snaps],
        "rojo":          [s.n_rojo for s in snaps],
    }
    latest = snaps[-1] if snaps else None
    prev   = snaps[-2] if len(snaps) >= 2 else None

    def _delta(attr):
        if not latest or not prev:
            return None
        return getattr(latest, attr) - getattr(prev, attr)

    kpis = None
    if latest:
        kpis = {
            "n_miembros": latest.n_miembros, "d_miembros": _delta("n_miembros"),
            "altas": latest.altas, "bajas": latest.bajas, "neto": latest.neto,
            "churn": float(latest.churn_pct), "cobertura": float(latest.cobertura_pct),
            "indice": latest.indice_salud, "d_indice": _delta("indice_salud"),
            "lifecycle": (latest.detalle or {}).get("lifecycle_disponible", False),
        }

    OFFSETS = [0, 1, 3, 6, 12]
    coh = {}
    for r in CohortRetention.objects.order_by("cohorte", "offset_meses"):
        coh.setdefault(r.cohorte, {"base": r.base, "vals": {}})
        coh[r.cohorte]["vals"][r.offset_meses] = r.retenidos
    cohort_rows = []
    for c in sorted(coh.keys()):
        base = coh[c]["base"] or 1
        cells = []
        for off in OFFSETS:
            v = coh[c]["vals"].get(off)
            cells.append({"off": off, "n": v,
                          "pct": round(100 * v / base) if v is not None else None})
        cohort_rows.append({"cohorte": c, "base": coh[c]["base"], "cells": cells})

    context = {
        "serie_json": _to_json(serie),
        "kpis": kpis,
        "tiene_datos": bool(snaps),
        "cohort_rows": cohort_rows,
        "cohort_offsets": OFFSETS,
    }
    context["inactivos"] = _inactivos()
    context["inactivo_dias"] = INACTIVO_DIAS
    return render(request, "koru_stats/corp_health_dashboard.html", context)


@permission_required("koru_stats.auditor_corp_health")
def corp_recruitment_dashboard(request):
    """D2: linaje de reclutamiento — reclutador -> reclutas, con retención y riesgo."""
    from collections import defaultdict
    from datetime import date as _date
    from .models import RecruitmentLink, AuditorRiskScore, CharacterOwnershipSnapshot

    links = list(RecruitmentLink.objects.all())
    corp_ids = _get_corp_ids()

    present = set()
    last_snap = (CharacterOwnershipSnapshot.objects.order_by("-snapshot_date")
                 .values_list("snapshot_date", flat=True).first())
    if last_snap:
        present = set(CharacterOwnershipSnapshot.objects.filter(
            snapshot_date=last_snap, corporation_id__in=corp_ids)
            .values_list("main_character_id", flat=True))

    last_period = (AuditorRiskScore.objects.order_by("-period")
                   .values_list("period", flat=True).first())
    risk_by_main = {}
    if last_period:
        for mid, rt, nv in AuditorRiskScore.objects.filter(period=last_period).values_list(
                "main_character_id", "risk_total", "nivel"):
            risk_by_main[mid] = (rt, nv)

    agg = defaultdict(lambda: {"reclutas": 0, "retenidos": 0, "riesgo_sum": 0,
                               "riesgo_n": 0, "en_riesgo": 0, "lista": []})
    for l in links:
        a = agg[l.reclutador_name]
        a["reclutas"] += 1
        ret = l.recluta_main_id in present
        if ret:
            a["retenidos"] += 1
        rt, nv = risk_by_main.get(l.recluta_main_id, (None, None))
        if rt is not None:
            a["riesgo_sum"] += rt
            a["riesgo_n"] += 1
            if nv in ("naranja", "rojo"):
                a["en_riesgo"] += 1
        a["lista"].append({"name": l.recluta_name, "fecha": l.fecha,
                           "retenido": ret, "nivel": nv, "risk": rt})

    reclutadores = []
    for nombre, a in agg.items():
        ret_pct = round(100 * a["retenidos"] / a["reclutas"]) if a["reclutas"] else 0
        riesgo_med = round(a["riesgo_sum"] / a["riesgo_n"]) if a["riesgo_n"] else None
        reclutadores.append({
            "nombre": nombre, "reclutas": a["reclutas"], "retenidos": a["retenidos"],
            "ret_pct": ret_pct, "riesgo_med": riesgo_med, "en_riesgo": a["en_riesgo"],
            "lista": sorted(a["lista"], key=lambda x: x["fecha"] or _date.min, reverse=True),
        })
    reclutadores.sort(key=lambda r: r["reclutas"], reverse=True)

    context = {
        "reclutadores": reclutadores,
        "total_reclutas": len(links),
        "tiene_datos": bool(links),
    }
    return render(request, "koru_stats/corp_recruitment_dashboard.html", context)


@permission_required("koru_stats.auditor_corp_health")
def corp_social_dashboard(request):
    """D3: grafo social — comunidades, hubs, lobos solitarios y salidas en bloque."""
    from datetime import date, timedelta
    from collections import defaultdict
    from .models import (SocialEdge, CharacterKillRecord,
                         CharacterOwnershipSnapshot, CharacterLifecycleEvent)

    ventana = request.GET.get("ventana", "90d")
    try:
        ventana_dias = int("".join(ch for ch in ventana if ch.isdigit()) or 90)
    except ValueError:
        ventana_dias = 90
    cutoff = date.today() - timedelta(days=ventana_dias)

    edges = list(SocialEdge.objects.filter(ventana=ventana).order_by("-peso"))
    name = {}
    grado = defaultdict(int)
    adj = defaultdict(set)
    for e in edges:
        name[e.main_a_id] = e.main_a_name
        name[e.main_b_id] = e.main_b_name
        grado[e.main_a_id] += 1
        grado[e.main_b_id] += 1
        adj[e.main_a_id].add(e.main_b_id)
        adj[e.main_b_id].add(e.main_a_id)
    nodos = set(adj.keys())

    # Union-Find -> comunidades
    parent = {n: n for n in nodos}
    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x
    def union(a, b):
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[ra] = rb
    for e in edges:
        union(e.main_a_id, e.main_b_id)
    comp = defaultdict(list)
    for n in nodos:
        comp[find(n)].append(n)
    comunidades = []
    for miembros in comp.values():
        if len(miembros) >= 3:
            comunidades.append({
                "size": len(miembros),
                "miembros": sorted((name.get(m, str(m)) for m in miembros)),
            })
    comunidades.sort(key=lambda c: c["size"], reverse=True)

    # Presentes ahora
    present = set()
    last_snap = (CharacterOwnershipSnapshot.objects.order_by("-snapshot_date")
                 .values_list("snapshot_date", flat=True).first())
    if last_snap:
        present = set(CharacterOwnershipSnapshot.objects.filter(
            snapshot_date=last_snap, corporation_id__in=_get_corp_ids())
            .values_list("main_character_id", flat=True))

    # Activos en PvP en la ventana (atacantes)
    pvp_actives = {}
    for mid, nm in (CharacterKillRecord.objects.filter(is_loss=False, kill_date__gte=cutoff)
                    .values_list("main_character_id", "main_character_name").distinct()):
        if mid:
            pvp_actives[mid] = nm or str(mid)
    # Lobos: activos en PvP, presentes, sin aristas
    lobos = sorted(nm for mid, nm in pvp_actives.items()
                   if mid in present and mid not in nodos)

    # Hubs por grado
    hubs = sorted(({"name": name.get(m, str(m)), "grado": g} for m, g in grado.items()),
                  key=lambda h: h["grado"], reverse=True)[:15]

    # Top conexiones
    top_edges = [{"a": e.main_a_name, "b": e.main_b_name, "peso": e.peso} for e in edges[:25]]

    # Salidas en bloque: leavers recientes (30d) socialmente conectados
    desde_salidas = date.today() - timedelta(days=30)
    leavers = {}
    for mid, f in (CharacterLifecycleEvent.objects.filter(
            evento__in=["salio_corp", "borrado_auth"], fecha__date__gte=desde_salidas)
            .values_list("main_character_id", "fecha")):
        if mid:
            leavers[mid] = f
    salidas_bloque = []
    if leavers:
        lset = set(leavers.keys())
        lp = {n: n for n in lset}
        def lfind(x):
            while lp[x] != x:
                lp[x] = lp[lp[x]]; x = lp[x]
            return x
        for e in edges:
            if e.main_a_id in lset and e.main_b_id in lset:
                ra, rb = lfind(e.main_a_id), lfind(e.main_b_id)
                if ra != rb:
                    lp[ra] = rb
        lcomp = defaultdict(list)
        for n in lset:
            lcomp[lfind(n)].append(n)
        for miembros in lcomp.values():
            if len(miembros) >= 2:
                salidas_bloque.append({
                    "miembros": sorted(name.get(m, str(m)) for m in miembros),
                    "size": len(miembros),
                })
        salidas_bloque.sort(key=lambda c: c["size"], reverse=True)

    context = {
        "ventana": ventana,
        "tiene_datos": bool(edges),
        "n_aristas": len(edges),
        "n_nodos": len(nodos),
        "comunidades": comunidades[:15],
        "hubs": hubs,
        "top_edges": top_edges,
        "lobos": lobos,
        "salidas_bloque": salidas_bloque,
    }
    return render(request, "koru_stats/corp_social_dashboard.html", context)


# ---------------------------------------------------------------------------
# Tax lunar — F4: Gestion (director)
#
# La deteccion PROPONE, el director DISPONE. Aqui no se decide nada solo: se
# enseña el desglose mineral a mineral y el director valida con una nota, que
# queda como registro de por que se acepto (o no) una compensacion.
# ---------------------------------------------------------------------------

@permission_required("koru_stats.moon_tax_admin")
def moon_tax_gestion(request):
    from .models import MoonTaxContract, MoonTaxLedger

    periodos = list(
        MoonTaxLedger.objects.values_list("period", flat=True).distinct().order_by("-period")
    )
    period = request.GET.get("periodo") or (periodos[0] if periodos else None)

    filas = MoonTaxLedger.objects.filter(period=period) if period else MoonTaxLedger.objects.none()

    pilotos = {}
    for l in filas:
        p = pilotos.setdefault(l.main_char_id, {
            "main_char_id": l.main_char_id,
            "nombre":       l.main_name or f"Unknown ({l.main_char_id})",
            "minerales":    [],
            "debe": 0, "entregado": 0, "pendiente": 0,
            "validado": True, "notes": "", "validado_por": None, "validado_at": None,
        })
        pend = l.pendiente
        p["minerales"].append({
            "ore": l.base_name, "group_id": l.group_id, "tasa": l.tasa,
            "unidades": l.unidades_minadas, "debe": l.debe,
            "entregado": l.entregado, "pendiente": pend,
            "pct": round(100 * l.entregado / l.debe, 1) if l.debe else 0,
        })
        p["debe"]      += l.debe
        p["entregado"] += l.entregado
        p["pendiente"] += pend
        if not l.validado:
            p["validado"] = False
        if l.notes:
            p["notes"] = l.notes
        if l.validado_por:
            p["validado_por"] = l.validado_por.username
            p["validado_at"]  = l.validado_at

    for p in pilotos.values():
        p["minerales"].sort(key=lambda x: -x["debe"])
        p["pct"] = round(100 * p["entregado"] / p["debe"], 1) if p["debe"] else 0

    lista = sorted(pilotos.values(), key=lambda x: -x["pendiente"])

    # Contratos detectados de esos pilotos (todos, no solo del periodo: un pago
    # puede llegar en cualquier momento y cubrir meses anteriores)
    mains = list(pilotos.keys())
    contratos = (MoonTaxContract.objects
                 .filter(main_char_id__in=mains)
                 .prefetch_related("items")
                 .order_by("-date_issued")) if mains else MoonTaxContract.objects.none()

    por_piloto = {}
    for c in contratos:
        por_piloto.setdefault(c.main_char_id, []).append(c)
    for p in lista:
        p["contratos"] = por_piloto.get(p["main_char_id"], [])

        # Resumen visual para la columna "Contrato": de un vistazo, si hay
        # contrato y si esta como debe. Un `outstanding` existe pero NO esta
        # aceptado, asi que no cuenta como entregado.
        cs = {"total": 0, "aceptado": 0, "esperando": 0, "revisar": 0, "borrado": 0}
        avisos = []
        for c in p["contratos"]:
            cs["total"] += 1
            if c.estado == MoonTaxContract.ESTADO_REVISAR:
                cs["revisar"] += 1
            if c.esi_status == "finished":
                cs["aceptado"] += 1
            elif c.esi_status == "outstanding":
                cs["esperando"] += 1
            else:
                cs["borrado"] += 1
            if c.aviso:
                avisos.append(c.aviso)
        cs["aviso"] = " · ".join(sorted(set(avisos)))[:200]

        if not cs["total"]:
            cs["clase"], cs["texto"] = "secondary", "Sin contrato"
        elif cs["revisar"]:
            cs["clase"], cs["texto"] = "danger", "Con incidencias"
        elif p["pendiente"] > 0:
            cs["clase"], cs["texto"] = "warning", "Incompleto"
        elif cs["esperando"]:
            cs["clase"], cs["texto"] = "info", "Sin aceptar"
        else:
            cs["clase"], cs["texto"] = "success", "Correcto"
        p["cs"] = cs

    huerfanos = (MoonTaxContract.objects.filter(main_char_id__isnull=True)
                 .prefetch_related("items").order_by("-date_issued"))

    context = {
        "periodos":   periodos,
        "period":     period,
        "lista":      lista,
        "huerfanos":  huerfanos,
        "kpi_debe":       sum(p["debe"] for p in lista),
        "kpi_entregado":  sum(p["entregado"] for p in lista),
        "kpi_pendiente":  sum(p["pendiente"] for p in lista),
        "kpi_validados":  sum(1 for p in lista if p["validado"]),
        "kpi_pilotos":    len(lista),
        "kpi_contratos":  contratos.count() if mains else 0,
        "kpi_revisar":    sum(1 for c in contratos if c.estado == MoonTaxContract.ESTADO_REVISAR) if mains else 0,
        "moon_ore_groups": MOON_ORE_GROUPS,
    }
    return render(request, "koru_stats/moon_tax_gestion.html", context)


@permission_required("koru_stats.moon_tax_admin")
def moon_tax_validar(request, main_char_id):
    """
    Congela el saldo de un piloto en un periodo.

    A partir de aqui la fila es un asiento contable y deja de recalcularse: los
    contratos de EVE se borran (hay 81.530 en `deleted`) y un saldo calculado en
    vivo haria reaparecer como moroso a quien si pago.
    """
    from django.shortcuts import redirect
    from django.urls import reverse
    from django.utils import timezone
    from .models import MoonTaxLedger

    period = request.POST.get("periodo") or ""
    notes  = (request.POST.get("notes") or "").strip()
    accion = request.POST.get("accion") or "validar"

    filas = MoonTaxLedger.objects.filter(main_char_id=main_char_id, period=period)
    if accion == "reabrir":
        filas.update(validado=False, validado_por=None, validado_at=None,
                     saldo_cerrado=0, notes=notes)
    else:
        ahora = timezone.now()
        for l in filas:
            l.saldo_cerrado = max(l.debe - l.entregado, 0)
            l.validado      = True
            l.validado_por  = request.user
            l.validado_at   = ahora
            l.notes         = notes
            l.save(update_fields=["saldo_cerrado", "validado", "validado_por",
                                  "validado_at", "notes"])

    return redirect(f"{reverse('koru_stats:moon_tax_gestion')}?periodo={period}")


# ---------------------------------------------------------------------------
# Tax lunar — F3: Mi Tax Lunar (piloto)
#
# Que el piloto vea que debe, que ha entregado y su saldo SIN tener que
# preguntarle a un director. Agrega sus alts bajo el main, igual que el resto
# del modulo.
# ---------------------------------------------------------------------------

def _moon_tax_mi_ctx(request):
    """
    Contexto de «Mi Tax Lunar». Lo usan la pantalla propia y la pestaña del
    dashboard personal, para no duplicar la logica en dos sitios.
    Devuelve None si el usuario no tiene main.
    """
    from .models import MoonTaxConfig, MoonTaxContract, MoonTaxLedger

    try:
        main = request.user.profile.main_character
    except Exception:
        main = None
    if not main:
        return None

    main_id = main.character_id
    filas = MoonTaxLedger.objects.filter(main_char_id=main_id)

    periodos = sorted({l.period for l in filas}, reverse=True)
    period = request.GET.get("periodo") or (periodos[0] if periodos else None)

    minerales, debe, entregado, pendiente = [], 0, 0, 0
    validado, notes, validado_at = bool(period), "", None
    for l in filas:
        if l.period != period:
            continue
        pend = l.pendiente
        minerales.append({
            "ore": l.base_name, "group_id": l.group_id, "tasa": l.tasa,
            "unidades": l.unidades_minadas, "debe": l.debe,
            "entregado": l.entregado, "pendiente": pend,
        })
        debe += l.debe
        entregado += l.entregado
        pendiente += pend
        if not l.validado:
            validado = False
        if l.notes:
            notes = l.notes
        if l.validado_at:
            validado_at = l.validado_at
    minerales.sort(key=lambda x: -x["debe"])

    # Texto listo para pegar en el contrato de EVE, solo con lo que falta
    lineas = []
    if pendiente:
        lineas.append(f"=== Tax Lunar Rekium \u2014 {main.character_name} \u2014 {period} ===")
        for m in sorted(minerales, key=lambda x: x["ore"]):
            if m["pendiente"] > 0:
                lineas.append("Compressed {}: {:,}".format(m["ore"], m["pendiente"]))
        lineas.append("--- {:,} comprimidos \u2014 {:,.1f} m3 ---".format(
            pendiente, pendiente * VOLUMEN_COMPRIMIDO_M3))

    # Saldo historico de todos los periodos
    historico = {}
    for l in filas:
        h = historico.setdefault(l.period, {"period": l.period, "debe": 0,
                                            "entregado": 0, "pendiente": 0,
                                            "validado": True})
        h["debe"] += l.debe
        h["entregado"] += l.entregado
        h["pendiente"] += l.pendiente
        if not l.validado:
            h["validado"] = False
    historico = sorted(historico.values(), key=lambda x: x["period"], reverse=True)

    cfg = MoonTaxConfig.objects.filter(is_active=True).first()
    destino = None
    try:
        from .models import MoonTaxRecipient
        destino = MoonTaxRecipient.objects.filter(is_active=True).first()
    except Exception:
        pass

    return {
        "main":        main,
        "periodos":    periodos,
        "period":      period,
        "minerales":   minerales,
        "debe":        debe,
        "entregado":   entregado,
        "pendiente":   pendiente,
        "pct":         round(100 * entregado / debe, 1) if debe else 0,
        "validado":    validado,
        "validado_at": validado_at,
        "notes":       notes,
        "m3":          round(pendiente * VOLUMEN_COMPRIMIDO_M3, 1),
        "contrato":    "\n".join(lineas) if lineas else "",
        "contratos":   (MoonTaxContract.objects.filter(main_char_id=main_id)
                        .prefetch_related("items").order_by("-date_issued")),
        "historico":   historico,
        "total_pendiente": sum(h["pendiente"] for h in historico),
        "tax_config":  cfg,
        "destino":     destino,
        "moon_ore_groups": MOON_ORE_GROUPS,
    }


@login_required
@permission_required("koru_stats.basic_access")
def moon_tax_mi(request):
    mt = _moon_tax_mi_ctx(request)
    return render(request, "koru_stats/moon_tax_mi.html",
                  {"mt": mt, "sin_main": mt is None})


# ---------------------------------------------------------------------------
# Rentabilidad de lunas (R2) — Koru Direccion
#
# DOS cuentas distintas, y las dos importan a un director:
#   CORP     -> ingresa el TAX (+ alquiler). Responde a "¿el Athanor se paga solo?"
#   MIEMBROS -> ingresan el valor extraido. Responde a "¿merece la pena minar aqui?"
#
# El valor va al 85% (reprocesado): nadie opera mineral lunar en crudo ni
# comprimido, lo normal es reprocesar y vender el material.
# ---------------------------------------------------------------------------

SQL_LUNAS_ESTRUCTURAS = """
    SELECT DISTINCT f.structure_id,
           COALESCE(el.location_name, st.name, CONCAT('Structure ', f.structure_id)) AS nombre,
           eci.corporation_id   AS corp_id,
           eci.corporation_name AS corp_name
    FROM moons_moonfrack f
    JOIN corptools_structure          st  ON st.structure_id = f.structure_id
    JOIN corptools_corporationaudit   ca  ON ca.id           = st.corporation_id
    JOIN eveonline_evecorporationinfo eci ON eci.id          = ca.corporation_id
    LEFT JOIN corptools_evelocation   el  ON el.location_id  = f.structure_id
    WHERE eci.corporation_id IN ({corps})
"""

SQL_LUNAS_MINADO = """
    SELECT it.id                                   AS type_id,
           it.name                                 AS ore,
           ig.id                                   AS group_id,
           it.volume                               AS volumen,
           SUM(mo.quantity)                        AS unidades,
           ROUND(SUM(mo.quantity * it.volume), 2)  AS m3
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype  it ON it.id = mo.type_id
    JOIN eve_sde_itemgroup ig ON ig.id = it.group_id
    WHERE mo.structure_id = %s
      AND mo.last_updated >= %s AND mo.last_updated < %s
    GROUP BY it.id, it.name, ig.id, it.volume
"""


def _precios_reprocesado():
    """{type_id: ISK por unidad al 85%}. Ver koru-moon-tax-contrato-redondeo."""
    from .models import OreMarketPrice
    return {p.type_id: float(p.price_reprocessed or 0)
            for p in OreMarketPrice.objects.all().only("type_id", "price_reprocessed")}


def _coste_estructuras():
    """{structure_id: (coste_dia, fecha_foto, consumo, bloques)} de la ultima foto."""
    from .models import MoonFuelSnapshot
    out = {}
    for f in MoonFuelSnapshot.objects.order_by("structure_id", "-fecha"):
        if f.structure_id not in out:
            out[f.structure_id] = (float(f.coste_dia or 0), f.fecha,
                                   float(f.consumo_hora or 0), f.bloques)
    return out


def _tarifas_alianza():
    """
    Tarifas por fractura. Devuelve (por_estructura, por_defecto), cada una como
    lista de (valid_from, isk) ordenada de mas reciente a mas antigua.
    """
    from .models import MoonAllianceFee
    por_str, defecto = {}, []
    for f in MoonAllianceFee.objects.order_by("-valid_from"):
        item = (f.valid_from, float(f.isk_por_fractura or 0))
        if f.structure_id:
            por_str.setdefault(int(f.structure_id), []).append(item)
        else:
            defecto.append(item)
    return por_str, defecto


def _tarifa_en(fecha, sid, por_str, defecto):
    """La tarifa vigente en esa fecha. La especifica de la luna manda."""
    if fecha is None:
        return 0.0
    d = fecha.date() if hasattr(fecha, "date") else fecha
    for lista in (por_str.get(sid, []), defecto):
        for desde, isk in lista:          # ya vienen de mas reciente a mas vieja
            if desde <= d:
                return isk
    return 0.0


def _alquileres():
    """{moon_id: ISK/mes}. La tabla existe pero suele estar vacia."""
    try:
        with connection.cursor() as cursor:
            cursor.execute("SELECT moon_id, price FROM moons_moonrental "
                           "WHERE end_date IS NULL OR end_date > NOW()")
            return {int(m): float(p or 0) for m, p in cursor.fetchall()}
    except Exception:
        return {}


def _lunas_pyl():
    """P&L por estructura y fractura. Devuelve lista de estructuras."""
    from django.utils import timezone
    from .models import MoonTaxConfig

    corp_ids = _get_corp_ids()
    if not corp_ids:
        return []

    with connection.cursor() as cursor:
        cursor.execute(SQL_LUNAS_ESTRUCTURAS.format(
            corps=",".join(["%s"] * len(corp_ids))), list(corp_ids))
        estructuras = _fetchall(cursor)
    if not estructuras:
        return []

    cfg = MoonTaxConfig.objects.filter(is_active=True).first()
    rates = cfg.rates_by_group if cfg else {}
    precios = _precios_reprocesado()
    costes = _coste_estructuras()
    fracturas = _fracturas_por_estructura(
        [int(e["structure_id"]) for e in estructuras], None, None)
    tarifas_str, tarifas_def = _tarifas_alianza()
    ahora = timezone.now()

    salida = []
    for e in estructuras:
        sid = int(e["structure_id"])
        info = fracturas.get(sid) or {}
        coste_dia, fecha_foto, consumo, bloques = costes.get(sid, (0.0, None, 0.0, 0))

        lista = []
        for f in info.get("lista", []):
            desde, hasta = _dia(f["arrival"]), f["hasta"]
            dias = max((min(hasta, ahora) - desde).total_seconds() / 86400, 0)

            with connection.cursor() as cursor:
                cursor.execute(SQL_LUNAS_MINADO, [sid, _naive(desde), _naive(hasta)])
                minado = _fetchall(cursor)

            valor = tax_comp = tax_isk = 0.0
            for r in minado:
                u = int(r["unidades"] or 0)
                px = precios.get(int(r["type_id"]), 0.0)
                tasa = rates.get(int(r["group_id"]), 0)
                valor    += u * px
                tax_comp += u * tasa            # comprime 1:1
                tax_isk  += u * tasa * px

            # Lo que se quedo sin minar, valorado por su mineral base
            perdido_isk = 0.0
            for d in f["detalle"]:
                if d["perdido"] <= 0:
                    continue
                tid = next((int(r["type_id"]) for r in minado if r["ore"] == d["ore"]), None)
                vol = next((float(r["volumen"] or 10) for r in minado if r["ore"] == d["ore"]), 10.0)
                if tid:
                    perdido_isk += (d["perdido"] / max(vol, 0.01)) * precios.get(tid, 0.0)

            coste = coste_dia * dias
            # Lo que la alianza cobra por fracturar. No sale de ninguna API: lo
            # declara un director en MoonAllianceFee.
            tarifa = _tarifa_en(f["arrival"], sid, tarifas_str, tarifas_def)
            lista.append({
                **f,
                "tarifa":      tarifa,
                "dias":        round(dias, 1),
                "valor":       valor,
                "perdido_isk": perdido_isk,
                "tax_comp":    int(round(tax_comp)),
                "tax_isk":     tax_isk,
                "coste":       coste,
                "margen_corp": tax_isk - coste - tarifa,
                "coste_estimado": bool(fecha_foto and not (desde.date() <= fecha_foto <= min(hasta, ahora).date())),
            })

        salida.append({
            "structure_id": sid,
            "nombre":       e["nombre"],
            "corp":         e["corp_name"],
            "fracturas":    lista,
            "coste_dia":    coste_dia,
            "coste_mes":    coste_dia * 30,
            "consumo":      consumo,
            "bloques":      bloques,
            "fecha_foto":   fecha_foto,
            "ultima":       lista[0] if lista else None,
            "n_fracturas":  len(lista),
            "valor":        sum(x["valor"] for x in lista),
            "perdido_isk":  sum(x["perdido_isk"] for x in lista),
            "tax_isk":      sum(x["tax_isk"] for x in lista),
            "coste":        sum(x["coste"] for x in lista),
            "tarifa":       sum(x["tarifa"] for x in lista),
            "margen_corp":  sum(x["margen_corp"] for x in lista),
            # Ociosa = encendida, SIN fractura programada y la ultima llego hace
            # mas de 30 dias. Antes se miraba el indice 0 de la lista completa,
            # pero las futuras se descartaban despues de asignarlo: la luna que
            # producia salia "ociosa" y la parada desde marzo, "en curso".
            "proxima":      info.get("proxima"),
            "dias_sin":     info.get("dias_sin_fractura"),
            "ociosa":       bool(
                                not info.get("proxima")
                                and (info.get("dias_sin_fractura") is None
                                     or info.get("dias_sin_fractura") > 30)
                            ),
            "activa":       bool(info.get("proxima")
                                 or (info.get("dias_sin_fractura") is not None
                                     and info.get("dias_sin_fractura") <= 30)),
        })

    salida.sort(key=lambda x: x["margen_corp"])
    return salida


@permission_required("koru_stats.auditor_corp_health")
def corp_moons_dashboard(request):
    lunas = _lunas_pyl()
    alquileres = _alquileres()

    context = {
        "lunas":        lunas,
        "alquileres":   alquileres,
        "kpi_valor":    sum(l["valor"] for l in lunas),
        "kpi_perdido":  sum(l["perdido_isk"] for l in lunas),
        "kpi_tax":      sum(l["tax_isk"] for l in lunas),
        "kpi_coste_mes": sum(l["coste_mes"] for l in lunas),
        "kpi_tarifa":   sum(l["tarifa"] for l in lunas),
        "kpi_margen":   sum(l["margen_corp"] for l in lunas),
        "kpi_lunas":    len(lunas),
        "kpi_ociosas":  sum(1 for l in lunas if l["ociosa"] and l["coste_dia"]),
    }
    return render(request, "koru_stats/corp_moons_dashboard.html", context)


# ---------------------------------------------------------------------------
# Regalos de la fiesta — R2: "Mi aportacion"
#
# Pagina propia y no una pestana de Mi Dashboard, por el mismo criterio que
# "Mi Tax Lunar": son preguntas distintas. Mi Dashboard responde "como voy este
# mes"; esto responde "que he dado y en que rango caigo".
#
# Pero a diferencia del tax, esto es ESTACIONAL: sin campana abierta, ni la
# entrada del menu ni la tarjeta del dashboard se pintan.
# ---------------------------------------------------------------------------

def _gift_mi_ctx(request):
    """Contexto de la aportacion del usuario. None si no tiene main."""
    from .models import GiftCampaign, GiftContribution

    try:
        main = request.user.profile.main_character
    except Exception:
        main = None
    if not main:
        return None

    campaign = (GiftCampaign.objects
                .filter(estado=GiftCampaign.ESTADO_ABIERTA)
                .order_by("-ventana_desde").first())
    if not campaign:
        return {"main": main, "campaign": None}

    aportaciones = list(
        GiftContribution.que_cuentan(
            GiftContribution.objects.filter(campaign=campaign, main_char_id=main.character_id))
        .prefetch_related("items")
        .order_by("-fecha")
    )

    total = sum((a.valor_final or 0) for a in aportaciones)
    marcadas = sum(1 for a in aportaciones if a.estado == GiftContribution.ESTADO_REVISAR)

    # ★ Un BPC o algo sin mercado vale 0 HASTA que un director lo valore, asi que
    # el total sale corto y el rango puede parecer mas bajo del que toca. Decirlo
    # importa: sin esto, alguien que aporto un blueprint lee "Sin clasificar" y
    # entiende que se ha quedado fuera, cuando lo que pasa es que aun no se ha
    # contado lo suyo.
    pendiente_valorar = sum(
        1 for a in aportaciones for i in a.items.all() if i.requiere_valoracion)

    # Rango actual = el ultimo cuyo umbral se alcanza; siguiente = el primero que no
    rango = siguiente = None
    for t in campaign.tiers.order_by("orden"):
        if total >= t.umbral_min:
            rango = t
        elif siguiente is None:
            siguiente = t

    falta = progreso = None
    if siguiente:
        falta = siguiente.umbral_min - total
        base = rango.umbral_min if rango else 0
        tramo = siguiente.umbral_min - base
        progreso = int(min(100, max(0, (total - base) * 100 / tramo))) if tramo else 0

    return {
        "main": main, "campaign": campaign,
        "aportaciones": aportaciones, "num": len(aportaciones),
        "total": total, "marcadas": marcadas,
        "pendiente_valorar": pendiente_valorar,
        "rango": rango, "siguiente": siguiente, "falta": falta, "progreso": progreso,
        "destinos": list(campaign.recipients.filter(is_active=True)),
        "premios": _mis_premios(campaign, main.character_id),
    }


def _mis_premios(campaign, main_id):
    """
    ★ (0.80) Lo que le ha tocado al piloto y en qué punto está la entrega.

    ⚠ SIN DESTRIPAR: el sorteo se resuelve entero al pulsar «Sortear», antes de
    girar en directo. Un premio solo se enseña cuando ya hay contrato puesto
    (eso es después de la gala) o cuando el día de la fiesta ya ha pasado.
    """
    from django.utils import timezone
    from .models import GiftDelivery, Raffle, RaffleDraw
    E = GiftDelivery
    pasado = bool(campaign.fecha_evento and timezone.localdate() > campaign.fecha_evento)
    draws = (RaffleDraw.objects
             .filter(raffle__campaign=campaign, raffle__estado=Raffle.ESTADO_SORTEADO,
                     entrant__main_char_id=main_id)
             .select_related("raffle", "prize", "prize__contribution")
             .order_by("raffle__orden", "orden"))
    salida = []
    for d in draws:
        entrega = GiftDelivery.objects.filter(draw=d).first()
        estado = entrega.estado if entrega else E.ESTADO_ASIGNADO
        if estado == E.ESTADO_ASIGNADO and not pasado:
            continue
        p = d.prize
        if p.contenido:
            lineas = p.contenido
        elif p.contribution_id:
            lineas = [{"n": i.type_name, "q": i.quantity, "v": float(i.valor_linea or 0), "tid": i.type_id}
                      for i in p.contribution.items.all().order_by("-valor_linea")]
            if p.contribution.reward:
                lineas.append({"n": "ISK", "q": 0, "v": float(p.contribution.reward), "tid": None})
        else:
            lineas = []
        salida.append({
            "ruleta": d.raffle.nombre, "premio": p.etiqueta, "valor": p.valor, "type_id": p.type_id,
            "lineas": lineas, "estado": estado, "titulo": f"Yoiul #{d.pk}",
        })
    return salida


@login_required
@permission_required("koru_stats.gift_access")
def gift_mi(request):
    g = _gift_mi_ctx(request)
    return render(request, "koru_stats/gift_mi.html",
                  {"g": g, "sin_main": g is None})


# ---------------------------------------------------------------------------
# Regalos — R3b: gestion de aportaciones (directores)
#
# Hasta ahora validar y ajustar valores obligaba a pasar por el admin de Django.
# Esta es la pantalla donde un director hace su trabajo: ve lo detectado, ajusta
# lo que el mercado no sostiene y valida congelando la foto.
#
# El principio de siempre: la deteccion PROPONE, el director DISPONE. Por eso se
# guardan los DOS valores —el que dijo el mercado y el que dijo la persona— y la
# nota explica el porque.
# ---------------------------------------------------------------------------

def _gift_gestion_ctx(request, campaign):
    from .models import GiftContribution

    qs = (GiftContribution.objects
          .filter(campaign=campaign)
          .prefetch_related("items")
          .select_related("validado_por")
          .order_by("-fecha"))

    estado = request.GET.get("estado") or ""
    origen = request.GET.get("origen") or ""
    if estado:
        qs = qs.filter(estado=estado)
    if origen:
        qs = qs.filter(origen=origen)

    aportaciones = list(qs)

    # Los KPI se calculan sobre TODA la campaña, no sobre el filtro: si no, al
    # filtrar por "revisar" el total aportado bajaria y pareceria que se ha
    # perdido dinero.
    todas = list(GiftContribution.objects.filter(campaign=campaign).prefetch_related("items"))
    # Lo personal sin validar NO es vivo: es lo que le llego al CEO, no lo que
    # se regalo. Si contase, un pago cualquiera metería a alguien en un rango.
    vivas = [a for a in todas if a.cuenta]

    por_main = {}
    for a in vivas:
        if a.main_char_id:
            por_main.setdefault(a.main_char_id, {"nombre": a.main_name, "total": 0})
            por_main[a.main_char_id]["total"] += (a.valor_final or 0)

    tiers = list(campaign.tiers.order_by("orden"))
    for datos in por_main.values():
        rango = None
        for t in tiers:
            if datos["total"] >= t.umbral_min:
                rango = t
        datos["rango"] = rango.nombre if rango else ""

    ranking = sorted(por_main.values(), key=lambda d: -float(d["total"]))

    return {
        "campaign": campaign,
        "aportaciones": aportaciones,
        "ranking": ranking,
        "filtro_estado": estado,
        "filtro_origen": origen,
        "fondo": _fondo(campaign),
        "kpi": {
            "total": sum((a.valor_final or 0) for a in vivas),
            "aportantes": len(por_main),
            "entregas": len(vivas),
            "por_revisar": sum(1 for a in todas if a.estado == GiftContribution.ESTADO_REVISAR),
            "validadas": sum(1 for a in vivas if a.estado == GiftContribution.ESTADO_VALIDADA),
            "sin_valorar": sum(1 for a in vivas for i in a.items.all() if i.requiere_valoracion),
            "sin_main": sum(1 for a in vivas if a.sin_main),
        },
        "estados": GiftContribution.ESTADOS,
        "origenes": GiftContribution.ORIGENES,
    }


def _gift_buscar_main(texto):
    """(main_char_id, main_name) a partir del nombre o el id de CUALQUIER personaje suyo."""
    from django.db import connection

    from .tasks import _resolve_mains

    t = (texto or "").strip()
    with connection.cursor() as c:
        if t.isdigit():
            c.execute("SELECT character_id FROM eveonline_evecharacter WHERE character_id = %s", [int(t)])
        else:
            c.execute("SELECT character_id FROM eveonline_evecharacter WHERE character_name = %s", [t])
        fila = c.fetchone()
    if not fila:
        return None
    return _resolve_mains([int(fila[0])]).get(int(fila[0]))


def _fondo(campaign):
    """
    El bote de la fiesta: lo aportado en ISK, lo comprometido y lo que queda.

    ⚠ COMPRAR CON EL FONDO ES UN TRASPASO, NO VALOR NUEVO. Si el CEO compra una
    Gila de 500 M con el bote y la mete como premio, ese ISK ya se contó cuando
    entró como aportación. Sumarlo otra vez inflaría el «valor de la fiesta» y
    cualquiera que eche la cuenta a mano nos pillaría.
    """
    from django.db.models import Sum

    from .models import GiftContribution, RafflePrize

    entrado = (GiftContribution.que_cuentan(
                   GiftContribution.objects.filter(campaign=campaign, origen=GiftContribution.ORIGEN_ISK))
               .aggregate(t=Sum("valor_estimado"))["t"] or 0)

    comprometido = (RafflePrize.objects
                    .filter(raffle__campaign=campaign)
                    .aggregate(t=Sum("isk_del_fondo"))["t"] or 0)

    return {
        "entrado": entrado,
        "comprometido": comprometido,
        "disponible": entrado - comprometido,
        "pasado": comprometido > entrado,
    }


@login_required
@permission_required("koru_stats.gift_manage")
def gift_gestion(request):
    from .models import GiftCampaign

    campaign = (GiftCampaign.objects
                .filter(estado=GiftCampaign.ESTADO_ABIERTA)
                .order_by("-ventana_desde").first())
    if not campaign:
        campaign = GiftCampaign.objects.order_by("-ventana_desde").first()
    if not campaign:
        return render(request, "koru_stats/gift_gestion.html", {"sin_campana": True})

    return render(request, "koru_stats/gift_gestion.html", _gift_gestion_ctx(request, campaign))


@login_required
@permission_required("koru_stats.gift_manage")
def gift_validar(request, pk):
    """
    Validar, ajustar el valor o descartar una aportacion.

    ★ Al VALIDAR se congela: el precio es el del momento en que se aporto y a
    partir de ahi `sync_gift_contributions` se salta esa fila. Si se recalculara,
    el valor cambiaria con el mercado y lo que decidio el director dejaria de
    ser lo que dice el sistema.
    """
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse
    from django.utils import timezone

    from .models import GiftContribution

    if request.method != "POST":
        return redirect(reverse("koru_stats:gift_gestion"))

    a = GiftContribution.objects.filter(pk=pk).first()
    if not a:
        messages.error(request, "Esa aportación ya no existe.")
        return redirect(reverse("koru_stats:gift_gestion"))

    accion = request.POST.get("accion") or "validar"
    nota   = (request.POST.get("nota") or "").strip()
    valor  = (request.POST.get("valor") or "").strip()

    if accion == "descartar":
        if not nota:
            messages.error(request, "Descartar pide una nota: alguien preguntará por qué.")
            return redirect(reverse("koru_stats:gift_gestion"))
        a.estado = GiftContribution.ESTADO_DESCARTADA
        a.nota = nota
        a.validado_por = request.user
        a.validado_en = timezone.now()
        a.save(update_fields=["estado", "nota", "validado_por", "validado_en"])
        messages.warning(request, f"Descartada la aportación de {a.main_name or a.donante_name}.")
        return redirect(reverse("koru_stats:gift_gestion"))

    if accion == "reabrir":
        a.estado = GiftContribution.ESTADO_DETECTADA
        a.validado_por = None
        a.validado_en = None
        a.nota = nota
        a.save(update_fields=["estado", "validado_por", "validado_en", "nota"])
        messages.info(request, "Reabierta: volverá a entrar en el siguiente sync.")
        return redirect(reverse("koru_stats:gift_gestion"))

    # ★ Anotarselo a OTRA persona: el regalo llega al CEO en nombre de alguien,
    # o desde un personaje que no esta en el Auth. Se busca por nombre o id de
    # cualquier personaje suyo y se apunta a su main.
    persona = (request.POST.get("persona") or "").strip()
    reasignar = None
    if persona:
        reasignar = _gift_buscar_main(persona)
        if not reasignar:
            messages.error(request, f"No encuentro a «{persona}» en el Auth (ni a ningún personaje suyo).")
            return redirect(reverse("koru_stats:gift_gestion"))
        if reasignar[0] == a.main_char_id:
            reasignar = None
        elif not nota:
            messages.error(request, "Anotárselo a otra persona pide una nota explicando por qué.")
            return redirect(reverse("koru_stats:gift_gestion"))

    # validar, con ajuste de valor opcional
    if valor:
        from decimal import InvalidOperation
        try:
            # admite "1.500.000.000", "1500000000" y "1,5e9" no
            limpio = valor.replace(".", "").replace(" ", "").replace(",", ".")
            nuevo = Decimal(limpio)
        except (InvalidOperation, ValueError):
            messages.error(request, f"No entiendo el valor «{valor}».")
            return redirect(reverse("koru_stats:gift_gestion"))
        if nuevo != (a.valor_ajustado or a.valor_estimado):
            if not nota:
                messages.error(request, "Cambiar el valor pide una nota explicando por qué.")
                return redirect(reverse("koru_stats:gift_gestion"))
            a.valor_ajustado = nuevo

    campos = ["valor_ajustado", "estado", "nota", "validado_por", "validado_en"]
    if reasignar:
        a.main_char_id, a.main_name = reasignar
        a.sin_main = False
        campos += ["main_char_id", "main_name", "sin_main"]

    a.estado = GiftContribution.ESTADO_VALIDADA
    a.nota = nota or a.nota
    a.validado_por = request.user
    a.validado_en = timezone.now()
    a.save(update_fields=campos)
    messages.success(request, f"Validada la aportación de {a.main_name or a.donante_name}.")
    return redirect(reverse("koru_stats:gift_gestion"))


# ---------------------------------------------------------------------------
# Regalos — R3b: pantalla de sorteos
#
# Aqui vive todo lo que el dia de la fiesta hay que poder hacer sin shell:
# construir el roster (por filtro o a mano), llenar la bolsa de premios (a mano,
# desde aportaciones o pegando el hangar), cerrar publicando el hash y sortear.
#
# El POST va por un despachador con `accion` en vez de una vista por cosa: son
# diez acciones pequeñas sobre el mismo objeto y partirlas en diez URLs solo
# añade sitios donde perderse.
# ---------------------------------------------------------------------------

def _campana_actual():
    from .models import GiftCampaign
    return (GiftCampaign.objects.filter(estado=GiftCampaign.ESTADO_ABIERTA)
            .order_by("-ventana_desde").first()
            or GiftCampaign.objects.order_by("-ventana_desde").first())


@login_required
@permission_required("koru_stats.gift_manage")
def gift_sorteos(request):
    """Listado de sorteos de la campaña."""
    campaign = _campana_actual()
    if not campaign:
        return render(request, "koru_stats/gift_sorteos.html", {"sin_campana": True})

    sorteos = []
    for r in campaign.raffles.prefetch_related("entrants", "prizes", "draws").order_by("orden", "id"):
        sorteos.append({
            "r": r,
            "participantes": r.entrants.count(),
            "premios": r.prizes.count(),
            "resultados": r.draws.count(),
            # Un sorteo especial que no deja ver su roster antes de tiempo
            "oculto": r.tipo == r.TIPO_ESPECIAL and not request.user.has_perm("koru_stats.gift_ceo"),
        })
    return render(request, "koru_stats/gift_sorteos.html",
                  {"campaign": campaign, "sorteos": sorteos, "fondo": _fondo(campaign)})


@login_required
@permission_required("koru_stats.gift_manage")
def gift_sorteo(request, pk):
    """Detalle de un sorteo: roster, bolsa y resultados."""
    from .models import GiftContribution, Raffle

    r = (Raffle.objects
         .filter(pk=pk)
         .prefetch_related("entrants", "prizes__contribution", "draws__entrant", "draws__prize")
         .first())
    if not r:
        return render(request, "koru_stats/gift_sorteos.html", {"sin_campana": True})

    if r.tipo == Raffle.TIPO_ESPECIAL and not request.user.has_perm("koru_stats.gift_ceo"):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Los sorteos especiales los lleva el CEO")

    # Previsualizacion del filtro: se mira, NO se escribe. Es el paso donde se
    # descubren los criterios mal puestos, antes de congelar nada.
    preview, spec = None, {}
    if request.GET.get("preview"):
        from . import raffles as motor
        spec = {}
        estados = [s for s in request.GET.getlist("states") if s]
        if estados:
            spec["states"] = estados
        rangos = [x for x in request.GET.getlist("rangos") if x]
        if rangos:
            spec["rangos"] = rangos
        if request.GET.get("solo_aportantes"):
            spec["solo_aportantes"] = True
        for campo in ("valor_min", "valor_max"):
            if request.GET.get(campo):
                try:
                    spec[campo] = float(request.GET[campo].replace(".", "").replace(",", "."))
                except ValueError:
                    pass
        preview = motor.preview_roster(r.campaign, spec)

    # Aportaciones que aun no son premio en ningun sorteo
    libres = (GiftContribution.que_cuentan(
                  GiftContribution.objects.filter(campaign=r.campaign, origen=GiftContribution.ORIGEN_CONTRATO))
              .filter(prize__isnull=True, lotes__isnull=True)
              .order_by("-valor_estimado"))

    ok_verificado = None
    detalles_verif = []
    if r.estado == Raffle.ESTADO_SORTEADO and request.GET.get("verificar"):
        from . import raffles as motor
        ok_verificado, detalles_verif = motor.verificar(r)

    return render(request, "koru_stats/gift_sorteo.html", {
        "r": r,
        "campaign": r.campaign,
        "entrants": r.entrants.all().order_by("-papeletas", "main_name"),
        "excluidos": r.excluidos or [],
        "excluidos_ids": [int(x.get("id", 0)) for x in (r.excluidos or [])],
        "prizes": r.prizes.all().order_by("orden", "id"),
        "draws": r.draws.all().order_by("orden"),
        "preview": preview,
        "spec": spec,
        # El filtro viaja al POST de fijar: asi se congela EXACTAMENTE lo que se
        # vio en la previsualizacion, no lo que diga el formulario al reenviarse.
        "spec_json": json.dumps(spec),
        "states_disponibles": _states_disponibles(),
        "tiers": list(r.campaign.tiers.order_by("orden")),
        "libres": libres,
        "ok_verificado": ok_verificado,
        "detalles_verif": detalles_verif,
        "fondo": _fondo(r.campaign),
    })


def _states_disponibles():
    """Los states que existen de verdad en este Auth, no una lista inventada."""
    with connection.cursor() as c:
        c.execute("SELECT name FROM authentication_state ORDER BY name")
        return [x[0] for x in c.fetchall()]


@login_required
@permission_required("koru_stats.gift_manage")
def gift_sorteo_accion(request, pk):
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import raffles as motor
    from .models import GiftContribution, Raffle, RaffleEntrant, RafflePrize

    r = Raffle.objects.filter(pk=pk).first()
    destino = reverse("koru_stats:gift_sorteo", args=[pk])
    if not r or request.method != "POST":
        return redirect(reverse("koru_stats:gift_sorteos"))

    if r.tipo == Raffle.TIPO_ESPECIAL and not request.user.has_perm("koru_stats.gift_ceo"):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Los sorteos especiales los lleva el CEO")

    accion = request.POST.get("accion") or ""

    try:
        # --- roster ---------------------------------------------------------
        if accion == "roster_fijar":
            spec = json.loads(request.POST.get("spec") or "{}")
            candidatos = motor.preview_roster(r.campaign, spec)
            n = motor.fijar_roster(r, candidatos, usuario=request.user)
            messages.success(request, f"Roster fijado: {n} participantes.")

        elif accion == "entrante_nombre":
            nombre = (request.POST.get("nombre") or "").strip()
            motivo = (request.POST.get("motivo") or "").strip()
            papeletas = int(request.POST.get("papeletas") or 1)
            obj, creado, externo = motor.anadir_por_nombre(
                r, nombre, motivo, papeletas, usuario=request.user)
            messages.success(
                request,
                f"{'Añadido' if creado else 'Actualizado'}: {obj.main_name}"
                + (" — es de FUERA del Auth, resuelto contra ESI" if externo else ""))

        elif accion == "entrante_quitar":
            e = RaffleEntrant.objects.filter(pk=request.POST.get("entrant"), raffle=r).first()
            if e and not r.editable:
                raise ValueError("El roster solo se toca en borrador")
            if e:
                nombre = e.main_name or str(e.main_char_id)
                if not any(int(x.get("id", 0)) == int(e.main_char_id) for x in (r.excluidos or [])):
                    r.excluidos = list(r.excluidos or []) + [{"id": int(e.main_char_id), "nombre": nombre}]
                    r.save(update_fields=["excluidos"])
                e.delete()
                messages.info(request, f"Fuera del roster: {nombre}. Sus regalos siguen entrando en la bolsa, "
                                       "y «Fijar roster» ya no lo vuelve a meter.")

        elif accion == "excluido_devolver":
            if not r.editable:
                raise ValueError("El roster solo se toca en borrador")
            cid = int(request.POST.get("char_id") or 0)
            r.excluidos = [x for x in (r.excluidos or []) if int(x.get("id", 0)) != cid]
            r.save(update_fields=["excluidos"])
            messages.info(request, "Vuelve a contar: entrará la próxima vez que pulses «Fijar roster».")

        # --- premios --------------------------------------------------------
        elif accion == "premio_exclusivo":
            desc = (request.POST.get("descripcion") or "").strip()
            if not desc:
                raise ValueError("Un premio exclusivo necesita descripción")
            valor = request.POST.get("valor") or ""
            importe = Decimal(valor.replace(".", "").replace(",", ".")) if valor else None
            # Si lo compro con el bote de la fiesta, ese ISK sale del fondo
            del_fondo = importe if (request.POST.get("del_fondo") and importe) else Decimal(0)
            # Se intenta adivinar el type_id para enseñar el render en la ruleta.
            # Si no sale, se queda vacio y se pinta un icono generico: nunca se
            # inventa un id.
            from .lotes import tipo_desde_texto
            tid, _ = tipo_desde_texto(desc)
            RafflePrize.objects.create(
                raffle=r, origen=RafflePrize.ORIGEN_EXCLUSIVO, descripcion=desc,
                valor=importe, isk_del_fondo=del_fondo, type_id=tid,
                orden=(r.prizes.count() + 1))
            messages.success(request, f"Premio añadido: {desc}")

        elif accion == "premio_aportacion":
            a = GiftContribution.objects.filter(pk=request.POST.get("aportacion")).first()
            if not a:
                raise ValueError("Esa aportación ya no está")
            if hasattr(a, "prize") and a.prize:
                raise ValueError("Ese regalo ya está en otra bolsa")
            # La imagen sale del item mas valioso del contrato: es el que la
            # gente identifica con "ese regalo".
            gordo = motor.objeto_gordo(a)
            RafflePrize.objects.create(
                raffle=r, origen=RafflePrize.ORIGEN_APORTACION, contribution=a,
                descripcion=motor.nombre_regalo(a),
                valor=a.valor_final, donante_name=a.main_name or a.donante_name,
                type_id=(gordo.type_id if gordo else None),
                orden=(r.prizes.count() + 1))
            messages.success(request, "Regalo añadido a la bolsa.")

        elif accion == "bolsa_equilibrada":
            def _num(txt):
                txt = (txt or "").strip().replace(".", "").replace(",", ".")
                return float(txt) if txt else 0.0
            isk_f = _num(request.POST.get("isk_fondo"))
            plex_f = int(_num(request.POST.get("plex_fondo")))
            disponible = float(_fondo(r.campaign)["disponible"] or 0)
            if isk_f > disponible:
                raise ValueError(f"En el fondo quedan {disponible / 1e9:.2f} B: no se pueden poner {isk_f / 1e9:.2f} B")
            res = motor.bolsa_equilibrada(r, isk_fondo=isk_f, plex_fondo=plex_f)
            b = lambda v: f"{v / 1e9:.2f} B" if v >= 1e9 else f"{v / 1e6:.0f} M"
            messages.success(
                request,
                f"Bolsa equilibrada: {res['premios']} premios para {res['nombres']} nombres "
                f"({res['naves']} naves, {res['contratos']} contratos). Cada premio entre {b(res['min'])} y "
                f"{b(res['max'])}, media {b(res['media'])}. ISK de los contratos repartido: "
                f"{b(res['isk_contratos'])}; del fondo: {b(res['isk_fondo'])} ISK y {res['plex_fondo']} PLEX.")
            if res["faltaria"] > 1e6:
                messages.warning(
                    request,
                    f"Para dejar todos los premios en la media harían falta {b(res['faltaria'])} más del fondo. "
                    "Las naves no se parten: un premio con una nave cara siempre va por encima.")

        elif accion == "bolsa_por_rango":
            n, nombres, regalos, rangos = motor.bolsa_por_rango(r)
            messages.success(
                request,
                f"{n} regalo(s) de donantes de {', '.join(rangos)} metidos en la bolsa: "
                f"{regalos} regalos para {nombres} nombres.")
            if r.reparto_completo and regalos < nombres:
                messages.warning(
                    request,
                    f"Faltan {nombres - regalos} regalo(s) para que todos reciban: "
                    "mete premios exclusivos o lotes del fondo.")
            elif r.reparto_completo and regalos > nombres:
                messages.warning(
                    request,
                    f"Hay {regalos} regalos para {nombres} nombres y cada uno se lleva uno: "
                    f"pulsa «Bolsa equilibrada» para juntarlos en {nombres} lotes.")

        elif accion == "premio_quitar":
            p = RafflePrize.objects.filter(pk=request.POST.get("premio"), raffle=r).first()
            if p:
                p.delete()
                messages.info(request, "Premio fuera de la bolsa.")

        elif accion == "pegado_lotes":
            n, avisos = _premios_desde_pegado(r, request)
            messages.success(request, f"{n} lotes creados como premios.")
            for a in avisos:
                messages.warning(request, a)

        # --- ciclo del sorteo ----------------------------------------------
        elif accion == "cerrar":
            h = motor.cerrar(r)
            messages.success(request, f"Cerrado. Publica este hash ANTES de sortear: {h}")

        elif accion in ("sortear", "sortear_ruleta"):
            res, inc = motor.sortear(r)
            messages.success(request, f"Sorteado: {len(res)} premios repartidos.")
            for i in inc:
                messages.warning(request, i)
            # ★ (0.73) Un solo botón para el directo: sortea y va DIRECTO a la
            # ruleta, sin pasar por la página que enseña los resultados.
            if accion == "sortear_ruleta":
                return redirect(reverse("koru_stats:gift_ruleta", args=[pk]))

        elif accion == "anular":
            motor.anular(r, request.user, (request.POST.get("motivo") or "").strip())
            messages.warning(request, "Sorteo anulado y devuelto a borrador.")

    except ValueError as exc:
        messages.error(request, str(exc))

    return redirect(destino)


def _premios_desde_pegado(r, request):
    """
    Pegado del hangar -> lotes equilibrados -> premios.

    Junta las tres piezas de R6: parsear, valorar contra Jita y repartir. Lo que
    no se reconoce NO se descarta en silencio: vuelve como aviso.
    """
    from . import lotes as armador
    from .models import KoruMarketPrice, RafflePrize
    from .tasks import _refresh_jita_prices

    texto = request.POST.get("pegado") or ""
    k = max(1, int(request.POST.get("lotes") or 1))
    isk = request.POST.get("isk") or "0"
    isk = float(isk.replace(".", "").replace(",", ".") or 0)

    items = armador.parse_pegado(texto)
    if not items:
        raise ValueError("No he entendido nada de lo pegado")

    encontrados, faltan = armador.resolver_tipos([n for n, _ in items])
    tids = [tid for tid, _ in encontrados.values()]
    _refresh_jita_prices(tids)
    precios = {p.type_id: p for p in KoruMarketPrice.objects.filter(type_id__in=tids)}

    objetos, sin_precio = [], []
    for nombre, cantidad in items:
        hit = encontrados.get(nombre)
        if not hit:
            continue
        tid, canonico = hit
        p = precios.get(tid)
        unidad = float(p.jita_percentil or p.jita_sell_min or 0) if p else 0
        if not unidad:
            sin_precio.append(canonico)
        objetos.append({"id": tid, "etiqueta": f"{canonico} ×{cantidad:,}",
                        "valor": unidad * cantidad})

    resultado, resumen = armador.armar_lotes(objetos, k, isk)

    base = r.prizes.count()
    for i, l in enumerate(resultado, start=1):
        trozos = [o["etiqueta"] for o in l["objetos"]]
        if l["isk"] > 0:
            trozos.append(f"{l['isk']:,.0f} ISK")
        gordo = max(l["objetos"], key=lambda o: o.get("valor") or 0, default=None)
        RafflePrize.objects.create(
            raffle=r, origen=RafflePrize.ORIGEN_EXCLUSIVO,
            descripcion=(" + ".join(trozos))[:200] or f"Lote {i} (vacío)",
            valor=Decimal(str(round(l["total"], 2))),
            # El mortero de ISK sale del bote, no de la nada
            isk_del_fondo=Decimal(str(round(l["isk"], 2))),
            type_id=(gordo["id"] if gordo else None),
            orden=base + i)

    avisos = list(resumen["avisos"])
    if faltan:
        avisos.append("No reconocidos (revísalos a mano): " + ", ".join(faltan[:8]))
    if sin_precio:
        avisos.append("Sin precio en Jita: " + ", ".join(sin_precio[:8]))
    if resumen["isk_para_igualar"] > 0:
        avisos.append(f"Con {resumen['isk_para_igualar']:,.0f} ISK más quedarían a la par")
    return len(resultado), avisos


# ---------------------------------------------------------------------------
# Regalos — R4: la ruleta (pantalla de directo)
#
# ★ LA PAGINA NO DECIDE NADA. El resultado ya esta calculado en el servidor y
# guardado en RaffleDraw; esto solo lo ANIMA. Si el ganador lo eligiera el
# navegador, cualquiera con la consola abierta podria discutirlo — y un sorteo
# discutible es peor que no tener sorteo.
#
# Se sirve como pagina COMPLETA, sin el menu de Alliance Auth: esto se proyecta.
# ---------------------------------------------------------------------------

@login_required
@permission_required("koru_stats.gift_manage")
def gift_entregas(request):
    """
    Que premio ha llegado a su dueño y cual no (R5).

    Una sola pantalla con TODA la campaña, no una por sorteo: la pregunta que se
    hace de verdad es «¿que me queda por mandar?», y esa no entiende de sorteos.
    """
    from . import entregas as motor
    from .models import GiftDelivery, Raffle

    campaign = _campana_actual()
    if not campaign:
        return render(request, "koru_stats/gift_entregas.html", {"sin_campana": True})

    sueltos = []
    if request.GET.get("sincronizar"):
        from django.contrib import messages
        res = motor.sincronizar(campaign)
        sueltos = res["sueltos"]
        messages.info(
            request,
            f"{res['detectadas']} contratos emparejados, {res['aceptadas']} aceptados"
            + (f", {res['caidas']} que se cayeron" if res["caidas"] else "")
            + (f". Quedan {len(sueltos)} contratos sin emparejar" if sueltos else "."))

    # Crear las fichas que falten, para que un sorteo recien hecho aparezca ya
    for r in Raffle.objects.filter(campaign=campaign, estado=Raffle.ESTADO_SORTEADO):
        motor.asegurar(r)

    filas = list(
        GiftDelivery.objects
        .filter(draw__raffle__campaign=campaign)
        .select_related("draw", "draw__raffle", "draw__entrant", "draw__prize", "por_usuario")
        .order_by("draw__raffle__orden", "draw__orden")
    )
    # Un sorteo especial no se le enseña a quien no lo lleva
    if not request.user.has_perm("koru_stats.gift_ceo"):
        filas = [f for f in filas if f.draw.raffle.tipo != Raffle.TIPO_ESPECIAL]

    E = GiftDelivery
    resumen = {
        "total":     len(filas),
        "pendiente": sum(1 for f in filas if f.estado == E.ESTADO_ASIGNADO),
        "puesto":    sum(1 for f in filas if f.estado == E.ESTADO_DETECTADO),
        "aceptado":  sum(1 for f in filas if f.estado == E.ESTADO_ACEPTADO),
        "hecho":     sum(1 for f in filas if f.entregado),
    }
    resumen["pct"] = round(resumen["hecho"] * 100 / resumen["total"]) if resumen["total"] else 0

    return render(request, "koru_stats/gift_entregas.html", {
        "campaign": campaign,
        "filas": filas,
        "resumen": resumen,
        "sueltos": sueltos,
        "fondo": _fondo(campaign),
    })


@login_required
@permission_required("koru_stats.gift_manage")
def gift_entrega_accion(request, pk):
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import entregas as motor
    from .models import GiftDelivery, Raffle

    destino = reverse("koru_stats:gift_entregas")
    entrega = (GiftDelivery.objects
               .select_related("draw__raffle", "draw__prize", "draw__entrant")
               .filter(pk=pk).first())
    if not entrega or request.method != "POST":
        return redirect(destino)

    if (entrega.draw.raffle.tipo == Raffle.TIPO_ESPECIAL
            and not request.user.has_perm("koru_stats.gift_ceo")):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Los sorteos especiales los lleva el CEO")

    accion = request.POST.get("accion") or ""
    try:
        if accion == "a_mano":
            motor.marcar_a_mano(entrega, request.POST.get("nota"), usuario=request.user)
            messages.success(request, f"Entregado a mano: {entrega.draw.prize.etiqueta}.")
        elif accion == "cerrar":
            motor.cerrar(entrega, usuario=request.user)
            messages.success(request, f"Cerrado: {entrega.draw.prize.etiqueta}.")
        elif accion == "contrato":
            motor.asignar_contrato(entrega, request.POST.get("contract_id"), usuario=request.user)
            messages.success(request, f"Contrato apuntado a {entrega.draw.prize.etiqueta}.")
        elif accion == "reabrir":
            motor.reabrir(entrega, request.POST.get("motivo"), usuario=request.user)
            messages.info(request, f"Reabierta: {entrega.draw.prize.etiqueta}.")
        else:
            messages.warning(request, "No sé qué hacer con eso.")
    except ValueError as e:
        messages.error(request, str(e))

    return redirect(destino)


@login_required
@permission_required("koru_stats.gift_manage")
def gift_ruleta(request, pk):
    from .models import Raffle

    r = (Raffle.objects
         .filter(pk=pk)
         .prefetch_related("entrants", "draws__entrant", "draws__prize")
         .first())
    if not r:
        from django.shortcuts import redirect
        from django.urls import reverse
        return redirect(reverse("koru_stats:gift_sorteos"))

    if r.tipo == Raffle.TIPO_ESPECIAL and not request.user.has_perm("koru_stats.gift_ceo"):
        from django.core.exceptions import PermissionDenied
        raise PermissionDenied("Los sorteos especiales los lleva el CEO")

    # Los nombres que giran en la tira. Son TODOS los del roster, no solo los
    # ganadores: si girasen solo los premiados, el primero en fijarse veria que
    # la tira ya sabe quien gana.
    nombres = [
        {"id": e.main_char_id, "nombre": e.main_name or str(e.main_char_id)}
        for e in r.entrants.all()
    ]

    # El orden de presentacion sale de la semilla, no del que puso un humano:
    # si la rueda de premios gira, que sea verdad que elige.
    from . import raffles as motor
    tiradas = [
        {
            "orden": d.orden,
            "premio": d.prize.etiqueta,
            "valor": float(d.prize.valor or 0),
            "premio_type_id": d.prize.type_id,
            "donante": d.prize.donante_name or "",
            "_prize_pk": d.prize_id,
            "de_la_casa": d.prize.origen == "exclusivo",
            "ganador": d.entrant.main_name or str(d.entrant.main_char_id),
            "ganador_id": d.entrant.main_char_id,
            "manual": d.entrant.origen == "manual",
            "externo": d.entrant.externo,
        }
        for d in motor.orden_de_revelado(r)
    ]

    # Se pasan las LISTAS, no un JSON ya serializado: `json_script` serializa
    # una vez y el navegador hace un solo JSON.parse. Pasar la cadena obligaria
    # a parsear dos veces, que funciona pero es el tipo de cosa que se rompe
    # cuando alguien la toca dentro de seis meses.
    # ★ (0.78) EVE solo tiene «render» de naves, drones y estructuras. Para un
    # módulo, un PLEX o una chaqueta, /render da 400 y la imagen salía rota:
    # para esos se usa el icono. La categoría sale del SDE.
    from .tasks import _item_catalogo
    lista = list(r.prizes.all().order_by("orden", "id"))
    try:
        cats = {int(k): v[2] for k, v in _item_catalogo({p.type_id for p in lista if p.type_id}).items()}
    except Exception:
        cats = {}

    def _img(tid, size):
        if not tid:
            return None
        if cats.get(int(tid)) in (6, 18, 65):
            return f"https://images.evetech.net/types/{tid}/render?size={size}"
        return f"https://images.evetech.net/types/{tid}/icon?size=128"

    premios = [{"etiqueta": p.etiqueta, "valor": float(p.valor or 0), "type_id": p.type_id,
                "img": _img(p.type_id, 128),
                # Al fondo solo naves: un icono de 64 px a 360 de ancho es un borrón
                "fondo": (_img(p.type_id, 512) if cats.get(int(p.type_id or 0)) in (6, 18, 65) else None)}
               for p in lista]
    img_premio = {p.pk: _img(p.type_id, 256) for p in lista}
    # ★ (0.78) Todo lo que trae el premio, para enseñarlo en el foco del ganador:
    # la nave primero y luego por valor; el ISK del contrato, como una línea más.
    contenido = {}
    for p in lista:
        filas = []
        if p.contenido:
            filas = [{"n": c.get("n", ""), "q": int(c.get("q") or 0), "v": float(c.get("v") or 0),
                      "tid": c.get("tid")} for c in p.contenido]
        elif p.contribution_id:
            its = sorted(p.contribution.items.all(),
                         key=lambda i: (i.category_id != 6, -float(i.valor_linea or 0)))
            filas = [{"n": i.type_name or str(i.type_id), "q": int(i.quantity or 0),
                      "v": float(i.valor_linea or 0), "tid": i.type_id} for i in its]
            rec = float(p.contribution.reward or 0)
            if rec:
                filas.append({"n": "ISK en el contrato", "q": 0, "v": rec, "tid": None})
        contenido[p.pk] = filas
    for t_ in tiradas:
        pk = t_.pop("_prize_pk", None)
        t_["premio_img"] = img_premio.get(pk)
        t_["contenido"] = contenido.get(pk, [])

    # El logo de la cabecera sale del destinatario de la campaña: ya esta
    # configurado ahi, asi que no hay un ajuste nuevo que nadie recuerde poner.
    destino = r.campaign.recipients.filter(is_active=True).first()
    corp_id = destino.entity_id if destino else None

    # ★ El CEO sale de `EveCorporationInfo.ceo_id`, que el propio Auth mantiene
    # al refrescar la corp: ni un ajuste nuevo que nadie se acuerda de poner ni
    # una llamada a ESI en mitad de la gala.
    # ⚠ ESI devuelve `ceo_id = 1` en las corps cerradas: eso no es un piloto, es
    # un hueco, y pedirle el retrato saldria en blanco.
    ceo_id = None
    if corp_id:
        from allianceauth.eveonline.models import EveCorporationInfo
        ceo_id = (EveCorporationInfo.objects
                  .filter(corporation_id=corp_id)
                  .values_list("ceo_id", flat=True)
                  .first())
        if ceo_id in (None, 1):
            ceo_id = None

    return render(request, "koru_stats/gift_ruleta.html", {
        "r": r,
        "campaign": r.campaign,
        "corp_id": corp_id,
        "ceo_id": ceo_id,
        "premios": premios,
        "nombres": nombres,
        "tiradas": tiradas,
        "n_tiradas": len(tiradas),
    })


# ---------------------------------------------------------------------------
# Tickets del AA (0.55): abrir, mis tickets, ficha del staff
# ---------------------------------------------------------------------------

@login_required
def koruticket_nuevo(request, tipo=None):
    """Elegir a quién escribir y abrir el ticket. Aquí apuntan los botones de Discord."""
    from django.contrib import messages
    from django.db import transaction
    from django.http import Http404
    from django.shortcuts import redirect
    from django.urls import reverse

    from .models import KoruTicket, TicketTipoConfig
    from . import tickets as motor
    from .tasks import tickets_preparar

    if tipo is None:
        opciones = []
        # ⚠ Asuntos Internos no se enseña ni apagado: el piloto no tiene por qué
        # saber que existe una puerta que no es para él.
        for cfg in TicketTipoConfig.objects.filter(activo=True).exclude(tipo="asuntos"):
            ok, motivo = motor.puede_abrir(request.user, cfg.tipo)
            opciones.append({"cfg": cfg, "puede": ok, "motivo": motivo})
        return render(request, "koru_stats/koruticket_nuevo.html", {"opciones": opciones, "cfg": None})

    cfg = motor.config(tipo)
    if not cfg:
        raise Http404("Ese tipo de ticket no existe")
    ok, motivo = motor.puede_abrir(request.user, tipo)
    if tipo == "alts":
        return _kt_nuevo_alts(request, cfg, ok, motivo)
    datos = {"categoria": "", "asunto": "", "descripcion": ""}

    if request.method == "POST" and ok:
        datos = {k: (request.POST.get(k) or "").strip() for k in datos}
        if cfg.categorias and datos["categoria"] not in cfg.categorias:
            messages.error(request, "Elige el tipo de la lista.")
        elif not datos["asunto"] or not datos["descripcion"]:
            messages.error(request, "Hace falta el asunto y contarnos qué pasa.")
        else:
            mid, mname = motor.main_de(request.user)
            nuevo = KoruTicket.objects.create(
                tipo=tipo, user=request.user,
                main_character_id=mid, main_character_name=mname,
                discord_uid=motor.uid_discord(request.user),
                categoria=datos["categoria"][:60], asunto=datos["asunto"][:200],
                descripcion=datos["descripcion"][:5000])
            # Después del commit: si la tarea corriera antes, no encontraría el ticket.
            transaction.on_commit(lambda: tickets_preparar.delay(nuevo.id))
            messages.success(request, f"Ticket {nuevo.numero} abierto. En unos segundos tendrás su canal en Discord.")
            return redirect(reverse("koru_stats:koruticket_mios"))

    return render(request, "koru_stats/koruticket_nuevo.html", {
        "cfg": cfg, "puede": ok, "motivo": motivo, "datos": datos,
        "tiene_discord": bool(motor.uid_discord(request.user)),
    })


@login_required
def koruticket_mios(request):
    """Los tickets del propio piloto. Sin notas internas: no llegan ni a la consulta."""
    from django.conf import settings

    from .models import KoruTicket

    tickets = (KoruTicket.objects.filter(user=request.user).exclude(tipo="asuntos")
               .only("id", "tipo", "categoria", "asunto", "estado", "created_at", "discord_channel_id")
               .prefetch_related("alts")
               .order_by("-created_at")[:100])
    return render(request, "koru_stats/koruticket_mios.html", {
        "tickets": tickets, "guild_id": str(getattr(settings, "DISCORD_GUILD_ID", "") or ""),
    })


def _kt_enlace(*nombres, defecto="/"):
    """La primera url que exista de esas. Los nombres cambian entre versiones de AA y corptools."""
    from django.urls import reverse
    for n in nombres:
        try:
            return reverse(n)
        except Exception:
            continue
    return defecto


def _kt_nuevo_alts(request, cfg, ok, motivo):
    """La pantalla del piloto: sus personajes, qué le falta a cada uno y cuáles pedir."""
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from .models import KoruTicket
    from . import tickets as motor

    comentario = ""
    if request.method == "POST" and ok:
        ids = [int(x) for x in request.POST.getlist("alt") if str(x).isdigit()]
        comentario = (request.POST.get("comentario") or "").strip()[:1000]
        nuevo, error = motor.abrir_alts(request.user, ids, comentario)
        if nuevo:
            messages.success(request, f"Petición {nuevo.numero} enviada a Dirección. "
                                      "En unos segundos tendrás su canal en Discord.")
            return redirect(reverse("koru_stats:koruticket_mios"))
        messages.error(request, error)

    abierto = (KoruTicket.objects.filter(user=request.user, tipo="alts")
               .exclude(estado__in=KoruTicket.CERRADOS).first())
    return render(request, "koru_stats/koruticket_alts.html", {
        "cfg": cfg, "puede": ok, "motivo": motivo, "abierto": abierto, "comentario": comentario,
        "personajes": motor.personajes_para_alts(request.user),
        "tiene_discord": bool(motor.uid_discord(request.user)),
        "enlace_anadir": _kt_enlace("authentication:add_character", defecto="/account/characters/add/"),
        "enlace_audit": _kt_enlace("corptools:add_char", "corptools:view", "corptools:index", defecto="/audit/"),
    })


def _kt_archivar_ya(request, t):
    """Guarda la conversación y borra el canal AHORA. Si falla, el canal se queda."""
    from django.contrib import messages
    from . import tickets as motor

    if not t.discord_channel_id and not t.sala_channel_id:
        messages.info(request, "Cerrado. No tenía canal que archivar.")
        return
    try:
        motor.archivar_canal(t)
        messages.success(request, "Cerrado y archivado: conversación guardada y canal borrado.")
    except Exception as exc:
        # ⚠ archivar_canal guarda ANTES de borrar: si algo falla, el canal sigue
        # ahí y lo archivará la pasada de cada hora.
        logger.error("koru tickets: archivar ya %s: %s", t.id, exc)
        messages.warning(request, f"Cerrado, pero no se pudo archivar ahora ({exc}). "
                                  "Se reintentará solo en la próxima pasada.")


def _kt_conversacion_sala(t, invitados):
    """La sala archivada, con los mensajes de los invitados resaltados como los del piloto."""
    if not t.sala_transcripcion:
        return []
    nombres = {(i.nombre or "").strip().lower() for i in invitados}
    conv = _conversacion_de(t.sala_transcripcion)
    for m in conv:
        m["del_piloto"] = m["autor"].strip().lower() in nombres
    return _kt_preparar(conv, t, "sala")


def _kt_preparar(conv, t, origen):
    """
    Deja cada mensaje listo para pintar: texto con **negritas** y enlaces, y
    sus adjuntos casados con el fichero guardado.

    ★ Se casan por POSICIÓN: el k-ésimo «[ADJUNTO: …]» de la conversación es
    el adjunto `orden=k` de ese origen. Por nombre no se puede: casi todas las
    capturas pegadas en Discord se llaman image.png.
    """
    import re as _re

    from django.urls import reverse
    from django.utils.html import escape
    from django.utils.safestring import mark_safe

    ADJ = _re.compile(r"\[ADJUNTO:\s*([^\]]+)\]")
    guardados = {a.orden: a for a in t.adjuntos.filter(origen=origen)}
    k = 0
    for m in conv:
        # ⚠ En un mensaje de varias líneas la marca cae en una línea de
        # continuación y el parser la deja en el texto: se recoge aquí.
        nombres = list(m.get("adjuntos") or []) + [x.strip() for x in ADJ.findall(m["texto"])]
        texto = ADJ.sub("", m["texto"]).strip()
        h = escape(texto)
        h = _re.sub(r"&lt;(https?://[^\s&]+)&gt;", r"\1", h)
        h = _re.sub(r"(https?://[^\s<&]+)", r'<a href="\1" target="_blank" rel="noopener">\1</a>', h)
        h = _re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", h)
        h = _re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", h)
        h = _re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", h)
        h = _re.sub(r"(?<![\w/])_(?!\s)(.+?)(?<!\s)_(?![\w/])", r"<em>\1</em>", h)
        m["html"] = mark_safe(h)
        lista = []
        for nombre in nombres:
            a = guardados.get(k)
            k += 1
            ok = bool(a and a.fichero)
            lista.append({
                "nombre": nombre,
                "url": reverse("koru_stats:koruticket_adjunto", args=[a.id]) if ok else "",
                "imagen": ok and a.es_imagen,
                "tam": (f"{a.tam / 1048576:.1f} MB" if a.tam >= 1048576 else f"{max(1, a.tam // 1024)} KB") if ok else "",
                "error": (a.error if a else "archivado antes de que el AA guardara ficheros"),
            })
        m["adj"] = lista
    return conv


@login_required
def koruticket_adjunto(request, aid):
    """Sirve un adjunto guardado. Solo a quien gestiona ese tipo de ticket."""
    from django.http import FileResponse, Http404, HttpResponseForbidden

    from .models import KoruTicketAdjunto
    from . import tickets as motor

    a = KoruTicketAdjunto.objects.filter(id=aid).select_related("ticket").first()
    if not a or not a.fichero:
        raise Http404("Adjunto no encontrado")
    if a.ticket.tipo not in motor.tipos_que_gestiona(request.user):
        return HttpResponseForbidden("No gestionas este tipo de ticket.")
    # ⚠ Solo las imágenes se abren en el navegador. Lo demás (un .html, un
    # .svg) se descarga: abierto dentro del Auth podría ejecutar código.
    resp = FileResponse(a.fichero.open("rb"), as_attachment=not a.es_imagen, filename=a.nombre or "adjunto")
    resp["X-Content-Type-Options"] = "nosniff"
    return resp


def _kt_nombre(user):
    return _quien_main(user) if user else "—"


@login_required
def koruticket_ficha(request, tid):
    from django.conf import settings
    from django.http import Http404, HttpResponseForbidden

    from .models import KoruTicket, RecruitCheck
    from . import tickets as motor

    t = KoruTicket.objects.filter(id=tid).select_related("claim_por", "cerrado_por", "relacionado").first()
    if not t:
        raise Http404("Ticket no encontrado")
    if t.tipo not in motor.tipos_que_gestiona(request.user):
        return HttpResponseForbidden("No gestionas este tipo de ticket.")
    invitados = list(t.invitados.all())
    alts = None
    if t.tipo == "alts":
        if t.abierto:
            try:
                motor.comprobar_alts(t)
            except Exception as exc:
                logger.warning("koru alts: comprobar al abrir la ficha %s: %s", t.id, exc)
        alts = motor.alts_de(t)

    return render(request, "koru_stats/koruticket_ficha.html", {
        "t": t,
        "notas": t.notas.all(),
        "conversacion": _kt_preparar(_conversacion_de(t.transcripcion, t.main_character_name), t, "canal")
                        if t.transcripcion else [],
        "guild_id": str(getattr(settings, "DISCORD_GUILD_ID", "") or ""),
        "estados_abiertos": [(c, n) for c, n in KoruTicket.ESTADOS if c not in KoruTicket.CERRADOS],
        "finales": [(c, n) for c, n in KoruTicket.ESTADOS if c in KoruTicket.CERRADOS],
        "claim_nombre": _kt_nombre(t.claim_por),
        "cerrado_nombre": _kt_nombre(t.cerrado_por),
        "puede_archivar_ya": motor.puede_archivar_ya(request.user),
        # Auditoría (0.56)
        "checks": motor.checks_de(t) if t.tipo == "asuntos" else None,
        "checks_faltan": len(motor.checks_pendientes(t)) if t.tipo == "asuntos" else 0,
        "estados_check": RecruitCheck.ESTADOS,
        "puede_auditar": t.tipo == "directores" and t.abierto and motor.puede_auditar(request.user),
        "derivados": list(t.derivados.all()),
        "abierto_por_nombre": _kt_nombre(t.abierto_por),
        # Sala con implicados (0.57)
        "sala_disponible": t.tipo in motor.TIPOS_CON_SALA,
        "invitados": invitados,
        "auditado_dentro": any(i.activo and i.main_character_id == t.main_character_id for i in invitados),
        "conversacion_sala": _kt_conversacion_sala(t, invitados),
        "alts": alts,
    })


@login_required
def koruticket_accion(request, tid):
    """Coger, cambiar estado, nota, cerrar y reabrir. Todo deja rastro en el canal."""
    from django.contrib import messages
    from django.http import Http404, HttpResponseForbidden
    from django.shortcuts import redirect
    from django.urls import reverse
    from django.utils import timezone

    from .models import KoruTicket, KoruTicketNote
    from . import tickets as motor

    t = KoruTicket.objects.filter(id=tid).first()
    if not t:
        raise Http404("Ticket no encontrado")
    if t.tipo not in motor.tipos_que_gestiona(request.user):
        return HttpResponseForbidden("No gestionas este tipo de ticket.")
    destino = reverse("koru_stats:koruticket_ficha", args=[t.id])
    if request.method != "POST":
        return redirect(destino)

    accion = request.POST.get("accion") or ""
    quien = _quien_main(request.user)
    piloto = f"<@{t.discord_uid}> " if t.discord_uid else ""

    if accion == "coger" and t.abierto:
        t.claim_por, t.claim_en = request.user, timezone.now()
        if t.estado == KoruTicket.ABIERTO:
            t.estado = KoruTicket.EN_CURSO
        t.save(update_fields=["claim_por", "claim_en", "estado", "updated_at"])
        motor.avisar(t, f"✋ **{quien}** se encarga de este ticket.")
        messages.success(request, "Lo llevas tú.")

    elif accion == "estado" and t.abierto:
        nuevo = request.POST.get("estado") or ""
        validos = [c for c, _ in KoruTicket.ESTADOS if c not in KoruTicket.CERRADOS]
        if nuevo in validos and nuevo != t.estado:
            t.estado = nuevo
            t.save(update_fields=["estado", "updated_at"])
            if nuevo == KoruTicket.ESPERANDO:
                motor.avisar(t, f"{piloto}⏳ Te toca responder: el staff espera tu respuesta aquí.")
            else:
                motor.avisar(t, f"🔄 Estado: **{t.get_estado_display()}** ({quien}).")
            messages.success(request, "Estado cambiado.")

    elif accion == "nota":
        texto = (request.POST.get("texto") or "").strip()
        if texto:
            KoruTicketNote.objects.create(ticket=t, autor=request.user, autor_nombre=quien, texto=texto[:5000])
            messages.success(request, "Nota añadida.")

    elif accion == "cerrar" and t.abierto:
        final = request.POST.get("final") or ""
        resolucion = (request.POST.get("resolucion") or "").strip()
        if final not in KoruTicket.CERRADOS:
            messages.error(request, "Elige cómo se cierra.")
        elif len(resolucion) < 5:
            messages.error(request, "Cuenta en una línea qué se hizo: dentro de un mes alguien lo preguntará.")
        else:
            t.estado, t.resolucion = final, resolucion
            t.cerrado_por, t.fecha_cierre = request.user, timezone.now()
            t.save(update_fields=["estado", "resolucion", "cerrado_por", "fecha_cierre", "updated_at"])
            motor.avisar_sala(t, f"✅ Conversación cerrada por **{quien}**.")
            ya = bool(request.POST.get("archivar_ya")) and motor.puede_archivar_ya(request.user)
            if ya:
                motor.avisar(t, f"{piloto}✅ Ticket cerrado por **{quien}**.")
                _kt_archivar_ya(request, t)
            else:
                motor.avisar(t, f"{piloto}✅ Ticket cerrado por **{quien}**. Este canal se borrará en 24 horas; "
                                "la conversación queda guardada.")
                messages.success(request, "Cerrado. El canal se archiva en 24 h.")

    elif accion == "check" and t.tipo == "asuntos":
        ok, msg = motor.marcar_check(t, request.user, request.POST.get("clave") or "",
                                     request.POST.get("estado") or "", request.POST.get("nota") or "")
        (messages.success if ok else messages.error)(request, msg)

    elif accion == "auditar" and t.tipo == "directores":
        motivo = (request.POST.get("motivo") or "").strip()
        if not motor.puede_auditar(request.user):
            messages.error(request, "Abrir una auditoría es cosa de Asuntos Internos o Dirección.")
        elif len(motivo) < 10:
            messages.error(request, "Cuenta en una línea por qué hay que auditarle.")
        else:
            aud, creada = motor.abrir_auditoria(t.main_character_id, motivo, request.user, relacionado=t)
            if not aud:
                messages.error(request, "No encuentro a ese piloto en el Auth.")
            else:
                if creada:
                    KoruTicketNote.objects.create(ticket=t, autor=request.user, autor_nombre=quien,
                                                  texto=f"Abre la auditoría {aud.numero}: {motivo}")
                    messages.success(request, f"Auditoría {aud.numero} abierta. Su canal no incluye al piloto.")
                else:
                    messages.info(request, f"Ya había una auditoría abierta: {aud.numero}.")
                return redirect(reverse("koru_stats:koruticket_ficha", args=[aud.id]))

    elif accion == "alt" and t.tipo == "alts":
        ok, msg = motor.decidir_alt(t, request.user, request.POST.get("alt") or "",
                                    request.POST.get("decision") or "", request.POST.get("motivo") or "")
        (messages.success if ok else messages.error)(request, msg)

    elif accion == "alts_comprobar" and t.tipo == "alts":
        n = motor.comprobar_alts(t)
        messages.info(request, f"{n} alt(s) acaban de aparecer en la corp." if n
                      else "Ninguno nuevo dentro de la corp todavía.")

    elif accion == "invitar" and t.tipo in motor.TIPOS_CON_SALA:
        ok, msg = motor.invitar(t, request.user, request.POST.get("piloto") or "")
        (messages.success if ok else messages.error)(request, msg)

    elif accion == "retirar" and t.tipo in motor.TIPOS_CON_SALA:
        ok, msg = motor.retirar(t, request.user, request.POST.get("invitado") or "")
        (messages.success if ok else messages.error)(request, msg)

    elif accion == "archivar_ya" and not t.abierto:
        if not motor.puede_archivar_ya(request.user):
            messages.error(request, "Archivar sin esperar es cosa de CEO, Directores o Rekium TI.")
        else:
            _kt_archivar_ya(request, t)

    elif accion == "reabrir" and not t.abierto:
        if not t.discord_channel_id:
            messages.error(request, "Su canal ya se archivó: abre un ticket nuevo.")
        else:
            # ⚠ El cierre no se borra en silencio: queda escrito cómo estaba.
            KoruTicketNote.objects.create(
                ticket=t, autor=request.user, autor_nombre=quien,
                texto=f"Reabierto. Estaba «{t.get_estado_display()}»: {t.resolucion}")
            t.estado, t.cerrado_por, t.fecha_cierre = KoruTicket.EN_CURSO, None, None
            t.save(update_fields=["estado", "cerrado_por", "fecha_cierre", "updated_at"])
            motor.avisar(t, f"↩️ Ticket reabierto por **{quien}**.")
            motor.avisar_sala(t, f"↩️ Conversación reabierta por **{quien}**.")
            messages.success(request, "Reabierto.")

    return redirect(destino)


# ---------------------------------------------------------------------------
# PAPs de la alianza
#
# El trabajo de verdad (leer ficheros, clasificar, calcular) vive en
# `koru_stats/paps.py`, con el porqué de cada decisión. Aquí solo hay pantallas.
# ---------------------------------------------------------------------------

def _paps_periodo(request):
    """El mes elegido y la lista para el selector. None si no hay nada importado."""
    from .models import PapPeriod

    periodos = list(PapPeriod.objects.all())
    if not periodos:
        return None, []
    pedido = (request.GET.get("periodo") or "").strip()
    elegido = next((p for p in periodos if p.periodo == pedido), periodos[0])
    return elegido, periodos


@login_required
@permission_required("koru_stats.paps_access")
def paps_dashboard(request):
    """El cumplimiento del mes: quién llega al filtro y quién no.

    ⚠ Tres estados, no dos. «Dudoso» es el que no llega pero tiene PAPs en
    flotas sin clasificar que podrían darle el aprobado: la duda es NUESTRA, y
    pintarlo como incumplidor sería acusarle de algo que no sabemos.
    """
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import paps as motor
    from .models import PapMonthly, PapPeriod

    periodo, periodos = _paps_periodo(request)

    if request.method == "POST" and periodo:
        # El régimen es un juicio sobre la historia de la alianza, no un acto
        # técnico: lo sabe Dirección mejor que quien importa los ficheros. Por eso
        # tiene permiso propio y `paps_admin` lo incluye por arrastre.
        if not (request.user.has_perm("koru_stats.paps_regimen")
                or request.user.has_perm("koru_stats.paps_admin")):
            messages.error(request, "No tienes permiso para cambiar el régimen del mes.")
        else:
            per = PapPeriod.objects.filter(pk=request.POST.get("periodo_id")).first()
            if per:
                regimen = request.POST.get("regimen")
                if regimen in dict(PapPeriod.REGIMENES):
                    per.regimen = regimen
                    per.aplicar_regimen()
                pedidas = (request.POST.get("requeridas") or "").strip()
                if pedidas.isdigit():
                    per.requeridas = min(int(pedidas), 200)
                # ⚠ El régimen NO toca el listón de corp: la paz y la guerra las
                # declara la alianza, lo que Rekium pide a los suyos lo decide
                # Rekium. Solo cambia si lo escriben a mano.
                corp = (request.POST.get("requeridas_corp") or "").strip()
                if corp.isdigit():
                    per.requeridas_corp = min(int(corp), 200)
                per.save(update_fields=["regimen", "requeridas", "requeridas_corp"])
                messages.success(
                    request,
                    f"{per.periodo}: {per.get_regimen_display().lower()}, "
                    f"{per.requeridas} estratégicas de alianza y "
                    f"{per.requeridas_corp} de corp.")
        destino = reverse("koru_stats:paps_dashboard")
        return redirect(f"{destino}?periodo={request.POST.get('periodo_txt', '')}")

    filas = []
    kpi = {"pilotos": 0, "cumplen": 0, "no_cumplen": 0, "dudosos": 0,
           "sin_casar": 0, "paps": 0, "estrategicas": 0, "corp": 0, "descuadres": 0,
           "cumplen_corp": 0, "solo_corp": 0}

    if periodo:
        lineas = (PapMonthly.objects
                  .filter(periodo=periodo)
                  .select_related("periodo"))
        for ln in lineas:
            cumple, dudoso = ln.cumple, ln.dudoso
            cumple_corp = ln.cumple_corp
            filas.append({
                "linea": ln, "cumple": cumple, "dudoso": dudoso,
                "cumple_corp": cumple_corp,
                "estado": "cumple" if cumple else ("dudoso" if dudoso else "no"),
            })
            kpi["cumplen_corp"] += int(cumple_corp)
            # Los que la alianza da por incumplidores y la corp no: el grupo
            # que no existía mientras solo se medía una cosa.
            kpi["solo_corp"] += int(cumple_corp and not cumple)
            kpi["pilotos"] += 1
            kpi["paps"] += ln.total
            kpi["estrategicas"] += ln.estrategicas
            kpi["corp"] += ln.corp
            kpi["cumplen"] += int(cumple)
            kpi["dudosos"] += int(dudoso)
            kpi["no_cumplen"] += int(not cumple and not dudoso)
            kpi["sin_casar"] += int(not ln.main_character_id)
            kpi["descuadres"] += int(not ln.cuadra)
        # Los que no llegan, arriba: es la lista que se mira, no la de honor.
        orden = {"no": 0, "dudoso": 1, "cumple": 2}
        filas.sort(key=lambda f: (orden[f["estado"]], -f["linea"].estrategicas,
                                  f["linea"].account_name.casefold()))

    return render(request, "koru_stats/paps_dashboard.html", {
        "periodo": periodo,
        "periodos": periodos,
        "filas": filas,
        "kpi": kpi,
        "puede_admin": request.user.has_perm("koru_stats.paps_admin"),
        "puede_regimen": (request.user.has_perm("koru_stats.paps_regimen")
                          or request.user.has_perm("koru_stats.paps_admin")),
        "puede_auditor": request.user.has_perm("koru_stats.auditor_access"),
        "pendientes": motor.meses_pendientes(),
    })


@login_required
@permission_required("koru_stats.paps_admin")
def paps_importar(request):
    """Subir ficheros (JSON de la API o CSV de Export) y ver qué ha entrado.

    Admite varios de golpe, y los ordena solo: primero los JSON y luego los
    CSV. El orden importa — un CSV sobre un mes que ya vino del JSON le añade
    el desglose por nave, y al revés el JSON lo pisaría entero.
    """
    from django.contrib import messages

    from . import paps as motor

    informes = []
    if request.method == "POST":
        pegado = (request.POST.get("pegado") or "").strip()
        subidos = request.FILES.getlist("fichero")
        forzar = bool(request.POST.get("forzar"))

        forzado = None
        texto_periodo = (request.POST.get("periodo_forzado") or "").strip()
        if texto_periodo:
            forzado = motor.parse_mes(texto_periodo)
            if not forzado:
                messages.error(request, f"No entiendo el período «{texto_periodo}». Usa 2026-10.")
                subidos, pegado = [], ""

        entradas = []
        for f in subidos:
            # 16 MB: el paquete entero de 36 meses pesa 0,4 MB, así que esto es
            # un tope para que nadie suba una película, no una restricción real.
            if f.size > 16 * 1024 * 1024:
                messages.error(request, f"{f.name} pasa de 16 MB. Eso no es una exportación de PAPs.")
                continue
            entradas.append((f.name, f.read()))
        if pegado:
            entradas.append(("pegado a mano", pegado.encode("utf-8")))

        if not entradas and request.method == "POST" and not texto_periodo:
            messages.error(request, "Elige uno o varios ficheros, o pega el contenido.")

        # ★ JSON primero. Si entrara antes un CSV, el JSON lo sobrescribiría
        # después y se perdería el desglose por nave que el CSV había puesto.
        entradas.sort(key=lambda e: (0 if motor.es_json(e[1]) else 1, e[0]))

        for nombre, contenido in entradas:
            try:
                inf = motor.importar(contenido, nombre, request.user, forzado, forzar=forzar)
            except Exception as exc:
                logger.exception("koru paps: la importación de %s ha reventado", nombre)
                messages.error(request, f"{nombre}: ha fallado — {exc}")
            else:
                informes.append(inf)

        ok = [i for i in informes if i.ok]
        if ok:
            messages.success(
                request,
                f"{len(ok)} fichero(s) importados · "
                f"{sum(i.filas for i in ok)} registros en "
                f"{sum(len(i.periodos) for i in ok)} mes(es).")
        elif informes and all(i.ya_estaba for i in informes):
            messages.info(request, "Todo eso ya estaba importado.")
        elif informes:
            messages.error(request, "No ha entrado nada. Mira los avisos.")

    return render(request, "koru_stats/paps_importar.html", {
        "informes": informes,
        "recolector": PAPS_RECOLECTOR,
    })

@login_required
@permission_required("koru_stats.paps_admin")
def paps_catalogo(request):
    """Clasificar flotas y atar nombres que no casan con ningún personaje.

    ★ Al cambiar una categoría se RECALCULAN los meses afectados en el acto.
    Por eso el desglose se guarda: sin él habría que reimportar los ficheros.
    """
    from django.contrib import messages
    from django.shortcuts import redirect
    from django.urls import reverse

    from . import paps as motor
    from .models import PapAccountAlias, PapFleetType, PapMonthly

    if request.method == "POST":
        accion = request.POST.get("accion")

        if accion == "flotas":
            tocadas = 0
            for ft in PapFleetType.objects.all():
                cat = request.POST.get(f"cat_{ft.pk}")
                corp = bool(request.POST.get(f"corp_{ft.pk}"))
                cambios = {}
                if cat in dict(PapFleetType.CATEGORIAS) and cat != ft.categoria:
                    cambios["categoria"] = cat
                if corp != ft.es_corp:
                    cambios["es_corp"] = corp
                if cambios:
                    for k, v in cambios.items():
                        setattr(ft, k, v)
                    # Lo tocado a mano deja de ser «lo que dijo la alianza».
                    ft.declarada_por_alianza = False
                    ft.save(update_fields=list(cambios) + ["declarada_por_alianza"])
                    tocadas += 1
            if tocadas:
                n = motor.recalcular()
                messages.success(
                    request,
                    f"{tocadas} flota(s) cambiadas. Se han recalculado {n} líneas.")
            else:
                messages.info(request, "No había nada que cambiar.")

        elif accion == "alias":
            nombre = (request.POST.get("account_name") or "").strip()
            char_id = (request.POST.get("main_character_id") or "").strip()
            if nombre and char_id.isdigit():
                PapAccountAlias.objects.update_or_create(
                    account_name=nombre,
                    defaults={"main_character_id": int(char_id),
                              "main_character_name": (request.POST.get("main_character_name") or "").strip()[:100],
                              "nota": (request.POST.get("nota") or "").strip()[:200],
                              "creado_por": request.user})
                # Se aplica a lo ya importado, no solo a lo que venga.
                resuelto = motor.resolver_cuentas([nombre]).get(nombre, (0, ""))
                PapMonthly.objects.filter(account_name=nombre).update(
                    main_character_id=resuelto[0], main_character_name=resuelto[1][:100])
                messages.success(request, f"«{nombre}» atado.")
            else:
                messages.error(request, "Hace falta el nombre del fichero y un character_id.")

        return redirect(reverse("koru_stats:paps_catalogo"))

    flotas = list(PapFleetType.objects.all())
    # Cuántas PAPs mueve cada flota: clasificar a ciegas una que mueve 2.000 no
    # es lo mismo que una que mueve 3.
    from django.db.models import Sum
    from .models import PapMonthlyDetalle
    volumen = {
        r["nombre"]: r["n"] for r in
        PapMonthlyDetalle.objects.filter(dimension=PapMonthlyDetalle.FLOTA)
        .values("nombre").annotate(n=Sum("paps"))
    }
    for ft in flotas:
        ft.volumen = volumen.get(ft.nombre, 0)

    sin_casar = (PapMonthly.objects.filter(main_character_id=0)
                 .values("account_name")
                 .annotate(paps=Sum("total"))
                 .order_by("-paps")[:100])

    return render(request, "koru_stats/paps_catalogo.html", {
        "flotas": flotas,
        "alias": PapAccountAlias.objects.all(),
        "sin_casar": sin_casar,
        "sin_clasificar": sum(1 for f in flotas if f.categoria == PapFleetType.SIN),
    })


@login_required
@permission_required("koru_stats.paps_access")
def paps_matriz(request):
    """Cada piloto contra cada columna, como el CSV de toda la vida.

    Dos dimensiones: tipos de flota (del JSON, todos los meses) o grupos de
    nave (del CSV, los meses que lo tengan). La de nave sale vacía en los meses
    sin CSV, y eso se dice en pantalla en vez de enseñar una tabla vacía.
    """
    from . import paps as motor
    from .models import PapPeriod

    dim = request.GET.get("dim")
    if dim not in (motor.DIM_FLOTA, motor.DIM_NAVE, motor.DIM_ROL):
        dim = motor.DIM_FLOTA

    periodos = list(PapPeriod.objects.all())
    pedido = (request.GET.get("periodo") or "").strip()
    elegido = next((p for p in periodos if p.periodo == pedido),
                   periodos[0] if periodos else None)

    return render(request, "koru_stats/paps_matriz.html", {
        "periodo": elegido,
        "periodos": periodos,
        "dim": dim,
        "datos": motor.matriz(elegido.periodo, dim) if elegido else None,
        "dimensiones": [(motor.DIM_FLOTA, "Tipo de flota"),
                        (motor.DIM_ROL, "Rol en la flota"),
                        (motor.DIM_NAVE, "Grupo de nave")],
        "puede_auditor": request.user.has_perm("koru_stats.auditor_access"),
    })


@login_required
@permission_required("koru_stats.paps_access")
def paps_reincidentes(request):
    """Quién lleva varios meses seguidos sin llegar al listón.

    ★ Es la única pantalla de todo esto sobre la que se ACTÚA. Las demás
    cuentan; esta señala.

    ⚠ Separada en dos tablas a propósito. Tres meses a cero es alguien que se
    ha ido o está AFK; tres meses volando mucho sin tocar lo obligatorio es
    alguien que está y decide no ir. Juntarlos haría que el segundo pareciera
    el primero, y es justo al revés de quien interesa.
    """
    from . import paps as motor

    pedido = (request.GET.get("meses") or "").strip()
    minimo = int(pedido) if pedido.isdigit() and 2 <= int(pedido) <= 12 else 3
    datos = motor.reincidentes(minimo)

    return render(request, "koru_stats/paps_reincidentes.html", {
        "datos": datos,
        "minimo": minimo,
        "opciones": [2, 3, 4, 6],
        "puede_auditor": request.user.has_perm("koru_stats.auditor_access"),
    })


# El recolector que se pega en la consola de la web de la alianza. Vive aquí y
# no en la plantilla para que no haya que escapar llaves de Django.
#
# ⚠ No guarda ninguna sesión en ningún sitio: se ejecuta en el navegador de
# quien ya está logueado y lo único que sale de ahí es un fichero.
PAPS_RECOLECTOR = r"""(async () => {
  const base = '/api/v1/corporation';
  const per = await fetch(base + '/participation/periods').then(r => r.json());
  const traer = (u) => fetch(u).then(r => r.ok ? r.json() : null).catch(() => null);
  const paquete = {
    generado: new Date().toISOString(),
    origen: location.origin + base,
    roles: ['Undefined','Combat','Logistics','Ewar','Booster','Support',
            'Interdictors','Cyno','CommandDestroyers',
            '(rol sin identificar 9)','FleetCommand'],
    periodos: []
  };
  for (const p of per) for (const m of p.months) {
    const [datos, fc, logi] = await Promise.all([
      traer(`${base}/participation/${p.year}/${m}`),
      traer(`${base}/commander/${p.year}/${m}`),
      traer(`${base}/logi-anchor/${p.year}/${m}`)
    ]);
    if (datos) paquete.periodos.push({ anio: p.year, mes: m, datos, fc, logi });
    console.log('PAPs:', p.year + '-' + m);
  }
  const a = document.createElement('a');
  a.href = URL.createObjectURL(new Blob([JSON.stringify(paquete)], { type: 'application/json' }));
  a.download = 'paps-' + new Date().toISOString().slice(0, 10) + '.json';
  document.body.appendChild(a); a.click(); a.remove();
  console.log('Listo:', paquete.periodos.length, 'meses');
})();"""
