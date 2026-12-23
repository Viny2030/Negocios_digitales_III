"""Bugs de la revisión del 23/12/2026 (uno o dos tests por defecto corregido)."""

import io
import time

import pytest
from fastapi.testclient import TestClient

from app.api.v1 import ai_generator, playlist
from app.config import Settings, settings
from app.core import scheduler as scheduler_module
from app.core import streamer as streamer_module
from app.core import watchdog as watchdog_module
from app.core.playlist_io import escribir_playlist, leer_playlist
from app.core.streamer import FFmpegStreamer
from app.main import app
from app.services import media_service


class _Proceso:
    """ffmpeg de mentira: sigue 'vivo' hasta que lo paran."""

    pid = 1234

    def __init__(self, comando=(), **_):
        self.comando = list(comando)
        self.returncode = None
        self.stdout = io.BytesIO(b"")
        self.stderr = io.BytesIO(b"")

    def poll(self):
        return self.returncode

    def terminate(self):
        self.returncode = 1

    kill = terminate

    def wait(self, timeout=None):
        return self.returncode


@pytest.fixture
def videos(tmp_path, monkeypatch):
    carpeta = tmp_path / "videos"
    carpeta.mkdir()
    monkeypatch.setattr(settings, "media_dir", carpeta)
    monkeypatch.setattr(settings, "playlist_path", tmp_path / "playlist.txt")
    return carpeta


@pytest.fixture
def popen(monkeypatch):
    creados = []

    def falso(comando, **kw):
        creados.append(_Proceso(comando, **kw))
        return creados[-1]

    monkeypatch.setattr(streamer_module.subprocess, "Popen", falso)
    return creados


# A1 — emisión trabada
def test_watchdog_reinicia_un_ffmpeg_vivo_que_dejo_de_avanzar(videos, popen, monkeypatch):
    escribir_playlist(["a.mp4"])
    s = FFmpegStreamer()
    monkeypatch.setattr(watchdog_module, "streamer", s)
    monkeypatch.setattr(settings, "watchdog_sin_avance_seg", 0.05)
    s.start()
    time.sleep(0.1)
    watchdog_module.StreamWatchdog().chequear()
    assert len(popen) == 2
    assert s.status()["running"]


def test_ffmpeg_que_avanza_no_se_reinicia(videos, popen, monkeypatch):
    escribir_playlist(["a.mp4"])
    s = FFmpegStreamer()
    monkeypatch.setattr(watchdog_module, "streamer", s)
    monkeypatch.setattr(settings, "watchdog_sin_avance_seg", 0.2)
    s.start()
    time.sleep(0.3)
    s._registrar_progreso(s._estado, "out_time_us=5000000")
    watchdog_module.StreamWatchdog().chequear()
    assert len(popen) == 1
    assert "-progress" in popen[0].comando


# A2 — arrancar sin clips
def test_start_sin_clips_deja_anotado_que_hay_que_estar_al_aire(videos, popen):
    s = FFmpegStreamer()
    with pytest.raises(RuntimeError):
        s.start()
    assert s.debe_estar_corriendo()


def test_scheduler_rearma_una_playlist_vacia_sin_esperar_el_cambio_de_bloque(videos):
    sch = scheduler_module.SchedulerBloques()
    bloque = scheduler_module.bloque_actual()
    sch._aplicar(bloque)
    assert sch._hay_que_aplicar(bloque)  # vacía
    (videos / "art_grado_x.mp4").write_bytes(b"x")
    sch._aplicar(bloque)
    assert not sch._hay_que_aplicar(bloque)


# A3 — errores que no son RuntimeError
def test_watchdog_sobrevive_a_un_oserror(monkeypatch):
    class _Roto:
        def debe_estar_corriendo(self):
            return True

        def status(self):
            return {"running": False}

        def start(self):
            raise FileNotFoundError("ffmpeg")

    monkeypatch.setattr(watchdog_module, "streamer", _Roto())
    watchdog_module.StreamWatchdog().chequear()  # no lanza


def test_scheduler_sigue_vivo_despues_de_un_oserror(videos, monkeypatch):
    import asyncio

    llamadas = []

    def escribir(nombres):
        llamadas.append(1)
        if len(llamadas) == 1:
            raise PermissionError("archivo en uso")

    monkeypatch.setattr(scheduler_module, "escribir_playlist", escribir)
    monkeypatch.setattr(scheduler_module, "INTERVALO_CHEQUEO_SEG", 0.02)

    async def escenario():
        s = scheduler_module.SchedulerBloques()
        s.start()
        await asyncio.sleep(0.2)
        vivo = s.estado()["corriendo"]
        s.stop()
        return vivo

    assert asyncio.run(escenario())
    assert len(llamadas) >= 2


# A4 — clip a medio generar
@pytest.mark.parametrize("falla", [False, True])
def test_clip_no_aparece_en_videos_hasta_estar_completo(videos, tmp_path, monkeypatch, falla):
    origen = tmp_path / "origen.mov"
    origen.write_bytes(b"x")
    destino = videos / "final.mp4"

    class _R:
        returncode = 1 if falla else 0
        stderr = "error"

    def run(comando, **_):
        salida = comando[-1]
        assert not salida.endswith(".mp4"), "ffmpeg escribe directo el .mp4 que ve el scheduler"
        open(salida, "wb").write(b"video")
        return _R()

    monkeypatch.setattr(media_service.subprocess, "run", run)
    if falla:
        with pytest.raises(media_service.MediaValidationError):
            media_service.normalizar_clip(origen, destino)
        assert list(videos.iterdir()) == []
    else:
        media_service.normalizar_clip(origen, destino)
        assert [p.name for p in videos.iterdir()] == ["final.mp4"]


# A5 — ffmpeg no debe tener abierto el archivo que se reescribe
def test_ffmpeg_lee_una_copia_de_la_playlist(videos, popen):
    escribir_playlist(["a.mp4"])
    FFmpegStreamer().start()
    comando = popen[0].comando
    entrada = comando[comando.index("-i") + 1]
    assert entrada != str(settings.playlist_path)
    assert open(entrada, encoding="utf-8").read() == settings.playlist_path.read_text(encoding="utf-8")


# M1 — no esperar 10 minutos después de un corte
def test_la_pausa_del_watchdog_no_supera_dos_minutos():
    assert Settings.model_fields["watchdog_ventana_seg"].default <= 120


# M2 — /ai/clip no mete un clip en el bloque de otra facultad
@pytest.mark.parametrize("hora,entra", [(17, True), (9, False)])
def test_clip_solo_entra_al_aire_si_es_de_la_franja(videos, monkeypatch, hora, entra):
    for nombre in ("art_grado_x.mp4", "jur_grado_y.mp4"):
        (videos / nombre).write_bytes(b"x")
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    bloque = scheduler_module.bloque_actual(hora)
    monkeypatch.setattr(ai_generator, "bloque_en_emision", lambda: bloque)
    assert ai_generator._corresponde_al_bloque("art_grado_x.mp4") is entra


# M3 — color_fondo
@pytest.mark.parametrize("color", ["black,nullsink;movie=x.mp4", "red:s=1x1", "a[out0]"])
def test_color_fondo_no_admite_filtros(color):
    r = TestClient(app).post("/api/v1/ai/clip", json={"tema": "t", "nombre_archivo": "n", "color_fondo": color})
    assert r.status_code == 422


@pytest.mark.parametrize("color", ["black", "#003366", "0x003366"])
def test_color_fondo_admite_colores(color):
    assert ai_generator.ClipRequest(tema="t", nombre_archivo="n", color_fondo=color).color_fondo == color


# M4 — return_code del proceso anterior
def test_el_proceso_viejo_no_pisa_el_estado_del_nuevo(videos, popen):
    escribir_playlist(["a.mp4"])
    s = FFmpegStreamer()
    s.start()
    viejo = s._estado
    s.reload()
    s._leer_stderr(popen[0], viejo)
    assert s.status()["return_code"] is None


# M5 — GET /playlist no corre ffprobe en cada pedido
def test_listar_la_playlist_mide_cada_clip_una_sola_vez(videos, monkeypatch):
    (videos / "a.mp4").write_bytes(b"x")
    escribir_playlist(["a.mp4"])
    llamadas = []

    def probar(path):
        llamadas.append(path)
        return {"duracion_seg": 1.0, "codec_video": "h264", "codec_audio": "aac", "resolucion": "1920x1080"}

    monkeypatch.setattr(media_service, "probar_clip", probar)
    playlist.listar()
    playlist.listar()
    assert len(llamadas) == 1
    assert leer_playlist() == ["a.mp4"]


# Menores
def test_no_recarga_si_el_bloque_nuevo_emite_la_misma_lista(videos, popen, monkeypatch):
    (videos / "art_grado_x.mp4").write_bytes(b"x")
    s = FFmpegStreamer()
    monkeypatch.setattr(scheduler_module, "streamer", s)
    sch = scheduler_module.SchedulerBloques()
    sch.forzar(20)
    s.start()
    sch.forzar(23)
    assert len(popen) == 1


def test_parar_a_proposito_no_registra_error(videos, popen, caplog):
    escribir_playlist(["a.mp4"])
    s = FFmpegStreamer()
    s.start()
    estado = s._estado
    s.stop()
    s._leer_stderr(popen[0], estado)
    assert not [r for r in caplog.records if r.levelname == "ERROR"]


@pytest.mark.parametrize("corriendo,debe,codigo", [(True, True, 200), (False, False, 200), (False, True, 503)])
def test_salud_avisa_cuando_deberia_estar_al_aire_y_no_esta(monkeypatch, corriendo, debe, codigo):
    s = streamer_module.streamer
    monkeypatch.setattr(s, "status", lambda: {"running": corriendo})
    monkeypatch.setattr(s, "debe_estar_corriendo", lambda: debe)
    monkeypatch.setattr(s, "segundos_sin_avance", lambda: 0.0, raising=False)
    assert TestClient(app).get("/api/v1/stream/salud").status_code == codigo


@pytest.mark.parametrize("entorno,codigo", [("production", 404), ("development", 200)])
def test_docs_no_quedan_publicos_en_produccion(monkeypatch, entorno, codigo):
    from app.main import crear_app

    monkeypatch.setattr(settings, "app_env", entorno)
    cliente = TestClient(crear_app())
    assert cliente.get("/docs").status_code == codigo
    assert cliente.get("/openapi.json").status_code == codigo


@pytest.mark.parametrize("ruta,texto", [("/", "La emisión está detenida"), ("/en", "The stream is stopped")])
def test_pagina_avisa_sin_vivo_tiene_icono_y_no_nombra_los_ps1(ruta, texto):
    html = TestClient(app).get(ruta).text
    assert texto in html
    assert 'rel="icon"' in html
    assert ".ps1" not in html
