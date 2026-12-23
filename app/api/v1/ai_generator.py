"""
api/v1/ai_generator.py — Disparo de generación de guiones y voces con IA.

/guion y /voz devuelven texto/audio sueltos, para revisar o aprobar antes
de armar el clip final. /clip encadena las tres cosas (guion → voz →
video) y opcionalmente lo suma directo a la playlist — es el paso que en
la versión inicial del scaffold quedaba marcado como "fuera de alcance",
ya cubierto ahora por services/media_service.armar_clip_narrado.

Pendiente real para más adelante (no cubierto todavía): subtítulos
automáticos y placas dinámicas con datos (fecha, clima, agenda en
pantalla) — hoy el fondo es una imagen fija o un color sólido.
"""

from __future__ import annotations

from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from app.api.v1.playlist import agregar
from app.config import settings
from app.core.auth import verificar_admin_token
from app.core.rutas import NombreArchivo, resolver_imagen_fondo
from app.core.scheduler import Bloque, _clips_para, bloque_actual
from app.schemas.playlist import AddClipRequest
from app.services.ai_service import (
    ServicioIAError,
    generar_guion,
    generar_voz,
    sintetizar_oraciones,
    traducir_oraciones,
)
from app.services.media_service import MediaValidationError, armar_clip_narrado
from app.services.subtitulos import dividir_oraciones, generar_srt, guardar_srt

router = APIRouter(prefix="/ai", tags=["ai"], dependencies=[Depends(verificar_admin_token)])


class GuionRequest(BaseModel):
    tema: str
    contexto: str | None = None


class GuionResponse(BaseModel):
    guion: str


class VozRequest(BaseModel):
    texto: str
    nombre_archivo: NombreArchivo  # sin extensión — se guarda como <nombre_archivo>.wav
    voice_id: NombreArchivo | None = (
        None  # nombre de un modelo Piper ya descargado; pisa PIPER_VOICE_DEFAULT del .env para esta llamada puntual
    )


class VozResponse(BaseModel):
    ruta_audio: str


class ClipRequest(BaseModel):
    tema: str
    contexto: str | None = None
    nombre_archivo: NombreArchivo  # sin extensión — nombre base para el .wav y el .mp4 resultantes
    voice_id: NombreArchivo | None = None  # modelo de voz Piper para este bloque (ver plan de contenido)
    imagen_fondo: str | None = None  # ruta a una placa dentro de media/ (ej. media/placas/umsa_fondo.png)
    # Solo un nombre de color o un hexadecimal: este texto va dentro de un
    # filtro de ffmpeg y cualquier otra cosa permitía agregar filtros.
    color_fondo: str = Field(default="black", pattern=r"^([A-Za-z]{1,30}|(#|0x)[0-9A-Fa-f]{6})$")
    # Franja inferior del video (ej. "Licenciatura en Psicología" / "Facultad
    # de Ciencias Humanas"). None = sin rótulo.
    rotulo: str | None = Field(default=None, max_length=160)
    rotulo_secundario: str | None = Field(default=None, max_length=120)
    agregar_a_playlist: bool = True
    # Subtítulos .srt a generar (ver services/subtitulos.py). "es" sale del
    # guion tal cual; "en" cuesta una llamada extra al LLM (traducción). []
    # = sin subtítulos.
    subtitulos: list[Literal["es", "en"]] = ["es", "en"]
    # Guion ya escrito (y revisado) en vez de pedírselo al LLM: no gasta
    # crédito de API. `guion_en` es su traducción, UNA entrada por oración del
    # guion y en el mismo orden (ver services/subtitulos.dividir_oraciones);
    # si falta y se piden subtítulos "en", se traduce con el LLM.
    guion: str | None = Field(default=None, max_length=6000)
    guion_en: list[str] | None = None


class ClipResponse(BaseModel):
    guion: str
    guion_en: list[str] | None = None  # traducción, una entrada por oración del guion
    ruta_audio: str
    ruta_video: str
    subtitulos: dict[str, str] = {}  # idioma → ruta del .srt
    en_playlist: bool


def bloque_en_emision() -> Bloque:
    return bloque_actual()


def _corresponde_al_bloque(nombre: str) -> bool:
    """Con el scheduler activo, un clip entra a la playlist solo si es de la
    franja que está al aire (o del respaldo que la está cubriendo)."""
    return not settings.scheduler_enabled or nombre in _clips_para(bloque_en_emision())


@router.post("/guion", response_model=GuionResponse)
def crear_guion(body: GuionRequest) -> GuionResponse:
    try:
        return GuionResponse(guion=generar_guion(body.tema, body.contexto))
    except ServicioIAError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e


@router.post("/voz", response_model=VozResponse)
def crear_voz(body: VozRequest) -> VozResponse:
    try:
        ruta = generar_voz(body.texto, body.nombre_archivo, voice_id=body.voice_id)
    except ServicioIAError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e
    return VozResponse(ruta_audio=str(ruta))


@router.post("/clip", response_model=ClipResponse)
def crear_clip(body: ClipRequest) -> ClipResponse:
    """Genera el guion, lo sintetiza a voz, arma el clip de video (audio +
    fondo) y —salvo que se indique lo contrario— lo agrega al final de la
    playlist que lee el streamer. Pensado para probar un bloque de la
    grilla de punta a punta (ej. tema="Convocatoria a becas 2027" para el
    bloque "UMSA Despierta") con una sola llamada."""
    # Se valida la imagen ANTES de gastar crédito de IA en el guion.
    imagen: Path | None = None
    if body.imagen_fondo:
        try:
            imagen = resolver_imagen_fondo(body.imagen_fondo)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e)) from e

    if body.guion is None and body.guion_en is not None:
        # Sin el guion no hay cómo alinear guion_en con las oraciones que va a
        # escribir el LLM: generar_srt terminaba en un 500 DESPUÉS de gastar
        # crédito y dejar el wav y el mp4 armados.
        raise HTTPException(status_code=422, detail="guion_en requiere guion (la traducción es de ese texto)")
    if body.guion is not None and body.guion_en is not None:
        n = len(dividir_oraciones(body.guion))
        if len(body.guion_en) != n:
            raise HTTPException(
                status_code=422,
                detail=f"guion_en tiene {len(body.guion_en)} oraciones y el guion {n}: tienen que coincidir una a una",
            )

    try:
        guion = body.guion if body.guion is not None else generar_guion(body.tema, body.contexto)
        oraciones = dividir_oraciones(guion)
        # La traducción va ANTES de la voz y del video: si falla, no se
        # dejan a medio armar un wav y un mp4 sin sus subtítulos.
        guion_en = None
        if "en" in body.subtitulos:
            guion_en = body.guion_en if body.guion_en is not None else traducir_oraciones(oraciones)
        voz = sintetizar_oraciones(oraciones, body.nombre_archivo, voice_id=body.voice_id)
    except ServicioIAError as e:
        raise HTTPException(status_code=503, detail=str(e)) from e

    ruta_video = settings.media_dir / f"{body.nombre_archivo}.mp4"
    try:
        armar_clip_narrado(
            voz.ruta,
            ruta_video,
            imagen_fondo=imagen,
            color_fondo=body.color_fondo,
            rotulo=body.rotulo,
            rotulo_secundario=body.rotulo_secundario,
        )
    except MediaValidationError as e:
        raise HTTPException(status_code=500, detail=str(e)) from e

    textos_por_idioma = {"es": voz.oraciones, "en": guion_en}
    subtitulos = {
        idioma: str(guardar_srt(body.nombre_archivo, idioma, generar_srt(textos_por_idioma[idioma], voz.tiempos)))
        for idioma in body.subtitulos
    }

    en_playlist = False
    if body.agregar_a_playlist and _corresponde_al_bloque(ruta_video.name):
        try:
            agregar(AddClipRequest(filename=ruta_video.name))
            en_playlist = True
        except HTTPException as e:
            if e.status_code == 409:  # ya estaba en la playlist — no es un error acá
                en_playlist = True
            else:
                raise

    return ClipResponse(
        guion=guion,
        guion_en=guion_en,
        ruta_audio=str(voz.ruta),
        ruta_video=str(ruta_video),
        subtitulos=subtitulos,
        en_playlist=en_playlist,
    )
