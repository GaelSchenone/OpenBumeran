import json
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import Mock

from bumeran import TokenError
from server import Sesion, worker_loop


class FakeLogin:
    def __init__(self, resultado):
        self.resultado = resultado
        self.llamadas = 0

    def __call__(self, email, password, **kwargs):
        self.llamadas += 1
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
        self.assertEqual(oct(os.stat(self.state).st_mode & 0o777), "0o600")

    def test_reintenta_una_vez_si_la_api_rechaza_el_token(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "tok", "expires_at": ahora + 3600_000}))
        login = FakeLogin({"token_auth": "nuevo", "expires_at": ahora + 7200_000})
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=login)
        cliente_que_falla = Mock()
        cliente_que_falla.avisos.side_effect = TokenError("vencido")
        cliente_que_anda = Mock()
        cliente_que_anda.avisos.return_value = {"ok": True}
        sesion.cliente = Mock(side_effect=[cliente_que_falla, cliente_que_anda])
        resultado = sesion.ejecutar(lambda c: c.avisos())
        self.assertEqual(resultado, {"ok": True})
        self.assertEqual(login.llamadas, 1)
        self.assertEqual(sesion.estado["token_auth"], "nuevo")

    def test_estado_publico_no_expone_token(self):
        ahora = int(time.time() * 1000)
        self.state.write_text(json.dumps({"token_auth": "secreto", "expires_at": ahora + 3600_000}))
        sesion = Sesion(state_file=self.state, profile_dir=self.tmp.name, login_fn=FakeLogin({}))
        publico = sesion.estado_publico()
        self.assertTrue(publico["conectado"])
        self.assertNotIn("secreto", json.dumps(publico))
        self.assertNotIn("token_auth", publico)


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


if __name__ == "__main__":
    unittest.main()
