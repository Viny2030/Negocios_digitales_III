"""
core/clips.py — Si un clip se puede emitir.

Con `-c copy` y el demuxer concat, un solo archivo vacío, a medio copiar o
borrado corta ffmpeg al llegarle el turno, y cada reintento vuelve a caer en
el mismo: el canal quedaba fuera del aire toda la franja. El scheduler y el
streamer dejan afuera lo que ffprobe no puede leer.
"""

from __future__ import annotations

import logging

from app.config import settings
from app.services.media_service import MediaValidationError, probar_clip_cacheado

logger = logging.getLogger("clips")


def clip_legible(nombre: str) -> bool:
    ruta = settings.media_dir / nombre
    try:
        if not ruta.is_file() or ruta.stat().st_size == 0:
            logger.error(f"Clip {nombre} no existe o está vacío: queda fuera de la emisión.")
            return False
    except OSError as e:
        logger.error(f"No se pudo acceder a {nombre} ({type(e).__name__}): queda fuera de la emisión.")
        return False
    try:
        probar_clip_cacheado(ruta)
    except (MediaValidationError, ValueError) as e:
        logger.error(f"Clip ilegible, queda fuera de la emisión: {e}")
        return False
    except OSError as e:
        # No se pudo ejecutar ffprobe: no es culpa del clip, y descartar todo dejaría el canal sin nada.
        logger.warning(f"No se pudo verificar {nombre} con ffprobe ({e}); se lo emite igual.")
    return True
