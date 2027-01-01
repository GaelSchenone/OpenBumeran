#!/usr/bin/env python3
"""Cliente de la API del portal de empresas de Bumeran.

Saca la lista completa de postulantes de un aviso y, opcionalmente, el detalle
de cada postulacion y el CV completo.

Autenticacion: cookie `token_auth_v3` de una sesion iniciada en
https://www.bumeran.com.ar/empresas/ingreso. El servidor emite ademas
`token_expiration_auth_milis_v3` con el vencimiento (login + 3 h); pasado ese
momento la API responde HTTP 500 ("Internal Server Error") aunque la cookie
siga presente. Se puede refrescar con `bumeran.py sync-cookie` desde el
navegador logueado.
"""

import argparse
import json
import os
import sys
import time
import urllib.parse
from datetime import datetime, timezone
from pathlib import Path

from curl_cffi import requests

AQUI = Path(__file__).resolve().parent


def _cargar_env():
    env_file = AQUI / ".env"
    if not env_file.exists():
        return
    for linea in env_file.read_text().splitlines():
        linea = linea.strip()
        if not linea or linea.startswith("#") or "=" not in linea:
            continue
        clave, valor = linea.split("=", 1)
        os.environ.setdefault(clave.strip(), valor.strip().strip('"').strip("'"))


_cargar_env()


class BumeranError(Exception):
    pass


class TokenError(BumeranError):
    """Token de sesion vencido o invalido (requiere renovar la sesion)."""


def token_vencido(expira_ms, ahora_ms=None):
    if not expira_ms:
        return False
    ahora = int(time.time() * 1000) if ahora_ms is None else ahora_ms
    return ahora >= int(expira_ms)


def _fecha_utc(ms):
    return datetime.fromtimestamp(int(ms) / 1000, timezone.utc).strftime("%Y-%m-%d %H:%M:%S UTC")


class Cliente:
    def __init__(self, token_auth=None, base_url=None, site_id=None, token_expires_at=None, session_jwt=None):
        token = token_auth or os.environ.get("BUMERAN_TOKEN_AUTH")
        if not token:
            raise BumeranError(
                "Falta BUMERAN_TOKEN_AUTH en el entorno o en .env "
                "(cookie token_auth_v3 del portal de empresas)."
            )
        self.token_auth = token
        self.base_url = (base_url or os.environ.get("BUMERAN_BASE_URL") or "https://www.bumeran.com.ar").rstrip("/")
        self.site_id = site_id or os.environ.get("BUMERAN_SITE_ID") or "BMAR"
        self.http = requests.Session(impersonate="chrome")
        self.http.cookies.set("token_auth_v3", token, domain=urllib.parse.urlparse(self.base_url).hostname, path="/")
        self.headers = {
            "accept": "application/json, text/plain, */*",
            "x-site-id": self.site_id,
            "referer": self.base_url + "/empresas/avisos/listado",
        }
        jwt = session_jwt if session_jwt is not None else os.environ.get("BUMERAN_SESSION_JWT")
        if jwt:
            self.headers["x-session-jwt"] = jwt
        if token_expires_at is not None:
            self.token_expires_at = int(token_expires_at) if token_expires_at else None
        else:
            expira = os.environ.get("BUMERAN_TOKEN_EXPIRES_AT")
            self.token_expires_at = int(expira) if expira else None

    def _req(self, metodo, path, **kwargs):
        if token_vencido(self.token_expires_at):
            raise TokenError(
                f"El token de sesion vencio el {_fecha_utc(self.token_expires_at)}. "
                "Renovalo con `uv run bumeran.py sync-cookie` o `uv run bumeran.py login`."
            )
        headers = {**self.headers, **kwargs.pop("headers", {})}
        url = self.base_url + path
        r = self.http.request(metodo, url, headers=headers, timeout=60, **kwargs)
        if r.status_code == 401 or (r.status_code == 500 and r.text.strip() == '"Internal Server Error"'):
            raise TokenError(
                f"{metodo} {path} -> HTTP {r.status_code}: token de sesion vencido o invalido "
                "(la API devuelve 500 en vez de 401 cuando el token no sirve). "
                "Renovalo con `uv run bumeran.py sync-cookie` o `uv run bumeran.py login`."
            )
        if r.status_code >= 400:
            raise BumeranError(f"{metodo} {path} -> HTTP {r.status_code}: {r.text[:300]}")
        if not r.content:
            return None
        return r.json()

    # --- endpoints -----------------------------------------------------------------

    def avisos(self):
        """GET /api-company-panel/avisos: avisos de la empresa."""
        return self._req("GET", "/api-company-panel/avisos?estado=todos&tipo=portal")

    def aviso(self, aviso_id):
        return self._req("GET", f"/api-company/empresas/avisos/{aviso_id}")

    def totales(self, aviso_id):
        return self._req("GET", f"/api-company/empresas/avisos/{aviso_id}/postulantes/totales")

    def _pagina_postulaciones(self, aviso_id, page, page_size, sort, tipo):
        body = {
            "sort": sort,
            "pageSize": page_size,
            "page": page,
            "filtros": {"tipoPostulante": tipo},
        }
        return self._req(
            "POST",
            f"/api-company/empresas/avisos/{aviso_id}/postulaciones",
            json=body,
            headers={"content-type": "application/json"},
        )

    def postulantes(self, aviso_id, page_size=50, sort="RELEVANTES", tipo="POSTULACION"):
        """Lista completa de postulantes, paginando hasta agotar el total."""
        documentos = []
        page = 0
        while True:
            data = self._pagina_postulaciones(aviso_id, page, page_size, sort, tipo)
            lote = data.get("documentos") or []
            documentos.extend(lote)
            total = data.get("total")
            if total is None:
                total = (data.get("paginacion") or {}).get("itemsTotales", 0)
            if not lote or len(documentos) >= total:
                break
            page += 1
            if page > 10_000:
                raise BumeranError("Demasiadas paginas; corto para evitar un loop.")
        return documentos

    def postulacion(self, id_postulacion, id_cv=None, tipo_aviso=None):
        params = {}
        if id_cv:
            params["idCv"] = id_cv
        if tipo_aviso:
            params["tipoAviso"] = tipo_aviso
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        return self._req("GET", f"/api-company/empresas/postulacion/{id_postulacion}{query}")

    def cv(self, aviso_id, id_postulacion, id_cv, screening=False, tipo_aviso=None):
        params = {}
        if screening:
            params["screening"] = "true"
        if tipo_aviso:
            params["tipoAviso"] = tipo_aviso
        query = ("?" + urllib.parse.urlencode(params)) if params else ""
        path = f"/api-company/empresas/avisos/{aviso_id}/postulaciones/{id_postulacion}/cvPostulacion/{id_cv}{query}"
        return self._req("GET", path)

    def _tipo_aviso(self, aviso_id, tipo_aviso=None):
        if tipo_aviso is not None:
            return tipo_aviso
        try:
            return (self.aviso(aviso_id) or {}).get("tipoDeAviso")
        except TokenError:
            raise
        except BumeranError:
            return None

    def _enriquecer_documento(self, doc, aviso_id, tipo_aviso=None):
        post = doc.get("postulacion") or {}
        curr = doc.get("curriculum") or {}
        id_postulacion = post.get("id")
        id_cv = curr.get("id")
        item = {"resumen": doc}
        if id_postulacion:
            try:
                item["detalle"] = self.postulacion(id_postulacion, id_cv, tipo_aviso)
            except TokenError:
                raise
            except BumeranError as e:
                item["detalle_error"] = str(e)
        if id_postulacion and id_cv:
            try:
                item["cv"] = self.cv(aviso_id, id_postulacion, id_cv, tipo_aviso=tipo_aviso)
            except TokenError:
                raise
            except BumeranError as e:
                item["cv_error"] = str(e)
        return item

    def postulantes_completos_pagina(self, aviso_id, page=0, page_size=20, sort="RELEVANTES",
                                     tipo="POSTULACION", tipo_aviso=None):
        """Una pagina de postulantes con detalle y CV (acota las llamadas por request)."""
        tipo_aviso = self._tipo_aviso(aviso_id, tipo_aviso)
        data = self._pagina_postulaciones(aviso_id, page, page_size, sort, tipo)
        lote = data.get("documentos") or []
        total = data.get("total")
        if total is None:
            total = (data.get("paginacion") or {}).get("itemsTotales", 0)
        documentos = [self._enriquecer_documento(doc, aviso_id, tipo_aviso) for doc in lote]
        return {"documentos": documentos, "total": total, "pagina": page, "itemsPorPagina": page_size}

    def postulantes_completos(self, aviso_id, page_size=50, sort="RELEVANTES", tipo="POSTULACION", tipo_aviso=None):
        """Postulantes + detalle de cada postulacion + CV completo (recorre todas las paginas)."""
        tipo_aviso = self._tipo_aviso(aviso_id, tipo_aviso)
        resultado = []
        page = 0
        while True:
            data = self._pagina_postulaciones(aviso_id, page, page_size, sort, tipo)
            lote = data.get("documentos") or []
            for doc in lote:
                resultado.append(self._enriquecer_documento(doc, aviso_id, tipo_aviso))
            total = data.get("total")
            if total is None:
                total = (data.get("paginacion") or {}).get("itemsTotales", 0)
            if not lote or len(resultado) >= total:
                break
            page += 1
            if page > 10_000:
                raise BumeranError("Demasiadas paginas; corto para evitar un loop.")
        return resultado


def _actualizar_env(valores, env_file=None):
    env_file = Path(env_file) if env_file is not None else (AQUI / ".env")
    lineas = env_file.read_text().splitlines() if env_file.exists() else []
    pendientes = dict(valores)
    salida = []
    for linea in lineas:
        if "=" in linea and not linea.lstrip().startswith("#"):
            clave = linea.split("=", 1)[0].strip()
            if clave in pendientes:
                salida.append(f"{clave}={pendientes.pop(clave)}")
                continue
        salida.append(linea)
    salida.extend(f"{k}={v}" for k, v in pendientes.items())
    env_file.parent.mkdir(parents=True, exist_ok=True)
    tmp = env_file.with_suffix(env_file.suffix + ".tmp")
    tmp.write_text("\n".join(salida) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, env_file)
    return env_file


def _sync_cookie():
    """Trae las cookies frescas de la pestana de Bumeran abierta en el navegador (CLI `browse`) y actualiza .env."""
    import subprocess

    tabs = json.loads(subprocess.run(["browse", "tabs"], capture_output=True, text=True, check=True).stdout)["tabs"]
    candidatos = [t for t in tabs if "bumeran.com" in t.get("url", "") and "/empresas" in t.get("url", "")]
    if not candidatos:
        raise BumeranError("No hay una pestana de bumeran.com/empresas abierta en el navegador.")
    tab = candidatos[0]["tab"]
    raw = subprocess.run(["browse", "eval", str(tab), "document.cookie"], capture_output=True, text=True, check=True).stdout.strip().strip('"')
    cookies = dict(parte.split("=", 1) for parte in raw.split("; ") if "=" in parte)
    token = cookies.get("token_auth_v3")
    if not token:
        raise BumeranError("La pestana de Bumeran no tiene la cookie token_auth_v3 (sesion vencida o sin login).")
    jwt = subprocess.run(
        ["browse", "eval", str(tab), "localStorage.getItem('sessionJwt') || ''"],
        capture_output=True, text=True, check=True,
    ).stdout.strip().strip('"')
    cambios = {"BUMERAN_TOKEN_AUTH": token}
    expira = cookies.get("token_expiration_auth_milis_v3")
    if expira and expira.isdigit():
        cambios["BUMERAN_TOKEN_EXPIRES_AT"] = expira
    if jwt:
        cambios["BUMERAN_SESSION_JWT"] = jwt
    return _actualizar_env(cambios)


def _login_y_guardar_env(profile_dir=None, browser_path=None):
    from login_browser import login_con_navegador

    email = os.environ.get("BUMERAN_EMAIL")
    password = os.environ.get("BUMERAN_PASSWORD")
    if not email or not password:
        raise BumeranError("Faltan BUMERAN_EMAIL y BUMERAN_PASSWORD en el entorno o en .env.")
    base_url = (os.environ.get("BUMERAN_BASE_URL") or "https://www.bumeran.com.ar").rstrip("/")
    sesion = login_con_navegador(
        email, password, base_url=base_url,
        profile_dir=profile_dir or os.environ.get("OPENBUMERAN_PROFILE_DIR") or None,
        browser_path=browser_path or os.environ.get("BUMERAN_BROWSER") or None,
    )
    _actualizar_env({
        "BUMERAN_TOKEN_AUTH": sesion["token_auth"],
        "BUMERAN_TOKEN_EXPIRES_AT": sesion["expires_at"],
        "BUMERAN_SESSION_JWT": sesion.get("session_jwt") or "",
    })
    return sesion


def _emitir(data, output=None):
    texto = json.dumps(data, ensure_ascii=False, indent=2)
    if output:
        Path(output).write_text(texto + "\n")
        print(f"Guardado en {output}", file=sys.stderr)
    else:
        print(texto)


def main(argv=None):
    parser = argparse.ArgumentParser(description="API de postulantes de Bumeran para empresas")
    sub = parser.add_subparsers(dest="cmd", required=True)

    sub.add_parser("avisos", help="Listar los avisos de la empresa")
    sub.add_parser("sync-cookie", help="Refrescar la cookie desde el navegador logueado")
    sub.add_parser("login", help="Iniciar sesion automaticamente con el navegador y actualizar .env")

    p = sub.add_parser("postulantes", help="Listar (y opcionalmente completar) los postulantes de un aviso")
    p.add_argument("aviso_id")
    p.add_argument("--full", action="store_true", help="Incluir detalle de postulacion y CV completo de cada postulante (sin el recorte del exportable a Excel)")
    p.add_argument("--page-size", type=int, default=50)
    p.add_argument("--sort", default="RELEVANTES")
    p.add_argument("--tipo", default="POSTULACION")
    p.add_argument("--tipo-aviso", default=None, help="Valor de tipoAviso que espera el backend (ej. Gratis)")
    p.add_argument("-o", "--output")

    p = sub.add_parser("detalle", help="Detalle de una postulacion")
    p.add_argument("id_postulacion")
    p.add_argument("--id-cv", default=None)
    p.add_argument("--tipo-aviso", default=None)
    p.add_argument("-o", "--output")

    p = sub.add_parser("cv", help="CV completo de una postulacion")
    p.add_argument("aviso_id")
    p.add_argument("id_postulacion")
    p.add_argument("id_cv")
    p.add_argument("--screening", action="store_true")
    p.add_argument("--tipo-aviso", default=None)
    p.add_argument("-o", "--output")

    args = parser.parse_args(argv)

    if args.cmd == "sync-cookie":
        ruta = _sync_cookie()
        print(f"Cookies actualizadas en {ruta}", file=sys.stderr)
        return 0

    if args.cmd == "login":
        sesion = _login_y_guardar_env()
        print(f"Sesion iniciada; token valido hasta {_fecha_utc(sesion['expires_at'])}", file=sys.stderr)
        return 0

    cliente = Cliente()
    if args.cmd == "avisos":
        data = cliente.avisos()
        resumen = [
            {k: a.get(k) for k in ("id", "titulo", "estado", "tipo", "totalPostulaciones", "fechaPublicacion")}
            for a in data.get("content", [])
        ]
        _emitir(resumen)
    elif args.cmd == "postulantes":
        if args.full:
            data = cliente.postulantes_completos(args.aviso_id, args.page_size, args.sort, args.tipo, args.tipo_aviso)
        else:
            data = cliente.postulantes(args.aviso_id, args.page_size, args.sort, args.tipo)
        _emitir(data, args.output)
    elif args.cmd == "detalle":
        _emitir(cliente.postulacion(args.id_postulacion, args.id_cv, args.tipo_aviso), args.output)
    elif args.cmd == "cv":
        _emitir(cliente.cv(args.aviso_id, args.id_postulacion, args.id_cv, args.screening, args.tipo_aviso), args.output)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except BumeranError as e:
        print(f"Error: {e}", file=sys.stderr)
        sys.exit(1)
