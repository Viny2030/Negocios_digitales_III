"""Fallas graves de la revisión del 30/12: un clip defectuoso dejaba el canal
caído, la URL firmada de subtítulos quedaba en el log y el envío a YouTube
moría con la primera excepción."""

import asyncio
import logging
import shutil
import subprocess
import threading
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import main  # noqa: F401 — configura el logging como en producción
from app.core import al_aire
from app.core import scheduler as sch
from app.core import subtitulos_youtube as sy
from app.core.playlist_io import escribir_playlist, leer_playlist
from app.core.streamer import FFmpegStreamer
from app.services.subtitulos import ruta_subtitulos

pytestmark = pytest.mark.clips_reales  # sin el reemplazo de ffprobe de conftest


@pytest.fixture(scope="module")
def clip_bueno(tmp_path_factory):
    destino = tmp_path_factory.mktemp("clip") / "bueno.mp4"
    comando = "ffmpeg -v error -y -f lavfi -i color=s=320x180:r=30 -f lavfi -i anullsrc=r=44100:cl=stereo -t 1 -c:v libx264 -c:a aac"
    subprocess.run([*comando.split(), str(destino)], check=True)
    return destino


@pytest.fixture
def videos(media_tmp, clip_bueno):
    carpeta = media_tmp / "videos"
    creados = []

    def crear(nombre, roto=False):
        ruta = carpeta / nombre
        if roto:
            ruta.write_bytes(b"")
        else:
            shutil.copy(clip_bueno, ruta)
        creados.append(ruta)
        return ruta

    yield crear
    for ruta in creados:
        ruta.unlink(missing_ok=True)
    escribir_playlist([])


def _franja_jur():
    return next(b for b in sch.GRILLA if b.facultad == "jur")


# --- 1. Clips defectuosos ---------------------------------------------------


def test_el_scheduler_no_programa_un_clip_ilegible(videos):
    videos("jur_a_roto.mp4", roto=True)
    videos("jur_b_bueno.mp4")
    assert sch._clips_para(_franja_jur()) == ["jur_b_bueno.mp4"]


def test_franja_con_todos_los_clips_rotos_cae_al_respaldo(videos):
    videos("jur_a_roto.mp4", roto=True)
    videos("art_bueno.mp4")
    assert sch._clips_para(_franja_jur()) == ["art_bueno.mp4"]


def test_ffmpeg_no_recibe_clips_rotos_ni_borrados(videos):
    videos("jur_a_roto.mp4", roto=True)
    videos("jur_b_bueno.mp4")
    escribir_playlist(["jur_a_roto.mp4", "jur_b_bueno.mp4", "jur_c_borrado.mp4"])
    s = FFmpegStreamer()
    try:
        s.start()
        emision = s._playlist_emision().read_text(encoding="utf-8")
        assert "jur_b_bueno.mp4" in emision
        assert "roto" not in emision and "borrado" not in emision
        assert s._estado.playlist == ["jur_b_bueno.mp4"]  # los subtítulos se calculan sobre lo que se emite
    finally:
        s.stop()


def test_playlist_sin_ningun_clip_legible_no_arranca(videos):
    videos("jur_a_roto.mp4", roto=True)
    escribir_playlist(["jur_a_roto.mp4"])
    with pytest.raises(RuntimeError, match="legible"):
        FFmpegStreamer().start()


def test_el_scheduler_rearma_la_playlist_si_un_clip_deja_de_leerse(videos):
    videos("jur_a_bueno.mp4")
    roto = videos("jur_b_bueno.mp4")
    planificador = sch.SchedulerBloques()
    planificador.forzar(9)
    assert leer_playlist() == ["jur_a_bueno.mp4", "jur_b_bueno.mp4"]
    assert not planificador._hay_que_aplicar(_franja_jur())
    roto.unlink()
    assert planificador._hay_que_aplicar(_franja_jur())


# --- 2. La URL firmada no va al log -----------------------------------------


@pytest.fixture
def receptor():
    estado = {"codigo": 200}

    class Manejador(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(estado["codigo"])
            self.end_headers()

        def log_message(self, *args):
            pass

    servidor = ThreadingHTTPServer(("127.0.0.1", 0), Manejador)
    threading.Thread(target=servidor.serve_forever, daemon=True).start()
    estado["url"] = f"http://127.0.0.1:{servidor.server_port}/cc?cid=FIRMA-SECRETA"
    yield estado
    servidor.shutdown()


@pytest.mark.parametrize("codigo", [200, 500])
def test_enviar_subtitulos_no_escribe_la_url_en_el_log(monkeypatch, caplog, receptor, codigo):
    receptor["codigo"] = codigo
    monkeypatch.setattr(sy.settings, "youtube_captions_url", receptor["url"])
    with caplog.at_level(logging.INFO):
        sy.EmisorSubtitulosYouTube()._enviar(datetime.now(UTC), "hola")
    assert "FIRMA-SECRETA" not in caplog.text


# --- 3. El envío a YouTube sobrevive a los errores ---------------------------


def test_un_srt_ilegible_no_rompe_los_subtitulos(videos, monkeypatch):
    videos("jur_a.mp4")
    ruta = ruta_subtitulos("jur_a", "en")
    ruta.parent.mkdir(parents=True, exist_ok=True)
    ruta.write_bytes(b"1\n00:00:00,000 --> 00:00:01,000\n\xff\xfe\n")
    monkeypatch.setattr(al_aire.streamer, "emision_actual", lambda: (["jur_a.mp4"], datetime.now(UTC)))
    try:
        assert al_aire.subtitulos_al_aire("en", demora=0.0)["cues"] == []
    finally:
        ruta.unlink()


def test_el_envio_sigue_despues_de_una_excepcion(monkeypatch, caplog):
    monkeypatch.setattr(sy.settings, "youtube_captions_url", "http://127.0.0.1:1/cc?cid=FIRMA-SECRETA")
    monkeypatch.setattr(sy, "INTERVALO_SEG", 0.01)
    emisor = sy.EmisorSubtitulosYouTube()
    llamadas = []

    def falla(ahora=None):
        llamadas.append(1)
        raise ValueError(f"algo con {sy.settings.youtube_captions_url}")

    emisor.chequear = falla

    async def escenario():
        emisor.start()
        while len(llamadas) < 3 and not emisor._task.done():
            await asyncio.sleep(0.01)
        estado = emisor.estado()
        emisor.stop()
        return estado

    estado = asyncio.run(asyncio.wait_for(escenario(), 5))
    assert estado["activo"] and len(llamadas) >= 3
    assert estado["ultimo_error"] == "ValueError"
    assert "FIRMA-SECRETA" not in caplog.text
    assert sum("ValueError" in r.getMessage() for r in caplog.records) == 1  # no inunda el log cada 0,5 s
