import unittest

from bumeran import Cliente, token_vencido


class FakeCliente(Cliente):
    """No llama a la red: simula paginas de la API."""

    def __init__(self, paginas):
        self.paginas = paginas
        self.llamadas = []

    def _req(self, metodo, path, **kwargs):
        self.llamadas.append((metodo, path, kwargs))
        return self.paginas[len(self.llamadas) - 1]


class TestPaginacion(unittest.TestCase):
    def test_junta_todas_las_paginas_hasta_el_total(self):
        cliente = FakeCliente([
            {"documentos": [{"id": 1}, {"id": 2}], "total": 5},
            {"documentos": [{"id": 3}, {"id": 4}], "total": 5},
            {"documentos": [{"id": 5}], "total": 5},
        ])
        docs = cliente.postulantes("123")
        self.assertEqual([d["id"] for d in docs], [1, 2, 3, 4, 5])
        self.assertEqual([c[2]["json"]["page"] for c in cliente.llamadas], [0, 1, 2])

    def test_corta_si_la_pagina_viene_vacia(self):
        cliente = FakeCliente([{"documentos": [], "total": 5}])
        docs = cliente.postulantes("123")
        self.assertEqual(docs, [])
        self.assertEqual(len(cliente.llamadas), 1)

    def test_toma_total_de_paginacion_si_no_esta_en_la_raiz(self):
        cliente = FakeCliente([
            {"documentos": [{"id": 1}], "paginacion": {"itemsTotales": 2}},
            {"documentos": [{"id": 2}], "paginacion": {"itemsTotales": 2}},
        ])
        docs = cliente.postulantes("123")
        self.assertEqual([d["id"] for d in docs], [1, 2])


class FakeClienteCompleto(Cliente):
    def __init__(self, docs, total):
        self.docs = docs
        self.total = total
        self.detalles = []
        self.cvs = []
        self.pagina_args = None

    def _pagina_postulaciones(self, aviso_id, page, page_size, sort, tipo):
        self.pagina_args = (aviso_id, page, page_size, sort, tipo)
        return {"documentos": self.docs, "total": self.total}

    def aviso(self, aviso_id):
        return {"tipoDeAviso": "Gratis"}

    def postulacion(self, id_postulacion, id_cv=None, tipo_aviso=None):
        self.detalles.append((id_postulacion, id_cv, tipo_aviso))
        return {"id": id_postulacion}

    def cv(self, aviso_id, id_postulacion, id_cv, screening=False, tipo_aviso=None):
        self.cvs.append((id_postulacion, id_cv, tipo_aviso))
        return {"cv": id_cv}


class TestCompletosPaginado(unittest.TestCase):
    def test_solo_enriquece_la_pagina_pedida(self):
        docs = [
            {"postulacion": {"id": 10}, "curriculum": {"id": 100}},
            {"postulacion": {"id": 11}, "curriculum": {"id": 101}},
        ]
        cliente = FakeClienteCompleto(docs, total=7)
        data = cliente.postulantes_completos_pagina("123", page=1, page_size=2)
        self.assertEqual(data["total"], 7)
        self.assertEqual(data["pagina"], 1)
        self.assertEqual(data["itemsPorPagina"], 2)
        self.assertEqual(len(data["documentos"]), 2)
        self.assertEqual(cliente.pagina_args, ("123", 1, 2, "RELEVANTES", "POSTULACION"))
        self.assertEqual(len(cliente.detalles), 2)
        self.assertEqual(len(cliente.cvs), 2)
        self.assertEqual(cliente.detalles[0], (10, 100, "Gratis"))
        self.assertEqual(cliente.cvs[0], (10, 100, "Gratis"))


class TestExpiracion(unittest.TestCase):
    def test_sin_expiracion_no_vence(self):
        self.assertFalse(token_vencido(None, ahora_ms=1000))

    def test_antes_del_vencimiento_sigue_vigente(self):
        self.assertFalse(token_vencido(2000, ahora_ms=1999))

    def test_en_el_vencimiento_o_despues_vence(self):
        self.assertTrue(token_vencido(2000, ahora_ms=2000))
        self.assertTrue(token_vencido(2000, ahora_ms=2001))


if __name__ == "__main__":
    unittest.main()
