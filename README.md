# OpenBumeran

Ingeniería inversa de la API del portal de empresas de Bumeran, con un cliente
en Python para obtener tus avisos publicados y la lista completa de postulantes
de cada aviso, con su detalle y CV.

Proyecto personal no oficial, sin relación con Bumeran. Pensado para usarse con
tu propia cuenta de empresa y tus propios avisos.

## Requisitos

- Python 3.10+
- [`uv`](https://docs.astral.sh/uv/)
- Para el login automático: Brave o Chromium instalado y un display (en
  escritorio el `DISPLAY` normal; en servidor `xvfb-run`).
- Para el modo manual: una sesión iniciada en el portal de empresas:
  <https://www.bumeran.com.ar/empresas/ingreso>

## Configuración

Copiá `.env.example` a `.env` (no se versiona) y completá lo que corresponda.
Hay dos formas de autenticarse:

**A. Login automático (recomendado).** Poné usuario y contraseña de la cuenta
empresa y corré `uv run bumeran.py login`: lanza Brave/Chromium de forma normal,
completa el formulario y guarda `token_auth_v3`, su vencimiento y `sessionJwt`
en `.env`. Requiere que la cuenta no tenga 2FA (la cuenta de prueba no tiene) y
que Turnstile acepte el navegador.

```
BUMERAN_EMAIL=<email o usuario>
BUMERAN_PASSWORD=<contraseña>
```

**B. Manual.** Copiá la cookie `token_auth_v3` desde DevTools
(Application → Cookies → `www.bumeran.com.ar`) a `.env`:

```
BUMERAN_TOKEN_AUTH=<valor de token_auth_v3>
```

Opcionalmente podés agregar `BUMERAN_SESSION_JWT` (valor de `sessionJwt` en
`localStorage`). Para otros países, `BUMERAN_BASE_URL` y `BUMERAN_SITE_ID`
(por defecto `https://www.bumeran.com.ar` y `BMAR`).

> **Importante: el token de sesión vence a las 3 horas.** Al iniciar sesión,
> Bumeran emite `token_auth_v3` (la cookie en sí dura 31 días) y
> `token_expiration_auth_milis_v3` con el vencimiento: hora de login + 3 h. La
> API solo acepta `token_auth_v3` hasta ese momento; después responde HTTP 500
> `Internal Server Error` (no 401), aunque la cookie siga guardada en el
> navegador. No hay endpoint de refresh: `refresh_token_auth_v3` no lo consume
> ningún endpoint de la API.

Para renovarlo:

1. **Automático**: `uv run bumeran.py login` (necesita `BUMERAN_EMAIL` y
   `BUMERAN_PASSWORD`). En un servidor sin pantalla: `xvfb-run -a uv run python bumeran.py login`.
2. **Desde el navegador logueado** (si tenés la pestaña de Bumeran abierta y la
   CLI [`browse`](https://github.com/steipete/browse) instalada):

   ```bash
   uv run bumeran.py sync-cookie
   ```

   Lee `token_auth_v3` y su vencimiento (`token_expiration_auth_milis_v3`) del
   navegador y reescribe `.env` (`BUMERAN_TOKEN_AUTH` y
   `BUMERAN_TOKEN_EXPIRES_AT`).
3. **A mano**: copiá `token_auth_v3` desde DevTools a `.env`; opcionalmente
   copiá también `token_expiration_auth_milis_v3` a `BUMERAN_TOKEN_EXPIRES_AT`.

Si `BUMERAN_TOKEN_EXPIRES_AT` está en `.env` y ya pasó, el cliente ni siquiera
llama a la API: avisa que el token venció e indica cómo renovarlo. Si la API
responde HTTP 401/403/500 `Internal Server Error`, lo primero a revisar es el
vencimiento o validez del token.

## Uso

```bash
uv run bumeran.py login
uv run bumeran.py avisos
uv run bumeran.py postulantes 1118716404
uv run bumeran.py postulantes 1118716404 --full -o postulantes.json
uv run bumeran.py detalle <idPostulacion> --id-cv <idCv>
uv run bumeran.py cv <idAviso> <idPostulacion> <idCv>
```

- `avisos`: lista los avisos de la empresa (id, título, estado, postulaciones, etc.).
- `postulantes <idAviso>`: junta todas las páginas de postulaciones y devuelve
  el JSON tal cual lo entrega el portal (el `curriculum` de la lista es un
  resumen y puede venir recortado).
- `--full`: además de la lista, agrega `detalle` de cada postulación y el `cv`
  completo de cada postulante (el `tipoAviso` que piden esos endpoints se toma
  del detalle del aviso). Con `--full` el CV **no viene limitado como el
  exportable a Excel del portal**: trae todas las experiencias, estudios,
  conocimientos, idiomas, referencias y datos personales. Si falla alguno, ese
  ítem trae `detalle_error` o `cv_error` y sigue con el resto.
- `-o archivo.json`: guarda la salida en un archivo en vez de imprimirla.
- `--page-size`, `--sort` (`RELEVANTES`, `RECIENTES`, `CV_MATCH_V2`),
  `--tipo` (`POSTULACION` por defecto) y `--tipo-aviso`.

Ejemplo de salida con `--full`:

```json
[
  {
    "resumen": { "...": "documento de la lista de postulaciones" },
    "detalle": { "...": "GET /empresa/postulacion/{id}" },
    "cv": { "...": "GET .../cvPostulacion/{idCv}" }
  }
]
```

## 2FA

El login automático (`bumeran.py login` y el worker del servidor) **solo funciona
si la cuenta de Bumeran no tiene 2FA activado** (la cuenta usada en las pruebas
no lo tiene). Si Bumeran pide un código de 6 dígitos:

- el login automático no puede completar el código: falla por timeout; en el
  servidor `GET /status` (con API key) muestra `conectado: false` y el detalle
  en `ultimo_error` (también queda en los logs);
- no hay UI para ingresar el código;
- como workaround temporal, se puede iniciar sesión a mano en el navegador y
  correr `bumeran.py sync-cookie` en local para actualizar `.env`, o cargar el
  token manualmente en `BUMERAN_TOKEN_AUTH` (dura 3 h);
- soportarlo 100% desatendido requeriría leer el código desde el mail
  (API de correo/IMAP), algo que no está implementado.

## Servicio HTTP + worker de renovación

`server.py` empaqueta la API (FastAPI) y el worker que mantiene la sesión
renovándose sola con el navegador cada vez que el token está por vencer:

```bash
# local (necesita DISPLAY o xvfb-run; usa BUMERAN_EMAIL/BUMERAN_PASSWORD)
OPENBUMERAN_API_KEY=mi-clave uv run python server.py
curl http://localhost:8000/health
curl -H "X-API-Key: mi-clave" http://localhost:8000/status
curl -H "X-API-Key: mi-clave" http://localhost:8000/avisos
curl -H "X-API-Key: mi-clave" "http://localhost:8000/avisos/1118716404/postulantes?full=true&page=0&page_size=20"
```

`OPENBUMERAN_API_KEY` es **obligatoria**: si falta, el servicio no arranca. Solo
para desarrollo local se puede usar `OPENBUMERAN_ALLOW_NO_AUTH=1`.

Endpoints:

- `GET /health`: liveness público, solo `{"ok": true}`.
- `GET /status`: estado de la sesión y último error (requiere `X-API-Key`).
- `POST /sesion/renovar`: fuerza un login nuevo.
- `GET /avisos`, `GET /avisos/{id}/totales`.
- `GET /avisos/{id}/postulantes`: con `full=false` devuelve la lista completa
  paginada por la API de Bumeran; con `full=true` enriquece **solo una página**
  con detalle + CV (`page`, `page_size` máximo 25) y devuelve
  `{documentos, total, pagina, itemsPorPagina}`.
- `GET /avisos/{id}/cv/{idPostulacion}/{idCv}`.
- `GET /postulaciones/{idPostulacion}`.

Detalles operativos:

- Credenciales: `BUMERAN_EMAIL` / `BUMERAN_PASSWORD` (en producción, desde
  Azure Key Vault).
- Estado de sesión: `OPENBUMERAN_STATE_FILE` (default `state.json`, chmod 600);
  perfil de Chromium: `OPENBUMERAN_PROFILE_DIR`.
- Ajustes del worker: `OPENBUMERAN_WORKER=0` lo desactiva,
  `OPENBUMERAN_MARGEN_MIN` (default 15), `OPENBUMERAN_WORKER_INTERVAL`
  (default 60 s), `OPENBUMERAN_COOLDOWN_BASE_S` / `OPENBUMERAN_COOLDOWN_MAX_S`
  (pausa tras login fallido, default 300 s y 3600 s) y `BUMERAN_LOGIN_TIMEOUT`
  (default 45 s).
- El login y la escritura de `state.json` usan lock de archivo para evitar
  sesiones duplicadas; aun así se recomienda 1 réplica.

### Azure

Hay una guía en [docs/AZURE.md](docs/AZURE.md) (Dockerfile incluido).

> **No probamos nada en Azure todavía.** El login automático se validó en local
> con Brave/Chromium lanzado de forma normal (headed) y controlado por CDP, que
> pasó Turnstile desde una IP residencial. Falta confirmar si Turnstile acepta
> el login desde una IP de datacenter de Azure y si el Chromium de Debian bajo
> `xvfb-run` se comporta igual; si no, la alternativa es correr el worker
> on-prem o usar la integración oficial. Ver más detalles y riesgos en
> [docs/AZURE.md](docs/AZURE.md).

## Endpoints

Base: `https://www.bumeran.com.ar/api-company` (el listado de avisos usa
`/api-company-panel`). Headers: `x-site-id: BMAR`, `Referer` de una página del
portal y cookie `token_auth_v3`. Las requests usan `curl_cffi` con huella de
Chrome.

| Uso | Método y path |
|---|---|
| Avisos de la empresa | `GET /api-company-panel/avisos?estado=todos&tipo=portal` |
| Listar postulantes (paginado) | `POST /api-company/empresas/avisos/{idAviso}/postulaciones` body `{sort, pageSize, page, filtros: {tipoPostulante: "POSTULACION"}}` |
| Totales | `GET /api-company/empresas/avisos/{idAviso}/postulantes/totales` |
| Detalle de postulación | `GET /api-company/empresas/postulacion/{idPostulacion}?idCv={idCv}` |
| CV completo | `GET /api-company/empresas/avisos/{idAviso}/postulaciones/{idPostulacion}/cvPostulacion/{idCv}` |
| Detalle del aviso | `GET /api-company/empresas/avisos/{idAviso}` |

La respuesta de `postulaciones` tiene la forma
`{documentos: [...], total, paginacion: {pagina, itemsPorPagina, itemsTotales, orden}, filtrosAplicados: {...}}`.
`Cliente.postulantes()` recorre las páginas hasta juntar `total` documentos.

Los endpoints no son públicos ni están documentados por Bumeran y pueden cambiar
sin aviso. Proyecto no oficial; usalo bajo tu responsabilidad y respetando los
términos del servicio de Bumeran.

## Tests

```bash
uv run python -m unittest
```
