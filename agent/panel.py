# agent/panel.py — Panel web para ver y aprobar lo que contesta el agente

"""
Panel servido por el mismo FastAPI del bot.

Se sirve desde aca y no desde una app aparte por una razon concreta: la base es
SQLite adentro del volumen de Railway, y ese archivo no lo puede abrir ningun otro
servicio. Un front separado tendria que pedirle los datos igual a este proceso, asi
que se ahorra el deploy, el CORS y el token entre servicios.

Muestra conversaciones, leads y escalados, y permite aprobar o descartar los
borradores cuando MODO_ENVIO=borrador. Aprobar SI envia un WhatsApp real: es la misma
operacion que scripts/bandeja.py, con los mismos pasos y en el mismo orden.
"""

import asyncio
import json
import logging
import os
import unicodedata
import uuid
from datetime import date, datetime, timezone

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import HTMLResponse, Response

from agent import clientes, embudo, revision
from agent.brain import cargar_system_prompt
from agent.envio_fotos import enviar_fotos, nota_de_fotos
from agent.informes import resumen_a_xlsx, texto_resumen
from agent.memory import (
    alternar_bot,
    borrar_config,
    guardar_config,
    borrar_ejemplo,
    guardar_ejemplo,
    guardar_mensaje,
    guardar_nombre_manual,
    listar_borradores_pendientes,
    listar_ejemplos,
    listar_leads,
    marcar_borrador,
    mensaje_cliente_previo,
    MAX_EJEMPLOS,
    MAX_REGLAS_APROBADAS,
    listar_mejoras,
    mejora_a_dict,
    resolver_mejora,
    nombre_para_mostrar,
    obtener_config,
    obtener_conversacion_completa,
    obtener_imagen,
    obtener_mensaje,
    obtener_metricas,
    obtener_nombres,
    obtener_resumen_semanal,
    resolver_escalado,
    semanas_disponibles,
    lunes_de_la_semana,
    ZONA_ARGENTINA,
)

logger = logging.getLogger("agentkit")

# Sin token no hay panel. Son conversaciones de clientes reales en una URL publica:
# si la variable no esta configurada, el panel devuelve 404 y no se expone nada. Es
# a proposito que falle cerrado y no que quede abierto "hasta que lo configuren".
PANEL_TOKEN = os.getenv("PANEL_TOKEN", "")

router = APIRouter(prefix="/panel", tags=["panel"])


def _verificar(request: Request) -> None:
    """
    El token puede venir por querystring (?token=...) o por cookie.

    La cookie existe para no arrastrar el token en la URL de cada llamada del panel
    una vez que entraste: la pagina lo guarda al cargar y las consultas siguientes
    viajan con ella.
    """
    if not PANEL_TOKEN:
        raise HTTPException(status_code=404, detail="Not Found")

    recibido = request.query_params.get("token") or request.cookies.get("panel_token") or ""
    if recibido != PANEL_TOKEN:
        raise HTTPException(status_code=401, detail="Token invalido")


# ── Datos ────────────────────────────────────────────────────────────────────


MAX_RESULTADOS_BUSQUEDA = 200


def _sin_acentos(texto: str) -> str:
    """Minusculas y sin tildes, para que "maria" encuentre a "María"."""
    descompuesto = unicodedata.normalize("NFD", (texto or "").lower())
    return "".join(c for c in descompuesto if not unicodedata.combining(c))


def _palabras_de(busqueda: str) -> list[str]:
    """
    Lo que se escribio en el buscador, partido en palabras. Si es solo un telefono
    ("+54 9 362 412-3456", "(362) 4123456") va como UN numero continuo, para no
    encontrar telefonos que tengan esos pedazos sueltos en cualquier orden.
    """
    texto = _sin_acentos(busqueda).strip()
    if texto and all(c.isdigit() or c in " +-()." for c in texto) and any(c.isdigit() for c in texto):
        return ["".join(c for c in texto if c.isdigit())]
    return texto.split()


def _coincide(lead, palabras: list[str]) -> bool:
    """
    Cada palabra buscada tiene que aparecer en algun nombre del contacto (el puesto a
    mano, el de Tienda Nube o el de WhatsApp). Las palabras que son numeros se buscan
    en los digitos del telefono ("Juan 4567" = un Juan cuyo telefono tiene 4567).
    """
    nombres = _sin_acentos(" ".join([
        lead.nombre_manual or "",
        clientes.nombre_tiendanube(lead.telefono),
        lead.nombre_whatsapp or "",
    ]))
    digitos_tel = "".join(c for c in lead.telefono if c.isdigit())
    for palabra in palabras:
        if palabra.isdigit():
            if palabra not in digitos_tel:
                return False
        elif palabra not in nombres:
            return False
    return True


def _dia_argentino(momento: datetime | None) -> str:
    """AAAA-MM-DD en hora argentina. SQLite devuelve la hora UTC sin zona."""
    if momento is None:
        return ""
    if momento.tzinfo is None:
        momento = momento.replace(tzinfo=timezone.utc)
    return momento.astimezone(ZONA_ARGENTINA).date().isoformat()


@router.get("/datos/leads")
async def datos_leads(
    request: Request,
    limite: int = Query(50, ge=1, le=200),
    q: str = Query("", max_length=100),
    desde: str = Query("", max_length=10),
    hasta: str = Query("", max_length=10),
):
    """
    Lista de contactos, del que escribio mas recientemente al mas viejo.

    Sin filtros trae los ultimos `limite`. Con busqueda (q) o rango de fechas (desde /
    hasta, dias AAAA-MM-DD en hora argentina) recorre TODOS los contactos guardados, no
    solo los recientes: si no, un cliente que escribio hace dos meses nunca aparece.
    """
    _verificar(request)
    palabras = _palabras_de(q)
    if palabras or desde or hasta:
        leads = []
        for lead in await listar_leads(limite=1_000_000):
            dia = _dia_argentino(lead.actualizado_en)
            if (desde and dia < desde) or (hasta and dia > hasta):
                continue
            if palabras and not _coincide(lead, palabras):
                continue
            leads.append(lead)
            if len(leads) >= MAX_RESULTADOS_BUSQUEDA:
                break
    else:
        leads = await listar_leads(limite=limite)
    return [
        {
            "telefono": lead.telefono,
            "ultimo_mensaje": lead.ultimo_mensaje,
            "veces_contactado": lead.veces_contactado,
            "escalado": lead.escalado,
            "bot_activo": lead.bot_activo,
            "nombre": nombre_para_mostrar(lead.nombre_manual, lead.nombre_whatsapp, lead.telefono),
            "nombre_manual": lead.nombre_manual or "",
            "actualizado_en": lead.actualizado_en.isoformat() if lead.actualizado_en else None,
            "cliente": clientes.etiqueta(lead.telefono),
        }
        for lead in leads
    ]


@router.get("/datos/ventas")
async def datos_ventas(request: Request, dias: int = Query(30, ge=1, le=120)):
    """Embudo de WhatsApp, ventas atribuidas y contactos para recontactar (ver agent/embudo.py)."""
    _verificar(request)
    return await embudo.calcular(dias)


@router.get("/datos/conversacion/{telefono}")
async def datos_conversacion(telefono: str, request: Request):
    """La conversacion completa con un cliente."""
    _verificar(request)
    return await obtener_conversacion_completa(telefono)


@router.get("/imagen/{imagen_id}")
async def imagen(imagen_id: int, request: Request):
    """
    Una foto que mando un cliente. Lleva el mismo control de acceso que el resto del
    panel: el <img> del navegador manda la cookie solo, asi que no hace falta pasar el
    token en cada URL (y no queda una foto de un cliente accesible a cualquiera).
    """
    _verificar(request)
    encontrada = await obtener_imagen(imagen_id)
    if encontrada is None:
        raise HTTPException(status_code=404, detail="Esa imagen no existe")
    media_type, datos = encontrada
    # "private": que la guarde el navegador de quien la ve, pero nunca un cache compartido.
    return Response(content=datos, media_type=media_type, headers={"Cache-Control": "private, max-age=86400"})


@router.get("/datos/metricas")
async def datos_metricas(request: Request):
    """Todo lo que pinta el dashboard: mensajes, escalados, leads y consumo de Claude."""
    _verificar(request)
    return await obtener_metricas()


def _lunes_pedido(semana: str | None) -> date:
    """El lunes de la semana pedida (cualquier dia de esa semana sirve); sin dato, la semana en curso."""
    if not semana:
        return lunes_de_la_semana(datetime.now(ZONA_ARGENTINA).date())
    try:
        return lunes_de_la_semana(date.fromisoformat(semana))
    except ValueError:
        raise HTTPException(status_code=400, detail="La semana tiene que ser una fecha AAAA-MM-DD")


@router.get("/datos/resumen-semanal")
async def datos_resumen_semanal(request: Request, semana: str | None = Query(None)):
    """Personas atendidas por la IA y derivadas a una persona en una semana (lunes a domingo)."""
    _verificar(request)
    resumen = await obtener_resumen_semanal(_lunes_pedido(semana))
    return {**resumen, "texto": texto_resumen(resumen), "semanas": semanas_disponibles()}


@router.get("/descargar/resumen-semanal")
async def descargar_resumen_semanal(request: Request, semana: str | None = Query(None)):
    """El mismo resumen como archivo Excel."""
    _verificar(request)
    resumen = await obtener_resumen_semanal(_lunes_pedido(semana))
    return Response(
        content=resumen_a_xlsx(resumen),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="resumen-semanal-{resumen["desde"]}.xlsx"'},
    )


@router.get("/datos/prompt")
async def datos_prompt(request: Request):
    """
    El prompt que hoy esta en uso (override guardado desde el panel, o el base del
    repo si nadie lo toco nunca) junto con el base, para que el panel pueda mostrar
    si esta personalizado y ofrecer "restaurar el original".
    """
    _verificar(request)
    base = cargar_system_prompt()
    override = await obtener_config("system_prompt")
    return {
        "prompt": override if override else base,
        "personalizado": bool(override) and override != base,
    }


@router.get("/datos/borradores")
async def datos_borradores(request: Request):
    """Las respuestas redactadas que estan esperando aprobacion."""
    _verificar(request)
    borradores = await listar_borradores_pendientes()
    nombres = await obtener_nombres([b.telefono for b in borradores])
    return [
        {
            "id": b.id,
            "telefono": b.telefono,
            "nombre": nombres.get(b.telefono, ""),
            "mensaje_cliente": b.mensaje_cliente,
            "imagen_id": json.loads(b.contexto_json or "{}").get("imagen_id"),
            "respuesta": b.respuesta,
            "creado_en": b.creado_en.isoformat() if b.creado_en else None,
        }
        for b in borradores
    ]


# ── Acciones ─────────────────────────────────────────────────────────────────


@router.post("/accion/borrador/{borrador_id}")
async def accion_borrador(
    borrador_id: int,
    request: Request,
    cuerpo: dict = Body(default={}),
):
    """
    Aprueba (y envia) o descarta un borrador.

    Es la misma secuencia que scripts/bandeja.py, y el orden importa: primero se
    intenta enviar y recien si Meta lo acepta se marca como aprobado y se guarda en
    el historial. Si se marcara antes, un envio fallido dejaria el borrador cerrado
    sin que al cliente le haya llegado nada, y nadie se enteraria.
    """
    _verificar(request)

    accion = (cuerpo.get("accion") or "").strip().lower()
    if accion not in ("aprobar", "descartar"):
        raise HTTPException(status_code=400, detail="Accion invalida")

    pendientes = {b.id: b for b in await listar_borradores_pendientes()}
    borrador = pendientes.get(borrador_id)
    if borrador is None:
        # Ya lo resolvio otro (la Console, otra pestana del panel) o no existe.
        raise HTTPException(status_code=404, detail="Ese borrador ya no esta pendiente")

    if accion == "descartar":
        await marcar_borrador(borrador_id, "descartado")
        logger.info(f"Borrador {borrador_id} descartado desde el panel")
        return {"ok": True, "estado": "descartado"}

    # El texto se puede editar antes de enviar; si no viene nada, va el del agente.
    texto = (cuerpo.get("texto") or "").strip() or borrador.respuesta

    # Import local: el proveedor se resuelve al usarlo, no al importar el modulo, para
    # que un .env incompleto no impida que el panel abra y muestre el diagnostico.
    from agent.providers import obtener_proveedor

    contexto = json.loads(borrador.contexto_json or "{}")
    proveedor = obtener_proveedor()
    enviado = await proveedor.enviar_mensaje(borrador.telefono, texto, contexto)

    if not enviado:
        logger.error(f"Borrador {borrador_id}: no se pudo enviar, queda pendiente")
        raise HTTPException(status_code=502, detail="No se pudo enviar. Queda pendiente.")

    await marcar_borrador(borrador_id, "aprobado")
    # Un seguimiento lo inicia el bot: no hay mensaje del cliente detras (ver agent/seguimiento.py)
    if borrador.mensaje_cliente != "(seguimiento de posible venta)":
        await guardar_mensaje(
            borrador.telefono, "user", borrador.mensaje_cliente, imagen_id=contexto.get("imagen_id")
        )
    # Si el bot habia decidido mandar fotos de producto, salen ahora, despues del texto.
    fotos_enviadas = await enviar_fotos(proveedor, borrador.telefono, contexto.get("fotos") or [], contexto)
    nota_fotos = nota_de_fotos(fotos_enviadas)
    await guardar_mensaje(
        borrador.telefono,
        "assistant",
        f"{texto}\n{nota_fotos}" if nota_fotos else texto,
        fotos=[f["url"] for f in fotos_enviadas],
    )
    logger.info(f"Borrador {borrador_id} aprobado y enviado desde el panel")
    return {"ok": True, "estado": "enviado"}


@router.post("/accion/bot/{telefono}")
async def accion_bot(telefono: str, request: Request, cuerpo: dict = Body(default={})):
    """
    Prende o apaga a Fran para UN numero puntual (toggle "bot activo" del panel).

    Con el bot apagado, main.py deja de generarle respuestas automaticas a ese numero
    -- el mensaje del cliente se sigue guardando y viendo en el panel, pero contestarlo
    pasa a ser trabajo de una persona, con /accion/responder.
    """
    _verificar(request)
    activo = cuerpo.get("activo")
    if not isinstance(activo, bool):
        raise HTTPException(status_code=400, detail="Falta 'activo' (true/false)")

    ok = await alternar_bot(telefono, activo)
    if not ok:
        raise HTTPException(status_code=404, detail="Ese telefono no tiene conversacion registrada")

    logger.info(f"{telefono}: bot {'activado' if activo else 'desactivado'} desde el panel")
    return {"ok": True, "bot_activo": activo}


@router.post("/accion/nombre/{telefono}")
async def accion_nombre(telefono: str, request: Request, cuerpo: dict = Body(default={})):
    """
    Pone el nombre a mano de un contacto (o lo borra, con un texto vacio). Tiene prioridad
    sobre el nombre del perfil de WhatsApp, que lo eligio el propio cliente.
    """
    _verificar(request)
    nombre = cuerpo.get("nombre")
    if not isinstance(nombre, str):
        raise HTTPException(status_code=400, detail="Falta 'nombre' (texto)")
    if not await guardar_nombre_manual(telefono, nombre):
        raise HTTPException(status_code=404, detail="Ese telefono no tiene conversacion registrada")
    logger.info(f"{telefono}: nombre actualizado desde el panel")
    return {"ok": True, "nombre": nombre.strip()[:120]}


def _vcard_escapar(texto: str) -> str:
    """Escapa lo que el formato vCard no admite crudo dentro de un valor."""
    return (
        texto.replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,")
        .replace("\r", " ").replace("\n", " ")
    )


@router.get("/descargar/contactos.vcf")
async def descargar_contactos(request: Request, todos: bool = Query(False)):
    """
    Los contactos como archivo .vcf (vCard), que se importa tal cual a Google Contacts o a
    la agenda del celular. Por defecto solo los que tienen nombre (los que son un numero
    pelado ensuciarian la agenda); con ?todos=true salen todos.
    """
    _verificar(request)
    leads = await listar_leads(limite=100000)
    tarjetas = []
    for lead in leads:
        nombre = nombre_para_mostrar(lead.nombre_manual, lead.nombre_whatsapp, lead.telefono)
        digitos = "".join(c for c in lead.telefono if c.isdigit())
        if not digitos or lead.telefono != digitos:
            continue  # identificadores que no son un numero de telefono (no se pueden agendar)
        if not nombre and not todos:
            continue
        titulo = _vcard_escapar(nombre) if nombre else f"WhatsApp +{digitos}"
        tarjetas.append(
            "\r\n".join(
                [
                    "BEGIN:VCARD",
                    "VERSION:3.0",
                    f"FN:{titulo}",
                    f"N:;{titulo};;;",
                    f"TEL;TYPE=CELL:+{digitos}",
                    "ORG:Cliente PAMPA SHOP",
                    "END:VCARD",
                ]
            )
        )
    return Response(
        content="\r\n".join(tarjetas) + ("\r\n" if tarjetas else ""),
        media_type="text/vcard; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="contactos-pampa.vcf"'},
    )


@router.get("/datos/ejemplos")
async def datos_ejemplos(request: Request):
    """Las respuestas del equipo guardadas como modelo de tono para el bot."""
    _verificar(request)
    ejemplos = await listar_ejemplos()
    return {
        "maximo": MAX_EJEMPLOS,
        "ejemplos": [
            {
                "id": e.id,
                "pregunta": e.pregunta,
                "respuesta": e.respuesta,
                "creado_en": e.creado_en.isoformat() if e.creado_en else None,
            }
            for e in ejemplos
        ],
    }


@router.get("/datos/seguimientos")
async def datos_seguimientos(request: Request):
    """El interruptor del seguimiento de posibles ventas, y lo que hizo ultimamente."""
    _verificar(request)
    from sqlalchemy import select

    from agent import seguimiento
    from agent.memory import Mensaje, Seguimiento, async_session

    async with async_session() as session:
        filas = (
            await session.execute(select(Seguimiento).order_by(Seguimiento.id.desc()).limit(60))
        ).scalars().all()
        items = []
        for s in filas:
            respondio = None
            if s.estado == "enviado":
                respondio = (
                    await session.scalar(
                        select(Mensaje.id)
                        .where(Mensaje.telefono == s.telefono, Mensaje.role == "user", Mensaje.timestamp > s.creado_en)
                        .limit(1)
                    )
                ) is not None
            items.append(
                {
                    "telefono": s.telefono,
                    "estado": s.estado,
                    "motivo": s.motivo,
                    "mensaje": s.mensaje,
                    "respondio": respondio,
                    "creado_en": s.creado_en.isoformat() if s.creado_en else None,
                }
            )
    nombres = await obtener_nombres(list({i["telefono"] for i in items}))
    for i in items:
        i["nombre"] = nombres.get(i["telefono"], "")
    return {"activo": await seguimiento.esta_activo(), "items": items}


@router.post("/accion/seguimientos")
async def accion_seguimientos(request: Request, cuerpo: dict = Body(default={})):
    """Prende o apaga el seguimiento de posibles ventas."""
    _verificar(request)
    from agent import seguimiento

    activo = cuerpo.get("activo")
    if not isinstance(activo, bool):
        raise HTTPException(status_code=400, detail="Falta 'activo' (true/false)")
    await guardar_config(seguimiento.CLAVE_ACTIVO, "1" if activo else "0")
    logger.info(f"Seguimiento de posibles ventas {'activado' if activo else 'desactivado'} desde el panel")
    return {"ok": True, "activo": activo}


@router.get("/datos/tendencias")
async def datos_tendencias(request: Request):
    """La guia de estilo y tendencias que usa el bot, y si es la del repo o una editada."""
    _verificar(request)
    from agent.brain import CLAVE_TENDENCIAS, MAX_TENDENCIAS, obtener_guia_tendencias

    return {
        "texto": await obtener_guia_tendencias(),
        "editada": (await obtener_config(CLAVE_TENDENCIAS)) is not None,
        "maximo": MAX_TENDENCIAS,
    }


@router.post("/accion/tendencias")
async def accion_tendencias(request: Request, cuerpo: dict = Body(default={})):
    """Guarda la guia de tendencias. Vacia = el bot asesora sin guia."""
    _verificar(request)
    from agent.brain import CLAVE_TENDENCIAS, MAX_TENDENCIAS

    texto = cuerpo.get("texto")
    if not isinstance(texto, str):
        raise HTTPException(status_code=400, detail="Falta el texto de la guia")
    texto = texto.strip()
    if len(texto) > MAX_TENDENCIAS:
        raise HTTPException(status_code=400, detail=f"La guia no puede pasar de {MAX_TENDENCIAS} caracteres")
    await guardar_config(CLAVE_TENDENCIAS, texto)
    logger.info("Guia de tendencias actualizada desde el panel")
    return {"ok": True}


@router.get("/datos/novedades")
async def datos_novedades(request: Request):
    """Las novedades cargadas, con si el bot las esta usando hoy o no (vencida o pausada)."""
    _verificar(request)
    from agent.brain import MAX_NOVEDADES, hoy_argentina, novedad_vigente, obtener_novedades

    hoy = hoy_argentina()
    novedades = await obtener_novedades()
    return {
        "novedades": [{**n, "vigente": novedad_vigente(n, hoy)} for n in novedades],
        "hoy": hoy.isoformat(),
        "maximo": MAX_NOVEDADES,
    }


async def _guardar_novedades(novedades: list[dict]) -> None:
    from agent.brain import CLAVE_NOVEDADES

    await guardar_config(CLAVE_NOVEDADES, json.dumps(novedades, ensure_ascii=False))


@router.post("/accion/novedad")
async def accion_novedad(request: Request, cuerpo: dict = Body(default={})):
    """Crea una novedad, o la edita si viene con id. El bot la usa desde el proximo mensaje."""
    _verificar(request)
    from agent.brain import MAX_DETALLE_NOVEDAD, MAX_NOVEDADES, MAX_TITULO_NOVEDAD, obtener_novedades

    titulo = str(cuerpo.get("titulo") or "").strip()
    detalle = str(cuerpo.get("detalle") or "").strip()
    hasta = str(cuerpo.get("hasta") or "").strip()
    activa = bool(cuerpo.get("activa", True))
    if not titulo:
        raise HTTPException(status_code=400, detail="Poné un título para la novedad")
    if len(titulo) > MAX_TITULO_NOVEDAD:
        raise HTTPException(status_code=400, detail=f"El título no puede pasar de {MAX_TITULO_NOVEDAD} caracteres")
    if len(detalle) > MAX_DETALLE_NOVEDAD:
        raise HTTPException(status_code=400, detail=f"El detalle no puede pasar de {MAX_DETALLE_NOVEDAD} caracteres")
    if hasta:
        try:
            date.fromisoformat(hasta)
        except ValueError:
            raise HTTPException(status_code=400, detail="La fecha 'vigente hasta' no es válida")

    novedades = await obtener_novedades()
    novedad_id = str(cuerpo.get("id") or "").strip()
    datos = {"titulo": titulo, "detalle": detalle, "hasta": hasta, "activa": activa}
    if novedad_id:
        existente = next((n for n in novedades if n.get("id") == novedad_id), None)
        if existente is None:
            raise HTTPException(status_code=404, detail="Esa novedad ya no existe")
        existente.update(datos)
        logger.info(f"Novedad editada desde el panel: {titulo}")
    else:
        if len(novedades) >= MAX_NOVEDADES:
            raise HTTPException(
                status_code=400, detail=f"Ya hay {MAX_NOVEDADES} novedades: borrá las viejas antes de sumar otra"
            )
        novedades.insert(0, {"id": uuid.uuid4().hex[:12], **datos, "creada_en": datetime.now().isoformat(timespec="seconds")})
        logger.info(f"Novedad agregada desde el panel: {titulo}")
    await _guardar_novedades(novedades)
    return {"ok": True}


@router.post("/accion/novedad/{novedad_id}/borrar")
async def accion_novedad_borrar(novedad_id: str, request: Request):
    _verificar(request)
    from agent.brain import obtener_novedades

    novedades = await obtener_novedades()
    restantes = [n for n in novedades if n.get("id") != novedad_id]
    if len(restantes) == len(novedades):
        raise HTTPException(status_code=404, detail="Esa novedad ya no existe")
    await _guardar_novedades(restantes)
    logger.info("Novedad borrada desde el panel")
    return {"ok": True}


@router.post("/accion/ejemplo")
async def accion_ejemplo(request: Request, cuerpo: dict = Body(default={})):
    """
    Guarda una respuesta del equipo como ejemplo para el bot. El texto viene del panel (la
    persona lo puede haber editado para sacarle nombres u otros datos personales); lo que
    se verifica aca es que el mensaje exista y sea de verdad una respuesta de una persona.
    """
    _verificar(request)
    mensaje_id = cuerpo.get("mensaje_id")
    respuesta = (cuerpo.get("respuesta") or "").strip() if isinstance(cuerpo.get("respuesta"), str) else ""
    if not isinstance(mensaje_id, int) or not respuesta:
        raise HTTPException(status_code=400, detail="Falta el mensaje o el texto del ejemplo")

    mensaje = await obtener_mensaje(mensaje_id)
    if mensaje is None:
        raise HTTPException(status_code=404, detail="Ese mensaje no existe")
    if mensaje.role != "assistant" or mensaje.remitente != "humano":
        raise HTTPException(status_code=400, detail="Solo se pueden guardar como ejemplo respuestas escritas por el equipo")

    if isinstance(cuerpo.get("pregunta"), str):
        # Viene del panel, donde la persona la pudo limpiar de nombres y datos personales
        # (o dejar vacia para no incluirla). Es lo que se le muestra al bot en TODAS las charlas.
        pregunta = cuerpo["pregunta"].strip()[:400]
    else:
        pregunta = (await mensaje_cliente_previo(mensaje.telefono, mensaje.id))[:400]
    try:
        ejemplo_id = await guardar_ejemplo(mensaje_id, pregunta, respuesta[:800])
    except ValueError as e:
        raise HTTPException(status_code=409, detail=str(e))
    logger.info(f"Ejemplo {ejemplo_id} guardado desde el panel")
    return {"ok": True, "id": ejemplo_id}


# Las corridas manuales de la revision quedan referenciadas aca: una tarea de asyncio sin
# referencia la puede limpiar el recolector de basura antes de que termine.
_revisiones_manuales: set = set()


@router.get("/datos/mejoras")
async def datos_mejoras(request: Request):
    """Seccion Mejoras: ultima revision nocturna, propuestas pendientes y reglas activas."""
    _verificar(request)
    pendientes = [mejora_a_dict(m) for m in await listar_mejoras(["pendiente"])]
    reglas = [mejora_a_dict(m) for m in await listar_mejoras(["aprobada"])]
    nombres = await obtener_nombres(list({t for m in pendientes for t in m["telefonos"]}))
    for m in pendientes:
        m["chats"] = [{"telefono": t, "nombre": nombres.get(t, "")} for t in m["telefonos"]]
    orden = {"alta": 0, "media": 1, "baja": 2}
    pendientes.sort(key=lambda m: (orden.get(m["gravedad"], 3), -m["id"]))
    return {
        "ultima": await revision.ultima_revision(),
        "en_curso": revision.en_curso(),
        "pendientes": pendientes,
        "reglas": reglas,
        "max_reglas": MAX_REGLAS_APROBADAS,
    }


@router.post("/accion/mejora/{mejora_id}")
async def accion_mejora(mejora_id: int, request: Request, cuerpo: dict = Body(default={})):
    """aprobar (con el texto editado, si vino), descartar o quitar una mejora."""
    _verificar(request)
    accion = cuerpo.get("accion")
    texto = cuerpo.get("texto") if isinstance(cuerpo.get("texto"), str) else None
    try:
        m = await resolver_mejora(mejora_id, accion, texto)
    except LookupError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    logger.info(f"Mejora {mejora_id} ({m.tipo}): {accion} desde el panel -> {m.estado}")
    return {"ok": True, "estado": m.estado}


@router.post("/accion/revision")
async def accion_revision(request: Request):
    """Corre la revision de las charlas de hoy ahora, en segundo plano (tarda 1 o 2 minutos)."""
    _verificar(request)
    if revision.en_curso():
        raise HTTPException(status_code=409, detail="Ya hay una revisión en curso")
    from agent.brain import hoy_argentina

    tarea = asyncio.create_task(revision.revisar_dia(hoy_argentina()))
    _revisiones_manuales.add(tarea)
    tarea.add_done_callback(_revisiones_manuales.discard)
    return {"ok": True}


@router.post("/accion/ejemplo/{ejemplo_id}/borrar")
async def accion_ejemplo_borrar(ejemplo_id: int, request: Request):
    _verificar(request)
    if not await borrar_ejemplo(ejemplo_id):
        raise HTTPException(status_code=404, detail="Ese ejemplo no existe")
    logger.info(f"Ejemplo {ejemplo_id} borrado desde el panel")
    return {"ok": True}


@router.post("/accion/resolver/{telefono}")
async def accion_resolver(telefono: str, request: Request):
    """
    Saca la etiqueta "espera persona" de un chat ya atendido: un click rapido para cuando
    alguien del equipo ya le contesto al cliente (por WhatsApp directo, por telefono, en
    persona) y no hace falta que siga apareciendo arriba de todo en la lista.

    Distinto de "bot_activo": esto no prende ni apaga a Fran, solo saca el aviso visual.
    Si el cliente vuelve a escribir algo que dispare la escalacion de nuevo, va a
    reaparecer solo.
    """
    _verificar(request)
    ok = await resolver_escalado(telefono)
    if not ok:
        raise HTTPException(status_code=404, detail="Ese telefono no tiene conversacion registrada")

    logger.info(f"{telefono}: marcado como atendido desde el panel")
    return {"ok": True}


@router.post("/accion/responder/{telefono}")
async def accion_responder(telefono: str, request: Request, cuerpo: dict = Body(default={})):
    """
    Manda un mensaje escrito a mano por una persona del equipo, directo por WhatsApp.

    A diferencia de un borrador (que es la respuesta que REDACTO Fran, pendiente de
    aprobacion), esto es texto que tipeo una persona: sale apenas se confirma, sin pasar
    por MODO_ENVIO=borrador -- ya es, en si mismo, la aprobacion humana.
    """
    _verificar(request)
    texto = (cuerpo.get("texto") or "").strip()
    if not texto:
        raise HTTPException(status_code=400, detail="Falta 'texto'")

    from agent.providers import obtener_proveedor

    enviado = await obtener_proveedor().enviar_mensaje(telefono, texto)
    if not enviado:
        raise HTTPException(status_code=502, detail="No se pudo enviar el mensaje")

    await guardar_mensaje(telefono, "assistant", texto, remitente="humano")
    logger.info(f"Mensaje manual enviado a {telefono} desde el panel")
    return {"ok": True}


@router.post("/accion/prompt")
async def accion_prompt(request: Request, cuerpo: dict = Body(default={})):
    """
    Guarda un system prompt nuevo. Se aplica al toque: generar_respuesta lo relee de
    la base en cada mensaje, asi que no hace falta reiniciar ni redeployar.
    """
    _verificar(request)
    texto = (cuerpo.get("texto") or "").strip()
    if not texto:
        raise HTTPException(status_code=400, detail="El prompt no puede quedar vacio")

    await guardar_config("system_prompt", texto)
    logger.info("System prompt actualizado desde el panel")
    return {"ok": True}


@router.post("/accion/prompt/restaurar")
async def accion_prompt_restaurar(request: Request):
    """Saca el override guardado y vuelve a usar el prompt base de config/prompts.yaml."""
    _verificar(request)
    await borrar_config("system_prompt")
    logger.info("System prompt restaurado al original desde el panel")
    return {"ok": True, "prompt": cargar_system_prompt()}


# ── Pagina ───────────────────────────────────────────────────────────────────


@router.get("", response_class=HTMLResponse)
@router.get("/", response_class=HTMLResponse)
async def panel(request: Request):
    """Un solo HTML con el JS adentro: tiene que abrirse en el celular sin instalar nada."""
    _verificar(request)
    token = request.query_params.get("token") or request.cookies.get("panel_token") or ""
    respuesta = HTMLResponse(PAGINA)
    # httponly=False a proposito: el JS de la pagina lo lee para las llamadas a /datos.
    respuesta.set_cookie("panel_token", token, max_age=60 * 60 * 24 * 30, samesite="strict")
    return respuesta


@router.get("/dashboard", response_class=HTMLResponse)
async def dashboard(request: Request):
    """Pagina de metricas, separada del panel de chats: otra estetica, otro proposito."""
    _verificar(request)
    token = request.query_params.get("token") or request.cookies.get("panel_token") or ""
    respuesta = HTMLResponse(DASHBOARD_PAGINA)
    respuesta.set_cookie("panel_token", token, max_age=60 * 60 * 24 * 30, samesite="strict")
    return respuesta


PAGINA = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pampi</title>
<script>
(function () {
  var oscuroDelSistema = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  function elegido() { try { return localStorage.getItem("panel_tema"); } catch (e) { return null; } }
  function aplicar(oscuro) {
    document.documentElement.setAttribute("data-theme", oscuro ? "dark" : "light");
    var botones = document.querySelectorAll("[data-tema-btn]");
    for (var i = 0; i < botones.length; i++) {
      botones[i].innerHTML = (oscuro ? "&#9728;&#65039;" : "&#127769;") + ' <span class="txt">' + (oscuro ? "Modo claro" : "Modo oscuro") + "</span>";
    }
  }
  var guardado = elegido();
  aplicar(guardado ? guardado === "oscuro" : oscuroDelSistema);
  document.addEventListener("DOMContentLoaded", function () { aplicar(document.documentElement.getAttribute("data-theme") === "dark"); });
  window.alternarTema = function () {
    var oscuro = document.documentElement.getAttribute("data-theme") !== "dark";
    try { localStorage.setItem("panel_tema", oscuro ? "oscuro" : "claro"); } catch (e) {}
    aplicar(oscuro);
  };
  // Si nunca eligio a mano, acompaña al sistema cuando este cambia.
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function (e) {
      if (!elegido()) aplicar(e.matches);
    });
  }
})();
</script>
<style>
  :root {
    --app:#fff; --panel:#fff; --borde:#dfe1e8; --texto:#181a25; --suave:#8a8d99; --tenue:#b0b3bf;
    --cliente:#fff; --azul:#3b6fe0; --azul-suave:#eef2ff; --humano:#7c5cff; --humano-suave:#f4f1ff;
    --acento:#3b6fe0; --acento-suave:#eef2ff;
    --verde:#16a34a; --verde-bg:#ecfdf3;
    --alerta:#d0483f; --alerta-bg:#fdf2f1;
    --ambar:#b3760f; --ambar-bg:#fdf6ea;
    --sombra:0 1px 3px rgba(15,23,42,.07), 0 1px 1px rgba(15,23,42,.05);
    --superficie:#f4f5f9;
    color-scheme:light;
  }
  :root[data-theme="dark"] {
    --app:#0b0d14; --panel:#12141e; --borde:#22242f; --texto:#eceef3; --suave:#8b8e9c; --tenue:#565866;
    --cliente:#191b26; --azul:#5b86ec; --azul-suave:#1a2236; --humano:#8a6bf5; --humano-suave:#211c33;
    --acento:#5b86ec; --acento-suave:#1a2236;
    --verde:#34d399; --verde-bg:#0f2b22;
    --alerta:#e77b73; --alerta-bg:#2a1614;
    --ambar:#e0b256; --ambar-bg:#241d0e;
    --sombra:0 1px 3px rgba(0,0,0,.3);
    --superficie:#171a26;
    color-scheme:dark;
  }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  html, body { height:100%; }
  body {
    margin:0; background:var(--app); color:var(--texto);
    font:14.5px/1.5 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
  }

  .app { display:flex; flex-direction:column; height:100vh; overflow:hidden; }

  /* ── Sidebar (top bar en mobile, columna en desktop) ────────────────── */
  .sidebar {
    flex-shrink:0; display:flex; align-items:center; gap:10px;
    width:100%; padding:9px 12px; background:var(--panel);
    border-bottom:1px solid var(--borde); position:sticky; top:0; z-index:30;
    overflow-x:auto;
  }
  .marca { display:none; }
  .sidebar-nav { display:flex; flex:1; gap:4px; min-width:0; }
  .nav-btn {
    display:flex; align-items:center; gap:6px; flex:1; justify-content:center;
    background:none; border:0; border-radius:9px; padding:8px 6px; font-size:12.5px;
    font-weight:600; color:var(--suave); cursor:pointer; font-family:inherit;
    text-decoration:none; white-space:nowrap;
  }
  .nav-btn span.txt { overflow:hidden; text-overflow:ellipsis; }
  .nav-btn.activa { background:var(--acento-suave); color:var(--acento); }
  .nav-btn .globo {
    background:var(--alerta); color:#fff; border-radius:9px; padding:1px 6px;
    font-size:10px; font-weight:700; display:inline-block;
  }
  .vivo-sidebar { display:none; align-items:center; gap:5px; font-size:11.5px; color:var(--suave); flex-shrink:0; }
  .punto { width:7px; height:7px; border-radius:50%; background:#9ca3af; }
  .punto.on { background:var(--verde); animation:latido 2s infinite; }
  @keyframes latido { 0%{box-shadow:0 0 0 0 rgba(22,163,74,.5)} 70%{box-shadow:0 0 0 6px rgba(22,163,74,0)} 100%{box-shadow:0 0 0 0 rgba(22,163,74,0)} }

  /* ── Panel principal: lista + hilo ───────────────────────────────────── */
  .panel-principal { flex:1; display:flex; min-width:0; min-height:0; }

  .lista-conversaciones {
    width:100%; display:flex; flex-direction:column; min-height:0; background:var(--panel);
  }
  .chats-scroll { overflow-y:auto; padding:8px; flex:1; min-height:0; }

  /* ── Buscador de clientes ─────────────────────────────────────────────── */
  .buscador { flex-shrink:0; position:relative; padding:10px 12px 0; }
  .buscador input {
    width:100%; box-sizing:border-box; border:1px solid var(--borde); border-radius:10px;
    padding:8px 32px 8px 34px; font:inherit; font-size:13px;
    background:var(--superficie); color:var(--texto);
  }
  .buscador input:focus { outline:none; border-color:var(--acento); }
  .buscador input::-webkit-search-cancel-button { display:none; }
  .buscador .lupa { position:absolute; left:23px; top:50%; transform:translateY(-25%); font-size:13px; opacity:.6; pointer-events:none; }
  .buscador .borrar-busqueda {
    display:none; position:absolute; right:18px; top:50%; transform:translateY(-25%);
    border:none; background:none; color:var(--tenue); cursor:pointer; font-size:14px; padding:2px 6px;
  }
  .buscador.con-texto .borrar-busqueda { display:block; }

  /* ── Filtro por fecha ─────────────────────────────────────────────────── */
  .filtro-fecha {
    flex-shrink:0; display:flex; align-items:center; gap:6px; flex-wrap:wrap;
    padding:10px 12px; border-bottom:1px solid var(--borde);
  }
  .filtro-fecha input[type="date"] {
    border:1px solid var(--borde); border-radius:8px; padding:5px 7px; font:inherit;
    font-size:12px; background:var(--superficie); color:var(--texto);
    min-width:0; flex:1;
  }
  .filtro-fecha .sep { color:var(--tenue); font-size:11px; flex-shrink:0; }
  .filtro-fecha button {
    border:1px solid var(--borde); background:var(--panel); color:var(--suave);
    border-radius:8px; padding:5px 10px; font-size:11.5px; font-weight:600;
    cursor:pointer; font-family:inherit; flex-shrink:0; white-space:nowrap;
  }
  .filtro-fecha button.activo { background:var(--acento-suave); color:var(--acento); border-color:transparent; }
  .filtro-fecha .limpiar { display:none; color:var(--alerta); }
  .filtro-fecha.con-filtro .limpiar { display:inline-block; }

  .item-chat {
    display:flex; gap:12px; align-items:center; padding:11px 12px; border-radius:12px;
    cursor:pointer; border-left:2px solid transparent; margin-bottom:1px;
    transition:background .15s;
  }
  .item-chat:hover { background:var(--superficie); }
  .item-chat.seleccionado { background:var(--azul-suave); }
  .item-chat.espera { border-left-color:var(--alerta); }
  .avatar {
    width:36px; height:36px; border-radius:50%;
    background:linear-gradient(145deg, var(--azul), #6f8fe8);
    color:#fff; display:grid; place-items:center; font-weight:700; font-size:12.5px; flex-shrink:0;
    box-shadow:0 1px 4px rgba(59,111,224,.3);
  }
  .medio { flex:1; min-width:0; }
  .tel { font-weight:700; font-size:13.5px; letter-spacing:-.01em; }
  .ultimo { color:var(--suave); font-size:12.5px; overflow:hidden; text-overflow:ellipsis; white-space:nowrap; margin-top:1px; }
  .cuando { color:var(--tenue); font-size:11px; white-space:nowrap; align-self:flex-start; }
  .etiqueta { font-size:9.5px; padding:2px 7px; border-radius:20px; font-weight:600;
    background:var(--alerta-bg); color:var(--alerta); letter-spacing:.2px; }
  .etiqueta.manual { background:var(--ambar-bg); color:var(--ambar); margin-left:4px; }
  .etiqueta.cliente { background:var(--verde-bg, #e7f6ec); color:var(--verde, #1e8e3e); margin-left:4px; }
  .btn-resolver {
    display:inline-flex; align-items:center; justify-content:center; vertical-align:middle;
    width:16px; height:16px; margin-left:5px; border-radius:50%; border:1px solid var(--verde);
    background:none; color:var(--verde); font-size:10px; line-height:1; cursor:pointer;
    padding:0; font-family:inherit;
  }
  .btn-resolver:hover { background:var(--verde-bg); }

  .tel .num-chico { display:block; font-weight:400; color:var(--tenue); font-size:11.5px; margin:0 0 1px; line-height:1.3; }
  .btn-editar-nombre {
    display:none; background:none; border:0; cursor:pointer; font-size:14px; line-height:1;
    padding:4px 6px; border-radius:6px; color:var(--suave); flex-shrink:0;
  }
  .btn-editar-nombre:hover { background:var(--superficie); color:var(--texto); }

  .btn-resolver-header {
    display:none; align-items:center; gap:5px; border:1px solid var(--verde); background:var(--verde-bg);
    color:var(--verde); border-radius:8px; padding:6px 10px; font-size:12px; font-weight:600;
    cursor:pointer; font-family:inherit; flex-shrink:0;
  }

  .hilo-conversacion { display:none; flex-direction:column; width:100%; min-height:0; background:var(--app); }
  .app.chat-abierto .lista-conversaciones { display:none; }
  .app.chat-abierto .hilo-conversacion { display:flex; }

  .hilo-header {
    flex-shrink:0; display:flex; align-items:center; gap:10px; padding:14px 18px;
    background:var(--panel); border-bottom:1px solid var(--borde);
  }
  .volver { background:none; border:0; color:var(--suave); font-size:19px; cursor:pointer;
    padding:0 2px; line-height:1; transition:color .15s; }
  .volver:hover { color:var(--texto); }
  .hilo-header h2 { font-size:14.5px; margin:0; font-weight:600; letter-spacing:-.01em; flex:1;
    overflow:hidden; text-overflow:ellipsis; white-space:nowrap; }

  .controlbot { display:none; align-items:center; gap:8px; font-size:12.5px; color:var(--suave); flex-shrink:0; }
  .switch { position:relative; display:inline-block; width:36px; height:21px; flex-shrink:0; }
  .switch input { opacity:0; width:0; height:0; }
  .slider { position:absolute; cursor:pointer; inset:0; background:#d1d5db;
    transition:.2s; border-radius:22px; }
  .slider:before { content:""; position:absolute; height:15px; width:15px; left:3px; bottom:3px;
    background:#fff; transition:.2s; border-radius:50%; }
  .switch input:checked + .slider { background:var(--verde); }
  .switch input:checked + .slider:before { transform:translateX(15px); }

  .hilo-mensajes { flex:1; min-height:0; overflow-y:auto; padding:20px 18px; display:flex; flex-direction:column; }
  .fila-msj { display:flex; flex-direction:column; max-width:76%; margin-bottom:16px; }
  .fila-msj.cliente { align-self:flex-start; align-items:flex-start; }
  .fila-msj.bot, .fila-msj.humano { align-self:flex-end; align-items:flex-end; }
  .etiqueta-msj { font-size:10.5px; color:var(--tenue); margin-bottom:5px; font-weight:600; letter-spacing:.2px; }
  .cuerpo-msj { white-space:pre-wrap; word-wrap:break-word; padding:10px 14px; border-radius:16px;
    box-shadow:var(--sombra); }
  .fila-msj.cliente .cuerpo-msj { background:var(--panel); border:1px solid var(--borde);
    color:var(--texto); border-bottom-left-radius:4px; }
  .fila-msj.bot .cuerpo-msj { background:var(--azul); color:#fff; border-bottom-right-radius:4px; }
  .fila-msj.humano .cuerpo-msj { background:var(--humano); color:#fff; border-bottom-right-radius:4px; }

  /* ── Fotos que mandan los clientes ────────────────────────────────────── */
  .img-msj { display:block; max-width:260px; width:100%; max-height:300px; object-fit:cover;
    border-radius:10px; cursor:zoom-in; background:var(--superficie); }
  .cuerpo-msj .img-msj + .txt-img { margin-top:8px; display:block; }
  .img-msj-borrador { max-width:180px; max-height:180px; margin:0 0 8px; }
  .fotos-enviadas { display:flex; flex-wrap:wrap; gap:6px; margin-top:8px; }
  .fotos-enviadas .img-msj { width:110px; height:110px; max-width:none; background:#fff; }
  .visor {
    position:fixed; inset:0; z-index:80; background:rgba(8,10,16,.88); display:none;
    align-items:center; justify-content:center; padding:20px; cursor:zoom-out;
  }
  .visor.abierto { display:flex; }
  .visor img { max-width:100%; max-height:100%; border-radius:8px; box-shadow:0 10px 40px rgba(0,0,0,.5); }
  .visor .cerrar-visor { position:absolute; top:16px; right:20px; color:#fff; font-size:28px; line-height:1; }
  .fila-msj.nuevo { animation:entra .3s ease-out; }
  @keyframes entra { from{opacity:0; transform:translateY(6px)} to{opacity:1; transform:none} }

  .aviso-bot { display:none; flex-shrink:0; align-items:center; gap:7px; margin:0 18px 14px;
    padding:9px 13px; font-size:12px; border-radius:11px;
    background:var(--ambar-bg); color:var(--ambar); }

  .caja-responder { display:none; flex-shrink:0; gap:8px; align-items:flex-end;
    padding:12px 16px calc(12px + env(safe-area-inset-bottom));
    background:var(--panel); border-top:1px solid var(--borde); }
  .caja-responder textarea { flex:1; border:1px solid var(--borde); border-radius:18px;
    padding:9px 14px; font:inherit; font-size:14px; resize:none; min-height:20px; max-height:100px;
    background:var(--superficie); color:var(--texto); transition:border-color .15s, background .15s; }
  .caja-responder textarea:focus { outline:none; border-color:var(--azul); background:var(--panel); }
  .caja-responder button { background:var(--azul); color:#fff; border:0; border-radius:18px;
    padding:9px 18px; font-weight:600; cursor:pointer; font-family:inherit; flex-shrink:0; }
  .caja-responder button:disabled { opacity:.5; cursor:default; }

  /* ── Vista de borradores ─────────────────────────────────────────────── */
  .vista-borradores { display:none; flex-direction:column; flex:1; min-height:0; overflow-y:auto;
    padding:18px 16px; background:var(--app); }
  .borradores-header { display:flex; align-items:baseline; gap:10px; margin-bottom:14px; }
  .borradores-header h2 { margin:0; font-size:16px; }
  .borradores-header span { font-size:12.5px; color:var(--suave); }

  .tarjeta { background:var(--panel); border:1px solid var(--borde); border-radius:14px;
    padding:16px; margin-bottom:12px; box-shadow:var(--sombra); }
  .tarjeta .de { font-size:12px; color:var(--suave); margin-bottom:9px; }
  .dijo { background:var(--superficie); border-left:3px solid var(--suave); padding:9px 11px;
    border-radius:0 8px 8px 0; margin-bottom:11px; font-size:14px; }
  .dijo b { display:block; font-size:11px; color:var(--suave); text-transform:uppercase;
    letter-spacing:.4px; margin-bottom:3px; font-weight:700; }
  textarea.txt-borrador {
    width:100%; border:1px solid var(--borde); border-radius:9px; padding:10px 11px;
    font:inherit; font-size:14px; background:var(--azul-suave); color:var(--texto);
    resize:vertical; min-height:90px;
  }
  .acciones { display:flex; gap:9px; margin-top:11px; }
  .acciones button { flex:1; border:0; border-radius:9px; padding:11px; font-size:14.5px;
    font-weight:600; cursor:pointer; font-family:inherit; }
  .enviar { background:var(--azul); color:#fff; }
  .tirar { background:var(--app); color:var(--suave); border:1px solid var(--borde) !important; }
  .acciones button:disabled { opacity:.5; cursor:default; }

  .vacio { text-align:center; color:var(--suave); padding:56px 16px; }
  .vacio .icono { font-size:40px; display:block; margin-bottom:10px; opacity:.5; }

  /* ── Vista de prompt ──────────────────────────────────────────────────── */
  .vista-prompt { display:none; flex-direction:column; flex:1; min-height:0; overflow-y:auto;
    padding:18px 16px; background:var(--app); }
  .prompt-header { display:flex; align-items:baseline; gap:10px; margin-bottom:6px; flex-wrap:wrap; }
  .prompt-header h2 { margin:0; font-size:16px; }
  .prompt-pill { font-size:11px; font-weight:700; padding:2px 9px; border-radius:20px;
    background:var(--acento-suave); color:var(--acento); display:none; }
  .prompt-pill.mostrar { display:inline-block; }
  .prompt-ayuda { font-size:12.5px; color:var(--suave); margin:0 0 14px; line-height:1.5; }
  textarea.txt-prompt {
    flex:1; width:100%; min-height:320px; border:1px solid var(--borde); border-radius:12px;
    padding:14px 16px; font:13.5px/1.6 ui-monospace,SFMono-Regular,Menlo,Consolas,monospace;
    background:var(--panel); color:var(--texto); resize:vertical; box-shadow:var(--sombra);
  }
  textarea.txt-prompt:focus { outline:none; border-color:var(--azul); }
  .prompt-acciones { display:flex; gap:9px; margin-top:12px; flex-wrap:wrap; }
  .prompt-acciones button { border:0; border-radius:9px; padding:11px 18px; font-size:14px;
    font-weight:600; cursor:pointer; font-family:inherit; }
  .prompt-acciones button:disabled { opacity:.5; cursor:default; }
  .guardar-prompt { background:var(--azul); color:#fff; }

  /* ── Ventas (embudo) ── */
  .periodos { display:flex; gap:6px; margin:0 0 14px; flex-wrap:wrap; }
  .periodos button { border:1px solid var(--borde); background:var(--panel); color:var(--suave);
    border-radius:999px; padding:5px 12px; font-size:12.5px; cursor:pointer; font-family:inherit; }
  .periodos button.activo { background:var(--azul); border-color:var(--azul); color:#fff; font-weight:700; }
  .kpis { display:grid; grid-template-columns:repeat(auto-fit, minmax(150px, 1fr)); gap:10px; margin-bottom:14px; }
  .kpi { background:var(--panel); border:1px solid var(--borde); border-radius:14px; padding:12px 14px; box-shadow:var(--sombra); }
  .kpi .num { font-size:21px; font-weight:800; }
  .kpi .lbl { font-size:11.5px; color:var(--suave); margin-top:2px; }
  .embudo-fila { display:grid; grid-template-columns:190px 1fr 92px; gap:10px; align-items:center; margin:7px 0; font-size:13px; }
  .embudo-barra { background:var(--superficie); border-radius:8px; height:22px; overflow:hidden; }
  .embudo-barra > div { background:var(--azul); height:100%; border-radius:8px; min-width:2px; }
  .embudo-fila.compra .embudo-barra > div { background:var(--verde); }
  .embudo-fila .cant { text-align:right; font-variant-numeric:tabular-nums; color:var(--suave); }
  .embudo-fila .cant b { color:var(--texto, inherit); }
  .tabla-ventas { width:100%; border-collapse:collapse; font-size:12.5px; }
  .tabla-ventas th { text-align:left; font-size:10.5px; text-transform:uppercase; letter-spacing:.5px;
    color:var(--tenue); padding:6px 8px; border-bottom:1px solid var(--borde); }
  .tabla-ventas td { padding:7px 8px; border-bottom:1px solid var(--borde); vertical-align:top; }
  .tabla-ventas td.monto { text-align:right; white-space:nowrap; font-variant-numeric:tabular-nums; }
  .ventas-nota { font-size:11.5px; color:var(--tenue); margin:8px 0 0; line-height:1.5; }
  @media (max-width:700px) { .embudo-fila { grid-template-columns:120px 1fr 70px; } }

  /* ── Mejoras (revision nocturna) ── */
  .mejora-card { border-left:4px solid var(--borde); }
  .mejora-card.alta { border-left-color:var(--alerta); }
  .mejora-card.media { border-left-color:#e0a800; }
  .mejora-card.baja { border-left-color:var(--azul); }
  .mejora-tags { display:flex; gap:6px; flex-wrap:wrap; align-items:center; margin-bottom:6px; font-size:11px; }
  .mejora-tag { font-weight:700; text-transform:uppercase; letter-spacing:.4px; padding:2px 8px;
    border-radius:999px; background:var(--superficie); color:var(--suave); }
  .mejora-tag.regla { background:var(--azul); color:#fff; }
  .mejora-titulo { font-weight:800; font-size:14.5px; margin-bottom:6px; }
  .mejora-card textarea { width:100%; min-height:74px; box-sizing:border-box; font:inherit; font-size:13px;
    border:1px solid var(--borde); border-radius:10px; padding:8px 10px; background:var(--app); color:inherit; resize:vertical; }
  .mejora-botones { display:flex; gap:8px; flex-wrap:wrap; margin-top:10px; align-items:center; }
  .mejora-botones button { border:1px solid var(--borde); background:var(--panel); color:var(--suave);
    border-radius:999px; padding:6px 13px; font-size:12.5px; font-weight:700; cursor:pointer; font-family:inherit; }
  .mejora-botones button.ok { background:var(--verde); border-color:var(--verde); color:#fff; }
  .mejora-botones button.chat { color:var(--azul); }
  .mejora-botones button:disabled { opacity:.5; cursor:default; }
  .regla-activa { display:flex; gap:10px; align-items:flex-start; padding:8px 0; border-bottom:1px solid var(--borde); font-size:13px; }
  .regla-activa:last-child { border-bottom:0; }
  .regla-activa div { flex:1; white-space:pre-wrap; }
  .regla-activa button { border:1px solid var(--borde); background:none; color:var(--alerta); border-radius:999px;
    padding:3px 10px; font-size:11.5px; cursor:pointer; font-family:inherit; }

  /* ── Ejemplos del equipo ── */
  .btn-ejemplo { background:none; border:0; cursor:pointer; font-size:12px; line-height:1;
    opacity:.5; padding:0 3px; vertical-align:baseline; }
  .btn-ejemplo:hover { opacity:1; }
  .vista-ejemplos { display:none; flex-direction:column; flex:1; min-height:0; overflow-y:auto;
    padding:18px 16px; background:var(--app); }
  .ejemplo-card { background:var(--panel); border:1px solid var(--borde); border-radius:14px;
    padding:14px 16px; margin-bottom:12px; box-shadow:var(--sombra); }
  .ejemplo-card .pregunta { font-size:12.5px; color:var(--suave); margin-bottom:7px; }
  .ejemplo-card .pregunta b, .ejemplo-card .respuesta b { font-size:10.5px; text-transform:uppercase;
    letter-spacing:.5px; color:var(--tenue); display:block; margin-bottom:2px; }
  .ejemplo-card .respuesta { white-space:pre-wrap; word-wrap:break-word; }
  .btn-seg { border:0; border-radius:999px; padding:7px 14px; font-weight:700; font-size:12.5px;
    cursor:pointer; font-family:inherit; background:var(--superficie); color:var(--suave); }
  .btn-seg.on { background:var(--azul); color:#fff; }
  .seg-estado { font-size:10.5px; font-weight:700; text-transform:uppercase; letter-spacing:.5px;
    padding:2px 8px; border-radius:999px; background:var(--superficie); color:var(--suave); margin-left:6px; }
  .seg-estado.enviado, .seg-estado.borrador { background:var(--azul); color:#fff; }
  .ejemplo-card .borrar { margin-top:10px; background:none; border:1px solid var(--borde); color:var(--alerta);
    border-radius:8px; padding:5px 11px; font-size:12px; font-weight:600; cursor:pointer; font-family:inherit; }
  .novedad-form { background:var(--panel); border:1px solid var(--borde); border-radius:14px;
    padding:14px 16px; margin-bottom:18px; box-shadow:var(--sombra); display:flex; flex-direction:column; gap:10px; }
  .novedad-form label { font-size:10.5px; font-weight:700; text-transform:uppercase; letter-spacing:.5px;
    color:var(--tenue); display:flex; flex-direction:column; gap:4px; }
  .novedad-form input, .novedad-form textarea { border:1px solid var(--borde); border-radius:9px;
    padding:9px 11px; font:14px/1.5 inherit; font-family:inherit; background:var(--app); color:var(--texto);
    text-transform:none; letter-spacing:0; font-weight:400; }
  .novedad-form textarea { min-height:90px; resize:vertical; }
  .novedad-form input:focus, .novedad-form textarea:focus { outline:none; border-color:var(--azul); }
  .novedad-form .fila { display:flex; gap:10px; align-items:flex-end; flex-wrap:wrap; }
  .novedad-form .fila label { flex:0 0 auto; }
  .novedad-form .prompt-acciones { margin-top:0; }
  .novedad-card.apagada { opacity:.6; }
  .novedad-card .titulo { font-weight:700; font-size:14.5px; margin-bottom:4px; }
  .novedad-card .meta { font-size:12px; color:var(--suave); margin-bottom:8px; }
  .novedad-card .acciones-nov { display:flex; gap:7px; flex-wrap:wrap; }
  .novedad-card .acciones-nov button { margin-top:10px; background:none; border:1px solid var(--borde);
    color:var(--texto); border-radius:8px; padding:5px 11px; font-size:12px; font-weight:600; cursor:pointer;
    font-family:inherit; }
  .novedad-card .acciones-nov button.borrar { color:var(--alerta); }
  .seg-estado.vigente { background:var(--verde-bg); color:var(--verde); }
  .restaurar-prompt { background:var(--app); color:var(--suave); border:1px solid var(--borde) !important; }

  .aviso { position:fixed; top:16px; right:16px; padding:10px 16px; border-radius:12px;
    font-size:13px; font-weight:600; box-shadow:0 8px 24px rgba(15,23,42,.12); z-index:60;
    animation:entra .2s ease-out; max-width:320px; }
  .aviso-ok { background:var(--verde-bg); color:var(--verde); border:1px solid rgba(22,163,74,.2); }
  .aviso-error { background:var(--alerta-bg); color:var(--alerta); border:1px solid rgba(208,72,63,.2); }

  /* ── Desktop: sidebar vertical + lista y hilo siempre visibles juntos ── */
  @media (min-width: 881px) {
    .app { flex-direction:row; }
    .sidebar { flex-direction:column; align-items:stretch; width:230px; height:100vh;
      border-bottom:0; border-right:1px solid var(--borde); padding:20px 14px; position:static; }
    .marca { display:block; margin-bottom:22px; }
    .negocio-label { font-size:10.5px; color:var(--suave); letter-spacing:.6px; text-transform:uppercase; }
    .negocio-nombre { font-size:16px; font-weight:700; margin-top:2px; }
    .sidebar-nav { flex-direction:column; gap:3px; }
    .nav-btn { flex:0 0 auto; justify-content:flex-start; padding:9px 10px; font-size:13.5px; }
    .vivo-sidebar { display:flex; margin-top:auto; padding-top:16px; }

    .panel-principal { display:flex !important; }
    .lista-conversaciones { width:320px; flex-shrink:0; border-right:1px solid var(--borde);
      display:flex !important; }
    .hilo-conversacion { display:flex !important; }
    .volver { display:none; }

    /* Borradores y Prompt son vistas de ancho completo: en desktop, sin esto, el
       panel de conversaciones (fijo con !important arriba) quedaria apretujado
       al lado en vez de ceder todo el espacio. */
    .app.vista-secundaria .panel-principal { display:none !important; }
  }
</style>
</head>
<body>
<div class="app" id="app">
  <aside class="sidebar">
    <div class="marca">
      <div class="negocio-label">Negocio</div>
      <div class="negocio-nombre">Pampa Shop</div>
    </div>
    <nav class="sidebar-nav" id="navLateral">
      <button class="nav-btn activa" data-vista="chats">💬 <span class="txt">Conversaciones</span></button>
      <button class="nav-btn" data-vista="borradores">📝 <span class="txt">Por aprobar</span><span class="globo" id="globo" style="display:none">0</span></button>
      <button class="nav-btn" data-vista="novedades">📣 <span class="txt">Novedades</span></button>
      <button class="nav-btn" data-vista="prompt">⚙️ <span class="txt">Prompt</span></button>
      <button class="nav-btn" data-vista="ejemplos">⭐ <span class="txt">Ejemplos</span></button>
      <button class="nav-btn" data-vista="tendencias">👗 <span class="txt">Tendencias</span></button>
      <button class="nav-btn" data-vista="seguimientos">🔔 <span class="txt">Seguimientos</span></button>
      <button class="nav-btn" data-vista="ventas">💰 <span class="txt">Ventas</span></button>
      <button class="nav-btn" data-vista="mejoras">🛠️ <span class="txt">Mejoras</span></button>
      <a class="nav-btn" id="linkMetricas" href="#">📊 <span class="txt">Métricas</span></a>
      <button class="nav-btn" id="btnTema" type="button" data-tema-btn onclick="alternarTema()">&#127769; <span class="txt">Modo oscuro</span></button>
      <a class="nav-btn" id="linkContactos" href="/panel/descargar/contactos.vcf" title="Descarga los contactos con nombre para agendarlos en el celular o en Google Contactos">👤 <span class="txt">Exportar contactos</span></a>
    </nav>
    <div class="vivo-sidebar"><span class="punto" id="punto"></span><span id="contador"></span></div>
  </aside>

  <div class="panel-principal" id="panelPrincipal">
    <div class="lista-conversaciones" id="listaConversaciones">
      <div class="buscador" id="buscador">
        <span class="lupa">&#128269;</span>
        <input type="search" id="inputBusqueda" placeholder="Buscar cliente por nombre o teléfono" autocomplete="off" aria-label="Buscar cliente">
        <button type="button" class="borrar-busqueda" id="btnBorrarBusqueda" title="Borrar búsqueda">✕</button>
      </div>
      <div class="filtro-fecha" id="filtroFecha">
        <button type="button" id="btnFiltroHoy">Hoy</button>
        <button type="button" id="btnFiltroAyer">Ayer</button>
        <button type="button" id="btnFiltro7d">7 días</button>
        <input type="date" id="filtroDesde" aria-label="Desde">
        <span class="sep">–</span>
        <input type="date" id="filtroHasta" aria-label="Hasta">
        <button type="button" class="limpiar" id="btnFiltroLimpiar">✕ Limpiar</button>
      </div>
      <div class="chats-scroll" id="chatsScroll"><p class="vacio">Cargando…</p></div>
    </div>

    <div class="hilo-conversacion" id="hiloConversacion">
      <div class="hilo-header">
        <button class="volver" id="volver" aria-label="Volver">&larr;</button>
        <h2 id="tituloConv">Elegí una conversación</h2>
        <button type="button" class="btn-editar-nombre" id="btnNombre" title="Cambiar el nombre de este contacto" onclick="editarNombre()">&#9998;</button>
        <button type="button" class="btn-resolver-header" id="btnResolverHeader" onclick="resolverEscalado(telActual)">
          &#10003; Ya atendido
        </button>
        <div class="controlbot" id="controlBot">
          <label class="switch">
            <input type="checkbox" id="switchBot">
            <span class="slider"></span>
          </label>
          <span id="estadoBot">Bot activo</span>
        </div>
      </div>
      <div class="hilo-mensajes" id="hiloMensajes">
        <p class="vacio"><span class="icono">&#128172;</span>Elegí un chat de la lista</p>
      </div>
      <div class="aviso-bot" id="avisoBot">
        ⚠️ El bot está activo y podría responder al próximo mensaje del cliente. Pausalo si querés atención exclusivamente humana.
      </div>
      <div class="caja-responder" id="cajaResponder">
        <textarea id="textoResponder" placeholder="Escribir como humano…" rows="1"></textarea>
        <button id="btnResponder" onclick="enviarManual()">Enviar</button>
      </div>
    </div>
  </div>

  <div class="vista-borradores" id="vistaBorradores">
    <div class="borradores-header">
      <h2>Por aprobar</h2>
      <span id="contadorBorr"></span>
    </div>
    <div id="listaBorradores"><p class="vacio">Cargando…</p></div>
  </div>

  <div class="vista-ejemplos" id="vistaSeguimientos">
    <div class="prompt-header">
      <h2>Seguimiento de posibles ventas</h2>
      <button type="button" class="btn-seg" id="btnSeguimientos" onclick="alternarSeguimientos()">…</button>
    </div>
    <p class="prompt-ayuda">
      Si un cliente consultó, el bot le pasó productos y no compró en la web, unas 20 horas después
      (dentro de la ventana de 24 h de WhatsApp, sin costo de plantilla) el bot le escribe una sola vez
      para ayudarlo a terminar la compra. Solo de 9 a 21 h, nunca a chats atendidos por una persona,
      y como mucho uno por semana a cada cliente. Abajo ves lo que mandó y lo que descartó.
    </p>
    <div id="listaSeguimientos"><p class="vacio">Cargando…</p></div>
  </div>

  <div class="vista-ejemplos" id="vistaVentas">
    <div class="prompt-header"><h2>Ventas por WhatsApp</h2></div>
    <p class="prompt-ayuda">
      Cada contacto queda en la etapa más alta a la que llegó en el período. Una venta cuenta como
      de WhatsApp si el pedido pagado en Tienda Nube es del mismo celular que nos escribió en los 14 días
      anteriores. Se calcula solo, sin gastar consultas a la IA.
    </p>
    <div class="periodos" id="periodosVentas">
      <button type="button" data-dias="7">7 días</button>
      <button type="button" data-dias="30" class="activo">30 días</button>
      <button type="button" data-dias="90">90 días</button>
    </div>
    <div id="contenidoVentas"><p class="vacio">Cargando…</p></div>
  </div>

  <div class="vista-ejemplos" id="vistaMejoras">
    <div class="prompt-header"><h2>Mejoras</h2><span class="prompt-pill mostrar" id="contadorMejoras"></span></div>
    <p class="prompt-ayuda">
      Cada noche, a las 23:30, la IA lee las charlas del día y propone mejoras. Nada cambia solo: una
      <b>regla</b> aprobada se suma a las instrucciones de Pampi (y se puede quitar cuando quieras); una
      <b>tarea</b> es algo para el equipo, como cargar un dato en Tienda Nube. Antes de aprobar una regla
      podés editar el texto.
    </p>
    <div id="contenidoMejoras"><p class="vacio">Cargando…</p></div>
  </div>

  <div class="vista-ejemplos" id="vistaEjemplos">
    <div class="prompt-header">
      <h2>Ejemplos del equipo</h2>
      <span class="prompt-pill mostrar" id="contadorEjemplos"></span>
    </div>
    <p class="prompt-ayuda">
      Son respuestas del equipo que elegiste como modelo. El bot las usa para imitar el tono y la forma de
      decir las cosas, no para copiar datos. Para sumar uno, abrí una conversación y tocá la estrella
      &#11088; que aparece en los mensajes del equipo.
    </p>
    <div id="listaEjemplos"><p class="vacio">Cargando…</p></div>
  </div>

  <div class="vista-ejemplos" id="vistaNovedades">
    <div class="prompt-header">
      <h2>Novedades</h2>
      <span class="prompt-pill mostrar" id="contadorNovedades"></span>
    </div>
    <p class="prompt-ayuda">
      Eventos, promos, horarios especiales y avisos del momento (por ejemplo, la Noche de las Peatonales).
      El bot las usa desde el próximo mensaje: responde con esta información y la menciona cuando viene al caso.
      Escribí todos los datos que necesita saber (fecha, horario, descuento, qué incluye), porque no inventa
      lo que no está acá. Con <b>vigente hasta</b>, pasada esa fecha el bot la deja de usar solo.
    </p>
    <form class="novedad-form" id="formNovedad" onsubmit="guardarNovedad(event)">
      <input type="hidden" id="novId">
      <label>Título
        <input id="novTitulo" maxlength="120" placeholder="Ej: Noche de las Peatonales — jueves 10/12" required>
      </label>
      <label>Detalle (lo que el bot tiene que saber)
        <textarea id="novDetalle" maxlength="2000" placeholder="Ej: El local abre hasta las 23 h. 20% off en toda la tienda pagando en efectivo o transferencia, solo en el local. En la web no aplica."></textarea>
      </label>
      <div class="fila">
        <label>Vigente hasta (opcional)
          <input type="date" id="novHasta">
        </label>
        <div class="prompt-acciones">
          <button type="submit" class="guardar-prompt" id="btnGuardarNovedad">Agregar novedad</button>
          <button type="button" class="restaurar-prompt" id="btnCancelarNovedad" style="display:none" onclick="limpiarFormNovedad()">Cancelar edición</button>
        </div>
      </div>
    </form>
    <div id="listaNovedades"><p class="vacio">Cargando…</p></div>
  </div>

  <div class="vista-prompt" id="vistaTendencias">
    <div class="prompt-header">
      <h2>Guía de estilo y tendencias</h2>
      <span class="prompt-pill" id="contadorTendencias"></span>
    </div>
    <p class="prompt-ayuda">
      El bot la usa para asesorar con criterio de moda actual: colores de la temporada, qué
      calzado va con cada prenda, qué es tendencia. Actualizala cada temporada. No hace falta
      nombrar productos: el bot siempre recomienda lo que hay en stock. Si la dejás vacía, asesora sin guía.
    </p>
    <textarea class="txt-prompt" id="textoTendencias" placeholder="Cargando…" spellcheck="false"
      oninput="contarTendencias()"></textarea>
    <div class="prompt-acciones">
      <button class="guardar-prompt" id="btnGuardarTendencias" onclick="guardarTendencias()">Guardar guía</button>
    </div>
  </div>

  <div class="vista-prompt" id="vistaPrompt">
    <div class="prompt-header">
      <h2>Comportamiento del agente</h2>
      <span class="prompt-pill" id="pillPersonalizado">Personalizado</span>
    </div>
    <p class="prompt-ayuda">
      Esto es lo que le dice a Pampi quién es, cómo hablar y qué reglas seguir. Se aplica
      al instante a partir del próximo mensaje — no hace falta reiniciar nada. Escribí
      con cuidado: un cambio acá afecta TODAS las conversaciones nuevas.
    </p>
    <textarea class="txt-prompt" id="textoPrompt" placeholder="Cargando…" spellcheck="false"></textarea>
    <div class="prompt-acciones">
      <button class="guardar-prompt" id="btnGuardarPrompt" onclick="guardarPrompt()">Guardar cambios</button>
      <button class="restaurar-prompt" id="btnRestaurarPrompt" onclick="restaurarPrompt()">Restaurar original</button>
    </div>
  </div>
</div>

<div class="visor" id="visor" onclick="cerrarVisor()">
  <span class="cerrar-visor">&times;</span>
  <img id="visorImg" alt="Foto del cliente">
</div>

<script>
const $ = (id) => document.getElementById(id);
const app = $("app");
const navLateral = $("navLateral"), globo = $("globo"), punto = $("punto"), contador = $("contador");
const panelPrincipal = $("panelPrincipal"), listaConversaciones = $("listaConversaciones");
const chatsScroll = $("chatsScroll");
const filtroFechaEl = $("filtroFecha"), filtroDesde = $("filtroDesde"), filtroHasta = $("filtroHasta");
const btnFiltroHoy = $("btnFiltroHoy"), btnFiltroAyer = $("btnFiltroAyer"), btnFiltro7d = $("btnFiltro7d");
const btnFiltroLimpiar = $("btnFiltroLimpiar");
const buscadorEl = $("buscador"), inputBusqueda = $("inputBusqueda"), btnBorrarBusqueda = $("btnBorrarBusqueda");
const hiloConversacion = $("hiloConversacion"), tituloConv = $("tituloConv"), volver = $("volver");
const controlBot = $("controlBot"), switchBot = $("switchBot"), estadoBot = $("estadoBot"), avisoBot = $("avisoBot");
const btnResolverHeader = $("btnResolverHeader"), btnNombre = $("btnNombre");
const hiloMensajes = $("hiloMensajes");
const cajaResponder = $("cajaResponder"), textoResponder = $("textoResponder"), btnResponder = $("btnResponder");
const vistaBorradores = $("vistaBorradores"), listaBorradores = $("listaBorradores"), contadorBorr = $("contadorBorr");
const vistaPrompt = $("vistaPrompt"), textoPrompt = $("textoPrompt"), pillPersonalizado = $("pillPersonalizado");
const btnGuardarPrompt = $("btnGuardarPrompt"), btnRestaurarPrompt = $("btnRestaurarPrompt");
const vistaEjemplos = $("vistaEjemplos"), listaEjemplos = $("listaEjemplos"), contadorEjemplos = $("contadorEjemplos");
const vistaTendencias = $("vistaTendencias"), textoTendencias = $("textoTendencias"), contadorTendencias = $("contadorTendencias");
const vistaNovedades = $("vistaNovedades"), listaNovedades = $("listaNovedades"), contadorNovedades = $("contadorNovedades");
const vistaSeguimientos = $("vistaSeguimientos"), listaSeguimientos = $("listaSeguimientos"), btnSeguimientos = $("btnSeguimientos");
const vistaVentas = $("vistaVentas"), contenidoVentas = $("contenidoVentas"), periodosVentas = $("periodosVentas");
const vistaMejoras = $("vistaMejoras"), contenidoMejoras = $("contenidoMejoras"), contadorMejoras = $("contadorMejoras");

let vista = "chats";        // chats | borradores | prompt | conversacion
let telActual = null;
let ultimaFirmaLista = "";  // firma de la lista de chats (se repinta sola, no depende de "vista")
let ultimaFirma = "";       // firma de la conversacion abierta
let ultimaFirmaBorr = "";   // firma de la lista de borradores
let leadsPorTelefono = {};  // cache de la ultima lista de leads, para leer bot_activo al abrir un chat
let ultimosLeads = [];      // la ultima lista COMPLETA (sin filtrar) que trajo el servidor
let filtroDesdeVal = "";    // filtro de fecha de la lista de chats: "" = sin filtro
let filtroHastaVal = "";
let textoBusqueda = "";     // lo escrito en el buscador ("" = sin buscar)
let promptCargado = false;  // para no pisar lo que esta tipeando con cada polling de 4s

const escapar = (t) => { const d = document.createElement("div"); d.textContent = t ?? ""; return d.innerHTML; };
const iniciales = (tel) => String(tel).slice(-2);
// Iniciales del nombre (hasta 2 letras); sin nombre, los ultimos 2 digitos del numero como siempre.
const inicialesDe = (nombre, tel) => {
  if (!nombre) return iniciales(tel);
  const palabras = nombre.trim().split(" ").filter(Boolean);
  // Se saltean las palabras que arrancan con un simbolo, como "(mayorista": "Roberto (mayorista)" -> "R".
  const utiles = palabras.filter(p => !"([{<-_·|/&+.".includes(p[0]));
  return (utiles.length ? utiles : palabras).slice(0, 2).map(p => Array.from(p)[0]).join("").toUpperCase();
};
const estaAbajo = (el) => el.scrollTop + el.clientHeight >= el.scrollHeight - 120;

// La base guarda las horas en UTC y SQLite las devuelve sin zona ("2026-12-12T13:20:24").
// new Date() toma un texto sin zona como hora LOCAL, y mostraba todo 3 horas adelantado:
// si no trae zona, es UTC.
function aFecha(iso) {
  if (typeof iso === "string" && iso.includes("T") && !/([zZ]|[+-]\\d\\d:?\\d\\d)$/.test(iso)) return new Date(iso + "Z");
  return new Date(iso);
}

function fecha(iso) {
  if (!iso) return "";
  const d = aFecha(iso), hoy = new Date();
  const hora = d.toLocaleTimeString("es-AR", { hour: "2-digit", minute: "2-digit" });
  if (d.toDateString() === hoy.toDateString()) return hora;
  const ayer = new Date(hoy); ayer.setDate(hoy.getDate() - 1);
  if (d.toDateString() === ayer.toDateString()) return "ayer " + hora;
  return d.toLocaleDateString("es-AR", { day: "2-digit", month: "2-digit" }) + " " + hora;
}

let ultimoErrorMostrado = "";
function aviso(texto, tipo) {
  if (tipo === "error") {
    if (texto === ultimoErrorMostrado) return;  // no spamear el mismo error cada 4s
    ultimoErrorMostrado = texto;
    setTimeout(() => { if (ultimoErrorMostrado === texto) ultimoErrorMostrado = ""; }, 4000);
  }
  const d = document.createElement("div");
  d.className = "aviso " + (tipo === "error" ? "aviso-error" : "aviso-ok");
  d.textContent = (tipo === "error" ? "⚠️ " : "✅ ") + texto;
  document.body.appendChild(d);
  setTimeout(() => d.remove(), 2800);
}

async function pedir(ruta, opciones) {
  const r = await fetch(ruta, Object.assign({ credentials: "same-origin" }, opciones || {}));
  if (!r.ok) {
    let detalle = "Error " + r.status;
    if (r.status === 401) detalle = "Token invalido";
    else { try { detalle = (await r.json()).detail || detalle; } catch (e) {} }
    throw new Error(detalle);
  }
  return r.json();
}

// ── Pintado ────────────────────────────────────────────────────────────────

// ── Filtro por fecha de la lista de chats ───────────────────────────────────
// Filtra por la fecha LOCAL de "actualizado_en" (el dia del ultimo mensaje), no
// por UTC: asi "Hoy" coincide con lo que el humano que mira el panel considera
// "hoy", igual que ya hace fecha() para las etiquetas "ayer"/hora de cada chat.

function diaLocal(d) {
  const dt = d instanceof Date ? d : aFecha(d);
  const y = dt.getFullYear(), m = String(dt.getMonth() + 1).padStart(2, "0"), day = String(dt.getDate()).padStart(2, "0");
  return `${y}-${m}-${day}`;
}
function hoyLocal() { return diaLocal(new Date()); }
function sumarDias(diaStr, n) {
  const [y, m, d] = diaStr.split("-").map(Number);
  const dt = new Date(y, m - 1, d);
  dt.setDate(dt.getDate() + n);
  return diaLocal(dt);
}

function aplicarFiltroFecha(leads) {
  if (!filtroDesdeVal && !filtroHastaVal) return leads;
  return leads.filter(l => {
    const dia = diaLocal(l.actualizado_en);
    if (filtroDesdeVal && dia < filtroDesdeVal) return false;
    if (filtroHastaVal && dia > filtroHastaVal) return false;
    return true;
  });
}

function actualizarEstadoFiltro() {
  filtroDesdeVal = filtroDesde.value;
  filtroHastaVal = filtroHasta.value;
  const hoy = hoyLocal(), ayer = sumarDias(hoy, -1), hace7 = sumarDias(hoy, -6);
  btnFiltroHoy.classList.toggle("activo", filtroDesdeVal === hoy && filtroHastaVal === hoy);
  btnFiltroAyer.classList.toggle("activo", filtroDesdeVal === ayer && filtroHastaVal === ayer);
  btnFiltro7d.classList.toggle("activo", filtroDesdeVal === hace7 && filtroHastaVal === hoy);
  filtroFechaEl.classList.toggle("con-filtro", !!(filtroDesdeVal || filtroHastaVal));
  pintarChats(ultimosLeads);  // re-pinta al toque con lo que ya esta en cache...
  refrescar();                // ...y le pide al servidor los de ese rango, aunque sean viejos
}

// ── Buscador de clientes ──────────────────────────────────────────────────
// Busca en el servidor entre TODOS los contactos guardados (la lista normal trae
// solo los 50 que escribieron ultimo). Espera a que deje de tipear para no pedir
// una busqueda por cada letra.
let esperaBusqueda = null;
function actualizarBusqueda() {
  buscadorEl.classList.toggle("con-texto", !!inputBusqueda.value);
  clearTimeout(esperaBusqueda);
  esperaBusqueda = setTimeout(() => {
    const nuevo = inputBusqueda.value.trim();
    if (nuevo === textoBusqueda) return;
    textoBusqueda = nuevo;
    refrescar();
  }, 300);
}
inputBusqueda.addEventListener("input", actualizarBusqueda);
inputBusqueda.addEventListener("keydown", (e) => {
  if (e.key === "Escape") { inputBusqueda.value = ""; actualizarBusqueda(); }
});
btnBorrarBusqueda.addEventListener("click", () => {
  inputBusqueda.value = ""; actualizarBusqueda(); inputBusqueda.focus();
});

function rutaLeads() {
  const p = new URLSearchParams();
  if (textoBusqueda) p.set("q", textoBusqueda);
  if (filtroDesdeVal) p.set("desde", filtroDesdeVal);
  if (filtroHastaVal) p.set("hasta", filtroHastaVal);
  const qs = p.toString();
  return "/panel/datos/leads" + (qs ? "?" + qs : "");
}

function setRangoFiltro(desde, hasta) {
  filtroDesde.value = desde;
  filtroHasta.value = hasta;
  actualizarEstadoFiltro();
}

btnFiltroHoy.addEventListener("click", () => { const h = hoyLocal(); setRangoFiltro(h, h); });
btnFiltroAyer.addEventListener("click", () => { const a = sumarDias(hoyLocal(), -1); setRangoFiltro(a, a); });
btnFiltro7d.addEventListener("click", () => setRangoFiltro(sumarDias(hoyLocal(), -6), hoyLocal()));
btnFiltroLimpiar.addEventListener("click", () => setRangoFiltro("", ""));
filtroDesde.addEventListener("change", actualizarEstadoFiltro);
filtroHasta.addEventListener("change", actualizarEstadoFiltro);

function pintarChats(leads) {
  ultimosLeads = leads;
  // El chat abierto puede no estar en la lista nueva (se abrio desde una busqueda y
  // despues se borro la busqueda): se conservan sus datos para que el titulo siga
  // mostrando el nombre y funcionen "Editar nombre" y el control del bot.
  const abiertoPrevio = telActual && leadsPorTelefono[telActual];
  leadsPorTelefono = {};
  leads.forEach(l => { leadsPorTelefono[l.telefono] = l; });
  if (abiertoPrevio && !leadsPorTelefono[telActual]) leadsPorTelefono[telActual] = abiertoPrevio;

  // El boton "Ya atendido" del header depende de si la charla ABIERTA esta escalada,
  // asi que se actualiza cada vez que llega una lista nueva (polling o accion local),
  // no solo cuando se abre el chat.
  if (telActual) {
    const abierto = leadsPorTelefono[telActual];
    btnResolverHeader.style.display = abierto && abierto.escalado ? "inline-flex" : "none";
    actualizarTitulo();
  }

  const visibles = aplicarFiltroFecha(leads);
  contador.textContent = visibles.length + (visibles.length === 1 ? " chat" : " chats");
  if (!visibles.length) {
    chatsScroll.innerHTML = textoBusqueda
      ? '<p class="vacio"><span class="icono">&#128269;</span>No encontré ningún cliente con «' + escapar(textoBusqueda) + '»'
        + (filtroDesdeVal || filtroHastaVal ? " en ese rango de fechas" : "") + '.</p>'
      : leads.length || filtroDesdeVal || filtroHastaVal
      ? '<p class="vacio"><span class="icono">&#128197;</span>Nadie escribió en ese rango de fechas.</p>'
      : '<p class="vacio"><span class="icono">&#128172;</span>Todavía no escribió nadie.</p>';
    return;
  }
  // Los que necesitan atencion (esperan una persona, o ya la tienen atendiendo a
  // mano) van arriba.
  const necesitaAtencion = (l) => l.escalado || !l.bot_activo;
  const orden = visibles.slice().sort((a, b) => necesitaAtencion(b) - necesitaAtencion(a));
  chatsScroll.innerHTML = orden.map(l => `
    <div class="item-chat ${necesitaAtencion(l) ? "espera" : ""} ${l.telefono === telActual ? "seleccionado" : ""}"
         onclick="abrirChat('${escapar(l.telefono)}')">
      <div class="avatar">${escapar(inicialesDe(l.nombre, l.telefono))}</div>
      <div class="medio">
        <div class="tel">${l.nombre ? escapar(l.nombre) + '<span class="num-chico">' + escapar(l.telefono) + "</span>" : escapar(l.telefono)}
          ${l.escalado ? `<span class="etiqueta">espera persona</span><button type="button" class="btn-resolver"
            title="Ya le contestamos: sacar el aviso" onclick="event.stopPropagation(); resolverEscalado('${escapar(l.telefono)}')">&#10003;</button>` : ""}
          ${!l.bot_activo ? '<span class="etiqueta manual">modo manual</span>' : ""}
          ${l.cliente ? `<span class="etiqueta cliente" title="${escapar(l.cliente)}">&#128717;&#65039; ${escapar(l.cliente)}</span>` : ""}
        </div>
        <div class="ultimo">${l.ultimo_mensaje === TEXTO_FOTO ? "&#128247; Foto" : escapar(l.ultimo_mensaje)}</div>
      </div>
      <span class="cuando">${fecha(l.actualizado_en)}</span>
    </div>`).join("");
}

hiloMensajes.addEventListener("scroll", () => { pegarAbajo = estaAbajo(hiloMensajes); });

// Texto que se guarda cuando el cliente manda una foto sin escribir nada (ver
// providers/meta.py). Si la foto se puede mostrar, ese texto sobra.
const TEXTO_FOTO = "[el cliente envio una foto]";

// Las fotos se cargan DESPUES de pintar el hilo (su alto se conoce recien al bajar), asi
// que el scroll al final que se hace al pintar queda corto. Si la persona estaba pegada
// al final, se vuelve a bajar cada vez que termina de cargar una foto; si subio a leer
// mas arriba, no se la mueve.
let pegarAbajo = true;
function fotoCargada() { if (pegarAbajo) hiloMensajes.scrollTop = hiloMensajes.scrollHeight; }

// Fotos de producto que el bot le mando al cliente. Solo links https (vienen de Tienda Nube).
function htmlFotosEnviadas(fotos) {
  const validas = (fotos || []).filter(u => typeof u === "string" && u.startsWith("https://"));
  if (!validas.length) return "";
  return '<div class="fotos-enviadas">' + validas.map(u =>
    `<img class="img-msj" src="${escapar(u).replace(/"/g, "&quot;")}" alt="Foto enviada al cliente" loading="lazy"
      onload="fotoCargada()" onclick="event.stopPropagation(); abrirVisor(this.src)">`).join("") + "</div>";
}

function htmlImagen(id, extraClase) {
  return `<img class="img-msj ${extraClase || ""}" src="/panel/imagen/${Number(id)}" alt="Foto del cliente"
    onload="fotoCargada()" onclick="event.stopPropagation(); abrirVisor(this.src)">`;
}

function abrirVisor(src) { $("visorImg").src = src; $("visor").classList.add("abierto"); }
function cerrarVisor() { $("visor").classList.remove("abierto"); $("visorImg").removeAttribute("src"); }
document.addEventListener("keydown", (e) => { if (e.key === "Escape") cerrarVisor(); });

// Mensajes de la conversacion abierta por id, para que la estrella lea el texto sin ponerlo en el HTML.
let mensajesActuales = {};

async function guardarEjemplo(mensajeId) {
  const m = mensajesActuales[mensajeId];
  if (!m) return;
  // Se muestra el texto para poder editarlo antes: hay que sacar nombres u otros datos personales.
  const texto = prompt("Así va a quedar el ejemplo para el bot. Sacá nombres y otros datos personales antes de guardar:", m.content);
  if (texto === null || !texto.trim()) return;
  // Lo que habia escrito el cliente: tambien se le muestra al bot, asi que tambien se limpia.
  const previos = Object.values(mensajesActuales).filter(x => x.role === "user" && x.id < mensajeId);
  const previo = previos.length ? previos[previos.length - 1].content : "";
  const pregunta = prompt("Lo que había escrito el cliente (opcional). Sacá nombres y datos personales, o dejalo vacío para no incluirlo:", previo);
  if (pregunta === null) return;
  try {
    await pedir("/panel/accion/ejemplo", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ mensaje_id: mensajeId, respuesta: texto, pregunta }),
    });
    aviso("Guardado como ejemplo para el bot");
  } catch (e) {
    aviso(e.message, "error");
  }
}

function pintarConversacion(msgs, alFinal) {
  mensajesActuales = {};
  msgs.forEach(m => { mensajesActuales[m.id] = m; });
  hiloMensajes.innerHTML = msgs.length
    ? msgs.map((m, i) => {
        const tipo = m.remitente === "humano" ? "humano" : (m.role === "user" ? "cliente" : "bot");
        const etiqueta = tipo === "cliente" ? "Cliente" : (tipo === "humano" ? "Equipo" : "Pampi (IA)");
        const esNuevo = alFinal && i >= msgs.length - 1;
        let cuerpo = escapar(m.content);
        if (m.imagen_id != null) {
          const texto = m.content.trim() === TEXTO_FOTO ? "" : m.content;
          cuerpo = htmlImagen(m.imagen_id) + (texto ? `<span class="txt-img">${escapar(texto)}</span>` : "");
        }
        cuerpo += htmlFotosEnviadas(m.fotos);
        return `<div class="fila-msj ${tipo} ${esNuevo ? "nuevo" : ""}">
          <span class="etiqueta-msj">${etiqueta} · ${fecha(m.timestamp)}${tipo === "humano" ? ' <button type="button" class="btn-ejemplo" title="Guardar como ejemplo para el bot" onclick="guardarEjemplo(' + Number(m.id) + ')">&#11088;</button>' : ""}</span>
          <div class="cuerpo-msj">${cuerpo}</div>
        </div>`;
      }).join("")
    : '<p class="vacio"><span class="icono">&#128172;</span>Sin mensajes guardados.</p>';
}

let maxTendencias = 12000;

function contarTendencias() {
  contadorTendencias.textContent = textoTendencias.value.length + " / " + maxTendencias;
  contadorTendencias.classList.add("mostrar");
}

async function cargarTendencias() {
  try {
    const d = await pedir("/panel/datos/tendencias");
    maxTendencias = d.maximo;
    textoTendencias.value = d.texto;
    contarTendencias();
  } catch (e) {
    aviso(e.message, "error");
  }
}

async function guardarTendencias() {
  const texto = textoTendencias.value.trim();
  if (texto.length > maxTendencias) { aviso("La guía es demasiado larga", "error"); return; }
  if (!texto && !confirm("La guía está vacía: el bot va a asesorar sin ella. ¿Guardar igual?")) return;
  const btn = $("btnGuardarTendencias");
  btn.disabled = true;
  try {
    await pedir("/panel/accion/tendencias", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ texto }),
    });
    aviso("Guía guardada — ya la usa el bot");
  } catch (e) {
    aviso(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

let novedadesCache = [];

function fechaCorta(iso) {
  const [a, m, d] = iso.split("-");
  return d + "/" + m + "/" + a;
}

async function cargarNovedades() {
  try {
    const d = await pedir("/panel/datos/novedades");
    novedadesCache = d.novedades;
    const vigentes = d.novedades.filter(n => n.vigente).length;
    contadorNovedades.textContent = vigentes + (vigentes === 1 ? " activa" : " activas");
    $("novHasta").min = d.hoy;
    listaNovedades.innerHTML = d.novedades.length
      ? d.novedades.map(n => {
          const estado = n.vigente ? '<span class="seg-estado vigente">La usa el bot</span>'
            : n.activa === false ? '<span class="seg-estado">Pausada</span>'
            : '<span class="seg-estado">Vencida</span>';
          const id = escapar(n.id);
          return `
        <div class="ejemplo-card novedad-card${n.vigente ? "" : " apagada"}">
          <div class="titulo">${escapar(n.titulo)} ${estado}</div>
          <div class="meta">${n.hasta ? "Vigente hasta el " + fechaCorta(n.hasta) : "Sin fecha de fin"}</div>
          ${n.detalle ? '<div class="respuesta">' + escapar(n.detalle) + "</div>" : ""}
          <div class="acciones-nov">
            <button type="button" onclick="editarNovedad('${id}')">Editar</button>
            <button type="button" onclick="alternarNovedad('${id}')">${n.activa === false ? "Reactivar" : "Pausar"}</button>
            <button type="button" class="borrar" onclick="borrarNovedad('${id}')">Borrar</button>
          </div>
        </div>`;
        }).join("")
      : '<p class="vacio"><span class="icono">&#128227;</span>Todavía no hay novedades cargadas.</p>';
  } catch (e) {
    listaNovedades.innerHTML = '<p class="vacio">' + escapar(e.message) + "</p>";
  }
}

function limpiarFormNovedad() {
  $("formNovedad").reset();
  $("novId").value = "";
  $("btnGuardarNovedad").textContent = "Agregar novedad";
  $("btnCancelarNovedad").style.display = "none";
}

function editarNovedad(id) {
  const n = novedadesCache.find(x => x.id === id);
  if (!n) return;
  $("novId").value = n.id;
  $("novTitulo").value = n.titulo || "";
  $("novDetalle").value = n.detalle || "";
  $("novHasta").value = n.hasta || "";
  $("btnGuardarNovedad").textContent = "Guardar cambios";
  $("btnCancelarNovedad").style.display = "";
  vistaNovedades.scrollTop = 0;
  $("novTitulo").focus();
}

async function enviarNovedad(datos) {
  await pedir("/panel/accion/novedad", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(datos),
  });
}

async function guardarNovedad(ev) {
  ev.preventDefault();
  const id = $("novId").value;
  const previa = novedadesCache.find(x => x.id === id);
  const btn = $("btnGuardarNovedad");
  btn.disabled = true;
  try {
    await enviarNovedad({
      id,
      titulo: $("novTitulo").value.trim(),
      detalle: $("novDetalle").value.trim(),
      hasta: $("novHasta").value,
      activa: previa ? previa.activa !== false : true,
    });
    aviso(id ? "Novedad actualizada — ya la usa el bot" : "Novedad agregada — ya la usa el bot");
    limpiarFormNovedad();
    cargarNovedades();
  } catch (e) {
    aviso(e.message, "error");
  } finally {
    btn.disabled = false;
  }
}

async function alternarNovedad(id) {
  const n = novedadesCache.find(x => x.id === id);
  if (!n) return;
  try {
    await enviarNovedad({ ...n, activa: n.activa === false });
    aviso(n.activa === false ? "Novedad reactivada" : "Novedad pausada — el bot deja de usarla");
    cargarNovedades();
  } catch (e) {
    aviso(e.message, "error");
  }
}

async function borrarNovedad(id) {
  if (!confirm("¿Borrar esta novedad? El bot deja de usarla.")) return;
  try {
    await pedir("/panel/accion/novedad/" + encodeURIComponent(id) + "/borrar", { method: "POST" });
    if ($("novId").value === id) limpiarFormNovedad();
    aviso("Novedad borrada");
    cargarNovedades();
  } catch (e) {
    aviso(e.message, "error");
  }
}

let seguimientosActivo = false;

async function cargarSeguimientos() {
  try {
    const d = await pedir("/panel/datos/seguimientos");
    seguimientosActivo = d.activo;
    btnSeguimientos.textContent = d.activo ? "Activado" : "Desactivado";
    btnSeguimientos.classList.toggle("on", d.activo);
    const etiquetas = { enviado: "enviado", borrador: "en borrador", descartado: "descartado", error: "error" };
    listaSeguimientos.innerHTML = d.items.length
      ? d.items.map(s => `
        <div class="ejemplo-card">
          <div class="pregunta"><b>${escapar(s.nombre || s.telefono)} · ${fecha(s.creado_en)}<span class="seg-estado ${escapar(s.estado)}">${escapar(etiquetas[s.estado] || s.estado)}</span>${
            s.respondio === true ? '<span class="seg-estado">respondió</span>' : ""}</b>${escapar(s.motivo || "")}</div>
          ${s.mensaje ? '<div class="respuesta">' + escapar(s.mensaje) + "</div>" : ""}
          <button type="button" class="borrar" style="color:var(--azul)" onclick="irAlChat('${escapar(s.telefono)}')">Ver chat</button>
        </div>`).join("")
      : '<p class="vacio"><span class="icono">&#128276;</span>Todavía no hay seguimientos.</p>';
  } catch (e) {
    listaSeguimientos.innerHTML = '<p class="vacio">' + escapar(e.message) + "</p>";
  }
}

async function alternarSeguimientos() {
  const nuevo = !seguimientosActivo;
  if (nuevo && !confirm("¿Activar el seguimiento? El bot va a escribirles a clientes que consultaron y no compraron.")) return;
  try {
    await pedir("/panel/accion/seguimientos", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ activo: nuevo }),
    });
    aviso(nuevo ? "Seguimiento activado" : "Seguimiento desactivado");
    cargarSeguimientos();
  } catch (e) {
    aviso(e.message, "error");
  }
}

let diasVentas = 30;

function pesos(n) {
  return "$" + Math.round(n || 0).toLocaleString("es-AR");
}

async function cargarVentas() {
  contenidoVentas.innerHTML = '<p class="vacio">Calculando…</p>';
  try {
    const d = await pedir("/panel/datos/ventas?dias=" + diasVentas);
    const r = d.resumen;
    const kpis = [
      [r.contactos, "contactos que escribieron"],
      [r.compradores + " (" + r.conversion + "%)", "compraron"],
      [pesos(r.monto), "vendido por WhatsApp"],
      [pesos(r.ticket_promedio), "ticket promedio"],
      [r.dias_hasta_comprar === null ? "—" : r.dias_hasta_comprar + " días", "de la charla a la compra"],
    ].map(([n, l]) => `<div class="kpi"><div class="num">${escapar(String(n))}</div><div class="lbl">${escapar(l)}</div></div>`).join("");

    const embudoHtml = d.embudo.map(e => `
      <div class="embudo-fila ${escapar(e.clave)}">
        <div>${escapar(e.nombre)}</div>
        <div class="embudo-barra"><div style="width:${Math.max(e.porcentaje, 0)}%"></div></div>
        <div class="cant"><b>${e.cantidad}</b> · ${e.porcentaje}%</div>
      </div>`).join("");

    const recontactar = d.recontactar.length
      ? `<table class="tabla-ventas"><thead><tr><th>Cliente</th><th>Qué preguntó</th><th>Último mensaje</th><th></th></tr></thead><tbody>${
          d.recontactar.map(x => `<tr>
            <td><b>${escapar(x.nombre || x.telefono)}</b>${x.pedido_sin_pagar ? '<br><span class="etiqueta cliente">pedido #' + escapar(String(x.pedido_sin_pagar)) + " sin pagar</span>" : ""}</td>
            <td>${escapar(x.pregunta)}</td>
            <td>${fecha(x.ultimo_en)}</td>
            <td><button type="button" class="borrar" style="color:var(--azul)" onclick="irAlChat('${escapar(x.telefono)}')">Ver chat</button></td>
          </tr>`).join("")}</tbody></table>`
      : '<p class="vacio" style="padding:18px">Nadie para recontactar en los últimos 7 días.</p>';

    const ventas = d.ventas.length
      ? `<table class="tabla-ventas"><thead><tr><th>Fecha</th><th>Cliente</th><th>Pedido</th><th>Productos</th><th style="text-align:right">Total</th><th></th></tr></thead><tbody>${
          d.ventas.map(v => `<tr>
            <td>${escapar(fechaCorta(v.fecha))}</td>
            <td>${escapar(v.nombre || v.telefono)}</td>
            <td>#${escapar(String(v.numero || ""))}</td>
            <td>${escapar(v.productos.join(" · "))}</td>
            <td class="monto">${pesos(v.total)}</td>
            <td><button type="button" class="borrar" style="color:var(--azul)" onclick="irAlChat('${escapar(v.telefono)}')">Ver chat</button></td>
          </tr>`).join("")}</tbody></table>`
      : '<p class="vacio" style="padding:18px">Todavía no hay ventas atribuidas en este período.</p>';

    const top = d.top_productos.length
      ? d.top_productos.map(t => `<div>${t.cantidad} × ${escapar(t.nombre)}</div>`).join("")
      : '<div class="ventas-nota">Sin ventas en el período.</div>';

    contenidoVentas.innerHTML = `
      ${d.pedidos_listos ? "" : '<div class="ejemplo-card">⏳ Los pedidos de Tienda Nube se están cargando: las ventas pueden aparecer en 0 por un minuto.</div>'}
      <div class="kpis">${kpis}</div>
      <div class="ejemplo-card"><div class="pregunta"><b>Embudo · ${escapar(fechaCorta(d.desde))} al ${escapar(fechaCorta(d.hasta))}</b></div>${embudoHtml}
        <p class="ventas-nota">"Preguntaron cómo comprar" se detecta por palabras (pago, cuotas, transferencia, envío, retiro, reservar, "lo quiero"), sin contar consultas de posventa.</p></div>
      <div class="ejemplo-card"><div class="pregunta"><b>Para recontactar · preguntaron cómo comprar en los últimos 7 días y no compraron</b></div>${recontactar}</div>
      <div class="ejemplo-card"><div class="pregunta"><b>Ventas atribuidas a WhatsApp</b></div>${ventas}
        <p class="ventas-nota">Si compró con otro celular (el de un familiar, por ejemplo) la venta no se puede atribuir: el número real puede ser algo mayor.</p></div>
      <div class="ejemplo-card"><div class="pregunta"><b>Lo más vendido por WhatsApp</b></div>${top}</div>`;
  } catch (e) {
    contenidoVentas.innerHTML = '<p class="vacio">' + escapar(e.message) + "</p>";
  }
}

periodosVentas.addEventListener("click", (e) => {
  const b = e.target.closest("button[data-dias]");
  if (!b) return;
  periodosVentas.querySelectorAll("button").forEach(x => x.classList.toggle("activo", x === b));
  diasVentas = Number(b.dataset.dias);
  cargarVentas();
});

let esperaRevision = null;

async function cargarMejoras() {
  try {
    const d = await pedir("/panel/datos/mejoras");
    contadorMejoras.textContent = d.pendientes.length ? d.pendientes.length + " pendientes" : "al día";
    const u = d.ultima;
    const ultima = u
      ? `<div class="ejemplo-card">
          <div class="pregunta"><b>Última revisión · ${escapar(fechaCorta(u.fecha))}</b></div>
          <div class="respuesta">${escapar(u.resumen || "")}</div>
          <p class="ventas-nota">${u.charlas} charlas revisadas · ${u.mejoras} propuestas · costo US$ ${Number(u.costo_usd || 0).toFixed(2)}${u.error ? " · ⚠️ " + escapar(u.error) : ""}</p>
          <div class="mejora-botones"><button type="button" id="btnRevisarAhora" ${d.en_curso ? "disabled" : ""}>${d.en_curso ? "Revisando… (1 o 2 minutos)" : "Revisar las charlas de hoy ahora"}</button></div>
        </div>`
      : `<div class="ejemplo-card"><div class="respuesta">Todavía no hubo ninguna revisión. La primera corre esta noche a las 23:30.</div>
          <div class="mejora-botones"><button type="button" id="btnRevisarAhora" ${d.en_curso ? "disabled" : ""}>${d.en_curso ? "Revisando… (1 o 2 minutos)" : "Revisar las charlas de hoy ahora"}</button></div></div>`;

    const pendientes = d.pendientes.length
      ? d.pendientes.map(m => `
        <div class="ejemplo-card mejora-card ${escapar(m.gravedad)}" data-id="${m.id}">
          <div class="mejora-tags">
            <span class="mejora-tag ${m.tipo === "regla" ? "regla" : ""}">${m.tipo === "regla" ? "Regla para Pampi" : "Tarea para el equipo"}</span>
            <span class="mejora-tag">gravedad ${escapar(m.gravedad)}</span>
            <span style="color:var(--tenue)">charlas del ${escapar(fechaCorta(m.fecha))}</span>
          </div>
          <div class="mejora-titulo">${escapar(m.titulo)}</div>
          <div class="pregunta"><b>Qué pasó</b>${escapar(m.problema)}</div>
          <div class="pregunta"><b>${m.tipo === "regla" ? "Regla propuesta (la podés editar)" : "Qué hacer"}</b></div>
          ${m.tipo === "regla"
            ? `<textarea>${escapar(m.propuesta)}</textarea>`
            : `<div class="respuesta">${escapar(m.propuesta)}</div>`}
          <div class="mejora-botones">
            <button type="button" class="ok" data-accion="aprobar">${m.tipo === "regla" ? "Aprobar y aplicar" : "Marcar hecha"}</button>
            <button type="button" data-accion="descartar">Descartar</button>
            ${m.chats.map((c, i) => `<button type="button" class="chat" data-chat="${escapar(c.telefono)}">Ver chat${m.chats.length > 1 ? " " + (i + 1) : ""}${c.nombre ? " · " + escapar(c.nombre) : ""}</button>`).join("")}
          </div>
        </div>`).join("")
      : '<p class="vacio" style="padding:18px">No hay propuestas pendientes.</p>';

    const reglas = d.reglas.length
      ? d.reglas.map(r => `<div class="regla-activa" data-id="${r.id}"><div>${escapar(r.propuesta)}</div><button type="button" data-accion="quitar">Quitar</button></div>`).join("")
      : '<p class="ventas-nota">Todavía no hay reglas aprobadas.</p>';

    contenidoMejoras.innerHTML = `${ultima}
      ${pendientes}
      <div class="ejemplo-card"><div class="pregunta"><b>Reglas activas · ${d.reglas.length} de ${d.max_reglas}</b></div>${reglas}
        <p class="ventas-nota">Estas reglas se suman a las instrucciones de Pampi en cada mensaje. Quitar una no borra nada más.</p></div>`;

    clearTimeout(esperaRevision);
    if (d.en_curso && vista === "mejoras") esperaRevision = setTimeout(cargarMejoras, 8000);
  } catch (e) {
    contenidoMejoras.innerHTML = '<p class="vacio">' + escapar(e.message) + "</p>";
  }
}

contenidoMejoras.addEventListener("click", async (e) => {
  const boton = e.target.closest("button");
  if (!boton) return;
  if (boton.id === "btnRevisarAhora") {
    boton.disabled = true;
    try {
      await pedir("/panel/accion/revision", { method: "POST" });
      aviso("Revisando las charlas de hoy…");
    } catch (err) { aviso(err.message, "error"); }
    cargarMejoras();
    return;
  }
  if (boton.dataset.chat) { irAlChat(boton.dataset.chat); return; }
  const accion = boton.dataset.accion;
  const fila = boton.closest("[data-id]");
  if (!accion || !fila) return;
  if (accion === "quitar" && !confirm("¿Quitar esta regla? Pampi deja de seguirla desde el próximo mensaje.")) return;
  const area = fila.querySelector("textarea");
  const cuerpo = { accion };
  if (accion === "aprobar" && area) {
    if (!area.value.trim()) { aviso("La regla no puede quedar vacía", "error"); return; }
    cuerpo.texto = area.value;
  }
  boton.disabled = true;
  try {
    await pedir("/panel/accion/mejora/" + fila.dataset.id, {
      method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(cuerpo),
    });
    aviso({ aprobar: area ? "Regla aplicada: Pampi la usa desde el próximo mensaje" : "Tarea marcada como hecha", descartar: "Propuesta descartada", quitar: "Regla quitada" }[accion]);
  } catch (err) { aviso(err.message, "error"); }
  cargarMejoras();
});

function irAlChat(telefono) {
  const btn = document.querySelector('.nav-btn[data-vista="chats"]');
  if (btn) btn.click();
  setTimeout(() => abrirChat(telefono), 300);
}

async function cargarEjemplos() {
  try {
    const d = await pedir("/panel/datos/ejemplos");
    contadorEjemplos.textContent = d.ejemplos.length + " de " + d.maximo;
    listaEjemplos.innerHTML = d.ejemplos.length
      ? d.ejemplos.map(e => `
        <div class="ejemplo-card">
          ${e.pregunta ? '<div class="pregunta"><b>El cliente escribió</b>' + escapar(e.pregunta) + "</div>" : ""}
          <div class="respuesta"><b>El equipo contestó</b>${escapar(e.respuesta)}</div>
          <button type="button" class="borrar" onclick="borrarEjemplo(${Number(e.id)})">Borrar</button>
        </div>`).join("")
      : '<p class="vacio"><span class="icono">&#11088;</span>Todavía no hay ejemplos guardados.</p>';
  } catch (e) {
    listaEjemplos.innerHTML = '<p class="vacio">' + escapar(e.message) + "</p>";
  }
}

async function borrarEjemplo(id) {
  if (!confirm("¿Borrar este ejemplo? El bot deja de usarlo.")) return;
  try {
    await pedir("/panel/accion/ejemplo/" + id + "/borrar", { method: "POST" });
    aviso("Ejemplo borrado");
    cargarEjemplos();
  } catch (e) {
    aviso(e.message, "error");
  }
}

function pintarBorradores(bs) {
  contadorBorr.textContent = bs.length ? bs.length + " esperando" : "al día";
  if (!bs.length) {
    listaBorradores.innerHTML = '<p class="vacio"><span class="icono">&#9989;</span>No hay nada para aprobar.</p>';
    return;
  }
  listaBorradores.innerHTML = bs.map(b => `
    <div class="tarjeta" id="b${b.id}">
      <div class="de"><b>${escapar(b.nombre || b.telefono)}</b>${b.nombre ? " &middot; " + escapar(b.telefono) : ""} &middot; ${fecha(b.creado_en)}</div>
      <div class="dijo"><b>El cliente escribió</b>${b.imagen_id != null ? htmlImagen(b.imagen_id, "img-msj-borrador") : ""}${
        b.imagen_id != null && b.mensaje_cliente.trim() === TEXTO_FOTO ? "" : escapar(b.mensaje_cliente)}</div>
      <textarea class="txt-borrador" id="t${b.id}">${escapar(b.respuesta)}</textarea>
      <div class="acciones">
        <button class="enviar" onclick="resolver(${b.id},'aprobar')">Enviar</button>
        <button class="tirar" onclick="resolver(${b.id},'descartar')">Descartar</button>
      </div>
    </div>`).join("");
}

// ── Acciones ───────────────────────────────────────────────────────────────

async function resolver(id, accion) {
  const tarjeta = $("b" + id);
  const botones = tarjeta.querySelectorAll("button");
  if (accion === "aprobar" && !confirm("Se le envia este mensaje al cliente por WhatsApp. ¿Confirmas?")) return;
  botones.forEach(b => b.disabled = true);
  try {
    const r = await pedir("/panel/accion/borrador/" + id, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ accion, texto: $("t" + id).value }),
    });
    tarjeta.remove();
    aviso(r.estado === "enviado" ? "Enviado al cliente" : "Descartado");
    ultimaFirmaBorr = "";
    refrescar();
  } catch (e) {
    botones.forEach(b => b.disabled = false);
    aviso(e.message, "error");
  }
}

function actualizarControlBot(activo) {
  switchBot.checked = activo;
  estadoBot.textContent = activo ? "Bot activo" : "Modo manual";
  avisoBot.style.display = activo ? "flex" : "none";
}

function actualizarTitulo() {
  const lead = telActual && leadsPorTelefono[telActual];
  tituloConv.textContent = lead && lead.nombre ? lead.nombre : (telActual || "");
  // El numero no se muestra al lado del nombre, pero queda a mano al pasar el mouse.
  tituloConv.title = telActual || "";
}

async function editarNombre() {
  const lead = leadsPorTelefono[telActual];
  if (!lead) return;
  // Se parte del nombre puesto a mano, no del de WhatsApp: asi se ve si hay uno propio que corregir.
  const texto = prompt(
    "Nombre para este contacto (vacío = volver al nombre de WhatsApp):",
    lead.nombre_manual || lead.nombre || ""
  );
  if (texto === null) return;  // canceló
  await guardarNombre(texto);
}

async function guardarNombre(nombre) {
  try {
    await pedir("/panel/accion/nombre/" + encodeURIComponent(telActual), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ nombre }),
    });
    aviso("Nombre guardado");
    ultimaFirmaLista = "";
    await refrescar();
  } catch (e) {
    aviso(e.message, "error");
  }
}

function abrirChat(telefono) {
  vista = "conversacion"; telActual = telefono; ultimaFirma = "";
  app.classList.add("chat-abierto");
  btnNombre.style.display = "inline-block";
  actualizarTitulo();
  controlBot.style.display = "flex";
  cajaResponder.style.display = "flex";
  const lead = leadsPorTelefono[telefono];
  actualizarControlBot(lead ? lead.bot_activo !== false : true);
  pintarChats(ultimosLeads);  // repinta para resaltar el seleccionado
  refrescar(true);
}

function cerrarChat() {
  telActual = null; ultimaFirma = "";
  app.classList.remove("chat-abierto");
  tituloConv.textContent = "Elegí una conversación";
  btnNombre.style.display = "none";
  controlBot.style.display = "none";
  btnResolverHeader.style.display = "none";
  cajaResponder.style.display = "none";
  avisoBot.style.display = "none";
  hiloMensajes.innerHTML = '<p class="vacio"><span class="icono">&#128172;</span>Elegí un chat de la lista</p>';
}

volver.onclick = () => { vista = "chats"; cerrarChat(); refrescar(); };

async function resolverEscalado(telefono) {
  if (!telefono) return;
  try {
    await pedir("/panel/accion/resolver/" + encodeURIComponent(telefono), { method: "POST" });
    if (leadsPorTelefono[telefono]) leadsPorTelefono[telefono].escalado = false;
    pintarChats(ultimosLeads);
    aviso("Marcado como atendido");
  } catch (e) {
    aviso(e.message, "error");
  }
}

switchBot.onchange = async () => {
  const activo = switchBot.checked;
  switchBot.disabled = true;
  try {
    await pedir("/panel/accion/bot/" + encodeURIComponent(telActual), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ activo }),
    });
    actualizarControlBot(activo);
    if (leadsPorTelefono[telActual]) leadsPorTelefono[telActual].bot_activo = activo;
    aviso(activo ? "Bot activo" : "Bot pausado");
  } catch (e) {
    switchBot.checked = !activo; // revierte el visual si fallo
    aviso(e.message, "error");
  } finally {
    switchBot.disabled = false;
  }
};

function ajustarAlturaTextarea() {
  textoResponder.style.height = "auto";
  textoResponder.style.height = Math.min(textoResponder.scrollHeight, 100) + "px";
}
textoResponder.addEventListener("input", ajustarAlturaTextarea);
textoResponder.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); enviarManual(); }
});

async function enviarManual() {
  const texto = textoResponder.value.trim();
  if (!texto || !telActual) return;
  btnResponder.disabled = true;
  try {
    await pedir("/panel/accion/responder/" + encodeURIComponent(telActual), {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ texto }),
    });
    textoResponder.value = "";
    ajustarAlturaTextarea();
    ultimaFirma = "";
    refrescar(true);
  } catch (e) {
    aviso(e.message, "error");
  } finally {
    btnResponder.disabled = false;
  }
}

async function cargarPrompt() {
  const d = await pedir("/panel/datos/prompt");
  textoPrompt.value = d.prompt;
  pillPersonalizado.classList.toggle("mostrar", d.personalizado);
  promptCargado = true;
}

async function guardarPrompt() {
  const texto = textoPrompt.value.trim();
  if (!texto) { aviso("El prompt no puede quedar vacío", "error"); return; }
  btnGuardarPrompt.disabled = true;
  try {
    await pedir("/panel/accion/prompt", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ texto }),
    });
    pillPersonalizado.classList.add("mostrar");
    aviso("Prompt actualizado — ya está en uso");
  } catch (e) {
    aviso(e.message, "error");
  } finally {
    btnGuardarPrompt.disabled = false;
  }
}

async function restaurarPrompt() {
  if (!confirm("¿Volver al prompt original del repositorio? Se pierde lo que hayas personalizado.")) return;
  btnRestaurarPrompt.disabled = true;
  try {
    const d = await pedir("/panel/accion/prompt/restaurar", { method: "POST" });
    textoPrompt.value = d.prompt;
    pillPersonalizado.classList.remove("mostrar");
    aviso("Prompt restaurado al original");
  } catch (e) {
    aviso(e.message, "error");
  } finally {
    btnRestaurarPrompt.disabled = false;
  }
}

navLateral.addEventListener("click", (e) => {
  const boton = e.target.closest(".nav-btn[data-vista]");
  if (!boton) return;
  navLateral.querySelectorAll(".nav-btn[data-vista]").forEach(b => b.classList.remove("activa"));
  boton.classList.add("activa");
  vista = boton.dataset.vista;
  app.classList.toggle("vista-secundaria", vista === "borradores" || vista === "prompt" || vista === "ejemplos" || vista === "seguimientos" || vista === "tendencias" || vista === "novedades" || vista === "ventas" || vista === "mejoras");
  if (vista !== "conversacion") cerrarChat();
  if (vista === "prompt" && !promptCargado) cargarPrompt().catch(e => aviso(e.message, "error"));
  if (vista === "ejemplos") cargarEjemplos();
  if (vista === "seguimientos") cargarSeguimientos();
  if (vista === "tendencias") cargarTendencias();
  if (vista === "novedades") cargarNovedades();
  if (vista === "ventas") cargarVentas();
  if (vista === "mejoras") cargarMejoras();
  refrescar();
});

// ── Refresco en vivo ───────────────────────────────────────────────────────
// Cada 4 segundos, y solo se repinta lo que cambio (se compara una firma por
// panel): repintar siempre reiniciaria el scroll y perderia lo que se este
// editando en un borrador.

async function refrescar(forzarAbajo) {
  if (document.hidden) return;
  punto.classList.add("on");
  try {
    vistaVentas.style.display = vista === "ventas" ? "flex" : "none";
    vistaMejoras.style.display = vista === "mejoras" ? "flex" : "none";
    if (vista === "ventas" || vista === "mejoras") {
      // Como los seguimientos: se calcula al entrar o al cambiar el periodo, no cada 4 s.
      [panelPrincipal, vistaBorradores, vistaPrompt, vistaEjemplos, vistaSeguimientos, vistaTendencias, vistaNovedades]
        .forEach(v => { v.style.display = "none"; });
      return;
    }
    if (vista === "borradores") {
      panelPrincipal.style.display = "none";
      vistaBorradores.style.display = "flex";
      vistaPrompt.style.display = "none";
      vistaEjemplos.style.display = "none";
      vistaSeguimientos.style.display = "none";
      vistaTendencias.style.display = "none";
      vistaNovedades.style.display = "none";
      const bs = await pedir("/panel/datos/borradores");
      globo.textContent = bs.length; globo.style.display = bs.length ? "inline-block" : "none";
      const firma = JSON.stringify(bs.map(b => b.id));
      if (firma !== ultimaFirmaBorr) { pintarBorradores(bs); ultimaFirmaBorr = firma; }
      return;
    }

    if (vista === "prompt") {
      // No se re-pide cada 4s a propósito: pisaría lo que la persona esté tipeando.
      // Se carga una sola vez al entrar (ver el click handler de navLateral).
      panelPrincipal.style.display = "none";
      vistaBorradores.style.display = "none";
      vistaEjemplos.style.display = "none";
      vistaSeguimientos.style.display = "none";
      vistaTendencias.style.display = "none";
      vistaNovedades.style.display = "none";
      vistaPrompt.style.display = "flex";
      return;
    }

    if (vista === "ejemplos") {
      // Como el prompt: se carga al entrar y despues de cada cambio, no cada 4 segundos.
      panelPrincipal.style.display = "none";
      vistaBorradores.style.display = "none";
      vistaPrompt.style.display = "none";
      vistaSeguimientos.style.display = "none";
      vistaTendencias.style.display = "none";
      vistaNovedades.style.display = "none";
      vistaEjemplos.style.display = "flex";
      return;
    }

    if (vista === "seguimientos") {
      // Como los ejemplos: se carga al entrar y despues de cada cambio.
      panelPrincipal.style.display = "none";
      vistaBorradores.style.display = "none";
      vistaPrompt.style.display = "none";
      vistaEjemplos.style.display = "none";
      vistaTendencias.style.display = "none";
      vistaNovedades.style.display = "none";
      vistaSeguimientos.style.display = "flex";
      return;
    }

    if (vista === "tendencias") {
      // Como el prompt: se carga al entrar, no cada 4 s (pisaria lo que se esta tipeando).
      panelPrincipal.style.display = "none";
      vistaBorradores.style.display = "none";
      vistaPrompt.style.display = "none";
      vistaEjemplos.style.display = "none";
      vistaSeguimientos.style.display = "none";
      vistaTendencias.style.display = "flex";
      vistaNovedades.style.display = "none";
      return;
    }

    if (vista === "novedades") {
      // Como los ejemplos: se carga al entrar y despues de cada cambio (no pisa el formulario).
      panelPrincipal.style.display = "none";
      vistaBorradores.style.display = "none";
      vistaPrompt.style.display = "none";
      vistaEjemplos.style.display = "none";
      vistaSeguimientos.style.display = "none";
      vistaTendencias.style.display = "none";
      vistaNovedades.style.display = "flex";
      return;
    }

    panelPrincipal.style.display = "flex";
    vistaBorradores.style.display = "none";
    vistaPrompt.style.display = "none";
    vistaEjemplos.style.display = "none";
    vistaSeguimientos.style.display = "none";
    vistaTendencias.style.display = "none";
    vistaNovedades.style.display = "none";

    // La lista de chats se mantiene al dia siempre: en desktop queda visible al
    // lado del hilo, y en mobile es la pantalla de cuando no hay chat abierto.
    const ruta = rutaLeads();
    const [leads, bs] = await Promise.all([
      pedir(ruta),
      pedir("/panel/datos/borradores").catch(() => []),
    ]);
    globo.textContent = bs.length; globo.style.display = bs.length ? "inline-block" : "none";
    // Si mientras tanto cambio la busqueda o el filtro, esta respuesta ya no sirve:
    // la que corresponde viene en camino y no hay que pisarla con la vieja.
    if (ruta !== rutaLeads()) return;
    const firmaLista = ruta + JSON.stringify(leads.map(l => l.telefono + l.actualizado_en + l.escalado + l.bot_activo + l.nombre + l.cliente));
    if (firmaLista !== ultimaFirmaLista) { pintarChats(leads); ultimaFirmaLista = firmaLista; }

    if (vista === "conversacion" && telActual) {
      const msgs = await pedir("/panel/datos/conversacion/" + encodeURIComponent(telActual));
      const firma = JSON.stringify(msgs.map(m => m.timestamp + m.content.length));
      if (firma !== ultimaFirma) {
        const abajo = forzarAbajo || estaAbajo(hiloMensajes);
        pintarConversacion(msgs, ultimaFirma !== "");
        ultimaFirma = firma;
        pegarAbajo = abajo;
        if (abajo) hiloMensajes.scrollTop = hiloMensajes.scrollHeight;
      }
    }
  } catch (e) {
    aviso(e.message, "error");
  } finally {
    setTimeout(() => punto.classList.remove("on"), 600);
  }
}

setInterval(refrescar, 4000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refrescar(); });
refrescar();

function leerCookie(nombre) {
  const fila = document.cookie.split("; ").find(f => f.startsWith(nombre + "="));
  return fila ? decodeURIComponent(fila.split("=")[1]) : "";
}
$("linkMetricas").href = "/panel/dashboard?token=" + encodeURIComponent(
  new URLSearchParams(location.search).get("token") || leerCookie("panel_token")
);
</script>
</body>
</html>
"""


DASHBOARD_PAGINA = """<!doctype html>
<html lang="es">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Pampi — Métricas</title>
<script>
(function () {
  var oscuroDelSistema = window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches;
  function elegido() { try { return localStorage.getItem("panel_tema"); } catch (e) { return null; } }
  function aplicar(oscuro) {
    document.documentElement.setAttribute("data-theme", oscuro ? "dark" : "light");
    var botones = document.querySelectorAll("[data-tema-btn]");
    for (var i = 0; i < botones.length; i++) {
      botones[i].innerHTML = (oscuro ? "&#9728;&#65039;" : "&#127769;") + ' <span class="txt">' + (oscuro ? "Modo claro" : "Modo oscuro") + "</span>";
    }
  }
  var guardado = elegido();
  aplicar(guardado ? guardado === "oscuro" : oscuroDelSistema);
  document.addEventListener("DOMContentLoaded", function () { aplicar(document.documentElement.getAttribute("data-theme") === "dark"); });
  window.alternarTema = function () {
    var oscuro = document.documentElement.getAttribute("data-theme") !== "dark";
    try { localStorage.setItem("panel_tema", oscuro ? "oscuro" : "claro"); } catch (e) {}
    aplicar(oscuro);
  };
  // Si nunca eligio a mano, acompaña al sistema cuando este cambia.
  if (window.matchMedia) {
    window.matchMedia("(prefers-color-scheme: dark)").addEventListener("change", function (e) {
      if (!elegido()) aplicar(e.matches);
    });
  }
})();
</script>
<style>
  :root {
    --fondo:#fff; --panel:#fff; --borde:#dfe1e8;
    --texto:#181a25; --suave:#8a8d99; --tenue:#b0b3bf;
    --acento:#3b6fe0; --acento-suave:#eef2ff;
    --verde:#16a34a;
    --sombra:0 1px 3px rgba(15,23,42,.07), 0 1px 1px rgba(15,23,42,.05);
    --cabecera:rgba(255,255,255,.85); --borde-fuerte:#c7cbd6; --linea:#eef0f4;
    --ambar:#b3760f; --ambar-bg:#fdf6ea; --alerta:#d0483f; --alerta-bg:#fdf2f1; --barra-fin:#a9c0f5;
    color-scheme:light;
  }
  :root[data-theme="dark"] {
    --fondo:#0b0d14; --panel:#12141e; --borde:#22242f;
    --texto:#eceef3; --suave:#8b8e9c; --tenue:#565866;
    --acento:#5b86ec; --acento-suave:#1a2236;
    --verde:#34d399;
    --sombra:0 1px 3px rgba(0,0,0,.3);
    --cabecera:rgba(11,13,20,.85); --borde-fuerte:#3a3d4d; --linea:#1c1f2b;
    --ambar:#e0b256; --ambar-bg:#241d0e; --alerta:#e77b73; --alerta-bg:#2a1614; --barra-fin:#2a3a63;
    color-scheme:dark;
  }
  * { box-sizing:border-box; -webkit-tap-highlight-color:transparent; }
  body {
    margin:0; min-height:100vh; color:var(--texto);
    font:14.5px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
    background:var(--fondo);
    padding-bottom:48px;
  }
  header { position:sticky; top:0; z-index:10; backdrop-filter:blur(14px);
    background:var(--cabecera); border-bottom:1px solid var(--borde); }
  .barra { max-width:900px; margin:0 auto; display:flex; align-items:center; gap:14px; padding:20px 22px; }
  .volver { color:var(--suave); text-decoration:none; font-size:18px; line-height:1; flex-shrink:0;
    transition:color .15s; }
  .volver:hover { color:var(--texto); }
  .titulos { flex:1; min-width:0; }
  .titulos h1 {
    margin:0; font-size:16.5px; font-weight:600; letter-spacing:.2px; color:var(--texto);
  }
  .titulos h1 b { color:var(--acento); font-weight:600; }
  .titulos p { margin:3px 0 0; font-size:11.5px; color:var(--tenue); letter-spacing:.5px; }
  .vivo { display:flex; align-items:center; gap:6px; font-size:11px; color:var(--suave);
    letter-spacing:.4px; flex-shrink:0; }
  .punto { width:6px; height:6px; border-radius:50%; background:var(--verde);
    animation:latido 2.4s infinite; }
  @keyframes latido { 0%,100%{opacity:.9} 50%{opacity:.35} }

  main { max-width:900px; margin:0 auto; padding:28px 22px 8px; }

  .grid { display:grid; grid-template-columns:repeat(auto-fit, minmax(160px,1fr)); gap:14px; margin-bottom:34px; }
  .tarjeta {
    background:var(--panel); border:1px solid var(--borde); border-radius:16px;
    padding:20px 20px 18px; box-shadow:var(--sombra); transition:border-color .2s, transform .15s;
  }
  .tarjeta:hover { border-color:var(--borde-fuerte); transform:translateY(-1px); }
  .tarjeta .etiqueta { font-size:10.5px; color:var(--tenue); text-transform:uppercase;
    letter-spacing:1px; font-weight:600; margin-bottom:10px; }
  .tarjeta .valor { font-size:28px; font-weight:600; font-variant-numeric:tabular-nums;
    letter-spacing:-.01em; color:var(--texto); }
  .tarjeta .sub { font-size:12px; color:var(--tenue); margin-top:7px; }
  .tarjeta .sub b { color:var(--suave); font-weight:600; }

  .seccion { margin-bottom:34px; }
  .seccion h2 { font-size:11px; text-transform:uppercase; letter-spacing:1px;
    color:var(--tenue); margin:0 0 14px; font-weight:600; padding-bottom:10px;
    border-bottom:1px solid var(--borde); }

  .panelgrafico {
    background:var(--panel); border:1px solid var(--borde); border-radius:16px;
    padding:22px 22px 14px; display:flex; align-items:flex-end; gap:14px; height:150px;
    box-shadow:var(--sombra);
  }
  .barra-dia { flex:1; display:flex; flex-direction:column; align-items:center; gap:9px; height:100%; justify-content:flex-end; }
  .barra-dia .cuerpo {
    width:100%; max-width:26px; border-radius:5px 5px 2px 2px; min-height:3px;
    background:linear-gradient(180deg, var(--acento), var(--barra-fin));
    transition:height .5s ease;
  }
  .barra-dia .num { font-size:11px; color:var(--suave); font-weight:600; font-variant-numeric:tabular-nums; }
  .barra-dia .etq { font-size:10px; color:var(--tenue); text-transform:uppercase; letter-spacing:.4px; }

  /* ── Resumen semanal ── */
  .resumen-cab { display:flex; align-items:center; gap:10px; flex-wrap:wrap; margin-bottom:16px; }
  .resumen-cab select {
    border:1px solid var(--borde); border-radius:10px; padding:8px 12px; font:inherit; font-size:13px;
    background:var(--panel); color:var(--texto); box-shadow:var(--sombra); cursor:pointer;
  }
  .resumen-cab .espacio { flex:1; }
  .btn-resumen {
    border:1px solid var(--borde); background:var(--panel); color:var(--texto); border-radius:10px;
    padding:8px 14px; font:inherit; font-size:13px; font-weight:600; cursor:pointer; text-decoration:none;
    box-shadow:var(--sombra); transition:border-color .15s;
  }
  .btn-resumen:hover { border-color:var(--borde-fuerte); }
  .btn-resumen.principal { background:var(--acento); border-color:var(--acento); color:#fff; }
  .tabla-dias { width:100%; border-collapse:collapse; background:var(--panel); border:1px solid var(--borde);
    border-radius:16px; overflow:hidden; box-shadow:var(--sombra); font-size:13px; }
  .tabla-dias th { text-align:right; font-size:10.5px; text-transform:uppercase; letter-spacing:.8px;
    color:var(--tenue); font-weight:600; padding:12px 14px; border-bottom:1px solid var(--borde); }
  .tabla-dias td { text-align:right; padding:10px 14px; border-bottom:1px solid var(--linea);
    font-variant-numeric:tabular-nums; }
  .tabla-dias th:first-child, .tabla-dias td:first-child { text-align:left; }
  .tabla-dias tr:last-child td { border-bottom:0; }
  .tabla-dias td.derivadas { color:var(--ambar); font-weight:600; }
  .nota-aprox { font-size:12px; color:var(--ambar); background:var(--ambar-bg); border-radius:10px; padding:9px 12px; margin:0 0 14px; }
  @media (max-width:560px) { .tabla-dias th, .tabla-dias td { padding:9px 8px; font-size:12px; } }

  .vacio { text-align:center; color:var(--tenue); padding:60px 16px; }
  .error { background:var(--alerta-bg); color:var(--alerta); padding:12px 14px; border-radius:12px;
    border:1px solid var(--borde); }
  .btn-tema {
    border:1px solid var(--borde); background:var(--panel); color:var(--suave); border-radius:10px;
    padding:6px 11px; font:inherit; font-size:12px; font-weight:600; cursor:pointer; flex-shrink:0;
    box-shadow:var(--sombra);
  }
  .btn-tema:hover { border-color:var(--borde-fuerte); color:var(--texto); }
</style>
</head>
<body>
<header>
  <div class="barra">
    <a class="volver" href="/panel" title="Volver a chats">&larr;</a>
    <div class="titulos">
      <h1><b>Pampi</b> — Panel de control</h1>
      <p>Pampa Shop · métricas en vivo</p>
    </div>
    <button class="btn-tema" id="btnTema" type="button" data-tema-btn onclick="alternarTema()">&#127769; <span class="txt">Modo oscuro</span></button>
    <span class="vivo"><span class="punto"></span>vivo</span>
  </div>
</header>
<main id="contenido"><p class="vacio">Cargando…</p></main>

<main id="resumenSemanal" style="padding-top:0">
  <div class="seccion">
    <h2>Resumen semanal — personas atendidas y derivadas</h2>
    <div class="resumen-cab">
      <select id="selSemana" aria-label="Semana"></select>
      <span class="espacio"></span>
      <button class="btn-resumen" id="btnCopiar" type="button">Copiar resumen</button>
      <a class="btn-resumen principal" id="btnDescargar" href="#">Descargar Excel</a>
    </div>
    <div id="resumenCuerpo"><p class="vacio" style="padding:30px 16px">Cargando…</p></div>
  </div>
</main>

<script>
const $ = (id) => document.getElementById(id);
const contenido = $("contenido");
const nf = (n) => Number(n || 0).toLocaleString("es-AR");
const usd = (n) => "US$ " + Number(n || 0).toLocaleString("es-AR", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
const escapar = (t) => { const d = document.createElement("div"); d.textContent = t ?? ""; return d.innerHTML; };

async function pedir(ruta) {
  const r = await fetch(ruta, { credentials: "same-origin" });
  if (!r.ok) {
    let detalle = "Error " + r.status;
    if (r.status === 401) detalle = "Token invalido";
    else { try { detalle = (await r.json()).detail || detalle; } catch (e) {} }
    throw new Error(detalle);
  }
  return r.json();
}

function pintar(m) {
  const totalTokensHoy = m.uso_hoy.tokens_entrada + m.uso_hoy.tokens_salida + m.uso_hoy.tokens_cache;
  const maxSerie = Math.max(1, ...m.serie_mensajes.map(d => d.mensajes));
  const diasCortos = ["dom","lun","mar","mié","jue","vie","sáb"];

  contenido.innerHTML = `
    <div class="seccion">
      <h2>Mensajes</h2>
      <div class="grid">
        <div class="tarjeta c">
          <div class="etiqueta">Entraron hoy</div>
          <div class="valor">${nf(m.mensajes.cliente_hoy)}</div>
          <div class="sub">histórico: <b>${nf(m.mensajes.cliente_total)}</b></div>
        </div>
        <div class="tarjeta v">
          <div class="etiqueta">Respuestas del bot hoy</div>
          <div class="valor">${nf(m.mensajes.bot_hoy)}</div>
          <div class="sub">histórico: <b>${nf(m.mensajes.bot_total)}</b></div>
        </div>
        <div class="tarjeta m">
          <div class="etiqueta">Escalados a humano</div>
          <div class="valor">${nf(m.escalados.activos)}</div>
          <div class="sub">avisados hoy: <b>${nf(m.escalados.hoy)}</b></div>
        </div>
        <div class="tarjeta g">
          <div class="etiqueta">Leads</div>
          <div class="valor">${nf(m.leads.total)}</div>
          <div class="sub">nuevos hoy: <b>${nf(m.leads.hoy)}</b></div>
        </div>
      </div>
    </div>

    <div class="seccion">
      <h2>Consumo de Claude (estimado)</h2>
      <div class="grid">
        <div class="tarjeta c">
          <div class="etiqueta">Tokens hoy</div>
          <div class="valor">${nf(totalTokensHoy)}</div>
          <div class="sub">${nf(m.uso_hoy.tokens_entrada)} in · ${nf(m.uso_hoy.tokens_salida)} out · ${nf(m.uso_hoy.tokens_cache)} cache</div>
        </div>
        <div class="tarjeta v">
          <div class="etiqueta">Costo hoy</div>
          <div class="valor">${usd(m.uso_hoy.costo_usd)}</div>
          <div class="sub">${nf(m.uso_hoy.respuestas)} respuestas con IA</div>
        </div>
        <div class="tarjeta m">
          <div class="etiqueta">Costo histórico</div>
          <div class="valor">${usd(m.uso_total.costo_usd)}</div>
          <div class="sub">${nf(m.uso_total.respuestas)} respuestas con IA</div>
        </div>
        <div class="tarjeta g">
          <div class="etiqueta">Tokens histórico</div>
          <div class="valor">${nf(m.uso_total.tokens_entrada + m.uso_total.tokens_salida + m.uso_total.tokens_cache)}</div>
          <div class="sub">${nf(m.uso_total.tokens_cache)} servidos desde cache</div>
        </div>
      </div>
    </div>

    <div class="seccion">
      <h2>Mensajes entrantes — últimos ${m.serie_mensajes.length} días</h2>
      <div class="panelgrafico">
        ${m.serie_mensajes.map(d => {
          const alto = Math.round((d.mensajes / maxSerie) * 100);
          const fecha = new Date(d.dia + "T00:00:00");
          return `<div class="barra-dia">
            <span class="num">${d.mensajes}</span>
            <div class="cuerpo" style="height:${Math.max(alto, 3)}%"></div>
            <span class="etq">${diasCortos[fecha.getDay()]}</span>
          </div>`;
        }).join("")}
      </div>
    </div>
  `;
}

async function refrescar() {
  try {
    pintar(await pedir("/panel/datos/metricas"));
  } catch (e) {
    contenido.innerHTML = '<p class="error">' + escapar(e.message) + "</p>";
  }
}

setInterval(refrescar, 15000);
document.addEventListener("visibilitychange", () => { if (!document.hidden) refrescar(); });
refrescar();

// ── Resumen semanal ─────────────────────────────────────────────────────────
// Vive aparte del resto del dashboard a proposito: aquello se vuelve a pintar entero cada
// 15 segundos, y eso reiniciaria la semana elegida en el selector.
const selSemana = $("selSemana"), resumenCuerpo = $("resumenCuerpo");
const btnCopiar = $("btnCopiar"), btnDescargar = $("btnDescargar");
let textoResumen = "";
const diasLargos = ["domingo","lunes","martes","miércoles","jueves","viernes","sábado"];
const fechaCorta = (iso) => { const [a, m, d] = iso.split("-"); return d + "/" + m; };

function pintarResumen(r) {
  textoResumen = r.texto;
  btnDescargar.href = "/panel/descargar/resumen-semanal?semana=" + r.desde;
  selSemana.innerHTML = r.semanas.map(s =>
    '<option value="' + s.desde + '"' + (s.desde === r.desde ? " selected" : "") + ">Semana del " + escapar(s.etiqueta) + "</option>"
  ).join("");

  const filas = r.por_dia.map(d => {
    const fecha = new Date(d.dia + "T00:00:00");
    return "<tr><td>" + diasLargos[fecha.getDay()] + " " + fechaCorta(d.dia) + "</td><td>" + nf(d.personas) +
      "</td><td>" + nf(d.mensajes_cliente) + "</td><td>" + nf(d.respuestas_ia) +
      '</td><td class="derivadas">' + nf(d.derivadas) + "</td></tr>";
  }).join("");

  resumenCuerpo.innerHTML =
    (r.derivadas_aproximado ? '<p class="nota-aprox">Las derivaciones de esta semana son aproximadas: se registran una por una recién desde que se activó el seguimiento.</p>' : "") +
    '<div class="grid" style="margin-bottom:16px">' +
      '<div class="tarjeta c"><div class="etiqueta">Personas que escribieron</div><div class="valor">' + nf(r.personas_que_escribieron) +
        '</div><div class="sub">contactos nuevos: <b>' + nf(r.contactos_nuevos) + "</b></div></div>" +
      '<div class="tarjeta v"><div class="etiqueta">Atendidas por la IA</div><div class="valor">' + nf(r.atendidas_por_ia) +
        '</div><div class="sub">solo con IA, sin derivar: <b>' + nf(r.atendidas_solo_por_ia) + "</b></div></div>" +
      '<div class="tarjeta m"><div class="etiqueta">Derivadas a una persona</div><div class="valor">' + nf(r.derivadas_a_persona) +
        '</div><div class="sub">con respuesta del equipo: <b>' + nf(r.con_respuesta_del_equipo) + "</b></div></div>" +
      '<div class="tarjeta g"><div class="etiqueta">% de derivación</div><div class="valor">' + String(r.porcentaje_derivadas).replace(".", ",") +
        '%</div><div class="sub">mensajes: <b>' + nf(r.mensajes_recibidos) + "</b> · respuestas IA: <b>" + nf(r.respuestas_de_ia) + "</b></div></div>" +
    "</div>" +
    '<table class="tabla-dias"><thead><tr><th>Día</th><th>Personas</th><th>Mensajes</th><th>Resp. IA</th><th>Derivadas</th></tr></thead><tbody>' +
    filas + "</tbody></table>";
}

async function cargarResumen(semana) {
  try {
    pintarResumen(await pedir("/panel/datos/resumen-semanal" + (semana ? "?semana=" + semana : "")));
  } catch (e) {
    resumenCuerpo.innerHTML = '<p class="error">' + escapar(e.message) + "</p>";
  }
}

selSemana.addEventListener("change", () => cargarResumen(selSemana.value));
btnCopiar.addEventListener("click", async () => {
  try {
    await navigator.clipboard.writeText(textoResumen);
  } catch (e) {
    // Sin permiso de portapapeles (ej. pagina sin https): se copia con un campo temporal.
    const t = document.createElement("textarea");
    t.value = textoResumen; document.body.appendChild(t); t.select();
    document.execCommand("copy"); t.remove();
  }
  btnCopiar.textContent = "¡Copiado!";
  setTimeout(() => { btnCopiar.textContent = "Copiar resumen"; }, 1800);
});
cargarResumen("");
</script>
</body>
</html>
"""
