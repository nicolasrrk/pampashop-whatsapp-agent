# agent/revision.py — Revision nocturna de las charlas de Pampi
"""
Cada noche (23:30, hora de Argentina) Claude lee las charlas del dia junto con el prompt
de Pampi y propone mejoras concretas. Nada se aplica solo: cada propuesta queda en la
seccion "Mejoras" del panel hasta que una persona la aprueba o la descarta.

- "regla": cambia como responde Pampi. Aprobada, va al prompt en el bloque
  "Correcciones aprobadas" (brain._bloque_correcciones).
- "tarea": algo que tiene que hacer el equipo (cargar un dato en Tienda Nube, definir
  una politica, contestar mas rapido).

A Claude no se le mandan telefonos ni nombres: cada charla va numerada y la
correspondencia con el telefono queda de este lado.
"""

import asyncio
import json
import logging
import os
from datetime import date, datetime, time, timedelta, timezone

from sqlalchemy import select

from agent import clientes
from agent.embudo import PAGOS_DE_VENTA
from agent.memory import (
    ZONA_ARGENTINA,
    Escalacion,
    Mensaje,
    async_session,
    guardar_config,
    guardar_mejoras,
    listar_mejoras,
    mejoras_recientes,
    obtener_config,
)

logger = logging.getLogger("agentkit")

MODELO = os.getenv("REVISION_MODELO") or "claude-opus-5"
HORA_REVISION = time(23, 30)
CLAVE_ULTIMA = "revision_nocturna"  # la ultima corrida (automatica o manual), para el panel
CLAVE_PROGRAMADA = "revision_nocturna_dia"  # ultimo dia revisado por la corrida automatica
MAX_CHARLAS = 60
MAX_MEJORAS = 8
MENSAJES_DE_CONTEXTO = 6  # mensajes anteriores al dia, para entender de que venia la charla
INTERVALO_SEGUNDOS = 10 * 60

_en_curso = asyncio.Lock()

ESQUEMA = {
    "type": "object",
    "properties": {
        "resumen": {"type": "string"},
        "mejoras": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "tipo": {"type": "string", "enum": ["regla", "tarea"]},
                    "gravedad": {"type": "string", "enum": ["alta", "media", "baja"]},
                    "titulo": {"type": "string"},
                    "problema": {"type": "string"},
                    "propuesta": {"type": "string"},
                    "charlas": {"type": "array", "items": {"type": "integer"}},
                },
                "required": ["tipo", "gravedad", "titulo", "problema", "propuesta", "charlas"],
                "additionalProperties": False,
            },
        },
    },
    "required": ["resumen", "mejoras"],
    "additionalProperties": False,
}

INSTRUCCIONES = f"""Sos el supervisor de ventas de PAMPA SHOP, una zapatería de Resistencia (Chaco) que
vende por WhatsApp con un asistente de IA llamado Pampi. Cada noche revisás las charlas
del día para que Pampi venda más y se equivoque menos.

Vas a recibir el prompt con el que trabaja Pampi, las correcciones que el equipo ya
aprobó, lo que ya se propuso en los últimos días y las charlas del día ("Cliente",
"Pampi" y "Equipo", que es una persona del local).

Buscá, con evidencia en las charlas:
- Errores de Pampi: datos mal dados, reglas del prompt que no cumplió, texto interno o
  raro que le llegó al cliente, insistir contra lo que dice el cliente, no contestar lo
  que preguntó.
- Ventas que se enfriaron: cliente interesado que no recibió link, talle o un cierre
  claro; derivaciones sin respuesta del equipo durante mucho tiempo.
- Datos que faltan: preguntas que Pampi no pudo responder porque el dato no está
  cargado (medidas, material, políticas).

Para cada problema que valga la pena, proponé UNA mejora:
- tipo "regla" si hay que cambiar cómo responde Pampi. La propuesta es el texto exacto
  de la regla: dirigida a Pampi ("vos"), en español rioplatense, de 1 a 4 líneas,
  general (que sirva para cualquier cliente, sin nombres ni datos de nadie). Si el
  prompt ya lo dice y Pampi no lo cumplió, proponé un refuerzo solo si es importante, y
  decilo en el problema.
- tipo "tarea" si el arreglo no depende de Pampi: cargar un dato en Tienda Nube, que el
  equipo defina una política, que el equipo conteste más rápido. Nunca inventes una
  política, un precio, un plazo o un dato: si una regla necesitaría un dato que no está
  confirmado, es una tarea para que el equipo lo defina.
- "problema": qué pasó, en 1 a 3 líneas, citando entre comillas lo que dijo Pampi o el
  cliente. "charlas": los números de charla donde se vio.
- "titulo": corto, de 3 a 8 palabras.
- "gravedad": alta si costó o puede costar ventas o enojó a un cliente; media si
  confundió; baja si es de forma.

Las charlas pueden ser de antes de un cambio en el prompt: compará siempre con el
prompt ACTUAL. Si el prompt actual ya resuelve el problema, no lo propongas, y ninguna
regla puede contradecir lo que dice el prompt actual (si creés que el prompt está mal,
proponelo como tarea para que el equipo lo revise). Un mensaje que termina en
"[…recortado para la revisión]" lo recorté yo: no es un error de Pampi.
No juzgues los mensajes del equipo (solo su demora en contestar). No repitas lo que ya
está en las correcciones aprobadas ni lo ya propuesto o descartado en los últimos días.
Máximo {MAX_MEJORAS} mejoras, de la de más impacto a la de menos. Si el día salió bien,
devolvé la lista vacía: mejor ninguna propuesta que una floja.

"resumen": 2 o 3 líneas en español sobre cómo fue el día (cuántas charlas, si hubo
ventas, el problema principal o que salió bien)."""


def _rango_utc(dia: date) -> tuple[datetime, datetime]:
    inicio = datetime.combine(dia, time(0), ZONA_ARGENTINA).astimezone(timezone.utc)
    return inicio, inicio + timedelta(days=1)


def _hora(momento: datetime) -> str:
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(ZONA_ARGENTINA).strftime("%H:%M")


def _quien(m: Mensaje) -> str:
    remitente = m.remitente or ("cliente" if m.role == "user" else "bot")
    return {"cliente": "Cliente", "bot": "Pampi", "humano": "Equipo"}.get(remitente, remitente)


async def charlas_del_dia(dia: date) -> list[dict]:
    """Las charlas en las que el cliente escribio ese dia, con un poco de contexto previo."""
    inicio, fin = _rango_utc(dia)
    async with async_session() as session:
        del_dia = (
            await session.execute(
                select(Mensaje)
                .where(Mensaje.timestamp >= inicio, Mensaje.timestamp < fin)
                .order_by(Mensaje.telefono, Mensaje.timestamp, Mensaje.id)
            )
        ).scalars().all()
        por_telefono: dict[str, list[Mensaje]] = {}
        for m in del_dia:
            por_telefono.setdefault(m.telefono, []).append(m)
        # Solo las que tuvieron un mensaje del cliente ese dia (no un aviso suelto del equipo).
        por_telefono = {t: ms for t, ms in por_telefono.items() if any(m.role == "user" for m in ms)}
        # Si hay muchas, las de mas movimiento primero.
        telefonos = sorted(por_telefono, key=lambda t: -len(por_telefono[t]))[:MAX_CHARLAS]

        charlas = []
        for tel in telefonos:
            previos = (
                await session.execute(
                    select(Mensaje)
                    .where(Mensaje.telefono == tel, Mensaje.timestamp < inicio)
                    .order_by(Mensaje.timestamp.desc(), Mensaje.id.desc())
                    .limit(MENSAJES_DE_CONTEXTO)
                )
            ).scalars().all()
            derivaciones = (
                await session.execute(
                    select(Escalacion.motivo).where(
                        Escalacion.telefono == tel, Escalacion.creado_en >= inicio, Escalacion.creado_en < fin
                    )
                )
            ).scalars().all()
            compras = []
            for p in clientes.pedidos_de(tel):
                creado = p.get("creado") or ""
                try:
                    momento = datetime.fromisoformat(creado.replace("Z", "+00:00"))
                except ValueError:
                    continue
                if inicio <= momento < fin + timedelta(days=1) and p.get("pago") in PAGOS_DE_VENTA:
                    compras.append(f"#{p.get('numero')}")
            charlas.append(
                {
                    "telefono": tel,
                    "previos": list(reversed(previos)),
                    "mensajes": por_telefono[tel],
                    "derivaciones": list(derivaciones),
                    "compras": compras,
                }
            )
    return charlas


def _texto(contenido: str, limite: int) -> str:
    contenido = contenido or ""
    return contenido if len(contenido) <= limite else contenido[:limite] + " […recortado para la revisión]"


def _texto_charla(n: int, c: dict) -> str:
    cabecera = f"### Charla {n}"
    if c["compras"]:
        cabecera += f" · COMPRÓ (pedido pagado {', '.join(c['compras'])})"
    if c["derivaciones"]:
        cabecera += " · derivada al equipo: " + " | ".join(f'"{d[:150]}"' for d in c["derivaciones"])
    lineas = [cabecera]
    if c["previos"]:
        lineas.append("(antes de hoy)")
        lineas += [f"[{_hora(m.timestamp)}] {_quien(m)}: {_texto(m.content, 600)}" for m in c["previos"]]
        lineas.append("(hoy)")
    lineas += [f"[{_hora(m.timestamp)}] {_quien(m)}: {_texto(m.content, 2500)}" for m in c["mensajes"]]
    return "\n".join(lineas)


async def revisar_dia(dia: date) -> dict:
    """Revisa las charlas de ese dia, guarda las propuestas y devuelve el resumen de la corrida."""
    from agent.brain import _calcular_costo, client, obtener_system_prompt_activo

    async with _en_curso:
        charlas = await charlas_del_dia(dia)
        info = {"fecha": dia.isoformat(), "charlas": len(charlas), "mejoras": 0, "costo_usd": 0.0,
                "modelo": MODELO, "creado": datetime.now(timezone.utc).isoformat(), "error": None}
        if not charlas:
            info["resumen"] = "No hubo charlas con clientes ese día."
            await guardar_config(CLAVE_ULTIMA, json.dumps(info))
            return info

        aprobadas = await listar_mejoras(["aprobada"])
        recientes = await mejoras_recientes(30)
        contexto = [
            "<prompt_de_pampi>\n" + await obtener_system_prompt_activo() + "\n</prompt_de_pampi>",
            "<correcciones_aprobadas>\n"
            + ("\n".join(f"- {m.propuesta}" for m in aprobadas) or "(ninguna)")
            + "\n</correcciones_aprobadas>",
            "<ya_propuesto_ultimos_30_dias>\n"
            + ("\n".join(f"- [{m.estado}] {m.titulo}" for m in recientes) or "(nada)")
            + "\n</ya_propuesto_ultimos_30_dias>",
            f"<charlas_del_dia fecha=\"{dia.strftime('%d/%m/%Y')}\">\n"
            + "\n\n".join(_texto_charla(i, c) for i, c in enumerate(charlas, start=1))
            + "\n</charlas_del_dia>",
        ]
        try:
            async with client.messages.stream(
                model=MODELO,
                max_tokens=16000,
                thinking={"type": "adaptive"},
                system=INSTRUCCIONES,
                messages=[{"role": "user", "content": "\n\n".join(contexto)}],
                output_config={"format": {"type": "json_schema", "schema": ESQUEMA}},
            ) as stream:
                respuesta = await stream.get_final_message()
            if respuesta.stop_reason in ("max_tokens", "refusal"):
                raise RuntimeError(f"La revisión no terminó ({respuesta.stop_reason})")
            texto = "".join(b.text for b in respuesta.content if b.type == "text")
            datos = json.loads(texto)
        except Exception as e:  # noqa: BLE001 — se registra y se ve en el panel
            logger.exception("Fallo la revision nocturna")
            info["error"] = str(e)[:300]
            info["resumen"] = "La revisión falló. Se puede reintentar con «Revisar ahora»."
            await guardar_config(CLAVE_ULTIMA, json.dumps(info))
            return info

        uso = respuesta.usage
        info["costo_usd"] = round(_calcular_costo(MODELO, uso.input_tokens, uso.output_tokens), 4)
        info["tokens"] = {"entrada": uso.input_tokens, "salida": uso.output_tokens}
        info["resumen"] = datos.get("resumen", "").strip()

        mejoras = []
        for m in datos.get("mejoras", [])[:MAX_MEJORAS]:
            telefonos = [charlas[n - 1]["telefono"] for n in m.get("charlas", []) if 1 <= n <= len(charlas)]
            if not m.get("titulo") or not m.get("propuesta"):
                continue
            mejoras.append({**m, "telefonos": list(dict.fromkeys(telefonos))})
        info["mejoras"] = await guardar_mejoras(dia.isoformat(), mejoras)
        await guardar_config(CLAVE_ULTIMA, json.dumps(info))
        logger.info(f"Revision nocturna {dia}: {len(charlas)} charlas, {info['mejoras']} mejoras, US$ {info['costo_usd']}")
        return info


async def ultima_revision() -> dict | None:
    guardada = await obtener_config(CLAVE_ULTIMA)
    return json.loads(guardada) if guardada else None


def en_curso() -> bool:
    return _en_curso.locked()


def _dia_a_revisar(momento: datetime) -> date:
    """Despues de las 23:30 se revisa hoy; antes, ayer (por si el servidor estaba caido)."""
    local = momento.astimezone(ZONA_ARGENTINA)
    return local.date() if local.time() >= HORA_REVISION else local.date() - timedelta(days=1)


async def mantener_activo() -> None:
    while True:
        try:
            dia = _dia_a_revisar(datetime.now(timezone.utc))
            # Marca propia de la corrida automatica: un "Revisar ahora" a la tarde no la
            # saltea. Se marca aunque falle, para no reintentar (y gastar) cada 10 min:
            # el error queda a la vista en el panel y se puede reintentar a mano.
            if (await obtener_config(CLAVE_PROGRAMADA) or "") < dia.isoformat():
                await revisar_dia(dia)
                await guardar_config(CLAVE_PROGRAMADA, dia.isoformat())
        except Exception:  # noqa: BLE001 — un error aca no debe frenar el resto del bot
            logger.exception("Fallo la tarea de revision nocturna")
        await asyncio.sleep(INTERVALO_SEGUNDOS)
