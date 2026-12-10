"""
Koru Stats — tareas Celery de agregacion.

ORDEN DE EJECUCION (importante):
  1. update_ore_prices()               — fetch precios desde Fuzzwork API
  2. aggregate_character_monthly_ore() — ore por char/mes, usando OreMarketPrice
  3. aggregate_character_monthly_summary() — resumen (ISK viene de CharacterMonthlyOre)
  4. fetch_pvp_from_zkillboard()        — PvP desde zKillboard API (zkb.totalValue)

SCHEDULE — anade esto a tu local.py:

    from celery.schedules import crontab

    # Precios + ore + summary cada 6 horas (datos frescos durante el dia)
    CELERYBEAT_SCHEDULE['koru-ore-and-summary'] = {
        'task': 'koru_stats.tasks.run_koru_ore_and_summary',
        'schedule': crontab(hour='*/6', minute=0),
    }
    # PvP una vez al dia (zkillboard API es lenta, no merece mas frecuencia)
    CELERYBEAT_SCHEDULE['koru-daily-pvp'] = {
        'task': 'koru_stats.tasks.aggregate_character_monthly_pvp',
        'schedule': crontab(hour=3, minute=30),
    }

POBLACION INICIAL — ejecuta esto UNA VEZ en el shell de Django:

    from koru_stats.tasks import run_koru_aggregations
    run_koru_aggregations(full=True)
"""

import calendar
import logging
import time
import traceback
from datetime import datetime, timedelta

import requests as http_requests
from celery import shared_task
from django.db import connection
from django.db.models import Sum as OrmSum
from django.utils import timezone

from .models import (
    CharacterMonthlyOre,
    CharacterMonthlySummary,
    CharacterMonthlyPvp,
    CharacterKillRecord,
    OreMarketPrice,
    TrackedCorporation,
)

logger = logging.getLogger(__name__)

# IDs de minerales basicos en EVE Online
MINERAL_IDS = [34, 35, 36, 37, 38, 39, 40, 11399]
# groupID de ice en el SDE de EVE
ICE_GROUP_ID = 465
# Region The Forge (Jita) para precios de referencia
FUZZWORK_REGION = 10000002


# ---------------------------------------------------------------------------
# Helpers internos — corp / periodo
# ---------------------------------------------------------------------------

def _get_active_corp_ids():
    ids = list(
        TrackedCorporation.objects
        .filter(is_active=True)
        .values_list("corporation_id", flat=True)
    )
    return ids if ids else []


def _default_periods(n=2):
    """Ultimos N meses en formato YYYY-MM."""
    hoy = datetime.now()
    result = []
    for i in range(n):
        mes = hoy.month - i
        anio = hoy.year
        if mes <= 0:
            mes += 12
            anio -= 1
        result.append(f"{anio}-{mes:02d}")
    return result


def _all_periods_with_data():
    """
    Todos los periodos YYYY-MM con datos en corptools.
    Sin parametros: usamos %Y-%m directamente (PyMySQL no escapa sin args).
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT DISTINCT periodo FROM (
                    SELECT DATE_FORMAT(date, '%Y-%m') AS periodo
                    FROM corptools_characterminingledger
                    UNION
                    SELECT DATE_FORMAT(date, '%Y-%m') AS periodo
                    FROM corptools_characterwalletjournalentry
                    WHERE ref_type IN ('bounty_prizes', 'ess_escrow_transfer')
                ) t
                ORDER BY periodo ASC
            """)
            return [row[0] for row in cursor.fetchall()]
    except Exception as exc:
        logger.error("koru _all_periods_with_data: %s", exc)
        return []


def _all_pvp_periods():
    """Periodos YYYY-MM: usa _all_periods_with_data como fallback (aastatistics eliminado)."""
    return _all_periods_with_data()


# ---------------------------------------------------------------------------
# Helpers zkillboard API
# ---------------------------------------------------------------------------

ZKILL_BASE    = "https://zkillboard.com/api"
ZKILL_HEADERS = {
    "Accept-Encoding": "gzip",
    "User-Agent":      "Rekium koru_stats/1.0 contact:119057647+RoGiz7@users.noreply.github.com",
}


def _zkill_get(url, max_pages=5):
    """
    Descarga hasta max_pages de zkillboard. Cada pagina tiene max 200 entries.
    Devuelve lista de dicts [{killmail_id, zkb:{totalValue,...}}, ...].
    404 = sin resultados para ese filtro (no es un error).
    """
    results = []
    for page in range(1, max_pages + 1):
        paged = f"{url}page/{page}/"
        try:
            r = http_requests.get(paged, headers=ZKILL_HEADERS, timeout=20)
            if r.status_code == 429:
                logger.warning("zkill 429 — esperando 60s antes de reintentar")
                time.sleep(60)
                r = http_requests.get(paged, headers=ZKILL_HEADERS, timeout=20)
                if r.status_code == 429:
                    logger.warning("zkill 429 persistente — abortando esta URL")
                    break
            if r.status_code == 404:
                break          # sin resultados para este filtro — es normal
            if r.status_code != 200:
                logger.warning("zkill_get %s status=%s", paged, r.status_code)
                break
            if not r.text or not r.text.strip():
                break
            data = r.json()
            if not data:
                break
            results.extend(data)
            if len(data) < 200:
                break          # ultima pagina
        except Exception as exc:
            logger.warning("zkill_get %s: %s", paged, exc)
            break
        time.sleep(0.3)        # rate-limit suave
    return results


def _get_corp_characters(corp_ids):
    """
    Devuelve lista de dicts:
      {char_id, main_char_id, main_char_name, corporation_id}
    Solo personajes de miembros activos en las corps trackeadas.
    """
    if not corp_ids:
        return []
    ph = ",".join(["%s"] * len(corp_ids))
    sql = (
        "SELECT ec.character_id, main_ec.character_id, main_ec.character_name, ec.corporation_id"
        " FROM eveonline_evecharacter          ec"
        " JOIN authentication_characterownership co      ON co.character_id = ec.id"
        " JOIN authentication_userprofile        up      ON up.user_id      = co.user_id"
        " JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id"
        " WHERE ec.corporation_id IN (" + ph + ")"
        " GROUP BY ec.character_id, main_ec.character_id, main_ec.character_name, ec.corporation_id"
    )
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, corp_ids)
            return [
                {"char_id":        row[0],
                 "main_char_id":   row[1],
                 "main_char_name": row[2],
                 "corporation_id": row[3]}
                for row in cursor.fetchall()
            ]
    except Exception as exc:
        logger.error("koru _get_corp_characters: %s", exc)
        return []


def _period_to_yyyymm(period):
    """'2026-05' -> 202605 (int). Usado para comparar sin DATE_FORMAT + params."""
    anio, mes = period.split("-")
    return int(anio) * 100 + int(mes)


# ---------------------------------------------------------------------------
# Helpers de precios — Fuzzwork Market API
# ---------------------------------------------------------------------------

def _fetch_fuzzwork_prices(type_ids):
    """
    Fetch precios desde Fuzzwork Market API.
    Retorna {type_id: {'buy': float, 'sell': float}}.
    """
    if not type_ids:
        return {}

    result = {}
    chunk_size = 200

    for i in range(0, len(type_ids), chunk_size):
        chunk = type_ids[i : i + chunk_size]
        url = (
            "https://market.fuzzwork.co.uk/aggregates/"
            "?region=" + str(FUZZWORK_REGION) +
            "&types=" + ",".join(str(t) for t in chunk)
        )
        try:
            resp = http_requests.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
            for tid_str, prices in data.items():
                tid = int(tid_str)
                result[tid] = {
                    "buy":  float((prices.get("buy")  or {}).get("max", 0) or 0),
                    "sell": float((prices.get("sell") or {}).get("min", 0) or 0),
                }
        except Exception as exc:
            logger.error("koru _fetch_fuzzwork_prices chunk %d: %s", i, exc)

    return result


def _get_ore_data():
    """
    Retorna (raw_ores, ore_materials, compressed_map).

    raw_ores: list de (type_id, type_name, portion_size)  — solo ores RAW
    ore_materials: {type_id: [(mat_id, qty_per_unit), ...]}
    compressed_map: {raw_type_id: compressed_type_id}

    Intenta leer portionSize de eve_sde_itemtype.
    Si la columna no existe, asume 100 (correcto para la mayoria de ores k-space).
    """
    mineral_ids_str = ",".join(str(m) for m in MINERAL_IDS)

    # Intentar con 'portionSize' (CamelCase del EVE SDE original)
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT it.id, it.name, COALESCE(it.portionSize, 100) "
                "FROM eve_sde_itemtype it "
                "JOIN eve_sde_itemtypematerials itm ON itm.item_type_id = it.id "
                "WHERE itm.material_item_type_id IN (" + mineral_ids_str + ") "
                "AND it.published = 1 "
                "ORDER BY it.name"
            )
            rows = cursor.fetchall()
    except Exception:
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT DISTINCT it.id, it.name "
                    "FROM eve_sde_itemtype it "
                    "JOIN eve_sde_itemtypematerials itm ON itm.item_type_id = it.id "
                    "WHERE itm.material_item_type_id IN (" + mineral_ids_str + ") "
                    "AND it.published = 1 "
                    "ORDER BY it.name"
                )
                rows = [(r[0], r[1], 100) for r in cursor.fetchall()]
        except Exception as exc2:
            logger.error("koru _get_ore_data: %s", exc2)
            return [], {}, {}

    if not rows:
        return [], {}, {}

    all_ore_types = [(int(r[0]), r[1], int(r[2] or 100)) for r in rows]

    # Separar raw y comprimidos
    raw_ores = [(tid, name, ps) for tid, name, ps in all_ore_types
                if not name.startswith("Compressed ")]
    compressed_by_name = {name: tid for tid, name, _ in all_ore_types
                          if name.startswith("Compressed ")}

    compressed_map = {}
    for tid, name, _ in raw_ores:
        comp_name = "Compressed " + name
        if comp_name in compressed_by_name:
            compressed_map[tid] = compressed_by_name[comp_name]

    raw_ids = [r[0] for r in raw_ores]
    portion_by_id = {r[0]: r[2] for r in raw_ores}
    ore_materials = {}

    # Rendimiento por unidad. SIN filtrar a los 8 minerales clasicos: el mineral
    # lunar rinde materiales lunares (Hydrocarbons, Chromium, Silicates...) y
    # filtrarlos dejaba a Chromite y Lavish Chromite valorados a cero.
    crudo_mats = {}
    if raw_ids:
        ph = ",".join(["%s"] * len(raw_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT item_type_id, material_item_type_id, quantity "
                "FROM eve_sde_itemtypematerials "
                "WHERE item_type_id IN (" + ph + ")",
                raw_ids
            )
            for ore_id, mat_id, qty in cursor.fetchall():
                if qty is None:
                    continue
                ps = portion_by_id.get(ore_id, 100)
                crudo_mats.setdefault(ore_id, {})[mat_id] = float(qty)
                ore_materials.setdefault(ore_id, []).append(
                    (mat_id, float(qty) / max(ps, 1)))

    # Ratio de compresion DERIVADO del SDE: cuantas unidades crudas cunde un
    # comprimido. Se compara el rendimiento de los dos por un material comun.
    #
    # NO usar `portion_size` para esto: es el tamano de tanda de REPROCESADO,
    # no el ratio. Confundirlos hizo que el contrato del tax lunar pidiera el 1%
    # de lo debido. Verificado 2026-08-04: Veldspar 34:400 vs Compressed
    # Veldspar 34:400, y Chromite 16633:10,16641:40 igual que su comprimido.
    # Todo el mineral comprime 1:1, pero se deriva por si algun ore no lo cumple.
    ratios = {}
    comp_ids = [c for c in compressed_map.values()]
    comp_mats = {}
    if comp_ids:
        ph = ",".join(["%s"] * len(comp_ids))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT item_type_id, material_item_type_id, quantity "
                "FROM eve_sde_itemtypematerials "
                "WHERE item_type_id IN (" + ph + ")",
                comp_ids
            )
            for cid, mat_id, qty in cursor.fetchall():
                if qty:
                    comp_mats.setdefault(cid, {})[mat_id] = float(qty)

    for raw_id, comp_id in compressed_map.items():
        r_mats, c_mats = crudo_mats.get(raw_id, {}), comp_mats.get(comp_id, {})
        comunes = set(r_mats) & set(c_mats)
        if not comunes:
            continue
        mat = max(comunes, key=lambda m: r_mats[m])
        if r_mats[mat]:
            ratios[raw_id] = c_mats[mat] / r_mats[mat]

    return raw_ores, ore_materials, compressed_map, ratios


def _get_ice_data():
    """
    Retorna (ice_types, ice_materials, compressed_map) para tipos de hielo.
    Usa groupID=465 (Ice) de la SDE para encontrar todos los tipos de ice.
    ice_types: list de (type_id, type_name, portion_size)
    ice_materials: {type_id: [(mat_id, qty_per_unit), ...]}
    compressed_map: {raw_type_id: compressed_type_id}
    """
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT DISTINCT it.id, it.name, COALESCE(it.portion_size, 1) "
                "FROM eve_sde_itemtype it "
                "JOIN eve_sde_itemgroup ig ON ig.id = it.group_id "
                "WHERE ig.id = %s AND it.published = 1 "
                "AND it.name NOT LIKE 'Compressed %%' "
                "ORDER BY it.name",
                [ICE_GROUP_ID]
            )
            rows = cursor.fetchall()
    except Exception as exc:
        logger.error("koru _get_ice_data: %s", exc)
        return [], {}, {}

    if not rows:
        logger.warning("koru _get_ice_data: no se encontraron tipos de ice en SDE (groupID=%s)", ICE_GROUP_ID)
        return [], {}, {}

    ice_types = [(int(r[0]), r[1], int(r[2] or 1)) for r in rows]
    ice_ids = [t[0] for t in ice_types]
    portion_by_id = {t[0]: t[2] for t in ice_types}

    # Compressed ice map
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT it.id, it.name FROM eve_sde_itemtype it "
                "JOIN eve_sde_itemgroup ig ON ig.id = it.group_id "
                "WHERE ig.id = %s AND it.published = 1 "
                "AND it.name LIKE 'Compressed %%'",
                [ICE_GROUP_ID]
            )
            comp_rows = cursor.fetchall()
    except Exception:
        comp_rows = []

    compressed_by_name = {r[1]: int(r[0]) for r in comp_rows}
    compressed_map = {}
    for tid, name, _ in ice_types:
        comp_name = "Compressed " + name
        if comp_name in compressed_by_name:
            compressed_map[tid] = compressed_by_name[comp_name]

    # Ice reprocessing materials
    ice_materials = {}
    if ice_ids:
        ph = ",".join(["%s"] * len(ice_ids))
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT item_type_id, material_item_type_id, quantity "
                    "FROM eve_sde_itemtypematerials "
                    "WHERE item_type_id IN (" + ph + ")",
                    ice_ids
                )
                for ore_id, mat_id, qty in cursor.fetchall():
                    ps = portion_by_id.get(ore_id, 1)
                    if qty is None:
                        continue
                    qty_per_unit = float(qty) / max(ps, 1)
                    ice_materials.setdefault(ore_id, []).append((mat_id, qty_per_unit))
        except Exception as exc:
            logger.error("koru _get_ice_data materials: %s", exc)

    return ice_types, ice_materials, compressed_map


def _get_group_ids_by_names(group_names):
    """Retorna {group_name: group_id} desde eve_sde_itemgroup."""
    if not group_names:
        return {}
    ph = ",".join(["%s"] * len(group_names))
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT id, name FROM eve_sde_itemgroup WHERE name IN (" + ph + ")",
                group_names
            )
            return {row[1]: int(row[0]) for row in cursor.fetchall()}
    except Exception as exc:
        logger.error("koru _get_group_ids_by_names: %s", exc)
        return {}


def _get_generic_resource_data(group_ids):
    """
    Retorna (raw_types, type_materials, compressed_map) para cualquier lista de group_ids.
    Util para moon ore, gas, y otros recursos minables.

    raw_types: [(type_id, type_name, portion_size), ...]  — excluye 'Compressed *'
    type_materials: {type_id: [(mat_id, qty_per_unit), ...]}
    compressed_map: {raw_type_id: compressed_type_id}
    """
    if not group_ids:
        return [], {}, {}
    ph = ",".join(["%s"] * len(group_ids))
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT it.id, it.name, COALESCE(it.portion_size, 1) "
                "FROM eve_sde_itemtype it "
                "WHERE it.group_id IN (" + ph + ") AND it.published = 1 "
                "ORDER BY it.name",
                group_ids
            )
            rows = cursor.fetchall()
    except Exception as exc:
        logger.error("koru _get_generic_resource_data: %s", exc)
        return [], {}, {}

    if not rows:
        return [], {}, {}

    all_types          = [(int(r[0]), r[1], int(r[2] or 1)) for r in rows]
    raw_types          = [(tid, name, ps) for tid, name, ps in all_types
                          if not name.startswith("Compressed ")]
    compressed_by_name = {name: tid for tid, name, _ in all_types
                          if name.startswith("Compressed ")}

    compressed_map = {}
    for tid, name, _ in raw_types:
        comp_name = "Compressed " + name
        if comp_name in compressed_by_name:
            compressed_map[tid] = compressed_by_name[comp_name]

    raw_ids        = [t[0] for t in raw_types]
    portion_by_id  = {t[0]: t[2] for t in raw_types}
    type_materials = {}

    if raw_ids:
        ph2 = ",".join(["%s"] * len(raw_ids))
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    "SELECT item_type_id, material_item_type_id, quantity "
                    "FROM eve_sde_itemtypematerials "
                    "WHERE item_type_id IN (" + ph2 + ")",
                    raw_ids
                )
                for ore_id, mat_id, qty in cursor.fetchall():
                    ps = portion_by_id.get(ore_id, 1)
                    if qty is None:
                        continue
                    qty_per_unit = float(qty) / max(ps, 1)
                    type_materials.setdefault(ore_id, []).append((mat_id, qty_per_unit))
        except Exception as exc:
            logger.error("koru _get_generic_resource_data materials: %s", exc)

    return raw_types, type_materials, compressed_map


# ---------------------------------------------------------------------------
# Tarea 0 — OreMarketPrice (precios desde Fuzzwork)
# ---------------------------------------------------------------------------

@shared_task
def update_ore_prices():
    """
    Actualiza OreMarketPrice con precios de Fuzzwork Market API.

    Precios almacenados (ISK por unidad de ore RAW):
      price_raw:         precio market sell por unidad sin comprimir
      price_compressed:  precio equivalente si se vende comprimido
                         (compressed_sell / portion_size, ratio tipico 100:1)
      price_reprocessed: ISK por unidad al reprocesar al 85%
                         (Sum mat_qty_per_unit x 0.85 x mineral_sell)

    Debe ejecutarse ANTES de aggregate_character_monthly_ore.
    """
    raw_ores, ore_materials, compressed_map, ratios = _get_ore_data()
    if not raw_ores:
        logger.warning("update_ore_prices: no se encontraron ores en SDE")
        return 0

    todos_los_materiales = {m for mats in ore_materials.values() for m, _ in mats}
    all_ids = (
        [tid for tid, _, _ in raw_ores]
        + list(compressed_map.values())
        + MINERAL_IDS
        + list(todos_los_materiales)
    )
    prices = _fetch_fuzzwork_prices(list(set(all_ids)))

    if not prices:
        logger.error("update_ore_prices: Fuzzwork no devolvio precios")
        return 0

    saved = 0
    for ore_id, ore_name, portion_size in raw_ores:
        price_raw = prices.get(ore_id, {}).get("sell", 0)

        comp_id = compressed_map.get(ore_id)
        if comp_id and comp_id in prices:
            comp_sell = prices[comp_id].get("sell", 0)
            # Precio por unidad CRUDA equivalente. El ratio sale del SDE, no de
            # `portion_size` (ver _get_ore_data): con la division por 100 este
            # valor salia 100 veces por debajo del reprocesado.
            price_compressed = comp_sell / max(ratios.get(ore_id, 1.0), 0.0001)
        else:
            price_compressed = 0.0

        price_reprocessed = 0.0
        for mat_id, qty_per_unit in ore_materials.get(ore_id, []):
            mineral_sell = prices.get(mat_id, {}).get("sell", 0)
            price_reprocessed += qty_per_unit * 0.85 * mineral_sell

        OreMarketPrice.objects.update_or_create(
            type_id=ore_id,
            defaults={
                "type_name":         ore_name,
                "price_raw":         round(price_raw,         4),
                "price_compressed":  round(price_compressed,  4),
                "price_reprocessed": round(price_reprocessed, 4),
            },
        )
        saved += 1

    # --- Ice ---
    ice_types, ice_materials, ice_compressed_map = _get_ice_data()
    if ice_types:
        all_ice_ids = (
            [tid for tid, _, _ in ice_types]
            + list(ice_compressed_map.values())
            + list({mat_id for mats in ice_materials.values() for mat_id, _ in mats})
        )
        ice_prices = _fetch_fuzzwork_prices(list(set(all_ice_ids)))

        for ice_id, ice_name, portion_size in ice_types:
            price_raw = ice_prices.get(ice_id, {}).get("sell", 0)

            comp_id = ice_compressed_map.get(ice_id)
            if comp_id and comp_id in ice_prices:
                comp_sell = ice_prices[comp_id].get("sell", 0)
                price_compressed = comp_sell / max(portion_size, 1)
            else:
                price_compressed = 0.0

            price_reprocessed = 0.0
            for mat_id, qty_per_unit in ice_materials.get(ice_id, []):
                mat_sell = ice_prices.get(mat_id, {}).get("sell", 0)
                price_reprocessed += qty_per_unit * 0.85 * mat_sell

            OreMarketPrice.objects.update_or_create(
                type_id=ice_id,
                defaults={
                    "type_name":         ice_name,
                    "price_raw":         round(price_raw,         4),
                    "price_compressed":  round(price_compressed,  4),
                    "price_reprocessed": round(price_reprocessed, 4),
                },
            )
            saved += 1
        logger.info("update_ore_prices: %d tipos de ice actualizados", len(ice_types))
    else:
        logger.warning("update_ore_prices: no se encontraron tipos de ice en SDE")

    # --- Moon Ore ---
    moon_group_ids = _get_group_ids_by_names([
        "Ubiquitous Moon Asteroids", "Common Moon Asteroids",
        "Uncommon Moon Asteroids", "Rare Moon Asteroids", "Exceptional Moon Asteroids",
        "Prismaticite",
    ])
    if moon_group_ids:
        moon_types, moon_materials, moon_compressed_map = _get_generic_resource_data(
            list(moon_group_ids.values())
        )
        if moon_types:
            all_moon_ids = (
                [tid for tid, _, _ in moon_types]
                + list(moon_compressed_map.values())
                + list({mat_id for mats in moon_materials.values() for mat_id, _ in mats})
            )
            moon_prices = _fetch_fuzzwork_prices(list(set(all_moon_ids)))
            def _px(d, tid):
                # El mineral lunar apenas se opera en crudo ni comprimido: lo
                # normal es reprocesar y vender el material. Cuando no hay
                # ordenes de venta (Lavish Chromite, sell=0) se cae al `buy`.
                v = d.get(tid, {})
                return v.get("sell", 0) or v.get("buy", 0) or 0

            for m_id, m_name, portion_size in moon_types:
                price_raw = _px(moon_prices, m_id)
                comp_id = moon_compressed_map.get(m_id)
                if comp_id and comp_id in moon_prices:
                    # SIN dividir entre portion_size: el mineral lunar comprime
                    # 1:1. `portion_size` es la tanda de REPROCESADO, no el ratio
                    # de compresion. Verificado por seis vias (2026-08-04), la
                    # mas directa: Coesite 10 m3 -> Compressed Coesite 0,1 m3, y
                    # los dos rinden 35:2000,36:400,16636:65 identicos.
                    # Con la division este valor salia 100 veces por debajo del
                    # reprocesado, o sea arbitraje imposible.
                    price_compressed = _px(moon_prices, comp_id)
                else:
                    price_compressed = 0.0
                price_reprocessed = sum(
                    qty_per_unit * 0.85 * moon_prices.get(mat_id, {}).get("sell", 0)
                    for mat_id, qty_per_unit in moon_materials.get(m_id, [])
                )
                OreMarketPrice.objects.update_or_create(
                    type_id=m_id,
                    defaults={
                        "type_name":         m_name,
                        "price_raw":         round(price_raw,         4),
                        "price_compressed":  round(price_compressed,  4),
                        "price_reprocessed": round(price_reprocessed, 4),
                    },
                )
                saved += 1
            logger.info("update_ore_prices: %d tipos de moon ore actualizados", len(moon_types))
    else:
        logger.warning("update_ore_prices: no se encontraron grupos de moon ore en SDE")

    # --- Gas (Harvestable Cloud + Compressed Gas en grupo separado) ---
    gas_group_ids = _get_group_ids_by_names(["Harvestable Cloud", "Compressed Gas"])
    harvestable_gid  = gas_group_ids.get("Harvestable Cloud")
    compressed_gid   = gas_group_ids.get("Compressed Gas")
    if harvestable_gid:
        gas_types, _, _ = _get_generic_resource_data([harvestable_gid])
        # Construir compressed_map desde el grupo "Compressed Gas"
        gas_compressed_map = {}
        if compressed_gid:
            try:
                with connection.cursor() as cursor:
                    cursor.execute(
                        "SELECT id, name FROM eve_sde_itemtype "
                        "WHERE group_id = %s AND published = 1",
                        [compressed_gid]
                    )
                    comp_by_name = {row[1]: int(row[0]) for row in cursor.fetchall()}
                for g_id, g_name, _ in gas_types:
                    comp_name = "Compressed " + g_name
                    if comp_name in comp_by_name:
                        gas_compressed_map[g_id] = comp_by_name[comp_name]
            except Exception as exc:
                logger.error("update_ore_prices gas compressed map: %s", exc)
        if gas_types:
            all_gas_ids = (
                [tid for tid, _, _ in gas_types]
                + list(gas_compressed_map.values())
            )
            gas_prices = _fetch_fuzzwork_prices(list(set(all_gas_ids)))
            for g_id, g_name, portion_size in gas_types:
                price_raw = gas_prices.get(g_id, {}).get("sell", 0)
                comp_id   = gas_compressed_map.get(g_id)
                if comp_id and comp_id in gas_prices:
                    price_compressed = gas_prices[comp_id].get("sell", 0) / max(portion_size, 1)
                else:
                    price_compressed = 0.0
                OreMarketPrice.objects.update_or_create(
                    type_id=g_id,
                    defaults={
                        "type_name":         g_name,
                        "price_raw":         round(price_raw,        4),
                        "price_compressed":  round(price_compressed, 4),
                        "price_reprocessed": 0.0,
                    },
                )
                saved += 1
            logger.info("update_ore_prices: %d tipos de gas actualizados (%d con precio comprimido)",
                        len(gas_types), len(gas_compressed_map))

    logger.info("update_ore_prices: %d tipos totales actualizados desde Fuzzwork", saved)
    return saved


# ---------------------------------------------------------------------------
# Tarea 1 — CharacterMonthlyOre (con 3 valoraciones de ISK)
# ---------------------------------------------------------------------------

@shared_task
def aggregate_character_monthly_ore(periods=None, full=False):
    """
    Agrega desglose de ore por personaje principal, mes y tipo de mineral.
    Calcula isk / isk_compressed / isk_reprocessed usando OreMarketPrice.
    Debe ejecutarse DESPUES de update_ore_prices.
    """
    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        return 0

    periods = _all_periods_with_data() if full else (periods or _default_periods())
    if not periods:
        return 0

    yyyymm_list = [_period_to_yyyymm(p) for p in periods]
    ph_corps    = ",".join(["%s"] * len(corp_ids))
    ph_periods  = ",".join(["%s"] * len(yyyymm_list))

    sql = (
        "SELECT"
        "    main_ec.character_id   AS main_character_id,"
        "    ec.corporation_id,"
        "    DATE_FORMAT(ml.date, '%%Y-%%m') AS period,"
        "    it.id                  AS type_id,"
        "    it.name                AS type_name,"
        "    SUM(ml.quantity)                       AS quantity,"
        "    ROUND(SUM(ml.quantity * it.volume), 2) AS m3"
        " FROM corptools_characterminingledger ml"
        " JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id"
        " JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id"
        " JOIN authentication_characterownership co      ON co.character_id = ec.id"
        " JOIN authentication_userprofile        up      ON up.user_id      = co.user_id"
        " JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id"
        " JOIN eve_sde_itemtype                  it      ON it.id           = ml.type_name_id"
        " WHERE ec.corporation_id IN (" + ph_corps + ")"
        " AND (YEAR(ml.date) * 100 + MONTH(ml.date)) IN (" + ph_periods + ")"
        " GROUP BY main_ec.character_id, ec.corporation_id,"
        "          DATE_FORMAT(ml.date, '%%Y-%%m'), it.id, it.name"
    )

    try:
        with connection.cursor() as cursor:
            cursor.execute(sql, corp_ids + yyyymm_list)
            rows = cursor.fetchall()

        price_map = {p.type_id: p for p in OreMarketPrice.objects.all()}

        for row in rows:
            main_char_id = row[0]
            corp_id      = row[1]
            period       = row[2]
            type_id      = row[3]
            type_name    = row[4]
            qty          = int(row[5] or 0)
            m3           = float(row[6] or 0)

            price_info = price_map.get(type_id)
            if price_info:
                isk      = round(qty * float(price_info.price_raw),         2)
                isk_comp = round(qty * float(price_info.price_compressed),  2)
                isk_repr = round(qty * float(price_info.price_reprocessed), 2)
            else:
                isk = isk_comp = isk_repr = 0.0

            CharacterMonthlyOre.objects.update_or_create(
                main_character_id=main_char_id,
                period=period,
                type_id=type_id,
                defaults={
                    "corporation_id":  corp_id,
                    "type_name":       type_name,
                    "quantity":        qty,
                    "m3":              m3,
                    "isk":             isk,
                    "isk_compressed":  isk_comp,
                    "isk_reprocessed": isk_repr,
                },
            )

        logger.info("koru aggregate_ore: %d registros, %d periodos", len(rows), len(periods))
        return len(rows)

    except Exception as exc:
        logger.error("koru aggregate_ore error: %s", exc)
        raise


# ---------------------------------------------------------------------------
# Tarea 2 — CharacterMonthlySummary (ISK desde CharacterMonthlyOre)
# ---------------------------------------------------------------------------

@shared_task
def aggregate_character_monthly_summary(periods=None, full=False):
    """
    Agrega mining + bounties + ESS por personaje principal por mes.
    Los ISK de mining vienen de CharacterMonthlyOre (3 valoraciones).
    Debe ejecutarse DESPUES de aggregate_character_monthly_ore.
    """
    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        logger.warning("koru aggregate_summary: no hay corps activas configuradas")
        return 0

    periods = _all_periods_with_data() if full else (periods or _default_periods())
    if not periods:
        logger.warning("koru aggregate_summary: no hay periodos con datos")
        return 0

    yyyymm_list = [_period_to_yyyymm(p) for p in periods]
    ph_corps    = ",".join(["%s"] * len(corp_ids))
    ph_periods  = ",".join(["%s"] * len(yyyymm_list))
    params      = corp_ids + yyyymm_list

    sql_mining = (
        "SELECT"
        "    main_ec.character_id   AS main_character_id,"
        "    main_ec.character_name AS main_character_name,"
        "    ec.corporation_id,"
        "    DATE_FORMAT(ml.date, '%%Y-%%m') AS period,"
        "    SUM(ml.quantity)                       AS mining_units,"
        "    ROUND(SUM(ml.quantity * it.volume), 2) AS mining_m3"
        " FROM corptools_characterminingledger ml"
        " JOIN corptools_characteraudit          cau     ON cau.id          = ml.character_id"
        " JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id"
        " JOIN authentication_characterownership co      ON co.character_id = ec.id"
        " JOIN authentication_userprofile        up      ON up.user_id      = co.user_id"
        " JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id"
        " JOIN eve_sde_itemtype                  it      ON it.id           = ml.type_name_id"
        " WHERE ec.corporation_id IN (" + ph_corps + ")"
        " AND (YEAR(ml.date) * 100 + MONTH(ml.date)) IN (" + ph_periods + ")"
        " GROUP BY main_ec.character_id, main_ec.character_name,"
        "          ec.corporation_id, DATE_FORMAT(ml.date, '%%Y-%%m')"
    )

    sql_bounty = (
        "SELECT"
        "    main_ec.character_id              AS main_character_id,"
        "    MAX(main_ec.character_name)        AS main_character_name,"
        "    MAX(ec.corporation_id)             AS corporation_id,"
        "    DATE_FORMAT(wj.date, '%%Y-%%m')   AS period,"
        "    SUM(CASE WHEN wj.ref_type = 'bounty_prizes'       THEN wj.amount ELSE 0 END) AS bounty_isk,"
        "    SUM(CASE WHEN wj.ref_type = 'ess_escrow_transfer' THEN wj.amount ELSE 0 END) AS ess_isk"
        " FROM corptools_characterwalletjournalentry wj"
        " JOIN corptools_characteraudit          cau     ON cau.id          = wj.character_id"
        " JOIN eveonline_evecharacter            ec      ON ec.id           = cau.character_id"
        " JOIN authentication_characterownership co      ON co.character_id = ec.id"
        " JOIN authentication_userprofile        up      ON up.user_id      = co.user_id"
        " JOIN eveonline_evecharacter            main_ec ON main_ec.id      = up.main_character_id"
        " WHERE wj.ref_type IN ('bounty_prizes', 'ess_escrow_transfer')"
        " AND wj.amount > 0"
        " AND ec.corporation_id IN (" + ph_corps + ")"
        " AND (YEAR(wj.date) * 100 + MONTH(wj.date)) IN (" + ph_periods + ")"
        " GROUP BY main_ec.character_id, DATE_FORMAT(wj.date, '%%Y-%%m')"
    )

    try:
        with connection.cursor() as cursor:
            cursor.execute(sql_mining, params)
            cols   = [c[0] for c in cursor.description]
            mining = {(r[0], r[3]): dict(zip(cols, r)) for r in cursor.fetchall()}

        with connection.cursor() as cursor:
            cursor.execute(sql_bounty, params)
            # {(main_char_id, period): {name, corp_id, bounty, ess}}
            bounty = {
                (r[0], r[3]): {
                    "main_character_name": r[1],
                    "corporation_id":      r[2],
                    "bounty_isk":          r[4] or 0,
                    "ess_isk":             r[5] or 0,
                }
                for r in cursor.fetchall()
            }

        ore_isk_qs = (
            CharacterMonthlyOre.objects
            .filter(period__in=periods, corporation_id__in=corp_ids)
            .values("main_character_id", "period")
            .annotate(
                total_isk=OrmSum("isk"),
                total_isk_c=OrmSum("isk_compressed"),
                total_isk_r=OrmSum("isk_reprocessed"),
            )
        )
        ore_isk = {
            (r["main_character_id"], r["period"]): r
            for r in ore_isk_qs
        }

        all_keys = set(mining) | set(bounty)
        for key in all_keys:
            char_id, period = key
            m   = mining.get(key, {})
            b   = bounty.get(key, {})
            ore = ore_isk.get(key, {})

            # Usar mining como fuente principal; bounty como fallback
            # (un puro ratero no tiene fila en mining → corp_id y nombre vendrían vacíos)
            char_name = m.get("main_character_name") or b.get("main_character_name", "")
            corp_id   = m.get("corporation_id")      or b.get("corporation_id", 0)

            CharacterMonthlySummary.objects.update_or_create(
                main_character_id=char_id,
                period=period,
                defaults={
                    "main_character_name":    char_name,
                    "corporation_id":         corp_id,
                    "mining_units":           m.get("mining_units", 0) or 0,
                    "mining_m3":              m.get("mining_m3", 0) or 0,
                    "mining_isk":             float(ore.get("total_isk",   0) or 0),
                    "mining_isk_compressed":  float(ore.get("total_isk_c", 0) or 0),
                    "mining_isk_reprocessed": float(ore.get("total_isk_r", 0) or 0),
                    "bounty_isk":             b.get("bounty_isk", 0),
                    "ess_isk":                b.get("ess_isk",    0),
                },
            )

        logger.info("koru aggregate_summary: %d registros, %d periodos", len(all_keys), len(periods))
        return len(all_keys)

    except Exception as exc:
        logger.error("koru aggregate_summary error: %s", exc)
        raise


# ---------------------------------------------------------------------------
# Tarea 3 — CharacterMonthlyPvp (zKillboard corp-level, paginado sin filtro fecha)
# ---------------------------------------------------------------------------

ESI_BASE    = "https://esi.evetech.net/latest"
ESI_HEADERS = {"User-Agent": "Rekium koru_stats/1.0 contact:119057647+RoGiz7@users.noreply.github.com"}


def _esi_killmail(killmail_id, kz_hash):
    """Fetch killmail completo desde ESI. Devuelve dict o None."""
    url = f"{ESI_BASE}/killmails/{killmail_id}/{kz_hash}/"
    try:
        r = http_requests.get(url, headers=ESI_HEADERS, timeout=15)
        if r.status_code == 200:
            return r.json()
    except Exception as exc:
        logger.warning("ESI killmail %s: %s", killmail_id, exc)
    return None


def _esi_type_name(type_id, cache={}):
    """Devuelve el nombre del tipo EVE. Cache en memoria durante la tarea."""
    if type_id in cache:
        return cache[type_id]
    if not type_id:
        return ""
    try:
        url = f"{ESI_BASE}/universe/types/{type_id}/?language=en"
        r = http_requests.get(url, headers=ESI_HEADERS, timeout=10)
        if r.status_code == 200:
            name = r.json().get("name", "")
            cache[type_id] = name
            return name
    except Exception as exc:
        logger.warning("ESI type %s: %s", type_id, exc)
    cache[type_id] = ""
    return ""



@shared_task
def fetch_pvp_from_zkillboard(periods=None, full=False):
    """
    Descarga kills/losses de zKillboard a nivel de CORP sin filtro de fecha
    (startTime/endTime eliminado por zkill). Pagina hasta cubrir los periodos
    objetivo y usa ESI para conocer fecha y personaje de cada killmail.

    Lógica:
      - Por cada página de corp kills/losses (200 por página):
        1. Fetch ESI del killmail → obtiene killmail_time y victim/attackers
        2. Filtra kills dentro de nuestros periodos objetivo
        3. Para cuando todos los kills de la página son anteriores al periodo más antiguo
    """
    from collections import defaultdict

    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        logger.warning("koru fetch_pvp: sin corps activas")
        return 0

    if full:
        periods = _all_periods_with_data() or _default_periods(6)
    else:
        periods = periods or _default_periods(2)

    if not periods:
        logger.warning("koru fetch_pvp: sin periodos")
        return 0

    # Calcular rango de fechas a cubrir
    sorted_periods = sorted(periods)
    oldest_period  = sorted_periods[0]   # "YYYY-MM"
    oldest_cutoff  = oldest_period + "-01"   # "YYYY-MM-01"

    # Mapa char_id (EVE) → {main_char_id, main_char_name, corporation_id}
    characters = _get_corp_characters(corp_ids)
    if not characters:
        logger.warning("koru fetch_pvp: sin personajes en corp")
        return 0

    char_map = {c["char_id"]: c for c in characters}
    logger.info("koru fetch_pvp: %d chars, %d corps, periodos %s→%s",
                len(char_map), len(corp_ids), oldest_period, sorted_periods[-1])

    agg = defaultdict(lambda: {
        "main_char_name":   "",
        "corporation_id":   0,
        "ships_destroyed":  0,
        "ships_lost":       0,
        "isk_destroyed":    0.0,
        "isk_lost":         0.0,
        "final_blows":      0,
        "participations":   0,
        "solo_kills":       0,
        "top_damage_kills": 0,
        "damage_dealt":     0,
    })

    total_esi    = 0
    pending_names = set()   # IDs de chars/corps enemigos a resolver al final

    for corp_id in corp_ids:
        for kind in ("kills", "losses"):
            logger.info("koru fetch_pvp: corp=%s %s — paginando...", corp_id, kind)
            page = 1
            done = False

            while not done and page <= 50:   # max 50 páginas = 10 000 killmails
                url = f"{ZKILL_BASE}/{kind}/corporationID/{corp_id}/page/{page}/"
                kms = _zkill_get_single_page(url)

                if not kms:
                    break

                all_too_old = True
                for km in kms:
                    if not isinstance(km, dict):
                        continue
                    km_id   = km.get("killmail_id")
                    zkb     = km.get("zkb", {})
                    km_hash = zkb.get("hash")
                    value   = float(zkb.get("totalValue", 0) or 0)
                    if not km_id or not km_hash:
                        continue

                    esi = _esi_killmail(km_id, km_hash)
                    total_esi += 1
                    if not esi:
                        continue
                    time.sleep(0.05)

                    km_time = esi.get("killmail_time", "")   # "2026-06-07T11:26:02Z"
                    period  = km_time[:7]   # "2026-06"

                    if km_time[:10] < oldest_cutoff:
                        done = True          # este y siguientes son demasiado viejos
                        break

                    all_too_old = False

                    if period not in periods:
                        continue            # fuera del rango objetivo pero no demasiado viejo

                    km_date = km_time[:10] if km_time else None  # "2026-06-07"
                    km_hour = int(km_time[11:13]) if km_time and len(km_time) >= 13 else None  # 0-23 UTC
                    victim_ship = esi.get("victim", {}).get("ship_type_id", 0)

                    if kind == "losses":
                        victim  = esi.get("victim", {})
                        char_id = victim.get("character_id")
                        if char_id and char_id in char_map:
                            c   = char_map[char_id]
                            key = (c["main_char_id"], period)
                            agg[key]["main_char_name"] = c["main_char_name"]
                            agg[key]["corporation_id"] = c["corporation_id"]
                            agg[key]["ships_lost"]  += 1
                            agg[key]["isk_lost"]    += value
                            own_ship = victim.get("ship_type_id", 0)
                            # Capturar el piloto que dio el final blow
                            attackers   = esi.get("attackers", [])
                            final_att   = next((a for a in attackers if a.get("final_blow")), None)
                            e_char_id   = final_att.get("character_id")   if final_att else None
                            e_corp_id   = final_att.get("corporation_id") if final_att else None
                            # Acumular IDs para resolver nombres en batch al final
                            if e_char_id:
                                pending_names.add(e_char_id)
                            if e_corp_id:
                                pending_names.add(e_corp_id)
                            CharacterKillRecord.objects.update_or_create(
                                main_character_id=c["main_char_id"],
                                killmail_id=km_id,
                                defaults=dict(
                                    main_character_name=c["main_char_name"],
                                    period=period,
                                    is_loss=True,
                                    ship_type_id=own_ship,
                                    ship_name=_esi_type_name(own_ship),
                                    value_isk=value,
                                    kill_date=km_date,
                                    kill_hour=km_hour,
                                    final_blow=False,
                                    solo=False,
                                    enemy_char_id=e_char_id,
                                    enemy_corp_id=e_corp_id,
                                ),
                            )

                    else:
                        attackers  = esi.get("attackers", [])
                        is_solo    = zkb.get("solo", False)
                        max_dmg    = max((a.get("damage_done", 0) for a in attackers), default=0)
                        victim     = esi.get("victim", {})
                        v_corp     = victim.get("corporation_id")
                        v_alli     = victim.get("alliance_id")
                        if v_corp:
                            pending_names.add(v_corp)
                        for att in attackers:
                            char_id = att.get("character_id")
                            if not char_id or char_id not in char_map:
                                continue
                            c   = char_map[char_id]
                            key = (c["main_char_id"], period)
                            agg[key]["main_char_name"] = c["main_char_name"]
                            agg[key]["corporation_id"] = c["corporation_id"]
                            agg[key]["participations"]  += 1
                            dmg = att.get("damage_done", 0)
                            agg[key]["damage_dealt"]    += dmg
                            got_final = att.get("final_blow", False)
                            if got_final:
                                agg[key]["ships_destroyed"] += 1
                                agg[key]["isk_destroyed"]   += value
                                agg[key]["final_blows"]     += 1
                                if is_solo:
                                    agg[key]["solo_kills"]  += 1
                            elif dmg == max_dmg and max_dmg > 0:
                                agg[key]["top_damage_kills"] += 1
                            CharacterKillRecord.objects.update_or_create(
                                main_character_id=c["main_char_id"],
                                killmail_id=km_id,
                                defaults=dict(
                                    main_character_name=c["main_char_name"],
                                    period=period,
                                    is_loss=False,
                                    ship_type_id=victim_ship,
                                    ship_name=_esi_type_name(victim_ship),
                                    value_isk=value,
                                    kill_date=km_date,
                                    kill_hour=km_hour,
                                    final_blow=got_final,
                                    solo=is_solo and got_final,
                                    victim_corp_id=v_corp,
                                    victim_alliance_id=v_alli,
                                    victim_char_id=victim.get("character_id"),
                                ),
                            )

                if all_too_old:
                    done = True

                page += 1
                time.sleep(0.5)   # pausa entre páginas zkill

            logger.info("koru fetch_pvp: corp=%s %s — %d páginas, %d calls ESI",
                        corp_id, kind, page - 1, total_esi)

    # ── Resolver nombres de enemigos vía ESI ──
    name_map = {}   # {eve_id: (name, category)}
    if pending_names:
        try:
            ids_list = list(pending_names)
            for i in range(0, len(ids_list), 1000):
                chunk = ids_list[i:i + 1000]
                r = http_requests.post(
                    "https://esi.evetech.net/latest/universe/names/?datasource=tranquility",
                    json=chunk,
                    timeout=20,
                )
                if r.status_code == 200:
                    for entry in r.json():
                        name_map[entry["id"]] = (entry["name"], entry.get("category", ""))
        except Exception as exc:
            logger.warning("koru fetch_pvp: ESI names batch falló: %s", exc)

    # Actualizar enemy_char_name y enemy_corp_name en los KillRecords recién creados
    if name_map:
        from django.db.models import Q
        ids_with_names = list(name_map.keys())
        records_to_update = CharacterKillRecord.objects.filter(
            Q(enemy_char_id__in=ids_with_names) | Q(enemy_corp_id__in=ids_with_names),
            is_loss=True,
        ).only("id", "enemy_char_id", "enemy_corp_id", "enemy_char_name", "enemy_corp_name")
        bulk = []
        for rec in records_to_update:
            changed = False
            if rec.enemy_char_id and rec.enemy_char_id in name_map and not rec.enemy_char_name:
                rec.enemy_char_name = name_map[rec.enemy_char_id][0]
                changed = True
            if rec.enemy_corp_id and rec.enemy_corp_id in name_map and not rec.enemy_corp_name:
                rec.enemy_corp_name = name_map[rec.enemy_corp_id][0]
                changed = True
            if changed:
                bulk.append(rec)
        if bulk:
            CharacterKillRecord.objects.bulk_update(bulk, ["enemy_char_name", "enemy_corp_name"])
            logger.info("koru fetch_pvp: %d enemy names actualizados", len(bulk))

        # victim_corp_name en kills (para awox / display)
        vrecs = CharacterKillRecord.objects.filter(
            victim_corp_id__in=ids_with_names, is_loss=False,
        ).only("id", "victim_corp_id", "victim_corp_name")
        vbulk = []
        for rec in vrecs:
            if rec.victim_corp_id in name_map and not rec.victim_corp_name:
                rec.victim_corp_name = name_map[rec.victim_corp_id][0]
                vbulk.append(rec)
        if vbulk:
            CharacterKillRecord.objects.bulk_update(vbulk, ["victim_corp_name"])
            logger.info("koru fetch_pvp: %d victim corp names actualizados", len(vbulk))

    # ── Persistir ──
    saved = 0
    for (main_char_id, period), data in agg.items():
        if not data["main_char_name"]:
            continue
        CharacterMonthlyPvp.objects.update_or_create(
            main_character_id=main_char_id,
            period=period,
            defaults={
                "main_character_name": data["main_char_name"],
                "corporation_id":      data["corporation_id"],
                "ships_destroyed":     data["ships_destroyed"],
                "ships_lost":          data["ships_lost"],
                "isk_destroyed":       round(data["isk_destroyed"], 2),
                "isk_lost":            round(data["isk_lost"],      2),
                "final_blows":         data["final_blows"],
                "participations":      data["participations"],
                "solo_kills":          data["solo_kills"],
                "top_damage_kills":    data["top_damage_kills"],
                "damage_dealt":        data["damage_dealt"],
            },
        )
        saved += 1

    logger.info("koru fetch_pvp DONE: %d registros guardados, %d calls ESI", saved, total_esi)
    return saved


def _zkill_get_single_page(url):
    """Fetch una sola página de zkillboard. Devuelve lista o []."""
    try:
        r = http_requests.get(url, headers=ZKILL_HEADERS, timeout=20)
        if r.status_code == 429:
            logger.warning("zkill 429 — esperando 60s")
            time.sleep(60)
            r = http_requests.get(url, headers=ZKILL_HEADERS, timeout=20)
            if r.status_code == 429:
                logger.warning("zkill 429 persistente — abortando")
                return []
        if r.status_code == 404:
            return []
        if r.status_code != 200 or not r.text.strip():
            logger.warning("zkill_get_single_page %s status=%s", url, r.status_code)
            return []
        data = r.json()
        if isinstance(data, dict) and "error" in data:
            logger.warning("zkill error: %s", data["error"])
            return []
        return data if isinstance(data, list) else []
    except Exception as exc:
        logger.warning("zkill_get_single_page %s: %s", url, exc)
        return []


# Alias para compatibilidad con run_koru_aggregations
aggregate_character_monthly_pvp = fetch_pvp_from_zkillboard


# ---------------------------------------------------------------------------
# Tareas coordinadoras
# ---------------------------------------------------------------------------

@shared_task
def run_koru_ore_and_summary(full=False):
    """
    Ejecuta solo precios + ore + summary (sin PvP).
    Diseñada para ejecutarse cada 6 horas para mantener datos frescos.
    """
    logger.info("koru run_koru_ore_and_summary START (full=%s)", full)

    try:
        n_prices = update_ore_prices()
    except Exception as exc:
        logger.error("koru ore_and_summary: update_ore_prices fallo: %s\n%s", exc, traceback.format_exc())
        n_prices = 0

    n_ore     = aggregate_character_monthly_ore(full=full)
    n_summary = aggregate_character_monthly_summary(full=full)

    logger.info(
        "koru run_koru_ore_and_summary DONE — prices=%s, ore=%s, summary=%s",
        n_prices, n_ore, n_summary,
    )
    return n_summary


@shared_task
def run_koru_aggregations(full=False):
    """
    Ejecuta todas las agregaciones en orden correcto:
      1. update_ore_prices   — fetch Fuzzwork
      2. aggregate_ore       — ore por char/mes con los 3 ISK
      3. aggregate_summary   — resumen (ISK desde CharacterMonthlyOre)
      4. fetch_pvp           — PvP desde zKillboard API

    Uso normal (diario): run_koru_aggregations.delay()
    Poblacion inicial:   run_koru_aggregations(full=True)
    """
    logger.info("koru run_koru_aggregations START (full=%s)", full)

    try:
        n_prices = update_ore_prices()
    except Exception as exc:
        logger.error("koru run_koru_aggregations: update_ore_prices fallo: %s\n%s", exc, traceback.format_exc())
        n_prices = 0

    n_ore     = aggregate_character_monthly_ore(full=full)
    n_summary = aggregate_character_monthly_summary(full=full)

    try:
        n_pvp = aggregate_character_monthly_pvp(full=full)
    except Exception as exc:
        logger.warning("koru run_koru_aggregations: PvP skipped: %s", exc)
        n_pvp = 0

    logger.info(
        "koru run_koru_aggregations DONE — prices=%s, ore=%s, summary=%s, pvp=%s",
        n_prices, n_ore, n_summary, n_pvp,
    )


# ===========================================================================
# AUDITOR — Fase 1 (señales sobre datos ya existentes)
# Schedule sugerido en local.py:
#   CELERYBEAT_SCHEDULE['koru-auditor-daily'] = {
#       'task': 'koru_stats.tasks.run_auditor_pipeline',
#       'schedule': crontab(hour=4, minute=15),   # tras koru-daily-pvp (3:30)
#   }
# ===========================================================================

def _auditor_clamp(v, lo=0, hi=100):
    try:
        return max(lo, min(hi, int(round(v))))
    except (TypeError, ValueError):
        return lo


@shared_task
def sync_blue_standings():
    """Cachea blue/own ids leyendo los States del core de AA en AuditorConfig."""
    from .models import AuditorConfig
    cfg, _ = AuditorConfig.objects.get_or_create(tag="default")
    blue_states = list(cfg.blue_state_ids or [])
    own_states  = list(cfg.own_state_ids or [])

    # Autodetección por nombre del State si no están configurados a mano
    if not blue_states or not own_states:
        with connection.cursor() as c:
            c.execute("SELECT id, name FROM authentication_state")
            rows = c.fetchall()
        for sid, name in rows:
            n = (name or "").lower()
            if not cfg.blue_state_ids and ("aliad" in n or "blue" in n):
                if sid not in blue_states:
                    blue_states.append(sid)
            if not cfg.own_state_ids and ("miembro" in n or "member" in n or "academy" in n):
                if sid not in own_states:
                    own_states.append(sid)

    def _alliances(state_ids):
        if not state_ids:
            return []
        ph = ",".join(["%s"] * len(state_ids))
        with connection.cursor() as c:
            c.execute(
                "SELECT DISTINCT ai.alliance_id "
                "FROM authentication_state_member_alliances sma "
                "JOIN eveonline_eveallianceinfo ai ON ai.id = sma.eveallianceinfo_id "
                f"WHERE sma.state_id IN ({ph})", state_ids)
            return [r[0] for r in c.fetchall()]

    def _corps(state_ids):
        if not state_ids:
            return []
        ph = ",".join(["%s"] * len(state_ids))
        with connection.cursor() as c:
            c.execute(
                "SELECT DISTINCT ci.corporation_id "
                "FROM authentication_state_member_corporations smc "
                "JOIN eveonline_evecorporationinfo ci ON ci.id = smc.evecorporationinfo_id "
                f"WHERE smc.state_id IN ({ph})", state_ids)
            return [r[0] for r in c.fetchall()]

    cfg.blue_state_ids    = blue_states
    cfg.own_state_ids     = own_states
    cfg.blue_alliance_ids = _alliances(blue_states)
    cfg.blue_corp_ids     = _corps(blue_states)
    cfg.own_alliance_ids  = _alliances(own_states)
    cfg.own_corp_ids      = _corps(own_states)
    cfg.save()
    logger.info("koru sync_blue_standings: blue=%s (%s ally/%s corp) own=%s",
                blue_states, len(cfg.blue_alliance_ids), len(cfg.blue_corp_ids), own_states)
    return {"blue_states": blue_states, "blue_alliances": cfg.blue_alliance_ids, "own_states": own_states}


CATEGORIA_NAVE = 6        # SDE: Ship
GRUPO_CAPSULA  = 29       # SDE: Capsule (todas las variantes de pod)


def _tipos_nave(type_ids):
    """
    {type_id: es_capsula} SOLO de los que son naves.

    ★ Lo que no esta aqui no es awox: balizas (CONCORD Rogue Analysis Beacon),
    MTUs, warp disruptors moviles, estructuras… Se disparan como parte de una
    actividad normal y antes contaban igual que matar a un compañero.
    """
    ids = [int(x) for x in set(type_ids) if x]
    if not ids:
        return {}
    ph = ",".join(["%s"] * len(ids))
    with connection.cursor() as c:
        c.execute(
            "SELECT it.id, it.group_id FROM eve_sde_itemtype it "
            "JOIN eve_sde_itemgroup g ON g.id = it.group_id "
            "WHERE g.category_id = %s AND it.id IN (" + ph + ")",
            [CATEGORIA_NAVE] + ids)
        return {int(i): int(g) == GRUPO_CAPSULA for i, g in c.fetchall()}


def awox_reales(filas, own_corps=(), own_allis=()):
    """
    Filtra kills contra propios/blues y dice de que clase es cada una.

    `filas`: dicts con main_character_id, ship_type_id, victim_char_id,
    victim_corp_id y victim_alliance_id.
    Devuelve [(fila, "awox"|"blue"|"pod")]:
      · awox — nave de la corp o de la alianza: lo que hay que mirar
      · blue — nave de un blue de fuera: un aviso, no una traicion
      · pod  — capsula de quien sea: en Rekium se hace pod express, no puntua

    Se descarta:
      · lo que no es una nave (ver `_tipos_nave`)
      · la victima que es un personaje del MISMO jugador: podear tu propio alt
        no es traicionar a nadie
    Las filas viejas sin `victim_char_id` no se pueden comprobar contra los
    alts y se quedan; se rellenan al volver a bajar los killmails.
    """
    filas = list(filas)
    if not filas:
        return []
    naves = _tipos_nave(f["ship_type_id"] for f in filas)
    victimas = {int(f["victim_char_id"]) for f in filas if f.get("victim_char_id")}
    main_de = {a: m for a, (m, _) in _resolve_mains(victimas).items()} if victimas else {}
    out = []
    for f in filas:
        tid = int(f["ship_type_id"] or 0)
        if tid not in naves:
            continue
        v = f.get("victim_char_id")
        if v and main_de.get(int(v)) == int(f["main_character_id"]):
            continue
        if naves[tid]:
            tipo = "pod"
        elif (f.get("victim_corp_id") in own_corps) or (f.get("victim_alliance_id") and f.get("victim_alliance_id") in own_allis):
            tipo = "awox"
        else:
            tipo = "blue"
        out.append((f, tipo))
    return out


def awox_score(n_awox, n_blue):
    """Awox 50 por nave (dos = 100); blue de fuera 15; pods nada."""
    return _auditor_clamp(50 * n_awox + 15 * n_blue)


@shared_task
def compute_auditor_scores(periods=None, full=False):
    """Calcula scores de riesgo por main/periodo — 6 dimensiones (Fase 2).

    Por periodo: PvP (feeding + awox), Espías, Ciclo de vida, Financiero (donación externa).
    Solo estado actual (periodo en curso): Fuga, Huecos, y caída de patrimonio (parte de Financiero).
    """
    from collections import defaultdict
    from datetime import datetime, date
    from django.db.models import Sum as _Sum
    from .models import (AuditorConfig, AuditorRiskScore, CharacterMonthlyPvp,
                         CharacterKillRecord, CharacterValueSnapshot, CharacterLifecycleEvent)

    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        logger.warning("koru auditor: sin corps activas")
        return 0
    periods = _all_periods_with_data() if full else (periods or _default_periods(1))
    current_period = datetime.now().strftime("%Y-%m")
    cfg, _ = AuditorConfig.objects.get_or_create(tag="default")
    stale_days = int(cfg.token_stale_dias or 7)
    inact_days = max(1, int(cfg.inactividad_dias or 14))
    don_min = int(cfg.donacion_externa_min or 500_000_000)
    own_corp  = set(cfg.own_corp_ids or []) | set(corp_ids)
    blue_corp = set(cfg.blue_corp_ids or [])
    blue_alli = set(cfg.blue_alliance_ids or [])
    own_alli  = set(cfg.own_alliance_ids or [])
    awox_corps = own_corp | blue_corp
    awox_allis = own_alli | blue_alli
    ph = ",".join(["%s"] * len(corp_ids))

    # --- Salud de visibilidad + login por main (estado ACTUAL) ---
    with connection.cursor() as c:
        c.execute(
            "SELECT main_ec.character_id, MAX(main_ec.character_name), MAX(main_ec.corporation_id), "
            "       MAX(cau.last_known_login), COUNT(DISTINCT ec.id) AS n_chars, "
            "       SUM(CASE WHEN cau.id IS NULL OR cau.active = 0 "
            "                THEN 1 ELSE 0 END) AS n_blind, "
            "       DATEDIFF(NOW(), MAX(cau.last_known_login)) AS dias_login "
            "FROM eveonline_evecharacter ec "
            "JOIN authentication_characterownership co ON co.character_id = ec.id "
            "JOIN authentication_userprofile up ON up.user_id = co.user_id "
            "JOIN eveonline_evecharacter main_ec ON main_ec.id = up.main_character_id "
            "LEFT JOIN corptools_characteraudit cau ON cau.character_id = ec.id "
            f"WHERE ec.corporation_id IN ({ph}) "
            "GROUP BY main_ec.character_id", corp_ids)
        base = {}
        for r in c.fetchall():
            base[r[0]] = {
                "main_name": r[1] or "", "corp_id": r[2] or 0, "last_login": r[3],
                "n_chars": int(r[4] or 0), "n_blind": int(r[5] or 0),
                "dias_login": (int(r[6]) if r[6] is not None else None),
            }
    main_ids = list(base.keys())

    # --- IDs a excluir de "donación externa" (miembros + corps propias/blue) ---
    with connection.cursor() as c:
        c.execute(f"SELECT character_id FROM eveonline_evecharacter WHERE corporation_id IN ({ph})", corp_ids)
        member_ids = set(r[0] for r in c.fetchall())
    excl_ids = list(member_ids | own_corp | blue_corp)

    saved = 0
    for period in periods:
        is_current = (period == current_period)
        y, m = int(period[:4]), int(period[5:7])
        inicio = date(y, m, 1)
        fin = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)

        pvp = {p.main_character_id: p for p in CharacterMonthlyPvp.objects.filter(period=period)}

        # Espías: concentración de losses ante corps de jugadores
        loss_by_main = defaultdict(lambda: defaultdict(lambda: [0, 0.0]))
        corp_names = {}
        for mid, ecorp, ecorp_name, isk in CharacterKillRecord.objects.filter(
                period=period, is_loss=True, main_character_id__in=main_ids
        ).values_list("main_character_id", "enemy_corp_id", "enemy_corp_name", "value_isk"):
            if not ecorp:
                continue
            cell = loss_by_main[mid][ecorp]
            cell[0] += 1
            cell[1] += float(isk or 0)
            if ecorp_name:
                corp_names[ecorp] = ecorp_name

        # Pérdidas de TODA la corp por corp enemiga, para comparar en Espías
        corp_loss_by_enemy = defaultdict(int)
        for cell in loss_by_main.values():
            for ecorp, v in cell.items():
                corp_loss_by_enemy[ecorp] += v[0]
        corp_losses_total = sum(corp_loss_by_enemy.values())

        # Awox: kills contra corp propia / blue, solo naves y sin contar alts propios
        awox_by_main = defaultdict(lambda: [0, 0, 0])  # [awox, blue, pods]
        from .models import AuditorExclusion as _AE
        kills_marcadas = set(_AE.objects.filter(tipo=_AE.TIPO_KILL)
                             .values_list("main_character_id", "objetivo_id"))
        if awox_corps or awox_allis:
            from django.db.models import Q as _Q
            q = _Q()
            if awox_corps:
                q |= _Q(victim_corp_id__in=awox_corps)
            if awox_allis:
                q |= _Q(victim_alliance_id__in=awox_allis)
            sospechosas = CharacterKillRecord.objects.filter(
                q, period=period, is_loss=False, main_character_id__in=main_ids
            ).values("main_character_id", "ship_type_id", "victim_char_id",
                     "victim_corp_id", "victim_alliance_id", "killmail_id")
            idx = {"awox": 0, "blue": 1, "pod": 2}
            for f, tipo in awox_reales(sospechosas, own_corp, own_alli):
                # Un director dijo que esta no es awox (duelo, acuerdo…)
                if (int(f["main_character_id"]), int(f["killmail_id"])) in kills_marcadas:
                    continue
                awox_by_main[f["main_character_id"]][idx[tipo]] += 1

        # Ciclo de vida: eventos del periodo
        ciclo_by_main = defaultdict(list)
        for ev, mid in CharacterLifecycleEvent.objects.filter(
                fecha__date__gte=inicio, fecha__date__lt=fin, main_character_id__in=main_ids
        ).values_list("evento", "main_character_id"):
            ciclo_by_main[mid].append(ev)

        # Financiero: donación externa por main en el periodo
        don_by_main = {}
        if excl_ids:
            ph_excl = ",".join(["%s"] * len(excl_ids))
            with connection.cursor() as c:
                c.execute(
                    "SELECT main_ec.character_id, SUM(ABS(wj.amount)) "
                    "FROM corptools_characterwalletjournalentry wj "
                    "JOIN corptools_characteraudit cau ON cau.id = wj.character_id "
                    "JOIN eveonline_evecharacter ec ON ec.id = cau.character_id "
                    "JOIN authentication_characterownership co ON co.character_id = ec.id "
                    "JOIN authentication_userprofile up ON up.user_id = co.user_id "
                    "JOIN eveonline_evecharacter main_ec ON main_ec.id = up.main_character_id "
                    "WHERE wj.ref_type = 'player_donation' AND wj.amount < 0 "
                    "AND wj.date >= %s AND wj.date < %s "
                    f"AND ec.corporation_id IN ({ph}) "
                    f"AND wj.second_party_id NOT IN ({ph_excl}) "
                    # ★ Sus propios alts, aunque esten fuera de la corp: pasarse
                    # ISK a uno mismo no es sacarlo de la corp.
                    "AND NOT EXISTS (SELECT 1 FROM eveonline_evecharacter ec2 "
                    "  JOIN authentication_characterownership co2 ON co2.character_id = ec2.id "
                    "  WHERE ec2.character_id = wj.second_party_id AND co2.user_id = co.user_id) "
                    # ★ …y los que un director ha marcado como alt sin registrar
                    "AND NOT EXISTS (SELECT 1 FROM koru_stats_auditorexclusion x "
                    "  WHERE x.main_character_id = main_ec.character_id AND x.tipo = 'alt' "
                    "  AND x.objetivo_id = wj.second_party_id) "
                    "GROUP BY main_ec.character_id",
                    [inicio, fin] + corp_ids + excl_ids)
                for mid, tot in c.fetchall():
                    don_by_main[mid] = float(tot or 0)

        # Caída de patrimonio (solo periodo en curso): dos últimos snapshots
        caida_by_main = {}
        if is_current:
            snap_dates = list(CharacterValueSnapshot.objects.values_list(
                "snapshot_date", flat=True).distinct().order_by("-snapshot_date")[:2])
            if len(snap_dates) == 2:
                d_new, d_old = snap_dates[0], snap_dates[1]
                new_v = {r["main_character_id"]: r["v"] for r in CharacterValueSnapshot.objects
                         .filter(snapshot_date=d_new).values("main_character_id").annotate(v=_Sum("asset_value"))}
                old_v = {r["main_character_id"]: r["v"] for r in CharacterValueSnapshot.objects
                         .filter(snapshot_date=d_old).values("main_character_id").annotate(v=_Sum("asset_value"))}
                for mid, ov in old_v.items():
                    ov = float(ov or 0)
                    nv = float(new_v.get(mid, 0) or 0)
                    if ov > 1_000_000_000 and nv < ov:
                        caida_by_main[mid] = (ov - nv) / ov

        for mid, info in base.items():
            det = {}
            # FUGA (estado actual)
            if is_current:
                dias = info["dias_login"]
                if dias is None:
                    score_fuga = 50
                    det["dias_sin_login"] = None
                else:
                    score_fuga = _auditor_clamp(dias / inact_days * 50)
                    det["dias_sin_login"] = dias
            else:
                score_fuga = 0
            # HUECOS (estado actual)
            n_chars = info["n_chars"] or 1
            if is_current:
                score_huecos = _auditor_clamp(100 * info["n_blind"] / n_chars)
                det["chars_ciegos"] = info["n_blind"]
                det["n_chars"] = info["n_chars"]
            else:
                score_huecos = 0
            # ESPÍAS
            # ★ Perder mucho contra la misma corp solo es raro si el RESTO de la
            # corp no pierde contra ella. Si media Rekium cae ante el enemigo
            # habitual de la zona, que tú también caigas no dice nada. Se
            # compara la cuota del piloto con la de la corp y solo puntúa el
            # exceso.
            enemy = loss_by_main.get(mid, {})
            total_losses = sum(v[0] for v in enemy.values())
            if total_losses >= 3:
                herf = sum((v[0] / total_losses) ** 2 for v in enemy.values())
                top = max(enemy.items(), key=lambda kv: kv[1][0])
                cuota_piloto = top[1][0] / total_losses
                # La corp SIN este piloto: si no, un piloto que pierde mucho
                # se fabrica su propia «normalidad».
                resto_top = corp_loss_by_enemy.get(top[0], 0) - top[1][0]
                resto_total = corp_losses_total - total_losses
                cuota_corp = (resto_top / resto_total) if resto_total > 0 else 0.0
                factor = max(0.0, 1.0 - (cuota_corp / cuota_piloto)) if cuota_piloto else 0.0
                score_espias = _auditor_clamp(herf * 100 * factor)
                det["losses"] = total_losses
                det["cuota_corp_top"] = round(cuota_corp * 100, 1)
                det["concentracion"] = round(herf, 2)
                det["top_enemy_corp_id"] = top[0]
                det["top_enemy_corp_name"] = corp_names.get(top[0], "")
                det["top_enemy_losses"] = top[1][0]
            else:
                score_espias = 0
                det["losses"] = total_losses
            # PvP (feeding sostenido + AWOX)
            awox_n, awox_b, awox_p = awox_by_main.get(mid, (0, 0, 0))
            p = pvp.get(mid)
            score_feed = 0
            if p:
                eff = p.isk_efficiency
                act = float(p.isk_destroyed) + float(p.isk_lost)
                if p.ships_lost >= 3 and act >= 100_000_000:
                    score_feed = _auditor_clamp((50 - eff) * 2)
                det["isk_efficiency"] = round(eff, 1)
                det["ships_lost"] = p.ships_lost
            if awox_n or awox_b or awox_p:
                det["awox_kills"] = awox_n
                det["blue_kills"] = awox_b
                det["awox_pods"] = awox_p
                score_pvp = max(score_feed, awox_score(awox_n, awox_b))
            else:
                score_pvp = score_feed
            # CICLO DE VIDA
            evs = ciclo_by_main.get(mid, [])
            if evs:
                sc = 0
                if "borrado_auth" in evs:
                    sc = max(sc, 80)
                if "salio_corp" in evs:
                    sc = max(sc, 70)
                rot = sum(1 for e in evs if e in ("entro_corp", "salio_corp", "cambio_corp"))
                if rot >= 2:
                    sc = max(sc, 60)
                if "cambio_main" in evs:
                    sc = max(sc, 40)
                score_ciclo = _auditor_clamp(sc)
                det["eventos_ciclo"] = evs
            else:
                score_ciclo = 0
            # FINANCIERO (donación externa + caída de patrimonio)
            don = don_by_main.get(mid, 0)
            score_fin = 0
            if don >= don_min:
                score_fin = _auditor_clamp(50 + 50 * min(1.0, (don / don_min - 1) / 4))
                det["donacion_externa"] = round(don)
            caida = caida_by_main.get(mid, 0)
            if caida:
                det["caida_patrimonio_pct"] = round(caida * 100, 1)
                score_fin = max(score_fin, _auditor_clamp(caida * 120))
            score_financiero = score_fin

            # Total renormalizado sobre dimensiones activas del periodo
            w = dict(pvp=float(cfg.w_pvp), ciclo=float(cfg.w_ciclo), espias=float(cfg.w_espias),
                     fuga=float(cfg.w_fuga), huecos=float(cfg.w_huecos), financiero=float(cfg.w_financiero))
            sc_d = dict(pvp=score_pvp, ciclo=score_ciclo, espias=score_espias,
                        fuga=score_fuga, huecos=score_huecos, financiero=score_financiero)
            if is_current:
                # ★ Fuga se calcula y se enseña, pero NO suma (0.53): la
                # inactividad es una baja que se decide en Salud de Corp, y
                # sumandola llenaba el semaforo de amarillos que no decian nada.
                active = ["pvp", "ciclo", "espias", "huecos", "financiero"]
            else:
                active = ["pvp", "ciclo", "espias", "financiero"]
            sw = sum(w[d] for d in active) or 1
            risk = _auditor_clamp(sum(w[d] * sc_d[d] for d in active) / sw)
            if risk >= cfg.umbral_rojo:
                nivel = "rojo"
            elif risk >= cfg.umbral_naranja:
                nivel = "naranja"
            elif risk >= cfg.umbral_amarillo:
                nivel = "amarillo"
            else:
                nivel = "verde"
            det["_dims_activas"] = active
            det["_periodo_actual"] = is_current
            AuditorRiskScore.objects.update_or_create(
                main_character_id=mid, period=period,
                defaults=dict(
                    main_character_name=info["main_name"], corporation_id=info["corp_id"],
                    score_pvp=score_pvp, score_ciclo=score_ciclo, score_espias=score_espias,
                    score_fuga=score_fuga, score_huecos=score_huecos, score_financiero=score_financiero,
                    risk_total=risk, nivel=nivel, detalle=det,
                ),
            )
            saved += 1
    logger.info("koru compute_auditor_scores: %s scores (periodos=%s)", saved, periods)
    return saved


@shared_task
def recalcular_auditor(periods=None):
    """Recalcula notas y alertas tras marcar o desmarcar un falso positivo."""
    periods = periods or _default_periods(6)
    compute_auditor_scores(periods=periods)
    emit_auditor_alerts()
    return len(periods)


@shared_task
def emit_auditor_alerts(periods=None):
    """Genera AuditorAlert en BD para dimensiones >= umbral_naranja. Discord = Fase 4."""
    from .models import AuditorConfig, AuditorRiskScore, AuditorAlert
    cfg, _ = AuditorConfig.objects.get_or_create(tag="default")
    periods = periods or _default_periods(1)
    created = 0
    dims = [
        ("score_huecos",  "huecos",  "cobertura",            "Cobertura/tokens del piloto en riesgo"),
        # ⚠ «inactividad» YA NO GENERA ALERTA (24/10/2026). Eran 16 de las 42
        # alertas críticas vivas, y no son un problema de seguridad: son bajas
        # pendientes de decidir. Una alerta del Auditor dice «investiga»; esto
        # decía «echa a alguien», y mezcladas le quitaban sitio a un awox.
        # Ahora la lista de inactivos vive en Salud de Corp, donde está quien
        # decide las bajas.
        #
        # ⚠ El `score_fuga` SIGUE sumando al riesgo total. Quitarlo de ahí es
        # otra decisión —cambia el ranking del semáforo entero— y no se toma
        # de paso.
        ("score_espias",  "espias",  "concentracion_enemigo","Pérdidas concentradas ante una corp"),
        ("score_pvp",     "pvp",     "pvp_anomalo",          "Comportamiento PvP anómalo (incl. awox)"),
        ("score_ciclo",     "ciclo",      "ciclo_vida",  "Evento de ciclo de vida (salida/borrado/rotación)"),
        ("score_financiero","financiero", "financiero",  "Movimiento financiero anómalo (donación/liquidación)"),
    ]
    # ★ UNA ALERTA POR SITUACION, NO UNA POR MES. Antes la clave llevaba el
    # periodo dentro, asi que un piloto inactivo desde junio generaba una
    # alerta cada mes — 369 filas para 224 situaciones, medido el 24/10/2026.
    # Ahora la misma situacion se actualiza: se apunta el ultimo periodo en que
    # disparo y cuantas veces lleva.
    visto_ahora = set()
    for s in AuditorRiskScore.objects.filter(period__in=periods):
        for field, fam, code, titulo in dims:
            val = getattr(s, field)
            if val < cfg.umbral_naranja:
                continue

            visto_ahora.add((s.main_character_id, code))
            sev = "critico" if val >= cfg.umbral_rojo else "warn"
            fila = AuditorAlert.objects.filter(
                main_character_id=s.main_character_id, codigo=code).first()

            if fila is None:
                AuditorAlert.objects.create(
                    main_character_id=s.main_character_id, codigo=code,
                    main_character_name=s.main_character_name, familia=fam,
                    period=s.period, visto_en=s.period, veces=1,
                    severidad=sev, titulo=titulo,
                    detalle={"score": val, "risk_total": s.risk_total})
                created += 1
                continue

            # Ya existía. Si el periodo es nuevo, cuenta una vez más.
            if fila.visto_en != s.period:
                fila.veces = (fila.veces or 1) + 1
            fila.visto_en = s.period
            fila.severidad = sev
            fila.detalle = {"score": val, "risk_total": s.risk_total}
            fila.main_character_name = s.main_character_name

            # ⚠ Una alerta que alguien marcó como RESUELTA y vuelve a disparar
            # se reabre: el motivo ha vuelto. Pero «descartada» la puso una
            # persona diciendo «esto no es un problema», y eso no lo deshace el
            # sistema solo — si no, discutiría con el auditor cada mes.
            if fila.estado == "resuelta":
                fila.estado = "abierta"
                fila.resuelta_en = ""
            fila.save()

    # ★ Y AHORA LO QUE PERMITE VACIAR LA LISTA: lo que ya no dispara, se cierra.
    # Sin esto, la alerta de un piloto que volvió a conectarse se quedaba
    # abierta para siempre y la lista solo podía crecer.
    # ⚠⚠ SOLO SE CIERRA SI SE ESTA PROCESANDO EL PERIODO MAS NUEVO QUE HAY.
    # Si alguien recalcula junio a mano, `visto_ahora` solo tendria lo que
    # disparaba en junio y esto cerraria de golpe todo lo de los meses
    # posteriores. Un recálculo antiguo no puede tener el efecto de vaciar la
    # lista de hoy.
    ultimo = max(periods) if periods else ""
    mas_nuevo = (AuditorRiskScore.objects.order_by("-period")
                 .values_list("period", flat=True).first() or "")
    cerradas = 0
    if ultimo and ultimo == mas_nuevo:
        for fila in AuditorAlert.objects.filter(estado="abierta"):
            if (fila.main_character_id, fila.codigo) in visto_ahora:
                continue
            # Solo se cierra lo que ya se habia visto ANTES de este periodo: una
            # alerta de un piloto que este mes no se ha evaluado (se fue de la
            # corp, por ejemplo) no es lo mismo que una resuelta... pero
            # tampoco tiene sentido dejarla abierta eternamente, asi que se
            # cierra igual y el periodo queda anotado para poder mirarlo.
            fila.estado = "resuelta"
            fila.resuelta_en = ultimo
            fila.save(update_fields=["estado", "resuelta_en"])
            cerradas += 1

    elif ultimo:
        logger.info("koru emit_auditor_alerts: %s no es el periodo mas nuevo (%s); "
                    "no se cierra nada", ultimo, mas_nuevo)

    logger.info("koru emit_auditor_alerts: %s nuevas, %s resueltas (calibracion=%s)",
                created, cerradas, cfg.modo_calibracion)
    return created


@shared_task
def run_auditor_pipeline(full=False):
    """Pipeline del Auditor: precios -> standings -> snapshots -> ciclo -> scores -> alertas."""
    logger.info("koru run_auditor_pipeline START (full=%s)", full)

    def _safe(fn, *a, **k):
        try:
            return fn(*a, **k)
        except Exception as exc:
            logger.error("koru auditor %s: %s\n%s", fn.__name__, exc, traceback.format_exc())
            return None

    _safe(update_market_prices)
    _safe(sync_blue_standings)
    _safe(snapshot_character_values)
    _safe(snapshot_ownership)
    _safe(detect_lifecycle_events)
    n_scores = compute_auditor_scores(full=full)
    n_alerts = _safe(emit_auditor_alerts) or 0
    _safe(snapshot_corp_health, full=full)
    _safe(build_cohort_retention)
    _safe(build_recruitment_links)
    _safe(build_social_graph)
    logger.info("koru run_auditor_pipeline DONE — scores=%s alerts=%s", n_scores, n_alerts)
    return {"scores": n_scores, "alerts": n_alerts}


# ===========================================================================
# AUDITOR Fase 2 — precios propios, snapshots y ciclo de vida
# ===========================================================================

@shared_task
def update_market_prices():
    """Puebla KoruMarketPrice desde CCP ESI /markets/prices/ (todos los type_id en una llamada).
    Sustituto self-contained de eveuniverse_evemarketprice."""
    from .models import KoruMarketPrice
    url = f"{ESI_BASE}/markets/prices/"
    try:
        resp = http_requests.get(url, headers=ESI_HEADERS, timeout=60)
        resp.raise_for_status()
        data = resp.json()
    except Exception as exc:
        logger.error("koru update_market_prices: %s", exc)
        return 0
    n = 0
    for row in data:
        tid = row.get("type_id")
        if not tid:
            continue
        KoruMarketPrice.objects.update_or_create(
            type_id=tid,
            defaults=dict(
                average_price=row.get("average_price") or 0,
                adjusted_price=row.get("adjusted_price") or 0,
            ),
        )
        n += 1
    logger.info("koru update_market_prices: %s precios", n)
    return n


@shared_task
def snapshot_character_values():
    """
    Foto diaria de patrimonio (assets * precio) + balance liquido por personaje.

    ★ LAS COPIAS DE PLANO VALEN 0. Un BPC comparte typeID con su BPO, asi que
    preguntar el precio por typeID le pone el precio del ORIGINAL. Un plano de
    investigacion que en el mercado no vale nada contaba aqui como si fuera el
    BPO: esto mismo inflo 610 B el patrimonio en koru-desktop, y la rama de
    regalos ya lo trataba bien mientras esta foto seguia mintiendo.

    Los BPO si se valoran: su `average_price` es el precio del original, que es
    justo lo que son.
    """
    from datetime import date
    from .models import CharacterValueSnapshot
    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        return 0
    ph = ",".join(["%s"] * len(corp_ids))
    today = date.today()
    with connection.cursor() as c:
        c.execute(
            "SELECT ec.character_id AS char_eve, "
            "       MAX(main_ec.character_id) AS main_eve, "
            "       MAX(cau.balance) AS balance, "
            "       COALESCE(SUM(ca.quantity * CASE WHEN ca.blueprint_copy = 1 "
            "               THEN 0 ELSE COALESCE(kp.average_price, 0) END), 0) AS asset_value, "
            "       COUNT(ca.id) AS item_count "
            "FROM eveonline_evecharacter ec "
            "JOIN authentication_characterownership co ON co.character_id = ec.id "
            "JOIN authentication_userprofile up ON up.user_id = co.user_id "
            "JOIN eveonline_evecharacter main_ec ON main_ec.id = up.main_character_id "
            "LEFT JOIN corptools_characteraudit cau ON cau.character_id = ec.id "
            "LEFT JOIN corptools_characterasset ca ON ca.character_id = cau.id "
            "LEFT JOIN koru_stats_korumarketprice kp ON kp.type_id = ca.type_id "
            f"WHERE ec.corporation_id IN ({ph}) "
            "GROUP BY ec.character_id", corp_ids)
        rows = c.fetchall()
    n = 0
    for char_eve, main_eve, balance, asset_value, item_count in rows:
        CharacterValueSnapshot.objects.update_or_create(
            character_id=char_eve, snapshot_date=today,
            defaults=dict(
                main_character_id=main_eve or 0,
                asset_value=asset_value or 0,
                wallet_balance=balance or 0,
                item_count=item_count or 0,
            ),
        )
        n += 1
    logger.info("koru snapshot_character_values: %s personajes", n)
    return n


@shared_task
def snapshot_ownership():
    """Foto diaria del ownership de TODOS los personajes registrados (para detectar borrados/cambios)."""
    from datetime import date
    from .models import CharacterOwnershipSnapshot
    today = date.today()
    CharacterOwnershipSnapshot.objects.filter(snapshot_date=today).delete()
    objs = []
    with connection.cursor() as c:
        c.execute(
            "SELECT ec.character_id, ec.character_name, "
            "       COALESCE(main_ec.character_id, 0), COALESCE(ec.corporation_id, 0) "
            "FROM authentication_characterownership co "
            "JOIN eveonline_evecharacter ec ON ec.id = co.character_id "
            "JOIN authentication_userprofile up ON up.user_id = co.user_id "
            "LEFT JOIN eveonline_evecharacter main_ec ON main_ec.id = up.main_character_id")
        for cid, cname, mid, corp in c.fetchall():
            objs.append(CharacterOwnershipSnapshot(
                snapshot_date=today, character_id=cid, character_name=cname or "",
                main_character_id=mid or 0, corporation_id=corp or 0))
    CharacterOwnershipSnapshot.objects.bulk_create(objs, batch_size=500)
    logger.info("koru snapshot_ownership: %s registros", len(objs))
    return len(objs)


@shared_task
def detect_lifecycle_events():
    """Compara el ownership de hoy con el snapshot previo y registra eventos de ciclo de vida."""
    from datetime import date
    from django.utils import timezone
    from .models import CharacterOwnershipSnapshot, CharacterLifecycleEvent
    today = date.today()
    prev_dates = list(
        CharacterOwnershipSnapshot.objects.filter(snapshot_date__lt=today)
        .values_list("snapshot_date", flat=True).distinct().order_by("-snapshot_date"))
    if not prev_dates:
        logger.info("koru detect_lifecycle_events: sin snapshot previo (primera ejecución)")
        return 0
    prev = prev_dates[0]
    cur = {r.character_id: r for r in CharacterOwnershipSnapshot.objects.filter(snapshot_date=today)}
    old = {r.character_id: r for r in CharacterOwnershipSnapshot.objects.filter(snapshot_date=prev)}
    corp_ids = set(_get_active_corp_ids())
    now = timezone.now()
    created = 0

    def add(cid, cname, mid, evento, ant, nuevo, notas=""):
        nonlocal created
        CharacterLifecycleEvent.objects.create(
            character_id=cid, character_name=cname or "", main_character_id=mid or 0,
            evento=evento, fecha=now, estado_anterior=str(ant), estado_nuevo=str(nuevo), notas=notas)
        created += 1

    # Borrados (estaba en el snapshot previo, ya no está)
    for cid, o in old.items():
        if cid not in cur:
            add(cid, o.character_name, o.main_character_id, "borrado_auth",
                "registrado", "ausente", "El personaje ya no está vinculado en Auth")
    # Cambios de corp / main
    for cid, n in cur.items():
        o = old.get(cid)
        if not o:
            continue
        if o.corporation_id != n.corporation_id:
            entro = n.corporation_id in corp_ids and o.corporation_id not in corp_ids
            salio = o.corporation_id in corp_ids and n.corporation_id not in corp_ids
            ev = "entro_corp" if entro else ("salio_corp" if salio else "cambio_corp")
            add(cid, n.character_name, n.main_character_id, ev, o.corporation_id, n.corporation_id)
        if o.main_character_id != n.main_character_id and n.main_character_id:
            add(cid, n.character_name, n.main_character_id, "cambio_main",
                o.main_character_id, n.main_character_id)
    logger.info("koru detect_lifecycle_events: %s eventos (prev=%s)", created, prev)
    return created


# ===========================================================================
# TICKETS — sync read-only desde Baserow (koru_tickets T1)
# Schedule sugerido: crontab(minute='*/15')  -> koru_stats.tasks.sync_tickets
# ===========================================================================

@shared_task
def sync_tickets():
    """Sincroniza los tickets de Baserow (espejo read-only) a la tabla Ticket."""
    import re
    from datetime import date
    from .models import TicketsConfig, Ticket

    cfg = TicketsConfig.objects.filter(tag="default").first()
    if not cfg or not cfg.enabled or not cfg.baserow_token:
        logger.warning("koru sync_tickets: sin config/token o deshabilitado")
        return 0
    base = cfg.baserow_base_url.rstrip("/")
    headers = {"Authorization": f"Token {cfg.baserow_token}"}
    tablas = [
        (502, "reclutamiento"), (503, "directores"), (1702, "asuntos"),
        (510, "it"), (508, "soporte"),
    ]

    def _sel(v):
        return v.get("value", "") if isinstance(v, dict) else ""

    def _multisel(v):
        if isinstance(v, list):
            return ", ".join(x.get("value", "") for x in v if isinstance(x, dict))
        return ""

    def _link1(v):
        if isinstance(v, list) and v and isinstance(v[0], dict):
            return v[0].get("value", "") or ""
        return ""

    def _pdate(v):
        if not v:
            return None
        try:
            return date.fromisoformat(str(v)[:10])
        except (ValueError, TypeError):
            return None

    def _clean_extra(row):
        out = {}
        for k, val in row.items():
            # campos de archivo: guardar solo nombre+url (slim) para enlazar la transcripción
            if isinstance(val, list) and val and isinstance(val[0], dict) and "mime_type" in val[0]:
                out[k] = [{"name": x.get("visible_name", ""), "url": x.get("url", "")} for x in val]
            else:
                out[k] = val
        return out

    # Antes de esto no habia tickets en Baserow, asi que cualquier «Fecha»
    # anterior es un error de tecleo, no un ticket antiguo.
    FECHA_MINIMA_TICKET = date(2022, 1, 1)

    def _fechas_checks(row):
        """
        (primera, ultima) de las marcas de tiempo de una auditoria.

        Son texto libre del estilo «Superion Maximus · 21/10/2026, 0:48:07», asi
        que la fecha se saca con una expresion regular. El primer check marca
        cuando el auditor se puso.

        ★ El final NO es el ultimo check: el asunto trae «Aprobado por … ·
        21/10/2026, 0:54:14», seis minutos despues del ultimo. Parando en el
        check se perdia el tramo final y la auditoria salia mas corta de lo que
        fue. La aprobacion solo puede ALARGAR el intervalo, nunca adelantar el
        principio, porque se aprueba al terminar.
        """
        def _ds(texto):
            fuera = []
            for m in re.finditer(r"(\d{1,2})/(\d{1,2})/(\d{4})", str(texto or "")):
                try:
                    fuera.append(date(int(m.group(3)), int(m.group(2)), int(m.group(1))))
                except ValueError:
                    continue
            return fuera

        checks = []
        for k, val in row.items():
            if k.startswith("Check ") and isinstance(val, str):
                checks.extend(_ds(val))
        if not checks:
            return (None, None)
        finales = checks + _ds(row.get("Asunto"))
        return (min(checks), max(finales))

    def _fecha_apertura(tipo, row):
        """
        ⚠ La tabla de AUDITORIAS no tiene campo «Fecha». Sin fecha de apertura
        no hay intervalo que medir, asi que las 73 auditorias se caian enteras
        de los tiempos y ni siquiera salian en el volumen por mes.
        Se usa el PRIMER «Check …»: no es cuando nacio el ticket, es cuando el
        auditor se puso con el, que para medir cuanto dura una auditoria es
        justo lo que interesa.
        """
        f = _pdate(row.get("Fecha"))
        # ⚠ Hay quien escribio su fecha de NACIMIENTO en la columna «Fecha»
        # de la tabla 502: 1976, 1987, 1994… Son 9 filas de 573, pero cada una
        # mete cuarenta anyos en la media de antiguedad, y entre todas inflaban
        # el promedio del embudo unos cinco meses. Un dato imposible es mejor
        # nulo que falso: se descarta y se cae a la ultima modificacion.
        if f and f < FECHA_MINIMA_TICKET:
            f = None
        if f:
            return f
        if tipo == "asuntos":
            primera, _ = _fechas_checks(row)
            if primera:
                return primera
        return _pdate(row.get("Última modificación"))

    def _fecha_cierre(tipo, row):
        """La fecha en que el ticket se dio por terminado, venga como venga."""
        if tipo == "reclutamiento":
            return _pdate(row.get("Fecha cierre"))
        if tipo == "directores":
            return _pdate(row.get("Fecha resolución"))
        if tipo == "asuntos":
            _, ultima = _fechas_checks(row)
            return ultima or _pdate(row.get("Última modificación"))
        return None

    all_rows = []  # (tid, tipo, row_id, parsed_dict, main_name, claim_name)
    for tid, tipo in tablas:
        page = 1
        while True:
            try:
                r = http_requests.get(
                    f"{base}/api/database/rows/table/{tid}/",
                    params={"user_field_names": "true", "size": 200, "page": page},
                    headers=headers, timeout=30)
                r.raise_for_status()
                data = r.json()
            except Exception as exc:
                logger.error("koru sync_tickets tabla %s pag %s: %s", tid, page, exc)
                break
            for row in data.get("results", []):
                main_name = _link1(row.get("Main"))
                parsed = dict(
                    numero=str(row.get("Nº") or row.get("Número") or ""),
                    discord_ticket=str(row.get("Nº Ticket Discord") or ""),
                    fecha=_fecha_apertura(tipo, row),
                    estado=_sel(row.get("Estado")),
                    tipo_detalle=(_multisel(row.get("Tipo")) or _sel(row.get("Tipo")))[:100],
                    asunto=str(row.get("Asunto") or "")[:5000],
                    main_character_name=main_name[:100],
                    claim_name=_link1(row.get("Claim"))[:100],
                    alerta_peligro=bool(row.get("Alerta/Peligro")),
                    visible_piloto=bool(row.get("Visible para piloto")),
                    fecha_cierre=_fecha_cierre(tipo, row),
                    extra=_clean_extra(row),
                )
                all_rows.append((tid, tipo, row.get("id"), parsed, main_name,
                                 parsed["claim_name"]))
            if not data.get("next"):
                break
            page += 1

    # Resolver main_character_name -> character_id de EVE (para cruzar con el Auditor)
    #
    # ⚠ Aqui habia un fallo que dejaba tickets huerfanos por UNA LETRA. La
    # consulta SQL si casa sin mayusculas —la colacion de MariaDB es
    # case-insensitive— pero el diccionario de Python NO: se indexaba con la
    # grafia de la base («kimuxl muxia») y se preguntaba con la de Baserow
    # («Kimuxl muxia»). El nombre existia, la consulta lo traia, y se perdia al
    # guardarlo. Se indexa normalizado por los dos lados.
    #
    # ★ Y hay campos con dos nombres dentro: «Kilyadent / Kilya_JDC». Se prueba
    # el campo entero primero y luego cada trozo, de izquierda a derecha.
    def _clave(s):
        return " ".join(str(s or "").split()).casefold()

    def _variantes(nombre):
        bruto = str(nombre or "").strip()
        fuera = [bruto] if bruto else []
        if "/" in bruto:
            fuera += [p.strip() for p in bruto.split("/") if p.strip()]
        return fuera

    # ★ Se resuelven de una tacada los nombres del Main Y los del Claim: quien
    # coge un ticket es gente de la corp, asi que sale del mismo indice y no
    # cuesta una segunda consulta.
    nombres = sorted({v
                      for *_rest, mn, cn in all_rows
                      for bruto in (mn, cn) if bruto
                      for v in _variantes(bruto)})
    name_to_id = {}
    if nombres:
        ph = ",".join(["%s"] * len(nombres))
        with connection.cursor() as c:
            c.execute(
                f"SELECT character_name, character_id FROM eveonline_evecharacter "
                f"WHERE character_name IN ({ph})", nombres)
            for nm, cid in c.fetchall():
                name_to_id[_clave(nm)] = (cid, nm)

    def _resolver(nombre):
        for v in _variantes(nombre):
            hit = name_to_id.get(_clave(v))
            if hit:
                return hit
        return None

    total = 0
    sin_casar = 0
    for tid, tipo, rid, parsed, main_name, claim_name in all_rows:
        if rid is None:
            continue
        hit = _resolver(main_name)
        parsed["main_character_id"] = hit[0] if hit else 0

        # El claim se guarda al MAIN de quien lo cogio, no al personaje suelto:
        # asi la carga de trabajo junta los alts de la misma persona.
        claim_hit = _resolver(claim_name)
        parsed["claim_main_id"] = claim_hit[0] if claim_hit else 0
        if hit:
            # Se guarda la grafia CANONICA de EVE, no la que tecleo quien abrio
            # el ticket: asi la pantalla enseña siempre el mismo nombre.
            parsed["main_character_name"] = hit[1][:100]
        elif main_name:
            sin_casar += 1
        Ticket.objects.update_or_create(
            baserow_table_id=tid, baserow_row_id=rid,
            defaults=dict(tipo=tipo, **parsed),
        )
        total += 1
    # --- Que estados admite cada tabla -------------------------------------
    # ★ Se leen de Baserow en vez de escribirlos a mano. Un select solo acepta
    # sus propias opciones: una lista escrita aqui se desincronizaria el dia que
    # alguien añada un estado alli, y el fallo saldria al guardar, en la cara
    # del director, sin que nadie entienda por que.
    #
    # ⚠ Si esto falla NO se rompe el sync: los tickets ya estan guardados y los
    # estados son un extra para la pantalla. Se queda lo que hubiera.
    estados = dict(cfg.estados_por_tabla or {})
    for tid, _tipo in tablas:
        try:
            r = http_requests.get(f"{base}/api/database/fields/table/{tid}/",
                                  headers=headers, timeout=20)
            r.raise_for_status()
            campo = next((c for c in r.json()
                          if c.get("name") == "Estado" and c.get("type") == "single_select"), None)
            if campo:
                estados[str(tid)] = [o["value"] for o in campo.get("select_options", []) if o.get("value")]
            else:
                estados.pop(str(tid), None)      # esa tabla no tiene Estado
        except Exception as exc:
            logger.warning("koru sync_tickets: no pude leer los estados de la tabla %s: %s", tid, exc)
    if estados != (cfg.estados_por_tabla or {}):
        cfg.estados_por_tabla = estados
        cfg.save(update_fields=["estados_por_tabla", "updated_at"])
        logger.info("koru sync_tickets: estados actualizados para %s tablas", len(estados))

    logger.info("koru sync_tickets: %s tickets sincronizados, %s con nombre sin casar",
                total, sin_casar)
    return total


# ===========================================================================
# AUDITOR D1 — Salud de corp longitudinal (Directores/CEO)
# ===========================================================================

@shared_task
def snapshot_corp_health(full=False):
    """Agrega una fila CorpHealthSnapshot por periodo (salud de corp para Directores)."""
    from datetime import date, datetime as _dt
    from django.db.models import Count as _Count, Avg as _Avg
    from .models import (CorpHealthSnapshot, AuditorRiskScore,
                         CharacterMonthlyPvp, CharacterMonthlySummary,
                         CharacterLifecycleEvent)
    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        logger.warning("koru snapshot_corp_health: sin corps activas")
        return 0
    cur_period = _dt.now().strftime("%Y-%m")
    if full:
        periods = _all_periods_with_data() or [cur_period]
    else:
        periods = sorted(set(_default_periods(2) + [cur_period]))
    saved = 0
    for period in periods:
        try:
            y, m = int(period[:4]), int(period[5:7])
        except (ValueError, IndexError):
            continue
        inicio = date(y, m, 1)
        fin = date(y + 1, 1, 1) if m == 12 else date(y, m + 1, 1)
        is_current = (period == cur_period)

        # Miembros activos del periodo (union pvp + summary, filtrado por corp)
        mains = set(CharacterMonthlyPvp.objects.filter(
            period=period, corporation_id__in=corp_ids).values_list("main_character_id", flat=True))
        mains |= set(CharacterMonthlySummary.objects.filter(
            period=period, corporation_id__in=corp_ids).values_list("main_character_id", flat=True))
        n_miembros = len(mains)

        # Distribucion de riesgo (AuditorRiskScore del periodo)
        dist = {"verde": 0, "amarillo": 0, "naranja": 0, "rojo": 0}
        for nivel, n in (AuditorRiskScore.objects.filter(period=period, corporation_id__in=corp_ids)
                         .values("nivel").annotate(n=_Count("id")).values_list("nivel", "n")):
            if nivel in dist:
                dist[nivel] = n

        # Altas / bajas del periodo (ciclo de vida; solo desde el despliegue de snapshots)
        ev = CharacterLifecycleEvent.objects.filter(fecha__date__gte=inicio, fecha__date__lt=fin)
        altas = ev.filter(evento="entro_corp").values("main_character_id").distinct().count()
        bajas = (ev.filter(evento__in=["salio_corp", "borrado_auth"])
                 .values("main_character_id").distinct().count())
        lifecycle_disp = ev.exists()
        neto = altas - bajas
        churn = round(100.0 * bajas / n_miembros, 2) if n_miembros else 0.0

        # Participacion media (flotas)
        part = (CharacterMonthlyPvp.objects.filter(period=period, corporation_id__in=corp_ids)
                .aggregate(a=_Avg("participations"))["a"]) or 0
        participacion_media = round(float(part), 2)

        # Cobertura de tokens (solo periodo actual = estado vigente)
        cobertura = 0.0
        if is_current:
            ph = ",".join(["%s"] * len(corp_ids))
            with connection.cursor() as c:
                c.execute(
                    "SELECT SUM(CASE WHEN cau.id IS NOT NULL AND cau.active=1 THEN 1 ELSE 0 END), COUNT(*) "
                    "FROM eveonline_evecharacter ec "
                    "JOIN authentication_characterownership co ON co.character_id = ec.id "
                    "LEFT JOIN corptools_characteraudit cau ON cau.character_id = ec.id "
                    f"WHERE ec.corporation_id IN ({ph})", corp_ids)
                row = c.fetchone()
            if row and row[1]:
                cobertura = round(100.0 * float(row[0] or 0) / float(row[1]), 2)

        # Indice de salud (simple, refinable en fases posteriores)
        en_riesgo = dist["naranja"] + dist["rojo"]
        riesgo_score = 100.0 * (1 - en_riesgo / n_miembros) if n_miembros else 100.0
        indice = round(0.6 * riesgo_score + 0.4 * cobertura) if is_current else round(riesgo_score)

        det = {"dist": dist, "lifecycle_disponible": lifecycle_disp,
               "riesgo_score": round(riesgo_score, 1), "en_riesgo": en_riesgo}

        CorpHealthSnapshot.objects.update_or_create(
            period=period,
            defaults=dict(
                n_miembros=n_miembros, altas=altas, bajas=bajas, neto=neto, churn_pct=churn,
                antiguedad_media_dias=0,
                n_verde=dist["verde"], n_amarillo=dist["amarillo"],
                n_naranja=dist["naranja"], n_rojo=dist["rojo"],
                cobertura_pct=cobertura, participacion_media=participacion_media,
                incidentes=0, indice_salud=indice, detalle=det,
            ),
        )
        saved += 1
    logger.info("koru snapshot_corp_health: %s periodos (full=%s)", saved, full)
    return saved


@shared_task
def build_cohort_retention():
    """Retencion por cohorte de entrada, derivada de los eventos de ciclo de vida."""
    from datetime import date
    from .models import CharacterLifecycleEvent, CohortRetention
    OFFSETS = [0, 1, 3, 6, 12]
    today = date.today()

    def add_months(d, n):
        mth = d.month - 1 + n
        yy = d.year + mth // 12
        return date(yy, mth % 12 + 1, 1)

    entradas = {}
    for mid, f in (CharacterLifecycleEvent.objects.filter(evento="entro_corp")
                   .values_list("main_character_id", "fecha").order_by("fecha")):
        if mid and mid not in entradas:
            entradas[mid] = f.date()
    salidas = {}
    for mid, f in (CharacterLifecycleEvent.objects.filter(evento__in=["salio_corp", "borrado_auth"])
                   .values_list("main_character_id", "fecha").order_by("fecha")):
        if mid and mid not in salidas:
            salidas[mid] = f.date()

    cohortes = {}
    for mid, fent in entradas.items():
        cohortes.setdefault(f"{fent.year}-{fent.month:02d}", []).append(mid)

    n = 0
    CohortRetention.objects.all().delete()
    for c, mids in cohortes.items():
        y, m = int(c[:4]), int(c[5:7])
        cstart = date(y, m, 1)
        base = len(mids)
        for off in OFFSETS:
            if add_months(cstart, off) > today:
                continue
            target = add_months(cstart, off)
            ret = sum(1 for mid in mids if (salidas.get(mid) is None or salidas[mid] >= target))
            CohortRetention.objects.create(cohorte=c, offset_meses=off, base=base, retenidos=ret)
            n += 1
    logger.info("koru build_cohort_retention: %s filas", n)
    return n


@shared_task
def build_recruitment_links():
    """Construye RecruitmentLink desde el espejo de tickets de reclutamiento (D2).
    Reclutador = claim_name del ticket; recluta = main del ticket. Se queda con el ticket mas antiguo por recluta."""
    from .models import Ticket, RecruitmentLink
    seen = {}
    qs = (Ticket.objects.filter(tipo="reclutamiento")
          .order_by("fecha", "baserow_row_id")
          .values_list("main_character_id", "main_character_name", "claim_name", "fecha", "numero"))
    for mid, mname, claim, fecha, numero in qs:
        if not mid or mid in seen:
            continue
        seen[mid] = RecruitmentLink(
            recluta_main_id=mid, recluta_name=mname or "",
            reclutador_name=(claim or "").strip() or "(sin asignar)",
            fecha=fecha, ticket_numero=numero or "")
    RecruitmentLink.objects.all().delete()
    RecruitmentLink.objects.bulk_create(list(seen.values()), batch_size=500)
    logger.info("koru build_recruitment_links: %s enlaces", len(seen))
    return len(seen)


@shared_task
def build_social_graph(ventana_dias=90, peso_min=2):
    """Construye SocialEdge: pares de mains que coinciden como atacantes en el mismo killmail (D3)."""
    from datetime import date, timedelta
    from .models import SocialEdge, CharacterKillRecord
    ventana = f"{ventana_dias}d"
    cutoff = date.today() - timedelta(days=ventana_dias)

    # Mapa main_id -> nombre (desde los killrecords)
    names = {}
    for mid, nm in (CharacterKillRecord.objects.filter(is_loss=False, kill_date__gte=cutoff)
                    .values_list("main_character_id", "main_character_name").distinct()):
        if mid and mid not in names:
            names[mid] = nm or ""

    with connection.cursor() as c:
        c.execute(
            "SELECT a.main_character_id AS a, b.main_character_id AS b, "
            "       COUNT(*) AS peso, MAX(a.kill_date) AS ult "
            "FROM koru_stats_characterkillrecord a "
            "JOIN koru_stats_characterkillrecord b "
            "  ON a.killmail_id = b.killmail_id AND a.main_character_id < b.main_character_id "
            "WHERE a.is_loss = 0 AND b.is_loss = 0 AND a.kill_date >= %s "
            "GROUP BY a.main_character_id, b.main_character_id "
            "HAVING COUNT(*) >= %s",
            [cutoff, peso_min])
        rows = c.fetchall()

    SocialEdge.objects.filter(ventana=ventana).delete()
    objs = [SocialEdge(
        main_a_id=a, main_b_id=b, main_a_name=names.get(a, ""), main_b_name=names.get(b, ""),
        ventana=ventana, peso=int(peso), ultima_vez=ult) for a, b, peso, ult in rows]
    SocialEdge.objects.bulk_create(objs, batch_size=1000)
    logger.info("koru build_social_graph: %s aristas (ventana=%s)", len(objs), ventana)
    return len(objs)


# ---------------------------------------------------------------------------
# Tax lunar — ingesta de contratos (F1)
#
# NO hace falta scope ESI ni pedir tokens: corptools ya ingiere los contratos de
# corp en `corptools_corporatecontract` y su task esta viva.
#
# TRES TRAMPAS de esa tabla, verificadas contra los datos reales (2026-08-04):
#   1. Cada contrato esta REPETIDO una vez por corp que lo ve. La PK `id` es
#      varchar = str(corporation_id) + str(contract_id). Sus items tambien se
#      duplican, porque `corporatecontractitem.contract_id` apunta al `id`
#      varchar. 263.729 filas para 226.584 contratos unicos. Deduplicar SIEMPRE
#      por `contract_id` o cada piloto parecera haber pagado el doble.
#   2. `issuer_id` vale 0 en TODAS las filas. El emisor sale de `issuer_name_id`.
#   3. `raw_quantity` no es `quantity`: el negativo marca copia/original de BPO.
# ---------------------------------------------------------------------------

MOON_ORE_GROUP_IDS = (1884, 1920, 1921, 1922, 1923)


def _aware(valor):
    """El cursor crudo devuelve datetimes naive aunque USE_TZ=True."""
    if valor is None:
        return None
    return timezone.make_aware(valor) if timezone.is_naive(valor) else valor


def _resolve_mains(char_ids):
    """{character_id: (main_char_id, main_name)}. El emisor suele ser un alt."""
    if not char_ids:
        return {}
    ph = ",".join(["%s"] * len(char_ids))
    sql = (
        "SELECT ec.character_id, main_ec.character_id, main_ec.character_name "
        "FROM eveonline_evecharacter ec "
        "JOIN authentication_characterownership co ON co.character_id = ec.id "
        "JOIN authentication_userprofile        up ON up.user_id      = co.user_id "
        "JOIN eveonline_evecharacter       main_ec ON main_ec.id      = up.main_character_id "
        "WHERE ec.character_id IN (" + ph + ")"
    )
    out = {}
    with connection.cursor() as cursor:
        cursor.execute(sql, list(char_ids))
        for alt_id, main_id, main_name in cursor.fetchall():
            out[int(alt_id)] = (int(main_id), main_name or "")
    return out


def _moon_ore_catalog():
    """
    {type_id: (nombre, group_id, es_comprimido, base_type_id, base_nombre)}

    El mineral lunar comprime 1:1, asi que el comprimido se empareja con su
    crudo por nombre: "Compressed X" -> "X".
    """
    ph = ",".join(str(g) for g in MOON_ORE_GROUP_IDS)
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT it.id, it.name, it.group_id FROM eve_sde_itemtype it "
            "WHERE it.group_id IN (" + ph + ")"
        )
        rows = [(int(i), n or "", int(g)) for i, n, g in cursor.fetchall()]

    por_nombre = {n: (i, g) for i, n, g in rows}
    cat = {}
    for tid, nombre, gid in rows:
        if nombre.startswith("Compressed "):
            base = nombre[len("Compressed "):]
            base_id, _ = por_nombre.get(base, (None, None))
            cat[tid] = (nombre, gid, True, base_id, base)
        else:
            cat[tid] = (nombre, gid, False, tid, nombre)
    return cat


SQL_CONTRATOS_TAX = """
    SELECT c.id, c.contract_id, c.issuer_name_id, c.assignee_id, c.acceptor_name_id,
           c.price, c.reward, c.volume, c.contract_type, c.status,
           c.start_location_id, c.date_issued, c.date_accepted, c.date_completed
    FROM corptools_corporatecontract c
    JOIN (
        SELECT contract_id, MIN(id) AS rid
        FROM corptools_corporatecontract
        WHERE assignee_id IN ({dest})
          AND date_issued >= %s
        GROUP BY contract_id
    ) u ON u.rid = c.id
    ORDER BY c.date_issued DESC
"""


@shared_task
def sync_moon_tax_contracts(dias=120):
    """
    Vuelca los contratos de tax lunar a MoonTaxContract / MoonTaxContractItem.

    Solo DETECTA y marca: no decide si un pago es valido. Eso lo hace el
    director validando el saldo (ver MoonTaxLedger).
    """
    from .models import (MoonTaxRecipient, MoonTaxContract, MoonTaxContractItem)

    destinos = list(MoonTaxRecipient.objects.filter(is_active=True))
    if not destinos:
        logger.warning("koru sync_moon_tax_contracts: sin destinatarios activos, no hago nada")
        return 0

    por_destino = {d.entity_id: d for d in destinos}
    desde = timezone.now() - timedelta(days=int(dias))

    sql = SQL_CONTRATOS_TAX.format(dest=",".join(["%s"] * len(por_destino)))
    with connection.cursor() as cursor:
        cursor.execute(sql, list(por_destino.keys()) + [desde])
        cols = [d[0] for d in cursor.description]
        contratos = [dict(zip(cols, r)) for r in cursor.fetchall()]

    if not contratos:
        logger.info("koru sync_moon_tax_contracts: 0 contratos en los ultimos %s dias", dias)
        return 0

    # items de golpe, por el `id` varchar de la fila deduplicada
    row_ids = [c["id"] for c in contratos]
    ph = ",".join(["%s"] * len(row_ids))
    items_por_contrato = {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT i.contract_id, i.type_name_id, SUM(i.quantity) "
            "FROM corptools_corporatecontractitem i "
            "WHERE i.contract_id IN (" + ph + ") AND i.is_included = 1 "
            "GROUP BY i.contract_id, i.type_name_id",
            row_ids,
        )
        for rid, tid, qty in cursor.fetchall():
            items_por_contrato.setdefault(rid, []).append((int(tid or 0), int(qty or 0)))

    catalogo = _moon_ore_catalog()
    mains = _resolve_mains({int(c["issuer_name_id"] or 0) for c in contratos})

    nombres = {}
    ids_nombre = {int(c["issuer_name_id"] or 0) for c in contratos}
    ids_nombre |= {int(c["acceptor_name_id"] or 0) for c in contratos if c["acceptor_name_id"]}
    if ids_nombre:
        ph2 = ",".join(["%s"] * len(ids_nombre))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT eve_id, name FROM corptools_evename WHERE eve_id IN (" + ph2 + ")",
                list(ids_nombre),
            )
            nombres = {int(i): n or "" for i, n in cursor.fetchall()}

    guardados = 0
    for c in contratos:
        issuer = int(c["issuer_name_id"] or 0)
        main_id, main_name = mains.get(issuer, (None, ""))
        destino = por_destino.get(int(c["assignee_id"] or 0))

        items = items_por_contrato.get(c["id"], [])
        tiene_bruto = items_ajenos = False
        detalle = []
        for tid, qty in items:
            if tid in catalogo:
                nombre, gid, comprimido, base_id, base_nombre = catalogo[tid]
                if not comprimido:
                    tiene_bruto = True          # solo se acepta comprimido
            else:
                nombre, gid, comprimido, base_id, base_nombre = ("", None, False, None, "")
                items_ajenos = True
            detalle.append({
                "type_id": tid, "type_name": nombre, "quantity": qty,
                "group_id": gid, "is_compressed": comprimido,
                "base_type_id": base_id, "base_name": base_nombre,
            })

        # El contrato se identifica por su CONTENIDO, no por el titulo ni el tipo:
        # si no trae mineral lunar no es un pago de tax y no se ingiere. Asi la
        # tabla no se llena con las ventas normales que recibe la corp.
        if not any(d["group_id"] in MOON_ORE_GROUP_IDS for d in detalle):
            continue

        cobra_isk = bool((c["price"] or 0) or (c["reward"] or 0))
        ubicacion_rara = bool(
            destino and destino.expected_location_id
            and int(c["start_location_id"] or 0) != int(destino.expected_location_id)
        )

        avisos = []
        if tiene_bruto:    avisos.append("mineral sin comprimir")
        if ubicacion_rara: avisos.append("entregado fuera de la ubicacion esperada")
        if cobra_isk:      avisos.append("price/reward distinto de cero")
        if items_ajenos:   avisos.append("items que no son mineral lunar")
        if (c["contract_type"] or "") != "item_exchange":
            avisos.append("tipo de contrato %s" % c["contract_type"])
        if main_id is None: avisos.append("emisor sin main resuelto")

        anomalia = bool(avisos)
        obj, _ = MoonTaxContract.objects.update_or_create(
            contract_id=int(c["contract_id"]),
            defaults={
                "issuer_id":      issuer,
                "issuer_name":    nombres.get(issuer, ""),
                "main_char_id":   main_id,
                "main_name":      main_name,
                "assignee_id":    int(c["assignee_id"] or 0),
                "acceptor_id":    int(c["acceptor_name_id"]) or None,
                "acceptor_name":  nombres.get(int(c["acceptor_name_id"] or 0), ""),
                "price":          c["price"] or 0,
                "reward":         c["reward"] or 0,
                "volume":         c["volume"] or 0,
                "contract_type":  c["contract_type"] or "",
                "esi_status":     c["status"] or "",
                "start_location_id":   c["start_location_id"],
                "start_location_name": (destino.expected_location_name if destino else ""),
                "date_issued":    _aware(c["date_issued"]),
                "date_accepted":  _aware(c["date_accepted"]),
                "date_completed": _aware(c["date_completed"]),
                "estado":         (MoonTaxContract.ESTADO_REVISAR if anomalia
                                   else MoonTaxContract.ESTADO_DETECTADO),
                "tiene_bruto":    tiene_bruto,
                "ubicacion_rara": ubicacion_rara,
                "cobra_isk":      cobra_isk,
                "items_ajenos":   items_ajenos,
                "aviso":          "; ".join(avisos)[:250],
            },
        )

        obj.items.all().delete()
        MoonTaxContractItem.objects.bulk_create(
            [MoonTaxContractItem(contract=obj, **d) for d in detalle]
        )
        guardados += 1

    logger.info("koru sync_moon_tax_contracts: %s contratos (%s dias)", guardados, dias)
    return guardados


# ---------------------------------------------------------------------------
# Luna — foto diaria del combustible (R1 de rentabilidad)
#
# El consumo NO se declara a mano: se DERIVA de lo que corptools ya tiene.
#     consumo (bloques/hora) = bloques en el hangar / horas hasta fuel_expires
# Verificado 2026-08-04 contra las tres Athanor de Rekium: 5,01 bl/h las tres,
# calculado por separado. Y se autocorrige: al apagar un servicio, fuel_expires
# se mueve y el consumo baja solo.
# ---------------------------------------------------------------------------

SQL_FUEL_ESTRUCTURAS = """
    SELECT a.location_id                       AS structure_id,
           st.name                             AS structure_name,
           st.corporation_id                   AS corporation_id,
           st.fuel_expires                     AS fuel_expires,
           st.state                            AS state,
           st.id                               AS st_pk,
           a.type_name_id                      AS fuel_type_id,
           it.name                             AS fuel_type_name,
           SUM(a.quantity)                     AS bloques,
           {col_corp}                          AS eve_corp_id
    FROM corptools_corpasset a
    JOIN eve_sde_itemtype   it ON it.id = a.type_name_id
    JOIN corptools_structure st ON st.structure_id = a.location_id
    {join_corp}
    WHERE it.name LIKE %s
      {flag}
      {corps}
    GROUP BY a.location_id, st.name, st.corporation_id, st.fuel_expires,
             st.state, st.id, a.type_name_id, it.name{grp_corp}
"""


def _servicios_online(st_pks):
    """{corptools_structure.id: 'Servicio A, Servicio B'} — solo los online.

    OJO: `corptools_structureservice.structure_id` es int(11), asi que NO es el
    structure_id de EVE (que no cabe): es la PK de corptools_structure.
    """
    if not st_pks:
        return {}
    ph = ",".join(["%s"] * len(st_pks))
    out = {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT structure_id, name, state FROM corptools_structureservice "
            "WHERE structure_id IN (" + ph + ")",
            list(st_pks),
        )
        for pk, nombre, estado in cursor.fetchall():
            if (estado or "").lower() == "online":
                out.setdefault(int(pk), []).append(nombre or "")
    return {k: ", ".join(sorted(v))[:255] for k, v in out.items()}


@shared_task
def snapshot_moon_fuel(solo_corps=True):
    """Guarda la foto de hoy del combustible de las estructuras de la alianza."""
    from decimal import Decimal
    from .models import MoonFuelSnapshot

    corp_ids = _get_active_corp_ids() if solo_corps else []

    # OJO: `corptools_structure.corporation_id` NO es el id de corp de EVE, es la
    # PK de `corptools_corporationaudit`. Y el `corporation_id` de esa tabla
    # tampoco: es la PK de `eveonline_evecorporationinfo`. Hacen falta DOS saltos
    # para llegar al id de EVE (98176563). Mismo patron que
    # `corptools_structureservice.structure_id`, que es la PK de la estructura.
    JOIN_CORP = (
        "JOIN corptools_corporationaudit  ca  ON ca.id  = st.corporation_id "
        "JOIN eveonline_evecorporationinfo eci ON eci.id = ca.corporation_id"
    )

    def _leer(usar_flag):
        """Los parametros van en el MISMO orden en que aparecen en la SQL."""
        params = ["%Fuel Block%"]
        flag_sql = ""
        if usar_flag:
            flag_sql = "AND a.location_flag = %s"
            params.append("StructureFuel")

        corps_sql = ""
        if corp_ids:
            corps_sql = "AND eci.corporation_id IN (" + ",".join(["%s"] * len(corp_ids)) + ")"
            params += list(corp_ids)

        with connection.cursor() as cursor:
            cursor.execute(SQL_FUEL_ESTRUCTURAS.format(
                flag=flag_sql, corps=corps_sql, join_corp=JOIN_CORP,
                col_corp="eci.corporation_id", grp_corp=", eci.corporation_id",
            ), params)
            cols = [d[0] for d in cursor.description]
            return [dict(zip(cols, r)) for r in cursor.fetchall()]

    # El combustible vive en el hangar `StructureFuel`. Si ese flag no devuelve
    # nada (el nombre cambia segun version), se relee sin filtrar y se avisa.
    filas = _leer(True)
    if not filas:
        logger.warning("koru snapshot_moon_fuel: sin filas con location_flag=StructureFuel, releo sin filtro")
        filas = _leer(False)

    if not filas:
        logger.warning("koru snapshot_moon_fuel: no hay combustible en assets de corp")
        return 0

    precios = _fetch_fuzzwork_prices(sorted({int(f["fuel_type_id"]) for f in filas if f["fuel_type_id"]}))
    servicios = _servicios_online({int(f["st_pk"]) for f in filas if f["st_pk"]})

    ahora = timezone.now()
    hoy = ahora.date()
    guardados = 0

    for f in filas:
        bloques = int(f["bloques"] or 0)
        expira  = _aware(f["fuel_expires"])
        horas   = (expira - ahora).total_seconds() / 3600 if expira else 0
        consumo = (bloques / horas) if horas > 0 and bloques else 0

        tid = int(f["fuel_type_id"] or 0)
        precio = float(precios.get(tid, {}).get("sell", 0) or 0)
        if not precio:
            from .models import KoruMarketPrice
            kmp = KoruMarketPrice.objects.filter(type_id=tid).first()
            precio = float(kmp.average_price) if kmp else 0.0

        coste_hora = consumo * precio

        MoonFuelSnapshot.objects.update_or_create(
            structure_id=int(f["structure_id"]),
            fecha=hoy,
            defaults={
                "structure_name":  f["structure_name"] or "",
                "corporation_id":  f.get("eve_corp_id") or None,
                "fuel_type_id":    tid or None,
                "fuel_type_name":  f["fuel_type_name"] or "",
                "bloques":         bloques,
                "fuel_expires":    expira,
                "horas_restantes": Decimal(str(round(max(horas, 0), 2))),
                "consumo_hora":    Decimal(str(round(consumo, 3))),
                "precio_bloque":   Decimal(str(round(precio, 2))),
                "coste_hora":      Decimal(str(round(coste_hora, 2))),
                "coste_dia":       Decimal(str(round(coste_hora * 24, 2))),
                "servicios":       servicios.get(int(f["st_pk"] or 0), ""),
                "state":           f["state"] or "",
            },
        )
        guardados += 1

    logger.info("koru snapshot_moon_fuel: %s estructuras (%s)", guardados, hoy)
    return guardados


# ---------------------------------------------------------------------------
# Tax lunar — F2: comparador y libro de saldos
#
# NO se empareja un contrato con un mes. Se acumula lo que se debe contra lo
# que se ha entregado y las entregas se imputan al periodo mas antiguo primero
# (FIFO). Asi el sistema absorbe solo: pagar dos meses juntos, partir el pago en
# varios contratos, pagar de mas, o pagar en nombre de un alt.
#
# Una fila VALIDADA esta congelada: es un asiento contable y ya no se recalcula
# aunque el contrato desaparezca de la ESI (hay 81.530 en estado `deleted`).
# ---------------------------------------------------------------------------

SQL_DEUDA_POR_MINERAL = """
    SELECT DATE_FORMAT(mo.last_updated, '%%Y-%%m')      AS period,
           main_ec.character_id                         AS main_char_id,
           main_ec.character_name                       AS main_name,
           it.id                                        AS ore_type_id,
           it.name                                      AS ore,
           ig.id                                        AS group_id,
           SUM(mo.quantity)                             AS unidades
    FROM moons_miningobservation mo
    JOIN eve_sde_itemtype              it ON it.id = mo.type_id
    JOIN eve_sde_itemgroup             ig ON ig.id = it.group_id
    JOIN eveonline_evecharacter        ec ON ec.character_id = mo.character_id
    JOIN authentication_characterownership co ON co.character_id = ec.id
    JOIN authentication_userprofile    up ON up.user_id = co.user_id
    JOIN eveonline_evecharacter   main_ec ON main_ec.id = up.main_character_id
    WHERE ig.id IN (1884, 1920, 1921, 1922, 1923)
      AND mo.recorded_corporation_id IN ({corps})
      {periodo}
    GROUP BY period, main_ec.character_id, main_ec.character_name,
             it.id, it.name, ig.id
    ORDER BY period, main_ec.character_name
"""


def _reparto_resto_mayor(exacto):
    """
    Redondea un dict {clave: valor_float} al alza en TOTAL, repartiendo el
    sobrante a las claves con mayor parte fraccionaria (Hare).

    Elegido por RoGiz7 sobre el ceil por mineral, que penalizaba hasta un +3,8%
    a quien mina poco y variado.
    """
    import math

    objetivo = int(math.ceil(sum(exacto.values())))
    asignado = {k: int(math.floor(v)) for k, v in exacto.items()}
    falta = objetivo - sum(asignado.values())
    if falta > 0:
        orden = sorted(exacto.items(), key=lambda x: -(x[1] - math.floor(x[1])))
        for k, _ in orden[:falta]:
            asignado[k] += 1
    return asignado


@shared_task
def rebuild_moon_tax_ledger(period=None):
    """Recalcula MoonTaxLedger. Respeta las filas ya validadas por un director."""
    from decimal import Decimal
    from .models import (MoonTaxConfig, MoonTaxContract, MoonTaxContractItem,
                         MoonTaxLedger)

    cfg = MoonTaxConfig.objects.filter(is_active=True).first()
    if not cfg:
        logger.warning("koru rebuild_moon_tax_ledger: sin MoonTaxConfig activa")
        return 0
    rates = cfg.rates_by_group

    corp_ids = _get_active_corp_ids()
    if not corp_ids:
        logger.warning("koru rebuild_moon_tax_ledger: sin corps activas")
        return 0

    params = list(corp_ids)
    periodo_sql = ""
    if period:
        periodo_sql = "AND DATE_FORMAT(mo.last_updated, '%%Y-%%m') = %s"
        params.append(period)
    else:
        # Sin corte se generaria deuda desde 2023 aplicando las tasas de HOY a
        # minado viejo: 1.706 filas y ~8 M de comprimidos sin sentido.
        desde = (cfg.period_desde or "").strip()
        if desde:
            periodo_sql = "AND DATE_FORMAT(mo.last_updated, '%%Y-%%m') >= %s"
            params.append(desde)

    sql = SQL_DEUDA_POR_MINERAL.format(
        corps=",".join(["%s"] * len(corp_ids)), periodo=periodo_sql)
    with connection.cursor() as cursor:
        cursor.execute(sql, params)
        cols = [d[0] for d in cursor.description]
        filas = [dict(zip(cols, r)) for r in cursor.fetchall()]

    if not filas:
        logger.info("koru rebuild_moon_tax_ledger: sin minado que imputar")
        return 0

    # 1) deuda: se redondea por (main, periodo, tier), no mineral a mineral
    bloques = {}
    for f in filas:
        clave = (int(f["main_char_id"]), f["period"], int(f["group_id"]))
        bloques.setdefault(clave, {})[int(f["ore_type_id"])] = {
            "ore": f["ore"], "unidades": int(f["unidades"] or 0),
            "main_name": f["main_name"] or "",
        }

    deuda = {}   # (main, periodo, ore_type_id) -> dict
    for (main_id, periodo, gid), ores in bloques.items():
        tasa = rates.get(gid, 0)
        if not tasa:
            continue
        # unidades adeudadas == comprimidos: el mineral lunar comprime 1:1
        exacto = {tid: d["unidades"] * tasa for tid, d in ores.items()}
        for tid, comp in _reparto_resto_mayor(exacto).items():
            deuda[(main_id, periodo, tid)] = {
                "main_name": ores[tid]["main_name"],
                "ore":       ores[tid]["ore"],
                "group_id":  gid,
                "unidades":  ores[tid]["unidades"],
                "tasa":      tasa * 100,
                "debe":      comp,
            }

    # 2) entregado: solo contratos FINALIZADOS (un `outstanding` no esta pagado)
    entregado = {}
    qs = (MoonTaxContractItem.objects
          .filter(is_compressed=True,
                  contract__esi_status="finished",
                  contract__estado__in=[MoonTaxContract.ESTADO_DETECTADO,
                                        MoonTaxContract.ESTADO_REVISAR],
                  contract__main_char_id__isnull=False)
          .values("contract__main_char_id", "base_type_id", "quantity"))
    for r in qs:
        clave = (int(r["contract__main_char_id"]), int(r["base_type_id"] or 0))
        entregado[clave] = entregado.get(clave, 0) + int(r["quantity"] or 0)

    # 3) imputar FIFO al periodo mas antiguo
    validadas = {
        (l.main_char_id, l.period, l.base_type_id): l
        for l in MoonTaxLedger.objects.filter(validado=True)
    }
    for (main_id, periodo, tid), val in validadas.items():
        clave = (main_id, tid)
        if clave in entregado:
            entregado[clave] = max(entregado[clave] - val.entregado, 0)

    guardados = 0
    for clave in sorted(deuda.keys(), key=lambda k: (k[0], k[2], k[1])):
        main_id, periodo, tid = clave
        if clave in validadas:
            continue                      # congelada, no se toca
        d = deuda[clave]
        disponible = entregado.get((main_id, tid), 0)
        imputado = min(disponible, d["debe"])
        entregado[(main_id, tid)] = disponible - imputado

        MoonTaxLedger.objects.update_or_create(
            main_char_id=main_id, period=periodo, base_type_id=tid,
            defaults={
                "main_name":        d["main_name"],
                "base_name":        d["ore"],
                "group_id":         d["group_id"],
                "unidades_minadas": d["unidades"],
                "tasa":             Decimal(str(round(d["tasa"], 2))),
                "debe":             d["debe"],
                "entregado":        imputado,
            },
        )
        guardados += 1

    logger.info("koru rebuild_moon_tax_ledger: %s filas de saldo", guardados)
    return guardados


# ---------------------------------------------------------------------------
# Regalos de la fiesta — R1: ingesta y valoracion
#
# Diseno completo en `Auth Reki/koru-regalos-navidad-diseno.md`.
#
# NO hace falta scope ESI ni task de ingesta nueva: corptools ya trae los
# contratos y el diario de la cartera de corp. Lo unico que sale a internet es
# el precio, y va a Fuzzwork en UN lote con los type_id deduplicados.
#
# Las trampas, todas ya pagadas en el tax lunar:
#   - Cada contrato esta repetido una vez por corp que lo ve -> deduplicar por
#     `contract_id` (la PK `id` es varchar = corporation_id + contract_id).
#   - `issuer_id` vale 0 en TODAS las filas: el emisor sale de `issuer_name_id`.
#   - `quantity`, nunca `raw_quantity`... salvo para detectar el BPC, que es
#     justo lo que marca el `raw_quantity` NEGATIVO.
#   - Resolver siempre a main: quien aporta sera un alt la mitad de las veces.
# ---------------------------------------------------------------------------

JITA_STATION_ID = 60003760          # Jita IV - Moon 4 - Caldari Navy Assembly Plant
CATEGORIA_BLUEPRINT = 9
CATEGORIA_SKIN = 91       # SDE: SKINs — siempre a mano, como pide el CEO
CATEGORIA_ROPA = 30       # SDE: Apparel — la media de ESI de la ropa es un disparate
# Lo que puede ir fiteado en una nave: módulos (y rigs), munición, drones,
# subsistemas y cazas.
CATEGORIAS_FITEO = {7, 8, 18, 32, 87}


def _fetch_jita_aggregates(type_ids):
    """
    {type_id: dict} con el mercado de Jita 4-4 desde Fuzzwork.

    Se pide por ESTACION y no por region: el `sell.min` de toda The Forge puede
    venir de una orden perdida en una estacion de paso, y lo que la gente llama
    "precio de Jita" es el de Jita 4-4.

    Una peticion por lote de 200 type_id. Cero coste de ESI, cero tokens.
    """
    if not type_ids:
        return {}

    out = {}
    ids = sorted({int(t) for t in type_ids if t})
    for i in range(0, len(ids), 200):
        chunk = ids[i:i + 200]
        url = ("https://market.fuzzwork.co.uk/aggregates/"
               "?station=" + str(JITA_STATION_ID) +
               "&types=" + ",".join(str(t) for t in chunk))
        try:
            resp = http_requests.get(url, timeout=30)
            resp.raise_for_status()
            data = resp.json()
        except Exception as exc:
            logger.error("koru _fetch_jita_aggregates lote %d: %s", i, exc)
            continue

        for tid_str, p in data.items():
            buy  = p.get("buy")  or {}
            sell = p.get("sell") or {}
            out[int(tid_str)] = {
                "buy_max":    float(buy.get("max") or 0),
                "sell_min":   float(sell.get("min") or 0),
                # percentil 5% de las ventas mas baratas: una sola orden troll
                # de 1 ISK no deberia decidir el rango de nadie
                "percentil":  float(sell.get("percentile") or 0),
                "ordenes":    int(sell.get("orderCount") or 0),
                "volumen":    int(float(sell.get("volume") or 0)),
            }
    return out


def _refresh_jita_prices(type_ids):
    """
    Guarda el mercado de Jita en KoruMarketPrice.jita_* y devuelve lo leido.

    Solo pregunta por los type_id que se le pasan, deduplicados: aqui el
    conjunto es pequeno y cerrado (lo que aparece en los regalos de la
    campana), que es justo la condicion que faltaba para poder hacer esto.
    """
    from .models import KoruMarketPrice

    datos = _fetch_jita_aggregates(type_ids)
    if not datos:
        return {}

    ahora = timezone.now()
    for tid, d in datos.items():
        KoruMarketPrice.objects.update_or_create(
            type_id=tid,
            defaults={
                "jita_buy_max":       d["buy_max"],
                "jita_sell_min":      d["sell_min"],
                "jita_percentil":     d["percentil"],
                "jita_ordenes":       d["ordenes"],
                "jita_volumen":       d["volumen"],
                "jita_fuente":        "fuzzwork",
                "jita_consultado_en": ahora,
            },
        )
    logger.info("koru _refresh_jita_prices: %s tipos", len(datos))
    return datos


def _item_catalogo(type_ids):
    """{type_id: (nombre, group_id, category_id)} desde el SDE."""
    if not type_ids:
        return {}
    ids = sorted({int(t) for t in type_ids if t})
    ph = ",".join(["%s"] * len(ids))
    out = {}
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT it.id, it.name, it.group_id, g.category_id "
            "FROM eve_sde_itemtype it "
            "LEFT JOIN eve_sde_itemgroup g ON g.id = it.group_id "
            "WHERE it.id IN (" + ph + ")",
            ids,
        )
        for tid, nombre, gid, cat in cursor.fetchall():
            out[int(tid)] = (nombre or "", int(gid) if gid else None,
                             int(cat) if cat else None)
    return out


def _valorar_item(campaign, tid, cantidad, es_bpc, categoria, mercado, average_price):
    """
    (precio_unitario, fuente, requiere_valoracion, motivo).

    El sistema NO inventa un numero cuando el mercado no da para sostenerlo:
    marca, explica, y deja que lo valore una persona.
    """
    # ★ Un BPC no se vende en el mercado (solo por contrato) y ADEMAS comparte
    # typeID con su BPO, asi que preguntar por typeID le pondria el precio del
    # original. Eso infló 610 B el patrimonio en koru-desktop. Nunca hereda.
    if es_bpc:
        return (None, "", True, "bpc")
    if categoria == CATEGORIA_BLUEPRINT:
        return (None, "", True, "blueprint")

    # ★ (0.74) Cuando Jita no sostiene el precio —sin órdenes, mercado vacío,
    # spread enorme, precio disparatado— se usa la media de ESI (lo que se paga
    # de media en todo New Eden), marcada como «media_esi». Antes solo las
    # naves; los Dark Blood y compañía se quedaban en «valorar a mano». Sin
    # media de ESI (abisales, caducados, SKINs) sigue siendo a mano.
    def _o_media(motivo, precio=None, fuente=""):
        if categoria not in (CATEGORIA_SKIN, CATEGORIA_ROPA) and average_price and float(average_price) > 0:
            return (float(average_price), "media_esi", False, "")
        return (precio, fuente, True, motivo)

    if categoria == CATEGORIA_SKIN:
        return (None, "", True, "skin")
    # ⚠ (0.79.2) Una Men's Kaalakiota Crew Jacket salía a 4.900 M «media de
    # ESI»: la ropa casi no se vende y su media la hacen cuatro ventas raras.
    if categoria == CATEGORIA_ROPA:
        return (None, "", True, "ropa")

    m = mercado.get(int(tid))
    if not m or not m.get("ordenes"):
        return _o_media("sin_ordenes")

    sell = m.get("percentil") if campaign.usar_percentil else m.get("sell_min")
    sell = sell or m.get("sell_min") or 0
    buy  = m.get("buy_max") or 0

    if campaign.precio_modo == campaign.PRECIO_BUY:
        precio, fuente = buy, "jita_buy"
    else:
        precio, fuente = sell, ("percentil" if campaign.usar_percentil else "jita_sell")

    if not precio:
        return _o_media("sin_precio")

    # ★ NAVES: a precio de Jita, como pidió el CEO (bitácora de Navidad
    # 2026). Los filtros de abajo están pensados para mercancía a granel; un
    # casco —y más un capital— se vende de uno en uno, con un spread ancho y
    # lejos de la media de ESI, y con ellos TODAS las naves acababan en
    # «valorar a mano». Si no hay órdenes, ahí sí se valora a mano (arriba).
    if categoria == CATEGORIA_NAVE:
        return (precio, fuente, False, "")

    # El precio unitario no aguanta la cantidad regalada
    if m.get("volumen") is not None and cantidad > max(m["volumen"], 0):
        return _o_media("volumen_corto", precio, fuente)

    # Mercado iliquido: el spread delata que ese precio no es real
    if sell and buy:
        spread = (sell - buy) / sell * 100 if sell else 0
        if spread > float(campaign.spread_max_pct):
            return _o_media("spread", precio, fuente)

    # Se desvia mucho de lo que dice la ESI -> que lo mire alguien
    if average_price:
        ref = float(average_price)
        if ref > 0:
            desv = abs(precio - ref) / ref * 100
            if desv > float(campaign.desviacion_max_pct):
                return _o_media("desviacion", precio, fuente)

    return (precio, fuente, False, "")


# ★ Los tres filtros de abajo salieron del diagnostico contra datos reales, y
# sin ellos la deteccion proponia basura con cara de regalo:
#
#   1. `contract_type = item_exchange`. A la corp le llegan COURIER a diario —
#      logistica normal— y alguna subasta. Un courier no es un regalo ni aunque
#      vaya a nombre del destinatario.
#   2. `status` terminado. Habia contratos `deleted` y `outstanding` con items
#      dentro: son cosas que se ofrecieron y NADIE acepto. Contarlos es apuntarle
#      a alguien un regalo que la corp nunca recibio.
#   3. `price = 0`. En un item_exchange el `price` lo paga el destinatario: si
#      hay precio, la corp esta COMPRANDO, y una compra no es un regalo.
#
# Van dentro del subselect, no fuera: si filtrasen solo en el SELECT exterior,
# el MIN(id) podria elegir una fila descartada y el contrato se perderia entero.
SQL_CONTRATOS_REGALO = """
    SELECT c.id, c.contract_id, c.issuer_name_id, c.assignee_id, c.acceptor_name_id,
           c.price, c.reward, c.volume, c.contract_type, c.status,
           c.start_location_id, c.date_issued, c.date_accepted, c.title
    FROM corptools_corporatecontract c
    JOIN (
        SELECT contract_id, MIN(id) AS rid
        FROM corptools_corporatecontract
        WHERE assignee_id IN ({dest})
          AND date_issued >= %s
          AND date_issued <= %s
          AND contract_type = 'item_exchange'
          AND status IN ('finished', 'finished_issuer', 'finished_contractor')
          AND COALESCE(price, 0) = 0
        GROUP BY contract_id
    ) u ON u.rid = c.id
    ORDER BY c.date_issued DESC
"""

SQL_DONACIONES_REGALO = """
    SELECT j.entry_id, j.first_party_id, j.amount, j.date, j.reason, j.ref_type,
           d.division AS division, eci.corporation_id AS corp_eve_id
    FROM corptools_corporationwalletjournalentry j
    JOIN corptools_corporationwalletdivision d ON d.id = j.division_id
    JOIN corptools_corporationaudit          ca ON ca.id = d.corporation_id
    JOIN eveonline_evecorporationinfo       eci ON eci.id = ca.corporation_id
    WHERE j.ref_type = 'player_donation'
      AND j.amount > 0
      AND j.date >= %s
      AND j.date <= %s
      AND eci.corporation_id IN ({dest})
    ORDER BY j.date DESC
"""


# ★ PERSONAL (2026-10-22). Un contrato a la corp lo puede aceptar cualquiera,
# asi que los regalos se mandan al personaje del CEO. corptools guarda sus
# contratos y su cartera en las tablas de PERSONAJE, que —al contrario que las
# de corp— SI traen `issuer_id` relleno.
#
# `ec.character_id = c.assignee_id`: solo la copia de la fila que esta en la
# auditoria del PROPIO destinatario. El mismo contrato sale tambien en la del
# que lo manda si esta auditado, y esa copia puede no tener items (corptools
# solo los pide cuando el contrato es nuevo para ese personaje).
SQL_CONTRATOS_REGALO_PERSONAL = """
    SELECT c.id, c.contract_id, c.issuer_id AS issuer_name_id, c.assignee_id,
           c.acceptor_id AS acceptor_name_id,
           c.price, c.reward, c.volume, c.contract_type, c.status,
           c.start_location_id, c.date_issued, c.date_accepted, c.title
    FROM corptools_contract c
    JOIN corptools_characteraudit cau ON cau.id = c.character_id
    JOIN eveonline_evecharacter    ec ON ec.id  = cau.character_id
    WHERE c.assignee_id IN ({dest})
      AND ec.character_id = c.assignee_id
      AND c.date_issued >= %s
      AND c.date_issued <= %s
      AND c.contract_type = 'item_exchange'
      AND c.status IN ('finished', 'finished_issuer', 'finished_contractor')
      AND COALESCE(c.price, 0) = 0
    ORDER BY c.date_issued DESC
"""

SQL_DONACIONES_REGALO_PERSONAL = """
    SELECT wj.entry_id, wj.first_party_id, wj.amount, wj.date, wj.reason,
           ec.character_id AS receptor_id
    FROM corptools_characterwalletjournalentry wj
    JOIN corptools_characteraudit cau ON cau.id = wj.character_id
    JOIN eveonline_evecharacter    ec ON ec.id  = cau.character_id
    WHERE wj.ref_type = 'player_donation'
      AND wj.amount > 0
      AND wj.date >= %s
      AND wj.date <= %s
      AND ec.character_id IN ({dest})
    ORDER BY wj.date DESC
"""


def _refrescar_contratos_personales(eve_ids):
    """
    Pide a corptools los contratos de los destinatarios PERSONAJE, y los
    objetos de los aceptados que aún no los tengan.

    ★ POR QUÉ. Corptools lee los contratos de cada personaje una vez al día, y
    los objetos de cada contrato en otra cola, más tarde. Lo que el CEO acepta
    de madrugada no se veía hasta la noche siguiente, y un contrato leído sin
    sus objetos se descartaba como vacío (pasó el 2026-11-04 con una
    Nidhoggur y 502 PLEX).

    ⚠ ESI, lo justo: la lista va SIN force_refresh (si no ha cambiado, ESI
    contesta 304 y casi no cuenta) y los objetos solo de contratos aceptados
    en los últimos 3 días que no tengan ninguno. Un contrato de solo ISK
    tampoco tiene objetos: por eso la ventana de 3 días, para no pedirlo
    cada hora para siempre.
    """
    from datetime import timedelta

    from django.utils import timezone

    try:
        import corptools.tasks as ct
    except Exception as exc:
        logger.warning("koru regalos: corptools no disponible para refrescar: %s", exc)
        return
    hace3 = timezone.now() - timedelta(days=3)
    for eid in eve_ids:
        try:
            ct.update_char_contracts(int(eid))
        except Exception as exc:
            logger.warning("koru regalos: refrescar contratos de %s: %s", eid, exc)
        try:
            with connection.cursor() as cur:
                cur.execute(
                    "SELECT DISTINCT c.contract_id FROM corptools_contract c "
                    "JOIN corptools_characteraudit cau ON cau.id = c.character_id "
                    "JOIN eveonline_evecharacter ec ON ec.id = cau.character_id "
                    "WHERE ec.character_id = %s AND c.assignee_id = %s "
                    "AND c.contract_type = 'item_exchange' "
                    "AND c.status IN ('finished', 'finished_issuer', 'finished_contractor') "
                    "AND c.date_accepted >= %s "
                    "AND NOT EXISTS (SELECT 1 FROM corptools_contractitem i WHERE i.contract_id = c.id) "
                    "LIMIT 25", [int(eid), int(eid), hace3])
                faltan = [int(f[0]) for f in cur.fetchall()]
        except Exception as exc:
            logger.warning("koru regalos: buscar contratos sin objetos de %s: %s", eid, exc)
            continue
        for cid in faltan:
            try:
                ct.update_char_contract_items(int(eid), cid, force_refresh=True)
            except Exception as exc:
                logger.warning("koru regalos: objetos del contrato %s: %s", cid, exc)
        if faltan:
            logger.info("koru regalos: %s contrato(s) de %s sin objetos, pedidos a corptools", len(faltan), eid)


def _destinos_personales(entity_ids):
    """
    {character_id: auditado} de los destinatarios que son PERSONAJES.

    Un id que no esta en `eveonline_evecharacter` es una corp. Uno que esta pero
    sin auditoria de corptools es un personaje del que NO se ve nada: hay que
    avisarlo, porque si no la campaña pareceria vacia sin motivo.
    """
    if not entity_ids:
        return {}
    ph = ",".join(["%s"] * len(entity_ids))
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT ec.character_id, cau.id "
            "FROM eveonline_evecharacter ec "
            "LEFT JOIN corptools_characteraudit cau ON cau.character_id = ec.id "
            "WHERE ec.character_id IN (" + ph + ")",
            list(entity_ids),
        )
        return {int(cid): aud is not None for cid, aud in cursor.fetchall()}


def _campana_activa(campaign_id=None):
    from .models import GiftCampaign
    if campaign_id:
        return GiftCampaign.objects.filter(pk=campaign_id).first()
    return GiftCampaign.objects.filter(estado=GiftCampaign.ESTADO_ABIERTA).order_by("-ventana_desde").first()


@shared_task
def sync_gift_deliveries(campaign_id=None):
    """
    Mira los contratos y mueve las entregas de los premios ya sorteados (R5).

    Barata y repetible: no toca nada cerrado ni entregado a mano, asi que se
    puede dejar corriendo cada pocas horas sin miedo durante toda la campaña.
    """
    from . import entregas as motor

    campaign = _campana_activa(campaign_id)
    if not campaign:
        logger.warning("koru sync_gift_deliveries: no hay campana abierta, no hago nada")
        return 0

    res = motor.sincronizar(campaign)
    logger.info(
        "koru sync_gift_deliveries [%s]: %s detectadas, %s aceptadas, %s caidas, "
        "%s contratos sin emparejar",
        campaign.nombre, res["detectadas"], res["aceptadas"], res["caidas"],
        len(res["sueltos"]))
    return res["detectadas"] + res["aceptadas"]


@shared_task
def sync_gift_contributions(campaign_id=None):
    """
    Detecta las aportaciones de la campana: contratos de items y donaciones de ISK.

    Solo DETECTA, valora y marca. Quien decide si cuenta —y por cuanto— es un
    director validando, que es cuando se congela la foto.

    Las filas ya VALIDADAS no se tocan: su precio es el del momento en que se
    aporto, y recalcularlo seria mentir sobre lo que se decidio entonces. Las
    DESCARTADAS tampoco: si no, el siguiente sync las resucitaria y el director
    tendria que descartar lo mismo cada hora.

    ★ Un destinatario puede ser un PERSONAJE (el CEO, desde 2026-10-22). Lo que
    entra por ahi es todo lo que le llega a esa persona, asi que nunca se da por
    bueno solo: entra como «Revisar» con `personal=True` y no cuenta hasta que
    alguien lo valida (y quien valida puede anotarselo a otra persona).
    """
    from django.db.models import Q

    from .models import (GiftRecipient, GiftContribution,
                         GiftContributionItem, KoruMarketPrice)

    campaign = _campana_activa(campaign_id)
    if not campaign:
        logger.warning("koru sync_gift_contributions: no hay campana abierta, no hago nada")
        return 0

    # Un destinatario sin campana vale para todas
    destinos = list(
        GiftRecipient.objects
        .filter(is_active=True)
        .filter(Q(campaign=campaign) | Q(campaign__isnull=True))
    )
    if not destinos:
        logger.warning("koru sync_gift_contributions: campana '%s' sin destinatarios activos",
                       campaign.nombre)
        return 0

    desde, hasta = campaign.ventana_desde, campaign.ventana_hasta
    por_destino = {int(d.entity_id): d for d in destinos}
    guardados = 0

    # --- 0. Corp o personaje -------------------------------------------------
    personales = _destinos_personales(list(por_destino))
    sin_auditar = [e for e, ok in personales.items() if not ok]
    if sin_auditar:
        logger.warning("koru sync_gift_contributions: destinatarios personaje SIN auditoria "
                       "de corptools %s: no se ve nada de lo que les llega", sin_auditar)
    corp_ids = [e for e in por_destino if e not in personales]
    pers_ids = [e for e, ok in personales.items() if ok]

    # Lo que el destinatario se manda a si mismo desde un alt no es un regalo
    mains_destino = {m for m, _ in _resolve_mains(pers_ids).values()} if pers_ids else set()

    # --- 1. Contratos de items ---------------------------------------------
    dest_contratos = [e for e in corp_ids if por_destino[e].acepta_contratos]
    contratos, items_por_contrato = [], {}
    if dest_contratos:
        sql = SQL_CONTRATOS_REGALO.format(dest=",".join(["%s"] * len(dest_contratos)))
        with connection.cursor() as cursor:
            cursor.execute(sql, dest_contratos + [desde, hasta])
            cols = [c[0] for c in cursor.description]
            contratos = [dict(zip(cols, r), _personal=False) for r in cursor.fetchall()]

    # ★ Los contratos del tax lunar van al MISMO destinatario, con el mismo
    # `item_exchange` a precio 0: encajan en el filtro de un regalo uno por uno.
    # Y aqui no se puede filtrar por contenido, porque un regalo es cualquier
    # cosa. Se excluyen los que ya estan fichados como tax; lo limpio del todo
    # es usar un destinatario distinto para los regalos.
    if contratos:
        from .models import MoonTaxContract
        ya_son_tax = set(
            MoonTaxContract.objects
            .filter(contract_id__in=[int(c["contract_id"]) for c in contratos])
            .values_list("contract_id", flat=True)
        )
        if ya_son_tax:
            contratos = [c for c in contratos if int(c["contract_id"]) not in ya_son_tax]
            logger.info("koru sync_gift_contributions: %s contratos saltados por ser tax lunar",
                        len(ya_son_tax))

    pers_contratos = [e for e in pers_ids if por_destino[e].acepta_contratos]
    if pers_contratos:
        _refrescar_contratos_personales(pers_contratos)
        sql = SQL_CONTRATOS_REGALO_PERSONAL.format(dest=",".join(["%s"] * len(pers_contratos)))
        ya_vistos = {int(c["contract_id"]) for c in contratos}
        with connection.cursor() as cursor:
            cursor.execute(sql, pers_contratos + [desde, hasta])
            cols = [c[0] for c in cursor.description]
            for r in cursor.fetchall():
                d = dict(zip(cols, r), _personal=True)
                if int(d["contract_id"]) not in ya_vistos:
                    ya_vistos.add(int(d["contract_id"]))
                    contratos.append(d)

    # Items: cada tabla de contratos tiene la suya, y los `id` son cadenas que
    # podrian repetirse entre las dos. Por eso la clave lleva la tabla delante.
    for personal, tabla_items in ((False, "corptools_corporatecontractitem"),
                                  (True,  "corptools_contractitem")):
        row_ids = [c["id"] for c in contratos if c["_personal"] == personal]
        if not row_ids:
            continue
        ph = ",".join(["%s"] * len(row_ids))
        with connection.cursor() as cursor:
            # ⚠ raw_quantity en ESI: -1 = objeto MONTADO (nave ensamblada,
            # módulo fiteado, o un BPO original), -2 = COPIA de blueprint.
            # Hasta la 0.70 se tomaba cualquier negativo por BPC, y una
            # Nidhoggur montada acabó en «valorar a mano» por eso (04-11).
            cursor.execute(
                "SELECT i.contract_id, i.type_name_id, SUM(i.quantity), "
                "SUM(CASE WHEN i.raw_quantity = -2 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN i.raw_quantity = -1 THEN 1 ELSE 0 END), "
                "SUM(CASE WHEN i.raw_quantity IS NULL THEN 1 ELSE 0 END) "
                "FROM " + tabla_items + " i "
                "WHERE i.contract_id IN (" + ph + ") AND i.is_included = 1 "
                "GROUP BY i.contract_id, i.type_name_id",
                row_ids,
            )
            # ⚠ En corptools_contractitem (contratos PERSONALES) raw_quantity
            # viene SIEMPRE vacío (2,1 M filas, medido el 2026-12-10): ahí no
            # se sabe si una nave va montada.
            for rid, tid, qty, n_copia, n_montado, n_sin_dato in cursor.fetchall():
                items_por_contrato.setdefault((personal, rid), []).append(
                    (int(tid or 0), int(qty or 0), int(n_copia or 0), int(n_montado or 0),
                     int(n_sin_dato or 0)))

    # --- 2. Donaciones de ISK ----------------------------------------------
    dest_isk = [e for e in corp_ids if por_destino[e].acepta_isk]
    donaciones = []
    if dest_isk:
        sql = SQL_DONACIONES_REGALO.format(dest=",".join(["%s"] * len(dest_isk)))
        with connection.cursor() as cursor:
            cursor.execute(sql, [desde, hasta] + dest_isk)
            cols = [c[0] for c in cursor.description]
            donaciones = [dict(zip(cols, r), _personal=False) for r in cursor.fetchall()]

    pers_isk = [e for e in pers_ids if por_destino[e].acepta_isk]
    if pers_isk:
        sql = SQL_DONACIONES_REGALO_PERSONAL.format(dest=",".join(["%s"] * len(pers_isk)))
        with connection.cursor() as cursor:
            cursor.execute(sql, [desde, hasta] + pers_isk)
            cols = [c[0] for c in cursor.description]
            donaciones += [dict(zip(cols, r), _personal=True) for r in cursor.fetchall()]

    if not contratos and not donaciones:
        logger.info("koru sync_gift_contributions: nada nuevo en la ventana de '%s'", campaign.nombre)
        return 0

    # --- 3. Precios: UN lote con todo lo que aparece, deduplicado ----------
    todos_tids = {it[0] for items in items_por_contrato.values() for it in items}
    catalogo = _item_catalogo(todos_tids)
    mercado = _refresh_jita_prices(todos_tids)
    averages = {}
    if todos_tids:
        averages = {int(p.type_id): p.average_price
                    for p in KoruMarketPrice.objects.filter(type_id__in=list(todos_tids))}

    # --- 4. Nombres y mains -------------------------------------------------
    ids_persona = {int(c["issuer_name_id"] or 0) for c in contratos}
    ids_persona |= {int(d["first_party_id"] or 0) for d in donaciones}
    ids_persona |= {int(c["acceptor_name_id"] or 0) for c in contratos if c["acceptor_name_id"]}
    ids_persona.discard(0)

    mains = _resolve_mains(ids_persona)
    nombres = {}
    if ids_persona:
        ph2 = ",".join(["%s"] * len(ids_persona))
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT eve_id, name FROM corptools_evename WHERE eve_id IN (" + ph2 + ")",
                list(ids_persona),
            )
            nombres = {int(i): n or "" for i, n in cursor.fetchall()}

    # Lo que ya decidio una persona no lo toca el programa
    cerradas = set(
        GiftContribution.objects
        .filter(campaign=campaign,
                estado__in=[GiftContribution.ESTADO_VALIDADA, GiftContribution.ESTADO_DESCARTADA])
        .values_list("fuente_key", flat=True)
    )
    # ★ (0.71.1) Una validada SIN valor puesto a mano solo dijo «esto es de la
    # fiesta», no «vale tanto»: si las reglas de valoración mejoran, su precio
    # se rehace. El estado, el piloto al que se anotó y quién la validó NO se
    # tocan. Con valor a mano, no se toca nada.
    revalorar = set(
        GiftContribution.objects
        .filter(campaign=campaign, estado=GiftContribution.ESTADO_VALIDADA,
                valor_ajustado__isnull=True)
        .values_list("fuente_key", flat=True)
    )

    def _aviso_personal(destino):
        quien = (destino.entity_name if destino else "") or "un personaje"
        return "llegó al personal de %s: ¿es de la fiesta?" % quien

    # --- 5. Contratos -> aportaciones --------------------------------------
    for c in contratos:
        fuente_key = "c:%s" % int(c["contract_id"])
        # ★ (0.74) Lo que el donante escribió en el contrato («regalo de
        # Navidad», «pago del tax»…) dice más que su número. Es un dato, no
        # una valoración: se rellena también en lo ya cerrado.
        titulo = (c.get("title") or "").strip()[:200]
        if fuente_key in cerradas and fuente_key not in revalorar:
            if titulo:
                GiftContribution.objects.filter(
                    campaign=campaign, fuente_key=fuente_key, titulo="").update(titulo=titulo)
            continue

        es_personal = c["_personal"]
        items = items_por_contrato.get((es_personal, c["id"])) or []
        # ★ La RECOMPENSA de un intercambio es ISK que paga quien lo emite a
        # quien lo acepta: un regalo en ISK metido en un contrato. Se vio con
        # uno de 2.000 M sin un solo objeto dentro (2026-11-04).
        recompensa = c["reward"] or 0

        # ⚠ Un contrato a precio 0 y sin nada incluido existe de verdad y sale a
        # puñados: es alguien PIDIENDO cosas a la corp (sus lineas son
        # `is_included = 0`, que ya se descartan al leer los items). Crear una
        # aportacion de 0 ISK por cada uno llenaria la pantalla del director de
        # filas que no significan nada. Pero si lleva ISK, es un regalo.
        if not items and not recompensa:
            continue

        destino = por_destino.get(int(c["assignee_id"] or 0))
        donante = int(c["issuer_name_id"] or 0)
        main_id, main_name = mains.get(donante, (None, ""))
        if es_personal and main_id is not None and main_id in mains_destino:
            continue

        detalle, valor_total, hay_que_valorar = [], 0, False
        hay_nave_montada = hay_nave_sin_dato = hay_fiteo = hay_media_esi = False
        for tid, qty, n_copia, n_montado, n_sin_dato in items:
            nombre, gid, cat = catalogo.get(tid, ("", None, None))
            es_bpc = n_copia > 0
            ensamblada = cat == CATEGORIA_NAVE and n_montado > 0
            if ensamblada:
                hay_nave_montada = True
            elif cat == CATEGORIA_NAVE and n_sin_dato > 0:
                hay_nave_sin_dato = True
            if cat in CATEGORIAS_FITEO:
                hay_fiteo = True
            precio, fuente, requiere, motivo = _valorar_item(
                campaign, tid, qty, es_bpc, cat, mercado, averages.get(tid))
            linea = (precio or 0) * qty
            if fuente == "media_esi":
                hay_media_esi = True
            if requiere:
                hay_que_valorar = True
            else:
                valor_total += linea
            detalle.append({
                "type_id": tid, "type_name": nombre, "quantity": qty,
                "group_id": gid, "category_id": cat, "es_bpc": es_bpc,
                "ensamblada": ensamblada,
                "precio_unitario": precio, "valor_linea": linea,
                "precio_fuente": fuente,
                "requiere_valoracion": requiere, "motivo": motivo,
            })
        # ★ ESI no dice qué módulos van PUESTOS en la nave y cuáles sueltos en
        # el contrato: con una nave montada y módulos al lado, lo más probable
        # es que sea una nave fiteada. Se valora todo junto (ya se suma así) y
        # se marca para que el CEO lo vea de un vistazo.
        nave_fiteada = (hay_nave_montada or hay_nave_sin_dato) and hay_fiteo

        # ⚠ Por Decimal: los precios pueden venir en float y la recompensa en
        # Decimal, y sumarlos tal cual revienta con TypeError.
        from decimal import Decimal as _D
        valor_total = _D(str(valor_total)) + _D(str(recompensa))
        if not detalle and not recompensa:
            continue

        # Solo «cobra» si pide ISK (price). La recompensa no es cobrar: es el regalo.
        cobra_isk = bool(c["price"] or 0)
        ubicacion_rara = bool(
            destino and destino.expected_location_id
            and int(c["start_location_id"] or 0) != int(destino.expected_location_id)
        )

        avisos = []
        if es_personal:      avisos.append(_aviso_personal(destino))
        if hay_que_valorar:  avisos.append("hay items sin precio fiable")
        if ubicacion_rara:   avisos.append("entregado fuera de la ubicacion esperada")
        if cobra_isk:        avisos.append("el contrato pide ISK (price)")
        if nave_fiteada and hay_nave_montada:
            avisos.append("nave montada con módulos: probablemente fiteada, valor conjunto casco + fiteo")
        elif nave_fiteada:
            avisos.append("nave con módulos: posiblemente fiteada, valor conjunto casco + fiteo")
        if hay_media_esi:
            avisos.append("hay objetos sin mercado fiable en Jita: valorados a la media de ESI")
        if recompensa:       avisos.append("incluye %s ISK en el contrato" % f"{recompensa:,.0f}".replace(",", "."))
        if main_id is None:  avisos.append("el donante no resuelve a ningun main")
        if (c["contract_type"] or "") != "item_exchange":
            avisos.append("tipo de contrato %s" % c["contract_type"])

        if fuente_key in revalorar:
            # Solo el precio y lo que sale de él.
            GiftContribution.objects.filter(campaign=campaign, fuente_key=fuente_key).update(
                valor_estimado=valor_total, valor_fuente=campaign.precio_modo,
                valor_consultado_en=timezone.now(), requiere_valoracion=hay_que_valorar,
                nave_fiteada=nave_fiteada, aviso="; ".join(avisos)[:250], titulo=titulo)
            obj = GiftContribution.objects.get(campaign=campaign, fuente_key=fuente_key)
            obj.items.all().delete()
            GiftContributionItem.objects.bulk_create(
                [GiftContributionItem(contribution=obj, **d) for d in detalle])
            guardados += 1
            continue

        obj, _ = GiftContribution.objects.update_or_create(
            campaign=campaign, fuente_key=fuente_key,
            defaults={
                "origen":        GiftContribution.ORIGEN_CONTRATO,
                "donante_id":    donante,
                "donante_name":  nombres.get(donante, ""),
                "main_char_id":  main_id,
                "main_name":     main_name,
                "contract_id":   int(c["contract_id"]),
                "assignee_id":   int(c["assignee_id"] or 0),
                "acceptor_id":   int(c["acceptor_name_id"]) if c["acceptor_name_id"] else None,
                "acceptor_name": nombres.get(int(c["acceptor_name_id"] or 0), ""),
                "contract_type": c["contract_type"] or "",
                "esi_status":    c["status"] or "",
                "price":         c["price"] or 0,
                "reward":        c["reward"] or 0,
                "volume":        c["volume"] or 0,
                "start_location_id":   c["start_location_id"],
                "start_location_name": (destino.expected_location_name if destino else ""),
                "fecha":         _aware(c["date_issued"]),
                "valor_estimado": valor_total,
                "valor_fuente":   campaign.precio_modo,
                "valor_consultado_en": timezone.now(),
                "estado": (GiftContribution.ESTADO_REVISAR if avisos
                           else GiftContribution.ESTADO_DETECTADA),
                "requiere_valoracion": hay_que_valorar,
                "ubicacion_rara": ubicacion_rara,
                "cobra_isk":      cobra_isk,
                "sin_main":       main_id is None,
                "personal":       es_personal,
                "nave_fiteada":   nave_fiteada,
                "titulo":         titulo,
                "aviso":          "; ".join(avisos)[:250],
            },
        )
        obj.items.all().delete()
        GiftContributionItem.objects.bulk_create(
            [GiftContributionItem(contribution=obj, **d) for d in detalle])
        guardados += 1

    # --- 6. Donaciones -> aportaciones -------------------------------------
    for d in donaciones:
        es_personal = d["_personal"]
        # El entry_id es de cada diario: el de un personaje y el de la corp no
        # comparten espacio, asi que no pueden compartir clave.
        fuente_key = ("wp:%s" if es_personal else "w:%s") % int(d["entry_id"])
        if fuente_key in cerradas:
            continue

        donante = int(d["first_party_id"] or 0)
        main_id, main_name = mains.get(donante, (None, ""))

        if es_personal:
            destino = por_destino.get(int(d["receptor_id"] or 0))
            if main_id is not None and main_id in mains_destino:
                continue
        else:
            destino = por_destino.get(int(d["corp_eve_id"] or 0))
            # Si el destinatario fija division, una donacion a otra no cuenta
            if destino and destino.wallet_division is not None \
                    and int(d["division"] or 0) != int(destino.wallet_division):
                continue

        avisos = []
        if es_personal:
            avisos.append(_aviso_personal(destino))
        if main_id is None:
            avisos.append("el donante no resuelve a ningun main")

        GiftContribution.objects.update_or_create(
            campaign=campaign, fuente_key=fuente_key,
            defaults={
                "origen":       GiftContribution.ORIGEN_ISK,
                "donante_id":   donante,
                "donante_name": nombres.get(donante, ""),
                "main_char_id": main_id,
                "main_name":    main_name,
                "entry_id":        int(d["entry_id"]),
                "wallet_division": None if es_personal else int(d["division"] or 0),
                # Se enseña, no filtra: medio mundo lo deja vacio
                "reason":          (d["reason"] or "")[:500],
                "fecha":           _aware(d["date"]),
                "valor_estimado":  d["amount"] or 0,
                "valor_fuente":    "isk",
                "valor_consultado_en": timezone.now(),
                "estado": (GiftContribution.ESTADO_REVISAR if avisos
                           else GiftContribution.ESTADO_DETECTADA),
                "sin_main": main_id is None,
                "personal": es_personal,
                "aviso":    "; ".join(avisos)[:250],
            },
        )
        guardados += 1

    logger.info("koru sync_gift_contributions: %s aportaciones en '%s' (%s contratos, %s donaciones)",
                guardados, campaign.nombre, len(contratos), len(donaciones))
    return guardados


@shared_task
def recruit_preparar(solicitud_id):
    """
    Lo que pasa justo despues de enviar una solicitud.

    ★ EN SEGUNDO PLANO A PROPOSITO. Si esto fuera parte del envio, un Discord
    lento dejaria al solicitante mirando una pagina colgada despues de haber
    rellenado el formulario, y un Discord caido le haria perder lo escrito. La
    solicitud ya esta guardada antes de llegar aqui: esto solo la completa.

    ⚠ Los dos pasos se guardan por separado. El retrato es nuestro y no puede
    fallar por nada externo; el canal depende de Discord y de n8n. Si lo segundo
    falla, lo primero NO se pierde —y el reclutador ve la ficha igual, solo que
    marcada como «sin canal».
    """
    from django.utils import timezone

    from .models import RecruitApplication
    from . import recruit

    solicitud = RecruitApplication.objects.filter(id=solicitud_id).first()
    if not solicitud:
        logger.warning("koru recruit_preparar: la solicitud %s ya no existe", solicitud_id)
        return "sin solicitud"

    # --- 1. El retrato ------------------------------------------------------
    retrato = {}
    if solicitud.user:
        try:
            retrato = recruit.retrato(solicitud.user, solicitud.main_character_id)
            solicitud.instantanea = retrato
            solicitud.instantanea_en = timezone.now()
            solicitud.save(update_fields=["instantanea", "instantanea_en", "updated_at"])
        except Exception as exc:
            logger.exception("koru recruit_preparar: retrato de %s: %s", solicitud_id, exc)

    # --- 2. El canal de Discord --------------------------------------------
    # \u2605 Lo crea KORU, no n8n: el Auth ya tiene bot de Discord y su token, asi
    # que mandar esto fuera solo añadiria un workflow que mantener y un sitio
    # mas donde mirar cuando falle. En n8n se queda lo que NACE en Discord.
    try:
        solicitud.discord_channel_id = recruit.crear_canal(solicitud, retrato)
        solicitud.discord_error = ""
    except Exception as exc:
        # El texto se recorta: esto acaba en una pantalla y en un log.
        solicitud.discord_error = str(exc)[:240]
        logger.error("koru recruit_preparar: canal de %s: %s", solicitud_id, exc)

    solicitud.save(update_fields=["discord_channel_id", "discord_error", "updated_at"])
    return f"solicitud {solicitud_id}: canal={solicitud.discord_channel_id or 'no'}"


# ★ LA PROMESA SE CUMPLE AQUI. Al cerrar una solicitud se le dice al piloto
# que el canal se borra en 24 horas. Si nada lo borrara, habriamos vuelto a
# acumular canales — y encima habiendo prometido lo contrario, que es peor que
# no prometer nada.
HORAS_DE_GRACIA = 24


@shared_task
def recruit_archivar_vencidas():
    """
    Guarda la conversacion y borra el canal de las solicitudes cerradas hace
    mas de un dia.

    ⚠ Una a una y cada una en su try: que una falle —canal borrado a mano,
    Discord de mal humor— no puede dejar sin archivar a las demas.
    """
    from datetime import timedelta

    from django.utils import timezone

    from .models import RecruitApplication
    from . import recruit

    # ★ ANTES de archivar: quien ha vuelto se reabre aquí y ya no entra en
    # la lista de vencidas. Al revés, se borraría el canal de alguien que
    # acaba de volver.
    try:
        recruit.vigilar_salidas()
    except Exception as exc:
        logger.exception("koru recruit: vigilar salidas: %s", exc)

    limite = timezone.now() - timedelta(hours=HORAS_DE_GRACIA)
    vencidas = (RecruitApplication.objects
                .filter(estado__in=RecruitApplication.CERRADOS,
                        fecha_cierre__lt=limite)
                .exclude(discord_channel_id=""))

    hechas, fallos = 0, 0
    for sol in vencidas:
        try:
            recruit.archivar_canal(sol)
            hechas += 1
        except Exception as exc:
            fallos += 1
            # El canal se queda: sin transcripcion no se borra nada. Se
            # reintentara en la siguiente pasada.
            logger.error("koru recruit_archivar: solicitud %s: %s", sol.id, exc)

    if hechas or fallos:
        logger.info("koru recruit_archivar: %s archivadas, %s con fallo", hechas, fallos)

    # Los tickets del AA siguen la misma regla de las 24 h. Se cuelgan de esta
    # tarea, que ya corre cada hora, para no tener que dar de alta otra.
    try:
        tickets_archivar_vencidos()
    except Exception as exc:
        logger.exception("koru tickets_archivar: %s", exc)
    # La foto del rastro de personajes (0.61).
    try:
        from . import vinculos
        vinculos.registrar()
    except Exception as exc:
        logger.exception("koru rastro: %s", exc)
    # Los alts pedidos que ya han entrado en la corp (0.59).
    try:
        from . import tickets as motor
        motor.comprobar_alts_abiertos()
    except Exception as exc:
        logger.exception("koru alts: %s", exc)
    return f"archivadas {hechas}, fallos {fallos}"


@shared_task
def recruit_detectar_entradas():
    """
    Cierra sola la solicitud del que ya ha entrado en una corp de Rekium.

    ★ EL DATO LO PONE EL JUEGO, NO UNA CASILLA. Marcar «ya entro» a mano es
    algo que se olvida, y entonces quedan solicitudes eternamente esperando una
    invitacion que se acepto hace tres semanas. AA ya refresca la corp de cada
    personaje; solo hay que mirarla.

    ⚠ Solo toca solicitudes ABIERTAS y solo para CERRARLAS bien. Nunca
    reabre y nunca rechaza: si alguien se salio de la corp, eso es cosa del
    Auditor, no de reclutamiento.
    """
    from django.db import connection
    from django.utils import timezone

    from .models import (RecruitApplication, RecruitConfig, RecruitNote,
                         TrackedCorporation)

    cfg = RecruitConfig.objects.filter(tag="default").first()
    if not cfg or not cfg.cerrar_al_entrar:
        return "apagado"

    corps = dict(TrackedCorporation.objects.filter(is_active=True)
                 .values_list("corporation_id", "corporation_name"))
    if not corps:
        logger.warning("koru recruit_detectar: no hay corps rastreadas activas")
        return "sin corps"

    abiertas = list(RecruitApplication.objects
                    .exclude(estado__in=RecruitApplication.CERRADOS)
                    .exclude(main_character_id=0))
    if not abiertas:
        return "nada que mirar"

    ids = [x.main_character_id for x in abiertas]
    marcas = ",".join(["%s"] * len(ids))
    with connection.cursor() as cur:
        cur.execute(
            "SELECT character_id, corporation_id FROM eveonline_evecharacter "
            "WHERE character_id IN (" + marcas + ")", ids)
        donde = {int(c): int(k) for c, k in cur.fetchall()}

    academia = str(cfg.corp_academia_id or "")
    cerradas = 0

    for sol in abiertas:
        corp = donde.get(sol.main_character_id)
        if not corp or corp not in corps:
            continue

        # ⚠ Distinguir Academia de Corp sale de la CONFIGURACION, no de
        # adivinar por el nombre: adivinar aqui seria inventarse el resultado
        # de la solicitud de una persona.
        if academia and str(corp) == academia:
            sol.estado = RecruitApplication.PASA_ACADEMIA
        else:
            sol.estado = RecruitApplication.PASA_CORP

        sol.motivo_cierre = f"Entró en {corps[corp]} — detectado automáticamente."
        sol.fecha_cierre = timezone.now()
        # ★ `cerrada_por` se queda VACIO a proposito: no la cerro nadie, la
        # cerro el hecho de que el piloto entrara. Poner un usuario ahi seria
        # atribuirle una decision que no tomo.
        sol.save()

        RecruitNote.objects.create(
            solicitud=sol, autor=None, autor_nombre="Koru",
            texto=f"{sol.main_character_name} aparece en {corps[corp]}. "
                  f"Solicitud cerrada como «{sol.get_estado_display()}».")

        if sol.discord_channel_id:
            try:
                from . import discordapi, recruit
                uid = recruit.uid_piloto(sol)
                discordapi.publicar(
                    sol.discord_channel_id,
                    (f"<@{uid}> " if uid else "")
                    + f"🎉 **Bienvenido a {corps[corp]}.** Ya apareces dentro.\n"
                      f"Este canal se cerrará en unas horas.")
            except Exception as exc:
                logger.warning("koru recruit_detectar: aviso en %s: %s",
                               sol.discord_channel_id, exc)

        cerradas += 1
        logger.info("koru recruit_detectar: %s entro en %s",
                    sol.main_character_name, corps[corp])

    return f"cerradas {cerradas}"


# ---------------------------------------------------------------------------
# Tickets del AA (0.55)
# ---------------------------------------------------------------------------

@shared_task
def tickets_preparar(ticket_id):
    """Crea el canal del ticket en segundo plano. Si falla, el ticket ya existe."""
    from .models import KoruTicket
    from . import tickets as motor

    t = KoruTicket.objects.filter(id=ticket_id).first()
    if not t:
        return "sin ticket"
    try:
        t.discord_channel_id = motor.crear_canal(t)
        t.discord_error = ""
    except Exception as exc:
        t.discord_error = str(exc)[:240]
        logger.error("koru tickets_preparar: %s: %s", ticket_id, exc)
    t.save(update_fields=["discord_channel_id", "discord_error", "updated_at"])
    return f"ticket {ticket_id}: canal={t.discord_channel_id or 'no'}"


def tickets_archivar_vencidos():
    """Guarda la conversación y borra el canal de los tickets cerrados hace más de 24 h."""
    from datetime import timedelta

    from django.utils import timezone

    from .models import KoruTicket
    from . import tickets as motor

    limite = timezone.now() - timedelta(hours=HORAS_DE_GRACIA)
    hechos = 0
    # ⚠ exclude con dos campos = «los dos vacíos»: un ticket sin canal pero
    # con sala también se archiva.
    for t in (KoruTicket.objects.filter(estado__in=KoruTicket.CERRADOS, fecha_cierre__lt=limite)
              .exclude(discord_channel_id="", sala_channel_id="")):
        try:
            motor.archivar_canal(t)
            hechos += 1
        except Exception as exc:
            logger.error("koru tickets_archivar: ticket %s: %s", t.id, exc)
    return hechos
