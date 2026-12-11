"""Regresiones de la auditoría 2026-12: arranque en Railway con playlist vacía,
validación de guion_en, reorder con duplicados y uptime de un stream parado."""

from datetime import UTC, datetime, timedelta

from fastapi.testclient import TestClient

from app import main as main_module
from app.config import settings
from app.core import scheduler as scheduler_module
from app.core.playlist_io import leer_playlist
from app.core.streamer import FFmpegStreamer, _EstadoStreamer


def test_autostart_con_scheduler_arranca_con_la_playlist_del_bloque(monkeypatch, tmp_path):
    # En Railway el Volume cubre solo media/videos: playlist.txt NO existe al
    # arrancar un contenedor nuevo. Antes, AUTOSTART corría streamer.start()
    # antes de que el scheduler escribiera la playlist -> "playlist vacía",
    # y como el arranque fallido no marcaba la intención de emitir, nadie lo
    # reintentaba: el canal quedaba fuera del aire después de cada deploy.
    videos = tmp_path / "videos"
    videos.mkdir()
    (videos / "jur_grado_abogacia.mp4").write_bytes(b"x")
    monkeypatch.setattr(settings, "media_dir", videos)
    monkeypatch.setattr(settings, "playlist_path", tmp_path / "playlist.txt")
    monkeypatch.setattr(settings, "autostart", True)
    monkeypatch.setattr(settings, "scheduler_enabled", True)
    monkeypatch.setattr(settings, "watchdog_enabled", False)
    monkeypatch.setattr(scheduler_module, "bloque_actual", lambda hora=None: scheduler_module.GRILLA[1])

    vistas: list[list[str]] = []
    monkeypatch.setattr(main_module.streamer, "start", lambda: vistas.append(leer_playlist()))
    monkeypatch.setattr(main_module.streamer, "stop", lambda: None)

    with TestClient(main_module.app):
        pass

    assert vistas == [["jur_grado_abogacia.mp4"]]


def test_clip_rechaza_guion_en_sin_guion_antes_de_generar_nada(monkeypatch):
    from app.api.v1 import ai_generator

    def _no_llamar(*a, **k):
        raise AssertionError("no debería generar nada")

    monkeypatch.setattr(ai_generator, "generar_guion", _no_llamar)
    monkeypatch.setattr(ai_generator, "sintetizar_oraciones", _no_llamar)
    client = TestClient(main_module.app)
    r = client.post(
        "/api/v1/ai/clip",
        json={"tema": "x", "nombre_archivo": "prueba_guion_en", "guion_en": ["One.", "Two."]},
    )
    assert r.status_code == 422
    assert "guion_en" in r.json()["detail"]


def test_reorder_rechaza_duplicados(media_tmp):
    from app.core.playlist_io import escribir_playlist

    for n in ("a_dup.mp4", "b_dup.mp4"):
        (media_tmp / "videos" / n).write_bytes(b"x")
    escribir_playlist(["a_dup.mp4", "b_dup.mp4"])
    client = TestClient(main_module.app)
    r = client.put("/api/v1/playlist/reorder", json={"orden": ["a_dup.mp4", "a_dup.mp4", "b_dup.mp4"]})
    assert r.status_code == 400
    assert leer_playlist() == ["a_dup.mp4", "b_dup.mp4"]


def test_status_no_informa_uptime_de_un_stream_parado():
    class _ProcesoTerminado:
        pid = 1234

        def poll(self):
            return 1

    s = FFmpegStreamer()
    s._estado = _EstadoStreamer(proceso=_ProcesoTerminado(), started_at=datetime.now(UTC) - timedelta(hours=3))
    estado = s.status()
    assert estado["running"] is False
    assert estado["uptime_seconds"] is None
