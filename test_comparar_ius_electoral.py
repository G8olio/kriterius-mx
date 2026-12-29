"""Pruebas offline del importador de Word (formato observado en IUS nuevo)."""
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
import xml.etree.ElementTree as ET
from zipfile import ZipFile

import comparar_ius_electoral as c


def ficha(clave="10/2026", tipo="Jurisprudencia", motivo=None, cuerpo="Texto de prueba"):
    # Contenido sintético, no corresponde al texto de una tesis real.
    return [
        "Parte actora", "vs.", "Autoridad", tipo+" "+clave+
        ("--No Vigente por "+motivo if motivo else ""),
        "RUBRO DE PRUEBA.", cuerpo, "Octava Época",
        "Recurso de prueba. SUP-REC-1/2020 .—Datos sintéticos.",
        "La Sala Superior en sesión pública celebrada el día de ejemplo, aprobó el criterio.",
        "Pendiente de publicación en la Gaceta", 
        "Tribunal Electoral del Poder Judicial de la Federación", "Justicia Electoral Digital",
    ]


def word(path, parrafos):
    root = ET.Element(c.W+"document")
    b = ET.SubElement(root,c.W+"body")
    for texto in parrafos:
        p = ET.SubElement(b,c.W+"p")
        r = ET.SubElement(p,c.W+"r")
        ET.SubElement(r,c.W+"t").text = texto
    with ZipFile(path,"w") as z:
        z.writestr("word/document.xml",ET.tostring(root))


class Comparacion(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ruta = Path(self.tmp.name)/"export.docx"

    def leer(self, parrafos, **kwargs):
        word(self.ruta,parrafos)
        return c.leer_word(self.ruta,**kwargs)

    def test_identidad_tipo_vigencia_explicita(self):
        rs = self.leer(ficha()+ficha("I/2026","Tesis","Reiteración"),vigencia="todas",
                       esperados=2,vigentes_esperados=1,anio=2026)
        self.assertEqual([c.identidad(r) for r in rs],["J:10/2026","T:I/2026"])
        self.assertFalse(rs[1]["vigente"])
        self.assertEqual(rs[1]["motivo_no_vigente"],"Reiteración")
        self.assertNotIn("url_vigencia",rs[1])
        self.assertNotIn("sentencias", rs[0])

    def test_aborta_fechas_conteos_incompletos_y_duplicados(self):
        for partes, kw in [
            (ficha(),dict(vigencia="todas",esperados=1)),
            (ficha(),dict(vigencia="todas",esperados=1,vigentes_esperados=0)),
            (ficha(),dict(vigencia="vigentes",esperados=2)),
            (ficha()[:-1],dict(vigencia="vigentes",esperados=1)),
            (ficha()+ficha(),dict(vigencia="vigentes",esperados=2)),
            (ficha(),dict(vigencia="vigentes",esperados=1,anio=2025)),
            (ficha(),dict(vigencia="no_vigentes",esperados=1)),
        ]:
            with self.subTest(kw=kw):
                with self.assertRaises(c.CapturaInvalida):
                    self.leer(partes,**kw)

    def test_lotes_reconcilian_total_y_rechazan_duplicados_cruzados(self):
        otro = self.ruta.parent/"dos.docx"
        word(self.ruta,ficha("10/2026"))
        word(otro,ficha("9/2026"))
        rs = c.leer_lotes([self.ruta,otro],vigencia="todas",esperados=2,
                          vigentes_esperados=2,anio=2026)
        self.assertEqual(len(rs),2)
        with self.assertRaises(c.CapturaInvalida):
            c.leer_lotes([self.ruta,self.ruta],vigencia="vigentes",esperados=2)

    def test_detecta_nota_y_liga_sin_cambio_de_vigencia(self):
        # Las asociaciones corresponden a las fichas observadas del IUS.
        # Los cuerpos de esta prueba son deliberadamente sintéticos.
        rs = self.leer(ficha("47/2016",motivo="Sentencia")+
            ficha("36/2016",motivo="Sentencia"),vigencia="no_vigentes",esperados=2)
        viejo = [dict(r,nota_vigencia="SUP-JRC-158/2018",url_vigencia=None) for r in rs]
        c.incorporar_observaciones(rs,[
            {"tipo":"J","clave":"47/2016","fuente":c.FUENTE,
             "nota_vigencia":"SUP-REC-1715/2018 y acumulado",
             "url_vigencia":"https://www.te.gob.mx/portal/media/SentenciasN/pdf/Superior/SUP-REC-1715-2018.pdf"},
            {"tipo":"J","clave":"36/2016","fuente":c.FUENTE,
             "nota_vigencia":"SUP-JRC-158/2018"},
        ])
        report = c.comparar(viejo,rs)
        self.assertEqual({(d["identidad"],d["campo"]) for d in report["cambios"]},
                         {("J:47/2016","nota_vigencia"),("J:47/2016","url_vigencia")})
        self.assertFalse(report["corte_completo_validado"])
        self.assertEqual(report["no_observados_por_campo"]["url_vigencia"],1)

    def test_formato_no_oculta_cambios_sustantivos(self):
        r = self.leer(ficha(),vigencia="vigentes",esperados=1)[0]
        a = dict(r,precedentes=["Recurso de prueba. SUP-REC-1/2020.—Datos sintéticos."])
        report = c.comparar([a],[r])
        self.assertEqual(len(report["diferencias_de_formato"]),1)
        self.assertFalse(report["cambios"])
        b = dict(r,precedentes=["Recurso de prueba. SUP-REC-2/2020 .—Datos sintéticos."])
        self.assertEqual(c.comparar([a],[b])["cambios"][0]["campo"],"precedentes")

    def test_filtro_parcial_no_borra_acervo(self):
        r = self.leer(ficha(),vigencia="vigentes",esperados=1)[0]
        viejo = [r,dict(r,clave="9/2026")]
        p = Path(self.tmp.name)/"tepjf.jsonl"
        p.write_text("\n".join(json.dumps(x) for x in viejo)+"\n",encoding="utf-8")
        original = hashlib.sha256(p.read_bytes()).hexdigest()
        salida = p.parent/"informe.json"
        base = [str(self.ruta),"--snapshot",str(p),"--fecha-observada","2026-12-29",
               "--vigencia","vigentes","--esperados","1"]
        self.assertEqual(c.main(base+["--informe",str(salida)]),0)
        self.assertEqual(json.loads(salida.read_text())["no_capturados"],["J:9/2026"])
        self.assertEqual(c.main(base+["--informe",str(p)]),2)
        self.assertEqual(hashlib.sha256(p.read_bytes()).hexdigest(),original)

    def test_observaciones_no_oficiales_o_ajenas_rechazadas(self):
        rs = self.leer(ficha("47/2016",motivo="Sentencia"),vigencia="no_vigentes",esperados=1)
        for obs in [
            {"tipo":"J","clave":"47/2016","fuente":"https://example.com","nota_vigencia":"X"},
            {"tipo":"J","clave":"36/2016","fuente":c.FUENTE,"nota_vigencia":"X"},
            {"tipo":"J","clave":"47/2016","fuente":c.FUENTE,"url_vigencia":"https://te.gob.mx.example.com/X"},
        ]:
            with self.subTest(obs=obs):
                with self.assertRaises(c.CapturaInvalida):
                    c.incorporar_observaciones(rs,[obs])


if __name__ == "__main__":
    unittest.main()
