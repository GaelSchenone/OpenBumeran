"""Login automatico al portal de empresas de Bumeran con un Chromium real.

Lanza Brave/Chromium de forma normal (sin los flags de automatizacion de
Playwright), se conecta por CDP y completa el formulario de ingreso. Asi
Cloudflare Turnstile corre en un navegador real. Necesita un display: en
escritorio usa el DISPLAY del sistema; en servidores se ejecuta bajo `xvfb-run`.
"""

import glob
import os
import shutil
import signal
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path


class LoginError(Exception):
    pass


def _argumentos_navegador(navegador, perfil, puerto, root=False):
    args = [
        navegador,
        f"--user-data-dir={perfil}",
        f"--remote-debugging-port={puerto}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "--disable-dev-shm-usage",
        "--window-size=1366,900",
        "about:blank",
    ]
    if root:
        # Chromium no arranca como root sin este flag (tipico en contenedores).
        args.insert(1, "--no-sandbox")
    return args


def _sesion_cookie_nueva(cookies, token_viejo, expira_vieja):
    if "token_auth_v3" not in cookies or "token_expiration_auth_milis_v3" not in cookies:
        return False
    if token_viejo is not None and cookies["token_auth_v3"] == token_viejo:
        return False
    if expira_vieja is not None and cookies["token_expiration_auth_milis_v3"] == expira_vieja:
        return False
    return True


def _es_pantalla_2fa(texto):
    t = (texto or "").lower()
    if "código" not in t and "codigo" not in t:
        return False
    return any(pista in t for pista in (
        "6 dígitos", "6 digitos", "código de acceso", "codigo de acceso",
        "enviamos un código", "enviamos un codigo", "ingresá el código", "ingresa el código",
    ))


def _cerrar_proceso(proceso):
    if proceso is None:
        return
    if os.name == "posix":
        try:
            os.killpg(proceso.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError):
            pass
    else:
        try:
            proceso.terminate()
        except Exception:
            pass
    try:
        proceso.wait(timeout=5)
        return
    except Exception:
        pass
    if os.name == "posix":
        try:
            os.killpg(proceso.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
    else:
        try:
            proceso.kill()
        except Exception:
            pass
    try:
        proceso.wait(timeout=5)
    except Exception:
        pass


def _puerto_libre():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def encontrar_navegador(browser_path=None):
    candidato = browser_path or os.environ.get("BUMERAN_BROWSER")
    if candidato:
        if os.path.isfile(candidato):
            return candidato
        raise LoginError(f"No existe el navegador indicado en BUMERAN_BROWSER: {candidato}")
    for nombre in ("brave-browser", "chromium", "chromium-browser", "google-chrome", "google-chrome-stable"):
        ruta = shutil.which(nombre)
        if ruta:
            return ruta
    patrones = [
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux/chrome"),
        os.path.expanduser("~/.cache/ms-playwright/chromium-*/chrome-linux64/chrome"),
        "/ms-playwright/chromium-*/chrome-linux/chrome",
        "/ms-playwright/chromium-*/chrome-linux64/chrome",
    ]
    encontrados = []
    for patron in patrones:
        encontrados.extend(ruta for ruta in glob.glob(patron) if os.path.isfile(ruta))
    if encontrados:
        return sorted(encontrados)[-1]
    raise LoginError(
        "No encontre Brave/Chromium. Instalalo o indica la ruta con BUMERAN_BROWSER."
    )


def _esperar_cdp(puerto, proceso, timeout=25):
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    url = f"http://127.0.0.1:{puerto}/json/version"
    fin = time.time() + timeout
    while time.time() < fin:
        if proceso.poll() is not None:
            raise LoginError(f"El navegador se cerro antes de iniciar (codigo {proceso.returncode}).")
        try:
            with opener.open(url, timeout=1) as r:
                if r.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise LoginError("El navegador no abrio el puerto de depuracion CDP a tiempo.")


def login_con_navegador(email, password, base_url="https://www.bumeran.com.ar", profile_dir=None, browser_path=None, timeout=None):
    """Inicia sesion y devuelve {token_auth, expires_at, session_jwt}."""
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise LoginError("No hay DISPLAY. En un servidor ejecuta el proceso bajo `xvfb-run`.")
    from playwright.sync_api import sync_playwright

    if timeout is None:
        try:
            timeout = float(os.environ.get("BUMERAN_LOGIN_TIMEOUT", "45"))
        except ValueError:
            timeout = 45
    base_url = base_url.rstrip("/")
    navegador = encontrar_navegador(browser_path)
    temporal = profile_dir is None
    if temporal:
        perfil = tempfile.mkdtemp(prefix="openbumeran-perfil-")
    else:
        perfil = str(Path(profile_dir).expanduser())
        Path(perfil).mkdir(parents=True, exist_ok=True)

    puerto = _puerto_libre()
    root = hasattr(os, "geteuid") and os.geteuid() == 0
    args = _argumentos_navegador(navegador, perfil, puerto, root=root)
    popen_kwargs = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if os.name == "posix":
        popen_kwargs["start_new_session"] = True
    proceso = subprocess.Popen(args, **popen_kwargs)
    playwright = None
    try:
        _esperar_cdp(puerto, proceso)
        playwright = sync_playwright().start()
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{puerto}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.new_page()
        try:
            cookies_previas = {c["name"]: c["value"] for c in ctx.cookies(base_url)}
            token_viejo = cookies_previas.get("token_auth_v3")
            expira_vieja = cookies_previas.get("token_expiration_auth_milis_v3")
            page.goto(f"{base_url}/empresas/ingreso", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_selector("#user", timeout=30000)
            page.fill("#user", email)
            page.fill("#password", password)
            page.wait_for_timeout(400)
            page.click('button:has-text("Ingresar")', timeout=15000)

            fin = time.time() + timeout
            cookies = {}
            while time.time() < fin:
                cookies = {c["name"]: c["value"] for c in ctx.cookies(base_url)}
                if _sesion_cookie_nueva(cookies, token_viejo, expira_vieja):
                    break
                try:
                    texto = page.evaluate("document.body.innerText") or ""
                except Exception:
                    texto = ""
                if "No pudimos verificar tu navegador" in texto:
                    raise LoginError("Turnstile rechazo el navegador (no pudo verificar).")
                if "El correo y/o la contraseña no coinciden" in texto:
                    raise LoginError("Bumeran rechazo las credenciales (usuario o contraseña incorrectos).")
                if _es_pantalla_2fa(texto):
                    raise LoginError("La cuenta pide 2FA (codigo por mail); el login automatico no lo soporta.")
                page.wait_for_timeout(500)
            else:
                raise LoginError(
                    "No aparecio la cookie de sesion en el tiempo esperado "
                    "(puede ser un challenge de Turnstile)."
                )

            expira = cookies.get("token_expiration_auth_milis_v3")
            if not expira or not expira.isdigit():
                raise LoginError("Bumeran no entrego el vencimiento del token (token_expiration_auth_milis_v3).")
            try:
                page.wait_for_timeout(300)
                session_jwt = page.evaluate("localStorage.getItem('sessionJwt') || ''")
            except Exception:
                session_jwt = ""
            return {
                "token_auth": cookies["token_auth_v3"],
                "expires_at": int(expira),
                "session_jwt": session_jwt,
            }
        finally:
            try:
                page.close()
            except Exception:
                pass
    finally:
        if playwright is not None:
            try:
                playwright.stop()
            except Exception:
                pass
        _cerrar_proceso(proceso)
        if temporal:
            shutil.rmtree(perfil, ignore_errors=True)
