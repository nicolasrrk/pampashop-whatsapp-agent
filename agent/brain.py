# agent/brain.py — Cerebro del agente: conexion con Claude (Anthropic)
# Generado por AgentKit

"""
Logica de IA del agente. Lee el system prompt de config/prompts.yaml y genera las
respuestas con la API de Anthropic (Claude).

PAMPA SHOP pidio que el agente consulte stock, precio y datos de producto REALES desde
Tienda Nube en vez de tener esa info fija en el prompt. Por eso este archivo implementa
el ciclo de tool use, llamando a las funciones de agent/tools.py.

Migrado de Groq (openai/gpt-oss-120b) a Claude el 2026-09-24. Motivos: el rate limit de
Groq (8.000 tokens/min en el plan gratis) alcanzaba para un solo cliente por minuto, y
el modelo se saltaba reglas explicitas del prompt (inventaba plazos de cambio, prometia
reservas) pese a tener contraejemplos. Claude ademas ve imagenes de forma nativa, asi
que resuelve de paso el problema de las fotos que el cliente manda por WhatsApp.
"""

import json
import logging
import os
import re
from datetime import date, datetime, timedelta, timezone

import anthropic
import yaml
from dotenv import load_dotenv

from agent import clientes
from agent.escalacion import escalar_desde_agente
from agent.memory import fotos_enviadas_desde, listar_ejemplos, listar_mejoras, obtener_config
from agent.tools import (
    buscar_productos_tienda_nube,
    comparar_con_fotos_del_catalogo,
    consultar_guia_talles,
    consultar_pedido,
    fotos_de_producto,
    obtener_detalle_producto,
)

load_dotenv()
logger = logging.getLogger("agentkit")

client = anthropic.AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

# El modelo se cambia desde .env, sin tocar el codigo.
#   claude-opus-5     el mas capaz, para casos que necesiten razonar mucho
#   claude-sonnet-5   el balanceado (default) — el elegido para este bot
#   claude-haiku-4-5  el mas barato y rapido
# El "or" y no el default de os.getenv: una variable declarada vacia en el .env
# devuelve "" y dejaria al agente sin modelo.
MODELO = os.getenv("ANTHROPIC_MODEL") or "claude-sonnet-5"

# Esfuerzo de razonamiento: low | medium | high | xhigh | max. Un bot de WhatsApp que
# contesta preguntas de horarios, stock y precio no necesita pensar mucho: "low" da
# respuestas mas rapidas y mas baratas sin perder calidad para este tipo de consulta.
# Vacio (no default) para no mandar el parametro y dejar el default del modelo.
ESFUERZO = (os.getenv("ANTHROPIC_EFFORT") or "low").strip()

# WhatsApp son mensajes cortos, pero este tope NO es solo la respuesta: el razonamiento
# interno del modelo tambien cuenta contra el. Con el margen justo, una pregunta que
# exija pensar un poco deja al agente sin espacio para contestar.
MAX_TOKENS = int(os.getenv("ANTHROPIC_MAX_TOKENS") or "4096")

# Tope de idas y vueltas de herramientas por mensaje del cliente. Sin este limite, un
# encadenamiento raro de tool use podria quedar dando vueltas y disparar el costo y la
# latencia de un solo mensaje de WhatsApp.
MAX_PASOS_HERRAMIENTAS = int(os.getenv("ANTHROPIC_MAX_PASOS_HERRAMIENTAS") or "10")

# Precio por millon de tokens (entrada, salida), en USD. Para el dashboard de metricas:
# es una ESTIMACION (no incluye el descuento real de los tokens de cache, que salen mas
# baratos que un input normal), pero alcanza para tener una nocion de gasto en vivo sin
# depender de la consola de Anthropic. Se matchea por prefijo porque el modelo puede
# traer un sufijo de version (ej. "claude-sonnet-5-20250929").
PRECIOS_POR_MILLON = {
    "claude-opus-5": (5.0, 25.0),
    "claude-sonnet-5": (3.0, 15.0),
    "claude-haiku-4-5": (1.0, 5.0),
}


def _calcular_costo(modelo: str, tokens_entrada: int, tokens_salida: int) -> float:
    for prefijo, (precio_in, precio_out) in PRECIOS_POR_MILLON.items():
        if modelo.startswith(prefijo):
            return (tokens_entrada * precio_in + tokens_salida * precio_out) / 1_000_000
    # Modelo no reconocido (ej. uno nuevo que todavia no esta en la tabla): se asume el
    # precio de Sonnet en vez de devolver 0, para que el dashboard no muestre "gratis".
    precio_in, precio_out = PRECIOS_POR_MILLON["claude-sonnet-5"]
    return (tokens_entrada * precio_in + tokens_salida * precio_out) / 1_000_000

# ── Herramientas disponibles para el modelo ─────────────────────────────────
# Formato nativo de Claude: "input_schema" en vez del "parameters" envuelto en
# "function" que usa el formato estilo OpenAI (el que usaba Groq). Los nombres y
# descripciones son los que el modelo lee para decidir CUANDO usarlas: cuanto mas clara
# la descripcion, menos se equivoca.
TOOLS = [
    {
        "name": "enviar_fotos_producto",
        "description": (
            "Manda por WhatsApp hasta 3 fotos de UN producto al cliente, como imagenes "
            "dentro del chat (se envian justo despues de tu mensaje de texto). Usala "
            "cuando el cliente pida ver fotos o imagenes de un modelo ('me pasas fotos', "
            "'tenes fotos?', 'como es?', 'quiero verlo'), una vez que sabes de que "
            "producto habla: el id sale de buscar_productos_tienda_nube o de un producto "
            "que ya le mostraste en la conversacion. Una llamada por modelo. NUNCA le "
            "digas que no podes mandar fotos, y no pegues links de las fotos: solo avisale "
            "que se las mandas por aca."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "string",
                    "description": "Id del producto (el numero que figura como 'id=' en los resultados de busqueda).",
                },
                "reenviar": {
                    "type": "boolean",
                    "description": (
                        "true SOLO si el cliente pide explicitamente que le vuelvas a mandar las "
                        "fotos que ya le mandaste. Por defecto no se repiten fotos ya enviadas."
                    ),
                },
            },
            "required": ["product_id"],
        },
    },
    {
        "name": "comparar_con_fotos_del_catalogo",
        "description": (
            "Para cuando el cliente MANDA LA FOTO de un calzado y quiere algo igual o "
            "parecido. Tienda Nube no busca por imagen, asi que esta herramienta trae "
            "varios candidatos del catalogo (una busqueda de texto por cada elemento de "
            "'consultas') y te devuelve, de cada uno, sus datos Y SU FOTO, para que los "
            "compares a ojo con la del cliente y elijas los mas parecidos. Mira la foto "
            "del cliente primero y arma 2 a 4 busquedas cortas y distintas entre si. "
            "El catalogo nombra el tipo de calzado SOLO con estas palabras: zapatilla, "
            "sandalia, zapato, bota, botita, borcego, zueco, ojota, chatita, chinela, "
            "guillermina, nautico, pantufla, mocasin, bucanera, texana. Usalas tal cual "
            "(no inventes otras como 'suela track' o 'plataforma' sola). Pone UNA "
            "busqueda con solo el tipo y el publico (ej: 'borcego nina', 'sandalia "
            "mujer'), otra con el tipo y el color, y si dudas entre dos tipos parecidos "
            "(ej: bota y borcego, zueco y chinela) busca los dos. No pongas talle ni "
            "precio. Usala en lugar de buscar_productos_tienda_nube cuando hay una foto; "
            "si el cliente no mando foto, no la uses."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "consultas": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "maxItems": 4,
                    "description": "Entre 1 y 4 busquedas de texto cortas, distintas entre si, que describan el calzado de la foto.",
                }
            },
            "required": ["consultas"],
        },
    },
    {
        "name": "buscar_productos_tienda_nube",
        "description": (
            "Busca productos en el catalogo real de PAMPA SHOP por nombre, marca o "
            "palabra clave (ej: 'sandalia vizzano negra', 'zapatilla nino'). Devuelve "
            "una lista con id, nombre, marca, rango de precio, si tiene stock y los "
            "colores que tienen stock. "
            "Usala SIEMPRE que el cliente pregunte por un producto especifico, antes "
            "de dar cualquier dato de talle, precio o stock. "
            "Buscá UNA sola vez por producto, con el termino mas simple que lo "
            "identifique (la marca y el tipo de calzado alcanzan: 'zapatilla moleca'). "
            "NO pongas el talle dentro de 'consulta' (el buscador matchea por nombre y el "
            "talle no esta en el nombre): si el cliente ya te dijo su talle, pasalo en el "
            "parametro 'talle' y solo vuelven modelos con stock en ese talle. "
            "Si el cliente pide un COLOR, pasalo en el parametro 'color' (no lo pongas "
            "dentro de 'consulta'): el color no esta en el nombre del producto sino en "
            "las variantes, y con 'color' se revisa todo el catalogo y se devuelven solo "
            "los modelos que lo tienen con stock, junto con los talles. Podes buscar "
            "solo por tipo y color, sin marca (ej: consulta 'sandalia taco alto', color "
            "'azul') para encontrar opciones en cualquier marca. Los rasgos del cliente van "
            "en la consulta tal cual los dice ('zapatilla mujer sin cordones', 'zapatilla "
            "tela tejida respirable'): el buscador entiende sus equivalentes del catalogo "
            "(slip on, calce facil, elastizada, malla) y solo trae los que lo cumplen. Para asesorar un look "
            "podes pasar varios colores juntos separados por coma (color 'dorado, "
            "plateado, nude') en UNA sola busqueda; los colores equivalentes (plateado/"
            "plata, dorado/oro, nude/beige) se buscan solos. "
            "Si una busqueda no trae lo que esperabas, NO la repitas con variantes "
            "parecidas: contestale al cliente con lo que encontraste."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "consulta": {
                    "type": "string",
                    "description": "Texto de busqueda: nombre del producto, marca y/o tipo de calzado.",
                },
                "color": {
                    "type": "string",
                    "description": "Opcional. Color o colores separados por coma (ej: 'azul', 'dorado, plateado'). Solo trae modelos que tengan alguno con stock.",
                },
                "talle": {
                    "type": "string",
                    "description": "Opcional. Talle del cliente (ej: '38'). Solo trae modelos con stock en ese talle (y en el color, si se pidio).",
                },
            },
            "required": ["consulta"],
        },
    },
    {
        "name": "obtener_detalle_producto",
        "description": (
            "Trae el detalle completo de UN producto puntual de Tienda Nube: "
            "descripcion (incluye altura de taco, altura de base y peso cuando el "
            "producto los tiene cargados) y cada variante con talle, color, precio, "
            "precio promocional y stock exacto. Usala despues de "
            "buscar_productos_tienda_nube, con el id del producto que interesa."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "product_id": {
                    "type": "string",
                    "description": "Id numerico del producto, obtenido de buscar_productos_tienda_nube.",
                }
            },
            "required": ["product_id"],
        },
    },
    {
        "name": "consultar_pedido",
        "description": (
            "Busca un pedido ya realizado por su numero (el que ve el cliente, no un "
            "id interno) y devuelve su estado de pago y de envio, el transportista y, "
            "si ya fue despachado, el codigo y el link de seguimiento. Si todavia no "
            "se despacho, lo dice explicito. Usala SIEMPRE que el cliente pregunte "
            "por el estado, el despacho o el seguimiento de una compra y te haya dado "
            "el numero de pedido (con o sin '#'). Si no te dio el numero, pedisselo."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "numero_pedido": {
                    "type": "string",
                    "description": "Numero de pedido que el cliente puede ver en su comprobante o email de confirmacion.",
                }
            },
            "required": ["numero_pedido"],
        },
    },
    {
        "name": "consultar_guia_talles",
        "description": (
            "Tabla de equivalencia de talles de una marca (Argentina, Brasil cuando "
            "aplica, y el largo del pie en centimetros para cada numero). Usala "
            "SIEMPRE que el cliente pregunte por talles de forma general: que talle "
            "le corresponde segun la medida de su pie, la diferencia entre el talle "
            "argentino y el brasilero de una marca, o si dude entre dos numeros. "
            "Esto es DISTINTO de preguntar si HAY STOCK de un talle puntual de un "
            "producto — para eso segui usando obtener_detalle_producto. Si el "
            "cliente no dijo la marca, primero pedisela o inferila del producto que "
            "esten viendo en la conversacion; no llames a esta herramienta sin marca."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "marca": {
                    "type": "string",
                    "description": "Marca del calzado (ej: Vizzano, Moleca, Piccadilly, Kidy).",
                }
            },
            "required": ["marca"],
        },
    },
    {
        "name": "escalar_a_humano",
        "description": (
            "Avisa a una persona del equipo AHORA de que este cliente necesita ayuda "
            "que vos no podes dar con certeza: una reserva, bloquear stock, "
            "coordinar un retiro o un pago por fuera de la web, un reclamo, o "
            "cualquier gestion puntual — inclusive si no usa ninguna palabra especial, "
            "con que la intencion sea clara alcanza (\"quiero hablar con una "
            "persona\", \"necesito que alguien me ayude con esto\", etc.). Esto NO "
            "corta la conversacion ni te calla: seguis respondiendo con normalidad "
            "todo lo demas que te pregunten, en este mensaje y en los que vengan "
            "despues. Es solo un aviso interno, en paralelo — no le esquives al "
            "cliente el resto de lo que te haya preguntado. No la uses para "
            "preguntas que si podes responder vos con las otras herramientas."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "motivo": {
                    "type": "string",
                    "description": (
                        "Resumen corto de por que hace falta un humano (ej: "
                        "'pide reservar un par', 'reclamo por un pedido', "
                        "'quiere coordinar un pago especial')."
                    ),
                }
            },
            "required": ["motivo"],
        },
    },
]

# Mapa nombre de herramienta -> funcion async que la implementa (todas en agent/tools.py).
# "escalar_a_humano" NO esta aca a proposito: a diferencia de estas (solo lectura,
# no necesitan saber quien pregunta), esa herramienta tiene que marcar al CLIENTE REAL
# como escalado, y el telefono no puede salir de lo que diga el modelo — sale del
# backend. Se maneja aparte, en el propio loop de generar_respuesta.
_HERRAMIENTAS = {
    "buscar_productos_tienda_nube": lambda i: buscar_productos_tienda_nube(i["consulta"], i.get("color"), i.get("talle")),
    "comparar_con_fotos_del_catalogo": lambda i: comparar_con_fotos_del_catalogo(i["consultas"]),
    "consultar_guia_talles": lambda i: consultar_guia_talles(i["marca"]),
    "obtener_detalle_producto": lambda i: obtener_detalle_producto(i["product_id"]),
    "consultar_pedido": lambda i: consultar_pedido(i["numero_pedido"], i.get("_telefono", "")),
}


def cargar_config_prompts() -> dict:
    """Lee toda la configuracion desde config/prompts.yaml."""
    try:
        with open("config/prompts.yaml", "r", encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except FileNotFoundError:
        logger.error("config/prompts.yaml no encontrado")
        return {}


def cargar_system_prompt() -> str:
    """
    El system prompt base, tal cual esta en config/prompts.yaml.

    Es el que trae el repo: sirve de default y de "version original" para el boton
    de restaurar en el panel. Para el prompt que de verdad se usa en cada respuesta,
    ver obtener_system_prompt_activo().
    """
    return cargar_config_prompts().get(
        "system_prompt", "Eres un asistente util. Responde siempre en espanol."
    )


async def _bloque_ejemplos() -> str:
    """
    Las respuestas del equipo que se eligieron como modelo, formateadas para sumarlas al
    system prompt. Vacio si no hay ninguna. Un fallo al leerlas nunca debe tumbar la
    respuesta: sin ejemplos el bot contesta igual, solo que sin ese estilo extra.
    """
    try:
        ejemplos = await listar_ejemplos()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No se pudieron leer los ejemplos del equipo: {e}")
        return ""
    if not ejemplos:
        return ""

    partes = [
        "\n\n## Ejemplos de cómo responde el equipo de PAMPA SHOP\n"
        "Son respuestas reales de personas del equipo, elegidas como modelo de tono y de forma "
        "de decir las cosas. Tomá el estilo: cómo saludan, qué tan cortas son, cómo cierran. "
        "NO copies datos puntuales (nombres, precios, stock, plazos, links): esos los consultás "
        "siempre con las herramientas, y tus reglas de arriba mandan por encima de estos ejemplos."
    ]
    for i, e in enumerate(ejemplos, start=1):
        partes.append(f"\nEjemplo {i}\n" + (f"Cliente: {e.pregunta}\n" if e.pregunta else "") + f"Equipo: {e.respuesta}")
    return "\n".join(partes)


async def _bloque_correcciones() -> str:
    """
    Las reglas que salieron de la revision nocturna y aprobo una persona desde el panel
    (seccion Mejoras). Van despues del prompt principal: son mas nuevas y, si algo choca,
    mandan ellas. Un fallo al leerlas nunca debe tumbar la respuesta.
    """
    try:
        reglas = await listar_mejoras(["aprobada"])
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No se pudieron leer las correcciones aprobadas: {e}")
        return ""
    reglas = [r for r in reversed(reglas) if r.tipo == "regla"]  # las mas viejas primero
    if not reglas:
        return ""
    return (
        "\n\n## Correcciones aprobadas por el equipo\n"
        "Salen de revisar charlas reales y las aprobó una persona del equipo. Valen igual que "
        "las reglas de arriba y, si alguna choca con algo de arriba, seguí la corrección.\n"
        + "\n".join(f"- {r.propuesta}" for r in reglas)
    )


CLAVE_TENDENCIAS = "guia_tendencias"
ARCHIVO_TENDENCIAS = "config/guia_tendencias.md"
MAX_TENDENCIAS = 12000  # se suma al prompt de CADA mensaje: que no crezca sin control


def guia_tendencias_base() -> str:
    """La guia del repo (config/guia_tendencias.md), la que vale si nadie la edito desde el panel."""
    try:
        with open(ARCHIVO_TENDENCIAS, encoding="utf-8") as f:
            return f.read().strip()
    except FileNotFoundError:
        return ""


async def obtener_guia_tendencias() -> str:
    """
    La guia de estilo y tendencias en uso: la editada desde el panel si existe (vacia =
    apagada a proposito), si no la del repo.
    """
    guardada = await obtener_config(CLAVE_TENDENCIAS)
    return (guardada if guardada is not None else guia_tendencias_base()).strip()


async def _bloque_tendencias() -> str:
    """La guia de tendencias formateada para el system prompt. Si falla, el bot sigue sin ella."""
    try:
        guia = await obtener_guia_tendencias()
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No se pudo leer la guia de tendencias: {e}")
        return ""
    if not guia:
        return ""
    return (
        "\n\n## Guía de estilo y tendencias de la temporada\n"
        "La armó el equipo de PAMPA SHOP para que asesores con criterio actual. Son "
        "tendencias, no stock: recomendá solo productos que devuelvan las herramientas, y "
        "si algo de esta guía choca con tus reglas de arriba, mandan las reglas. Usala con "
        "tus palabras, sin recitarla.\n\n" + guia[:MAX_TENDENCIAS]
    )


# ── Novedades ─────────────────────────────────────────────────────────────────
# Eventos, promos y avisos del momento (ej. "Noche de las Peatonales") que el equipo
# carga desde el panel. Se guardan como una lista JSON en la tabla de configuracion:
# [{"id", "titulo", "detalle", "hasta": "AAAA-MM-DD" | "", "activa": bool}].
# Al bot le llegan solo las activas y vigentes; pasada la fecha "hasta" deja de
# mencionarlas solo, sin que nadie tenga que acordarse de borrarlas.

CLAVE_NOVEDADES = "novedades"
MAX_NOVEDADES = 30
MAX_TITULO_NOVEDAD = 120
MAX_DETALLE_NOVEDAD = 2000
ZONA_ARGENTINA = timezone(timedelta(hours=-3))  # Argentina no tiene horario de verano

_DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
_MESES = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
          "septiembre", "octubre", "noviembre", "diciembre"]


def hoy_argentina() -> date:
    return datetime.now(ZONA_ARGENTINA).date()


def fecha_legible(d: date) -> str:
    """'jueves 10 de diciembre de 2026', para que el bot hable de fechas sin errarle al dia."""
    return f"{_DIAS[d.weekday()]} {d.day} de {_MESES[d.month - 1]} de {d.year}"


def novedad_vigente(novedad: dict, hoy: date | None = None) -> bool:
    """Activa y sin fecha de fin, o con fecha de fin de hoy en adelante."""
    if not novedad.get("activa", True):
        return False
    hasta = novedad.get("hasta") or ""
    if not hasta:
        return True
    try:
        return date.fromisoformat(hasta) >= (hoy or hoy_argentina())
    except ValueError:
        return True  # fecha rota: mejor mostrarla que perderla en silencio


async def obtener_novedades() -> list[dict]:
    """Todas las novedades guardadas (vigentes o no). Lista vacia si no hay o si el JSON esta roto."""
    guardado = await obtener_config(CLAVE_NOVEDADES)
    if not guardado:
        return []
    try:
        datos = json.loads(guardado)
    except json.JSONDecodeError:
        logger.warning("El JSON de novedades esta roto; se ignora")
        return []
    return [n for n in datos if isinstance(n, dict)] if isinstance(datos, list) else []


async def _bloque_novedades() -> str:
    """
    La fecha de hoy y las novedades vigentes, para el system prompt. La fecha va siempre:
    sin ella el bot no puede decir "este viernes" ni saber si algo ya paso.
    """
    hoy = hoy_argentina()
    bloque = f"\n\n## Fecha de hoy\nHoy es {fecha_legible(hoy)} (hora de Argentina)."
    try:
        vigentes = [n for n in await obtener_novedades() if novedad_vigente(n, hoy)]
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No se pudieron leer las novedades: {e}")
        return bloque
    if not vigentes:
        return bloque

    partes = [
        bloque,
        "\n\n## Novedades de PAMPA SHOP\n"
        "Las carga el equipo y son información vigente y confiable: eventos, promociones, "
        "horarios especiales y avisos del momento. Usalas para responder cuando el cliente "
        "pregunte por eso, y mencionalas vos cuando vengan al caso (por ejemplo si pregunta por "
        "horarios, descuentos o si conviene venir al local), con naturalidad y sin repetirlas en "
        "cada mensaje. No agregues datos que no estén escritos acá: si el cliente pregunta algo "
        "de una novedad que no figura, decile que lo consultás con el equipo. Precios y stock "
        "siempre salen de las herramientas, y si algo choca con tus reglas de arriba, mandan las reglas.",
    ]
    for n in vigentes:
        titulo = str(n.get("titulo", "")).strip()[:MAX_TITULO_NOVEDAD]
        detalle = str(n.get("detalle", "")).strip()[:MAX_DETALLE_NOVEDAD]
        linea = f"\n### {titulo}" if titulo else "\n###"
        hasta = n.get("hasta") or ""
        if hasta:
            try:
                linea += f" (vigente hasta el {fecha_legible(date.fromisoformat(hasta))})"
            except ValueError:
                pass
        partes.append(linea + ("\n" + detalle if detalle else ""))
    return "\n".join(partes)


async def obtener_system_prompt_activo() -> str:
    """
    El system prompt que se usa de verdad: el override guardado desde el panel si
    existe, si no el base del yaml.

    El override se guarda en la base (agent/memory.py: Configuracion) y no en el
    archivo, porque en produccion el filesystem del contenedor es efimero y un cambio
    solo en el archivo se perderia en el proximo redespliegue.
    """
    override = await obtener_config("system_prompt")
    return override if override else cargar_system_prompt()


def obtener_mensaje_error() -> str:
    """Que decirle al cliente cuando algo falla de nuestro lado."""
    return cargar_config_prompts().get(
        "error_message",
        "Lo siento, estoy teniendo problemas tecnicos. Por favor intenta de nuevo en unos minutos.",
    )


def obtener_mensaje_saturado() -> str:
    """
    Aviso para cuando Claude esta saturado (429). Se distingue del error generico a
    proposito: el cliente tiene que entender que su mensaje llego y que vale la pena
    esperar, no que algo se rompio.
    """
    config = cargar_config_prompts()
    return config.get(
        "saturado_message",
        "Perdón, estoy con muchas consultas en este momento. Dame un minutito y te respondo.",
    )


def obtener_mensaje_fallback() -> str:
    """Que decirle al cliente cuando no se entendio el mensaje."""
    return cargar_config_prompts().get(
        "fallback_message", "Disculpa, no entendi tu mensaje. Podrias reformularlo?"
    )


def obtener_mensaje_bienvenida() -> str:
    """
    Saludo fijo para el primerisimo mensaje de un numero nuevo (main.py lo dispara
    cuando el lead recien se crea). Es texto controlado, no lo redacta el modelo, para
    que los datos de contacto directo salgan siempre exactos.

    Los links de WhatsApp se arman en el momento con los numeros del .env: si alguno no
    esta configurado, esa linea queda con un aviso en vez de un link roto.
    """
    plantilla = cargar_config_prompts().get("bienvenida_primera_vez", "")
    if not plantilla:
        return ""

    def _link(env_var: str) -> str:
        numero = os.getenv(env_var, "").strip()
        return f"https://wa.me/{numero}" if numero else "(todavía no disponible)"

    return plantilla.format(
        link_minorista=_link("ESCALACION_WHATSAPP_NUMERO"),
        link_mayorista=_link("ESCALACION_WHATSAPP_MAYORISTA"),
    ).strip()


def obtener_mensaje_tipo_no_soportado(tipo: str) -> str:
    """
    Aviso para cuando el cliente manda algo que el agente todavia no puede leer:
    audio, video, documento, sticker, ubicacion, o una imagen que no se pudo descargar.

    Antes esos mensajes se descartaban en silencio (ver providers/meta.py) y el
    cliente se quedaba sin ninguna respuesta, ni siquiera un error: quedaba en
    "visto" sin saber que paso. Este mensaje reemplaza ese silencio.
    """
    nombres = {
        "image": "esa foto",
        "video": "videos",
        "audio": "audios",
        "document": "documentos",
        "sticker": "stickers",
        "location": "ubicaciones",
    }
    plantilla = cargar_config_prompts().get(
        "adjunto_no_soportado_message",
        "Perdón, no pude leer {tipo}. ¿Me contás con palabras qué necesitás? Así te ayudo igual.",
    )
    return plantilla.format(tipo=nombres.get(tipo, "ese tipo de archivo"))


def _limpiar_formato_whatsapp(texto: str) -> str:
    """
    Convierte el markdown tipo documento que el modelo insiste en usar (pese a que el
    prompt se lo pide explicitamente) al unico formato que WhatsApp interpreta de
    verdad. Es mas confiable arreglarlo aca que seguir puliendo el prompt: un cliente
    real no tiene por que ver un "**" o un "#" sueltos en el chat.
    """
    # "**negrita**" o "__negrita__" -> "*negrita*" (asterisco simple, el que WhatsApp
    # SI renderiza en negrita)
    texto = re.sub(r"\*\*(.+?)\*\*", r"*\1*", texto)
    texto = re.sub(r"__(.+?)__", r"*\1*", texto)
    # Titulos markdown ("# Titulo", "## Titulo") -> el texto solo, sin los numerales
    texto = re.sub(r"(?m)^#{1,6}\s*", "", texto)
    # Vinetas al principio de linea ("- Borcego $67.660", "* Borcego", "+ Borcego") ->
    # se borran. WhatsApp no las renderiza: al cliente le llega el guion literal. Ojo con
    # el orden: esto va DESPUES de la regla de negrita, porque un "*negrita*" al principio
    # de linea no es una vineta y no hay que tocarlo. Por eso se exige el espacio.
    texto = re.sub(r"(?m)^\s*[-*+]\s+", "", texto)
    # Listas numeradas ("1. Borcego") -> igual que arriba, se deja solo el texto.
    texto = re.sub(r"(?m)^\s*\d+[.)]\s+", "", texto)
    return texto.strip()


_VERBOS_SEGUNDA_PERSONA = {
    "mando": "me mandaste", "envio": "me enviaste", "paso": "me pasaste", "dijo": "me dijiste",
    "pidio": "me pediste", "pregunto": "me preguntaste", "escribio": "me escribiste",
}
_TERCERA_PERSONA = re.compile(r"\b(mand[oó]|envi[oó]|pas[oó]|dijo|pidi[oó]|pregunt[oó]|escribi[oó]) (?:el|la) client[ea]\b")


def _limpiar_texto_interno(texto: str) -> str:
    """
    Arregla lo que se le escapa al modelo de su trabajo interno y no tiene sentido para el
    cliente: etiquetas de las herramientas ("el candidato 8"), variables sin completar
    ("$precio") o hablar del cliente en tercera persona ("la foto que mando el cliente").
    Cada arreglo queda en el log, para revisarlo despues.
    """
    original = texto

    def segunda_persona(m: re.Match) -> str:
        verbo = m.group(1).lower().replace("ó", "o")
        return _VERBOS_SEGUNDA_PERSONA.get(verbo, m.group(0))

    texto = re.sub(r"\b(el|al|del) candidat[oa] (?:n[°º.]?\s*)?\d+\b", r"\1 modelo", texto, flags=re.I)
    texto = re.sub(r"\bcandidat[oa]s? (?:n[°º.]?\s*)?\d+\b", "modelo", texto, flags=re.I)
    texto = re.sub(r"\$\s?\{?precio\}?", "el precio", texto, flags=re.I)
    texto = re.sub(r"\{\{?[a-z_]+\}?\}", "", texto)
    texto = _TERCERA_PERSONA.sub(segunda_persona, texto)
    texto = re.sub(
        r"\b(?:te la|te lo|lo|la) reservo mentalmente\b",
        # "Lo tengo en cuenta" y no "te lo separo": el prompt le prohibe a Pampi
        # prometer reservas, que solo puede confirmar una persona del equipo.
        lambda m: "Lo tengo en cuenta" if m.group(0)[0].isupper() else "lo tengo en cuenta",
        texto,
        flags=re.I,
    )
    texto = re.sub(r"[ \t]{2,}", " ", texto)
    if texto != original:
        logger.warning(f"Se corrigio texto interno en la respuesta: {original[:300]!r}")
    return texto


def _extraer_texto(respuesta) -> str:
    """
    Junta el texto de la respuesta de Claude.

    Ojo: NO se puede hacer respuesta.content[0].text. La respuesta es una lista de
    bloques y el primero no siempre es texto (puede haber bloques de tool_use o de
    pensamiento antes). Hay que filtrar por tipo.
    """
    partes = [bloque.text for bloque in respuesta.content if bloque.type == "text"]
    return "\n".join(p for p in partes if p).strip()


# Tope de modelos distintos con fotos en una misma respuesta (3 fotos cada uno): si el
# cliente pide fotos de varios, mas de dos llenan el chat; del resto va el link.
_MAX_MODELOS_CON_FOTOS = 2


# Fotos ya mandadas a este cliente en este rato no se repiten (salvo que las pida de nuevo).
_VENTANA_FOTOS_REPETIDAS = timedelta(hours=3)


async def _preparar_fotos(product_id: str, acumuladas: list[dict], telefono: str = "", reenviar: bool = False) -> str:
    """
    Busca las fotos de un producto y las deja en 'acumuladas' para que main.py las mande
    despues del texto. Devuelve lo que el modelo tiene que saber: que se van a mandar, o
    por que no.
    """
    ya = {f["producto_id"] for f in acumuladas}
    if product_id in ya:
        return "Las fotos de ese producto ya se van a mandar en este mensaje."
    if len(ya) >= _MAX_MODELOS_CON_FOTOS:
        return (
            f"Ya se van a mandar fotos de {_MAX_MODELOS_CON_FOTOS} modelos en este mensaje: "
            "para los demas pasale solo el link y ofrecele las fotos de a un modelo."
        )

    encontradas = await fotos_de_producto(product_id)
    if isinstance(encontradas, str):
        return encontradas

    nombre, links = encontradas
    if telefono and not reenviar:
        try:
            ya_enviadas = await fotos_enviadas_desde(telefono, datetime.now(timezone.utc) - _VENTANA_FOTOS_REPETIDAS)
        except Exception as e:  # noqa: BLE001 - ante la duda, se mandan
            logger.warning(f"No se pudo revisar si las fotos ya se habian mandado: {e}")
            ya_enviadas = set()
        if links and all(link in ya_enviadas for link in links):
            return (
                f"Las fotos de '{nombre}' YA se le mandaron hace un rato en esta charla: no se "
                "mandan de nuevo. No digas que se las mandas. Si las queria ver de nuevo, volve a "
                "llamar con reenviar=true; si no, segui la charla (talle, link, como comprar)."
            )
    for i, link in enumerate(links):
        acumuladas.append({"producto_id": product_id, "url": link, "descripcion": nombre if i == 0 else ""})
    return (
        f"Listo: se le van a mandar {len(links)} fotos de '{nombre}' por WhatsApp, justo "
        "despues de tu mensaje. NO pegues links de las fotos ni digas que no podes "
        "mandarlas: avisale con naturalidad que se las mandas por aca (podes dejar tambien "
        "el link del producto)."
    )


async def _ejecutar_herramienta(
    nombre: str, entrada: dict, cache: dict | None = None
) -> str | list[dict]:
    """
    Ejecuta una herramienta pedida por el modelo y devuelve el resultado: texto, o una
    lista de bloques (texto + imagen) cuando la herramienta le muestra fotos al modelo.

    "cache" vive lo que dura UN mensaje del cliente y guarda lo que ya se consulto.
    El modelo tiende a repetir la misma busqueda con variantes ("moleca", "zapatilla
    moleca", "zapatilla Moleca 38"): cada repeticion es un turno mas contra la API, que
    suma latencia y costo. Si la llamada es identica a una anterior se devuelve lo
    guardado, sin pegarle de nuevo a Tienda Nube ni gastar el turno.
    """
    clave = (nombre, json.dumps(entrada, sort_keys=True))
    if cache is not None and clave in cache:
        logger.info(f"Herramienta {nombre} repetida con {entrada}: se usa el resultado cacheado")
        return cache[clave]

    funcion = _HERRAMIENTAS.get(nombre)
    if funcion is None:
        logger.warning(f"El modelo pidio una herramienta desconocida: {nombre}")
        return f"Herramienta '{nombre}' no existe."

    try:
        resultado = await funcion(entrada)
    except Exception as e:  # noqa: BLE001 — una herramienta rota no debe tirar la conversacion
        logger.exception(f"Error ejecutando la herramienta {nombre} con {entrada}: {e}")
        # El error NO se cachea: puede ser un problema pasajero de red con Tienda Nube.
        return "Hubo un error consultando esa informacion. Segui con lo que sepas o avisale al cliente."

    if cache is not None:
        cache[clave] = resultado
    return resultado


async def generar_respuesta(
    mensaje: str,
    historial: list[dict],
    telefono: str = "",
    imagen: dict | None = None,
) -> tuple[str, bool, dict | None]:
    """
    Genera una respuesta con Claude, usando herramientas de Tienda Nube si hace falta.

    Args:
        mensaje: el mensaje nuevo del cliente (puede venir vacio si solo mando una foto)
        historial: los mensajes anteriores, [{"role": "user"|"assistant", "content": "..."}]
        telefono: el numero del cliente. Solo lo usa la herramienta escalar_a_humano,
            para marcar la conversacion correcta como escalada — nunca sale de lo que
            diga el modelo. Vacio por default para no romper llamadas que no
            necesitan escalar (tests, por ejemplo), pero en produccion siempre viene.
        imagen: opcional, {"media_type": "image/jpeg", "data": "<base64 sin prefijo>"}.
            Claude ve imagenes de forma nativa: no hace falta describirla aparte, se
            manda junto con el texto en el mismo mensaje del usuario.

    Returns:
        (texto, es_respuesta_real, uso, fotos)

        "fotos" es la lista de fotos de producto que el modelo pidio mandar con
        enviar_fotos_producto: [{"url", "descripcion"}]. No se mandan desde aca: main.py
        las envia DESPUES del mensaje de texto, para que lleguen en orden.

        "es_respuesta_real" es False cuando lo que se devuelve es un aviso tecnico
        (error, saturacion o fallback) y no una respuesta del agente. main.py lo usa
        para no guardar esos avisos en el historial: si se guardaran, quedarian
        contaminando el contexto de todos los mensajes siguientes.

        "uso" es None salvo en una respuesta real exitosa: ahi trae
        {"modelo", "tokens_entrada", "tokens_salida", "tokens_cache", "pasos_herramientas",
        "costo_usd"} para que main.py lo persista (agent/memory.py: guardar_uso) y
        alimente el dashboard de metricas.
    """
    if not imagen and (not mensaje or len(mensaje.strip()) < 2):
        return obtener_mensaje_fallback(), False, None, []

    system_prompt = (
        await obtener_system_prompt_activo()
        + await _bloque_novedades()
        + await _bloque_tendencias()
        + await _bloque_correcciones()
        + await _bloque_ejemplos()
    )
    # La ficha del cliente va en un bloque aparte, DESPUES del cacheado: cambia de un
    # cliente a otro y, si fuera adentro, rompería la cache del prompt grande.
    bloques_system = [{"type": "text", "text": system_prompt, "cache_control": {"type": "ephemeral"}}]
    try:
        ficha_cliente = clientes.ficha(telefono, hoy_argentina()) if telefono else None
    except Exception as e:  # noqa: BLE001 - sin ficha el bot contesta igual
        logger.warning(f"No se pudo armar la ficha del cliente: {e}")
        ficha_cliente = None
    if ficha_cliente:
        bloques_system.append({"type": "text", "text": ficha_cliente})
    mensajes: list[dict] = [{"role": m["role"], "content": m["content"]} for m in historial]

    contenido_usuario: list[dict] = []
    if imagen:
        contenido_usuario.append(
            {
                "type": "image",
                "source": {
                    "type": "base64",
                    "media_type": imagen["media_type"],
                    "data": imagen["data"],
                },
            }
        )
    contenido_usuario.append(
        {"type": "text", "text": mensaje or "(el cliente mando esta imagen sin ningun texto)"}
    )
    mensajes.append({"role": "user", "content": contenido_usuario})

    async def _llamar(con_herramientas: bool = True):
        extra = {"tools": TOOLS} if con_herramientas else {}
        return await client.messages.create(
            model=MODELO,
            max_tokens=MAX_TOKENS,
            # El system prompt es grande y se repite en cada llamada de este mismo
            # mensaje (una por cada paso de herramientas) y de cada mensaje siguiente
            # del mismo cliente. Cachearlo hace que esas repeticiones salgan ~90% mas
            # baratas y no cuenten contra el limite de tokens por minuto.
            system=bloques_system,
            messages=mensajes,
            output_config={"effort": ESFUERZO} if ESFUERZO else {},
            **extra,
        )

    pasos = 0
    cache_herramientas: dict = {}
    # Texto que el modelo escribio JUNTO a una escalacion: ya es parte de lo que se le
    # dice al cliente (ver mas abajo). Se junta aca y se antepone a la respuesta final.
    texto_previo: list[str] = []
    # Fotos de producto que el modelo pidio mandar (ver enviar_fotos_producto): se
    # devuelven junto con la respuesta y las envia main.py despues del texto.
    fotos_a_enviar: list[dict] = []
    try:
        respuesta = await _llamar()

        # ── Ciclo de tool use ────────────────────────────────────────────
        # Mientras el modelo pida herramientas, las ejecutamos y le devolvemos el
        # resultado, hasta que conteste con texto o se llegue al tope de pasos.
        while respuesta.stop_reason == "tool_use" and pasos < MAX_PASOS_HERRAMIENTAS:
            pasos += 1
            mensajes.append({"role": "assistant", "content": respuesta.content})

            tool_use_blocks = [b for b in respuesta.content if b.type == "tool_use"]

            # Normalmente el texto que acompana a una herramienta de consulta es relleno
            # ("dejame buscar...") y se descarta: lo que vale es la respuesta final. Pero
            # cuando el turno es SOLO una escalacion, el modelo suele escribir ahi el
            # mensaje real para el cliente ("tu pedido todavia no salio...") y despues
            # cerrar con una frase corta. Descartarlo dejaba al cliente con el cierre
            # pelado ("ya avise al equipo") y sin el dato que habia preguntado.
            if tool_use_blocks and all(tc.name == "escalar_a_humano" for tc in tool_use_blocks):
                previo = _extraer_texto(respuesta)
                if previo:
                    texto_previo.append(previo)

            resultados = []
            for tc in tool_use_blocks:
                logger.info(f"El modelo pidio la herramienta {tc.name} con {tc.input}")

                if tc.name == "escalar_a_humano":
                    # A proposito NO corta la conversacion: avisa a una persona y
                    # marca la conversacion (efectos reales, iguales a siempre), pero
                    # el resultado vuelve como un tool_result mas, para que Claude
                    # siga el mismo turno y conteste todo lo demas que le hayan
                    # preguntado en el mismo mensaje. Cortar ahi seria exactamente
                    # el "esquivar la pregunta" que no queremos: si alguien pide "che,
                    # me reservas este par y de paso decime el precio del otro", tiene
                    # que llevarse las dos cosas, no un mensaje fijo que ignora la
                    # segunda pregunta.
                    motivo = tc.input.get("motivo", "")
                    await escalar_desde_agente(telefono, motivo, mensaje)
                    resultado = (
                        "Listo, ya se avisó a una persona del equipo sobre esto — no "
                        "hace falta llamar de nuevo a esta herramienta por el mismo "
                        "motivo en este mensaje. Si el cliente preguntó otra cosa en "
                        "el mismo mensaje que vos sí podés responder con las otras "
                        "herramientas, respondésela con naturalidad en el mismo turno. "
                        "Si antes de llamar a esta herramienta ya le escribiste al cliente "
                        "la respuesta a lo que preguntó, ese texto SE LE VA A MOSTRAR igual: "
                        "no lo repitas ni vuelvas a decir que avisaste al equipo; cerrá con "
                        "una frase corta o con la respuesta a lo que falte. "
                        "Al mencionar que alguien lo va a contactar, no prometas un "
                        "tiempo exacto ni des un número de teléfono."
                    )
                    resultados.append({"type": "tool_result", "tool_use_id": tc.id, "content": resultado})
                    continue

                if tc.name == "enviar_fotos_producto":
                    # Igual que escalar_a_humano, no va en _HERRAMIENTAS porque tiene estado:
                    # acumula las fotos que main.py va a mandar despues del texto.
                    resultado = await _preparar_fotos(
                        str(tc.input.get("product_id", "")),
                        fotos_a_enviar,
                        telefono=telefono,
                        reenviar=bool(tc.input.get("reenviar")),
                    )
                    resultados.append({"type": "tool_result", "tool_use_id": tc.id, "content": resultado})
                    continue

                # tc.input ya llega como dict: a diferencia del formato estilo OpenAI,
                # Claude no manda los argumentos como un string JSON para parsear.
                entrada = tc.input
                if tc.name == "consultar_pedido":
                    # El telefono lo pone el backend, nunca el modelo: decide si se le
                    # pueden mostrar los datos de envio del pedido (ver consultar_pedido).
                    entrada = {**tc.input, "_telefono": telefono}
                resultado = await _ejecutar_herramienta(tc.name, entrada, cache_herramientas)
                resultados.append({"type": "tool_result", "tool_use_id": tc.id, "content": resultado})
            mensajes.append({"role": "user", "content": resultados})

            respuesta = await _llamar()

        if respuesta.stop_reason == "tool_use":
            # Se agotaron los pasos y el modelo seguia pidiendo herramientas. Antes esto
            # caia en el fallback ("no llegue a entender bien eso") y el cliente perdia
            # todo lo que ya se habia averiguado. En vez de eso se responden los tool_use
            # pendientes con un aviso y se pide una ultima respuesta SIN herramientas:
            # ya no puede pedir mas y tiene que redactar con lo que junto hasta aca.
            logger.warning(
                f"Se llego al tope de {MAX_PASOS_HERRAMIENTAS} pasos de herramientas: "
                "se pide el cierre sin herramientas"
            )
            mensajes.append({"role": "assistant", "content": respuesta.content})
            tool_use_blocks = [b for b in respuesta.content if b.type == "tool_use"]
            resultados = [
                {
                    "type": "tool_result",
                    "tool_use_id": tc.id,
                    "content": (
                        "No podes pedir mas herramientas. Contestale al cliente ahora "
                        "con la informacion que ya tenes. Si algo quedo sin averiguar, "
                        "decilo con naturalidad y ofrece averiguarlo, pero nunca lo inventes."
                    ),
                }
                for tc in tool_use_blocks
            ]
            mensajes.append({"role": "user", "content": resultados})
            respuesta = await _llamar(con_herramientas=False)

    except anthropic.RateLimitError as e:
        # Un 429 significa que la cuenta se paso del limite de requests o tokens por
        # minuto. El SDK ya reintenta con espera, asi que si igual llego hasta aca es
        # que sigue saturado: no tiene sentido hacer esperar mas al cliente en silencio.
        logger.error(f"Rate limit de Anthropic ({MODELO}): {e}")
        return obtener_mensaje_saturado(), False, None, []
    except Exception as e:  # noqa: BLE001
        logger.error(f"Error llamando a Claude: {e}")
        return obtener_mensaje_error(), False, None, []

    if respuesta.stop_reason == "max_tokens":
        logger.warning(
            f"La respuesta se corto por llegar al tope de {MAX_TOKENS} tokens. "
            "Si pasa seguido, sube ANTHROPIC_MAX_TOKENS o acorta el system prompt."
        )

    partes_texto = [p for p in (*texto_previo, _extraer_texto(respuesta)) if p]
    texto = _limpiar_texto_interno(_limpiar_formato_whatsapp("\n\n".join(partes_texto)))
    if not texto:
        logger.warning("El modelo devolvio una respuesta sin texto")
        return obtener_mensaje_fallback(), False, None, []

    uso_api = respuesta.usage
    tokens_cache = getattr(uso_api, "cache_read_input_tokens", 0) or 0
    costo = _calcular_costo(MODELO, uso_api.input_tokens, uso_api.output_tokens)
    logger.info(
        f"Respuesta generada con {MODELO} "
        f"({uso_api.input_tokens} in / {uso_api.output_tokens} out, "
        f"{tokens_cache} de cache, {pasos} pasos de herramientas, ~${costo:.4f})"
    )
    uso = {
        "modelo": MODELO,
        "tokens_entrada": uso_api.input_tokens,
        "tokens_salida": uso_api.output_tokens,
        "tokens_cache": tokens_cache,
        "pasos_herramientas": pasos,
        "costo_usd": costo,
    }
    return texto, True, uso, fotos_a_enviar
