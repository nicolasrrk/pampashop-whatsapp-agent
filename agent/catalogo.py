# agent/catalogo.py — Copia en memoria del catalogo de Tienda Nube

"""
Tienda Nube busca solo por nombre y etiquetas, y el COLOR no esta en el nombre: es un valor
de cada variante. Para poder contestar "¿tenes algo en azul?" hay que mirar las variantes de
todo el catalogo, y bajar 1.500 productos en cada consulta no se puede (son ~30 segundos y
~36 MB). Por eso se guarda una copia compacta en memoria y se busca ahi.

Como se mantiene al dia:
- Despues de cada sincronizacion se guarda una copia en el disco persistente (copia_en_disco).
  Al arrancar se lee esa copia (queda lista en un segundo, sin esperar a Tienda Nube) y se
  piden enseguida los cambios desde que se guardo. Solo si no hay copia se baja todo, y
  mientras tanto el bot usa la busqueda en vivo de siempre.
- Cada 10 minutos se piden solo los productos que cambiaron (updated_at_min): es liviano y
  deja el stock y los colores casi en tiempo real.
- Cada 3 horas se vuelve a bajar todo, para sacar de la copia lo que se despublico o borro,
  que la consulta incremental no puede avisar.

Aun asi la copia puede estar unos minutos atrasada: el bot confirma el stock exacto con
obtener_detalle_producto (en vivo) antes de asegurar algo.
"""

import asyncio
import logging
import math
import re
import time
import unicodedata
from datetime import datetime, timedelta, timezone

import httpx

from agent import copia_en_disco
from agent.tools import (
    TIENDANUBE_ACCESS_TOKEN,
    TIENDANUBE_BASE_URL,
    TIENDANUBE_STORE_ID,
    _PALABRAS_VACIAS,
    _headers,
    _tiene_stock,
    cliente_tiendanube,
    _texto_o_vacio,
    _valor_variante,
    _variante_disponible,
)

logger = logging.getLogger("agentkit")

INTERVALO_INCREMENTAL = 10 * 60
INTERVALO_COMPLETO = 3 * 60 * 60
_MARGEN_INCREMENTAL = timedelta(minutes=15)  # se pide un poco de mas para no perder cambios en el borde
_REINTENTOS = 3
_PRODUCTOS_POR_PAGINA = 200

_productos: dict = {}  # id -> producto compacto
_estado: dict = {"completo_en": None, "actualizado_en": None, "ultimo_error": None}


def _norm(texto: str) -> str:
    """Minusculas y sin tildes, para comparar 'Niña'/'nina', 'Náutico'/'nautico'."""
    sin_tildes = unicodedata.normalize("NFKD", texto or "").encode("ascii", "ignore").decode("ascii")
    return sin_tildes.lower()


def _compactar(p: dict) -> dict:
    """
    Se queda con lo justo de un producto, con la MISMA forma que devuelve la API de Tienda
    Nube en los campos que usan tools._linea_producto y los helpers de color: asi la misma
    funcion arma la linea para un producto de la copia o uno traido en vivo.
    """
    imagenes = [i for i in (p.get("images") or []) if i.get("src")]
    principal = min(imagenes, key=lambda i: i.get("position") or 99) if imagenes else None
    variantes = [
        {
            "price": v.get("price"),
            "stock": v.get("stock"),
            "stock_management": v.get("stock_management", True),
            "values": v.get("values") or [],
        }
        for v in (p.get("variants") or [])
    ]
    texto_busqueda = " ".join(
        [
            _texto_o_vacio(p.get("name")),
            p.get("brand") or "",
            _texto_o_vacio(p.get("tags")) if isinstance(p.get("tags"), (dict, str)) else "",
            # La descripcion suele nombrar rasgos que el titulo no (stiletto, plataforma, altura de taco).
            re.sub(r"<[^>]+>", " ", _texto_o_vacio(p.get("description")))[:700],
        ]
    )
    return {
        "id": p["id"],
        "name": p.get("name"),
        "brand": p.get("brand"),
        "canonical_url": p.get("canonical_url"),
        "attributes": p.get("attributes") or [],
        "variants": variantes,
        "images": [{"src": principal["src"], "position": principal.get("position")}] if principal else [],
        "_texto": _norm(texto_busqueda),
    }


async def _pedir(cliente: httpx.AsyncClient, params: dict) -> list[dict] | None:
    """
    Una pagina de GET /products, con reintentos: bajar el catalogo son ~8 llamadas largas y
    la API a veces corta la conexion a mitad. Devuelve [] cuando ya no hay mas paginas (404)
    y None si despues de los reintentos sigue fallando.
    """
    url = f"{TIENDANUBE_BASE_URL}/{TIENDANUBE_STORE_ID}/products"
    for intento in range(1, _REINTENTOS + 1):
        try:
            r = await cliente.get(url, params=params, headers=_headers())
        except httpx.HTTPError as e:
            logger.warning(f"Catalogo: error de red (intento {intento}/{_REINTENTOS}): {type(e).__name__}")
        else:
            if r.status_code == 200:
                return r.json()
            if r.status_code == 404:
                return []  # "Last page is N": no hay mas paginas / ningun cambio
            logger.warning(f"Catalogo: Tienda Nube respondio {r.status_code} (intento {intento}/{_REINTENTOS})")
        await asyncio.sleep(2 * intento)
    return None


async def _bajar(params_extra: dict) -> list[dict] | None:
    """Todas las paginas de productos publicados con esos filtros, o None si alguna fallo."""
    productos: list[dict] = []
    async with cliente_tiendanube(timeout=60.0) as cliente:
        pagina = 1
        while True:
            lote = await _pedir(
                cliente,
                {"published": "true", "per_page": _PRODUCTOS_POR_PAGINA, "page": pagina, **params_extra},
            )
            if lote is None:
                return None
            productos.extend(_compactar(p) for p in lote)
            if len(lote) < _PRODUCTOS_POR_PAGINA:
                return productos
            pagina += 1


async def _guardar_copia() -> None:
    datos = {
        "completo_en": _estado["completo_en"].isoformat() if _estado["completo_en"] else None,
        "actualizado_en": _estado["actualizado_en"].isoformat() if _estado["actualizado_en"] else None,
        "productos": list(_productos.values()),
    }
    await asyncio.to_thread(copia_en_disco.guardar, "catalogo", datos)


def cargar_copia() -> bool:
    """Carga la copia guardada en disco. True si habia una utilizable."""
    datos = copia_en_disco.cargar("catalogo")
    if not datos or not datos.get("productos") or not datos.get("actualizado_en"):
        return False
    _productos.clear()
    _productos.update({p["id"]: p for p in datos["productos"]})
    _estado.update(
        completo_en=datetime.fromisoformat(datos["completo_en"]) if datos.get("completo_en") else None,
        actualizado_en=datetime.fromisoformat(datos["actualizado_en"]),
        ultimo_error=None,
    )
    logger.info(f"Catalogo: {len(_productos)} productos cargados de la copia en disco ({datos['actualizado_en']})")
    return True


async def sincronizar_completo() -> bool:
    inicio = datetime.now(timezone.utc)
    t = time.time()
    nuevos = await _bajar({})
    if nuevos is None:
        _estado["ultimo_error"] = "no se pudo bajar el catalogo completo"
        return False
    # Se reemplaza todo de una: asi lo despublicado o borrado sale de la copia.
    _productos.clear()
    _productos.update({p["id"]: p for p in nuevos})
    _estado.update(completo_en=inicio, actualizado_en=inicio, ultimo_error=None)
    logger.info(f"Catalogo completo: {len(_productos)} productos en {time.time() - t:.0f}s")
    await _guardar_copia()
    return True


async def sincronizar_incremental() -> bool:
    desde = (_estado["actualizado_en"] or datetime.now(timezone.utc)) - _MARGEN_INCREMENTAL
    inicio = datetime.now(timezone.utc)
    cambiados = await _bajar({"updated_at_min": desde.strftime("%Y-%m-%dT%H:%M:%S+00:00")})
    if cambiados is None:
        _estado["ultimo_error"] = "no se pudo actualizar el catalogo"
        return False
    for p in cambiados:
        _productos[p["id"]] = p
    _estado.update(actualizado_en=inicio, ultimo_error=None)
    if cambiados:
        logger.info(f"Catalogo: {len(cambiados)} productos actualizados")
        await _guardar_copia()
    return True


async def mantener_actualizado() -> None:
    """Tarea de fondo: carga inicial, y despues refrescos incrementales y completos periodicos."""
    if not TIENDANUBE_STORE_ID or not TIENDANUBE_ACCESS_TOKEN:
        logger.warning("Catalogo: falta la conexion con Tienda Nube, no se arma la copia en memoria")
        return
    if cargar_copia():
        # Lo que cambio mientras el bot estaba apagado (el deploy, o mas si estuvo caido).
        try:
            await sincronizar_incremental()
        except Exception as e:  # noqa: BLE001
            logger.exception(f"Catalogo: error actualizando la copia cargada: {e}")
    else:
        while not await sincronizar_completo():
            await asyncio.sleep(60)
    while True:
        await asyncio.sleep(INTERVALO_INCREMENTAL)
        try:
            completo_en = _estado["completo_en"]
            if completo_en and datetime.now(timezone.utc) - completo_en >= timedelta(seconds=INTERVALO_COMPLETO):
                await sincronizar_completo()
            else:
                await sincronizar_incremental()
        except Exception as e:  # noqa: BLE001 — la tarea de fondo nunca debe morir por un error puntual
            logger.exception(f"Catalogo: error actualizando la copia: {e}")


def listo() -> bool:
    return bool(_productos)


def resumen() -> dict:
    """Para el health check: si la copia esta cargada y de cuando es."""
    actualizado = _estado["actualizado_en"]
    return {
        "productos": len(_productos),
        "actualizado": actualizado.isoformat() if actualizado else None,
        "error": _estado["ultimo_error"],
    }


# ── Busqueda ─────────────────────────────────────────────────────────────────


# Rasgos que el cliente pide con otras palabras que las del catalogo. La consulta se lleva
# a una palabra clave y esa palabra coincide con cualquiera de sus equivalentes.
# Importante "sin cordones": buscado palabra por palabra traia justo lo contrario (todo lo
# que dice "cordones" en el nombre).
_FRASES = [
    (r"\bsin (?:los )?cordon(?:es)?\b|\bslip ?on\b|\bsin atar\b|\bsin abrochar\b|\bcalce facil\b", " sincordon "),
    (r"\btela (?:elastizada|elastica|tejida)\b|\bknit\b|\btejid[ao]s?\b", " tejida "),
    (r"\b(?:respirable|transpirable|fresca|liviana)s?\b", " respirable "),
]
_SINONIMOS = {
    "sincordon": ("slip on", "slip-on", "sin cordon", "calce facil", "elastic", "abrojo"),
    "tejida": ("tejid", "knit", "elastiz", "elastic", "malla", "mesh", "stretch"),
    "respirable": ("respirable", "transpirable", "malla", "mesh", "calad", "liviana", "tejid", "knit"),
    "dama": ("mujer", "dama"),
    "mujer": ("mujer", "dama"),
}
# Si el cliente pide un genero, se descartan los productos cuyo NOMBRE dice otro.
_GENEROS = {
    "mujer": ("mujer", "dama"), "dama": ("mujer", "dama"),
    "hombre": ("hombre",), "caballero": ("hombre", "caballero"),
    "nino": ("nino",), "nene": ("nino",), "nina": ("nina",), "nena": ("nina",),
}
_TODOS_LOS_GENEROS = ("mujer", "dama", "hombre", "caballero", "nino", "nina")
# Tipos de calzado: si el cliente nombra uno, los productos de ese tipo van primero (una
# chinela no deberia salir antes que una zapatilla cuando pidio zapatillas).
_TIPOS_DE_CALZADO = {
    "zapatilla", "sandalia", "bota", "botineta", "borcego", "zapato", "chatita", "pancha",
    "mocasin", "ojota", "chinela", "zueco", "sueco", "alpargata", "guillermina", "texana",
    "stiletto", "suecos", "botin", "nautico",
}


def _coincide(palabra: str, texto: str) -> bool:
    return any(s in texto for s in _SINONIMOS.get(palabra, (palabra,)))


def _genero_compatible(palabras: list[str], nombre: str) -> bool:
    pedidos = {g for w in palabras for g in _GENEROS.get(w, ())}
    if not pedidos:
        return True
    dice = {g for g in _TODOS_LOS_GENEROS if re.search(rf"\b{g}s?\b", nombre)}
    return not dice or bool(dice & pedidos) or "unisex" in nombre


_TIPOS_DE_CALCE = [
    ("slip on", "slip on (sin cordones)"),
    ("slip-on", "slip on (sin cordones)"),
    ("sin cordon", "sin cordones"),
    ("calce facil", "calce fácil (sin atar)"),
    ("cordones elastic", "cordones elásticos (no se atan)"),
    ("abrojo", "con abrojo"),
    ("elastic", "con elástico"),
]


def rasgos(p: dict, consulta: str) -> str:
    """
    Para la linea del resultado: QUE tipo de calce tiene un producto que se trajo por
    "sin cordones", sacado de su nombre o descripcion. Asi el modelo lo dice con exactitud
    ("calce facil", "con abrojo") en vez de suponerlo mirando el nombre.
    """
    if "sincordon" not in _tokens(consulta, set()):
        return ""
    for clave, texto in _TIPOS_DE_CALCE:
        if clave in p.get("_texto", ""):
            return f" | calce: {texto}"
    return ""


def _tokens(consulta: str, excluir: set[str]) -> list[str]:
    """Palabras utiles de la consulta, normalizadas y en singular simple (sandalias -> sandalia)."""
    vacias = {_norm(w) for w in _PALABRAS_VACIAS}
    salida = []
    consulta = _norm(consulta)
    for patron, clave in _FRASES:
        consulta = re.sub(patron, clave, consulta)
    for palabra in re.findall(r"[a-z0-9]+", consulta):
        if palabra in vacias or len(palabra) <= 2 or palabra in excluir:
            continue
        salida.append(palabra[:-1] if len(palabra) > 3 and palabra.endswith("s") and palabra not in _SINONIMOS else palabra)
    return list(dict.fromkeys(salida))


def _codigos(consulta: str) -> list[str]:
    """Codigos de modelo de la consulta, solo los numeros (6 o mas digitos, con o sin separadores)."""
    salida = []
    for crudo in re.findall(r"\d[\d .\-/]{4,}\d", consulta or ""):
        # El codigo entero ("6292 280" -> "6292280") y cada bloque largo por separado, por si
        # quedo pegado a un talle ("37 6292280").
        for digitos in [re.sub(r"\D", "", crudo), *re.findall(r"\d+", crudo)]:
            if len(digitos) >= 6:
                salida.append(digitos)
    return list(dict.fromkeys(salida))


def buscar(consulta: str, color: str | None = None, limite: int = 10, talle: str | None = None) -> list[dict] | None:
    """
    Productos de la copia que coinciden con 'consulta' (palabras en nombre, marca, etiquetas
    o descripcion) y, si se pide, tienen ese color (o alguno de varios, separados por coma) y
    ese talle CON STOCK. None si la copia todavia no cargo, para que el llamador use la
    busqueda en vivo.

    Se piden al menos el 60% de las palabras: el cliente habla en lenguaje natural y el
    catalogo no siempre usa las mismas (ej. "taco alto" vs "taco aguja").
    """
    if not _productos:
        return None

    from agent.tools import separar_colores, variantes_que_cumplen

    colores = separar_colores(color)
    palabras = _tokens(consulta, {_norm(c).strip() for c in colores})
    minimo = max(1, math.ceil(0.6 * len(palabras))) if palabras else 0

    resultados = []
    for p in _productos.values():
        nombre = _norm(_texto_o_vacio(p.get("name")))
        en_texto = [w for w in palabras if _coincide(w, p["_texto"])]
        if palabras and len(en_texto) < minimo:
            continue
        # Un rasgo pedido explicitamente (sin cordones, tela tejida) es obligatorio, no suma
        # puntos nomas: un producto sin ese rasgo no es lo que el cliente pidio.
        if "sincordon" in palabras and "sincordon" not in en_texto:
            continue
        if "sincordon" in palabras and "cordon" in nombre and not re.search(r"elastic|elastiz|sin cordon", nombre):
            continue
        if not _genero_compatible(palabras, nombre):
            continue
        # Lo que coincide en el NOMBRE pesa mas que lo que aparece en la descripcion.
        puntaje = len(en_texto) + 0.5 * sum(1 for w in en_texto if _coincide(w, nombre))
        puntaje += sum(2 for w in palabras if w in _TIPOS_DE_CALZADO and w in nombre)
        if (colores or talle) and not variantes_que_cumplen(p, colores, talle):
            continue
        resultados.append((puntaje, p))

    # Un codigo de modelo es lo mas especifico que puede pedir el cliente: si algun producto
    # lo tiene en el nombre, van solo esos. Se compara la secuencia de numeros, asi da igual
    # si lo escribio todo junto ("6292280") o separado ("6292-280-7286", "6292.280").
    codigos = _codigos(consulta)
    if codigos:
        por_codigo = []
        for p in _productos.values():
            digitos = re.sub(r"\D", "", _texto_o_vacio(p.get("name")))
            if any(c in digitos for c in codigos):
                if (colores or talle) and not variantes_que_cumplen(p, colores, talle):
                    continue
                por_codigo.append((100 + sum(1 for w in palabras if _coincide(w, p["_texto"])), p))
        if por_codigo:
            resultados = por_codigo

    # Mas coincidencias primero; a igual puntaje, los que tienen stock antes que los agotados.
    resultados.sort(key=lambda x: (-x[0], not _tiene_stock(x[1]), _texto_o_vacio(x[1].get("name"))))
    return [p for _, p in resultados[:limite]]
