# UMSA Vivo & Conectada — Stream Engine

Servicio FastAPI que controla la emisión 24/7 en YouTube Live (vía FFmpeg
+ RTMP), la playlist de clips, y la generación de contenido (guiones +
voz) con IA — scaffold inicial a partir del documento de arquitectura del
proyecto.

## Página pública: video en vivo, manual y grafos

`/` (español) y `/en` (inglés) muestran el reproductor del canal en vivo, el
estado de la emisión, el manual y dos grafos: **funcionamiento** (fuentes →
procesos → datos guardados → lo que publica) e **información** (qué emite cada
bloque de la grilla). Todos los nodos llevan su nombre en los dos idiomas.

- El reproductor usa `YOUTUBE_CHANNEL_ID` (ID del canal, empieza con `UC`; ver
  `.env.example`). Sin esa variable la página muestra un aviso en su lugar.
- Los HTML (`app/static/sitio_es.html` y `sitio_en.html`) se generan con
  `python scripts/generar_sitio.py`: no editarlos a mano. Si cambiás textos,
  grafos o la grilla, volvé a correrlo y commiteá los dos archivos
  (`tests/test_sitio.py` falla si quedaron desactualizados o si la grilla de
  `core/scheduler.py` y la del grafo no coinciden).
- El JSON que antes devolvía `/` ahora está en `/api/v1/info`. `/` sigue
  respondiendo 200, así que el healthcheck no cambia.

## Grilla: todas las carreras, por facultad

| Franja (hora argentina) | Bloque | Archivos |
|---|---|---|
| 07–09 | UMSA Despierta (agenda, becas) | `umsa_despierta_*` |
| 09–11 | Ciencias Jurídicas y Sociales | `jur_*` |
| 11–13 | Ciencias Económicas | `eco_*` |
| 13–15 | Ciencias Humanas | `hum_*` |
| 15–17 | Lenguas Modernas | `len_*` |
| 17–19 | Artes | `art_*` |
| 19–22 | Prime Time (sin contenido propio → rotación de carreras) | `primetime_*` |
| 22–07 | UMSA Nocturno: rotación de todas las carreras | todas |

- La oferta académica (5 facultades, 36 carreras de grado y posgrado, tomada
  de umsa.edu.ar) vive en **un solo lugar**: `app/core/catalogo.py`. De ahí
  salen la grilla, el grafo del sitio y los nombres de archivo
  (`<facultad>_<grado|posgrado>_<carrera>.mp4`).
- `python scripts/cargar_carreras.py` muestra qué carreras ya tienen clip;
  `--contexto` busca la ficha oficial de las que faltan (sin IA);
  `--generar` las genera por `POST /ai/clip` a partir de esa ficha (gasta
  crédito de IA; el servidor tiene que estar corriendo).
- **Guiones escritos a mano** en `contenido/guiones/<archivo>.json` (`fuente`
  = ficha oficial, `guion`, `guion_en` con una traducción por oración,
  `revisado`): si existe, `--generar` lo usa tal cual y **no llama a la API de
  Anthropic**; `--sin-ia` saltea las carreras sin guion escrito y
  `--validar-guiones` comprueba la correspondencia de oraciones. Ojo: la
  suscripción de Claude (claude.ai / Claude Code) no incluye crédito de API;
  la generación automática por LLM necesita saldo propio en la Console.
- Los `.ps1` (`cargar_bloques.ps1` y compañía) quedaron **obsoletos**: generan
  nombres de la grilla anterior (`foco_grado_*`, `posgrado_*`) que el scheduler
  ya no programa. `cargar_carreras.py --renombrar` pasa esos clips al nombre nuevo.
- Calidad de emisión: los clips se generan a `VIDEO_BITRATE_KBPS` (5000 por
  default, CBR) con un keyframe cada 2 s, como pide YouTube.
  `python scripts/renormalizar_clips.py --aplicar` recodifica los que no cumplen.

## Instalación y uso local

```bash
python -m venv .venv
.venv\Scripts\activate      # Windows
pip install -r requirements.txt
cp .env.example .env         # completar RTMP_STREAM_KEY como mínimo para poder transmitir
```

También hace falta `ffmpeg`/`ffprobe` instalados y en el PATH (en Windows,
por ejemplo, con `winget install ffmpeg` o descargando el build oficial).

```bash
uvicorn app.main:app --reload
```

Docs interactivas (Swagger) en `http://127.0.0.1:8000/docs`.

### Probar el streamer sin transmitir de verdad

Con `AUTOSTART=false` (default) el streamer no arranca solo. Para probarlo
sin gastar cuota de YouTube, se puede apuntar `RTMP_URL`/`RTMP_STREAM_KEY`
a un servidor RTMP local (ej. `mediamtx`) en vez de a YouTube.

## Cómo cargar clips a la playlist

1. Copiar el archivo de video a `media/videos/`.
2. **Normalizarlo primero** si no viene ya en el perfil fijo (1080p30,
   H.264/AAC — ver `app/services/media_service.py` y por qué esto importa
   para que `-c copy` funcione sin cortes):
   ```python
   from pathlib import Path
   from app.services.media_service import normalizar_clip

   normalizar_clip(Path("media/videos/original.mp4"), Path("media/videos/original_norm.mp4"))
   ```
3. Agregarlo a la playlist: `POST /api/v1/playlist` con
   `{"filename": "original_norm.mp4"}`.
4. Si el streamer ya está corriendo, `POST /api/v1/stream/reload` para
   que tome el cambio (corta la señal un par de segundos, ver limitación
   documentada en `core/streamer.py`).

## Generar guion + voz con IA

```
POST /api/v1/ai/guion   {"tema": "Convocatoria a becas 2027", "contexto": "Inscripción hasta el 30/09"}
POST /api/v1/ai/voz     {"texto": "...", "nombre_archivo": "becas_2027", "voice_id": null}
```

Guion: sin `ANTHROPIC_API_KEY`/`OPENAI_API_KEY` configuradas, devuelve un
texto placeholder marcado `[SIMULADO]` para poder probar el resto del
flujo sin tener las cuentas dadas de alta todavía.

Voz: se genera con [Piper](https://github.com/OHF-Voice/piper1-gpl) — TTS
neuronal que corre 100% local, sin API key ni cuota (así no se corta la
carga de un bloque entero a mitad de camino si se agota un plan pago, como
pasó con ElevenLabs — ver el FIX 2026-09-09 en `services/ai_service.py`).
Hace falta instalar el paquete y descargar el modelo de voz una sola vez:

```bash
pip install piper-tts   # ya está en requirements.txt
mkdir media\tts         # o el TTS_MODELS_DIR que hayas configurado
```

Descargar `es_AR-daniela-high.onnx` y `es_AR-daniela-high.onnx.json` (voz
en español rioplatense, acorde al tono del canal — ver `PROMPT_SISTEMA` en
`ai_service.py`) a `media/tts/`, desde
[huggingface.co/rhasspy/piper-voices](https://huggingface.co/rhasspy/piper-voices/tree/main/es/es_AR/daniela/high)
(o con `py -m piper.download_voices es_AR-daniela-high`, que los descarga
al directorio actual — moverlos después a `media/tts/`).

Sin el modelo descargado, `POST /api/v1/ai/voz` (y por lo tanto también
`/ai/clip`) devuelve igual un wav de silencio como placeholder, para poder
probar el resto del flujo sin tener el modelo bajado todavía. `voice_id`
es opcional: si no se pasa, usa `PIPER_VOICE_DEFAULT` del `.env` — sirve
para asignarle una voz distinta a cada bloque de la grilla de
programación (con su propio modelo descargado) sin tocar el `.env` cada
vez.

## Armar un clip completo (guion + voz + video) y sumarlo a la playlist

```
POST /api/v1/ai/clip
{
  "tema": "Convocatoria a becas 2027",
  "contexto": "Inscripción hasta el 30/09",
  "nombre_archivo": "becas_2027",
  "voice_id": null,
  "imagen_fondo": null,
  "color_fondo": "black",
  "agregar_a_playlist": true
}
```

Encadena `/guion` → `/voz` → armado del clip de video (audio narrado +
fondo) → alta en la playlist, todo en una sola llamada. Pensado para
probar un bloque de la grilla de punta a punta (ej. "UMSA Despierta")
antes de escalar a los seis bloques.

`imagen_fondo` es la ruta (en el servidor) a una placa o fondo
institucional ya preparado; si no se pasa, el clip se arma con un fondo
de color sólido (`color_fondo`, por defecto negro) — útil para probar el
pipeline antes de tener las placas gráficas definitivas. Si el clip ya
estaba en la playlist, `en_playlist` da `true` igual (no es un error).

Si el streamer ya está corriendo, después de agregar un clip hace falta
`POST /api/v1/stream/reload` para que lo tome (corta la señal un par de
segundos, ver limitación documentada en `core/streamer.py`).

### Subtítulos en español e inglés

`/ai/clip` genera además dos `.srt` por clip (campo `subtitulos`, default
`["es", "en"]`; `[]` = sin subtítulos), en `SUBTITULOS_DIR` (default
`media/videos/subtitulos`, dentro del Volume en Railway):

- La voz se sintetiza **oración por oración** con Piper, así que los tiempos
  de cada subtítulo son exactos, no estimados.
- El inglés lo traduce el mismo LLM del guion (Anthropic → OpenAI), una
  traducción por oración: hereda los tiempos de la oración en español. Si el
  modelo devuelve otra cantidad de oraciones, se prueba el otro proveedor y,
  si tampoco, responde 503 (mejor eso que subtítulos desincronizados).
- Cuesta una llamada extra al LLM por clip. Máximo 2 líneas de 42
  caracteres por subtítulo.

Cómo llegan esos subtítulos a YouTube (pista CC en inglés) está pendiente:
requiere el evento en **latencia normal** y YouTube admite **una sola pista**
de subtítulos por transmisión.

**Todavía pendiente** (no cubierto por `/clip`): placas dinámicas con datos
en tiempo real (fecha, clima, agenda en pantalla) — hoy el fondo es estático
(imagen fija o color).

## Deploy en Railway

1. **Imagen Docker**: cada push a `main` la compila y sube sola a Docker
   Hub vía `.github/workflows/docker-build-push.yml` (así Railway no gasta
   minutos de build) — requiere los secrets `DOCKERHUB_USERNAME` y
   `DOCKERHUB_TOKEN` cargados en GitHub (Settings → Secrets and variables →
   Actions; el token se genera en Docker Hub → Account Settings → Security
   → New Access Token, permiso Read & Write). La imagen queda en
   `<DOCKERHUB_USERNAME>/negocios-digitales-iii:latest`.
2. Servicio en Railway apuntando a esa imagen, con un Volume montado en
   `/srv/media/videos` (persistente entre deploys — ahí van los clips
   reales, no en la imagen). El modelo de voz Piper (`es_AR-daniela-high`)
   ya viene horneado en la imagen en `/srv/tts_models` (ver `Dockerfile`) —
   **no** hace falta (ni conviene) que el Volume cubra esa carpeta también:
   un Volume nuevo empieza vacío y taparía el modelo horneado con un
   directorio en blanco en el primer deploy.
3. Variables de entorno: todas las de `.env.example`, con `AUTOSTART=true`,
   `TTS_MODELS_DIR=/srv/tts_models` (para que apunte al modelo horneado en
   vez del default local `media/tts`), y **`ADMIN_TOKEN` con un valor
   propio** (ver "Proteger la API" más abajo — sin esto, la URL pública
   queda abierta para cualquiera).
4. A diferencia de un cron: este servicio tiene que quedar **siempre
   corriendo** (no es un job que termina), porque es el propio proceso
   FastAPI + ffmpeg el que sostiene la emisión 24/7. `railway.toml` ya deja
   `numReplicas = 1` fijo a propósito: dos réplicas empujarían dos streams
   ffmpeg a la misma `RTMP_STREAM_KEY`, y YouTube rechaza o corta
   conexiones duplicadas a la misma clave en vez de duplicar la señal.

## Proteger la API (`ADMIN_TOKEN`)

La API controla una transmisión en vivo y dispara llamadas pagas a
Anthropic/OpenAI — sin protección, cualquiera que tenga la URL pública de
Railway podría cortar el stream (`POST /stream/stop`) o gastar tu cuota de
IA llamando a `/ai/clip` en loop.

Configurando `ADMIN_TOKEN` en el entorno, estos endpoints exigen el header
`X-Admin-Token: <valor>`:

- `POST /stream/start|stop|reload`, `POST /stream/schedule/force`
- `POST /playlist`, `PUT /playlist/reorder`, `DELETE /playlist/{filename}`
- Todo `/ai/*` (`/guion`, `/voz`, `/clip`)

Quedan **públicos** (sin token) por ser de solo lectura y no costar nada:
`GET /stream/status`, `GET /stream/schedule`, `GET /stream/watchdog`,
`GET /playlist`. Vacío/sin configurar (default) = sin protección, para no
romper el flujo de desarrollo local ni Swagger mientras no se necesite.

Los scripts `.ps1` (`cargar_bloques.ps1`, etc.) ya soportan mandar el
header: seteá `$env:ADMIN_TOKEN = "tu-token"` antes de correrlos (o dejalo
vacío para seguir usándolos en local sin token).

## Watchdog del streamer (resiliencia 24/7)

Si `ffmpeg` se cae solo — un corte de red hacia YouTube, un frame corrupto
que lo hace abortar — el watchdog (`app/core/watchdog.py`) lo detecta y lo
reinicia automáticamente, sin esperar a que alguien note el corte y llame
a `POST /stream/start` a mano. Se activa solo (`WATCHDOG_ENABLED=true`
default) y chequea cada `WATCHDOG_CHECK_INTERVAL_SEG` (15s default).

Tiene un techo de reintentos por ventana de tiempo
(`WATCHDOG_MAX_REINTENTOS=5` cada `WATCHDOG_VENTANA_SEG=120` por default)
para no quedar en un loop infinito si `ffmpeg` sigue muriendo (ej.
`RTMP_STREAM_KEY` inválida, un corte de red largo, un bloque sin clips) —
pasado el techo, **pausa** los reintentos y loguea `CRITICAL`; cuando
vencen los reintentos viejos de la ventana, vuelve a intentar solo (antes
quedaba agotado para siempre hasta reiniciar el proceso). `POST
/stream/start` resetea el contador. Además, al cambiar de bloque horario el
scheduler vuelve a levantar la emisión si estaba caída. Ver estado en
`GET /api/v1/stream/watchdog` (`agotado: true` = en pausa de reintentos).

No reemplaza `reload()` (cambio de bloque horario del scheduler): eso es
un reinicio intencional; el watchdog solo actúa ante una caída inesperada.

También reinicia un `ffmpeg` que sigue vivo pero no avanza durante
`WATCHDOG_SIN_AVANCE_SEG` (30 s), por ejemplo con la red trabada. Para una
alarma externa: `GET /api/v1/stream/salud` responde 503 si el canal debería
estar al aire y no está (no mira el estado en YouTube).

## Producción, zona horaria y seguridad

- En producción no se publican `/docs`, `/redoc` ni `/openapi.json`.
- Con el scheduler activo, `/ai/clip` agrega el clip a la playlist solo si es
  de la franja que está al aire; si no, `en_playlist` da `false` y entra cuando
  llegue su bloque.
- `color_fondo` acepta solo un nombre de color o un hexadecimal.

- **Modo producción automático en Railway** (`APP_ENV=production`, se
  detecta por la variable `RAILWAY_ENVIRONMENT_NAME` que inyecta Railway):
  la app **no arranca sin `ADMIN_TOKEN`**, y `/ai/*` no genera
  placeholders — sin LLM o sin modelo de voz responde `503` en vez de armar
  un clip "[SIMULADO]" o mudo que saldría al aire. Si Anthropic falla (sin
  crédito, sobrecarga), prueba con OpenAI antes de rendirse.
- **Zona horaria**: la grilla usa `TIMEZONE=America/Argentina/Buenos_Aires`
  (no la hora del servidor, que en Railway es UTC).
- **Clave de transmisión oculta**: ffmpeg imprime la URL RTMP completa en
  sus errores; la app reemplaza la clave por `***CLAVE-OCULTA***` en los
  logs y en `GET /stream/status` (que es público).
- **Nombres de archivo validados**: `nombre_archivo`, `filename` y
  `voice_id` solo aceptan letras, números, `.`, `_` y `-` (sin carpetas ni
  `..`); `imagen_fondo` tiene que ser un archivo existente dentro de
  `media/` (no una URL).

## Tests

```bash
pip install -r requirements-dev.txt   # requiere ffmpeg en el PATH
pytest -q
ruff check .
```

Corren solos en GitHub Actions antes de publicar la imagen: si fallan, no
se sube a Docker Hub.

## Decisiones técnicas a tener en cuenta

- **`-c copy` en el streamer** (ver `core/streamer.py`): consumo mínimo de
  CPU, pero exige que todos los clips compartan el mismo perfil técnico —
  por eso existe `normalizar_clip()`.
- **`reload()` no es un hot-swap real**: el demuxer concat de FFmpeg lee
  la playlist una sola vez al arrancar; reload = reiniciar el proceso.
- **Sin upload HTTP de clips**: los archivos de video pesan cientos de MB;
  subirlos por la misma API que sostiene el stream 24/7 es un riesgo de
  estabilidad innecesario para este alcance. Se copian directo a
  `media/videos/` (o al Volume de Railway) por otra vía (SFTP, `rsync`,
  panel de Railway).
- **`mediamtx/` y `mediamtx.zip` no se versionan** (ver `.gitignore`): es
  un servidor RTMP de escritorio para Windows, usado solo para probar el
  streamer localmente sin gastar cuota de YouTube — no forma parte del
  servicio que corre en el contenedor. Si ya estaban commiteados antes de
  este cambio, sacarlos del tracking (`git rm -r --cached mediamtx
  mediamtx.zip`) además de agregarlos al `.gitignore`, para no seguir
  subiendo 80MB+ en cada push.
- **Rotar credenciales que hayan circulado fuera del `.env`**: si en algún
  momento tu `ANTHROPIC_API_KEY` o tu `RTMP_STREAM_KEY` (clave de
  transmisión de YouTube Live) quedaron pegadas en un chat, un mensaje o
  cualquier lugar fuera de tu `.env` local, conviene rotarlas antes de usar
  el proyecto en producción — Anthropic Console para la primera,
  YouTube Studio → Configuración de transmisión → restablecer clave para
  la segunda.
