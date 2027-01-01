# Despliegue en Azure (sin probar todavía)

> **Aviso importante:** este despliegue **no fue probado en Azure**. Todo lo que
> sabemos del login automático viene de pruebas locales en una máquina con IP
> residencial, donde Brave/Chromium lanzado de forma normal bajo un display
> (y controlado por CDP) pasó Cloudflare Turnstile. Falta validar:
>
> - si Turnstile acepta el login desde una **IP de datacenter de Azure** o pide
>   una interacción manual (checkbox);
> - si el Chromium de Debian dentro de un contenedor con `xvfb-run` se comporta
>   igual que Brave en la prueba local;
> - el costo real y el arranque en frío de Container Apps.
>
> Si Turnstile pide interacción desde Azure, la alternativa es correr el mismo
> contenedor/worker en una máquina de la oficina (IP residencial) y que envíe el
> token al backend en Azure, o usar la API/integración oficial de Bumeran.

## Arquitectura

Un solo contenedor (`Dockerfile`) con:

- **FastAPI** (`server.py`): expone la API de avisos/postulantes/CV y el estado
  de la sesión.
- **Worker** (hilo dentro del mismo proceso): revisa cada `OPENBUMERAN_WORKER_INTERVAL`
  segundos; si el token expira en menos de `OPENBUMERAN_MARGEN_MIN` minutos (o
  no hay token), abre Chromium headed bajo Xvfb, hace login con
  `BUMERAN_EMAIL`/`BUMERAN_PASSWORD`, y guarda el token nuevo en
  `OPENBUMERAN_STATE_FILE`.
- **Perfil de Chromium** persistente en `OPENBUMERAN_PROFILE_DIR` para que
  Cloudflare vea un navegador con historia.
- Si la API recibe un token rechazado (401 o 500 `Internal Server Error`
  exacto), renueva la sesión y reintenta una vez; los 403 se devuelven como
  error sin relogin.
- Los intentos de login tienen cooldown exponencial tras un fallo
  (`OPENBUMERAN_COOLDOWN_BASE_S` / `OPENBUMERAN_COOLDOWN_MAX_S`) y un lock de
  archivo en `/data` evita logins simultáneos entre procesos.

Estado y credenciales:

- `BUMERAN_EMAIL` / `BUMERAN_PASSWORD` y `OPENBUMERAN_API_KEY` deberían venir de
  **Azure Key Vault** (Container Apps secrets reference con Managed Identity).
- El token renovado (`state.json`) es un bearer credential: guardalo en un
  volumen persistente privado (Azure Files montado en `/data`) con permisos
  restringidos. Si no se monta volumen, el estado se pierde al reiniciar y el
  worker vuelve a loguearse (funciona, pero gasta un login).
- El perfil de Chromium también va en `/data/chromium-profile`.
- El contenedor no debe recibir `.env`; las variables se configuran en Azure.

## Pasos sugeridos (Container Apps)

1. Construir y subir la imagen a Azure Container Registry (o GHCR):

   ```bash
   docker build -t <registry>/openbumeran:latest .
   docker push <registry>/openbumeran:latest
   ```

2. Crear los secretos en Key Vault (o usar secrets del Container App):

   ```bash
   az keyvault secret set --vault-name <vault> --name bumeran-email --value '<email>'
   az keyvault secret set --vault-name <vault> --name bumeran-password --value '<password>'
   az keyvault secret set --vault-name <vault> --name openbumeran-api-key --value '<api-key>'
   ```

3. Crear el Container App con **1 réplica fija** (para que no haya dos logins
   simultáneos), ingress en el puerto `8000`, Managed Identity con rol
   `Key Vault Secrets User` sobre el vault, y volumen persistente en `/data`.
   Las variables de entorno mínimas son:

   - `BUMERAN_EMAIL` (secret ref a `bumeran-email`)
   - `BUMERAN_PASSWORD` (secret ref a `bumeran-password`)
   - `OPENBUMERAN_API_KEY` (secret ref a `openbumeran-api-key`; obligatoria)
   - `OPENBUMERAN_STATE_FILE=/data/state.json`
   - `OPENBUMERAN_PROFILE_DIR=/data/chromium-profile`
   - `BUMERAN_SITE_ID=BMAR`
   - opcionales: `BUMERAN_LOGIN_TIMEOUT=45`,
     `OPENBUMERAN_COOLDOWN_BASE_S=300`, `OPENBUMERAN_COOLDOWN_MAX_S=3600`,
     `BUMERAN_BROWSER=/usr/bin/chromium` (si no lo encuentra solo)

   El `CMD` de la imagen ya arranca `xvfb-run -a ... python server.py`.

4. Probar el health check y una consulta:

   ```bash
   curl https://<app-url>/health
   curl -H "X-API-Key: <api-key>" https://<app-url>/status
   curl -H "X-API-Key: <api-key>" https://<app-url>/avisos
   ```

5. Validar el primer login: en los logs debería verse la renovación de sesión y
   en `/status` el campo `expira`. Si los logs muestran error de Turnstile o
   timeout, revisar el aviso de arriba.

## Endpoints

| Método | Path | Descripción |
|---|---|---|
| GET | `/health` | Liveness público (`{"ok": true}`) |
| GET | `/status` | Estado de la sesión y último error (requiere API key) |
| POST | `/sesion/renovar` | Fuerza un login nuevo (requiere API key) |
| GET | `/avisos` | Avisos de la empresa |
| GET | `/avisos/{id}/totales` | Totales de postulantes del aviso |
| GET | `/avisos/{id}/postulantes` | Lista completa; con `?full=true&page=&page_size=` enriquece una página con detalle + CV (máx. 25) |
| GET | `/avisos/{id}/cv/{idPostulacion}/{idCv}` | CV completo de una postulación |
| GET | `/postulaciones/{idPostulacion}` | Detalle de una postulación |

`OPENBUMERAN_API_KEY` es obligatoria: si falta, el servicio no arranca (solo
para desarrollo local existe `OPENBUMERAN_ALLOW_NO_AUTH=1`). Todos los endpoints
salvo `/health` requieren el header `X-API-Key`.

## Riesgos a tener en cuenta

- **Turnstile en Azure**: es la incógnita principal; ver aviso arriba.
- **ToS de Bumeran**: el uso automatizado de una API no oficial puede derivar en
  suspensión de la cuenta empresa. Conviene que el Hipódromo lo valide con su
  ejecutivo de cuenta y tenga un plan B (worker on-prem o integración oficial).
- **2FA**: el login automático asume que la cuenta de Bumeran **no tiene 2FA**
  (es el caso de la cuenta usada en las pruebas). Si Bumeran pide un código de
  6 dígitos, el worker no puede resolverlo: el login falla, `/status` devuelve
  `conectado: false` y el error queda en `ultimo_error` y en los logs. No hay
  UI para ingresar el código; como workaround se puede obtener el token a mano
  (login en navegador + `sync-cookie`) y cargarlo en el estado o en
  `BUMERAN_TOKEN_AUTH` (dura 3 h). Soportarlo desatendido requeriría integrar
  la lectura del código desde la casilla de mail (no implementado).
- **Frecuencia**: cada login crea una sesión nueva; con la renovación a 3 h son
  ~8 logins/día si el token se renueva siempre. Se puede bajar el volumen
  renovando solo cuando hace falta (por ejemplo al inicio de cada sync). Los
  fallos de login tienen cooldown exponencial para no martillar la cuenta.
- **Datos**: `state.json` y el perfil de Chromium contienen credenciales de
  sesión (cookies); el volumen `/data` debe ser privado. No se guarda el
  `refresh_token` en `state.json`, pero el perfil del navegador sí conserva
  cookies.
- **Shell del contenedor**: el login automático necesita `xvfb` + Chromium; la
  imagen es más pesada (~1.5 GB) y no arranca en Azure Functions Linux
  Consumption. Usar Container Apps o App Service en contenedor.
