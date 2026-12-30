"""
core/streamer.py — Wrapper del subproceso FFmpeg que sostiene la emisión
RTMP 24/7 en loop, leyendo la playlist con el demuxer "concat".

Decisión de diseño clave (la misma que menciona el documento de costos):
usar `-c copy` (stream copy, sin recodificar) para que el contenedor en
Railway consuma CPU/RAM mínimos. PERO stream copy con el demuxer concat
tiene una restricción real que el documento no menciona: todos los clips
de la playlist tienen que compartir el MISMO códec, resolución, fps y
sample rate de audio — si no, el concat con -c copy falla o produce un
video con audio/video desincronizado o cortes. Por eso `media_service.py`
normaliza cada clip a un perfil fijo ANTES de agregarlo a la playlist
(ver services/media_service.py) — el streamer en sí no valida esto de
nuevo en cada arranque, confía en que playlist.py ya lo garantizó al
agregar el clip.

Limitación conocida de "reload": el demuxer concat de FFmpeg lee la
playlist una sola vez, al arrancar — no existe una forma soportada de
inyectarle clips nuevos a un proceso ffmpeg ya corriendo sin cortar la
señal. `reload()` acá abajo reinicia el proceso (stop + start): hay un
corte de señal de un par de segundos en el peor caso, no un hot-swap real.
Si más adelante hace falta un hot-swap sin corte, la alternativa es
FFmpeg leyendo de un named pipe / `ffconcat` regenerado con seek, que es
bastante más complejo — no vale la pena para el alcance actual.
"""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from datetime import UTC, datetime

from app.config import settings
from app.core.clips import clip_legible
from app.core.playlist_io import contenido_playlist, leer_playlist

logger = logging.getLogger("streamer")

CLAVE_OCULTA = "***CLAVE-OCULTA***"


def ocultar_clave(texto: str) -> str:
    """Reemplaza la clave de transmisión (RTMP_STREAM_KEY) por un marcador.
    ffmpeg incluye la URL de salida COMPLETA (con la clave) en sus mensajes de
    error -- ej. "rtmp://a.rtmp.youtube.com/live2/<CLAVE>: Connection refused"
    -- y esas líneas se devuelven en GET /stream/status, que es público. Con
    la clave, cualquiera podría transmitir en el canal de YouTube."""
    clave = settings.rtmp_stream_key
    if clave and clave in texto:
        return texto.replace(clave, CLAVE_OCULTA)
    return texto


@dataclass
class _EstadoStreamer:
    proceso: subprocess.Popen | None = None
    started_at: datetime | None = None
    return_code: int | None = None
    log_lines: deque[str] = field(default_factory=lambda: deque(maxlen=200))
    # La playlist tal como la leyó ffmpeg al arrancar (concat la lee una sola
    # vez): con esto y started_at se calcula qué se está emitiendo ahora (ver
    # core/al_aire.py), aunque playlist.txt cambie después en disco.
    playlist: list[str] = field(default_factory=list)
    # Último avance que informó ffmpeg (-progress): sin esto, un ffmpeg trabado
    # contra la red seguía "corriendo" sin publicar nada y nadie lo notaba.
    avance: str = ""
    avanzo_en: float = field(default_factory=time.monotonic)
    parada_intencional: bool = False


class FFmpegStreamer:
    """Controla un único proceso ffmpeg a la vez. Pensado como singleton
    (ver `streamer` al final del archivo) — no soporta múltiples streams
    concurrentes, que no es un caso de uso de este proyecto."""

    def __init__(self) -> None:
        self._estado = _EstadoStreamer()
        self._lock = threading.Lock()
        # Serializa start/stop/reload completos. _lock solo protege el estado y
        # se suelta a mitad de stop(); sin esto, un POST /stream/start podía
        # colarse entre el stop() y el start() de un reload() del scheduler
        # (ahora que el scheduler corre en un hilo aparte). RLock porque
        # reload() llama a stop() y start(), que también lo toman.
        self._ciclo_vida = threading.RLock()
        self._reader_thread: threading.Thread | None = None
        # Flag para el watchdog (ver core/watchdog.py): True mientras se
        # supone que el streamer tiene que estar transmitiendo (lo pusimos
        # a correr con start()/reload() y nadie pidió stop() explícito).
        # Distingue un ffmpeg que se cayó SOLO (hay que reiniciarlo) de uno
        # que está parado A PROPÓSITO (no hay que tocarlo).
        self._debe_estar_corriendo = False

    def _comando_ffmpeg(self) -> list[str]:
        if not settings.rtmp_stream_key:
            raise RuntimeError(
                "RTMP_STREAM_KEY no está seteada — no se puede transmitir sin la "
                "clave de stream de YouTube Live. Ver .env.example."
            )
        destino = f"{settings.rtmp_url}/{settings.rtmp_stream_key}"
        # fmt: off
        return [
            settings.ffmpeg_bin,
            "-hide_banner",
            # -nostats: ffmpeg imprime el progreso ("frame=... speed=...") con
            # \r y sin salto de línea; el lector de stderr corta por \n, así que
            # en una emisión 24/7 todo ese progreso se acumulaba en UNA sola
            # "línea" en memoria que crecía sin parar (~17 MB por día) y que
            # nunca llegaba a last_log_lines. Con -loglevel warning quedan solo
            # avisos y errores, que es lo que sirve para diagnosticar.
            "-nostats",
            "-loglevel", "warning",
            "-progress", "pipe:1",  # avance por stdout (ver _leer_progreso)
            "-re",  # respeta el framerate original en vez de leer el archivo lo más rápido posible
            "-stream_loop", "-1",  # repite la playlist entera indefinidamente
            "-f", "concat",
            "-safe", "0",
            "-i", str(self._playlist_emision()),
            "-c", "copy",  # sin recodificar — ver docstring del módulo
            "-f", "flv",
            destino,
        ]
        # fmt: on

    @staticmethod
    def _playlist_emision():
        """ffmpeg lee una COPIA de playlist.txt: en Windows no se puede reemplazar
        un archivo abierto, y el cambio de bloque fallaba con PermissionError."""
        return settings.playlist_path.with_name(f"{settings.playlist_path.stem}.emision.txt")

    def _registrar_progreso(self, estado: _EstadoStreamer, linea: str) -> None:
        if linea.startswith("out_time_us=") and linea != estado.avance:
            estado.avance, estado.avanzo_en = linea, time.monotonic()

    def _leer_progreso(self, proceso: subprocess.Popen, estado: _EstadoStreamer) -> None:
        for linea in proceso.stdout:
            self._registrar_progreso(estado, linea.decode("ascii", errors="replace").strip())

    def segundos_sin_avance(self) -> float:
        """Cuánto hace que ffmpeg no informa avance (0 si no está corriendo)."""
        with self._lock:
            proceso = self._estado.proceso
            if proceso is None or proceso.poll() is not None:
                return 0.0
            return time.monotonic() - self._estado.avanzo_en

    def _leer_stderr(self, proceso: subprocess.Popen, estado: _EstadoStreamer) -> None:
        """FFmpeg escribe su progreso y errores en stderr. Hay que drenarlo en
        un hilo aparte: si nadie lee ese pipe y se llena el buffer del SO,
        ffmpeg se cuelga esperando que alguien lo vacíe."""
        assert proceso.stderr is not None
        for linea in proceso.stderr:
            texto = ocultar_clave(linea.decode("utf-8", errors="replace").rstrip())
            if texto:
                estado.log_lines.append(texto)
                logger.warning(f"ffmpeg: {texto}")
        proceso.wait()
        with self._lock:
            estado.return_code = proceso.returncode
            if proceso.returncode != 0 and not estado.parada_intencional:
                logger.error(f"ffmpeg terminó con código {proceso.returncode} — ver last_log_lines en /status")

    def start(self) -> None:
        with self._ciclo_vida:
            with self._lock:
                if self._estado.proceso is not None and self._estado.proceso.poll() is None:
                    raise RuntimeError("El streamer ya está corriendo — llamá a /stop o /reload primero.")
                # Se anota ANTES de validar: si falta contenido o algo falla, el
                # watchdog y el scheduler siguen intentando en vez de darlo por parado.
                self._debe_estar_corriendo = True
            comando = self._comando_ffmpeg()
            # Fuera de _lock: revisar los clips con ffprobe puede tardar y no tiene
            # que frenar a /status. _ciclo_vida ya impide otro start/stop.
            nombres = leer_playlist()
            if not nombres:
                raise RuntimeError(
                    f"La playlist ({settings.playlist_path}) está vacía — no hay nada que transmitir. "
                    "Cargá clips (POST /api/v1/playlist o /ai/clip) o revisá el bloque horario actual."
                )
            playlist = [n for n in nombres if clip_legible(n)]
            if not playlist:
                raise RuntimeError(f"Ningún clip de la playlist es legible: {', '.join(nombres)}")
            logger.info(f"Arrancando ffmpeg: {ocultar_clave(' '.join(comando))}")
            self._playlist_emision().write_text(contenido_playlist(playlist), encoding="utf-8")
            with self._lock:
                proceso = subprocess.Popen(
                    comando,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                )
                self._estado = _EstadoStreamer(proceso=proceso, started_at=datetime.now(UTC), playlist=playlist)
                threading.Thread(target=self._leer_progreso, args=(proceso, self._estado), daemon=True).start()
                self._reader_thread = threading.Thread(
                    target=self._leer_stderr, args=(proceso, self._estado), daemon=True
                )
                self._reader_thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        with self._ciclo_vida:
            with self._lock:
                proceso = self._estado.proceso
                self._debe_estar_corriendo = False  # parada intencional — el watchdog no debe reiniciarlo
            if proceso is None or proceso.poll() is not None:
                return  # ya estaba parado, no es un error
            self._estado.parada_intencional = True
            proceso.terminate()  # SIGTERM — le da tiempo a ffmpeg a cerrar el stream prolijo
            try:
                proceso.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                logger.warning("ffmpeg no respondió a SIGTERM a tiempo — forzando con SIGKILL")
                proceso.kill()
                proceso.wait()

    def debe_estar_corriendo(self) -> bool:
        """Usado por el watchdog (ver core/watchdog.py) para distinguir un
        ffmpeg caído solo (hay que reiniciarlo) de uno parado a propósito."""
        with self._lock:
            return self._debe_estar_corriendo

    def emision_actual(self) -> tuple[list[str], datetime] | None:
        """(playlist que está emitiendo ffmpeg, cuándo arrancó), o None si no
        está corriendo. Lo usa core/al_aire.py para los subtítulos del sitio."""
        with self._lock:
            proceso, estado = self._estado.proceso, self._estado
            if proceso is None or proceso.poll() is not None or estado.started_at is None:
                return None
            return list(estado.playlist), estado.started_at

    def reload(self) -> None:
        """Reinicia el proceso para que relea la playlist. Ver limitación en
        el docstring del módulo: esto corta la señal un par de segundos."""
        with self._ciclo_vida:
            self.stop()
            self.start()

    def status(self) -> dict:
        with self._lock:
            estado = self._estado
            proceso = estado.proceso
            corriendo = proceso is not None and proceso.poll() is None
            uptime = None
            if corriendo and estado.started_at is not None:  # parado: sin uptime (antes seguía sumando)
                uptime = (datetime.now(UTC) - estado.started_at).total_seconds()
            return {
                "running": corriendo,
                "pid": proceso.pid if corriendo else None,
                "started_at": estado.started_at.isoformat() if estado.started_at else None,
                "uptime_seconds": uptime,
                "return_code": estado.return_code,
                "last_log_lines": list(estado.log_lines)[-20:],
            }


# Singleton — importado por los routers de la API. Ver app/main.py para el
# arranque/apagado automático (AUTOSTART) vía el lifespan de FastAPI.
streamer = FFmpegStreamer()
