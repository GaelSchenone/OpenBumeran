import unittest

from bumeran import Cliente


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


if __name__ == "__main__":
    unittest.main()
