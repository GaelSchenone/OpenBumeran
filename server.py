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
  OPENBUMERAN_COOLDOWN_BASE_S=300  pausa tras login fallido (crece hasta *_MAX_S)
  BUMERAN_LOGIN_TIMEOUT=45, BUMERAN_BASE_URL, BUMERAN_SITE_ID, BUMERAN_BROWSER
"""

import json
import logging
import os
import secrets
import threading
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from pathlib import Path
from typing import Literal

from fastapi import Depends, FastAPI, Header, HTTPException, Query

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows
    fcntl = None

from bumeran import BumeranError, Cliente, TokenError, _fecha_utc, token_vencido
from login_browser import LoginError, login_con_navegador

log = logging.getLogger("openbumeran")
logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"), format="%(asctime)s %(levelname)s %(name)s: %(message)s")

AQUI = Path(__file__).resolve().parent


class Sesion:
    """Mantiene token + vencimiento, y los renueva con login en navegador."""

    CAMPOS_ESTADO = ("token_auth", "expires_at", "session_jwt", "actualizado_en")

    def __init__(self, state_file=None, profile_dir=None, login_fn=None, margen_min=None,
                 base_url=None, site_id=None, cooldown_base_s=None, cooldown_max_s=None):
        self.state_file = Path(
            state_file or os.environ.get("OPENBUMERAN_STATE_FILE") or (AQUI / "state.json")
        )
        self.lock_file = self.state_file.with_suffix(self.state_file.suffix + ".lock")
        self.profile_dir = str(
            profile_dir or os.environ.get("OPENBUMERAN_PROFILE_DIR") or (AQUI / "chromium-profile")
        )
        margen = margen_min if margen_min is not None else float(os.environ.get("OPENBUMERAN_MARGEN_MIN", "15"))
        self.margen_ms = int(margen * 60 * 1000)
        self.base_url = (base_url or os.environ.get("BUMERAN_BASE_URL") or "https://www.bumeran.com.ar").rstrip("/")
        self.site_id = site_id or os.environ.get("BUMERAN_SITE_ID") or "BMAR"
        self.login_fn = login_fn or login_con_navegador
        self.cooldown_base_s = float(
            cooldown_base_s if cooldown_base_s is not None else os.environ.get("OPENBUMERAN_COOLDOWN_BASE_S", "300")
        )
        self.cooldown_max_s = float(
            cooldown_max_s if cooldown_max_s is not None else os.environ.get("OPENBUMERAN_COOLDOWN_MAX_S", "3600")
        )
        self._lock = threading.Lock()
        self._fallos_login = 0
        self._cooldown_hasta = 0.0
        self.ultimo_error = None
        self.estado = self._leer_estado()

    def _leer_estado(self):
        if self.state_file.exists():
            try:
                data = json.loads(self.state_file.read_text())
                if isinstance(data, dict) and data.get("token_auth"):
                    return {k: data.get(k) for k in self.CAMPOS_ESTADO if k in data}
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

    @contextmanager
    def _bloqueo_archivo(self):
        if fcntl is None:
            yield
            return
        self.lock_file.parent.mkdir(parents=True, exist_ok=True)
        with open(self.lock_file, "a+") as f:
            fcntl.flock(f, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(f, fcntl.LOCK_UN)

    def cooldown_restante(self):
        return max(0.0, self._cooldown_hasta - time.time())

    def _registrar_fallo_login(self):
        self._fallos_login += 1
        espera = min(self.cooldown_max_s, self.cooldown_base_s * (2 ** (self._fallos_login - 1)))
        self._cooldown_hasta = time.time() + espera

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

    def renovar(self, forzar=False, token_fallido=None):
        with self._lock:
            with self._bloqueo_archivo():
                self.estado = self._leer_estado()
                if (token_fallido is not None
                        and self.estado.get("token_auth") != token_fallido
                        and self.token_valido()):
                    return self.estado
                if not forzar and self.token_valido(margen_ms=self.margen_ms):
                    return self.estado
                restante = self.cooldown_restante()
                if restante > 0:
                    raise BumeranError(
                        f"Login en pausa por intento fallido; reintentar en {int(restante)} s."
                    )
                try:
                    datos = self._login_real()
                except Exception as e:
                    self.ultimo_error = f"{type(e).__name__}: {e}"
                    self._registrar_fallo_login()
                    raise
                estado = {
                    "token_auth": datos["token_auth"],
                    "expires_at": int(datos["expires_at"]),
                    "session_jwt": datos.get("session_jwt") or "",
                    "actualizado_en": int(time.time() * 1000),
                }
                self._guardar_estado(estado)
                self.ultimo_error = None
                self._fallos_login = 0
                self._cooldown_hasta = 0.0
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
            token_fallido = getattr(cliente, "token_auth", None)
            if not isinstance(token_fallido, str):
                token_fallido = None
            log.warning("La API rechazo el token; renovando sesion y reintentando una vez...")
            self.renovar(forzar=True, token_fallido=token_fallido)
            return fn(self.cliente())

    def estado_publico(self):
        estado = self.estado
        expira = estado.get("expires_at")
        return {
            "conectado": self.token_valido(),
            "expira": _fecha_utc(expira) if expira else None,
            "expira_ms": int(expira) if expira else None,
            "actualizado_en": estado.get("actualizado_en"),
            "cooldown_restante_s": int(self.cooldown_restante()),
            "ultimo_error": self.ultimo_error,
        }


def worker_loop(sesion, stop_event, intervalo=None):
    intervalo = float(intervalo if intervalo is not None else os.environ.get("OPENBUMERAN_WORKER_INTERVAL", "60"))
    while not stop_event.is_set():
        try:
            if not sesion.token_valido(margen_ms=sesion.margen_ms):
                restante = sesion.cooldown_restante() if hasattr(sesion, "cooldown_restante") else 0
                if restante <= 0:
                    log.info("Token vencido o por vencer; renovando sesion con navegador...")
                    sesion.renovar()
                    log.info("Sesion renovada; vence %s", _fecha_utc(sesion.estado.get("expires_at")))
        except Exception as e:
            log.warning("No se pudo renovar la sesion: %s", e)
        espera = intervalo
        try:
            if not sesion.token_valido(margen_ms=sesion.margen_ms):
                restante = sesion.cooldown_restante() if hasattr(sesion, "cooldown_restante") else 0
                if restante > 0:
                    espera = min(max(restante, 1), 300)
        except Exception:
            pass
        stop_event.wait(espera)


_sesion = None


def obtener_sesion():
    global _sesion
    if _sesion is None:
        _sesion = Sesion()
    return _sesion


def _clave_api():
    clave = (os.environ.get("OPENBUMERAN_API_KEY") or "").strip()
    if clave:
        return clave
    if os.environ.get("OPENBUMERAN_ALLOW_NO_AUTH") == "1":
        return ""
    raise RuntimeError(
        "Falta OPENBUMERAN_API_KEY. Configura el secreto o, solo para desarrollo local, "
        "setea OPENBUMERAN_ALLOW_NO_AUTH=1."
    )


@asynccontextmanager
async def lifespan(app):
    clave = _clave_api()
    if not clave:
        log.warning("OPENBUMERAN_ALLOW_NO_AUTH=1: la API queda sin autenticacion.")
    sesion = obtener_sesion()
    stop = threading.Event()
    hilo = None
    if os.environ.get("OPENBUMERAN_WORKER", "1") != "0":
        hilo = threading.Thread(target=worker_loop, args=(sesion, stop), daemon=True, name="bumeran-worker")
        hilo.start()
    else:
        log.info("Worker de renovacion desactivado (OPENBUMERAN_WORKER=0).")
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
    try:
        clave = _clave_api()
    except RuntimeError as e:
        log.error("%s", e)
        raise HTTPException(status_code=503, detail="Servicio sin API key configurada.")
    if clave and not secrets.compare_digest(x_api_key or "", clave):
        raise HTTPException(status_code=401, detail="API key faltante o invalida (header X-API-Key).")


def _error_interno(status, mensaje, exc):
    ref = uuid.uuid4().hex[:8]
    log.error("%s [%s]: %s", mensaje, ref, exc)
    return HTTPException(status_code=status, detail=f"{mensaje} (ref: {ref})")


def _llamar(fn):
    try:
        return obtener_sesion().ejecutar(fn)
    except TokenError as e:
        raise _error_interno(503, "Sesion de Bumeran no disponible", e)
    except (BumeranError, LoginError) as e:
        raise _error_interno(502, "Bumeran devolvio un error", e)


@app.get("/health")
def health():
    return {"ok": True}


@app.get("/status", dependencies=[Depends(verificar_api_key)])
def status():
    return obtener_sesion().estado_publico()


@app.post("/sesion/renovar", dependencies=[Depends(verificar_api_key)])
def renovar_sesion():
    sesion = obtener_sesion()
    try:
        sesion.renovar(forzar=True)
    except (BumeranError, LoginError) as e:
        raise _error_interno(503, "No se pudo renovar la sesion de Bumeran", e)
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
    page: int = Query(0, ge=0),
    page_size: int = Query(25, ge=1, le=50),
    sort: Literal["RELEVANTES", "RECIENTES", "CV_MATCH_V2"] = "RELEVANTES",
    tipo: Literal["POSTULACION", "RECOMENDACION", "TODOS"] = "POSTULACION",
    tipo_aviso: str | None = None,
):
    if full:
        if page_size > 25:
            raise HTTPException(status_code=422, detail="page_size maximo 25 cuando full=true.")
        return _llamar(lambda c: c.postulantes_completos_pagina(aviso_id, page, page_size, sort, tipo, tipo_aviso))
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
