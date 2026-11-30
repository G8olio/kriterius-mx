"""Regresión de /uso completo, con transporte ASGI y datos sintéticos; sin red.

Ejecutar: python -m unittest -v test_uso_panel
"""

import unittest
from collections import Counter
from contextlib import ExitStack
from datetime import datetime, timezone
from html.parser import HTMLParser
from unittest.mock import patch

from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

import uso


class PanelHTML(HTMLParser):
    """Lee las celdas como texto visible, sin confundir etiquetas con texto."""

    def __init__(self, documento):
        super().__init__(convert_charrefs=True)
        self.tablas = []
        self.etiquetas = Counter()
        self.atributos = []
        self.textos = []
        self.celda = None
        self.feed(documento)
        self.close()

    def handle_starttag(self, tag, attrs):
        self.etiquetas[tag] += 1
        self.atributos.extend(attrs)
        if tag == "table":
            self.tablas.append([])
        elif tag == "tr":
            self.tablas[-1].append([])
        elif tag == "td":
            self.celda = []

    def handle_data(self, data):
        self.textos.append(data)
        if self.celda is not None:
            self.celda.append(data)

    def handle_endtag(self, tag):
        if tag == "td" and self.celda is not None:
            self.tablas[-1][-1].append("".join(self.celda))
            self.celda = None


class FechaFija(datetime):
    @classmethod
    def now(cls, tz=None):
        return cls(2026, 1, 2, 3, 4, 5, tzinfo=timezone.utc)


class PanelUsoTest(unittest.TestCase):
    def setUp(self):
        contexto = ExitStack()
        self.addCleanup(contexto.close)
        contexto.enter_context(patch.dict("os.environ", {uso.CLAVE_ENV: "solo-pruebas"}))
        contexto.enter_context(patch.object(uso, "datetime", FechaFija))
        # Un acceso de red accidental falla en lugar de consultar un servicio real.
        for nombre in ("socket.socket.connect", "socket.getaddrinfo"):
            contexto.enter_context(patch(nombre, side_effect=AssertionError("Red prohibida")))
        self.contadores = uso.Contadores()
        contexto.enter_context(patch.object(uso, "CONTADORES", self.contadores))

        async def mcp_falso(request):
            return JSONResponse({"ok": True})

        async def panel(request):
            return await uso.pagina_uso(request, "version-de-prueba")

        app = Starlette(routes=[
            Route("/mcp", mcp_falso, methods=["POST"]),
            Route("/uso", panel),
            Route("/visita", uso.visita),
        ])
        app.add_middleware(uso.Medicion, contadores=self.contadores)
        self.cliente = contexto.enter_context(TestClient(app))

    def rpc(self, metodo, nombre=None, sesion=None):
        mensaje = {"jsonrpc": "2.0", "id": 1, "method": metodo}
        if nombre is not None:
            mensaje["params"] = {"name": nombre}
        respuesta = self.cliente.post(
            "/mcp", json=mensaje,
            headers={"mcp-session-id": sesion} if sesion else {},
        )
        self.assertEqual(respuesta.status_code, 200)

    def json_panel(self):
        respuesta = self.cliente.get("/uso?clave=solo-pruebas&formato=json")
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.headers["content-type"], "application/json")
        return respuesta

    def panel(self):
        respuesta = self.cliente.get("/uso?clave=solo-pruebas")
        self.assertEqual(respuesta.status_code, 200)
        self.assertIn("text/html", respuesta.headers["content-type"])
        dom = PanelHTML(respuesta.text)
        self.assertEqual(dom.etiquetas["h1"], 1)
        self.assertEqual(dom.etiquetas["h2"], 5)
        self.assertEqual(len(dom.tablas), 5)
        return dom

    def esperado_vacio(self):
        return {
            "servicio": "KriteriusMX",
            "version": "version-de-prueba",
            "desde": "2026-01-02T03:04:05+00:00",
            "ahora": "2026-01-02T03:04:05+00:00",
            "sesiones": {"total": 0, "con_llamadas": 0, "solo_listado": 0,
                         "sin_actividad": 0, "vivas_en_memoria": 0},
            "llamadas_por_herramienta": {}, "metodos": {},
            "sitio": {"total": 0, "por_pagina": {}, "por_dia": {}},
            "embudo": {"visitas_instalacion": 0, "sesiones": 0,
                       "sesiones_con_llamadas": 0, "conversion_a_sesion": None},
        }

    def test_texto_literal_cifras_y_json_del_panel_completo(self):
        nombre = 'Búsqueda & revisión <civil> > "doble" \'simple\''
        entidad_literal = "Texto &amp; literal"
        for sesion in ("activa", "listado", "muda"):
            self.rpc("initialize", sesion=sesion)
        self.rpc("tools/list", sesion="listado")
        for herramienta in (nombre, nombre, nombre, entidad_literal):
            self.rpc("tools/call", herramienta, "activa")
        for pagina in ["instalacion"] * 4 + ["inicio"] * 2 + ["desconocida"]:
            self.assertEqual(self.cliente.get("/visita", params={"p": pagina}).status_code, 200)

        esperado = self.esperado_vacio()
        esperado.update(
            sesiones={"total": 3, "con_llamadas": 1, "solo_listado": 1,
                      "sin_actividad": 1, "vivas_en_memoria": 3},
            llamadas_por_herramienta={nombre: 3, entidad_literal: 1},
            metodos={"tools/call": 4, "initialize": 3, "tools/list": 1},
            sitio={"total": 7, "por_pagina": {"instalacion": 4, "inicio": 2, "otra": 1},
                   "por_dia": {"2026-01-02": 7}},
            embudo={"visitas_instalacion": 4, "sesiones": 3,
                    "sesiones_con_llamadas": 1, "conversion_a_sesion": 0.75},
        )
        antes = self.json_panel()
        self.assertEqual(antes.json(), esperado)
        dom = self.panel()
        self.assertEqual(dom.tablas, [
            [["Con llamadas a herramientas", "1"],
             ["Solo listaron herramientas, nunca llamaron", "1"], ["Sin actividad", "1"]],
            [[nombre, "3"], [entidad_literal, "1"]],
            [["Visitas a la página de instalación", "4"], ["Sesiones del conector", "3"],
             ["Sesiones que usaron algo", "1"], ["Sesiones por visita", "0.75"]],
            [["instalacion", "4"], ["inicio", "2"], ["otra", "1"]],
            [["2026-01-02", "7"]],
        ])
        self.assertIn("Adopción real: 33%", "".join(dom.textos))
        self.assertEqual(dom.etiquetas["civil"], 0)
        self.assertEqual(self.json_panel().content, antes.content)
        self.assertEqual(antes.content, JSONResponse(esperado).body)

    def test_html_recibido_sin_sesion_se_muestra_como_texto(self):
        nombres = ['<script>alert("pr8")</script>', '<img src=x onerror="alert(1)">']
        for nombre in nombres:
            self.rpc("tools/call", nombre)
        esperado = self.esperado_vacio()
        esperado["llamadas_por_herramienta"] = dict.fromkeys(nombres, 1)
        esperado["metodos"] = {"tools/call": 2}
        antes = self.json_panel().content
        self.assertEqual(antes, JSONResponse(esperado).body)
        dom = self.panel()
        self.assertEqual(dom.tablas[1], [[nombre, "1"] for nombre in nombres])
        self.assertEqual(dom.etiquetas["script"], 0)
        self.assertEqual(dom.etiquetas["img"], 0)
        self.assertFalse(any(nombre.startswith("on") for nombre, _ in dom.atributos))
        self.assertEqual(self.json_panel().content, antes)

    def test_panel_vacio_conserva_mensajes_ceros_y_json(self):
        antes = self.json_panel().content
        self.assertEqual(antes, JSONResponse(self.esperado_vacio()).body)
        dom = self.panel()
        for indice in (1, 3, 4):
            self.assertEqual(dom.tablas[indice], [["Todavía ninguna."]])
        self.assertEqual([fila[1] for fila in dom.tablas[0]], ["0", "0", "0"])
        self.assertEqual([fila[1] for fila in dom.tablas[2]], ["0", "0", "0", "—"])
        self.assertIn("Adopción real: 0%", "".join(dom.textos))
        self.assertEqual(self.json_panel().content, antes)

    def test_conversion_cero_no_se_confunde_con_ausencia(self):
        self.cliente.get("/visita?p=instalacion")
        self.assertEqual(self.panel().tablas[2][-1], ["Sesiones por visita", "0.0"])
        self.assertEqual(self.json_panel().json()["embudo"]["conversion_a_sesion"], 0.0)


if __name__ == "__main__":
    unittest.main()
