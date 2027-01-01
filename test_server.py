import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from fastapi import HTTPException

import server
from bumeran import BumeranError, Cliente, TokenError, _actualizar_env
from login_browser import LoginError, _argumentos_navegador, _es_pantalla_2fa, _sesion_cookie_nueva
from server import Sesion, worker_loop


class FakeLogin:
    def __init__(self, resultado=None, error=None):
        self.resultado = resultado
        self.error = error
        self.llamadas = 0

    def __call__(self, email, password, **kwargs):
        self.llamadas += 1
        if self.error is not None:
            raise self.error
        return self.resultado


class TestSesion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.state = Path(self.tmp.name) / "state.json"

    def tearDown(self):
        self.tmp.cleanup()

    def test_usa_token_vigente_sin_loguearse(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "tok", "expires_at": ahora + 3600_000}))
        login = FakeLogin({"token_auth": "nuevo", "expires_at": ahora + 7200_000})
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=login)
        self.assertTrue(sesion.token_valido())
        cliente = sesion.cliente()
        self.assertEqual(cliente.token_expires_at, ahora + 3600_000)
        self.assertEqual(login.llamadas, 0)

    def test_renueva_si_esta_vencido_y_guarda_estado(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "viejo", "expires_at": ahora - 1000}))
        login = FakeLogin({"token_auth": "nuevo", "expires_at": ahora + 7200_000, "session_jwt": "jwt"})
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=login)
        self.assertFalse(sesion.token_valido())
        cliente = sesion.cliente()
        self.assertEqual(login.llamadas, 1)
        self.assertEqual(cliente.token_expires_at, ahora + 7200_000)
        self.assertEqual(sesion.estado["token_auth"], "nuevo")
        guardado = json.loads(self.state.read_text())
        self.assertEqual(guardado["token_auth"], "nuevo")
        self.assertNotIn("refresh_token", guardado)
        self.assertEqual(oct(os.stat(self.state).st_mode & 0o777), "0o600")
        self.assertTrue(sesion.lock_file.exists())

    def test_reintenta_una_vez_si_la_api_rechaza_el_token(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "tok", "expires_at": ahora + 3600_000}))
        login = FakeLogin({"token_auth": "nuevo", "expires_at": ahora + 7200_000})
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=login)
        cliente_que_falla = Mock()
        cliente_que_falla.token_auth = "tok"
        cliente_que_falla.avisos.side_effect = TokenError("vencido")
        cliente_que_anda = Mock()
        cliente_que_anda.avisos.return_value = {"ok": True}
        sesion.cliente = Mock(side_effect=[cliente_que_falla, cliente_que_anda])
        resultado = sesion.ejecutar(lambda c: c.avisos())
        self.assertEqual(resultado, {"ok": True})
        self.assertEqual(login.llamadas, 1)
        self.assertEqual(sesion.estado["token_auth"], "nuevo")

    def test_no_reloguea_si_otro_proceso_ya_renovo_el_mismo_token(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "tok", "expires_at": ahora + 3600_000}))
        login = FakeLogin({"token_auth": "nuevo", "expires_at": ahora + 7200_000})
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=login)
        # Otro proceso/thread graba un token nuevo en el archivo.
        self.state.write_text(json.dumps({"token_auth": "nuevo", "expires_at": ahora + 7200_000}))
        sesion.renovar(forzar=True, token_fallido="tok")
        self.assertEqual(login.llamadas, 0)
        self.assertEqual(sesion.estado["token_auth"], "nuevo")

    def test_cooldown_tras_login_fallido(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "viejo", "expires_at": ahora - 1000}))
        login = FakeLogin(error=LoginError("Turnstile rechazo el navegador"))
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=login,
                        cooldown_base_s=60, cooldown_max_s=3600)
        with self.assertRaises(TokenError) as ctx:
            sesion.cliente()
        self.assertIn("Turnstile", str(ctx.exception))
        self.assertEqual(login.llamadas, 1)
        self.assertGreater(sesion.cooldown_restante(), 0)
        with self.assertRaises(TokenError) as ctx:
            sesion.cliente()
        self.assertIn("pausa", str(ctx.exception))
        self.assertEqual(login.llamadas, 1)
        # Simula que paso el cooldown y ahora el login funciona.
        sesion._cooldown_hasta = 0
        login.error = None
        login.resultado = {"token_auth": "nuevo", "expires_at": ahora + 7200_000}
        sesion.cliente()
        self.assertEqual(login.llamadas, 2)
        self.assertEqual(sesion.cooldown_restante(), 0)

    def test_estado_publico_no_expone_token(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({
            "token_auth": "secreto", "expires_at": ahora + 3600_000, "refresh_token": "no-usar",
        }))
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=FakeLogin({}))
        publico = sesion.estado_publico()
        self.assertTrue(publico["conectado"])
        self.assertNotIn("secreto", json.dumps(publico))
        self.assertNotIn("token_auth", publico)
        self.assertNotIn("refresh_token", sesion.estado)


class FakeSesionWorker:
    margen_ms = 0

    def __init__(self):
        self.renovaciones = 0
        self.estado = {}

    def token_valido(self, margen_ms=0):
        return self.renovaciones > 0

    def renovar(self):
        self.renovaciones += 1
        self.estado = {"expires_at": int(time.time() * 1000) + 3600_000}

    def cooldown_restante(self):
        return 0


class TestWorker(unittest.TestCase):
    def test_renueva_si_no_hay_token_valido(self):
        sesion = FakeSesionWorker()
        stop = threading.Event()
        hilo = threading.Thread(target=worker_loop, args=(sesion, stop, 0.01), daemon=True)
        hilo.start()
        time.sleep(0.05)
        stop.set()
        hilo.join(timeout=1)
        self.assertEqual(sesion.renovaciones, 1)


class FakeResponse:
    def __init__(self, status_code, text="{}", data=None):
        self.status_code = status_code
        self.text = text
        self.content = b"x" if status_code < 400 else b""
        self._data = data or {}

    def json(self):
        return self._data


class FakeHttp:
    def __init__(self, respuesta):
        self.respuesta = respuesta
        self.calls = []

    def request(self, *args, **kwargs):
        self.calls.append((args, kwargs))
        return self.respuesta


class TestClienteStatus(unittest.TestCase):
    def setUp(self):
        self.cliente = Cliente(token_auth="tok", token_expires_at=int(time.time() * 1000) + 3600_000)

    def test_403_no_es_token_vencido(self):
        self.cliente.http = FakeHttp(FakeResponse(403, "Forbidden"))
        with self.assertRaises(BumeranError) as ctx:
            self.cliente._req("GET", "/x")
        self.assertNotIsInstance(ctx.exception, TokenError)

    def test_401_es_token_vencido(self):
        self.cliente.http = FakeHttp(FakeResponse(401, "Unauthorized"))
        with self.assertRaises(TokenError):
            self.cliente._req("GET", "/x")

    def test_500_internal_server_error_es_token_vencido(self):
        self.cliente.http = FakeHttp(FakeResponse(500, '"Internal Server Error"'))
        with self.assertRaises(TokenError):
            self.cliente._req("GET", "/x")


class FakeSesionApi:
    def __init__(self, error=None):
        self.error = error

    def ejecutar(self, fn):
        if self.error is not None:
            raise self.error
        return {"ok": True}


class TestApi(unittest.TestCase):
    def test_health_es_solo_ok(self):
        self.assertEqual(server.health(), {"ok": True})

    def test_api_key_requerida(self):
        with patch.dict(os.environ, {"OPENBUMERAN_API_KEY": "secreta"}, clear=False):
            os.environ.pop("OPENBUMERAN_ALLOW_NO_AUTH", None)
            self.assertIsNone(server.verificar_api_key("secreta"))
            with self.assertRaises(HTTPException) as ctx:
                server.verificar_api_key("mala")
            self.assertEqual(ctx.exception.status_code, 401)
            with self.assertRaises(HTTPException) as ctx:
                server.verificar_api_key(None)
            self.assertEqual(ctx.exception.status_code, 401)

    def test_api_sin_key_falla_salvo_allow_no_auth(self):
        env = dict(os.environ)
        env.pop("OPENBUMERAN_API_KEY", None)
        env.pop("OPENBUMERAN_ALLOW_NO_AUTH", None)
        with patch.dict(os.environ, env, clear=True):
            with self.assertRaises(HTTPException) as ctx:
                server.verificar_api_key("cualquiera")
            self.assertEqual(ctx.exception.status_code, 503)
        with patch.dict(os.environ, {"OPENBUMERAN_ALLOW_NO_AUTH": "1"}, clear=True):
            self.assertIsNone(server.verificar_api_key(None))

    def test_error_no_expone_detalle(self):
        with patch.object(server, "obtener_sesion", return_value=FakeSesionApi(TokenError("ruta /secreta"))):
            with self.assertRaises(HTTPException) as ctx:
                server._llamar(lambda c: None)
        self.assertEqual(ctx.exception.status_code, 503)
        self.assertNotIn("/secreta", ctx.exception.detail)
        self.assertIn("ref:", ctx.exception.detail)


class TestEnv(unittest.TestCase):
    def test_actualizar_env_preserva_otros_y_es_atomico(self):
        with tempfile.TemporaryDirectory() as td:
            env_file = Path(td) / ".env"
            env_file.write_text("BUMERAN_EMAIL=a@b.com\nBUMERAN_PASSWORD=secreta\nOLD=1\n")
            _actualizar_env({"BUMERAN_TOKEN_AUTH": "tok"}, env_file=env_file)
            texto = env_file.read_text()
            self.assertIn("BUMERAN_EMAIL=a@b.com", texto)
            self.assertIn("BUMERAN_PASSWORD=secreta", texto)
            self.assertIn("BUMERAN_TOKEN_AUTH=tok", texto)
            self.assertEqual(oct(env_file.stat().st_mode & 0o777), "0o600")
            self.assertFalse((Path(td) / ".env.tmp").exists())


class TestLoginBrowserHelpers(unittest.TestCase):
    def test_args_incluyen_flags_de_contenedor(self):
        args = _argumentos_navegador("/usr/bin/chromium", "/tmp/p", 9222)
        self.assertIn("--disable-dev-shm-usage", args)
        self.assertIn("--user-data-dir=/tmp/p", args)
        self.assertNotIn("--no-sandbox", args)
        self.assertIn("--no-sandbox", _argumentos_navegador("/usr/bin/chromium", "/tmp/p", 9222, root=True))

    def test_detecta_pantalla_2fa(self):
        self.assertTrue(_es_pantalla_2fa("Te enviamos un código. Ingresá el código de 6 dígitos"))
        self.assertFalse(_es_pantalla_2fa("Ingresá a tu cuenta empresa"))

    def test_ignora_cookie_vieja_al_esperar_login(self):
        vieja = {"token_auth_v3": "viejo", "token_expiration_auth_milis_v3": "100"}
        self.assertFalse(_sesion_cookie_nueva(vieja, "viejo", "100"))
        nueva = {"token_auth_v3": "nuevo", "token_expiration_auth_milis_v3": "200"}
        self.assertTrue(_sesion_cookie_nueva(nueva, "viejo", "100"))
        self.assertTrue(_sesion_cookie_nueva(nueva, None, None))


if __name__ == "__main__":
    unittest.main()
