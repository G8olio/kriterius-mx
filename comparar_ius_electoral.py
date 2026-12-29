"""Comparación sin red de exportaciones Word del IUS Electoral actual.

El portal https://sicje.te.gob.mx/IUSE/ ofrece exportaciones de fichas
seleccionadas. No hay API pública nueva comprobada. Esta fase no escribe el
snapshot ni su fecha de corte. Las ausencias de una exportación parcial son
cobertura pendiente, no bajas. No se hacen solicitudes automatizadas al portal.
"""
from __future__ import annotations

import argparse
from collections import Counter
from datetime import date
import hashlib
import json
from pathlib import Path
import re
import sys
import unicodedata
from urllib.parse import urlparse
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile

FUENTE = "https://sicje.te.gob.mx/IUSE/"
W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
ENCABEZADO = re.compile(
    r"^(Jurisprudencia|Tesis)\s+([0-9IVXLCDM]+/\d{2,4})(?:\s*--\s*No Vigente por\s+(.+))?$",
    re.I,
)
EPOCAS = {v: i for i, v in enumerate(
    ("primera", "segunda", "tercera", "cuarta", "quinta", "sexta", "séptima", "octava"), 1)}
EPOCA = re.compile(r"^(" + "|".join(EPOCAS) + r") Época$", re.I)
APROBACION = re.compile(r"^La Sala (.+?) en sesión .*?\baprobó\b", re.I)
PUBLICACION = re.compile(r"^(?:Pendiente de publicación en la Gaceta|Gaceta de Jurisprudencia y Tesis|Gaceta Jurisprudencia y Tesis)", re.I)
EXPEDIENTE = re.compile(r"\b[A-Z]{2,5}-[A-Z]{2,8}-\d+/\d{4}\b")
CAMPOS = ("clave_cruda", "clave_anterior", "id_tesis", "sala", "anio", "epoca",
          "rubro", "texto", "vigente", "motivo_no_vigente", "nota_vigencia",
          "url_vigencia", "localizacion", "url_relacionada", "precedentes", "sentencias",
          "aprobacion", "publicacion", "notas", "articulos", "temas", "detalle_ok")
MAX_XML = 64 * 1024 * 1024


class CapturaInvalida(ValueError):
    """No aceptar una exportación incompleta o ambigua como fuente."""


def texto_normalizado(s):
    return re.sub(r"\s+", " ", unicodedata.normalize("NFC", s)).strip()


def clave_normalizada(s):
    num, anio = s.upper().split("/")
    if len(anio) == 2:
        anio = ("19" if int(anio) >= 90 else "20") + anio
    if len(anio) != 4:
        raise CapturaInvalida(f"Año inválido: {s}")
    return f"{num}/{anio}"


def identidad(registro):
    return f"{registro['tipo']}:{registro['clave']}"


def indice(registros):
    resultado = {}
    for r in registros:
        k = identidad(r)
        if k in resultado:
            raise CapturaInvalida(f"Identidad duplicada: {k}")
        resultado[k] = r
    return resultado


def _parrafos(path):
    with ZipFile(path) as z:
        info = z.getinfo("word/document.xml")
        if info.file_size > MAX_XML:
            raise CapturaInvalida("Documento demasiado grande")
        xml = z.read(info)
    if b"<!DOCTYPE" in xml or b"<!ENTITY" in xml:
        raise CapturaInvalida("XML con declaración no admitida")
    root = ET.fromstring(xml)
    salida = []
    for p in root.iter(W + "p"):
        trozos = []
        for n in p.iter():
            if n.tag == W + "t":
                trozos.append(n.text or "")
            elif n.tag in (W + "br", W + "tab"):
                trozos.append(" ")
        t = texto_normalizado("".join(trozos))
        if t:
            salida.append(t)
    return salida


def _ficha(partes, vigencia):
    cabeceras = [(i, ENCABEZADO.fullmatch(p)) for i, p in enumerate(partes)]
    cabeceras = [(i, m) for i, m in cabeceras if m]
    if len(cabeceras) != 1:
        raise CapturaInvalida("Se esperaba exactamente una clave por ficha")
    i, m = cabeceras[0]
    tipo = "J" if m[1].lower() == "jurisprudencia" else "T"
    clave = clave_normalizada(m[2])
    motivo = m[3]
    if (tipo == "J") != clave.split("/")[0].isdigit():
        raise CapturaInvalida(f"Tipo/clave incoherentes: {clave}")
    if vigencia == "vigentes" and motivo or vigencia == "no_vigentes" and not motivo:
        raise CapturaInvalida(f"Estado incompatible con el filtro: {clave}")
    # Para 'todas', la ausencia de sufijo sólo se acepta si los conteos
    # observados de vigentes/no vigentes coinciden con el corpus exportado.
    epocas = [(j, EPOCA.fullmatch(p)) for j, p in enumerate(partes) if j > i + 1]
    epocas = [(j, m) for j, m in epocas if m]
    if len(epocas) != 1:
        raise CapturaInvalida(f"Época no reconocida o ambigua: {clave}")
    e, epoca = epocas[0]
    if e <= i + 2:
        raise CapturaInvalida(f"Falta rubro/texto: {clave}")
    despues = partes[e+1:]
    aprobaciones = [(j, APROBACION.match(p)) for j, p in enumerate(despues)]
    aprobaciones = [(j,m) for j,m in aprobaciones if m]
    if len(aprobaciones) != 1:
        raise CapturaInvalida(f"Aprobación no reconocida o ambigua: {clave}")
    a, aprobacion = aprobaciones[0]
    if len(despues[a+1:]) != 1 or not PUBLICACION.match(despues[a+1]):
        raise CapturaInvalida(f"Publicación no reconocida o ambigua: {clave}")
    pre = despues[:a]
    notas = [j for j,p in enumerate(pre) if p.startswith("Notas:")]
    if len(notas) > 1:
        raise CapturaInvalida(f"Notas ambiguas: {clave}")
    limite = notas[0] if notas else len(pre)
    precedentes = pre[:limite]
    if not precedentes or any(not EXPEDIENTE.search(p) for p in precedentes):
        raise CapturaInvalida(f"Precedentes no reconocidos: {clave}")
    r = {
        "tipo": tipo, "clave": clave, "clave_cruda": m[2] + (
            "--No Vigente por " + motivo if motivo else ""),
        "anio": int(clave.split("/")[1]), "epoca": f"{EPOCAS[epoca[1].lower()]}a Época",
        "rubro": partes[i+1], "texto": "\n\n".join(partes[i+2:e]),
        "vigente": not bool(motivo), "motivo_no_vigente": motivo,
        "sala": ("Sala " + aprobacion[1]).upper(),
        "precedentes": precedentes, "aprobacion": despues[a],
        "publicacion": despues[a+1]
    }
    if notas:
        r["notas"] = "\n\n".join(pre[limite:])
    # Las ligas, notas de vigencia, artículos y temas NO aparecen en este
    # formato. No se fabrican ni se infiere que son vacíos.
    return r


def leer_word(path, *, vigencia, esperados, vigentes_esperados=None, anio=None):
    return leer_lotes([path], vigencia=vigencia, esperados=esperados,
                      vigentes_esperados=vigentes_esperados, anio=anio)


def leer_lotes(paths, *, vigencia, esperados, vigentes_esperados=None, anio=None):
    if vigencia not in ("todas", "vigentes", "no_vigentes"):
        raise CapturaInvalida("Filtro de vigencia inválido")
    if vigencia == "todas" and vigentes_esperados is None:
        raise CapturaInvalida("Se requiere conteo independiente de vigentes del mismo conjunto")
    fichas = []
    for path in paths:
        bloque = []
        inicio = len(fichas)
        for p in _parrafos(path):
            if p == "Justicia Electoral Digital":
                if not bloque or bloque[-1] != "Tribunal Electoral del Poder Judicial de la Federación":
                    raise CapturaInvalida("Fin de ficha inesperado")
                fichas.append(_ficha(bloque[:-1], vigencia))
                bloque = []
            else:
                bloque.append(p)
        if bloque or len(fichas) == inicio:
            raise CapturaInvalida("Documento vacío o incompleto: falta el fin de ficha")
    if len(fichas) != esperados or not fichas:
        raise CapturaInvalida(f"Se esperaban {esperados} fichas, se leyeron {len(fichas)}")
    indice(fichas)
    if vigentes_esperados is not None and sum(r["vigente"] for r in fichas) != vigentes_esperados:
        raise CapturaInvalida("Conteo de vigentes no concuerda con el portal")
    if anio is not None and any(r["anio"] != anio for r in fichas):
        raise CapturaInvalida("La exportación contiene fichas de otro año")
    return fichas


def _liga_oficial(url):
    if not isinstance(url,str):
        return False
    u = urlparse(url)
    return u.scheme in ("http", "https") and (
        u.hostname == "te.gob.mx" or bool(u.hostname and u.hostname.endswith(".te.gob.mx"))
    ) and not u.username and not u.password


def incorporar_observaciones(registros, observaciones):
    """Completa sólo campos observados en la ficha oficial, nunca por inferencia."""
    por_clave = indice(registros)
    for obs in indice(observaciones).values():
        k = identidad(obs)
        if k not in por_clave:
            raise CapturaInvalida(f"Observación ajena al documento: {k}")
        r = por_clave[k]
        if not _liga_oficial(obs.get("fuente")):
            raise CapturaInvalida(f"Falta fuente oficial de observación: {k}")
        for campo in ("nota_vigencia","url_vigencia"):
            if campo in obs:
                if r["vigente"]:
                    raise CapturaInvalida(f"Vigente con nota de baja: {k}")
                valor = obs[campo]
                if campo == "url_vigencia" and valor is not None and not _liga_oficial(valor):
                    raise CapturaInvalida(f"Enlace no oficial: {k}")
                if campo == "nota_vigencia" and (not isinstance(valor,str) or not valor.strip()):
                    raise CapturaInvalida(f"Nota vacía: {k}")
                r[campo] = valor
    return registros


def canon(valor):
    if isinstance(valor,str):
        return texto_normalizado(valor)
    if isinstance(valor,list):
        return [canon(v) for v in valor]
    if isinstance(valor,dict):
        return {k:canon(v) for k,v in valor.items()}
    return valor


def _solo_formato(campo, anterior, observado):
    # No se elimina puntuación, acentos ni palabras. Los documentos Word
    # insertan espacios antes de signos en los identificadores de precedentes.
    if campo != "precedentes" or not isinstance(anterior, list) or not isinstance(observado, list):
        return False
    def n(lista):
        return [re.sub(r"\s+([.,;:])", r"\1", texto_normalizado(p)) for p in lista]
    return n(anterior) == n(observado)


def comparar(anteriores, capturados):
    antes, ahora = indice(anteriores), indice(capturados)
    cambios, formato, no_observados, coincidencias = [], [], Counter(), Counter()
    for k in sorted(antes.keys() & ahora.keys()):
        r, n = antes[k], ahora[k]
        for campo in CAMPOS:
            if campo not in n:
                no_observados[campo] += 1
            elif canon(r.get(campo)) != canon(n[campo]):
                diferencia = {"identidad": k, "campo": campo,
                              "anterior": r.get(campo), "observado": n[campo]}
                if _solo_formato(campo,r.get(campo),n[campo]):
                    formato.append(diferencia)
                else:
                    cambios.append(diferencia)
            else:
                coincidencias[campo] += 1
    return {
        "capturados": len(ahora), "comparados": len(antes.keys() & ahora.keys()),
        "nuevos": sorted(ahora.keys() - antes.keys()),
        "no_capturados": sorted(antes.keys() - ahora.keys()),
        "cambios": cambios, "diferencias_de_formato": formato, "coincidencias_por_campo": dict(coincidencias),
        "no_observados_por_campo": dict(no_observados),
        "acervo_modificado": False, "corte_completo_validado": False,
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("documentos", nargs="+", type=Path)
    p.add_argument("--snapshot", type=Path, default=Path("kriterius_datos/tepjf.jsonl"))
    p.add_argument("--informe", type=Path, required=True)
    p.add_argument("--fecha-observada", type=date.fromisoformat, required=True)
    p.add_argument("--vigencia", choices=("todas","vigentes","no_vigentes"), required=True)
    p.add_argument("--esperados", type=int, required=True, help="Número de fichas seleccionadas")
    p.add_argument("--vigentes-esperados", type=int, help="Conteo independiente de vigentes de la selección")
    p.add_argument("--anio", type=int)
    p.add_argument("--observaciones", type=Path, help="JSON de notas/ligas verificadas en fichas oficiales")
    a = p.parse_args(argv)
    try:
        # Escritura sólo de un informe nuevo; ni el snapshot ni metadata pueden
        # convertirse accidentalmente en destino incluso mediante un alias.
        if a.informe.exists() or a.informe.resolve() == a.snapshot.resolve() or a.informe.name in ("tepjf.jsonl","tepjf.meta.json"):
            raise CapturaInvalida("El informe debe ser un archivo nuevo ajeno al acervo")
        capturados = leer_lotes(a.documentos, vigencia=a.vigencia, esperados=a.esperados,
                               vigentes_esperados=a.vigentes_esperados, anio=a.anio)
        if a.observaciones:
            incorporar_observaciones(capturados,json.loads(a.observaciones.read_text(encoding="utf-8")))
        anteriores = [json.loads(l) for l in a.snapshot.read_text(encoding="utf-8").splitlines() if l.strip()]
        if not anteriores:
            raise CapturaInvalida("Acervo de comparación vacío")
        informe = comparar(anteriores,capturados)
        informe.update({"fuente": FUENTE, "fecha_observada": a.fecha_observada.isoformat(),
                        "filtro": {"anio":a.anio,"vigencia":a.vigencia},
                        "documentos":[{"nombre":d.name,"sha256":hashlib.sha256(d.read_bytes()).hexdigest()} for d in a.documentos],
                        "sha256_snapshot":hashlib.sha256(a.snapshot.read_bytes()).hexdigest(),
                        "sha256_observaciones":hashlib.sha256(a.observaciones.read_bytes()).hexdigest() if a.observaciones else None})
        with a.informe.open("x",encoding="utf-8") as f:
            json.dump(informe,f,ensure_ascii=False,indent=2,sort_keys=True);f.write("\n")
        print(f"{informe['capturados']} fichas; {len(informe['cambios'])} diferencias de campo; "
              "acervo y fecha intactos.")
        return 0
    except (ValueError,OSError,KeyError,ET.ParseError,BadZipFile) as exc:
        print(f"Captura no aceptada: {exc}",file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
