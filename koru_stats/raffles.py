"""
Motor de sorteos de la fiesta (R3).

Vive en su propio modulo a proposito: `views.py` va por 4.300 lineas y
`tasks.py` por 3.300, y esto es logica pura que se puede probar sin base de
datos. El nucleo (`sortear_core`) no toca Django: entran listas de tuplas y
sale el resultado, asi que se verifica con un test de mesa.

★ LAS DOS REGLAS QUE NO SE NEGOCIAN

1. **El ganador se decide en el SERVIDOR.** La ruleta solo anima un resultado
   ya decidido. Si lo eligiera el navegador, cualquiera con la consola abierta
   podria discutirlo, y un sorteo discutible es peor que no tener sorteo.

2. **Limpieza demostrable.** Al CERRAR se genera una semilla y se publica su
   SHA-256. Al SORTEAR se guarda la semilla en claro. Con la semilla, el roster
   y la bolsa —los tres congelados— cualquiera reproduce el resultado entero.

El sorteo NO usa el `random` de Python: cada tirada sale de
`sha256("<semilla>:<premio_id>:<intento>")`. Asi se puede reproducir con
cualquier herramienta en cualquier lenguaje, sin depender de como siembre
Python su generador ni de la version que corra el servidor.
"""

import hashlib
import secrets


# ---------------------------------------------------------------------------
# Nucleo puro — sin Django, sin BD
# ---------------------------------------------------------------------------

def hash_semilla(semilla: str) -> str:
    """El compromiso que se publica al cerrar, antes de sortear nada."""
    return hashlib.sha256(semilla.encode("utf-8")).hexdigest()


def nueva_semilla() -> str:
    """32 bytes de aleatoriedad criptografica, en hex."""
    return secrets.token_hex(32)


def _tirada(semilla: str, prize_id, intento: int, n: int):
    """(indice, hash) — deterministico y reproducible fuera de Python."""
    crudo = f"{semilla}:{prize_id}:{intento}"
    h = hashlib.sha256(crudo.encode("utf-8")).hexdigest()
    return int(h, 16) % n, h


def _es_suyo(p, main_char_id):
    """¿Aportó esta persona algo a este premio? (un lote puede tener varios donantes)"""
    m = int(main_char_id)
    if p.get("donante_main_id") is not None and int(p["donante_main_id"]) == m:
        return True
    return m in {int(x) for x in (p.get("donantes") or [])}


def sortear_core(entrants, prizes, semilla, *, ponderar=True,
                 excluir_propio=True, permitir_repetir=False):
    """
    Resuelve el sorteo entero. Funcion PURA: mismas entradas, mismo resultado.

    entrants: [{"id", "main_char_id", "papeletas"}]
    prizes:   [{"id", "orden", "donante_main_id"}]  (donante None si exclusivo)

    Devuelve (resultados, incidencias):
      resultados: [{"prize_id", "entrant_id", "orden", "hash"}]
      incidencias: ["premio X sin candidatos", ...]

    ORDEN CANONICO, y es parte del contrato de reproducibilidad: los premios se
    recorren por (orden, id) y los participantes se ordenan por main_char_id
    antes de expandir papeletas. Cambiar esto invalida los sorteos ya hechos.
    """
    ganadores = set()
    resultados, incidencias = [], []

    prem = sorted(prizes, key=lambda p: (p.get("orden", 0), p["id"]))
    base = sorted(entrants, key=lambda e: int(e["main_char_id"]))

    for i, p in enumerate(prem):
        candidatos = []
        for e in base:
            if not permitir_repetir and e["id"] in ganadores:
                continue
            # Que no te toque lo que tu mismo aportaste
            if excluir_propio and _es_suyo(p, e["main_char_id"]):
                continue
            candidatos.append(e)

        if not candidatos:
            incidencias.append(f"premio {p['id']}: nadie elegible")
            continue

        # Expandir papeletas. Sin ponderar, una por cabeza.
        bolsa = []
        for e in candidatos:
            veces = max(1, int(e.get("papeletas", 1))) if ponderar else 1
            bolsa.extend([e["id"]] * veces)

        idx, h = _tirada(semilla, p["id"], 0, len(bolsa))
        ganador = bolsa[idx]
        ganadores.add(ganador)
        resultados.append({"prize_id": p["id"], "entrant_id": ganador,
                           "orden": i, "hash": h})

    return resultados, incidencias


def _permutar(lista, semilla, etiqueta):
    """Fisher-Yates con sha256 en vez de `random`: reproducible en cualquier lenguaje."""
    fuera = list(lista)
    for i in range(len(fuera) - 1, 0, -1):
        h = hashlib.sha256(f"{semilla}:{etiqueta}:{i}".encode("utf-8")).hexdigest()
        j = int(h, 16) % (i + 1)
        fuera[i], fuera[j] = fuera[j], fuera[i]
    return fuera


def faltan_regalos(n_nombres, n_regalos):
    """Cuántos regalos faltan para que todos reciban. 0 = se puede repartir."""
    return max(0, int(n_nombres) - int(n_regalos))


def repartir_core(entrants, prizes, semilla, *, excluir_propio=True, intentos=500):
    """
    REPARTO COMPLETO (0.63): todos los nombres reciben y ningún regalo queda
    sin dueño. Función PURA, como `sortear_core`.

    Cómo: se barajan los nombres con la semilla y el regalo k (en orden
    canónico) va al nombre k módulo N. Con N nombres y M ≥ N regalos, cada uno
    recibe uno y los M−N que sobran van a los primeros de la baraja, que se
    llevan dos (o más). Si con esa baraja a alguien le toca algo que aportó él,
    se baraja otra vez con el intento siguiente: sigue siendo reproducible,
    porque el intento bueno es el primero que cumple.

    ⚠ Las papeletas por rango no pintan nada aquí: si todos reciben, no hay a
    quién dar ventaja.
    """
    prem = sorted(prizes, key=lambda p: (p.get("orden", 0), p["id"]))
    base = sorted(entrants, key=lambda e: int(e["main_char_id"]))
    n, m = len(base), len(prem)
    if not n or not m:
        return [], ["no hay nombres o no hay regalos"]
    falta = faltan_regalos(n, m)
    if falta:
        return [], [f"faltan {falta} regalo(s): hay {n} nombres y {m} regalos"]

    for intento in range(intentos):
        baraja = _permutar(base, semilla, f"reparto:{intento}")
        asignado = [baraja[k % n] for k in range(m)]
        if excluir_propio and any(
                _es_suyo(p, asignado[k]["main_char_id"]) for k, p in enumerate(prem)):
            continue
        h = hashlib.sha256(f"{semilla}:reparto:{intento}".encode("utf-8")).hexdigest()
        resultados = [{"prize_id": p["id"], "entrant_id": asignado[k]["id"], "orden": k, "hash": h}
                      for k, p in enumerate(prem)]
        avisos = [] if intento == 0 else [
            f"barajado {intento + 1} veces para que a nadie le toque lo que aportó"]
        return resultados, avisos

    return [], ["no hay forma de repartir sin que a alguien le toque lo suyo: "
                "una persona aportó casi todos los regalos de este sorteo"]


def _resolver(raffle, entrants, prizes):
    """El método que corresponde a este sorteo. El MISMO para sortear y verificar."""
    from .models import Raffle
    excluir = raffle.excluir_propio_regalo and raffle.tipo == Raffle.TIPO_COMUNITARIO
    if getattr(raffle, "reparto_completo", False):
        return repartir_core(entrants, prizes, raffle.semilla, excluir_propio=excluir)
    return sortear_core(
        entrants, prizes, raffle.semilla,
        ponderar=raffle.ponderar_por_rango,
        excluir_propio=excluir,
        permitir_repetir=raffle.permitir_repetir_ganador,
    )


# ---------------------------------------------------------------------------
# Envoltorio sobre los modelos
# ---------------------------------------------------------------------------

def _payload(raffle):
    """Saca de la BD lo que el nucleo necesita, ya congelado."""
    entrants = [
        {"id": e.id, "main_char_id": e.main_char_id, "papeletas": e.papeletas}
        for e in raffle.entrants.all()
    ]
    prizes = []
    for p in raffle.prizes.select_related("contribution").all():
        donante = None
        if p.contribution_id and p.contribution.main_char_id:
            donante = p.contribution.main_char_id
        prizes.append({"id": p.id, "orden": p.orden, "donante_main_id": donante,
                       "donantes": list(p.donantes or [])})
    return entrants, prizes


def cerrar(raffle):
    """
    Congela el sorteo y publica el compromiso.

    A partir de aqui el roster y la bolsa no se tocan: si se recalcularan en
    vivo, alguien que aporte entre dos tiradas apareceria a mitad del sorteo.
    """
    from django.utils import timezone
    from .models import Raffle

    if raffle.estado != Raffle.ESTADO_BORRADOR:
        raise ValueError("Solo se puede cerrar un sorteo en borrador")
    if not raffle.entrants.exists():
        raise ValueError("No hay participantes")
    if not raffle.prizes.exists():
        raise ValueError("No hay premios")
    if getattr(raffle, "reparto_completo", False):
        n, m = raffle.entrants.count(), raffle.prizes.count()
        # ★ (0.79.1) Uno por persona: con más premios que nombres a alguien le
        # tocaban dos. Se para aquí, antes de publicar nada.
        if m > n:
            raise ValueError(f"Hay {m} premios para {n} nombres y cada persona se lleva UNO. Pulsa "
                             f"«Bolsa equilibrada» para juntarlos en {n} lotes, o quita premios.")
        falta = faltan_regalos(n, m)
        if falta:
            # ★ Se para AQUÍ, antes de publicar la semilla: después ya no se
            # puede tocar la bolsa sin anular el sorteo.
            raise ValueError(f"Reparto completo: faltan {falta} regalo(s) — hay {n} nombres y {m} "
                             "regalos. Mete más regalos o saca nombres antes de cerrar.")

    semilla = nueva_semilla()
    raffle.semilla = semilla
    raffle.semilla_hash = hash_semilla(semilla)
    raffle.cerrado_en = timezone.now()
    raffle.estado = Raffle.ESTADO_CERRADO
    raffle.save(update_fields=["semilla", "semilla_hash", "cerrado_en", "estado"])
    return raffle.semilla_hash


def sortear(raffle):
    """Resuelve el sorteo y guarda los resultados. Solo una vez."""
    from django.db import transaction
    from django.utils import timezone
    from .models import Raffle, RaffleDraw

    if raffle.estado != Raffle.ESTADO_CERRADO:
        raise ValueError("Hay que cerrar el sorteo antes de sortearlo")

    entrants, prizes = _payload(raffle)
    resultados, incidencias = _resolver(raffle, entrants, prizes)
    if getattr(raffle, "reparto_completo", False) and not resultados:
        # Sin reparto válido no se sortea: se queda cerrado y se dice por qué.
        raise ValueError("No se ha podido repartir: " + "; ".join(incidencias))

    with transaction.atomic():
        RaffleDraw.objects.bulk_create([
            RaffleDraw(raffle=raffle, prize_id=r["prize_id"], entrant_id=r["entrant_id"],
                       orden=r["orden"], hash_usado=r["hash"])
            for r in resultados
        ])
        raffle.estado = Raffle.ESTADO_SORTEADO
        raffle.sorteado_en = timezone.now()
        raffle.save(update_fields=["estado", "sorteado_en"])

    return resultados, incidencias


def verificar(raffle):
    """
    Recomputa el sorteo desde la semilla y lo compara con lo guardado.

    Esta es la funcion que hace que el sorteo sea DEMOSTRABLE y no solo
    "confia en mi". Devuelve (ok, detalles).
    """
    from .models import Raffle

    if raffle.estado != Raffle.ESTADO_SORTEADO:
        return False, ["El sorteo no esta sorteado"]

    problemas = []
    if hash_semilla(raffle.semilla) != raffle.semilla_hash:
        problemas.append("La semilla no casa con el hash publicado al cerrar")

    entrants, prizes = _payload(raffle)
    resultados, _ = _resolver(raffle, entrants, prizes)
    esperado = {r["prize_id"]: r["entrant_id"] for r in resultados}
    guardado = {d.prize_id: d.entrant_id for d in raffle.draws.all()}

    if esperado != guardado:
        for pid in set(esperado) | set(guardado):
            if esperado.get(pid) != guardado.get(pid):
                problemas.append(
                    f"premio {pid}: guardado {guardado.get(pid)}, recomputado {esperado.get(pid)}")

    return (not problemas), (problemas or ["Reproducido exactamente"])


def anular(raffle, usuario, motivo):
    """
    Tira el sorteo entero y lo devuelve a borrador, dejando rastro.

    Nunca se borra una tirada suelta en silencio: o vale el sorteo entero o se
    anula entero, y con motivo.
    """
    from django.db import transaction
    from django.utils import timezone
    from .models import Raffle

    if not motivo:
        raise ValueError("Anular pide motivo")
    # R5 añadira GiftDelivery: cuando exista, aqui va el corte de "ya hay
    # premios entregados, no se puede anular".

    with transaction.atomic():
        raffle.draws.all().delete()
        raffle.estado = Raffle.ESTADO_BORRADOR
        raffle.semilla = ""
        raffle.semilla_hash = ""
        raffle.cerrado_en = None
        raffle.sorteado_en = None
        raffle.anulado_por = usuario
        raffle.anulado_en = timezone.now()
        raffle.motivo_anulacion = motivo[:250]
        raffle.save()
    return True


# ---------------------------------------------------------------------------
# Constructor de roster
#
# Filtrar -> PREVISUALIZAR -> fijar. El paso del medio no es un lujo: es lo que
# permite ver a quien saca el filtro ANTES de congelarlo, que es justo donde se
# descubren los criterios mal puestos.
# ---------------------------------------------------------------------------

def preview_roster(campaign, spec=None):
    """
    Devuelve los candidatos que saca el filtro, SIN escribir nada.

    spec (todo opcional):
      valor_min        float  — valor aportado minimo (incluido)
      valor_max        float  — valor aportado maximo (EXCLUIDO), para tramos
      rangos           [str]  — nombres de rango: la via limpia para una ruleta
                                por rango, porque el tramo lo define el propio
                                GiftTier y no hay que repetir las cifras aqui
      solo_aportantes  bool   — fuera quien no ha aportado nada
      states           [str]  — states de AA ("Miembros Rekium", ...)
      corps            [int]  — corporation_id de EVE
      excluir_ganadores_de [raffle_id] — quien ya gano en otro sorteo

    Cada candidato trae su valor, su rango y las papeletas que le tocan, ya
    calculados: lo que se fije luego es exactamente lo que se vio.
    """
    from django.db import connection

    from .models import GiftContribution

    spec = spec or {}

    # Lo aportado por main, que es sobre lo que se mide el rango
    aportado = {}
    for g in GiftContribution.que_cuentan(GiftContribution.objects.filter(campaign=campaign)):
        if g.main_char_id:
            aportado[g.main_char_id] = aportado.get(g.main_char_id, 0) + (g.valor_final or 0)

    # Universo de mains con su state y su corp
    sql = """
        SELECT DISTINCT main_ec.character_id, main_ec.character_name,
               main_ec.corporation_id, st.name
        FROM authentication_userprofile up
        JOIN eveonline_evecharacter main_ec ON main_ec.id = up.main_character_id
        LEFT JOIN authentication_state st ON st.id = up.state_id
    """
    filas = []
    with connection.cursor() as c:
        c.execute(sql)
        filas = [(int(a), b or "", int(d or 0), e or "") for a, b, d, e in c.fetchall()]

    states = set(spec.get("states") or [])
    corps = {int(x) for x in (spec.get("corps") or [])}
    rangos = set(spec.get("rangos") or [])
    valor_min = spec.get("valor_min")
    valor_max = spec.get("valor_max")
    excluir = set()
    if spec.get("excluir_ganadores_de"):
        from .models import RaffleDraw
        excluir = set(
            RaffleDraw.objects
            .filter(raffle_id__in=spec["excluir_ganadores_de"])
            .values_list("entrant__main_char_id", flat=True)
        )

    tiers = list(campaign.tiers.order_by("orden"))

    out = []
    for char_id, nombre, corp_id, state in filas:
        if states and state not in states:
            continue
        if corps and corp_id not in corps:
            continue
        if char_id in excluir:
            continue

        valor = aportado.get(char_id, 0)
        if spec.get("solo_aportantes") and not valor:
            continue
        if valor_min is not None and valor < valor_min:
            continue
        # max EXCLUIDO: asi los tramos encajan sin solaparse ni dejar hueco
        if valor_max is not None and valor >= valor_max:
            continue

        rango = None
        for t in tiers:
            if valor >= t.umbral_min:
                rango = t
        if rangos and (rango.nombre if rango else "") not in rangos:
            continue

        out.append({
            "main_char_id": char_id, "main_name": nombre,
            "corporation_id": corp_id, "state": state,
            "valor": valor,
            "rango_nombre": rango.nombre if rango else "",
            "papeletas": rango.papeletas if rango else 1,
        })

    out.sort(key=lambda x: (-float(x["valor"]), x["main_name"]))
    return out


def objeto_gordo(a):
    """
    El objeto que representa un regalo: la NAVE si la hay; si no, el de más valor.

    ★ (0.78) Por valor a secas, un contrato con una Archon que tenía valor a
    mano (sus líneas en 0) salía como «Men's Kaalakiota Crew Jacket y 23 más».
    """
    items = list(a.items.all())
    if not items:
        return None
    return max(items, key=lambda i: (i.category_id == 6, float(i.valor_linea or 0),
                                     float(i.precio_unitario or 0)))


def nombre_regalo(a):
    """
    Lo que se canta en la ruleta: el objeto gordo del contrato, no «Regalo de X».

    ★ (0.77) Con «Regalo de …» la rueda enseñaba doce veces «Regalo d…» y el
    ganador no sabía qué se llevaba hasta abrir el contrato. «Naglfar fiteada y
    23 más» se entiende desde el fondo de la sala. Quién lo regaló sigue en
    `donante_name` y sale en el foco del ganador.
    """
    gordo = objeto_gordo(a)
    n = a.items.count()
    if gordo:
        base = gordo.type_name or "Regalo"
        if n == 1 and (gordo.quantity or 0) > 1:
            base = f"{gordo.quantity:,}× {base}".replace(",", ".")
        if a.nave_fiteada and gordo.category_id == 6:
            base += " fiteada"
        if n > 1:
            base += f" y {n - 1} más"
        return base[:200]
    v = float(a.reward or a.valor_final or 0)
    if v:
        return (f"{v / 1e9:.2f} B ISK" if v >= 1e9 else f"{v / 1e6:.0f} M ISK").replace(".", ",")
    return f"Regalo de {a.main_name or a.donante_name}"[:200]


def _rango_de(valor, tiers):
    """El mismo cálculo que `preview_roster`: el último tramo cuyo umbral se alcanza."""
    rango = None
    for t in tiers:
        if valor >= t.umbral_min:
            rango = t
    return rango.nombre if rango else ""


def bolsa_por_rango(raffle):
    """
    Llena la bolsa con los regalos de los DONANTES de los rangos de esta ruleta.

    ★ Se mira el rango de quien REGALA, no el valor de cada regalo suelto. Así
    los regalos de la gente de «Alto» se reparten entre la gente de «Alto», y
    salen las cuentas: cada donante del rango aporta al menos un regalo a la
    bolsa de los suyos. Mirando el valor de cada regalo, quien manda tres de
    400 M estaría en Estándar pero sus regalos irían a otra ruleta, y las
    bolsas nunca cuadrarían con los nombres.

    Solo AÑADE lo que no está ya en ninguna bolsa: se puede pulsar otra vez tras
    validar más regalos, y lo que el CEO metió o quitó a mano se respeta.
    Devuelve (añadidos, nombres, regalos_en_bolsa, rangos).
    """
    from .models import GiftContribution, Raffle, RafflePrize

    if raffle.estado != Raffle.ESTADO_BORRADOR:
        raise ValueError("La bolsa solo se toca en borrador")
    rangos = set(raffle.entrants.exclude(rango_nombre="")
                 .values_list("rango_nombre", flat=True))
    if not rangos:
        raise ValueError("Fija primero el roster: la bolsa sale de los rangos de quien juega")

    campaign = raffle.campaign
    tiers = list(campaign.tiers.order_by("orden"))
    aportado = {}
    for g in GiftContribution.que_cuentan(GiftContribution.objects.filter(campaign=campaign)):
        if g.main_char_id:
            aportado[g.main_char_id] = aportado.get(g.main_char_id, 0) + (g.valor_final or 0)

    libres = (GiftContribution.que_cuentan(
                  GiftContribution.objects.filter(campaign=campaign,
                                                  origen=GiftContribution.ORIGEN_CONTRATO))
              .filter(prize__isnull=True, lotes__isnull=True, main_char_id__isnull=False)
              .order_by("-valor_estimado", "pk"))

    orden = raffle.prizes.count()
    anadidos = 0
    for a in libres:
        if _rango_de(aportado.get(a.main_char_id, 0), tiers) not in rangos:
            continue
        gordo = objeto_gordo(a)
        orden += 1
        RafflePrize.objects.create(
            raffle=raffle, origen=RafflePrize.ORIGEN_APORTACION, contribution=a,
            descripcion=nombre_regalo(a),
            valor=a.valor_final, donante_name=a.main_name or a.donante_name,
            type_id=(gordo.type_id if gordo else None), orden=orden)
        anadidos += 1
    return anadidos, raffle.entrants.count(), raffle.prizes.count(), sorted(rangos)


def _inundar(lotes, cantidad, campo, techo=None):
    """
    Reparte `cantidad` de ISK subiendo primero los lotes más bajos, hasta
    `techo` si lo hay. Devuelve lo usado. Es el nivelado «por inundación».
    """
    tot = lambda l: l["obj"] + l["isk_c"] + l["isk_f"]
    usado = 0.0
    for _ in range(10000):
        resto = cantidad - usado
        if resto < 1:
            break
        orden = sorted(lotes, key=tot)
        bajo = tot(orden[0])
        grupo = [l for l in orden if tot(l) <= bajo + 1]
        sig = next((tot(l) for l in orden if tot(l) > bajo + 1), None)
        meta = sig if sig is not None else float("inf")
        if techo is not None:
            meta = min(meta, techo)
        if bajo >= meta - 1:
            break
        da = min((meta - bajo) * len(grupo), resto)
        for l in grupo:
            l[campo] += da / len(grupo)
        usado += da
    return usado


def bolsa_equilibrada(raffle, isk_fondo=0, plex_fondo=0):
    """
    ★ (0.79) La bolsa de una ruleta, equilibrada y automática.

    1. CADA NAVE ES UN PREMIO. Si el contrato venía fiteado, la nave se lleva
       los módulos, munición y drones de ese contrato (su fiteo probable).
    2. El resto de objetos de los contratos del rango se reparte para igualar:
       de mayor a menor, cada uno al lote que va más flojo. Las pilas grandes
       (1.000 PLEX) se parten para poder repartirlas.
    3. NIVELADO: primero el ISK que venía dentro de los contratos (es regalo y
       se reparte entero); luego, hasta la media, PLEX del fondo y por último
       ISK del fondo, sin pasar de lo que se indique.

    Sustituye lo que metió el automático (regalos sueltos y lotes); los
    premios exclusivos se quedan. Los lotes no dicen «regalo de»: mezclan.
    """
    from .models import GiftContribution, KoruMarketPrice, Raffle, RafflePrize
    from .tasks import CATEGORIAS_FITEO, _refresh_jita_prices, _valorar_item

    if raffle.estado != Raffle.ESTADO_BORRADOR:
        raise ValueError("La bolsa solo se toca en borrador")
    rangos = set(raffle.entrants.exclude(rango_nombre="").values_list("rango_nombre", flat=True))
    nombres = raffle.entrants.count()
    if not rangos or not nombres:
        raise ValueError("Fija primero el roster: la bolsa sale de los rangos de quien juega")

    campaign = raffle.campaign
    raffle.prizes.filter(origen__in=[RafflePrize.ORIGEN_APORTACION, RafflePrize.ORIGEN_LOTE]).delete()

    tiers = list(campaign.tiers.order_by("orden"))
    aportado = {}
    for g in GiftContribution.que_cuentan(GiftContribution.objects.filter(campaign=campaign)):
        if g.main_char_id:
            aportado[g.main_char_id] = aportado.get(g.main_char_id, 0) + (g.valor_final or 0)
    libres = [a for a in (GiftContribution.que_cuentan(
                  GiftContribution.objects.filter(campaign=campaign,
                                                  origen=GiftContribution.ORIGEN_CONTRATO))
                  .filter(prize__isnull=True, lotes__isnull=True, main_char_id__isnull=False)
                  .prefetch_related("items"))
              if _rango_de(aportado.get(a.main_char_id, 0), tiers) in rangos]
    if not libres:
        raise ValueError("No hay regalos libres de estos rangos (¿están en otra bolsa o sin validar?)")

    # --- 1. Piezas -----------------------------------------------------------
    naves, sueltos, isk_contratos = [], [], 0.0
    origen_isk = []                       # contratos que solo aportan ISK
    for a in libres:
        items = list(a.items.all())
        rec = float(a.reward or 0)
        suma = sum(float(i.valor_linea or 0) for i in items)
        escala = 1.0
        if a.valor_ajustado is not None:
            objetivo = max(float(a.valor_ajustado) - rec, 0.0)
            if suma > 0:
                escala = objetivo / suma
            elif items:
                # Valor a mano sin precio por objeto: el contrato va entero
                g = objeto_gordo(a)
                sueltos.append({"n": nombre_regalo(a), "q": 1, "v": objetivo,
                                "tid": g.type_id if g else None, "a": a, "entero": True})
                items = []
        isk_contratos += rec
        if rec and not items:
            origen_isk.append(a)
        barcos = sorted([i for i in items if i.category_id == 6],
                        key=lambda i: -float(i.valor_linea or 0))
        fit = ([i for i in items if i.category_id in CATEGORIAS_FITEO]
               if (a.nave_fiteada and barcos) else [])
        for n_b, b in enumerate(barcos):
            unit = float(b.valor_linea or 0) / max(int(b.quantity or 1), 1) * escala
            for copia in range(max(int(b.quantity or 1), 1)):
                lleva_fit = fit if (n_b == 0 and copia == 0) else []
                naves.append({
                    "nave": b, "a": a, "fiteada": bool(lleva_fit),
                    "contenido": [{"n": b.type_name, "q": 1, "v": unit, "tid": b.type_id}] +
                                 [{"n": i.type_name, "q": int(i.quantity or 0),
                                   "v": float(i.valor_linea or 0) * escala, "tid": i.type_id}
                                  for i in lleva_fit],
                })
        usados = {id(i) for i in barcos} | {id(i) for i in fit}
        for i in items:
            if id(i) in usados:
                continue
            sueltos.append({"n": i.type_name or str(i.type_id), "q": int(i.quantity or 0),
                            "v": float(i.valor_linea or 0) * escala, "tid": i.type_id, "a": a})

    # ★ (0.79.1) UN PREMIO POR PERSONA. Tantos lotes como nombres (menos los
    # exclusivos, que ya son premio de alguien). Si hay más naves que lotes,
    # las más caras abren lote y las demás se reparten como un objeto más.
    exclusivos = raffle.prizes.filter(origen=RafflePrize.ORIGEN_EXCLUSIVO).count()
    k = max(1, nombres - exclusivos)
    naves.sort(key=lambda nv: -sum(c["v"] for c in nv["contenido"]))
    for nv in naves[k:]:
        sueltos.append({"n": nv["nave"].type_name, "q": 1, "v": sum(c["v"] for c in nv["contenido"]),
                        "tid": nv["nave"].type_id, "a": nv["a"], "entero": True,
                        "lineas": nv["contenido"]})
    naves = naves[:k]
    total_obj = sum(sum(c["v"] for c in nv["contenido"]) for nv in naves) + sum(s["v"] for s in sueltos)
    media = (total_obj + isk_contratos) / k if k else 0

    # Pilas grandes en trozos: una pila de 5.000 M no se puede repartir entera
    piezas = []
    for s in sueltos:
        if not s.get("entero") and s["q"] > 1 and media > 0 and s["v"] > media * .5:
            trozo = max(1, int(s["q"] * (media * .5) / s["v"]))
            quedan = s["q"]
            while quedan > 0:
                q = min(trozo, quedan)
                piezas.append(dict(s, q=q, v=s["v"] * q / s["q"]))
                quedan -= q
        else:
            piezas.append(s)

    # --- 2. Lotes: las naves de semilla y los objetos de mayor a menor --------
    lotes = [{"contenido": list(nv["contenido"]), "aps": {nv["a"].pk}, "dons": {nv["a"].main_char_id},
              "obj": sum(c["v"] for c in nv["contenido"]), "isk_c": 0.0, "isk_f": 0.0, "plex_f": 0,
              "nave": nv["nave"], "fiteada": nv["fiteada"]} for nv in naves]
    while len(lotes) < k:
        lotes.append({"contenido": [], "aps": set(), "dons": set(), "obj": 0.0,
                      "isk_c": 0.0, "isk_f": 0.0, "plex_f": 0, "nave": None, "fiteada": False})
    tot = lambda l: l["obj"] + l["isk_c"] + l["isk_f"]
    for p in sorted(piezas, key=lambda x: -x["v"]):
        # ⚠ Lo de un mismo donante, mejor junto: a quien aportó algo a un lote no
        # le puede tocar ese lote, y si sus trozos se esparcen por todos, se
        # queda sin ninguno posible. Entre los lotes casi igual de flojos, se
        # prefiere el que ya lleva cosas suyas.
        flojo = min(tot(x) for x in lotes)
        cerca = [x for x in lotes if tot(x) <= flojo + media * .15]
        suyos = [x for x in cerca if p["a"].main_char_id in x["dons"]]
        l = min(suyos or cerca, key=tot)
        if p.get("lineas"):
            l["contenido"].extend(dict(x) for x in p["lineas"])    # nave sobrante con su fiteo
        else:
            l["contenido"].append({"n": p["n"], "q": p["q"], "v": p["v"], "tid": p["tid"]})
        l["obj"] += p["v"]
        l["aps"].add(p["a"].pk)
        l["dons"].add(p["a"].main_char_id)

    # --- 3. Nivelado ---------------------------------------------------------
    _inundar(lotes, isk_contratos, "isk_c")            # el ISK donado, entero
    objetivo = sum(tot(l) for l in lotes) / k if k else 0
    plex_usado = 0
    if plex_fondo and int(plex_fondo) > 0:
        mercado = _refresh_jita_prices([44992])
        kmp = KoruMarketPrice.objects.filter(type_id=44992).first()
        precio, _, requiere, _ = _valorar_item(campaign, 44992, int(plex_fondo), False, 5, mercado,
                                               kmp.average_price if kmp else None)
        if not precio:
            raise ValueError("No hay precio del PLEX en Jita ahora mismo: prueba sin PLEX del fondo")
        trozo = max(1, int(objetivo * .1 / precio))
        quedan = int(plex_fondo)
        while quedan > 0:
            l = min(lotes, key=tot)
            if tot(l) >= objetivo:
                break
            q = min(trozo, quedan, max(1, int((objetivo - tot(l)) / precio)))
            l["plex_f"] += q
            l["obj"] += q * precio
            quedan -= q
            plex_usado += q
        for l in lotes:
            if l["plex_f"]:
                l["contenido"].append({"n": "PLEX (del fondo)", "q": l["plex_f"],
                                       "v": l["plex_f"] * precio, "tid": 44992})
    isk_f_usado = _inundar(lotes, float(isk_fondo or 0), "isk_f", techo=objetivo) if isk_fondo else 0.0
    faltaria = sum(max(0.0, objetivo - tot(l)) for l in lotes)

    # Lo que solo aportó ISK también queda «usado» en esta bolsa
    for a in origen_isk:
        lotes[0]["aps"].add(a.pk)

    # --- 4. Premios ----------------------------------------------------------
    orden = raffle.prizes.count()
    for l in sorted(lotes, key=lambda x: -tot(x)):
        isk = round(l["isk_c"] + l["isk_f"], 2)
        objetos = sorted(l["contenido"], key=lambda c: -c["v"])
        if l["nave"] is not None:
            objetos.remove(next(c for c in objetos if c["tid"] == l["nave"].type_id))
            objetos.insert(0, {"n": l["nave"].type_name, "q": 1, "v": l["contenido"][0]["v"],
                               "tid": l["nave"].type_id})
        if objetos:
            p0 = objetos[0]
            nombre = (f"{p0['q']:,}× ".replace(",", ".") if p0["q"] > 1 else "") + p0["n"]
            if l["fiteada"]:
                nombre += " fiteada"
            if len(objetos) > 1:
                nombre += f" y {len(objetos) - 1} más"
        else:
            nombre = (f"{isk / 1e9:.2f} B ISK" if isk >= 1e9 else f"{isk / 1e6:.0f} M ISK").replace(".", ",")
        contenido = [{"n": c["n"], "q": c["q"], "v": round(c["v"], 2), "tid": c["tid"]} for c in objetos]
        if isk:
            contenido.append({"n": "ISK", "q": 0, "v": isk, "tid": None})
        orden += 1
        premio = RafflePrize.objects.create(
            raffle=raffle, origen=RafflePrize.ORIGEN_LOTE, descripcion=nombre[:200],
            valor=round(tot(l), 2), isk_del_fondo=round(l["isk_f"], 2),
            type_id=(objetos[0]["tid"] if objetos else None), orden=orden,
            contenido=contenido, donantes=sorted(int(d) for d in l["dons"] if d))
        if l["aps"]:
            premio.aportaciones.set(list(l["aps"]))

    totales = [tot(l) for l in lotes]
    return {
        "premios": k, "nombres": nombres, "naves": len(naves), "contratos": len(libres),
        "media": sum(totales) / k if k else 0, "min": min(totales), "max": max(totales),
        "isk_contratos": isk_contratos, "isk_fondo": isk_f_usado, "plex_fondo": plex_usado,
        "faltaria": faltaria,
    }


def fijar_roster(raffle, candidatos, usuario=None, reemplazar=True):
    """
    Escribe el roster. A partir de aqui no cambia aunque alguien aporte mas.

    Se guardan FILAS, no la consulta: una lista viva haria aparecer y
    desaparecer gente entre dos tiradas.
    """
    from django.db import transaction

    from .models import Raffle, RaffleEntrant

    if raffle.estado != Raffle.ESTADO_BORRADOR:
        raise ValueError("El roster solo se toca en borrador")

    with transaction.atomic():
        if reemplazar:
            raffle.entrants.filter(origen=RaffleEntrant.ORIGEN_FILTRO).delete()
        manuales = set(raffle.entrants.values_list("main_char_id", flat=True))
        fuera = {int(x.get("id", 0)) for x in (raffle.excluidos or [])}
        nuevos = [
            RaffleEntrant(
                raffle=raffle, main_char_id=c["main_char_id"], main_name=c["main_name"],
                origen=RaffleEntrant.ORIGEN_FILTRO,
                papeletas=max(1, int(c.get("papeletas", 1))),
                rango_nombre=c.get("rango_nombre", ""), valor_aportado=c.get("valor", 0),
                anadido_por=usuario,
            )
            for c in candidatos
            if c["main_char_id"] not in manuales and int(c["main_char_id"]) not in fuera
        ]
        RaffleEntrant.objects.bulk_create(nuevos)
    return len(nuevos)


def anadir_por_meritos(raffle, main_char_id, motivo, papeletas=1, usuario=None):
    """
    Mete a alguien al margen de lo que haya aportado.

    El motivo es OBLIGATORIO, y sale con insignia propia en pantalla: la
    transparencia de por que esta cada nombre es lo que evita que el sorteo
    huela mal.
    """
    from .models import Raffle, RaffleEntrant

    if raffle.estado != Raffle.ESTADO_BORRADOR:
        raise ValueError("El roster solo se toca en borrador")
    if not motivo:
        raise ValueError("Entrar por meritos pide motivo")

    nombre = ""
    from django.db import connection
    with connection.cursor() as c:
        c.execute("SELECT character_name FROM eveonline_evecharacter WHERE character_id = %s",
                  [int(main_char_id)])
        fila = c.fetchone()
        if fila:
            nombre = fila[0] or ""

    obj, creado = RaffleEntrant.objects.update_or_create(
        raffle=raffle, main_char_id=int(main_char_id),
        defaults={
            "main_name": nombre, "origen": RaffleEntrant.ORIGEN_MANUAL,
            "motivo": motivo[:200], "papeletas": max(1, int(papeletas)),
            "anadido_por": usuario,
        },
    )
    return obj, creado


# ---------------------------------------------------------------------------
# Alta por NOMBRE, contrastada contra ESI
#
# Para cuando el CEO decide meter a alguien que no esta en la corp ni en el
# Auth: se teclea el nombre y se resuelve contra ESI en ese momento.
#
# ★ LA TRAMPA, verificada en vivo el 2026-10-19: `POST /universe/ids/` NO da
# error con un nombre que no existe — simplemente lo OMITE de la respuesta.
#   ["Nombre Real Uno", "Nombre Real Dos", "NombreInventado"]
#   -> {"characters":[{"id":...,"name":"Nombre Real Uno"},{"id":...}]}
# Si no se comprueba que el nombre pedido esta en la respuesta, un nombre mal
# escrito entraria con el id de otro. De ahi el emparejado explicito.
# ---------------------------------------------------------------------------

ESI_IDS_URL = "https://esi.evetech.net/universe/ids/"
ESI_COMPAT_DATE_FALLBACK = "2026-08-18"


def _user_agent():
    """El UA sale de tasks.py, pero PEREZOSAMENTE.

    Importarlo arriba arrastraria celery entero solo por una cadena, y
    abriria la puerta a un import circular el dia que tasks necesite este
    modulo. El nucleo del sorteo se queda sin dependencias a proposito.
    """
    try:
        from .tasks import ESI_HEADERS
        return ESI_HEADERS.get("User-Agent", "koru_stats")
    except Exception:
        return "koru_stats"
ESI_COMPAT_DATE = "2026-08-18"


def resolver_nombre_esi(nombre):
    """
    (character_id, nombre_canonico) o (None, None).

    Mira primero en la BD del Auth: no se le pregunta a ESI lo que ya sabemos.
    """
    from django.db import connection

    nombre = (nombre or "").strip()
    if not nombre:
        return None, None

    # 1. Local, gratis
    with connection.cursor() as c:
        c.execute(
            "SELECT character_id, character_name FROM eveonline_evecharacter "
            "WHERE LOWER(character_name) = LOWER(%s) LIMIT 1", [nombre])
        fila = c.fetchone()
    if fila:
        return int(fila[0]), fila[1]

    # 2. ESI. Una peticion, un nombre.
    import requests as http_requests

    try:
        resp = http_requests.post(
            ESI_IDS_URL, json=[nombre], timeout=20,
            headers={"Content-Type": "application/json",
                     "X-Compatibility-Date": ESI_COMPAT_DATE,
                     "User-Agent": _user_agent()},
        )
        resp.raise_for_status()
        data = resp.json()
    except Exception:
        return None, None

    # El nombre inexistente NO viene de vuelta: hay que emparejar a mano
    for ch in (data.get("characters") or []):
        if (ch.get("name") or "").lower() == nombre.lower():
            return int(ch["id"]), ch["name"]
    return None, None


def anadir_por_nombre(raffle, nombre, motivo, papeletas=1, usuario=None):
    """
    Mete a alguien tecleando su nombre, aunque no este en la corp ni en el Auth.

    Devuelve (entrant, creado, externo). `externo` dice si el personaje no
    existe en Alliance Auth: en pantalla lleva insignia propia, porque meter a
    un ajeno es justo la decision que mas conviene que se vea.
    """
    from django.utils import timezone

    from .models import Raffle, RaffleEntrant

    if raffle.estado != Raffle.ESTADO_BORRADOR:
        raise ValueError("El roster solo se toca en borrador")
    if not motivo:
        raise ValueError("Entrar a mano pide motivo")

    char_id, canonico = resolver_nombre_esi(nombre)
    if not char_id:
        raise ValueError(f"ESI no reconoce a «{nombre}». Revisa como esta escrito.")

    from django.db import connection
    with connection.cursor() as c:
        c.execute("SELECT 1 FROM eveonline_evecharacter WHERE character_id = %s", [char_id])
        en_auth = bool(c.fetchone())

    obj, creado = RaffleEntrant.objects.update_or_create(
        raffle=raffle, main_char_id=char_id,
        defaults={
            "main_name": canonico, "origen": RaffleEntrant.ORIGEN_MANUAL,
            "motivo": motivo[:200], "papeletas": max(1, int(papeletas)),
            "externo": not en_auth, "verificado_esi": timezone.now(),
            "anadido_por": usuario,
        },
    )
    # Meterlo a mano deshace un «quitar» anterior
    if any(int(x.get("id", 0)) == int(char_id) for x in (raffle.excluidos or [])):
        raffle.excluidos = [x for x in raffle.excluidos if int(x.get("id", 0)) != int(char_id)]
        raffle.save(update_fields=["excluidos"])
    return obj, creado, (not en_auth)


def orden_de_revelado(raffle):
    """
    En que orden se presentan los premios en la ruleta.

    ★ Importa que esto salga de la SEMILLA y no del orden que puso un humano:
    si la rueda de premios gira, el publico entiende que el premio tambien sale
    al azar. Derivandolo de la semilla eso es VERDAD y ademas se reproduce, en
    vez de ser una animacion bonita sobre una lista decidida a dedo.

    Mismo metodo que el sorteo: sha256 de la semilla con un sufijo distinto,
    para que el orden no filtre nada del reparto.
    """
    draws = list(raffle.draws.all().order_by("orden"))
    if not raffle.semilla or len(draws) < 2:
        return draws
    marcados = sorted(
        draws,
        key=lambda d: hashlib.sha256(
            f"{raffle.semilla}:revelado:{d.prize_id}".encode("utf-8")).hexdigest())
    return marcados
