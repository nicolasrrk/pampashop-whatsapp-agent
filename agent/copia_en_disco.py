# agent/copia_en_disco.py — Copias del catalogo y de los clientes en el disco persistente

"""
El catalogo y el indice de clientes viven en memoria y se arman bajando todo de Tienda Nube
(~1 a 1,5 minutos). Con cada deploy la memoria se pierde, y durante ese rato el bot buscaba
con la busqueda en vivo (que no entiende "sin cordones" ni colores) y no reconocia clientes.

Para que no pase, despues de cada sincronizacion se guarda una copia comprimida en el mismo
disco persistente que la base de datos (en Railway, el volumen /app/data). Al arrancar se lee
esa copia, que queda lista en un segundo, y despues se actualiza en segundo plano como siempre.
"""

import gzip
import json
import logging
import os
import time
from pathlib import Path

logger = logging.getLogger("agentkit")

EDAD_MAXIMA = 3 * 24 * 60 * 60  # una copia mas vieja que esto no se usa


def carpeta() -> Path:
    """Junto a la base SQLite (asi cae en el volumen de Railway); si no, ./copias."""
    elegida = os.getenv("COPIAS_DIR")
    if elegida:
        return Path(elegida)
    url = os.getenv("DATABASE_URL", "")
    if url.startswith("sqlite") and ":///" in url:
        return Path(url.split(":///", 1)[1]).parent / "copias"
    return Path("copias")


def guardar(nombre: str, datos: dict) -> None:
    """Escribe la copia de forma atomica: o queda la nueva entera, o la anterior."""
    try:
        destino = carpeta() / f"{nombre}.json.gz"
        destino.parent.mkdir(parents=True, exist_ok=True)
        temporal = destino.with_suffix(".tmp")
        with gzip.open(temporal, "wt", encoding="utf-8") as f:
            json.dump(datos, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(temporal, destino)
    except Exception as e:  # noqa: BLE001 — no poder guardar la copia nunca debe frenar al bot
        logger.warning(f"No se pudo guardar la copia de {nombre}: {e}")


def cargar(nombre: str) -> dict | None:
    """La copia guardada, o None si no hay, es muy vieja o esta danada."""
    ruta = carpeta() / f"{nombre}.json.gz"
    try:
        if not ruta.exists():
            return None
        edad = time.time() - ruta.stat().st_mtime
        if edad > EDAD_MAXIMA:
            logger.info(f"Copia de {nombre} descartada: tiene {edad / 3600:.0f} horas")
            return None
        with gzip.open(ruta, "rt", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:  # noqa: BLE001
        logger.warning(f"No se pudo leer la copia de {nombre}: {e}")
        return None
