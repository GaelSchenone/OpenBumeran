# OpenBumeran

Ingeniería inversa de la API del portal de empresas de Bumeran, con un cliente
en Python para obtener tus avisos publicados y la lista completa de postulantes
de cada aviso, con su detalle y CV.

Proyecto personal no oficial, sin relación con Bumeran. Pensado para usarse con
tu propia cuenta de empresa y tus propios avisos.

## Requisitos

- Python 3.10+
- [`uv`](https://docs.astral.sh/uv/)
- Una sesión iniciada en el portal de empresas: <https://www.bumeran.com.ar/empresas/ingreso>

## Configuración

La autenticación usa la cookie `token_auth_v3` de tu sesión del portal. Copiala
desde DevTools (Application → Cookies → `www.bumeran.com.ar`) a un archivo
`.env` en la raíz del repo (no se versiona):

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
> navegador. El cliente no renueva el token solo.

Para renovarlo:

1. Tené abierta y logueada una pestaña de Bumeran empresas en el navegador
   (`https://www.bumeran.com.ar/empresas/...`).
2. Con la CLI [`browse`](https://github.com/steipete/browse) instalada, corré:

   ```bash
   uv run bumeran.py sync-cookie
   ```

   Lee `token_auth_v3` y su vencimiento (`token_expiration_auth_milis_v3`) del
   navegador y reescribe `.env` (`BUMERAN_TOKEN_AUTH` y
   `BUMERAN_TOKEN_EXPIRES_AT`).
3. Sin `browse`, copiá a mano `token_auth_v3` desde DevTools
   (Application → Cookies → `www.bumeran.com.ar`) a `.env`; opcionalmente
   copiá también `token_expiration_auth_milis_v3` a
   `BUMERAN_TOKEN_EXPIRES_AT`.

Si `BUMERAN_TOKEN_EXPIRES_AT` está en `.env` y ya pasó, el cliente ni siquiera
llama a la API: avisa que el token venció e indica cómo renovarlo. Si la API
responde HTTP 401/403/500 `Internal Server Error`, lo primero a revisar es el
vencimiento o validez del token.

## Uso

```bash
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
