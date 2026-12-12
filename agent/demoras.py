# agent/demoras.py — Recordatorio de derivaciones sin respuesta
"""
Cuando Pampi deriva una charla a una persona, el equipo recibe un aviso. Si en una hora
nadie le contesto al cliente desde el panel, se manda UN recordatorio por el mismo canal
del aviso (agent/escalacion.avisar_canal_interno), para que la venta no se enfrie.

- Solo en horario del local: una derivacion de las 23 h se recuerda al abrir.
- Uno por espera: si el equipo contesta y despues el cliente vuelve a pedir una persona,
  esa espera nueva puede tener su propio recordatorio.
- Lo que cuenta como respuesta es un mensaje del equipo mandado desde el panel. Si le
  contestaron por otro lado, el boton "Marcar atendido" cierra la espera.
"""

import asyncio
import logging
import os
from datetime import datetime, time, timedelta

from agent.memory import ZONA_ARGENTINA, ahora, derivaciones_sin_respuesta, marcar_aviso_demora

logger = logging.getLogger("agentkit")

ESPERA = timedelta(minutes=int(os.getenv("DEMORA_DERIVACION_MINUTOS", "60")))
INTERVALO_SEGUNDOS = 5 * 60

# Horario del local (el mismo del prompt). Lunes = 0 ... domingo = 6.
_HORARIO = {
    **{dia: [(time(8, 30), time(12, 0)), (time(17, 0), time(20, 30))] for dia in range(5)},
    5: [(time(9, 0), time(12, 30)), (time(17, 0), time(21, 0))],
    6: [],
}


def en_horario(momento: datetime) -> bool:
    local = momento.astimezone(ZONA_ARGENTINA)
    return any(inicio <= local.time() < fin for inicio, fin in _HORARIO[local.weekday()])


def _cuanto(delta: timedelta) -> str:
    minutos = int(delta.total_seconds() // 60)
    if minutos < 60:
        return f"{minutos} min"
    horas, resto = divmod(minutos, 60)
    if horas >= 24:
        return f"{horas // 24} d {horas % 24} h"
    return f"{horas} h {resto} min" if resto else f"{horas} h"


async def revisar(momento: datetime | None = None) -> int:
    """Manda los recordatorios que correspondan. Devuelve cuantos mando."""
    from agent.escalacion import avisar_canal_interno

    momento = momento or ahora()
    if not en_horario(momento):
        return 0
    enviados = 0
    for d in await derivaciones_sin_respuesta(ESPERA):
        motivo = " ".join((d["motivo"] or "derivación a una persona").split())[:300]
        texto_motivo = f"SIN RESPUESTA hace {_cuanto(momento - d['esperando_desde'])}: {motivo}"
        ultimo = " ".join(d["ultimo_mensaje"].split())[:500]
        await avisar_canal_interno(d["telefono"], ultimo, texto_motivo)
        await marcar_aviso_demora(d["telefono"])
        logger.info(f"{d['telefono']}: recordatorio de derivacion sin respuesta ({texto_motivo})")
        enviados += 1
    return enviados


async def mantener_activo() -> None:
    while True:
        try:
            await revisar()
        except Exception:  # noqa: BLE001 — un error aca no debe frenar el resto del bot
            logger.exception("Fallo la revision de derivaciones sin respuesta")
        await asyncio.sleep(INTERVALO_SEGUNDOS)
