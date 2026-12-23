"""
core/watchdog.py — Vigila que el streamer siga corriendo cuando se supone
que tiene que estar corriendo, y lo reinicia solo si se cayó de forma
inesperada (ej. un corte de red hacia YouTube, un frame corrupto que hace
abortar a ffmpeg) — sin esto, un crash de ffmpeg deja la señal caída hasta
que alguien lo note y llame a POST /stream/start a mano, algo inaceptable
para un canal pensado para emisión PERMANENTE 24/7 (ver README, sección
"Deploy en Railway").

No reemplaza a reload() (cambio de bloque horario, ver core/scheduler.py):
ese es un reinicio INTENCIONAL (stop + start), y start() vuelve a marcar
`streamer.debe_estar_corriendo() == True` de una. Este watchdog solo actúa
cuando el proceso murió SOLO mientras se suponía que tenía que seguir
transmitiendo (`debe_estar_corriendo()` True pero `status()["running"]`
False).

Backoff con techo: reintenta enseguida las primeras veces; si ffmpeg sigue
muriendo en loop (ej. RTMP_STREAM_KEY inválida, un corte de red largo, o un
bloque horario sin clips) hay un límite de reintentos por ventana de tiempo
(WATCHDOG_MAX_REINTENTOS / WATCHDOG_VENTANA_SEG) para no quedar en un loop
de reinicios quemando CPU/red. Pasado el límite, PAUSA los reintentos y
loguea CRITICAL; cuando los reintentos viejos salen de la ventana, vuelve a
intentar solo. Antes quedaba "agotado" para siempre (hasta reiniciar todo el
proceso, ni siquiera POST /stream/start lo reseteaba): un problema
transitorio dejaba el canal caído aunque después se resolviera solo.
POST /stream/start sí resetea el contador ahora (ver `resetear()`).
"""

from __future__ import annotations

import asyncio
import logging
from collections import deque
from datetime import UTC, datetime

from app.config import settings
from app.core.streamer import streamer

logger = logging.getLogger("watchdog")


class StreamWatchdog:
    """Task de background que reinicia el streamer si se cae solo. Arranca/
    para desde el lifespan de FastAPI (ver app/main.py, settings.watchdog_enabled)."""

    def __init__(self) -> None:
        self._task: asyncio.Task | None = None
        self._detener = asyncio.Event()
        self._reintentos: deque[datetime] = deque()
        self._agotado = False

    def _reintentos_recientes(self) -> int:
        limite = datetime.now(UTC).timestamp() - settings.watchdog_ventana_seg
        while self._reintentos and self._reintentos[0].timestamp() < limite:
            self._reintentos.popleft()
        return len(self._reintentos)

    async def _ciclo(self) -> None:
        while not self._detener.is_set():
            try:
                await asyncio.wait_for(self._detener.wait(), timeout=settings.watchdog_check_interval_seg)
                break  # nos pidieron parar
            except TimeoutError:
                pass  # chequeo normal cada watchdog_check_interval_seg

            # En un hilo aparte, igual que el scheduler: start() puede tardar y
            # no tiene que frenar el loop de asyncio que atiende la API.
            await asyncio.to_thread(self.chequear)

    def chequear(self) -> None:
        """Un chequeo del watchdog (separado del loop para poder testearlo)."""
        try:
            self._chequear()
        except Exception:  # noqa: BLE001 — la tarea no puede morir: se reintenta en el próximo chequeo
            logger.exception("Watchdog: no se pudo reiniciar el streamer")

    def _chequear(self) -> None:
        if not streamer.debe_estar_corriendo():
            return  # parado a propósito
        trabado = False
        if streamer.status()["running"]:
            sin_avance = streamer.segundos_sin_avance() if hasattr(streamer, "segundos_sin_avance") else 0.0
            if sin_avance <= settings.watchdog_sin_avance_seg:
                return  # corriendo bien
            trabado = True
            logger.warning(f"Watchdog: ffmpeg lleva {sin_avance:.0f} s sin avanzar — se lo reinicia.")

        if self._reintentos_recientes() >= settings.watchdog_max_reintentos:
            if not self._agotado:
                self._agotado = True
                logger.critical(
                    f"Watchdog: ffmpeg se cayó {settings.watchdog_max_reintentos} veces en los "
                    f"últimos {settings.watchdog_ventana_seg}s — pauso los reintentos hasta que pase "
                    f"la ventana. Ver GET /api/v1/stream/status para el último log de ffmpeg."
                )
            return

        if self._agotado:
            self._agotado = False
            logger.warning("Watchdog: pasó la ventana de reintentos — vuelvo a intentar levantar el streamer.")

        self._reintentos.append(datetime.now(UTC))
        if trabado:
            streamer.reload()
        else:
            logger.warning("Watchdog: el streamer no está corriendo y debería — reintentando arranque.")
            streamer.start()

    def resetear(self) -> None:
        """Limpia el contador de reintentos (lo llama POST /stream/start)."""
        self._reintentos.clear()
        self._agotado = False

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._detener.clear()
        self._agotado = False
        self._reintentos.clear()
        self._task = asyncio.create_task(self._ciclo())
        logger.info(
            f"Watchdog del streamer arrancado (chequeo cada {settings.watchdog_check_interval_seg}s, "
            f"máximo {settings.watchdog_max_reintentos} reintentos por {settings.watchdog_ventana_seg}s)."
        )

    def stop(self) -> None:
        self._detener.set()
        if self._task is not None:
            self._task.cancel()
        logger.info("Watchdog del streamer detenido.")

    def estado(self) -> dict:
        return {
            "corriendo": self._task is not None and not self._task.done(),
            "reintentos_recientes": self._reintentos_recientes(),
            "agotado": self._reintentos_recientes() >= settings.watchdog_max_reintentos,
        }


# Singleton — importado por app/main.py (lifespan) y api/v1/stream.py (endpoint de estado).
watchdog = StreamWatchdog()
