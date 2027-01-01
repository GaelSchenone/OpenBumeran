"""Login automatico al portal de empresas de Bumeran con un Chromium real.

Lanza Brave/Chromium de forma normal (sin los flags de automatizacion de
Playwright), se conecta por CDP y completa el formulario de ingreso. Asi
Cloudflare Turnstile corre en un navegador real. Necesita un display: en
escritorio usa el DISPLAY del sistema; en servidores se ejecuta bajo `xvfb-run`.
"""

import glob
import os
import shutil
import socket
import subprocess
import tempfile
import time
import urllib.request
from pathlib import Path


class LoginError(Exception):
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


def login_con_navegador(email, password, base_url="https://www.bumeran.com.ar", profile_dir=None, browser_path=None, timeout=90):
    """Inicia sesion y devuelve {token_auth, expires_at, session_jwt, refresh_token}."""
    if not os.environ.get("DISPLAY") and not os.environ.get("WAYLAND_DISPLAY"):
        raise LoginError("No hay DISPLAY. En un servidor ejecuta el proceso bajo `xvfb-run`.")
    from playwright.sync_api import sync_playwright

    base_url = base_url.rstrip("/")
    navegador = encontrar_navegador(browser_path)
    temporal = profile_dir is None
    if temporal:
        perfil = tempfile.mkdtemp(prefix="openbumeran-perfil-")
    else:
        perfil = str(Path(profile_dir).expanduser())
        Path(perfil).mkdir(parents=True, exist_ok=True)

    puerto = _puerto_libre()
    args = [
        navegador,
        f"--user-data-dir={perfil}",
        f"--remote-debugging-port={puerto}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate",
        "--window-size=1366,900",
        "about:blank",
    ]
    if hasattr(os, "geteuid") and os.geteuid() == 0:
        # Chromium no arranca como root sin este flag (tipico en contenedores).
        args.insert(1, "--no-sandbox")

    proceso = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    playwright = None
    try:
        _esperar_cdp(puerto, proceso)
        playwright = sync_playwright().start()
        browser = playwright.chromium.connect_over_cdp(f"http://127.0.0.1:{puerto}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.new_page()
        try:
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
                if "token_auth_v3" in cookies and "token_expiration_auth_milis_v3" in cookies:
                    break
                try:
                    texto = page.evaluate("document.body.innerText") or ""
                except Exception:
                    texto = ""
                if "No pudimos verificar tu navegador" in texto:
                    raise LoginError("Turnstile rechazo el navegador (no pudo verificar).")
                if "El correo y/o la contraseña no coinciden" in texto:
                    raise LoginError("Bumeran rechazo las credenciales (usuario o contraseña incorrectos).")
                page.wait_for_timeout(500)
            else:
                raise LoginError(
                    "No aparecio la cookie de sesion en el tiempo esperado "
                    "(puede ser un challenge de Turnstile o un pedido de 2FA)."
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
                "refresh_token": cookies.get("refresh_token_auth_v3") or "",
                "obtenido_en": int(time.time() * 1000),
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
        proceso.terminate()
        try:
            proceso.wait(timeout=5)
        except Exception:
            proceso.kill()
        if temporal:
            shutil.rmtree(perfil, ignore_errors=True)
