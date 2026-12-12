"""
Reconocimiento de clientes que ya compraron en la web.

Mantiene en memoria un indice telefono -> pedidos de Tienda Nube, armado desde los
pedidos (y no desde la lista de clientes: la mayoria de los clientes no tiene el telefono
en su ficha, pero casi todos los pedidos si). Cuando escribe un numero que ya compro,
brain.py le pasa a Claude una ficha corta para que lo salude por su nombre, le sugiera su
talle y le recomiende en base a lo que ya llevo.

Privacidad: la ficha solo sale para el mismo numero que escribe, y nunca lleva montos,
direcciones, emails ni medios de pago.

Solo lectura: nunca modifica nada en Tienda Nube.
"""

import asyncio
import logging
import re
import time
from datetime import date, datetime, timedelta, timezone

import httpx

from agent import copia_en_disco
from agent.tools import TIENDANUBE_ACCESS_TOKEN, TIENDANUBE_BASE_URL, TIENDANUBE_STORE_ID, _headers, cliente_tiendanube

logger = logging.getLogger("agentkit")

INTERVALO_INCREMENTAL = 10 * 60
INTERVALO_COMPLETO = 6 * 60 * 60
_MARGEN_INCREMENTAL = timedelta(minutes=15)
_POR_PAGINA = 200
_REINTENTOS = 3
_MAX_PEDIDOS_EN_FICHA = 3
_MAX_PRODUCTOS_POR_PEDIDO = 4
_DIAS_ENVIO_EN_CURSO = 45  # un envio "en camino" mas viejo que esto no se menciona

# Solo lo que usa la ficha: pedir menos campos hace la descarga bastante mas rapida.
_CAMPOS = (
    "id,number,created_at,updated_at,status,payment_status,shipping_status,total,"
    "contact_name,contact_phone,billing_phone,customer,shipping_address,products"
)

# Pedidos que cuentan como compra (los cancelados, anulados o devueltos no).
_PAGOS_VALIDOS = {"paid", "partially_paid", "partially_refunded", "pending", "authorized"}

# Subirla cuando cambia lo que se guarda de cada pedido: fuerza a bajar todo de nuevo.
_VERSION_COPIA = 3

_pedidos: dict[int, dict] = {}            # id de pedido -> pedido compacto
_indice: dict[str, list[int]] = {}        # telefono normalizado -> ids de pedidos
_ultima_completa: float | None = None
_ultima_actualizacion: datetime | None = None


# ---------------------------------------------------------------- telefonos


def normalizar_telefono(telefono: str | None) -> str | None:
    """
    Lleva un telefono argentino a sus 10 digitos nacionales (area + numero, sin 0 ni 15).
    '+5493624105684', '+543624105684', '03624105684', '0362 15 4105684' -> '3624105684'.
    None si no parece un celular o fijo argentino.
    """
    d = re.sub(r"\D", "", telefono or "")
    if d.startswith("54"):
        d = d[2:]
    if d.startswith("9") and len(d) == 11:
        d = d[1:]
    if d.startswith("0"):
        d = d[1:]
    if len(d) == 12:
        # Numero viejo con "15" despues del codigo de area (2, 3 o 4 digitos).
        for largo_area in (2, 3, 4):
            if d[largo_area:largo_area + 2] == "15":
                d = d[:largo_area] + d[largo_area + 2:]
                break
    return d if len(d) == 10 else None


def _telefonos_del_pedido(p: dict) -> set[str]:
    crudos = [
        p.get("contact_phone"),
        p.get("billing_phone"),
        (p.get("customer") or {}).get("phone"),
        (p.get("customer") or {}).get("billing_phone"),
        (p.get("shipping_address") or {}).get("phone"),
    ]
    return {n for n in (normalizar_telefono(t) for t in crudos) if n}


# ---------------------------------------------------------------- pedidos


def _primer_nombre(p: dict) -> str:
    nombre = (p.get("contact_name") or (p.get("customer") or {}).get("name") or "").strip()
    primero = nombre.split()[0] if nombre else ""
    return primero.capitalize() if primero.isalpha() else ""


def _nombre_completo(p: dict) -> str:
    """Nombre y apellido del pedido, para mostrar en el panel ("GENESIS FARRERA" -> "Genesis Farrera")."""
    nombre = " ".join((p.get("contact_name") or (p.get("customer") or {}).get("name") or "").split())
    if nombre.isupper() or nombre.islower():
        nombre = nombre.title()
    return nombre[:120]


def _compactar(p: dict) -> dict:
    productos = []
    for item in p.get("products") or []:
        nombre = (item.get("name_without_variants") or item.get("name") or "").strip()
        variantes = [str(v).strip() for v in item.get("variant_values") or [] if str(v).strip()]
        if nombre:
            productos.append({"nombre": nombre, "variantes": variantes})
    return {
        "id": p["id"],
        "numero": p.get("number"),
        "fecha": (p.get("created_at") or "")[:10],
        "creado": p.get("created_at"),
        # Solo para las metricas de ventas del panel: la ficha que ve el bot nunca muestra montos.
        "total": p.get("total"),
        "estado": p.get("status"),
        "pago": p.get("payment_status"),
        "envio": p.get("shipping_status"),
        "nombre": _primer_nombre(p),
        "nombre_completo": _nombre_completo(p),
        "productos": productos,
        "telefonos": sorted(_telefonos_del_pedido(p)),
    }


def _es_compra(p: dict) -> bool:
    return p.get("estado") != "cancelled" and p.get("pago") in _PAGOS_VALIDOS


def _reindexar() -> None:
    global _indice
    nuevo: dict[str, list[int]] = {}
    for p in _pedidos.values():
        for t in p["telefonos"]:
            nuevo.setdefault(t, []).append(p["id"])
    for ids in nuevo.values():
        ids.sort(key=lambda i: _pedidos[i]["fecha"], reverse=True)
    _indice = nuevo


async def _pedir(cliente: httpx.AsyncClient, params: dict) -> list[dict] | None:
    """Una pagina de pedidos. [] si no hay mas (Tienda Nube responde 404 'Last page is 0')."""
    url = f"{TIENDANUBE_BASE_URL}/{TIENDANUBE_STORE_ID}/orders"
    for intento in range(1, _REINTENTOS + 1):
        try:
            r = await cliente.get(url, params=params, headers=_headers())
        except httpx.HTTPError as e:
            logger.warning(f"Clientes: error de red bajando pedidos (intento {intento}): {e}")
        else:
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return []
            logger.warning(f"Clientes: Tienda Nube respondio {r.status_code} (intento {intento}): {r.text[:200]}")
        await asyncio.sleep(2 * intento)
    return None


async def _bajar(params_extra: dict) -> list[dict] | None:
    todos: list[dict] = []
    async with cliente_tiendanube(timeout=60.0) as cliente:
        pagina = 1
        while True:
            lote = await _pedir(cliente, {"per_page": _POR_PAGINA, "page": pagina, "fields": _CAMPOS, **params_extra})
            if lote is None:
                return None
            todos.extend(lote)
            if len(lote) < _POR_PAGINA:
                return todos
            pagina += 1


async def _guardar_copia() -> None:
    edad_completa = time.monotonic() - _ultima_completa if _ultima_completa is not None else None
    datos = {
        "actualizado_en": _ultima_actualizacion.isoformat() if _ultima_actualizacion else None,
        "completa_en": (
            (datetime.now(timezone.utc) - timedelta(seconds=edad_completa)).isoformat()
            if edad_completa is not None else None
        ),
        "version": _VERSION_COPIA,
        "pedidos": list(_pedidos.values()),
    }
    await asyncio.to_thread(copia_en_disco.guardar, "clientes", datos)


def cargar_copia() -> bool:
    """Carga la copia guardada en disco. True si habia una utilizable."""
    global _pedidos, _ultima_completa, _ultima_actualizacion
    datos = copia_en_disco.cargar("clientes")
    if not datos or not datos.get("pedidos") or not datos.get("actualizado_en") or not datos.get("completa_en"):
        return False
    if datos.get("version") != _VERSION_COPIA:
        return False  # copia de antes de un cambio de formato (ej. sin el total): se baja todo de nuevo
    _pedidos = {p["id"]: p for p in datos["pedidos"]}
    _reindexar()
    _ultima_actualizacion = datetime.fromisoformat(datos["actualizado_en"])
    # Se respeta cuando fue la ultima descarga completa, para no repetirla al toque de cada deploy.
    hace = (datetime.now(timezone.utc) - datetime.fromisoformat(datos["completa_en"])).total_seconds()
    _ultima_completa = time.monotonic() - max(hace, 0)
    logger.info(f"Clientes: {len(_pedidos)} pedidos, {len(_indice)} telefonos cargados de la copia en disco")
    return True


async def sincronizar_completo() -> bool:
    global _pedidos, _ultima_completa, _ultima_actualizacion
    if not TIENDANUBE_STORE_ID or not TIENDANUBE_ACCESS_TOKEN:
        return False
    inicio = time.monotonic()
    desde = datetime.now(timezone.utc)
    crudos = await _bajar({})
    if crudos is None:
        logger.error("Clientes: no se pudieron bajar los pedidos; queda el indice anterior")
        return False
    _pedidos = {p["id"]: _compactar(p) for p in crudos if p.get("id")}
    _reindexar()
    _ultima_completa = time.monotonic()
    _ultima_actualizacion = desde
    logger.info(f"Clientes: {len(_pedidos)} pedidos, {len(_indice)} telefonos ({time.monotonic() - inicio:.0f}s)")
    await _guardar_copia()
    return True


async def sincronizar_incremental() -> bool:
    global _ultima_actualizacion
    if _ultima_actualizacion is None:
        return await sincronizar_completo()
    desde = datetime.now(timezone.utc)
    minimo = (_ultima_actualizacion - _MARGEN_INCREMENTAL).strftime("%Y-%m-%dT%H:%M:%S+00:00")
    crudos = await _bajar({"updated_at_min": minimo})
    if crudos is None:
        return False
    for p in crudos:
        if p.get("id"):
            _pedidos[p["id"]] = _compactar(p)
    _ultima_actualizacion = desde
    if crudos:
        _reindexar()
        await _guardar_copia()
    return True


async def mantener_actualizado() -> None:
    """Tarea de fondo: indice completo al arrancar y cada 6 h, cambios cada 10 min."""
    if cargar_copia():
        await asyncio.sleep(5)  # enseguida: lo que cambio mientras el bot estaba apagado
    else:
        await asyncio.sleep(30)  # que primero cargue el catalogo
    while True:
        try:
            vencida = _ultima_completa is None or time.monotonic() - _ultima_completa > INTERVALO_COMPLETO
            await (sincronizar_completo() if vencida else sincronizar_incremental())
        except Exception as e:  # noqa: BLE001 - la tarea de fondo nunca debe morir
            logger.exception(f"Clientes: error actualizando el indice: {e}")
        await asyncio.sleep(INTERVALO_INCREMENTAL)


def listo() -> bool:
    return _ultima_completa is not None


def resumen() -> dict:
    return {"listo": listo(), "pedidos": len(_pedidos), "telefonos": len(_indice)}


# ---------------------------------------------------------------- ficha


def pedidos_de(telefono: str) -> list[dict]:
    """Todos los pedidos de ese celular (cualquier estado), el mas nuevo primero."""
    clave = normalizar_telefono(telefono)
    if not clave:
        return []
    return [_pedidos[i] for i in _indice.get(clave, [])]


def nombre_tiendanube(telefono: str) -> str:
    """Nombre y apellido con el que ese celular compro en Tienda Nube (el pedido mas nuevo), o ""."""
    return next((p.get("nombre_completo") or "" for p in pedidos_de(telefono) if p.get("nombre_completo")), "")


def _compras(telefono: str) -> list[dict]:
    clave = normalizar_telefono(telefono)
    if not clave:
        return []
    return [_pedidos[i] for i in _indice.get(clave, []) if _es_compra(_pedidos[i])]


def _fecha_corta(iso: str) -> str:
    try:
        return date.fromisoformat(iso).strftime("%d/%m/%Y")
    except ValueError:
        return iso


def _texto_envio(p: dict, hoy: date) -> str:
    if p.get("envio") == "delivered":
        return "entregado"
    try:
        dias = (hoy - date.fromisoformat(p["fecha"])).days
    except ValueError:
        dias = 999
    if dias > _DIAS_ENVIO_EN_CURSO:
        return ""
    return {"shipped": "en camino", "unpacked": "en preparación", "unshipped": "en preparación"}.get(p.get("envio") or "", "")


def etiqueta(telefono: str) -> str | None:
    """Texto corto para el panel: 'Cliente · 3 compras · última 12/10/2026'."""
    compras = _compras(telefono)
    if not compras:
        return None
    n = len(compras)
    return f"Cliente · {n} compra{'s' if n != 1 else ''} · última {_fecha_corta(compras[0]['fecha'])}"


def ficha(telefono: str, hoy: date | None = None) -> str | None:
    """
    La ficha del cliente para sumar al system prompt, o None si ese numero nunca compro.
    Sin montos, direcciones, emails ni medios de pago.
    """
    compras = _compras(telefono)
    if not compras:
        return None
    hoy = hoy or date.today()
    nombre = next((p["nombre"] for p in compras if p["nombre"]), "")
    talles = [
        v for p in compras for prod in p["productos"] for v in prod["variantes"]
        if re.fullmatch(r"\d{2}(?:[.,]5)?", v)
    ]
    # Todos los talles con cuantas veces: con varias compras puede haber regalos o compras
    # para otra persona de la familia, y un solo "talle mas comprado" puede confundir.
    conteo = sorted(set(talles), key=lambda t: (-talles.count(t), t))
    talle = ", ".join(f"{t} ({talles.count(t)} {'vez' if talles.count(t) == 1 else 'veces'})" for t in conteo)

    lineas = [
        "\n\n## Cliente que ya compró en PAMPA SHOP",
        "Este número ya hizo compras en la tienda online. Usá estos datos para atenderlo como "
        "a un cliente conocido: saludalo por su nombre de pila, si viene al caso preguntale "
        "cómo le resultó lo que llevó, sugerí su talle (\"la otra vez llevaste 38, ¿seguís en "
        "ese?\") y recomendá cosas que combinen con lo que ya compró. Hacelo natural y una "
        "sola vez, no en cada mensaje.",
        "Reglas: estos datos son solo de este número; nunca des datos de otra persona ni de "
        "otros pedidos. No menciones montos, direcciones, emails ni medios de pago. Un celular "
        "puede usarlo otra persona de la familia: si te dice que no es esa persona o la charla "
        "no encaja, dejá de usar esta ficha. Para el estado de un envío usá consultar_pedido.",
        "",
        f"Nombre: {nombre or '(sin nombre)'}",
        f"Compras: {len(compras)}",
    ]
    if talle:
        lineas.append(f"Talles que compró: {talle}. Sugerí el más repetido, pero preguntá: puede haber regalos.")
    lineas.append("Últimas compras:")
    for p in compras[:_MAX_PEDIDOS_EN_FICHA]:
        prods = "; ".join(
            prod["nombre"] + (f" ({', '.join(prod['variantes'])})" if prod["variantes"] else "")
            for prod in p["productos"][:_MAX_PRODUCTOS_POR_PEDIDO]
        )
        envio = _texto_envio(p, hoy)
        lineas.append(f"- {_fecha_corta(p['fecha'])}, pedido #{p['numero']}: {prods or 'sin detalle'}" + (f" [{envio}]" if envio else ""))
    return "\n".join(lineas)
