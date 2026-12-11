# agent/embudo.py — Embudo de ventas de WhatsApp y ventas atribuidas

"""
Se calcula al vuelo a partir de lo que ya se guarda: los mensajes de cada charla y los
pedidos de Tienda Nube (agent/clientes.py). No hace falta que el bot marque nada ni gasta
llamadas a Claude.

Etapas (cada contacto queda en la mas alta que alcanzo en el periodo):
  1. consulta   — escribio.
  2. productos  — le pasamos productos (link de la tienda o fotos).
  3. intencion  — pregunto como comprar: pago, cuotas, envio, retiro, reservar, "lo quiero".
  4. compra     — hizo un pedido pagado en Tienda Nube con el mismo celular, y nos habia
                  escrito en los 14 dias anteriores (venta atribuida a WhatsApp).

Limites conocidos: si compra con otro celular (el de un familiar, por ejemplo) no se puede
atribuir, y la intencion se detecta por palabras, no por comprension de la charla.
"""

import re
import unicodedata
from collections import Counter
from datetime import date, datetime, timedelta

from sqlalchemy import select

from agent import clientes
from agent.memory import Mensaje, ZONA_ARGENTINA, _a_hora_argentina, async_session, obtener_nombres

ETAPAS = [
    ("consulta", "Consultaron"),
    ("productos", "Les pasamos productos"),
    ("intencion", "Preguntaron cómo comprar"),
    ("compra", "Compraron"),
]
_ORDEN = {clave: i for i, (clave, _) in enumerate(ETAPAS)}
VENTANA_ATRIBUCION = timedelta(days=14)
# Pedidos que cuentan como venta. "pending" (esperando el pago, ej. transferencia) no.
PAGOS_DE_VENTA = {"paid", "partially_paid", "partially_refunded", "authorized"}
MARCA_LINK_PRODUCTO = "pampashop.com.ar/productos/"
DIAS_PARA_RECONTACTAR = 7

_INTENCION = re.compile(
    r"\b(?:lo|la|los|las) (?:quiero|llevo|compro|encargo|reservo)\b"
    r"|\bme (?:lo|la|los|las) (?:llevo|quedo|reserv\w*)"
    r"|\bcomo (?:compro|pago|abono|hago (?:para|el|la) (?:comprar|pedido|compra)|lo compro|la compro)"
    r"|\bquiero (?:comprar|pagar|encargar|pedir|llevar)"
    r"|\blink de pago\b|\btransferencia\b|\balias\b|\bcbu\b|\bmercado ?pago\b"
    r"|\bcuotas?\b|\btarjeta\b|\befectivo\b"
    r"|\benvio\b|\benvi(?:an|as|a|o)\b|\bretir(?:o|ar|arlo|arla)\b|\bpaso a buscar\b|\bsucursal\b"
    r"|\breserv(?:a|ar|amelo|amela|alo|ala)\b"
)


def _norm(texto: str) -> str:
    sin_tildes = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode()
    return sin_tildes.lower()


# Lo que escribe el sistema en el historial ("[el cliente envio una foto]") no es del cliente.
_MARCAS_DEL_SISTEMA = re.compile(r"\[[^\]]*\]")
# Posventa: el que ya compro y pregunta por su pedido, un retiro o un cambio no esta por comprar.
_POSVENTA = re.compile(
    r"\b(?:ya )?compre\b|\bhice (?:la|una|el) (?:compra|pedido)\b|\bmi (?:pedido|compra|orden)\b"
    r"|\b(?:numero|nro|n°) de (?:pedido|orden)\b|\bcambi(?:o|ar|arla|arlo)\b|\bdevol(?:ucion|ver)\b"
    r"|\bproducto que compre\b|\bretirar (?:un|el|mi) pedido\b"
    r"|\b(?:mis|un|el) pedidos?\b|\bfalla\b|\bdespeg\w*|\betiqueta\b|\bdespach\w*"
    r"|\b(?:estado|noticias?) del envio\b|\blo envio\b"
)


def es_intencion(texto: str) -> bool:
    limpio = _MARCAS_DEL_SISTEMA.sub(" ", _norm(texto))
    return bool(_INTENCION.search(limpio)) and not _POSVENTA.search(limpio)


def _le_pasamos_productos(m: Mensaje) -> bool:
    return bool(m.fotos_json) or MARCA_LINK_PRODUCTO in (m.content or "")


def _fecha_pedido(p: dict) -> date | None:
    """Fecha del pedido en hora argentina (Tienda Nube la da en UTC)."""
    crudo = p.get("creado") or p.get("fecha")
    if not crudo:
        return None
    try:
        if len(crudo) <= 10:
            return date.fromisoformat(crudo)
        momento = datetime.fromisoformat(crudo.replace("Z", "+00:00"))
        if momento.tzinfo is None:
            return momento.date()
        return momento.astimezone(ZONA_ARGENTINA).date()
    except ValueError:
        return None


def _total(p: dict) -> float:
    try:
        return float(p.get("total") or 0)
    except (TypeError, ValueError):
        return 0.0


async def calcular(dias: int = 30, hoy: date | None = None) -> dict:
    """Embudo, ventas atribuidas y contactos para recontactar de los ultimos `dias` dias."""
    hoy = hoy or datetime.now(ZONA_ARGENTINA).date()
    desde = hoy - timedelta(days=dias - 1)
    # Se leen tambien los 14 dias previos: una venta del periodo puede venir de una charla de antes.
    leer_desde = datetime.combine(desde - VENTANA_ATRIBUCION, datetime.min.time(), ZONA_ARGENTINA)

    async with async_session() as session:
        filas = (
            await session.execute(
                select(Mensaje).where(Mensaje.timestamp >= leer_desde).order_by(Mensaje.timestamp)
            )
        ).scalars().all()

    etapa: dict[str, str] = {}                    # telefono -> etapa mas alta en el periodo
    dias_que_escribio: dict[str, list[date]] = {}  # telefono -> dias con mensajes del cliente
    ultimo: dict[str, tuple[datetime, str]] = {}   # telefono -> ultimo mensaje del cliente
    pregunta: dict[str, str] = {}                  # telefono -> ultimo mensaje en que pregunto como comprar

    def subir(tel: str, clave: str) -> None:
        if _ORDEN[clave] > _ORDEN.get(etapa.get(tel, ""), -1):
            etapa[tel] = clave

    for m in filas:
        momento = _a_hora_argentina(m.timestamp)
        del_cliente = m.role == "user"
        if del_cliente:
            dias_que_escribio.setdefault(m.telefono, []).append(momento.date())
            ultimo[m.telefono] = (momento, m.content or "")
        if momento.date() < desde:
            continue
        if del_cliente:
            subir(m.telefono, "consulta")
            if es_intencion(m.content):
                subir(m.telefono, "intencion")
                pregunta[m.telefono] = m.content or ""
        elif m.telefono in etapa and _le_pasamos_productos(m):
            subir(m.telefono, "productos")

    # ── Ventas atribuidas ────────────────────────────────────────────────────
    ventas = []
    if clientes.listo():
        for tel, dias_charla in dias_que_escribio.items():
            for p in clientes.pedidos_de(tel):
                if p.get("estado") == "cancelled" or p.get("pago") not in PAGOS_DE_VENTA:
                    continue
                cuando = _fecha_pedido(p)
                if not cuando or not desde <= cuando <= hoy:
                    continue
                previos = [d for d in dias_charla if cuando - VENTANA_ATRIBUCION <= d <= cuando]
                if not previos:
                    continue
                subir(tel, "compra")
                ventas.append({
                    "telefono": tel,
                    "numero": p.get("numero"),
                    "fecha": cuando.isoformat(),
                    "total": round(_total(p), 2),
                    "productos": [x["nombre"] for x in p.get("productos") or []][:4],
                    "dias_desde_charla": (cuando - min(previos)).days,
                })

    # ── Embudo ───────────────────────────────────────────────────────────────
    conteo = Counter(etapa.values())
    embudo, acumulado = [], 0
    for clave, nombre in reversed(ETAPAS):
        acumulado += conteo.get(clave, 0)  # "llego al menos a esta etapa"
        embudo.append({"clave": clave, "nombre": nombre, "cantidad": acumulado})
    embudo.reverse()
    base = embudo[0]["cantidad"] or 1
    for e in embudo:
        e["porcentaje"] = round(100 * e["cantidad"] / base, 1)

    # ── Para recontactar: preguntaron como comprar hace poco y no compraron ──
    limite = datetime.combine(hoy - timedelta(days=DIAS_PARA_RECONTACTAR - 1), datetime.min.time(), ZONA_ARGENTINA)
    recontactar = [
        {
            "telefono": tel,
            "ultimo_en": ultimo[tel][0].isoformat(),
            "pregunta": pregunta.get(tel, "")[:200],
            "ultimo_mensaje": ultimo[tel][1][:160],
        }
        for tel, clave in etapa.items()
        if clave == "intencion" and tel in ultimo and ultimo[tel][0] >= limite
    ]
    # Si tiene un pedido esperando el pago (ej. transferencia sin hacer) es la venta mas facil de cerrar.
    for r in recontactar:
        r["pedido_sin_pagar"] = None
        for p in clientes.pedidos_de(r["telefono"]) if clientes.listo() else []:
            cuando = _fecha_pedido(p)
            if p.get("pago") == "pending" and p.get("estado") != "cancelled" and cuando and (hoy - cuando).days <= 14:
                r["pedido_sin_pagar"] = p.get("numero")
                break
    recontactar.sort(key=lambda r: r["ultimo_en"], reverse=True)
    recontactar.sort(key=lambda r: r["pedido_sin_pagar"] is None)
    recontactar = recontactar[:40]

    ventas.sort(key=lambda v: (v["fecha"], v["numero"] or 0), reverse=True)
    nombres = await obtener_nombres(list({v["telefono"] for v in ventas} | {r["telefono"] for r in recontactar}))
    for fila in ventas + recontactar:
        fila["nombre"] = nombres.get(fila["telefono"], "")

    monto = sum(v["total"] for v in ventas)
    compradores = len({v["telefono"] for v in ventas})
    productos_vendidos = Counter(nombre for v in ventas for nombre in v["productos"])
    return {
        "desde": desde.isoformat(),
        "hasta": hoy.isoformat(),
        "dias": dias,
        "pedidos_listos": clientes.listo(),
        "embudo": embudo,
        "resumen": {
            "contactos": embudo[0]["cantidad"],
            "compradores": compradores,
            "conversion": round(100 * compradores / embudo[0]["cantidad"], 1) if embudo[0]["cantidad"] else 0.0,
            "pedidos": len(ventas),
            "monto": round(monto, 2),
            "ticket_promedio": round(monto / len(ventas), 2) if ventas else 0.0,
            "dias_hasta_comprar": (
                round(sum(v["dias_desde_charla"] for v in ventas) / len(ventas), 1) if ventas else None
            ),
        },
        "ventas": ventas[:50],
        "top_productos": [{"nombre": n, "cantidad": c} for n, c in productos_vendidos.most_common(8)],
        "recontactar": recontactar,
    }
