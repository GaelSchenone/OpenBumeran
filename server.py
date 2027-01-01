#!/usr/bin/env python3
"""Servicio HTTP OpenBumeran: API de avisos/postulantes + worker de sesion.

Expone una API REST (FastAPI) para consultar avisos y postulantes de la cuenta
empresa de Bumeran, y mantiene la sesion renovandose automaticamente con un
Chromium real (login con Turnstile) cuando el token de 3 h esta por vencer.

Configuracion por variables de entorno (en Azure se referencian desde Key Vault):
  BUMERAN_EMAIL, BUMERAN_PASSWORD   credenciales de la cuenta empresa
  OPENBUMERAN_API_KEY               si esta, exige header X-API-Key
  OPENBUMERAN_STATE_FILE            archivo JSON con el token (default state.json)
  OPENBUMERAN_PROFILE_DIR           perfil persistente de Chromium
  OPENBUMERAN_WORKER=0              desactiva el worker de renovacion
  OPENBUMERAN_MARGEN_MIN=15         renueva cuando faltan estos minutos
  OPENBUMERAN_WORKER_INTERVAL=60    cada cuantos segundos revisa el worker
  BUMERAN_BASE_URL, BUMERAN_SITE_ID, BUMERAN_BROWSER
"""

import json
import logging
import os
import threading
import time
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Header, HTTPException

from bumeran import BumeranError, Cliente, TokenError, _cargar_env, _fecha_utc, token_vencido
from login_browser import LoginError, login_con_navegador

_cargar_env()

log = logging.getLogger("openbumeran")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

AQUI = Path(__file__).resolve().parent


class Sesion:
    """Mantiene token + vencimiento, y los renueva con login en navegador."""

    def __init__(self, state_file=None, profile_dir=None, login_fn=None, margen_min=None,
                 base_url=None, site_id=None):
        self.state_file = Path(
            state_file or os.environ.get("OPENBUMERAN_STATE_FILE") or (AQUI / "state.json")
        )
        self.profile_dir = str(
            profile_dir or os.environ.get("OPENBUMERAN_PROFILE_DIR") or (AQUI / "chromium-profile")
        )
        margen = margen_min if margen_min is not None else float(os.environ.get("OPENBUMERAN_MARGEN_MIN", "15"))
        self.margen_ms = int(margen * 60 * 1000)
        self.base_url = (base_url or os.environ.get("BUMERAN_BASE_URL") or "https://www.bumeran.com.ar").rstrip("/")
        self.site_id = site_id or os.environ.get("BUMERAN_SITE_ID") or "BMAR"
        self.login_fn = login_fn or login_con_navegador
        self._lock = threading.Lock()
        self.ultimo_error = None
        self.estado = self._leer_estado()

    def _leer_estado(self):
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                if isinstance(data, dict) and data.get("token_auth"):
                    return data
            except Exception as e:
                log.warning("No pude leer %s: %s", self.state_file, e)
        token = os.environ.get("BUMERAN_TOKEN_AUTH")
        if token:
            expira = os.environ.get("BUMERAN_TOKEN_EXPIRES_AT")
            return {
                "token_auth": token,
                "expires_at": int(expira) if expira and expira.isdigit() else None,
                "session_jwt": os.environ.get("BUMERAN_SESSION_JWT", ""),
            }
        return {}

    def _guardar_estado(self, estado):
        self.state_file.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.state_file.with_suffix(self.state_file.suffix + ".tmp")
        tmp.write_text(json.dumps(estado, indent=2))
        os.chmod(tmp, 0o600)
        os.replace(tmp, self.state_file)
        self.estado = estado

    def token_valido(self, margen_ms=0):
        expira = self.estado.get("expires_at")
        if not self.estado.get("token_auth") or not expira:
            return False
        return not token_vencido(int(expira) - int(margen_ms))

    def _login_real(self):
        email = os.environ.get("BUMERAN_EMAIL")
        password = os.environ.get("BUMERAN_PASSWORD")
        if not email or not password:
            raise BumeranError("Faltan BUMERAN_EMAIL y BUMERAN_PASSWORD para iniciar sesion.")
        return self.login_fn(
            email, password, base_url=self.base_url, profile_dir=self.profile_dir,
            browser_path=os.environ.get("BUMERAN_BROWSER") or None,
        )

    def renovar(self, forzar=False):
        with self._lock:
            if not forzar and self.token_valido(margen_ms=self.margen_ms):
                return self.estado
            try:
                datos = self._login_real()
            except Exception as e:
                self.ultimo_error = f"{type(e).__name__}: {e}"
                raise
            estado = {
                "token_auth": datos["token_auth"],
                "expires_at": int(datos["expires_at"]),
                "session_jwt": datos.get("session_jwt") or "",
                "refresh_token": datos.get("refresh_token") or "",
                "actualizado_en": int(time.time() * 1000),
            }
            self._guardar_estado(estado)
            self.ultimo_error = None
            return estado

    def cliente(self):
        if not self.token_valido():
            try:
                self.renovar()
            except Exception as e:
                self.ultimo_error = f"{type(e).__name__}: {e}"
                raise TokenError(f"No hay sesion valida y no se pudo renovar: {e}")
        estado = self.estado
        if not estado.get("token_auth"):
            raise TokenError("No hay sesion de Bumeran; configura BUMERAN_EMAIL/BUMERAN_PASSWORD.")
        return Cliente(
            token_auth=estado["token_auth"],
            base_url=self.base_url,
            site_id=self.site_id,
            token_expires_at=estado.get("expires_at"),
            session_jwt=estado.get("session_jwt") or "",
        )

    def ejecutar(self, fn):
        cliente = self.cliente()
        try:
            return fn(cliente)
        except TokenError:
            log.warning("La API rechazo el token; renovando sesion y reintentando una vez...")
            self.renovar(forzar=True)
            return fn(self.cliente())

    def estado_publico(self):
        estado = self.estado
        expira = estado.get("expires_at")
        return {
            "conectado": self.token_valido(),
            "expira": _fecha_utc(expira) if expira else None,
            "expira_ms": int(expira) if expira else None,
            "actualizado_en": estado.get("actualizado_en"),
            "ultimo_error": self.ultimo_error,
        }


def worker_loop(sesion, stop_event, intervalo=None):
    intervalo = float(intervalo if intervalo is not None else os.environ.get("OPENBUMERAN_WORKER_INTERVAL", "60"))
    fallos = 0
    while not stop_event.is_set():
        try:
            if not sesion.token_valido(margen_ms=sesion.margen_ms):
                log.info("Token vencido o por vencer; renovando sesion con navegador...")
                sesion.renovar()
                log.info("Sesion renovada; vence %s", _fecha_utc(sesion.estado.get("expires_at")))
            fallos = 0
        except Exception as e:
            fallos += 1
            sesion.ultimo_error = f"{type(e).__name__}: {e}"
            log.warning("No se pudo renovar la sesion (intento %d): %s", fallos, e)
        espera = intervalo if fallos == 0 else min(1800, 60 * fallos)
        stop_event.wait(espera)


_sesion = None


def obtener_sesion():
    global _sesion
    if _sesion is None:
        _sesion = Sesion()
    return _sesion


@asynccontextmanager
async def lifespan(app):
    sesion = obtener_sesion()
    stop = threading.Event()
    hilo = None
    if os.environ.get("OPENBUMERAN_WORKER", "1") != "0":
        hilo = threading.Thread(target=worker_loop, args=(sesion, stop), daemon=True, name="bumeran-worker")
        hilo.start()
    else:
        log.info("Worker de renovacion desactivado (OPENBUMERAN_WORKER=0).")
    if not os.environ.get("OPENBUMERAN_API_KEY"):
        log.warning("OPENBUMERAN_API_KEY no esta configurada: la API queda sin autenticacion.")
    app.state.stop_worker = stop
    yield
    stop.set()
    if hilo is not None:
        hilo.join(timeout=2)


app = FastAPI(
    title="OpenBumeran",
    description="API no oficial para consultar avisos y postulantes del portal de empresas de Bumeran.",
    version="0.2.0",
    lifespan=lifespan,
)


def verificar_api_key(x_api_key: str = Header(default=None, alias="X-API-Key")):
    clave = os.environ.get("OPENBUMERAN_API_KEY")
    if clave and x_api_key != clave:
        raise HTTPException(status_code=401, detail="API key faltante o invalida (header X-API-Key).")


def _llamar(fn):
    try:
        return obtener_sesion().ejecutar(fn)
    except TokenError as e:
        raise HTTPException(status_code=503, detail=str(e))
    except (BumeranError, LoginError) as e:
        raise HTTPException(status_code=502, detail=str(e))


@app.get("/health")
def health():
    sesion = obtener_sesion()
    return {"ok": True, **sesion.estado_publico()}


@app.post("/sesion/renovar", dependencies=[Depends(verificar_api_key)])
def renovar_sesion():
    sesion = obtener_sesion()
    try:
        sesion.renovar(forzar=True)
    except (BumeranError, LoginError) as e:
        raise HTTPException(status_code=503, detail=str(e))
    return sesion.estado_publico()


@app.get("/avisos", dependencies=[Depends(verificar_api_key)])
def avisos():
    return _llamar(lambda c: c.avisos())


@app.get("/avisos/{aviso_id}/totales", dependencies=[Depends(verificar_api_key)])
def totales(aviso_id: int):
    return _llamar(lambda c: c.totales(aviso_id))


@app.get("/avisos/{aviso_id}/postulantes", dependencies=[Depends(verificar_api_key)])
def postulantes(
    aviso_id: int,
    full: bool = False,
    page_size: int = 50,
    sort: str = "RELEVANTES",
    tipo: str = "POSTULACION",
    tipo_aviso: str | None = None,
):
    if full:
        return _llamar(lambda c: c.postulantes_completos(aviso_id, page_size, sort, tipo, tipo_aviso))
    return _llamar(lambda c: c.postulantes(aviso_id, page_size, sort, tipo))


@app.get("/avisos/{aviso_id}/cv/{id_postulacion}/{id_cv}", dependencies=[Depends(verificar_api_key)])
def cv(aviso_id: int, id_postulacion: int, id_cv: int, screening: bool = False, tipo_aviso: str | None = None):
    return _llamar(lambda c: c.cv(aviso_id, id_postulacion, id_cv, screening, tipo_aviso))


@app.get("/postulaciones/{id_postulacion}", dependencies=[Depends(verificar_api_key)])
def postulacion(id_postulacion: int, id_cv: int | None = None, tipo_aviso: str | None = None):
    return _llamar(lambda c: c.postulacion(id_postulacion, id_cv, tipo_aviso))


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "8000")))
