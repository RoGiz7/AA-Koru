from django import template

register = template.Library()


@register.filter
def rknum(value):
    """Formato EVE: coma de miles. Ej: 1234567 → 1,234,567"""
    try:
        v = float(value or 0)
        return f"{v:,.0f}"
    except (ValueError, TypeError):
        return value


_FUENTES_PRECIO = {
    "percentil": "Jita",
    "jita_sell": "Jita",
    "jita_buy":  "Jita (compra)",
    "media_esi": "media de ESI",
}
_MOTIVOS_PRECIO = {
    "bpc":           "copia de blueprint",
    "blueprint":     "blueprint",
    "skin":          "SKIN",
    "ropa":          "ropa",
    "sin_ordenes":   "sin mercado en Jita",
    "sin_precio":    "sin precio en Jita",
    "volumen_corto": "poco volumen en Jita",
    "spread":        "mercado poco fiable",
    "desviacion":    "precio de Jita anómalo",
}


@register.filter
def fuente_precio(value):
    """De dónde salió un precio, en palabras (regalos)."""
    return _FUENTES_PRECIO.get(value or "", value or "")


@register.filter
def motivo_precio(value):
    """Por qué un objeto se valora a mano, en palabras (regalos)."""
    return _MOTIVOS_PRECIO.get(value or "", value or "")


@register.filter
def rkisk(value):
    """ISK con sufijo legible estilo EVE. Ej: 1234567890 → 1.23 B"""
    try:
        v = float(value or 0)
        # ★ Los umbrales van sobre el valor ABSOLUTO: con `v >= 1e9` un gasto de
        # -197 mil millones caia hasta el final y salia en cifras crudas.
        s, a = ("-" if v < 0 else ""), abs(v)
        if a >= 1e12:
            return f"{s}{a/1e12:.2f} T"
        if a >= 1e9:
            return f"{s}{a/1e9:.2f} B"
        if a >= 1e6:
            return f"{s}{a/1e6:.2f} M"
        if a >= 1e3:
            return f"{s}{a/1e3:.1f} K"
        return f"{v:,.0f}"
    except (ValueError, TypeError):
        return value


@register.filter
def rkm3(value):
    """m³ con coma de miles estilo EVE. Ej: 43273000 → 43,273,000 m³"""
    try:
        v = float(value or 0)
        return f"{v:,.0f} m³"
    except (ValueError, TypeError):
        return value


@register.inclusion_tag("koru_stats/includes/gift_card.html", takes_context=True)
def koru_gift_card(context):
    """
    Tarjeta estacional de la fiesta para Mi Dashboard.

    Va como tag y no por contexto de la vista a proposito: asi `mi_dashboard`
    no se toca (son 4.000 lineas y un reemplazo por texto ahi es donde se
    rompen las cosas), y la tarjeta se puede colgar de cualquier plantilla con
    una sola linea. Si no hay campana abierta no pinta nada.
    """
    from ..views import _gift_mi_ctx

    request = context.get("request")
    if request is None or not request.user.is_authenticated:
        return {"g": None}
    if not request.user.has_perm("koru_stats.gift_access"):
        return {"g": None}
    try:
        return {"g": _gift_mi_ctx(request)}
    except Exception:      # una tarjeta nunca debe tumbar el dashboard
        return {"g": None}


@register.filter
def dict_key(d, key):
    """Permite acceder a un dict por clave en templates Django."""
    try:
        return d[key]
    except (KeyError, TypeError):
        return None
