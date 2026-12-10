"""
KriteriusMX — versión remota (HTTP) del conector de fuentes jurídicas mexicanas
e interamericanas. Paridad de tools con la versión local en Node (kriterius-mx.mcpb).

Fuentes:
  SJF / SCJN   sjf2.scjn.gob.mx        API JSON (ingeniería inversa)
  TFJA         tfja.gob.mx/cesmdfa     scraping con sesión CSRF
  TEPJF        IUS Electoral           snapshot local (kriterius_datos/tepjf.jsonl), sin red
  DOF          dof.gob.mx + sidof      scraping, con espejo de SEGOB como respaldo
  Corte IDH    bjdh.org.mx             scraping del Buscador Jurídico de DH
  Repositorio  bicentenario.scjn.gob.mx API oficial de datos abiertos de la SCJN: segunda
                                       puerta del Semanario y sentencias del SIJ

API del SJF (no documentado oficialmente):
  POST /services/sjftesismicroservice/api/public/tesis?page=N&size=M
  GET  /services/sjftesismicroservice/api/public/tesis/{registro}
  POST /services/sjfejecutoriamicroservice/api/public/ejecutorias?page=N&size=M
  GET  /services/sjfejecutoriamicroservice/api/public/ejecutorias/{registro}
"""

import html
import re
import weakref as _weakref
from urllib.parse import urlencode as _urlencode

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

# La quinta fuente mexicana: el IUS Electoral del TEPJF. Es un módulo propio y sin
# red —lee el snapshot de kriterius_datos/tepjf.jsonl—, así que importarlo aquí no puede
# tumbar el arranque aunque el archivo falte: `tepjf.cargar()` no lanza.
import repositorio_scjn
import sjf_local
import sjf_semanal
import tepjf
import ejecutorias_local

# Única fuente del número de versión. server_http.py la importa de aquí para que
# /salud y estado_conector no puedan volver a discrepar.
VERSION = "2.17.1"
POLITICA_TEXTOS_COMPLETOS = "acervo_propio_primero"

BASE = "https://sjf2.scjn.gob.mx/services/sjftesismicroservice/api/public"
BASE_EJEC = "https://sjf2.scjn.gob.mx/services/sjfejecutoriamicroservice/api/public"
HOST = "https://sjf2.scjn.gob.mx"

# IDs internos del clasificador idEpoca (verificados contra el API)
EPOCAS = {
    "5a": "1", "6a": "2", "7a": "3", "8a": "4",
    "9a": "5", "10a": "100", "11a": "200", "12a": "210",
}

HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/plain, */*",
    "Accept-Language": "es-MX,es;q=0.9",
    "Origin": HOST,
    "Referer": f"{HOST}/busqueda-principal-tesis",
    # El API de búsqueda exige el formato del cliente web (403 JSON «Formato
    # inválido» con un UA de aplicación simple). Conservar compatibilidad e
    # identificar explícitamente Kriterius; esto no resuelve los retos del WAF.
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/126.0.0.0 Safari/537.36 "
                   f"KriteriusMX/{VERSION} (+https://kriterius.mx)"),
}

# ---- Cuidado de las fuentes: caché, freno de concurrencia y reintentos ----
#
# El servidor es uno solo y atiende a todos los usuarios, así que sin estos topes
# cada consulta viaja directo a los portales de gobierno desde la misma IP. Tres
# mecanismos evitan que eso se convierta en un bloqueo:
#
#   Caché       lo que ya se preguntó no se vuelve a pedir. El material jurídico
#               casi no cambia, así que los tiempos de vida son generosos.
#   Semáforo    tope de peticiones simultáneas por fuente, para no abrir veinte
#               conexiones de golpe contra el mismo sitio.
#   Reintento   ante un fallo pasajero espera 1s, 2s y 4s antes de rendirse.
#
# No hay límite por usuario porque Claude se conecta desde la infraestructura de
# Anthropic: todas las peticiones llegan con el mismo origen y no hay forma de
# distinguir a quién preguntó. El tope global cumple el objetivo real, que es
# cuidar a los portales.

import asyncio as _asyncio
import hashlib as _hashlib
import json as _json
import time as _time
from collections import OrderedDict as _OrderedDict, deque as _deque

CACHE_MAX_ENTRADAS = 400
CACHE_MAX_BYTES = 32 * 1024 * 1024  # tamaño JSON de los valores, no RSS del proceso
LIMITE_PETICIONES_MINUTO = 60
ESPERA_MAX_CUPO_S = 3.0

# Tiempos de vida en segundos, según qué tanto cambia cada cosa
TTL = {
    "sjf_detalle": 30 * 24 * 3600,   # una tesis publicada ya no cambia
    "sjf_busqueda": 6 * 3600,
    "tfja": 24 * 3600,
    "bjdh": 7 * 24 * 3600,           # sentencias de la Corte IDH, prácticamente fijas
    "dof_hoy": 3600,                 # la edición del día todavía puede crecer
    "dof_pasado": 30 * 24 * 3600,    # un DOF de ayer ya quedó cerrado
    "dof_indicadores": 12 * 3600,
}

CONCURRENCIA = {"sjf": 1, "repo": 1, "tfja": 3, "dof": 6, "bjdh": 3}
# Conservadores hasta que la SCJN indique su cuota. No son una cuota autorizada.
PAUSA_WAF_S = 300
INTERVALO_SCJN_S = 1.0
ESPERA_MAX_REINTENTO_S = 5.0


class _Cache:
    """Caché en memoria con vencimiento y tope de entradas. Descarta lo más viejo
    cuando se llena, que en 512 MB de RAM es lo que evita un disgusto."""

    def __init__(self, max_entradas: int = CACHE_MAX_ENTRADAS,
                 max_bytes: int = CACHE_MAX_BYTES):
        self._datos: _OrderedDict = _OrderedDict()
        self._max = max_entradas
        self._max_bytes = max_bytes
        self._pesos: dict = {}
        self.acierto = 0
        self.fallo = 0

    def obtener(self, clave: str):
        item = self._datos.get(clave)
        if item is None:
            self.fallo += 1
            return None
        valor, vence = item
        if _time.time() > vence:
            del self._datos[clave]
            self._pesos.pop(clave, None)
            self.fallo += 1
            return None
        self._datos.move_to_end(clave)
        self.acierto += 1
        return valor

    def guardar(self, clave: str, valor, ttl: float) -> None:
        if valor is None:
            return
        # Los textos completos varían mucho de tamaño: 400 sentencias no caben
        # necesariamente en 512 MB. No retener valores que excedan el presupuesto.
        try:
            peso = len(_json.dumps(valor, ensure_ascii=False).encode("utf-8"))
        except (TypeError, ValueError):
            return  # un valor no serializable no debe convertir una lectura en fallo
        if peso > self._max_bytes:
            self._datos.pop(clave, None)
            self._pesos.pop(clave, None)
            return
        ahora = _time.time()
        for anterior, (_, vence) in list(self._datos.items()):
            if vence <= ahora:
                del self._datos[anterior]
        self._pesos = {c: p for c, p in self._pesos.items() if c in self._datos}
        self._datos[clave] = (valor, _time.time() + ttl)
        self._pesos[clave] = peso
        self._datos.move_to_end(clave)
        usados = sum(self._pesos.values())
        while len(self._datos) > self._max or usados > self._max_bytes:
            anterior, _ = self._datos.popitem(last=False)
            usados -= self._pesos.pop(anterior, 0)

    def resumen(self) -> str:
        total = self.acierto + self.fallo
        pct = (self.acierto / total * 100) if total else 0
        usados = sum(self._pesos.get(c, 0) for c in self._datos)
        return (f"{len(self._datos)}/{self._max} entradas · "
                f"{usados / 1048576:.1f}/{self._max_bytes / 1048576:.0f} MiB de datos JSON · "
                f"{self.acierto} aciertos de {total} ({pct:.0f}%)")


_CACHE = _Cache()
_SEMAFOROS: dict = {}
_PETICIONES = _deque()
_PAUSAS: dict = {}
_ULTIMA_SCJN: dict = {}
_EN_CURSO: dict = {}


def _retry_after(valor: str | None) -> float | None:
    """Retry-After admite segundos enteros o una fecha HTTP (RFC 9110)."""
    from email.utils import parsedate_to_datetime
    if not valor:
        return None
    try:
        if re.fullmatch(r"[0-9]+", valor.strip()):
            return float(valor.strip())
        return max(0.0, parsedate_to_datetime(valor).timestamp() - _time.time())
    except (ValueError, TypeError, OverflowError):
        return None


def _comprobar_pausa(clave: str | None):
    if clave and clave in _PAUSAS:
        vence, status, motivo = _PAUSAS[clave]
        restante = vence - _time.monotonic()
        if restante > 0:
            raise _PausaFuente(status, restante, motivo)
        del _PAUSAS[clave]


def _poner_pausa(clave: str, segundos: float, status: int, motivo: str):
    vence = _time.monotonic() + segundos
    if vence > _PAUSAS.get(clave, (0,))[0]:
        _PAUSAS[clave] = (vence, status, motivo)


def _semaforo(fuente: str):
    """Los semáforos se crean cuando ya hay bucle de eventos corriendo."""
    if fuente not in _SEMAFOROS:
        _SEMAFOROS[fuente] = _asyncio.Semaphore(CONCURRENCIA.get(fuente, 4))
    return _SEMAFOROS[fuente]


def _clave(*partes) -> str:
    crudo = "|".join(_json.dumps(p, sort_keys=True, default=str) for p in partes)
    return _hashlib.sha256(crudo.encode()).hexdigest()[:32]


async def _esperar_cupo() -> None:
    """Tope global de peticiones salientes por minuto, con espera breve."""
    limite = _time.monotonic() + ESPERA_MAX_CUPO_S
    while True:
        ahora = _time.monotonic()
        while _PETICIONES and ahora - _PETICIONES[0] > 60:
            _PETICIONES.popleft()
        if len(_PETICIONES) < LIMITE_PETICIONES_MINUTO:
            _PETICIONES.append(ahora)
            return
        if _time.monotonic() >= limite:
            raise _CupoAgotado(
                f"el conector alcanzó su tope de {LIMITE_PETICIONES_MINUTO} consultas por minuto "
                f"a las fuentes oficiales. Espera unos segundos y vuelve a intentar."
            )
        await _asyncio.sleep(0.25)


def _es_pasajero(e: Exception) -> bool:
    # Primero por tipo y código, no por texto: el mensaje de un _RespuestaHTTP puede
    # contener "Imperva" o "temporal" (ver _BloqueoWAF) sin que eso vuelva pasajero un
    # bloqueo del WAF. Reintentar tres veces contra un WAF que ya dijo que no solo
    # empeora la reputación de la IP del servidor.
    if isinstance(e, (_BloqueoWAF, _PausaFuente, _CupoAgotado)):
        return False
    if isinstance(e, httpx.HTTPStatusError):
        return e.response.status_code in (429, 502, 503, 504)
    if isinstance(e, _RespuestaHTTP):
        return e.status in (429, 502, 503, 504)
    if isinstance(e, (httpx.TimeoutException, httpx.ConnectError, httpx.ReadError)):
        return True
    m = str(e).lower()
    return any(s in m for s in ("429", "502", "503", "504", "imperva", "timeout", "temporal"))


async def _traer(fuente: str, hacer, clave: str | None = None, ttl: float | None = None,
                 pausa: str | None = None):
    """Punto único de salida a la red: consulta la caché, respeta el tope global,
    limita la concurrencia por fuente y reintenta los fallos pasajeros."""
    if clave:
        guardado = _CACHE.obtener(clave)
        if guardado is not None:
            return guardado

    # Una consulta idéntica comparte la operación; cancelar un consumidor no
    # cancela la petición que esperan los demás. El callback retira éxitos y fallos.
    if clave:
        pendiente = _EN_CURSO.get(clave)
        if pendiente is not None:
            return await _asyncio.shield(pendiente)

    async def ejecutar():
        async with _semaforo(fuente):
            for intento in range(3):
                _comprobar_pausa(pausa)
                _comprobar_pausa(f"tasa:{fuente}")
                if fuente in ("sjf", "repo"):
                    espera = INTERVALO_SCJN_S - (_time.monotonic() - _ULTIMA_SCJN.get(fuente, 0))
                    if espera > 0:
                        await _asyncio.sleep(espera)
                # Cada reintento consume cupo, después de esperar su turno.
                await _esperar_cupo()
                if fuente in ("sjf", "repo"):
                    _ULTIMA_SCJN[fuente] = _time.monotonic()
                try:
                    resultado = await hacer()
                    if clave and ttl:
                        _CACHE.guardar(clave, resultado, ttl)
                    return resultado
                except Exception as e:
                    if isinstance(e, _BloqueoWAF) and pausa:
                        _poner_pausa(pausa, PAUSA_WAF_S, e.status, str(e))
                    status = getattr(e, "status", None)
                    espera_servidor = getattr(e, "retry_after", None)
                    if isinstance(e, httpx.HTTPStatusError):
                        status = e.response.status_code
                        espera_servidor = _retry_after(e.response.headers.get("Retry-After"))
                    if status in (429, 503) and espera_servidor is not None:
                        _poner_pausa(f"tasa:{fuente}", espera_servidor, status,
                                     "la fuente solicitó esperar mediante Retry-After")
                    if intento == 2 or not _es_pasajero(e):
                        raise
                    espera = max(2 ** intento, espera_servidor or 0)
                    # No mantener una tool abierta durante minutos; las siguientes
                    # consultas respetan la pausa compartida, incluso si esta termina.
                    if espera > ESPERA_MAX_REINTENTO_S:
                        raise
                    await _asyncio.sleep(espera)

    if not clave:
        return await ejecutar()
    tarea = _asyncio.create_task(ejecutar())
    _EN_CURSO[clave] = tarea

    def terminado(t):
        if _EN_CURSO.get(clave) is t:
            del _EN_CURSO[clave]
        if not t.cancelled():
            t.exception()  # recuperar la excepción aunque se cancelen todos los consumidores

    tarea.add_done_callback(terminado)
    return await _asyncio.shield(tarea)


# El SDK trae protección contra DNS rebinding y la aplica al transporte HTTP:
# si el header Host de la petición no está en esta lista, responde 421 y el
# cliente no logra ni el handshake. Sin declarar el dominio, Claude reporta un
# fallo de "sign-in service" que despista, porque el 421 ocurre antes de todo.
SEGURIDAD_TRANSPORTE = TransportSecuritySettings(
    enable_dns_rebinding_protection=True,
    allowed_hosts=[
        "mcp.kriterius.mx", "mcp.kriterius.mx:*",
        "kriterius.mx", "kriterius.mx:*",
        "kriterius-mx-a8xhr.ondigitalocean.app",
        "localhost", "localhost:*", "127.0.0.1", "127.0.0.1:*",
    ],
    allowed_origins=[
        "https://claude.ai", "https://claude.com",
        "https://mcp.kriterius.mx", "https://kriterius.mx",
        "http://localhost:*", "http://127.0.0.1:*",
    ],
)

mcp = FastMCP(
    "KriteriusMX",
    transport_security=SEGURIDAD_TRANSPORTE,
    website_url="https://kriterius.mx",
    instructions=(
        "Consulta fuentes oficiales del derecho mexicano e interamericano: Semanario "
        "Judicial de la Federación (SCJN), Tribunal Federal de Justicia Administrativa, "
        "Tribunal Electoral del Poder Judicial de la Federación (IUS Electoral), "
        "Diario Oficial de la Federación y Corte Interamericana de Derechos Humanos. "
        "Para tesis, usa buscar_tesis o investigar_criterio directamente. Ambas entregan "
        "el texto íntegro conservado en el acervo en línea de KriteriusMX. "
        "El Semanario tiene dos colecciones separadas: las tesis y jurisprudencias "
        "(buscar_tesis, ver_tesis) y las ejecutorias, o sea las sentencias completas "
        "(buscar_ejecutorias, ver_ejecutoria). Las controversias constitucionales, las "
        "acciones de inconstitucionalidad y las declaratorias generales solo están en la "
        "segunda. Todo lo electoral —paridad, violencia política de género, nulidad de "
        "elecciones, fiscalización de partidos, propaganda— está en el TEPJF "
        "(buscar_tesis_tepjf, ver_tesis_tepjf, temas_tepjf), no en el Semanario. "
        "La ficha de cada asunto que resolvió la SCJN —expediente, ponente, fecha, "
        "resolutivos y votación—, publicado o no en el Semanario, está en el Sistema de "
        "Informática Jurídica (buscar_sentencias_scjn, ver_sentencia_scjn). "
        "Al citar cualquier criterio incluye SIEMPRE la cita completa y su link "
        "oficial. Los resultados no sustituyen la consulta directa a la fuente."
    ),
)

# FastMCP deja el logging en INFO, y en ese nivel httpx escribe cada URL saliente en el
# log del contenedor: registros consultados y, en CourtListener, el término de búsqueda
# (`/search/?q=…`). El conector se comprometió a no guardar términos de búsqueda
# (ver uso.py), así que httpx se calla salvo que algo falle.
import logging as _logging
for _nombre in ("httpx", "httpcore"):
    _logging.getLogger(_nombre).setLevel(_logging.WARNING)

# Bases mutables del API del SJF: permiten auto-descubrir los endpoints si cambian
_SJF_BASE = BASE
_EJEC_BASE = BASE_EJEC


class _RespuestaHTTP(RuntimeError):
    """El API contestó con un código distinto de 200.

    Se distingue del resto de fallos a propósito: un 404 (o el 500 que devuelven
    algunas ejecutorias con el `isSemanal` equivocado) significa "ese registro no
    existe en esta colección", no "el endpoint se movió". Confundirlos hacía que
    cada consulta a una tesis histórica disparara el auto-descubrimiento y se
    bajara la página del SJF con sus dos bundles de JavaScript: tres peticiones
    tiradas por cada tesis vieja."""

    def __init__(self, status: int, retry_after: float | None = None):
        self.status = status
        self.retry_after = retry_after
        super().__init__(f"respondió {status}")


class _CupoAgotado(_RespuestaHTTP):
    def __init__(self, mensaje):
        super().__init__(429)
        self.args = (mensaje,)


class _PausaFuente(_RespuestaHTTP):
    def __init__(self, status, segundos, motivo):
        super().__init__(status)
        self.args = (f"Consulta en pausa durante {int(segundos) + 1}s: {motivo}. "
                     "No se envió otra petición a esa ruta.",)


# Desde el 3 de septiembre de 2026 sjf2.scjn.gob.mx está detrás de Imperva Incapsula.
# A un cliente que no pasó su reto de JavaScript lo redirige (302) a su recurso de
# verificación o lo niega en seco (403); y si se sigue la redirección, entrega su página
# HTML en lugar del JSON del API. Nada de eso es una respuesta del API ni un registro
# inexistente, y tampoco un "cambio de API" que amerite re-mapear.
_HUELLA_WAF = re.compile(r"Incapsula|_Incapsula_Resource|Request unsuccessful", re.I)


class _BloqueoWAF(_RespuestaHTTP):
    """El cortafuegos de la SCJN rechazó la petición antes de llegar al API.

    Hereda de _RespuestaHTTP para que `_merece_redescubrir` siga diciendo que no
    (no hay tormenta de auto-descubrimiento) y `_es_pasajero` que tampoco (no se
    reintenta). Lo que cambia es el mensaje: explica qué pasó y qué hacer, en vez del
    crudo "respondió 302" que hacía pensar en un registro mal escrito."""

    def __init__(self, status: int, coleccion: str = "tesis", pagina_html: bool = False):
        self.status = status
        como = ("entregó su página de verificación en lugar del JSON del API"
                if pagina_html else f"rechazó la petición con HTTP {status}")
        RuntimeError.__init__(
            self,
            f"El Semanario Judicial de la Federación no atendió la consulta de {coleccion}: "
            f"el cortafuegos de la SCJN (Imperva) {como}. No es un error del registro ni de "
            f"la consulta, ni un cambio del API: la SCJN está filtrando clientes "
            f"automatizados desde la dirección de este servidor. Qué hacer: (1) reintenta en "
            f"unos minutos; (2) consulta directo en el navegador: {HOST}; (3) el conector de "
            f"escritorio (.mcpb) consulta desde tu propia conexión y suele pasar. TEPJF, TFJA "
            f"y DOF no se ven afectados.")


def _merece_redescubrir(e: Exception) -> bool:
    """Solo un fallo de conexión o una respuesta que no sea JSON justifican
    re-descubrir el endpoint. Un código HTTP es una respuesta del API: el API
    sigue ahí, lo que no está es el registro."""
    return not isinstance(e, _RespuestaHTTP)


def _clasificar_respuesta_scjn(r, coleccion: str):
    """Levanta la excepción que corresponde a una respuesta del SJF que no es JSON
    utilizable: bloqueo del WAF (302/403 o su página HTML), código HTTP del API, o
    contenido no-JSON de origen desconocido. Devuelve el JSON o None si vino vacío."""
    headers = getattr(r, "headers", {})
    if r.status_code != 200:
        if _HUELLA_WAF.search(r.text) or _HUELLA_WAF.search(headers.get("location", "")):
            raise _BloqueoWAF(r.status_code, coleccion)
        raise _RespuestaHTTP(r.status_code, _retry_after(headers.get("retry-after")))
    if not r.text.strip():
        return None
    try:
        return r.json()
    except Exception:
        if _HUELLA_WAF.search(r.text):
            raise _BloqueoWAF(r.status_code, coleccion, pagina_html=True)
        extracto = re.sub(r"\s+", " ", _strip_html(r.text))[:120]
        raise RuntimeError(f"respondió contenido no-JSON (posible cambio de API): '{extracto}'")


async def _sjf_descubrir_base(coleccion: str = "tesis") -> str | None:
    """Busca en el HTML y bundles JS del sitio del SJF rutas /services/.../api/public
    para re-descubrir el endpoint si la SCJN lo mueve o renombra.

    coleccion distingue las dos colecciones del Semanario: "tesis" y "ejecutoria"."""
    global _SJF_BASE, _EJEC_BASE
    from urllib.parse import urljoin
    ejec = coleccion == "ejecutoria"
    patron = r"/services/[A-Za-z0-9_-]+/api/public"
    pagina = "/busqueda-principal-ejecutorias" if ejec else "/busqueda-principal-tesis"
    async with httpx.AsyncClient(headers=HEADERS, timeout=30) as client:
        async def html_de(url):
            async def pedir():
                respuesta = await client.get(url)
                if (_HUELLA_WAF.search(respuesta.text)
                        or respuesta.status_code != 200):
                    _clasificar_respuesta_scjn(respuesta, "descubrimiento")
                return respuesta.text
            return await _traer("sjf", pedir, pausa="sjf:descubrimiento")

        texto = await html_de(f"{HOST}{pagina}")
        rutas = re.findall(patron, texto)
        if not rutas:
            scripts = re.findall(r"src=[\"']([^\"']*(?:main|runtime|chunk)[^\"']*\.js)[\"']",
                                 texto, flags=re.I)[:4]
            for s in scripts:
                try:
                    js = await html_de(urljoin(HOST + "/", s))
                    rutas += re.findall(patron, js)
                except (_BloqueoWAF, _PausaFuente, _CupoAgotado):
                    raise
                except Exception:
                    continue
    ruta = next((x for x in rutas if coleccion in x.lower()), None)
    if not ruta and not ejec:
        # para tesis se acepta cualquier ruta como último recurso; para ejecutorias no,
        # porque caer en el microservicio de tesis daría resultados equivocados en silencio
        ruta = rutas[0] if rutas else None
    if not ruta:
        return None
    if ejec:
        _EJEC_BASE = f"{HOST}{ruta}"
        return _EJEC_BASE
    _SJF_BASE = f"{HOST}{ruta}"
    return _SJF_BASE


async def _sjf_fetch(path: str, method: str = "GET", json_body: dict | None = None):
    """Llama al API del SJF; si falla, auto-descubre el endpoint y reintenta una vez.

    Pasa por caché y por el freno de concurrencia: el detalle de una tesis se guarda
    un mes porque no cambia, y las búsquedas unas horas."""
    ttl = TTL["sjf_detalle"] if method == "GET" else TTL["sjf_busqueda"]
    clave = _clave("sjf", method, path, json_body)

    async def pedir():
        async with httpx.AsyncClient(headers=HEADERS, timeout=30) as client:
            r = await client.request(method, f"{_SJF_BASE}{path}", json=json_body)
            return _clasificar_respuesta_scjn(r, "tesis")

    async def intento():
        return await _traer("sjf", pedir, clave=clave, ttl=ttl,
                            pausa=f"sjf:tesis:{method}")

    try:
        return await intento()
    except Exception as e1:
        if not _merece_redescubrir(e1):
            raise
        nueva = None
        try:
            nueva = await _sjf_descubrir_base()
        except Exception:
            pass
        if not nueva:
            raise RuntimeError(
                f"El API del SJF falló ({e1}) y el auto-descubrimiento no encontró un endpoint "
                f"alternativo. Puede ser falla temporal o un cambio mayor del API. Ejecuta "
                f"diagnosticar_conector; si persiste, el conector necesita re-mapearse.")
        try:
            return await intento()
        except Exception as e2:
            raise RuntimeError(
                f"El API del SJF falló ({e1}). Se auto-descubrió {nueva} pero también falló "
                f"({e2}). La estructura del API probablemente cambió; el conector necesita "
                f"re-mapearse (pide a Claude en Cowork re-mapearlo con el navegador).")


# ---- Respaldo local: la Gaceta cuando el API del SJF no contesta ----
#
# Desde el 3 de septiembre de 2026 sjf2.scjn.gob.mx está detrás de Imperva y
# rechaza al servidor remoto. Antes que devolver "no se pudo", buscar_tesis,
# e investigar_criterio caen al acervo construido de la Gaceta oficial
# (sjf_local.py) y lo dicen con todas sus letras.
#
# Reglas de la conmutación, en orden de importancia:
#   1. Las búsquedas consultan el dato vivo. El texto completo de ver_tesis usa
#      primero el acervo permanente propio, por clave o IUS documentado.
#   2. Nunca se sirve el respaldo de búsqueda en silencio: empieza con el aviso
#      "⚠ ACERVO LOCAL" y dice el motivo y hasta dónde llega el acervo.
#   3. Si el acervo tampoco está, se devuelve el mensaje original del API. Un
#      respaldo ausente no puede tapar el diagnóstico real.


def _motivo_respaldo(e: Exception) -> str:
    """Cómo describirle al usuario por qué se está usando el respaldo."""
    if isinstance(e, (_PausaFuente, _CupoAgotado)):
        return str(e)
    if isinstance(e, _BloqueoWAF):
        return (f"el cortafuegos de la SCJN (Imperva) rechazó la petición "
                f"(HTTP {getattr(e, 'status', '?')})")
    if isinstance(e, _RespuestaHTTP):
        return f"el API respondió HTTP {getattr(e, 'status', '?')}"
    if isinstance(e, (httpx.TimeoutException, asyncio.TimeoutError)):
        return "el API no respondió a tiempo"
    return f"el API falló ({e})"


def _hay_respaldo() -> bool:
    try:
        sjf_local.asegurar()
        return sjf_local.disponible()
    except Exception:
        return False


def _strip_html(texto: str | None) -> str:
    if not texto:
        return ""
    texto = re.sub(r"<style[\s\S]*?</style>|<script[\s\S]*?</script>", " ", texto, flags=re.I)
    texto = re.sub(r"<br\s*/?>|</p>", "\n", texto, flags=re.I)
    texto = re.sub(r"<[^>]+>", "", texto)
    return html.unescape(texto).strip()


# ---- Repositorio de la SCJN: la segunda puerta del Semanario ----
#
# Imperva rechaza al servidor en el detalle de sjf2, pero la Corte publica los mismos
# documentos en su programa de datos abiertos (repositorio_scjn.py), con contrato
# documentado, el mismo registro digital y además la huella SHA-256. Las tools del
# Semanario lo consultan cuando sjf2 no contesta, ANTES del acervo de la Gaceta:
#
#   sjf2 (dato vivo) → Repositorio (dato vivo, otra puerta) → acervo de la Gaceta
#
# No es un respaldo de menor calidad —es la misma Corte y el mismo documento—, así que
# no lleva el aviso "⚠ ACERVO LOCAL". Pero tampoco se sirve en silencio: la respuesta
# dice de dónde salió y por qué.
#
# Se presenta con un User-Agent propio. Es un API publicado para programadores; no hay
# página que fingir visitar, y si la Corte quiere medir o limitar a este cliente, que
# pueda verlo.

REPO_HEADERS = {
    "Accept": "application/json",
    "Content-Type": "application/json",
    "Accept-Language": "es-MX,es;q=0.9",
    "User-Agent": f"KriteriusMX/{VERSION} (+https://kriterius.mx)",
}


async def _repo_fetch(ruta: str, method: str = "GET", json_body: dict | None = None,
                      transformar=None):
    """Una petición al Repositorio, por el mismo freno y la misma caché que el resto.

    `transformar` corre antes de guardar en caché: la búsqueda de ejecutorias trae el
    texto íntegro de cada sentencia y no tiene caso guardar 2 MB por página."""
    ttl = TTL["sjf_detalle"] if method == "GET" else TTL["sjf_busqueda"]
    clave = _clave("repo", method, ruta, json_body)

    async def pedir():
        async with httpx.AsyncClient(headers=REPO_HEADERS, timeout=45) as client:
            r = await client.request(method, f"{repositorio_scjn.BASE}{ruta}", json=json_body)
            datos = _clasificar_respuesta_scjn(r, "Repositorio de la SCJN")
            return transformar(datos) if (transformar and datos is not None) else datos

    # Pausa por operación y colección: un detalle bloqueado no apaga búsquedas.
    coleccion = ruta.split("/")[3] if ruta.startswith("/api/v1/") else "busqueda"
    return await _traer("repo", pedir, clave=clave, ttl=ttl,
                        pausa=f"repo:{coleccion}:{method}")


async def _repo_documento(indice: str, id_) -> dict | None:
    """Un documento por id, o None si no existe. El Repositorio dice "no existe" con
    HTTP 500, no con 404; un bloqueo o una caída sí se propagan."""
    try:
        d = await _repo_fetch(f"/api/v1/{indice}/{id_}")
    except _BloqueoWAF:
        raise
    except _RespuestaHTTP as e:
        if e.status in (404, 500):
            return None
        raise
    return d if isinstance(d, dict) and d else None


class _ConsultaNoInterpretable(RuntimeError):
    """El Repositorio no pudo leer la consulta (una comilla sin cerrar): responde total
    null y nada más. No es "sin resultados" ni un bloqueo."""


async def _repo_buscar(indice: str, consulta: str, filtros: dict | None, pagina: int,
                       por_pagina: int, transformar=None) -> tuple[list[dict], int]:
    cuerpo = repositorio_scjn.cuerpo_busqueda(consulta, indice, pagina, por_pagina, filtros)
    data = await _repo_fetch("/api/reforma/busqueda", "POST", cuerpo, transformar)
    if not isinstance(data, dict) or "resultados" not in data:
        claves = ", ".join(list(data.keys())[:8]) if isinstance(data, dict) else type(data).__name__
        raise RuntimeError(f"el Repositorio respondió con una estructura inesperada ({claves})")
    if data.get("total") is None and not data.get("resultados"):
        raise _ConsultaNoInterpretable(
            f"el Repositorio de la SCJN no pudo interpretar la consulta {consulta!r}; revisa "
            f"que las comillas y los paréntesis estén cerrados")
    return data.get("resultados") or [], int(data.get("total") or 0)


def _aviso_repositorio(motivo: str, busqueda: bool = False) -> str:
    texto = (f"Fuente de esta respuesta: Repositorio de la SCJN, datos abiertos oficiales "
             f"({repositorio_scjn.BASE}), porque el API del Semanario {motivo}. ")
    if busqueda:
        return texto + "Mismos documentos y mismos registros digitales."
    return texto + "Mismo registro digital y mismo documento."


def _motivo_sjf(e: Exception | None) -> str:
    """El motivo, redactado para seguir a "porque el API del Semanario …"."""
    if e is None:
        return "no devolvió ese registro"
    if isinstance(e, (_PausaFuente, _CupoAgotado)):
        return f"no se consultó: {e}"
    if isinstance(e, _BloqueoWAF):
        # Con 200 Imperva entregó su página de verificación en lugar del JSON.
        como = ("su página de verificación" if getattr(e, "status", 0) == 200
                else f"HTTP {getattr(e, 'status', '?')}")
        return f"está bloqueado por el cortafuegos de la SCJN (Imperva, {como})"
    if isinstance(e, _RespuestaHTTP):
        return f"respondió HTTP {getattr(e, 'status', '?')}"
    if isinstance(e, httpx.TimeoutException):
        return "no respondió a tiempo"
    return f"falló ({e})"


def _total_repo(total: int) -> str:
    if total >= repositorio_scjn.TOPE_BUSQUEDA:
        return (f"{repositorio_scjn.TOPE_BUSQUEDA} o más resultados (el Repositorio no "
                f"informa totales mayores; pide la página siguiente para ver más)")
    return f"{total} resultado" + ("" if total == 1 else "s")


async def _repo_tesis_busqueda(consulta: str, epocas: list[str] | None, tipo: str | None,
                               pagina: int, por_pagina: int) -> dict | None:
    """Una página de tesis del Repositorio con la forma de sjf2 ({documents, total}),
    o None si tampoco contestó."""
    try:
        res, total = await _repo_buscar("tesis", consulta,
                                        repositorio_scjn.filtros_tesis(epocas, tipo),
                                        pagina, por_pagina)
    except Exception:
        return None
    return {"documents": [repositorio_scjn.tesis_a_sjf(r) for r in res], "total": total}


# ---- Jerarquía de criterios del SJF ----
#
# Prelación definida por el usuario:
#   1. Órgano: Pleno > 1a Sala > 2a Sala > Salas históricas > Plenos Regionales
#              > Plenos de Circuito > TCC
#   2. Jurisprudencia antes que tesis aislada
#   3. Época más reciente primero
#   4. Coincidencia en el rubro antes que solo en el texto

# NOTA: idéntico a rangoOrgano()/numeroEpoca() de la versión Node. Si cambia uno,
# cambiar el otro: test_corteidh.py y test-corteidh.js verifican ambos.

INSTANCIAS = {
    "pleno": {"id": "6", "etiqueta": "Pleno SCJN", "rango": 0},
    "primera": {"id": "1", "etiqueta": "Primera Sala", "rango": 1},
    "segunda": {"id": "2", "etiqueta": "Segunda Sala", "rango": 2},
    "plenos_regionales": {"id": "60", "etiqueta": "Plenos Regionales", "rango": 4},
    "plenos_circuito": {"id": "50", "etiqueta": "Plenos de Circuito", "rango": 5},
    "tcc": {"id": "7", "etiqueta": "Tribunales Colegiados", "rango": 6},
}

NOMBRE_ORGANO = [
    "Pleno SCJN", "Primera Sala", "Segunda Sala", "Salas históricas (3a/4a/Aux.)",
    "Plenos Regionales", "Plenos de Circuito", "Tribunales Colegiados de Circuito",
    "Tribunal de Disciplina Judicial", "Otros órganos",
]


def _rango_organo(localizacion: str) -> int:
    l = _normalizar_txt(localizacion or "")
    if re.search(r"plenos? regional", l):
        return 4
    if re.search(r"plenos? de circuito", l):
        return 5
    if re.search(r"\bpleno\b", l):
        return 0
    if re.search(r"1a\.? sala|primera sala", l):
        return 1
    if re.search(r"2a\.? sala|segunda sala", l):
        return 2
    if re.search(r"3a\.? sala|4a\.? sala|sala aux", l):
        return 3
    if re.search(r"t\.?c\.?c|tribunales colegiados", l):
        return 6
    if re.search(r"tdj|disciplina", l):
        return 7
    return 8


def _numero_epoca(localizacion: str) -> int:
    """Número de época para ordenar (mayor = más reciente).

    El SJF publica la época en formato numérico ("12a. Época"), no con el ordinal
    escrito. Se aceptan ambos por si cambia, cuidando que "undécima" no se lea como
    "décima" (por eso el orden y los límites de palabra)."""
    loc = _normalizar_txt(localizacion or "")
    m = re.search(r"(\d+)a\.?\s*epoca", loc)
    if m:
        return int(m.group(1))
    ordinales = [("duodecima", 12), ("undecima", 11), ("decima", 10), ("novena", 9),
                 ("octava", 8), ("septima", 7), ("sexta", 6), ("quinta", 5)]
    for nombre, n in ordinales:
        if re.search(rf"\b{nombre}\b", loc):
            return n
    return 0


def _normalizar_txt(s: str) -> str:
    import unicodedata as _u
    return "".join(c for c in _u.normalize("NFD", (s or "").lower())
                   if _u.category(c) != "Mn")


def _ordenar_por_jerarquia(docs: list[dict], consulta: str) -> list[dict]:
    """Ordena por obligatoriedad: órgano, luego jurisprudencia, luego época y
    finalmente si la coincidencia está en el rubro (más pertinente) o solo en el texto."""
    terminos = [t for t in re.split(r"\W+", _normalizar_txt(consulta)) if len(t) > 3]

    def clave(par):
        i, d = par
        loc = _strip_html(d.get("localizacion") or "")
        es_j = "[J]" in loc or d.get("ta_tj") == 1
        rubro = _normalizar_txt(_strip_html(d.get("rubro") or ""))
        en_rubro = any(t in rubro for t in terminos) if terminos else False
        return (_rango_organo(loc), 0 if es_j else 1, -_numero_epoca(loc),
                0 if en_rubro else 1, i)

    return [d for _, d in sorted(enumerate(docs), key=clave)]


def _linea_resultado(d: dict) -> list[str]:
    """Formato acordado: [RUBRO], [Órgano], [Tipo], [Integración], [Época], [Registro]
    seguido del link directo, que es obligatorio al citar."""
    loc = _strip_html(d.get("localizacion") or "")
    partes = [p.strip() for p in loc.split(";")]
    epoca = next((p for p in partes if "Época" in p), "")
    organo = partes[2] if len(partes) >= 3 else ""
    es_j = "[J]" in loc or d.get("ta_tj") == 1
    tipo_int = _strip_html(str(d.get("tipoJurisprudencia") or "")) or "—"
    return [
        f"[{_strip_html(d.get('rubro'))}], [{organo}], "
        f"[{'Jurisprudencia' if es_j else 'Tesis Aislada'}], "
        f"[{tipo_int}], [{epoca}], [{d.get('ius')}]",
        *([f"Clave: {_strip_html(d['claveTesis'])}"] if d.get("claveTesis") else []),
        f"{HOST}/detalle/tesis/{d.get('ius')}",
        "",
    ]


def _search_body(consulta: str, epocas: list[str] | None, incluir_precedentes: bool) -> dict:
    fields = ["localizacionBusqueda", "rubro", "texto"]
    if incluir_precedentes:
        fields.append("precedentes")
    classifiers = []
    if epocas:
        ids = [EPOCAS[e.lower().strip()] for e in epocas if e.lower().strip() in EPOCAS]
        if ids:
            classifiers.append({
                "name": "idEpoca", "value": ids,
                "allSelected": False, "visible": False, "isMatrix": False,
            })
    return {
        "classifiers": classifiers,
        "searchTerms": [{
            "expression": consulta,
            "fields": fields,
            "fieldsUser": "", "fieldsText": "",
            "operator": 0, "operatorUser": "Y", "operatorText": "Y",
            "lsFields": [], "esInicial": True, "esNRD": False,
        }],
        "bFacet": False,
        "ius": [],
        "idApp": "SJFAPP2020",
        "lbSearch": [],
        "filterExpression": "",
    }


@mcp.tool()
async def buscar_tesis(
    consulta: str,
    epocas: list[str] | None = None,
    tipo: str | None = None,
    incluir_precedentes: bool = False,
    pagina: int = 1,
    por_pagina: int = 3,
    orden: str = "jerarquia",
    incluir_texto: bool = True,
    fuente: str = "auto",
) -> str:
    """Busca primero en el acervo en línea de KriteriusMX y devuelve los textos íntegros.
    Cuando la consulta queda fuera de su cobertura, busca en el SJF.

    Args:
        consulta: Expresión de búsqueda. Usa comillas dobles para frases exactas,
            p. ej. '"interés legítimo"'. Busca en localización, rubro y texto.
        epocas: Filtro opcional de épocas: lista con valores de "5a" a "12a"
            (p. ej. ["11a", "12a"]). Sin filtro busca en todas (9a-12a son las vigentes).
        tipo: Filtro opcional: "jurisprudencia" (obligatoria, [J]) o "aislada" ([TA]).
            Se aplica sobre los resultados de la página, no sobre el total.
        incluir_precedentes: Si True, también busca la expresión en los precedentes.
        pagina: Página de resultados (desde 1).
        por_pagina: Resultados por página (máx. recomendado 50).
        incluir_texto: Devuelve por defecto el cuerpo completo de cada ficha conservada.
        fuente: "auto" consulta primero Kriterius. "oficial" inicia en el portal judicial.
        orden: "jerarquia" (default) ordena por obligatoriedad — órgano
            (Pleno > Salas > Plenos Regionales > Plenos de Circuito > TCC),
            jurisprudencia antes que aislada, época más reciente y coincidencia
            en el rubro. "fecha" respeta el orden nativo del SJF.

    Returns:
        Texto íntegro, clave y fuente de las fichas conservadas. Al citar, incluye la liga
        al PDF oficial o a la ficha del SJF si consta el registro digital.
    """
    if fuente not in ("auto", "oficial"):
        return 'fuente debe ser "auto" u "oficial".'
    if fuente == "auto" and re.fullmatch(r"[1-9][0-9]{5,7}", consulta.strip()):
        return await ver_tesis(consulta.strip())
    if fuente == "auto" and _hay_respaldo():
        resultados = sjf_local.buscar(consulta, epocas=epocas, tipo=tipo,
                                      incluir_precedentes=incluir_precedentes, orden=orden)
        if resultados:
            return sjf_local.formatear_busqueda(
                resultados, consulta, pagina=max(pagina, 1), por_pagina=min(max(por_pagina, 1), 50),
                incluir_texto=incluir_texto, orden=orden)
    body = _search_body(consulta, epocas, incluir_precedentes)
    page, size = max(pagina, 1) - 1, min(max(por_pagina, 1), 50)
    aviso_repo = ""
    try:
        data = await _sjf_fetch(f"/tesis?page={page}&size={size}", method="POST", json_body=body)
    except Exception as e:
        data = await _repo_tesis_busqueda(consulta, epocas, tipo, max(pagina, 1), size)
        if data is not None:
            aviso_repo = _aviso_repositorio(_motivo_sjf(e), busqueda=True)
        else:
            # Se devuelve como contenido, no como excepción: así llega íntegro y con el
            # mismo tono que los demás avisos de la tool, no como "Error executing tool".
            if not _hay_respaldo():
                if isinstance(e, _RespuestaHTTP):
                    return str(e)
                raise
            resultados = sjf_local.buscar(consulta, epocas=epocas, tipo=tipo,
                                          incluir_precedentes=incluir_precedentes)
            return sjf_local.formatear_busqueda(resultados, consulta, _motivo_respaldo(e),
                                                pagina=max(pagina, 1),
                                                por_pagina=min(max(por_pagina, 1), 50),
                                                incluir_texto=incluir_texto)

    if data and "documents" not in data and "total" not in data:
        claves = ", ".join(list(data.keys())[:8])
        return (f"El API del SJF respondió con una estructura distinta a la esperada "
                f"(claves recibidas: {claves}). El API probablemente cambió; ejecuta "
                f"diagnosticar_conector y, si persiste, el conector necesita re-mapearse.")
    data = data or {}
    docs = data.get("documents") or []
    total = data.get("total", 0)
    if tipo:
        es_j = tipo.lower().startswith("j")
        marca = "[J]" if es_j else "[TA]"
        docs = [d for d in docs
                if marca in (d.get("localizacion") or "")
                or d.get("ta_tj") == (1 if es_j else 0)]

    if not docs:
        return ((aviso_repo + "\n\n") if aviso_repo else "") + \
            f"Sin resultados para '{consulta}' (total en el sistema: {total})."

    if orden == "jerarquia":
        docs = _ordenar_por_jerarquia(docs, consulta)

    lineas = ([aviso_repo, ""] if aviso_repo else []) + [
              f"Total: {_total_repo(total) if aviso_repo else f'{total} resultados'}. "
              f"Página {pagina} ({len(docs)} mostrados"
              + (f", filtrados por tipo={tipo}" if tipo else "") + ").",
              "Formato: [RUBRO], [Órgano], [Jurisprudencia/Tesis Aislada], "
              "[Tipo de integración], [Época], [No. de Registro] + link directo "
              "al criterio (inclúyelo SIEMPRE al citar).",
              ("Orden: jerarquía de obligatoriedad (órgano → jurisprudencia → "
               "época reciente → coincidencia en rubro)."
               if orden == "jerarquia" else "Orden: nativo del SJF por publicación."),
              ""]
    for d in docs:
        lineas.extend(_linea_resultado(d))
    lineas.append("Para el texto completo de una tesis: ver_tesis(registro_digital).")
    return "\n".join(lineas)


@mcp.tool()
async def investigar_criterio(
    tema: str,
    epocas: list[str] | None = None,
    limite: int = 3,
    incluir_texto: bool = True,
    fuente: str = "auto",
) -> str:
    """Investigación jerárquica primero en el acervo en línea de KriteriusMX: consulta el corpus POR ETAPAS siguiendo el
    orden de obligatoriedad y se detiene al reunir suficiente criterio vinculante.

    ÚSALA cuando el usuario quiera saber "qué dice la Corte" sobre un tema, buscar el
    criterio más vinculante o preparar un escrito: da menos ruido que buscar_tesis
    porque prioriza lo que realmente obliga.

    Args:
        tema: Tema o expresión a investigar, p. ej. "interés legítimo ambiental".
        epocas: Filtro opcional de épocas ("5a" a "12a"). Sin filtro, todas.
        limite: Máximo de criterios a devolver.
        incluir_texto: Entrega el texto íntegro conservado, o un extracto si solo hay ficha oficial.
        fuente: "auto" consulta primero Kriterius. "oficial" inicia en el portal judicial.

    Returns:
        Criterios ordenados por obligatoriedad, cada uno con su link directo.
    """
    if fuente not in ("auto", "oficial"):
        return 'fuente debe ser "auto" u "oficial".'
    if fuente == "auto" and _hay_respaldo():
        resultados = sjf_local.buscar(tema, epocas=epocas)
        if resultados:
            return sjf_local.formatear_busqueda(
                resultados[:max(1, min(limite, 50))], tema, por_pagina=max(1, min(limite, 50)),
                incluir_texto=incluir_texto)
    # Los rangos son los de _rango_organo / NOMBRE_ORGANO: 0 Pleno, 1 Primera Sala,
    # 2 Segunda Sala, 3 Salas históricas, 4 Plenos Regionales, 5 Plenos de Circuito,
    # 6 TCC, 7 TDJ, 8 otros. Antes decía 6 para "Plenos Regionales" y 8 para
    # "Tribunales Colegiados": la etapa etiquetada como Plenos Regionales recogía
    # jurisprudencia de TCC, la de TCC recogía "otros órganos", y los Plenos
    # Regionales y de Circuito no tenían etapa. La prueba `test_waf.py` lo amarra
    # contra NOMBRE_ORGANO para que no vuelva a desalinearse.
    etapas = [
        ("Jurisprudencia del Pleno de la SCJN", 0, True),
        ("Jurisprudencia de la Primera Sala", 1, True),
        ("Jurisprudencia de la Segunda Sala", 2, True),
        ("Jurisprudencia de Plenos Regionales", 4, True),
        ("Jurisprudencia de Plenos de Circuito", 5, True),
        ("Jurisprudencia de Tribunales Colegiados", 6, True),
        ("Tesis aisladas (cualquier órgano)", None, False),
    ]

    body = _search_body(tema, epocas, False)
    aviso_repo = ""
    try:
        data = await _sjf_fetch("/tesis?page=0&size=50", method="POST", json_body=body) or {}
    except Exception as e:
        data = await _repo_tesis_busqueda(tema, epocas, None, 1, 50)
        if data is not None:
            aviso_repo = _aviso_repositorio(_motivo_sjf(e), busqueda=True)
        else:
            if not _hay_respaldo():
                if isinstance(e, _RespuestaHTTP):
                    return str(e)
                raise
            # El acervo local ya ordena por la misma prelación, así que la investigación
            # por etapas se reduce a tomar los más vinculantes de esa lista.
            resultados = sjf_local.buscar(tema, epocas=epocas)[:max(1, int(limite))]
            return sjf_local.formatear_busqueda(resultados, tema, _motivo_respaldo(e),
                                                por_pagina=max(1, int(limite)),
                                                incluir_texto=incluir_texto)
    docs = data.get("documents") or []
    total = data.get("total", 0)
    if not docs:
        return ((aviso_repo + "\n\n") if aviso_repo else "") + (
            f"Sin criterios del SJF sobre '{tema}' (total en el sistema: {total}). "
            f"Prueba una expresión más general.")

    recolectados: list[dict] = []
    vistos: set = set()
    reporte: list[str] = []

    for nombre, rango, solo_j in etapas:
        if len(recolectados) >= limite:
            reporte.append(f"  (etapa '{nombre}' no fue necesaria: ya había criterio suficiente)")
            continue
        lote = []
        for d in docs:
            if d.get("ius") in vistos:
                continue
            loc = _strip_html(d.get("localizacion") or "")
            es_j = "[J]" in loc or d.get("ta_tj") == 1
            if solo_j and not es_j:
                continue
            if rango is not None and _rango_organo(loc) != rango:
                continue
            lote.append(d)
        for d in lote:
            vistos.add(d.get("ius"))
        recolectados.extend(lote)
        reporte.append(f"  {nombre}: {len(lote)} criterio(s)")

    seleccion = _ordenar_por_jerarquia(recolectados, tema)[:limite]
    lineas = [
        f"INVESTIGACIÓN — SJF: '{tema}'",
        *([aviso_repo] if aviso_repo else []),
        f"{_total_repo(total) if aviso_repo else f'{total} resultados'} en el sistema · "
        f"{len(docs)} revisados · "
        f"se presentan los {len(seleccion)} más vinculantes.",
        "Etapas recorridas (de mayor a menor obligatoriedad):",
        *reporte,
        "",
    ]
    for d in seleccion:
        lineas.extend(_linea_resultado(d))
        if incluir_texto:
            txt = _strip_html(d.get("texto") or "")
            if txt:
                lineas.insert(len(lineas) - 1, txt[:700] + ("…" if len(txt) > 700 else ""))
    lineas.append("Al citar cualquiera de estos criterios incluye SIEMPRE su link.")
    return "\n".join(lineas)


def _formatear_tesis_sjf(d: dict, origen: str = "") -> str:
    """Presentación de una tesis con los campos de sjf2. Los documentos del Repositorio
    llegan ya traducidos a esos campos (repositorio_scjn.tesis_a_sjf)."""
    materias = d.get("materias")
    if isinstance(materias, list):
        materias = ", ".join(str(m) for m in materias)

    partes = [
        f"Registro digital: {d.get('ius')}",
        f"Rubro: {_strip_html(d.get('rubro'))}",
        f"Localización: {_strip_html(d.get('localizacion'))}",
        f"Instancia: {d.get('instancia') or ''} | Época: {d.get('epoca') or ''}",
        f"Tipo: {d.get('tipoTesis') or ''}" + (f" | Clave: {d.get('claveTesis')}" if d.get("claveTesis") else ""),
    ]
    if materias:
        partes.append(f"Materia(s): {_strip_html(str(materias))}")
    if d.get("fechaPublicacion"):
        partes.append(f"Publicación: {d['fechaPublicacion']}")
    partes += ["", "TEXTO:", _strip_html(d.get("texto"))]
    if d.get("precedentes"):
        partes += ["", "PRECEDENTES:", _strip_html(d.get("precedentes"))]
    if d.get("notasGenericas"):
        partes += ["", "NOTAS:", _strip_html(str(d.get("notasGenericas")))]
    if d.get("textoPublicacion"):
        partes += ["", "NOTA DE PUBLICACIÓN:", _strip_html(d["textoPublicacion"])]
    partes += ["", f"Fuente: {HOST}/detalle/tesis/{d.get('ius')}"]
    if d.get("huellaDigital"):
        partes.append(f"Huella digital (SHA-256): {d['huellaDigital']}")
    if origen:
        partes.append(origen)
    return "\n".join(partes)


async def _repo_tesis_por_clave(clave: str) -> list[dict]:
    """Las tesis del Repositorio con esa clave, ya traducidas. Primero la clave exacta
    (sin acentos, espacios ni puntuación); si no hay, las que empiezan igual, para la
    clave escrita sin su época. Vacío si no hay o si el Repositorio no contestó."""
    try:
        # Por campo: el Repositorio ordena por registro descendente, así que con la clave
        # como texto libre las tesis posteriores que la CITAN llenan la página y la
        # jurisprudencia citada —justo la que importa— queda fuera.
        resultados, _ = await _repo_buscar("tesis", f'tesis:"{clave.replace(chr(34), "")}"',
                                           {}, 1, 20)
    except Exception:
        return []
    exactas = [r for r in resultados
               if repositorio_scjn.coincide_clave(r.get("tesis") or "", clave)]
    if not exactas:
        objetivo = repositorio_scjn._sin_espacios(clave)
        exactas = [r for r in resultados if objetivo and
                   repositorio_scjn._sin_espacios(r.get("tesis") or "").startswith(objetivo)]
    return [repositorio_scjn.tesis_a_sjf(r) for r in exactas]


async def _gaceta_por_registro(ius: str) -> dict | None:
    """Coteja la identidad de la búsqueda oficial antes de atribuir el texto de la Gaceta."""
    if not re.fullmatch(r"[1-9][0-9]{5,7}", ius):
        return None
    try:
        datos = await _sjf_fetch("/tesis?page=0&size=5", method="POST",
                                 json_body=_search_body(ius, None, False))
    except (RuntimeError, httpx.HTTPError):
        return None
    documentos = datos.get("documents") if isinstance(datos, dict) else None
    if not isinstance(documentos, list):
        return None
    oficiales = [d for d in documentos if isinstance(d, dict) and str(d.get("ius")) == ius]
    if len(oficiales) != 1:
        return None
    d = oficiales[0]
    clave = _strip_html(d.get("claveTesis"))
    rubro = " ".join(_strip_html(d.get("rubro")).casefold().split())
    epoca = _numero_epoca(d.get("epocaAbr") or d.get("localizacion") or "")
    if not clave or not rubro or not epoca:
        return None
    candidatas = [r for r in sjf_local.obtener(clave, exacta=True)
                  if r.get("epoca") == f"{epoca}a"
                  and "".join(r["clave"].casefold().split()) == "".join(clave.casefold().split())
                  and " ".join(r["rubro"].casefold().split()) == rubro]
    if len(candidatas) != 1:
        return None
    ficha = candidatas[0]
    previo = sjf_local.registro(ficha)
    if (previo and str(previo) != ius) or not (ficha.get("texto") or "").strip():
        return None
    return {
        **ficha,
        "registro_digital": int(ius),
        "fuente_identificacion": "Registro cotejado con la búsqueda del SJF por época, clave y rubro.",
    }


@mcp.tool()
async def ver_tesis(registro_digital: int | str) -> str:
    """Obtiene el texto íntegro de una tesis del SJF por su número de registro digital
    o por su clave de identificación.

    Args:
        registro_digital: Número de registro digital (IUS), p. ej. 2032415. También
            acepta la clave de la tesis —p. ej. "1a./J. 45/2026 (12a.)" o
            "(IV Región)1o. J/1 A (12a.)"—; el registro digital se incluye solo
            cuando consta en la fuente conservada.

    Returns:
        Rubro, localización, clave, materias, texto completo, precedentes y huella
        digital cuando consta. Consulta primero el acervo permanente propio de
        Kriterius, por clave o IUS documentado, sin peticiones externas y conservando
        fuente y fecha. Para IUS sin enlace, coteja los metadatos oficiales antes
        de devolver el texto propio. Si no lo identifica, consulta el detalle oficial.
    """
    crudo = str(registro_digital).strip()
    if not crudo.isdigit():
        if _hay_respaldo():
            hallazgos = sjf_local.obtener(crudo)
            if hallazgos:
                return ("\n\n" + "=" * 60 + "\n\n").join(
                    sjf_local.formatear_tesis(h) for h in hallazgos[:3])
        # Fuera del acervo, el Repositorio oficial permite resolver una clave.
        hallazgos_repo = await _repo_tesis_por_clave(crudo)
        if hallazgos_repo:
            origen = (f"Fuente de esta respuesta: Repositorio de la SCJN, datos abiertos "
                      f"oficiales ({repositorio_scjn.BASE}). La búsqueda fue por clave; el "
                      f"registro digital sale del propio Repositorio.")
            partes = [_formatear_tesis_sjf(h, origen) for h in hallazgos_repo[:3]]
            return ("\n\n" + "=" * 60 + "\n\n").join(partes)
        if not _hay_respaldo():
            return (f"'{crudo}' no es un registro digital, el Repositorio de la SCJN no "
                    f"encontró esa clave y el acervo local de la Gaceta no está disponible "
                    f"en este despliegue. Usa buscar_tesis para localizar la tesis y su "
                    f"registro digital.")
        return (f"No se encontró la clave '{crudo}' en el acervo de Kriterius "
                f"({sjf_local.cobertura()}) y el Repositorio de la SCJN no la entregó. "
                "Revisa la clave con su época entre paréntesis o usa buscar_tesis.")

    # Capturas verificadas del portal semanal: no abren navegador ni hacen red
    # durante una consulta. Conservan la fecha de captura y el texto sin resumir.
    capturada = sjf_semanal.obtener(crudo)
    if capturada:
        p = capturada["_procedencia"]
        return _formatear_tesis_sjf(capturada,
            f"ACERVO DE KRITERIUS — consulta directa, sin peticiones externas. "
            f"Fuente de esta respuesta: captura permanente del texto visible del portal semanal "
            f"oficial ({p['url']}), obtenida el {p['capturado_utc']}. "
            "El apartado TEXTO conserva también los precedentes y notas de la ficha. "
            "Es una copia fechada; revisa la fuente para modificaciones posteriores. "
            f"SHA-256 local del texto capturado (no firma de la SCJN): {p['sha256_texto_visible']}")

    if _hay_respaldo():
        hallazgos = sjf_local.obtener_registro(crudo)
        if hallazgos:
            return ("\n\n" + "=" * 60 + "\n\n").join(
                sjf_local.formatear_tesis(h) for h in hallazgos[:3])

        ficha = await _gaceta_por_registro(crudo)
        if ficha:
            return sjf_local.formatear_tesis(ficha)

    # El API exige isSemanal=true para tesis del Semanario en curso y isSemanal=false
    # para las históricas; el valor equivocado devuelve 404. Se prueban ambos.
    d, fallos, bloqueo = None, [], None
    for semanal in ("true", "false"):
        try:
            d = await _sjf_fetch(f"/tesis/{crudo}?isSemanal={semanal}&hostName={HOST}")
            if d and d.get("rubro"):
                break
            d = None
        except (_BloqueoWAF, _PausaFuente, _CupoAgotado) as e:
            # Un bloqueo o pausa no es "no se encontró": el segundo isSemanal va a
            # fallar igual y decir que el registro no existe sería un falso negativo.
            bloqueo = e
            break
        except Exception as e:
            fallos.append(f"isSemanal={semanal}: {e}")
    if d:
        return _formatear_tesis_sjf(d)

    # Segunda puerta: el Repositorio usa el mismo registro digital.
    try:
        r = await _repo_documento("tesis", crudo)
    except Exception as e:
        r = None
        fallos.append(f"Repositorio de la SCJN: {_motivo_respaldo(e)}")
    if r and r.get("rubro"):
        return _formatear_tesis_sjf(repositorio_scjn.tesis_a_sjf(r),
                                    _aviso_repositorio(_motivo_sjf(bloqueo)))

    if bloqueo:
        # El acervo local tampoco puede ayudar aquí: la Gaceta no imprime el registro
        # digital, así que no hay por dónde buscar ESTE número. Lo honesto es decirlo y
        # ofrecer el camino que sí existe, la clave.
        if _hay_respaldo():
            return (f"{bloqueo}\n\nEl Repositorio de la SCJN tampoco la entregó. Está en línea el "
                    f"acervo de KriteriusMX de la Gaceta oficial ({sjf_local.cobertura()}), pero "
                    f"no consta en él una correspondencia para este registro digital. "
                    f"La Gaceta impresa no lo publica. La herramienta buscar_tesis con el tema entrega los textos del acervo en línea. También puedes usar "
                    f"p. ej. ver_tesis(\"1a./J. 45/2026 (12a.)\").")
        return f"{bloqueo}\n\nEl Repositorio de la SCJN tampoco la entregó."
    detalle = (" Detalle → " + " | ".join(fallos) + ".") if fallos else ""
    return (f"No se encontró la tesis con registro digital {crudo} "
            f"(se intentó como tesis del Semanario en curso, como histórica y en el "
            f"Repositorio de la SCJN).{detalle} "
            f"Verifica el registro o consúltala en {HOST}/detalle/tesis/{crudo}")

# ---- SJF: ejecutorias (sentencias, controversias y acciones de inconstitucionalidad) ----
#
# Segunda colección del Semanario, en un microservicio aparte. Acepta el MISMO
# cuerpo de consulta que /tesis, pero los documentos son otra cosa: sentencias
# íntegras, sin rubro y sin la división entre jurisprudencia y tesis aislada.
# Aquí viven las controversias constitucionales, las acciones de
# inconstitucionalidad y las declaratorias generales, que la colección de tesis
# no contiene.
#
# Tres rarezas que salen caras si se ignoran:
#
#   1. isSemanal decide entre la colección en curso y la histórica. El valor
#      equivocado devuelve 404 en unos registros y 500 en otros, así que hay que
#      probar los dos y no confiarse del código de error.
#   2. Búsqueda y detalle nombran los campos distinto. En la búsqueda el número
#      del asunto viene en tipoAsuntoE y el promovente en promovente; en el
#      detalle el número está en tipoAsunto, el promovente no viene y sala trae
#      el id numérico del órgano en vez de su nombre.
#   3. El campo rubro no es un rubro. En la búsqueda trae el fragmento donde cayó
#      la coincidencia; en el detalle trae los criterios que la sentencia dejó.
#      El texto completo llega a 180 mil caracteres, así que se entrega por
#      partes o por coincidencia.

EJEC_TROZO = 12000      # caracteres de texto por parte al leer una ejecutoria
EJEC_MAX_CRITERIOS = 6000
EJEC_CONTEXTO = 600     # caracteres a cada lado de una coincidencia

HEADERS_EJEC = dict(HEADERS, Referer=f"{HOST}/busqueda-principal-ejecutorias")

SALAS_EJEC = {"1": "Primera Sala", "2": "Segunda Sala", "6": "Pleno",
              "7": "Tribunales Colegiados de Circuito", "50": "Plenos de Circuito",
              "60": "Plenos Regionales"}


async def _ejec_fetch(path: str, method: str = "GET", json_body: dict | None = None):
    """Llama al API de ejecutorias; si falla, auto-descubre el endpoint y reintenta.

    Mismo trato que las tesis: caché larga para el detalle (una sentencia publicada
    ya no cambia) y corta para las búsquedas."""
    ttl = TTL["sjf_detalle"] if method == "GET" else TTL["sjf_busqueda"]
    clave = _clave("ejec", method, path, json_body)

    async def pedir():
        async with httpx.AsyncClient(headers=HEADERS_EJEC, timeout=45) as client:
            r = await client.request(method, f"{_EJEC_BASE}{path}", json=json_body)
            return _clasificar_respuesta_scjn(r, "ejecutorias")

    async def intento():
        return await _traer("sjf", pedir, clave=clave, ttl=ttl,
                            pausa=f"sjf:ejecutorias:{method}")

    try:
        return await intento()
    except Exception as e1:
        if not _merece_redescubrir(e1):
            raise
        nueva = None
        try:
            nueva = await _sjf_descubrir_base("ejecutoria")
        except Exception:
            pass
        if not nueva:
            raise RuntimeError(
                f"El API de ejecutorias del SJF falló ({e1}) y el auto-descubrimiento no "
                f"encontró un endpoint alternativo. Puede ser falla temporal o un cambio "
                f"mayor del API. Ejecuta diagnosticar_conector; si persiste, el conector "
                f"necesita re-mapearse.")
        try:
            return await intento()
        except Exception as e2:
            raise RuntimeError(
                f"El API de ejecutorias falló ({e1}). Se auto-descubrió {nueva} pero también "
                f"falló ({e2}). La estructura del API probablemente cambió; el conector "
                f"necesita re-mapearse (pide a Claude en Cowork re-mapearlo con el navegador).")


def _ejec_loc(loc: str) -> tuple[str, str, str]:
    """Desarma la localización de una ejecutoria en época, órgano y fuente.

    Formato observado, separado por puntos y no por punto y coma como en las tesis:
    'Duodécima Época. Pleno. Semanario Judicial de la Federación, Libro 11, Julio de 2026.'"""
    trozos = [t.strip().rstrip(".") for t in re.split(r"\.\s+", loc or "") if t.strip()]
    epoca = next((t for t in trozos if "poca" in t.lower()), "")
    organo = ""
    for t in trozos:
        if t is not epoca and "poca" not in t.lower():
            organo = t
            break
    if not organo:
        organo = NOMBRE_ORGANO[min(_rango_organo(loc or ""), len(NOMBRE_ORGANO) - 1)]
    fuente = trozos[-1] if len(trozos) > 2 else ""
    return epoca, organo, fuente


def _ejec_ordenar(docs: list[dict]) -> list[dict]:
    """Ordena por obligatoriedad: órgano primero, época más reciente después.

    Las ejecutorias no se dividen en jurisprudencia y aislada, así que ese escalón
    de la prelación no aplica; el resto es el mismo criterio que en las tesis."""
    def clave(par):
        i, d = par
        loc = _strip_html(d.get("localizacion") or "")
        return (_rango_organo(loc), -_numero_epoca(loc), i)

    return [d for _, d in sorted(enumerate(docs), key=clave)]


def _ejec_linea(d: dict) -> list[str]:
    """Cita de una ejecutoria. No hay rubro, así que la identidad la dan el tipo de
    asunto con su número, el promovente y el órgano que la resolvió."""
    loc = _strip_html(d.get("localizacion") or "")
    epoca, organo, fuente = _ejec_loc(loc)
    asunto = _strip_html(str(d.get("tipoAsuntoE") or d.get("tipoAsunto") or "")).rstrip(".")
    promovente = _strip_html(str(d.get("promovente") or "")).rstrip(".")
    lineas = [
        f"[{asunto or 'Asunto sin identificar'}], [{organo}], "
        f"[{('Promovente: ' + promovente) if promovente else 'Promovente no indicado'}], "
        f"[{fuente}], [{epoca}], [{d.get('ius')}]",
        f"{HOST}/detalle/ejecutoria/{d.get('ius')}",
    ]
    coincidencia = re.sub(r"\s+", " ", _strip_html(d.get("rubro") or "")).strip(" .…")
    if coincidencia:
        lineas.append(f"Coincidencia: …{coincidencia[:300]}…")
    lineas.append("")
    return lineas


def _sin_acentos_con_mapa(s: str) -> tuple[str, list[int]]:
    """Versión sin acentos y en minúsculas, con el índice original de cada carácter.

    El mapa hace falta porque quitar acentos cambia la longitud del texto y sin él
    los extractos saldrían corridos."""
    import unicodedata as _u
    salida, mapa = [], []
    for i, c in enumerate(s):
        for d in _u.normalize("NFD", c):
            if _u.category(d) != "Mn":
                salida.append(d.lower())
                mapa.append(i)
    return "".join(salida), mapa


def _ejec_coincidencias(texto: str, termino: str, maximo: int = 8) -> list[str]:
    """Extractos alrededor de cada aparición del término, sin distinguir acentos.

    Primero se ubican los tramos y solo después se recorta. Cuando el término
    aparece varias veces en párrafos vecinos —lo normal en una sentencia que trata
    justo de ese tema— los contextos de 600 caracteres se traslapan y devolvían
    ocho extractos que eran casi el mismo párrafo repetido. Los tramos que se
    tocan se funden en uno."""
    plano, mapa = _sin_acentos_con_mapa(texto)
    aguja, _ = _sin_acentos_con_mapa(termino)
    if not aguja:
        return []

    tramos: list[list[int]] = []
    desde = 0
    while len(tramos) < maximo:
        j = plano.find(aguja, desde)
        if j < 0:
            break
        fin_norm = min(j + len(aguja), len(mapa) - 1)
        ini = max(0, mapa[j] - EJEC_CONTEXTO)
        fin = min(len(texto), mapa[fin_norm] + EJEC_CONTEXTO)
        if tramos and ini <= tramos[-1][1]:
            tramos[-1][1] = max(tramos[-1][1], fin)
        else:
            tramos.append([ini, fin])
        desde = j + len(aguja)

    return [re.sub(r"\s+", " ", texto[a:b]).strip() for a, b in tramos]


def _ejec_partir(texto: str) -> list[str]:
    """Corta el texto en partes de tamaño manejable, respetando el fin de párrafo."""
    partes, i = [], 0
    while i < len(texto):
        fin = min(i + EJEC_TROZO, len(texto))
        if fin < len(texto):
            corte = texto.rfind("\n", i + int(EJEC_TROZO * 0.7), fin)
            if corte > i:
                fin = corte
        partes.append(texto[i:fin].strip())
        i = fin
    return partes or [""]


def _fragmento(texto: str, consulta: str, radio: int = 150) -> str:
    """Unas líneas alrededor de la primera aparición de la consulta, sin distinguir
    acentos. Si la frase completa no aparece, se prueba con su palabra más larga."""
    limpia = re.sub(r'["()]', " ", consulta or "").strip()
    candidatos = [limpia] + sorted((w for w in limpia.split() if len(w) > 4),
                                   key=len, reverse=True)
    plano, mapa = _sin_acentos_con_mapa(texto or "")
    for c in candidatos:
        aguja, _ = _sin_acentos_con_mapa(c)
        j = plano.find(aguja) if aguja else -1
        if j >= 0:
            a = max(0, mapa[j] - radio)
            b = min(len(texto), mapa[min(j + len(aguja), len(mapa) - 1)] + radio)
            return re.sub(r"\s+", " ", texto[a:b]).strip()
    return ""


async def _repo_ejecutorias_busqueda(consulta: str, epocas: list[str] | None,
                                     pagina: int, por_pagina: int) -> dict | None:
    """Una página de ejecutorias del Repositorio con la forma de sjf2, o None.

    El Repositorio devuelve el texto íntegro de cada sentencia en la búsqueda. Se
    usa para sacar el fragmento donde cayó la consulta —lo que sjf2 entrega en el
    rubro— y se suelta antes de llegar a la caché."""
    def aligerar(data):
        for r in (data.get("resultados") or []) if isinstance(data, dict) else []:
            r["_coincidencia"] = _fragmento(r.get("texto") or "", consulta)
            r["texto"] = ""
        return data

    try:
        res, total = await _repo_buscar("ejecutoria", consulta,
                                        repositorio_scjn.filtros_epocas(epocas),
                                        pagina, por_pagina, transformar=aligerar)
    except Exception:
        return None
    return {"documents": [repositorio_scjn.ejecutoria_a_sjf(r, r.get("_coincidencia", ""))
                          for r in res],
            "total": total}


@mcp.tool()
async def buscar_ejecutorias(
    consulta: str,
    epocas: list[str] | None = None,
    pagina: int = 1,
    por_pagina: int = 20,
    orden: str = "jerarquia",
    fuente: str = "local",
) -> str:
    """Busca resoluciones publicadas del SJF en el acervo permanente de Kriterius,
    sin red. Incluye sentencias y extractos, distinguidos en cada resultado.

    ÚSALA cuando el usuario pregunte por controversias constitucionales, acciones de
    inconstitucionalidad, declaratorias generales de inconstitucionalidad,
    contradicciones de criterios o, en general, por lo que resolvió una sentencia y no
    solo por el criterio que se extrajo de ella. Estos asuntos NO están en buscar_tesis:
    son colecciones distintas del Semanario.

    Args:
        consulta: Expresión de búsqueda. Usa comillas dobles para frases exactas,
            p. ej. '"interés legítimo"'. Busca en localización, rubro y texto.
        epocas: Filtro opcional de épocas: lista con valores de "5a" a "12a".
            Sin filtro busca en todas.
        pagina: Página de resultados (desde 1).
        por_pagina: Resultados por página (máx. recomendado 50).
        orden: "jerarquia" (default) ordena por obligatoriedad: órgano
            (Pleno > Salas > Plenos Regionales > Plenos de Circuito > TCC) y época
            más reciente. "fecha" respeta el orden nativo del SJF.
        fuente: "local" (default) consulta únicamente las Gacetas conservadas.
            "oficial" solicita expresamente los servicios externos de la SCJN.

    Returns:
        Asunto, órgano cuando consta, alcance del texto, páginas y PDF oficial.
        En local devuelve un identificador gaceta-ejec-...: pásalo a ver_ejecutoria.
        No confundirlo con un registro digital IUS ni asumir cobertura exhaustiva.
    """
    if fuente not in ('local','oficial'):
        return 'fuente debe ser local u oficial.'
    if fuente=='local':
        rows,total=ejecutorias_local.buscar(consulta,epocas,pagina,por_pagina,orden)
        return ejecutorias_local.formatear_busqueda(rows,total,consulta,max(1,pagina))
    body = _search_body(consulta, epocas, False)
    page, size = max(pagina, 1) - 1, min(max(por_pagina, 1), 50)
    aviso_repo = ""
    try:
        data = await _ejec_fetch(f"/ejecutorias?page={page}&size={size}", method="POST", json_body=body)
    except Exception as e:
        data = await _repo_ejecutorias_busqueda(consulta, epocas, max(pagina, 1), size)
        if data is None:
            if isinstance(e, (_BloqueoWAF, _PausaFuente, _CupoAgotado)):
                return str(e)
            raise
        aviso_repo = _aviso_repositorio(_motivo_sjf(e), busqueda=True)

    if data and "documents" not in data and "total" not in data:
        claves = ", ".join(list(data.keys())[:8])
        return (f"El API de ejecutorias respondió con una estructura distinta a la esperada "
                f"(claves recibidas: {claves}). El API probablemente cambió; ejecuta "
                f"diagnosticar_conector y, si persiste, el conector necesita re-mapearse.")
    data = data or {}
    docs = data.get("documents") or []
    total = data.get("total", 0)

    if not docs:
        return ((aviso_repo + "\n\n") if aviso_repo else "") + (
            f"Sin ejecutorias para '{consulta}' (total en el sistema: {total}). "
            f"Prueba una expresión más general, o busca el criterio en buscar_tesis.")

    if orden == "jerarquia":
        docs = _ejec_ordenar(docs)

    lineas = [
        f"EJECUTORIAS Y PRECEDENTES DEL SJF — '{consulta}'",
        *([aviso_repo] if aviso_repo else []),
        f"Total: {_total_repo(total) if aviso_repo else f'{total} resultados'}. "
        f"Página {pagina} ({len(docs)} mostrados).",
        "Colección de sentencias completas: incluye controversias constitucionales, "
        "acciones de inconstitucionalidad, declaratorias generales y contradicciones de criterios.",
        "Formato: [ASUNTO Y NÚMERO], [Órgano], [Promovente], [Fuente], [Época], "
        "[No. de Registro] + link directo (inclúyelo SIEMPRE al citar).",
        ("Orden: jerarquía de obligatoriedad (órgano → época más reciente)."
         if orden == "jerarquia" else "Orden: nativo del SJF por publicación."),
        "",
    ]
    for d in docs:
        lineas.extend(_ejec_linea(d))
    lineas.append("Para leer una sentencia: ver_ejecutoria(registro_digital). "
                  "Son textos largos, así que se entregan por partes o por coincidencia "
                  "(ver_ejecutoria(registro, buscar_en_texto='...')).")
    return "\n".join(lineas)


@mcp.tool()
async def ver_ejecutoria(
    registro_digital: int | str,
    buscar_en_texto: str | None = None,
    parte: int = 1,
    fuente: str = "local",
) -> str:
    """Lee una resolución publicada desde el acervo permanente, sin red por defecto.

    Una sentencia puede pasar de 180 mil caracteres, así que nunca se devuelve entera:
    siempre llegan los datos de identificación y los criterios que la sentencia dejó, y
    del cuerpo llega o la parte que pidas o los fragmentos donde aparece un término.

    Args:
        registro_digital: Identificador local gaceta-ejec-... devuelto por buscar_ejecutorias,
            o asunto y expediente (p. ej. 'ADR 6897/2025'). Un IUS numérico se resuelve
            localmente solo si está documentado, nunca se infiere. Si hay varias
            versiones/órganos devuelve opciones para elegir el identificador exacto.
        buscar_en_texto: Si lo indicas, en vez de una parte del texto devuelve los
            fragmentos donde aparece esa expresión, con su contexto. Ignora acentos.
            Es la forma más rápida de encontrar lo que dijo la sentencia sobre un punto.
        parte: Parte del texto a devolver cuando no se busca un término (desde 1).
            La respuesta indica cuántas partes tiene la sentencia.
        fuente: "local" (default) no contacta la SCJN. "oficial" usa un IUS numérico
            para consultar expresamente los servicios externos.

    Returns:
        Identificación del asunto, criterios que dejó, tesis derivadas y el fragmento
        de texto solicitado, con el link oficial.
    """
    if fuente not in ('local','oficial'):
        return 'fuente debe ser local u oficial.'
    if fuente=='local':
        rows=ejecutorias_local.obtener(registro_digital,texto=False)
        if len(rows)==1:
            return ejecutorias_local.formatear_detalle(rows[0],parte,buscar_en_texto)
        if len(rows)>1:
            return ('Hay varias publicaciones u órganos para ese expediente. Elige su identificador local.\n\n'
                    + '\n\n'.join(ejecutorias_local.referencia(d) for d in rows[:20]))
        return (ejecutorias_local.cobertura()+
                '\nNo consta ese identificador o expediente en el acervo local. '
                'Usa buscar_ejecutorias para localizarlo por tema o expediente. '
                'No se hicieron consultas externas ni se infirió un IUS. '
                'La consulta oficial, si se solicita, requiere un IUS y fuente="oficial".')
    if not str(registro_digital).isdigit():
        return 'La consulta oficial requiere un registro digital IUS numérico.'
    # Mismo enredo que en las tesis, y peor: el valor equivocado de isSemanal devuelve
    # 404 en unos registros y 500 en otros, así que se prueban los dos sin confiar en
    # el código de error.
    d, fallos, bloqueo, origen = None, [], None, ""
    for semanal in ("true", "false"):
        try:
            data = await _ejec_fetch(
                f"/ejecutorias/{registro_digital}?isSemanal={semanal}&hostName={HOST}")
            if data and (data.get("texto") or data.get("rubro") or data.get("tipoAsunto")):
                d = data
                break
        except (_BloqueoWAF, _PausaFuente, _CupoAgotado) as e:
            bloqueo = e
            break
        except Exception as e:
            fallos.append(f"isSemanal={semanal}: {e}")
    if not d:
        # Segunda puerta: idEjecutoria en el Repositorio es el mismo registro de sjf2.
        try:
            r = await _repo_documento("ejecutoria", registro_digital)
        except Exception as e:
            r = None
            fallos.append(f"Repositorio de la SCJN: {_motivo_respaldo(e)}")
        if r and (r.get("texto") or r.get("rubro") or r.get("asunto")):
            d = repositorio_scjn.ejecutoria_a_sjf(r)
            origen = _aviso_repositorio(_motivo_sjf(bloqueo))
    if not d and bloqueo:
        return str(bloqueo)
    if not d:
        detalle = (" Detalle → " + " | ".join(fallos) + ".") if fallos else ""
        return (f"No se encontró la ejecutoria con registro digital {registro_digital} "
                f"(se intentó como sentencia del Semanario en curso, como histórica y en el "
                f"Repositorio de la SCJN).{detalle} "
                f"Verifica el registro o consúltala en {HOST}/detalle/ejecutoria/{registro_digital}")

    asunto = _strip_html(str(d.get("tipoAsunto") or d.get("tipoAsuntoE") or "")).rstrip(".")
    organo = d.get("instancia") or SALAS_EJEC.get(str(d.get("sala") or ""), "")
    volumen = _strip_html(str(d.get("volumen") or ""))
    partes_out = [
        f"EJECUTORIA — registro digital {d.get('ius') or registro_digital}",
        f"Asunto: {asunto or '—'}",
        f"Órgano: {organo or '—'} | Época: {d.get('epoca') or '—'}",
    ]
    if d.get("promovente"):
        partes_out.append(f"Promovente: {_strip_html(str(d['promovente']))}")
    if d.get("fuente") or volumen:
        partes_out.append(f"Fuente: {_strip_html(str(d.get('fuente') or ''))}"
                          + (f", {volumen}" if volumen else ""))
    if d.get("textoPublicacion"):
        pub = re.sub(r"\s+", " ", _strip_html(str(d["textoPublicacion"]))).strip()
        if pub:
            partes_out.append(f"Publicación: {pub}")

    criterios = _strip_html(d.get("rubro") or "").strip()
    if criterios:
        recorte = criterios[:EJEC_MAX_CRITERIOS]
        partes_out += ["", "CRITERIOS QUE DEJÓ ESTA SENTENCIA:", recorte]
        if len(criterios) > EJEC_MAX_CRITERIOS:
            partes_out.append(f"[…recortado: {len(criterios)} caracteres de criterios en total]")

    tesis = [t for t in (d.get("tesis") or []) if t]
    if tesis:
        partes_out += ["", "TESIS DERIVADAS (usa ver_tesis para el texto de cada una): "
                       + ", ".join(str(t) for t in tesis)]

    texto = _strip_html(d.get("texto") or "")
    if not texto:
        partes_out += ["", "El API no devolvió el cuerpo de la sentencia. "
                       f"Consúltala en {HOST}/detalle/ejecutoria/{d.get('ius') or registro_digital}"]
    elif buscar_en_texto:
        extractos = _ejec_coincidencias(texto, buscar_en_texto)
        if extractos:
            partes_out += ["", f"COINCIDENCIAS DE '{buscar_en_texto}' "
                           f"({len(extractos)} mostradas, texto de {len(texto):,} caracteres):"]
            for n, e in enumerate(extractos, 1):
                partes_out += ["", f"[{n}] …{e}…"]
            partes_out.append("")
            partes_out.append("Para leer la sentencia corrida usa ver_ejecutoria(registro, fuente='oficial', parte=N).")
        else:
            trozos = _ejec_partir(texto)
            partes_out += ["", f"La expresión '{buscar_en_texto}' no aparece en el cuerpo de la "
                           f"sentencia ({len(texto):,} caracteres). Puede estar en los criterios "
                           f"de arriba, o con otra redacción. El texto tiene {len(trozos)} partes: "
                           f"ver_ejecutoria({registro_digital}, fuente='oficial', parte=1)."]
    else:
        trozos = _ejec_partir(texto)
        n = min(max(parte, 1), len(trozos))
        partes_out += ["", f"TEXTO — parte {n} de {len(trozos)} ({len(texto):,} caracteres en total):",
                       trozos[n - 1]]
        if len(trozos) > 1:
            siguiente = (f" Siguiente: ver_ejecutoria({registro_digital}, fuente='oficial', parte={n + 1})."
                         if n < len(trozos) else " Es la última parte.")
            partes_out.append("")
            partes_out.append(f"[Parte {n} de {len(trozos)}.{siguiente} Para ir directo a un punto: "
                              f"ver_ejecutoria({registro_digital}, fuente='oficial', buscar_en_texto='...')]")

    partes_out += ["", f"Fuente: {HOST}/detalle/ejecutoria/{d.get('ius') or registro_digital}"]
    if d.get("huellaDigital"):
        partes_out.append(f"Huella digital (SHA-256): {d['huellaDigital']}")
    if origen:
        partes_out.append(origen)
    return "\n".join(partes_out)


# ---- SIJ: las sentencias de la Suprema Corte (Repositorio de la SCJN) ----
#
# El Sistema de Informática Jurídica tiene una ficha por cada asunto que resolvió la
# SCJN —106 mil—, se haya publicado o no en el Semanario: expediente, ponente, fecha,
# tema, resolutivos, votación y el enlace al documento Word de la versión pública.
# Ninguna otra fuente del conector tiene esto. El texto de la sentencia vive en ese
# Word, en www2.scjn.gob.mx, que sí exige el reto de navegador de Imperva; el conector
# da el enlace y no intenta leerlo.

def _repo_no_contesto(e: Exception) -> str:
    if isinstance(e, _ConsultaNoInterpretable):
        return f"No se buscó: {e}."
    if isinstance(e, _BloqueoWAF):
        motivo = (f"el cortafuegos de la SCJN (Imperva) rechazó la petición desde la "
                  f"dirección de este servidor ({_motivo_sjf(e).split('(', 1)[1]}")
    else:
        motivo = _motivo_respaldo(e)
    return (f"El Repositorio de la SCJN no atendió la consulta de sentencias: {motivo}. "
            f"No es un error de la consulta. Reintenta en unos minutos o consulta directo "
            f"en {repositorio_scjn.SITIO_SIJ}")


@mcp.tool()
async def buscar_sentencias_scjn(
    consulta: str,
    tipo_asunto: str | None = None,
    organo: str | None = None,
    anio: int | None = None,
    pagina: int = 1,
    por_pagina: int = 20,
) -> str:
    """Busca sentencias de la Suprema Corte en su Sistema de Informática Jurídica (SIJ):
    la ficha de cada asunto que ha resuelto la SCJN, publicado o no en el Semanario.

    ÚSALA cuando el usuario pregunte qué resolvió la Corte en un expediente concreto
    ("amparo en revisión 93/2026"), quién fue el ponente, cuándo se resolvió o cómo se
    votó. Cada ficha trae expediente, órgano, ponente, fecha, tema, resolutivos,
    votación y el enlace al documento de la sentencia. Para leer el razonamiento de una
    sentencia publicada usa buscar_ejecutorias y ver_ejecutoria; para los criterios
    que dejó, buscar_tesis.

    Args:
        consulta: Número de expediente, tema o palabras de los resolutivos. Acepta el
            asunto completo —"amparo en revisión 93/2026" o "AR 93/2026"—: el tipo de
            asunto se separa solo y se usa como filtro.
        tipo_asunto: Filtro opcional, p. ej. "amparo directo en revisión", "acción de
            inconstitucionalidad", "controversia constitucional", o sus siglas
            (AR, ADR, AD, AI, CC, CT).
        organo: Filtro opcional: "Pleno", "Primera Sala" o "Segunda Sala".
        anio: Filtro opcional: año del asunto.
        pagina: Página de resultados (desde 1).
        por_pagina: Resultados por página (máx. 50).

    Returns:
        Fichas con expediente, órgano, ponente, fecha de resolución, tema, extracto de
        los resolutivos, id SIJ y enlace al documento. Usa ver_sentencia_scjn(id_sij)
        para la ficha completa.
    """
    size = min(max(por_pagina, 1), 50)
    q, tipos, nota = repositorio_scjn.armar_consulta_sentencias(consulta, tipo_asunto)
    notas: list[str] = [nota] if nota else []

    filtros: dict = {}
    if tipos:
        filtros["tipoAsunto"] = tipos
    if organo:
        organos = repositorio_scjn.resolver_organo(organo)
        if organos:
            filtros["pertenencia"] = organos
        else:
            notas.append(f"No reconocí el órgano '{organo}' (usa Pleno, Primera Sala o "
                         f"Segunda Sala); se buscó sin ese filtro.")
    if anio:
        filtros["anio"] = [str(anio)]

    try:
        res, total = await _repo_buscar("engroses", q, filtros, max(pagina, 1), size)
    except Exception as e:
        return _repo_no_contesto(e)

    filtros_txt = "; ".join(
        f"{nombre}: {', '.join(v)}" for nombre, v in (
            ("tipo de asunto", filtros.get("tipoAsunto")), ("órgano", filtros.get("pertenencia")),
            ("año", filtros.get("anio"))) if v)
    if not res:
        return "\n".join(notas + [
            f"Sin sentencias de la SCJN para '{consulta}'"
            + (f" con {filtros_txt}" if filtros_txt else "") + ". Prueba sin filtros, con "
            f"otra redacción, o busca el criterio en buscar_tesis."])

    etiqueta = tipos[0].capitalize() if len(tipos) == 1 else ""
    lineas = [
        f"SENTENCIAS DE LA SCJN — Sistema de Informática Jurídica — '{consulta}'",
        f"Total: {_total_repo(total)}. Página {max(pagina, 1)} ({len(res)} mostradas)."
        + (f" Filtros: {filtros_txt}." if filtros_txt else ""),
        *notas,
        "Formato: [ASUNTO Y EXPEDIENTE], [Órgano], [Ponente], [Fecha de resolución], "
        "[Id SIJ] + tema, resolutivos y enlace al documento.",
        "",
    ]
    for r in res:
        lineas.extend(repositorio_scjn.linea_sentencia(r, etiqueta))
    lineas += [
        "Para la ficha completa (resolutivos íntegros y votación): ver_sentencia_scjn(id_sij).",
        f"Fuente: Repositorio de la SCJN, Sistema de Informática Jurídica "
        f"({repositorio_scjn.SITIO_SIJ}).",
    ]
    return "\n".join(lineas)


@mcp.tool()
async def ver_sentencia_scjn(id_sij: int) -> str:
    """Ficha completa de una sentencia de la SCJN en el Sistema de Informática Jurídica.

    Args:
        id_sij: El id SIJ que da buscar_sentencias_scjn, p. ej. 236500. No es el número
            de expediente ni el registro digital del Semanario.

    Returns:
        Expediente, órganos, ponente, fecha de resolución, tema, tribunal de origen,
        resolutivos íntegros, votación, enlace al documento de la sentencia y su huella
        digital (SHA-256).
    """
    try:
        r = await _repo_documento("engroses", id_sij)
    except Exception as e:
        return _repo_no_contesto(e)
    if not r or not (r.get("expediente") or r.get("resolucion")):
        return (f"No existe una sentencia con id SIJ {id_sij}. El id SIJ es el que "
                f"devuelve buscar_sentencias_scjn, no el número de expediente: busca "
                f"primero el asunto, p. ej. buscar_sentencias_scjn(\"amparo en revisión "
                f"93/2026\").")
    return repositorio_scjn.formatear_sentencia(r, id_sij)


# ---- TFJA: Sistema General de Consulta de Tesis y Jurisprudencias ----

TFJA = "https://www.tfja.gob.mx"
TFJA_BUSQUEDA = f"{TFJA}/cesmdfa/sctj/sctj-busqueda/"
TFJA_RESULTADOS = f"{TFJA}/cesmdfa/sctj/busqueda-resultados/"
TFJA_DETALLE = f"{TFJA}/cesmdfa/sctj/detalle-tesis/"

# Épocas del TFJA: 1 (1937-1978) … 9 (2022 a la fecha)
TFJA_EPOCAS_ROMANOS = {"I": "1a", "II": "2a", "III": "3a", "IV": "4a", "V": "5a",
                       "VI": "6a", "VII": "7a", "VIII": "8a", "IX": "9a"}

TFJA_HEADERS = {
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "es-MX,es;q=0.9",
    "Origin": TFJA,
    "Referer": TFJA_BUSQUEDA,
    "User-Agent": HEADERS["User-Agent"],
}


async def _tfja_post_directo(client: httpx.AsyncClient, url: str, data: list[tuple[str, str]]) -> str:
    from urllib.parse import urlencode
    r = await client.post(url, content=urlencode(data).encode(),
                          headers={"Content-Type": "application/x-www-form-urlencoded"})
    r.raise_for_status()
    return r.text


async def _tfja_post(client: httpx.AsyncClient, url: str, data: list[tuple[str, str]]) -> str:
    """Con caché y freno. El token CSRF cambia en cada sesión, así que se excluye
    de la clave: lo que identifica a la consulta son los campos del formulario."""
    sin_token = [(k, v) for k, v in data if k != "csrfmiddlewaretoken"]
    return await _traer(
        "tfja",
        lambda: _tfja_post_directo(client, url, data),
        clave=_clave("tfja", url, sorted(sin_token)),
        ttl=TTL["tfja"],
    )


async def _tfja_token(client: httpx.AsyncClient) -> str:
    """GET a la búsqueda; el cookie jar del cliente conserva cookies de todos los saltos."""
    r = await client.get(TFJA_BUSQUEDA)
    r.raise_for_status()
    m = re.search(r"name=[\"']csrfmiddlewaretoken[\"'][^>]*value=[\"']([^\"']+)[\"']", r.text)
    if not m:
        raise RuntimeError("No se encontró el token CSRF del TFJA")
    return m.group(1)


def _tfja_celdas(row_html: str) -> list[str]:
    return [re.sub(r"\s+", " ", _strip_html(c)).strip()
            for c in re.findall(r"<td[^>]*>([\s\S]*?)</td>", row_html, flags=re.I)]


@mcp.tool()
async def buscar_tesis_tfja(
    rubro: str = "",
    texto: str = "",
    materia: str = "",
    precedente: str = "",
    clave: str = "",
    referencia: str = "",
    epocas: list[str] | None = None,
    solo_jurisprudencia: bool = False,
    modo: str = "palabras",
    pagina: int = 1,
) -> str:
    """Busca tesis, precedentes y jurisprudencia del Tribunal Federal de Justicia
    Administrativa (TFJA). Materia fiscal y administrativa.

    Args:
        rubro: Palabras o frase a buscar en el rubro.
        texto: Palabras o frase a buscar en el texto del criterio.
        materia: Materia u ordenamiento, p. ej. 'LEY DEL IMPUESTO SOBRE LA RENTA'.
        precedente: Búsqueda dentro del precedente.
        clave: Clave de tesis, p. ej. 'IX-P-SS-522'.
        referencia: Búsqueda en la referencia de publicación (R.T.F.J.A.).
        epocas: Épocas del TFJA, "1a" a "9a" (9a = 2022 a la fecha). Sin filtro, todas.
        solo_jurisprudencia: Si True, solo jurisprudencias.
        modo: "palabras" o "frase". Default: palabras.
        pagina: Página de resultados (10 por página), desde 1.

    Returns:
        [RUBRO], [Órgano], [Jurisprudencia/Precedente], [Clave], [Época], [Identificador].
        Usa ver_tesis_tfja(identificador) para el texto íntegro.
    """
    if not any([rubro, texto, materia, precedente, clave, referencia]):
        return ("Indica al menos un criterio de búsqueda "
                "(rubro, texto, materia, precedente, clave o referencia).")

    eps = ["1", "2", "3", "4", "5", "6", "7", "8", "9"]
    if epocas:
        eps = [e.lower().rstrip("a").strip() for e in epocas]
        eps = [e for e in eps if re.fullmatch(r"[1-9]", e)] or ["9"]

    por_palabras = modo != "frase"
    data: list[tuple[str, str]] = []
    for e in eps:
        data.append(("checkSelectEg", e))
    if solo_jurisprudencia:
        data.append(("jurisprudencias", "jurisprudencias"))
    # Peculiaridad del TFJA: modo "palabras" en un campo VACÍO anula los resultados.
    data += [
        ("rubro", rubro),
        ("rubroRadioEg", "rubroPalabras" if (rubro and por_palabras) else "rubroFrase"),
        ("texto", texto),
        ("textoRadioEg", "textoPalabras" if (texto and por_palabras) else "textoFrase"),
        ("materia", materia), ("precedente", precedente), ("cve_tesis", clave),
        ("sala_pleno", ""), ("referencia", referencia),
    ]
    if pagina > 1:
        data += [("cbp", "current"), ("current", str(pagina)),
                 ("input-pagina-siguiente", str(pagina + 1)),
                 ("input-pagina-ultimo", "9999")]

    async with httpx.AsyncClient(headers=TFJA_HEADERS, timeout=30, follow_redirects=True) as client:
        token = await _tfja_token(client)
        html_resp = await _tfja_post(client, TFJA_RESULTADOS, [("csrfmiddlewaretoken", token)] + data)

    pag = re.search(r"(\d+)\s+de\s+(\d+)", _strip_html(html_resp))
    total_paginas = pag.group(2) if pag else "1"
    # El HTML del TFJA no incluye <tbody>; tomar la tabla completa como respaldo
    m = re.search(r"<tbody[^>]*>([\s\S]*?)</tbody>", html_resp, flags=re.I) \
        or re.search(r"<table[^>]*>([\s\S]*?)</table>", html_resp, flags=re.I)
    filas = []
    if m:
        for row in re.split(r"<tr[^>]*>", m.group(1), flags=re.I)[1:]:
            c = _tfja_celdas(row)
            if len(c) >= 6:
                filas.append(c)

    if not filas:
        return "Sin resultados en el TFJA con esos criterios."

    lineas = [
        f"TFJA — Página {pagina} de {total_paginas} "
        f"({len(filas)} resultados en esta página, 10 por página).",
        "Formato: [RUBRO], [Órgano], [Jurisprudencia/Precedente], [Clave], "
        "[Época], [No. de Registro (Identificador)]", "",
    ]
    for c in filas:
        # Columnas: Materia | Identificador | Clave | Rubro | Referencia | Sala/Pleno
        _, ident_raw, cve, rub, _, sala = c[:6]
        ident = (re.search(r"\d+", ident_raw) or [ident_raw]).group(0) \
            if re.search(r"\d+", ident_raw) else ident_raw
        if len(ident) % 2 == 0 and ident[: len(ident) // 2] == ident[len(ident) // 2:]:
            ident = ident[: len(ident) // 2]
        es_j = bool(re.search(r"-J-", cve, flags=re.I))
        rom = (re.match(r"^([IVX]+)-", cve) or [None, None])[1]
        epoca = f"{TFJA_EPOCAS_ROMANOS[rom]} Época TFJA" if rom in TFJA_EPOCAS_ROMANOS else ""
        lineas.append(f"[{rub}], [{sala}], [{'Jurisprudencia' if es_j else 'Precedente'}], "
                      f"[{cve}], [{epoca}], [{ident}]")
        lineas.append(f"Consulta oficial: {TFJA_BUSQUEDA} (buscar por clave {cve})")
        lineas.append("")
    lineas.append("Para el texto completo: ver_tesis_tfja(identificador). Al citar, incluye la "
                  "liga de consulta oficial (el TFJA no tiene URL directa por tesis; "
                  "se localiza con la clave).")
    return "\n".join(lineas)


@mcp.tool()
async def ver_tesis_tfja(identificador: int) -> str:
    """Obtiene el texto íntegro de una tesis o jurisprudencia del TFJA por su
    identificador (el número devuelto por buscar_tesis_tfja).

    Args:
        identificador: Identificador del TFJA, p. ej. 48235.

    Returns:
        Rubro, texto, precedente y referencia de publicación (R.T.F.J.A.).
    """
    data: list[tuple[str, str]] = []
    # El TFJA exige valores repetidos, no lista separada por comas
    for e in "123456789":
        data.append(("detalle_checkSelectEg", e))
    for k in ["detalle_materia", "detalle_cve_tesis", "detalle_rubro", "detalle_precedente",
              "detalle_referencia", "detalle_sala_pleno", "detalle_texto"]:
        data.append((k, ""))
    data += [("detalle_jurisprudencias", "None"),
             ("detalle_identificador", str(identificador)),
             ("rubroRadioEg", "rubroPalabras"), ("textoRadioEg", "textoFrase")]

    async with httpx.AsyncClient(headers=TFJA_HEADERS, timeout=30, follow_redirects=True) as client:
        token = await _tfja_token(client)
        html_resp = await _tfja_post(client, TFJA_DETALLE, [("csrfmiddlewaretoken", token)] + data)

    texto = re.sub(r"[ \t]+", " ", _strip_html(html_resp))
    texto = texto.replace("Se ha copiado correctamente el texto", "")
    texto = re.sub(r"\bCerrar\b", "", texto)
    ini = texto.find("TESIS SELECCIONADA, NIVEL DE DETALLE")
    if ini >= 0:
        texto = texto[ini + len("TESIS SELECCIONADA, NIVEL DE DETALLE"):]
    for marca in ["Centro de Estudios Superiores", "TFJA. 20", "Director General"]:
        fin = texto.find(marca)
        if fin > 0:
            texto = texto[:fin]
    # Recortar controles de interfaz al final del detalle
    for marca in ["Ver sentencia relacionada", "Ver acuerdo relacionado",
                  "Regresar al listado anterior", "Regresar al menú principal",
                  "Imprimir", "Copiar texto"]:
        fin = texto.find(marca)
        if fin > 200:
            texto = texto[:fin]
    texto = re.sub(r"\n{3,}", "\n\n", texto).strip()
    if not texto:
        return f"No se encontró la tesis del TFJA con identificador {identificador}."
    return (f"Registro (Identificador TFJA): {identificador}\n\n{texto}\n\n"
            f"Fuente: {TFJA_BUSQUEDA} (consulta por identificador {identificador})")


# ---- DOF: Diario Oficial de la Federación ----

import asyncio
import unicodedata
from datetime import date, datetime, timedelta

DOF = "https://www.dof.gob.mx"
SIDOF = "https://sidof.segob.gob.mx"  # espejo oficial SEGOB (TLS válido)
DOF_HEADERS = {
    "Accept": "text/html,application/xhtml+xml",
    "Accept-Language": "es-MX,es;q=0.9",
    "User-Agent": HEADERS["User-Agent"],
}
DOF_MAX_DIAS = 20
DOF_CONCURRENCIA = 6
DOF_PRESUPUESTO_S = 32


def _normalizar(s: str) -> str:
    t = _strip_html(str(s or ""))
    t = unicodedata.normalize("NFD", t)
    return "".join(c for c in t if unicodedata.category(c) != "Mn").lower()


def _ddmmyyyy(d: date) -> str:
    return d.strftime("%d/%m/%Y")


def _parse_fecha_mx(s: str) -> date | None:
    m = re.search(r"(\d{2})[/\-](\d{2})[/\-](\d{4})", str(s))
    if not m:
        return None
    try:
        return date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
    except ValueError:
        return None


async def _dof_indice_dia(client: httpx.AsyncClient, fecha: str, edicion: str = "MAT") -> list[dict]:
    """Índice de un día, con caché. La edición de hoy todavía puede crecer, así que
    se guarda una hora; la de días pasados ya quedó cerrada y dura un mes."""
    d0 = _parse_fecha_mx(fecha)
    ttl = TTL["dof_hoy"] if (d0 and d0 >= date.today()) else TTL["dof_pasado"]
    return await _traer(
        "dof",
        lambda: _dof_indice_dia_directo(client, fecha, edicion),
        clave=_clave("dof_indice", fecha, edicion),
        ttl=ttl,
    )


async def _dof_indice_dia_directo(client: httpx.AsyncClient, fecha: str, edicion: str = "MAT") -> list[dict]:
    """Cada nota aparece varias veces (título + iconos PDF/DOC); se conserva el
    texto más largo por código, que es el título real."""
    d = _parse_fecha_mx(fecha)
    if not d:
        raise RuntimeError(f"Fecha inválida '{fecha}': usa DD/MM/AAAA")
    edic = f"&edicion={edicion}" if edicion in ("VES", "EXT") else ""
    qs = f"index_113.php?year={d.year}&month={d.month:02d}&day={d.day:02d}{edic}"
    fecha_guiones = f"{d.day:02d}-{d.month:02d}-{d.year}"
    # El espejo de SEGOB va primero: dof.gob.mx tiene la cadena de certificados
    # incompleta y los clientes estrictos la rechazan.
    html_txt, via = "", ""
    errores = []
    for cand in (f"{SIDOF}/welcome/{fecha_guiones}", f"{DOF}/{qs}", f"https://dof.gob.mx/{qs}"):
        try:
            r = await client.get(cand)
            r.raise_for_status()
            if len(r.text) > 200:
                html_txt, via = r.text, cand
                break
        except Exception as e:
            errores.append(f"{cand.split('/')[2]}: {type(e).__name__}")
    if not html_txt:
        raise RuntimeError("no se pudo alcanzar el DOF por ninguna vía → " + "; ".join(errores))

    por_codigo: dict[str, dict] = {}

    def guardar(codigo: str, titulo_raw: str, fecha_nota: str) -> None:
        t = re.sub(r"^\d+\.-\s*", "", re.sub(r"\s+", " ", _strip_html(titulo_raw)).strip())
        prev = por_codigo.get(codigo)
        if prev is None or len(t) > len(prev["titulo"]):
            por_codigo[codigo] = {"codigo": codigo, "fecha": fecha_nota, "titulo": t}

    if "sidof" in via:
        # Las notas del día llevan class="sumario-nota"; los otros enlaces /notas/
        # son bloques fijos del portal (lo más consultado, etc.).
        pats = [
            r"""<a[^>]*class=["'][^"']*sumario-nota[^"']*["'][^>]*href=["'][^"']*/notas/(\d{6,8})[^"']*["'][^>]*>([\s\S]{0,500}?)</a>""",
            r"""<a[^>]*href=["'][^"']*/notas/(\d{6,8})[^"']*["'][^>]*class=["'][^"']*sumario-nota[^"']*["'][^>]*>([\s\S]{0,500}?)</a>""",
        ]
        for pat in pats:
            for m in re.finditer(pat, html_txt, flags=re.I):
                guardar(m.group(1), m.group(2), _ddmmyyyy(d))
    else:
        for m in re.finditer(
            r"""<a[^>]*href=["'][^"']*nota_detalle[^"']*codigo=(\d+)[^"']*["'][^>]*>([\s\S]{0,600}?)</a>""",
            html_txt, flags=re.I,
        ):
            fm = re.search(r"fecha=([\d/]+)", m.group(0))
            guardar(m.group(1), m.group(2), fm.group(1) if fm else _ddmmyyyy(d))
    return [n for n in por_codigo.values() if len(n["titulo"]) >= 8]


def _dof_dias_habiles(desde: str, hasta: str) -> list[str]:
    d_ini, d_fin = _parse_fecha_mx(desde), _parse_fecha_mx(hasta)
    if not d_ini or not d_fin:
        raise RuntimeError("Fechas inválidas: usa DD/MM/AAAA")
    if d_fin < d_ini:
        raise RuntimeError("El rango de fechas está invertido")
    dias, d = [], d_fin
    while d >= d_ini:
        if d.weekday() < 5:
            dias.append(_ddmmyyyy(d))
        d -= timedelta(days=1)
    return dias


async def _dof_descargar_rango(desde: str, hasta: str, edicion: str = "MAT") -> dict:
    """Descarga los índices del rango UNA sola vez, en lotes paralelos y con presupuesto."""
    dias = _dof_dias_habiles(desde, hasta)
    aviso = ""
    if len(dias) > DOF_MAX_DIAS:
        aviso = (f"El rango tenía {len(dias)} días hábiles; se consultaron los {DOF_MAX_DIAS} más "
                 f"recientes (tope para no sobrecargar el DOF ni exceder el tiempo de espera).")
        dias = dias[:DOF_MAX_DIAS]

    t0 = datetime.now()
    por_dia: list[dict] = []
    async with httpx.AsyncClient(headers=DOF_HEADERS, timeout=15, follow_redirects=True) as client:
        for i in range(0, len(dias), DOF_CONCURRENCIA):
            if (datetime.now() - t0).total_seconds() > DOF_PRESUPUESTO_S:
                aviso = (aviso + " " if aviso else "") + (
                    f"Se alcanzó el presupuesto de tiempo tras {len(por_dia)} día(s); "
                    f"acota el rango para una revisión completa.")
                break
            lote = dias[i:i + DOF_CONCURRENCIA]

            async def uno(f: str) -> dict:
                try:
                    return {"fecha": f, "notas": await _dof_indice_dia(client, f, edicion)}
                except Exception:
                    return {"fecha": f, "notas": []}

            por_dia.extend(await asyncio.gather(*[uno(f) for f in lote]))
    return {"por_dia": por_dia, "dias_consultados": len(por_dia), "aviso": aviso}


def _dof_casa_termino(texto_norm: str, termino: str) -> bool:
    """Coincidencia por inicio de palabra: 'convenio' casa con 'convenios',
    pero 'nada' NO casa dentro de 'denominadas'."""
    return re.search(rf"(?:^|[^a-z0-9áéíóúñ]){re.escape(termino)}", texto_norm, flags=re.I) is not None


def _dof_coincide(titulo: str, terminos: list[str], modo: str = "todas") -> bool:
    if not terminos:
        return True
    t = _normalizar(titulo)
    f = any if modo == "alguna" else all
    return f(_dof_casa_termino(t, x) for x in terminos)


def _dof_formatear(resultados: list[dict], encabezado: str, extra: str = "") -> str:
    if not resultados:
        return encabezado + "\nSin coincidencias." + (("\n" + extra) if extra else "")
    lineas = [encabezado,
              "Formato: [TÍTULO], [Fecha de publicación], [Código] + link directo "
              "(inclúyelo SIEMPRE al citar).", ""]
    for n in resultados:
        lineas.append(f"[{n['titulo']}], [{n['fecha']}], [{n['codigo']}]")
        lineas.append(f"{DOF}/nota_detalle.php?codigo={n['codigo']}&fecha={n['fecha']}")
        lineas.append("")
    if extra:
        lineas.append(extra)
    lineas.append("Para el texto íntegro: ver_nota_dof(codigo, fecha).")
    return "\n".join(lineas)


@mcp.tool()
async def buscar_dof(
    texto: str = "",
    desde: str | None = None,
    hasta: str | None = None,
    dias: int = 7,
    modo: str = "todas",
    edicion: str = "MAT",
    limite: int = 40,
) -> str:
    """Busca publicaciones del Diario Oficial de la Federación (DOF) por palabras del TÍTULO
    en un rango de fechas. Recorre el índice oficial (el DOF publica en días hábiles).

    Args:
        texto: Palabras a buscar en el título. Vacío = todas las publicaciones del rango.
        desde: Fecha inicial DD/MM/AAAA. Si se omite se usa 'dias'.
        hasta: Fecha final DD/MM/AAAA. Si se omite se usa 'dias'.
        dias: Días hacia atrás desde hoy si no das rango. Default 7.
        modo: "todas" (todas las palabras) o "alguna". Default todas.
        edicion: "MAT" (matutina, default), "VES" o "EXT".
        limite: Máximo de resultados. Default 40.

    Returns:
        [TÍTULO], [Fecha], [Código] + link directo. Al citar incluye SIEMPRE el link.
        Para vigilancia recurrente usa monitorear_dof.
    """
    if desde and hasta:
        d_ini, d_fin = desde, hasta
    else:
        hoy = date.today()
        d_fin = _ddmmyyyy(hoy)
        d_ini = _ddmmyyyy(hoy - timedelta(days=max(dias, 1) - 1))

    datos = await _dof_descargar_rango(d_ini, d_fin, edicion)
    terminos = [_normalizar(p) for p in texto.split()] if texto.strip() else []
    resultados, truncado = [], False
    for dia in datos["por_dia"]:
        for n in dia["notas"]:
            if _dof_coincide(n["titulo"], terminos, modo):
                resultados.append(n)
            if len(resultados) >= limite:
                truncado = True
                break
        if truncado:
            break

    total_notas = sum(len(d["notas"]) for d in datos["por_dia"])
    enc = (f"DOF — {len(resultados)} coincidencia(s)"
           + (f' para "{texto}" (modo: {"alguna palabra" if modo == "alguna" else "todas las palabras"})' if texto else "")
           + f" en {datos['dias_consultados']} día(s) hábiles del {d_ini} al {d_fin}, edición {edicion}"
           + f" ({total_notas} publicaciones revisadas)."
           + (f" Se alcanzó el límite de {limite}; sube 'limite' para ver más." if truncado else "")
           + ((" " + datos["aviso"]) if datos["aviso"] else ""))
    nota = ""
    if not resultados and total_notas:
        nota = ("Nota: la búsqueda es sobre el TÍTULO de la publicación. Los títulos del DOF no incluyen "
                "el nombre de la dependencia (p. ej. los avisos de Banxico se titulan 'Tipo de cambio para "
                "solventar obligaciones…', 'Tasas de interés interbancarias…'), así que conviene buscar por "
                "materia y no por emisor, o usar buscar_dof sin texto para ver el índice completo del día.")
    return _dof_formatear(resultados, enc, nota)


@mcp.tool()
async def ver_nota_dof(codigo: str, fecha: str) -> str:
    """Texto íntegro de una publicación del DOF por su código y fecha.

    Args:
        codigo: Código de la nota, p. ej. '5794664'.
        fecha: Fecha de publicación DD/MM/AAAA, p. ej. '24/07/2026'.

    Returns:
        Dependencia emisora, texto completo y link a la fuente oficial.
    """
    url = f"{DOF}/nota_detalle.php?codigo={codigo}&fecha={fecha}"
    html_txt = ""
    async with httpx.AsyncClient(headers=DOF_HEADERS, timeout=25, follow_redirects=True) as client:
        for cand in (f"{SIDOF}/notas/{codigo}", url):
            try:
                r = await client.get(cand)
                r.raise_for_status()
                if len(r.text) > 200:
                    html_txt = r.text
                    break
            except Exception:
                continue
    if not html_txt:
        return (f"No se pudo recuperar la nota {codigo}; consúltala directamente: {url}")

    texto = re.sub(r"[ \t]+", " ", _strip_html(html_txt))
    m = re.search(r"DOF:\s*\d{2}/\d{2}/\d{4}", texto)
    if m:
        texto = texto[m.start():]
    for marca in ["AVISO LEGAL", "Aviso legal", "Río Amazonas No. 62",
                  "SECRETARÍA DE GOBERNACIÓN", "Portal de Obligaciones"]:
        i = texto.find(marca)
        if i > 300:
            texto = texto[:i]
    texto = re.sub(r"\n{3,}", "\n\n", texto).strip()
    if len(texto) < 40:
        return (f"No se pudo recuperar el texto de la nota {codigo} del {fecha}. Verifica el código y la "
                f"fecha, o consúltala directamente: {url}")

    dependencia = ""
    sello = re.search(r"Al margen[\s\S]{0,200}?dice:\s*([\s\S]{0,160})", texto)
    if sello:
        dep = re.sub(r"Estados Unidos Mexicanos\.?-?\s*", "", sello.group(1), flags=re.I)
        dep = re.split(r"\s(?=ACUERDO|DECRETO|OFICIO|AVISO|RESOLUCI|CIRCULAR|REGLAS|NORMA|LINEAMIENTOS|CONVENIO)",
                       dep)[0]
        dependencia = re.sub(r"\s+", " ", dep.split("\n")[0]).strip()[:120]

    partes = [f"Nota del DOF — código {codigo}, publicada el {fecha}"]
    if dependencia:
        partes.append(f"Dependencia: {dependencia}")
    partes += ["", "TEXTO:", texto, "", f"Fuente oficial: {url}"]
    return "\n".join(partes)


@mcp.tool()
async def indicadores_dof() -> str:
    """Indicadores económicos oficiales del DOF: tipo de cambio (dólar), UDIS,
    TIIE (28, 91, 182 días y de fondeo), CCP y CPP. Útiles para actualizaciones,
    recargos y cálculos fiscales."""
    plano = ""
    async with httpx.AsyncClient(headers=DOF_HEADERS, timeout=20, follow_redirects=True) as client:
        for cand in (f"{SIDOF}/", f"{DOF}/"):
            try:
                r = await client.get(cand)
                r.raise_for_status()
                plano = re.sub(r"[ \t]+", " ", _strip_html(r.text))
                if plano:
                    break
            except Exception:
                continue
    if not plano:
        return f"No se pudieron obtener los indicadores; consúltalos en {SIDOF}/ o {DOF}/indicadores.php"

    f = re.search(r"Tipo de [Cc]ambio y [Tt]asas(?: de inter\u00e9s interbancarias)? al\s*([^,\n]{1,30}?)(?:\s*ver|\s*D\u00d3LAR|\s*DOLAR|$)",
                  plano, flags=re.I)
    fecha = f.group(1).strip() if f else ""
    nombres = ["DOLAR", "UDIS", "TIIE 28 DIAS", "TIIE 91 DIAS", "TIIE 182 DIAS",
               "TIIE DE FONDEO", "CCP", "CCP-UDIS", "CCP-DOLARES", "CPP"]
    import unicodedata as _ud
    sin_acentos = "".join(c for c in _ud.normalize("NFD", plano) if _ud.category(c) != "Mn")
    vals = []
    for n in nombres:
        pat = re.sub(r"[-\s]", r"[-\\s]", n)
        m = re.search(pat + r"\s*\|?\s*([\d,]+\.?\d*%?)", sin_acentos, flags=re.I)
        if m:
            vals.append(f"{n}: {m.group(1)}")
    if not vals:
        return f"No se pudieron extraer los indicadores; consúltalos directamente: {DOF}/indicadores.php"
    return "\n".join([f"Indicadores del DOF{' al ' + fecha if fecha else ''}:", "", *vals, "",
                      f"Fuente oficial: {DOF}/indicadores.php"])


@mcp.tool()
async def monitorear_dof(temas: list[str], dias: int = 1, edicion: str = "MAT", limite: int = 50) -> str:
    """Vigilancia del DOF: revisa las publicaciones recientes y reporta las que coinciden
    con una lista de temas. Diseñada para ejecutarse como TAREA PROGRAMADA diaria.

    Args:
        temas: Temas a vigilar, p. ej. ["protección de datos", "impuesto sobre la renta"].
        dias: Días hacia atrás a revisar. Default 1 (solo hoy).
        edicion: "MAT" (default), "VES" o "EXT".
        limite: Máximo de notas por tema. Default 50.
    """
    if not temas:
        return 'Indica al menos un tema, p. ej. temas: ["protección de datos", "outsourcing"].'

    hoy = date.today()
    d_fin = _ddmmyyyy(hoy)
    d_ini = _ddmmyyyy(hoy - timedelta(days=max(dias, 1) - 1))
    datos = await _dof_descargar_rango(d_ini, d_fin, edicion)

    por_tema = []
    for tema in temas:
        terminos = [_normalizar(p) for p in str(tema).split()]
        notas = []
        for dia in datos["por_dia"]:
            for n in dia["notas"]:
                if _dof_coincide(n["titulo"], terminos, "todas"):
                    notas.append(n)
                if len(notas) >= limite:
                    break
            if len(notas) >= limite:
                break
        por_tema.append({"tema": tema, "notas": notas})

    con_hallazgos = [t for t in por_tema if t["notas"]]
    cab = (f"MONITOREO DEL DOF — {d_ini} al {d_fin} "
           f"({datos['dias_consultados']} día(s) hábiles, edición {edicion})")
    if datos["aviso"]:
        cab += "\n" + datos["aviso"]
    if not con_hallazgos:
        return f"{cab}\n\nSin publicaciones relevantes para: {'; '.join(temas)}."

    lineas = [cab, "", f"Hallazgos en {len(con_hallazgos)} de {len(temas)} tema(s):", ""]
    for t in con_hallazgos:
        lineas.append(f"── TEMA: {t['tema']} ({len(t['notas'])})")
        for n in t["notas"]:
            lineas.append(f"[{n['titulo']}], [{n['fecha']}], [{n['codigo']}]")
            lineas.append(f"{DOF}/nota_detalle.php?codigo={n['codigo']}&fecha={n['fecha']}")
        lineas.append("")
    lineas.append("Al reportar al usuario, incluye SIEMPRE el link de cada nota.")
    return "\n".join(lineas)


# ---- Corte IDH: Buscador Jurídico de Derechos Humanos (BJDH, SCJN + Corte IDH) ----
#
# No hay API JSON: todo pasa por un único endpoint que devuelve un fragmento HTML.
# La unidad de resultado es el PÁRRAFO de sentencia, no la tesis.
#
#   POST /interamericano/busqueda  (application/x-www-form-urlencoded)
#     q, type, coleccionBJDH, s, page, navTaxonomia, fromTaxonomia, tipoLista
#
# Dos trampas del sitio: sirve ISO-8859-1 (no UTF-8) y está detrás de Imperva,
# así que hace falta un GET previo para levantar cookies antes del POST.

BJDH = "https://www.bjdh.org.mx"
BJDH_BUSQUEDA = f"{BJDH}/interamericano/busqueda"

BJDH_COLECCIONES = {"todos": "todos", "casos": "Caso CoIDH", "opiniones": "Opinion Consultiva"}

BJDH_HEADERS = {
    "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
    "Accept-Language": "es-MX,es;q=0.9",
    "Origin": BJDH,
    "Referer": BJDH_BUSQUEDA,
    "X-Requested-With": "XMLHttpRequest",
    "User-Agent": HEADERS["User-Agent"],
}

BJDH_NOMBRE_RANGO = ["Opinión Consultiva", "Fondo/Reparaciones", "Excepciones Preliminares",
                     "Otra resolución", "Supervisión de cumplimiento"]


async def _bjdh_post(client: httpx.AsyncClient, campos: dict) -> str:
    """POST al BJDH, con caché de una semana y freno de concurrencia. Este es el
    sitio más delicado del conjunto: está detrás de Imperva y abrir muchas
    conexiones a la vez desde una sola IP es lo que dispara un bloqueo."""
    return await _traer(
        "bjdh",
        lambda: _bjdh_post_directo(client, campos),
        clave=_clave("bjdh", campos),
        ttl=TTL["bjdh"],
    )


async def _bjdh_post_directo(client: httpx.AsyncClient, campos: dict) -> str:
    data = {
        "q": campos.get("q", ""), "or": "", "type": campos.get("type", ""),
        "page": str(campos.get("page", 1)),
        "fromTaxonomia": campos.get("fromTaxonomia", ""),
        "navTaxonomia": campos.get("navTaxonomia", ""),
        "tipoLista": campos.get("tipoLista", ""),
        "s": campos.get("s", "INITIAL_PAGINATED"),
        "coleccionBJDH": campos.get("coleccionBJDH", "todos"),
        "sortTaxo": "", "temasRelevantesInfo": campos.get("temasRelevantesInfo", ""),
    }
    r = await client.post(BJDH_BUSQUEDA, data=data)
    if r.status_code != 200:
        raise RuntimeError(f"el BJDH respondió {r.status_code}")
    # ISO-8859-1: decodificar como UTF-8 rompe todos los acentos de las citas
    charset = "iso-8859-1"
    m = re.search(r"charset=([\w-]+)", r.headers.get("content-type", ""), re.I)
    if m:
        charset = m.group(1)
    try:
        texto = r.content.decode(charset, errors="replace")
    except LookupError:
        texto = r.content.decode("iso-8859-1", errors="replace")
    if re.search(r"Incapsula|Request unsuccessful", texto, re.I) and "listaResultados" not in texto:
        raise RuntimeError("el WAF del BJDH (Imperva) bloqueó la petición; reintenta en unos segundos")
    return texto


def _bjdh_client() -> httpx.AsyncClient:
    """Cliente con cookie jar: el GET previo levanta las cookies de Imperva."""
    return httpx.AsyncClient(headers=BJDH_HEADERS, timeout=30, follow_redirects=True)


async def _bjdh_sesion(client: httpx.AsyncClient) -> list[str]:
    r = await client.get(BJDH_BUSQUEDA)
    if r.status_code != 200:
        raise RuntimeError(f"el BJDH respondió {r.status_code} al iniciar sesión")
    return list(client.cookies.keys())


def _bjdh_rango_resolucion(tipo: str) -> int:
    t = _normalizar_txt(tipo or "")
    if "opinion consultiva" in t:
        return 0
    if "fondo" in t or "reparacion" in t:
        return 1
    if re.search(r"excepcion(es)? preliminar", t):
        return 2
    if "interpretacion" in t:
        return 3
    if "supervision" in t or "medidas provisionales" in t:
        return 4
    return 3


def _bjdh_normalizar_cita(cita: str) -> str:
    """"Serie C No. 470., Párrafo 104" -> "Serie C No. 470, párr. 104." """
    cita = re.sub(r"\s*\.\s*,", ",", cita)
    cita = re.sub(r"\s+,", ",", cita)
    cita = re.sub(r",?\s*P[áa]rrafos?\s+([\d\s,y-]+?)\s*\.?\s*$",
                  lambda m: f", párr. {m.group(1).strip()}.", cita, flags=re.I)
    return re.sub(r"\s{2,}", " ", cita).strip()


def _bjdh_desarmar_cita(cita: str) -> dict:
    out: dict = {"caso": "", "estado": "", "tipo": "", "serie": "", "parrafo": "", "anio": 0}
    oc = re.search(r"\bOC-(\d+)/(\d{2})", cita, re.I)
    if oc:
        out["caso"] = f"Opinión Consultiva OC-{oc.group(1)}/{oc.group(2)}"
        out["tipo"] = "Opinión Consultiva"
        yy = int(oc.group(2))
        out["anio"] = 1900 + yy if yy >= 80 else 2000 + yy
    else:
        c = re.search(r"Caso\s+([\s\S]*?)\s+Vs\.\s+([^.]+)\.", cita, re.I)
        if c:
            out["caso"] = f"Caso {c.group(1).strip()}"
            out["estado"] = c.group(2).strip()
        t = re.search(r"Vs\.\s+[^.]+\.\s*([\s\S]*?)\.\s*(?:Sentencia|Resoluci[óo]n)", cita, re.I)
        if t:
            out["tipo"] = t.group(1).strip()
    f = re.search(r"de\s+(\d{1,2}\s+de\s+[a-záéíóú]+\s+de\s+(\d{4}))", cita, re.I)
    if f:
        out["anio"] = int(f.group(2))
    if not out["anio"]:
        a = re.search(r"\b(?:19|20)\d{2}\b", cita)
        if a:
            out["anio"] = int(a.group(0))
    s = re.search(r"Serie\s+([A-C])\s+No\.\s*(\d+)", cita, re.I)
    if s:
        out["serie"] = f"Serie {s.group(1)} No. {s.group(2)}"
    p = re.search(r"P[áa]rrafo\s+([\d\s,y-]+)", cita, re.I)
    if p:
        out["parrafo"] = p.group(1).strip().rstrip(".,")
    return out


def _bjdh_texto_parrafo(bloque: str, cita: str, numero: str) -> str:
    """La mayoría de las tarjetas traen el texto en un <p>, pero muchas lo dejan
    vacío y lo cuelgan de divs anidados, que una regex <div>…</div> no recorta.
    Para esos casos se cae a texto plano y se arranca en el número de párrafo."""
    sin_notas = re.sub(r"<font[^>]*>[\s\S]*?</font>", " ", bloque, flags=re.I)  # notas al pie
    texto = ""
    for m in re.finditer(r"<p[^>]*>([\s\S]*?)</p>", sin_notas, re.I):
        t = re.sub(r"[ \t]+", " ", _strip_html(m.group(1))).strip()
        if len(t) > len(texto):
            texto = t
    if len(texto) > 40:
        return re.sub(r"\s{2,}", " ", texto).strip()

    plano = re.sub(r"<script[\s\S]*?</script>", " ", sin_notas, flags=re.I)
    plano = re.sub(r"[ \t]+", " ", _strip_html(plano)).strip()
    if cita:
        plano = plano.replace(cita, " ")
    for marca in ("Mostrar párrafo", "Ocultar párrafo", "Ver documento",
                  "Ficha técnica", "Resumen oficial"):
        i = plano.find(marca)
        if i > 0:
            plano = plano[:i]
    plano = re.sub(r"\s+", " ", re.sub(r"\[[^\]]*\]", " ", plano)).strip()
    patron = (rf"(?:^|\s){re.escape(numero)}\.\s" if numero
              else r"(?:^|\s)\d{1,4}\.\s+(?=[A-ZÁÉÍÓÚ¿\"«(])")
    m = re.search(patron, plano)
    if m:
        plano = plano[m.start():].strip()
    return re.sub(r"\s{2,}", " ", plano).strip()


def _bjdh_parsear(html_frag: str) -> list[dict]:
    """Extrae los resultados anclando en div.title, el elemento estable de cada tarjeta."""
    items: list[dict] = []
    partes = re.split(r"<div[^>]*class=[\"'][^\"']*\btitle\b[^\"']*[\"'][^>]*>", html_frag, flags=re.I)
    for bloque in partes[1:]:
        m = re.match(r"([\s\S]*?)</div>", bloque, re.I)
        cita = re.sub(r"\s+", " ", _strip_html(m.group(1) if m else "")).strip()
        # Tres formatos: "Corte IDH. Caso…", "Caso …" sin prefijo, y "OC-29/22 …"
        if not cita or not (re.search(r"Corte IDH", cita, re.I)
                            or re.search(r"\bOC-\d+/\d+", cita, re.I)
                            or re.match(r"Caso\s", cita, re.I)):
            continue

        m_pais = re.search(r"doBusqueda\(\s*[\"']([^\"']+)[\"']\s*,\s*[\"']pais[\"']", bloque, re.I)
        pais = m_pais.group(1) if m_pais else ""
        anio_link = re.search(r"doBusqueda\(\s*[\"'](\d{4})[\"']\s*,\s*[\"']anio[\"']", bloque, re.I)
        # Hay nombres de archivo CON espacios: leer hasta la comilla, no hasta el espacio
        d = re.search(r"doc\?doc=([^\"']+)", bloque, re.I)
        fch = re.search(r"doc\?ficha=([^\"']+)", bloque, re.I)
        doc = d.group(1).split("#")[0].strip() if d else ""
        ficha = fch.group(1).split("#")[0].strip() if fch else ""

        meta = _bjdh_desarmar_cita(cita)
        if not meta["serie"] and doc:
            s = re.search(r"serie([abc])_(\d+)", doc, re.I)
            if s:
                meta["serie"] = f"Serie {s.group(1).upper()} No. {int(s.group(2))}"

        texto = _bjdh_texto_parrafo(bloque, cita, meta["parrafo"])
        if not meta["parrafo"] and texto:
            p = re.match(r"(\d{1,4})\s*\.", texto)
            if p:
                meta["parrafo"] = p.group(1)

        cita_final = cita
        if not re.match(r"Corte IDH", cita_final, re.I):
            cita_final = f"Corte IDH. {cita_final}"
        if meta["serie"] and not re.search(r"Serie\s+[A-C]", cita_final, re.I):
            cita_final += f". {meta['serie']}"
        if meta["parrafo"] and not re.search(r"P[áa]rrafo", cita_final, re.I):
            cita_final += f", Párrafo {meta['parrafo']}"
        cita_final = _bjdh_normalizar_cita(cita_final)

        items.append({
            "cita": cita_final, "texto": texto,
            "pais": meta["estado"] or pais,
            "anio": meta["anio"] or (int(anio_link.group(1)) if anio_link else 0),
            "tipo": meta["tipo"], "caso": meta["caso"],
            "serie": meta["serie"], "parrafo": meta["parrafo"],
            "url_doc": f"{BJDH}/interamericano/doc?doc={doc}" if doc else "",
            "url_ficha": f"{BJDH}/interamericano/doc?ficha={ficha}" if ficha else "",
        })
    return items


def _bjdh_totales(html_frag: str) -> dict:
    plano = re.sub(r"\s+", " ", _strip_html(html_frag))
    total = re.search(r"Total de resultados:\s*([\d,]+)", plano, re.I)
    pag = re.search(r"(\d+)\s+de\s+(\d+)", plano)
    return {"total": total.group(1) if total else None,
            "pagina": pag.group(1) if pag else "1",
            "total_paginas": pag.group(2) if pag else "1"}


def _bjdh_es_mexico(r: dict) -> bool:
    return bool(re.search(r"m[ée]xico", r.get("pais") or "", re.I)
                or re.search(r"Vs\.\s*M[ée]xico", r.get("cita") or "", re.I))


def _bjdh_ordenar(items: list[dict]) -> list[dict]:
    """Prelación: casos contra México (vinculantes directos vía art. 1º
    constitucional y expediente Varios 912/2010) → tipo de resolución → año."""
    def clave(par):
        i, r = par
        return (0 if _bjdh_es_mexico(r) else 1,
                _bjdh_rango_resolucion(r.get("tipo", "")),
                -(r.get("anio") or 0),
                r.get("serie") or "",   # mantiene juntos los párrafos de una misma resolución
                i)
    return [r for _, r in sorted(enumerate(items), key=clave)]


def _bjdh_formatear(items: list[dict], encabezado: str, incluir_texto: bool = True) -> str:
    """Formato de cita judicial: cita oficial terminada en "párr. N.", el texto
    íntegro entre comillas y los links al cierre. Los párrafos de una misma
    resolución se agrupan y el link aparece una sola vez."""
    lineas = [encabezado, ""]
    grupos: list[dict] = []
    for r in items:
        clave = f"{r.get('serie') or ''}|{r.get('caso') or r['cita'][:60]}"
        if grupos and grupos[-1]["clave"] == clave:
            grupos[-1]["items"].append(r)
        else:
            grupos.append({"clave": clave, "items": [r]})

    for g in grupos:
        primero = g["items"][0]
        cita = primero["cita"]
        lineas.append(cita if cita.endswith(".") else cita + ".")
        if incluir_texto and primero["texto"]:
            lineas.append(f'"{primero["texto"]}"')
        for r in g["items"][1:]:
            lineas.append(f"Párr. {r.get('parrafo') or '?'} (mismo caso).")
            if incluir_texto and r["texto"]:
                lineas.append(f'"{r["texto"]}"')
        if primero["url_doc"]:
            lineas.append(f"Sentencia: {primero['url_doc']}")
        if primero["url_ficha"]:
            lineas.append(f"Ficha técnica: {primero['url_ficha']}")
        etiquetas = []
        if _bjdh_es_mexico(primero):
            etiquetas.append("CASO CONTRA MÉXICO — vinculante directo")
        if primero.get("tipo"):
            etiquetas.append(BJDH_NOMBRE_RANGO[_bjdh_rango_resolucion(primero["tipo"])])
        if etiquetas:
            lineas.append(f"[{' · '.join(etiquetas)}]")
        lineas.append("")
    return "\n".join(lineas)


@mcp.tool()
async def buscar_corteidh(
    consulta: str,
    coleccion: str = "todos",
    pagina: int = 1,
    orden: str = "jerarquia",
) -> str:
    """Busca jurisprudencia de la Corte Interamericana de Derechos Humanos en el
    Buscador Jurídico de Derechos Humanos (BJDH, SCJN + Corte IDH).

    La unidad de resultado es el PÁRRAFO de sentencia u opinión consultiva, con su
    cita oficial completa y el link al documento. Al citar un criterio interamericano
    incluye SIEMPRE la cita completa y su link.

    Args:
        consulta: Expresión a buscar, p. ej. "desaparición forzada ius cogens".
        coleccion: "todos" (default), "casos" o "opiniones".
        pagina: Página de resultados, desde 1 (10 por página).
        orden: "jerarquia" (default) pone los casos contra México primero, luego
            Opinión Consultiva/Fondo, Excepciones Preliminares y año reciente.
            "cronologico" y "alfabetico" usan el orden nativo del buscador.

    Returns:
        Criterios en formato de cita judicial, con el texto del párrafo y su link.
    """
    if not consulta or not consulta.strip():
        return "Indica qué buscar en la jurisprudencia de la Corte IDH."
    s = {"alfabetico": "alfabetico", "cronologico": "anioDesc"}.get(orden, "INITIAL_PAGINATED")
    async with _bjdh_client() as client:
        await _bjdh_sesion(client)
        frag = await _bjdh_post(client, {
            "q": consulta, "page": pagina, "s": s,
            "coleccionBJDH": BJDH_COLECCIONES.get(coleccion, "todos"),
        })

    items = _bjdh_parsear(frag)
    if not items:
        return (f'Sin resultados en el BJDH (Corte IDH) para "{consulta}". Prueba términos '
                f'más generales, o explora los temas con explorar_corteidh(indice="temas_relevantes").')
    if orden == "jerarquia":
        items = _bjdh_ordenar(items)
    t = _bjdh_totales(frag)

    enc = "\n".join([
        f'Corte IDH (BJDH) — "{consulta}"' + (f" · solo {coleccion}" if coleccion != "todos" else ""),
        (f"Total de resultados: {t['total']} · página {pagina} de {t['total_paginas']} (10 por página)"
         if t["total"] else f"Página {pagina} · {len(items)} resultados"),
        ("Orden: casos contra México → Opinión Consultiva/Fondo → Excepciones Preliminares → año reciente."
         if orden == "jerarquia" else f"Orden nativo del buscador ({orden})."),
        "La unidad de resultado es el párrafo; la cita ya viene en formato oficial.",
    ])
    return _bjdh_formatear(items, enc) + (
        "\nUsa investigar_criterio_corteidh(tema) para el criterio más pertinente ya "
        "jerarquizado, o ver_caso_corteidh(caso) para la ficha completa de un caso.")


@mcp.tool()
async def explorar_corteidh(
    indice: str = "temas_relevantes",
    ruta_tema: str = "",
    nodo: str = "",
    pagina: int = 1,
) -> str:
    """Navega los índices temáticos del BJDH sin búsqueda de texto libre.

    ÚSALA para descubrir qué temas existen antes de buscar, o para traer todos los
    párrafos clasificados bajo un concepto doctrinal concreto (más preciso que la
    búsqueda libre).

    Args:
        indice: "temas_relevantes" (árbol de conceptos doctrinales), "articulo"
            (artículos de la Convención Americana), "caso", "pais" u "opinion_consultiva".
            Se ignora si se envía ruta_tema.
        ruta_tema: Ruta jerárquica exacta de un nodo, p. ej. "/Concepto Doctrinal 2.
            Desaparición forzada/Naturaleza y características de la desaparición
            forzada/Ius cogens". Devuelve los párrafos de ese concepto.
        nodo: Id del nodo que acompaña a ruta_tema (p. ej. "3lv144").
        pagina: Página de resultados, desde 1.

    Returns:
        El índice solicitado, o los párrafos clasificados bajo el nodo indicado.
    """
    async with _bjdh_client() as client:
        await _bjdh_sesion(client)

        if ruta_tema:
            frag = await _bjdh_post(client, {
                "q": ruta_tema, "type": "taxo_path", "page": pagina,
                "fromTaxonomia": "true", "navTaxonomia": nodo or "",
                "tipoLista": "IND", "temasRelevantesInfo": "temas_relevantes",
            })
            items = _bjdh_ordenar(_bjdh_parsear(frag))
            if not items:
                return (f'Sin párrafos bajo la ruta "{ruta_tema}". Verifica la ruta exacta '
                        f'con explorar_corteidh(indice="temas_relevantes").')
            t = _bjdh_totales(frag)
            return _bjdh_formatear(items, "\n".join([
                f"Corte IDH — Tema: {ruta_tema}",
                (f"Total de resultados: {t['total']} · página {pagina} de {t['total_paginas']}"
                 if t["total"] else f"Página {pagina}"),
                "Orden: casos contra México → Opinión Consultiva/Fondo → año reciente.",
            ]))

        frag = await _bjdh_post(client, {
            "q": "", "type": indice, "page": pagina,
            "temasRelevantesInfo": "temas_relevantes" if indice == "temas_relevantes" else "",
        })

    temas, vistos = [], set()
    for m in re.finditer(r"indice\(\s*'taxo_path'\s*,\s*'([^']+)'\s*,\s*\"[^\"]*\"\s*,\s*'([^']+)'", frag):
        if m.group(1) in vistos:
            continue
        vistos.add(m.group(1))
        temas.append({"ruta": m.group(1), "nodo": m.group(2)})

    if temas:
        lineas = [f"Corte IDH — Índice de Temas Relevantes ({len(temas)} nodos).",
                  "Usa explorar_corteidh(ruta_tema, nodo) para traer los párrafos de un concepto.", ""]
        grupos: dict = {}
        for t in temas:
            raiz = [p for p in t["ruta"].split("/") if p]
            raiz = raiz[0] if raiz else "(sin concepto)"
            grupos.setdefault(raiz, []).append(t)
        for raiz, hijos in grupos.items():
            lineas.append(f"## {raiz} ({len(hijos)} subtemas)")
            for h in hijos[:40]:
                sub = " › ".join([p for p in h["ruta"].split("/") if p][1:])
                lineas.append(f"  {sub}  [nodo {h['nodo']}]")
            if len(hijos) > 40:
                lineas.append(f"  … {len(hijos) - 40} subtemas más")
            lineas.append("")
        lineas.append("La ruta completa para explorar_corteidh es la del concepto doctrinal "
                      f"más el subtema, p. ej. '{temas[0]['ruta']}'.")
        return "\n".join(lineas)

    entradas, vistas = [], set()
    for m in re.finditer(r"doBusqueda\(\s*[\"']([^\"']+)[\"']\s*,\s*[\"']([a-z_]+)[\"']", frag, re.I):
        clave = f"{m.group(2)}::{m.group(1)}"
        if clave in vistas:
            continue
        vistas.add(clave)
        entradas.append(m.group(1))
    if not entradas:
        items = _bjdh_parsear(frag)
        if items:
            return _bjdh_formatear(_bjdh_ordenar(items), f"Corte IDH — Índice: {indice}")
        extracto = re.sub(r"\s+", " ", _strip_html(frag))[:200]
        return f'No se pudo leer el índice "{indice}" del BJDH. Extracto: "{extracto}"'
    return "\n".join([
        f"Corte IDH — Índice: {indice} ({len(entradas)} entradas).",
        "Usa buscar_corteidh(consulta) con el nombre de la entrada para ver sus párrafos.",
        "",
        *[f"- {e}" for e in entradas[:200]],
        *([f"… {len(entradas) - 200} entradas más"] if len(entradas) > 200 else []),
    ])


@mcp.tool()
async def ver_caso_corteidh(caso: str, limite: int = 5) -> str:
    """Ficha de un caso contencioso u opinión consultiva de la Corte IDH.

    Úsala cuando el usuario pregunte por un caso concreto ("Caso Radilla Pacheco",
    "Campo Algodonero", "OC-24/17") o necesite el documento completo tras una búsqueda.

    Args:
        caso: Nombre del caso u opinión consultiva.
        limite: Máximo de párrafos de muestra por resolución.

    Returns:
        Resoluciones localizadas con país, tipo, párrafos de muestra y links oficiales.
    """
    if not caso or not caso.strip():
        return "Indica el caso u opinión consultiva a consultar."
    async with _bjdh_client() as client:
        await _bjdh_sesion(client)
        frag = await _bjdh_post(client, {"q": caso, "page": 1, "s": "INITIAL_PAGINATED"})

    items = _bjdh_parsear(frag)
    if not items:
        return (f'No se localizó "{caso}" en el BJDH. Verifica el nombre; puedes listar los '
                f'casos con explorar_corteidh(indice="caso").')

    por_resolucion: dict = {}
    for r in items:
        clave = r.get("serie") or r.get("caso") or r["cita"][:80]
        por_resolucion.setdefault(clave, {"ref": r, "parrafos": []})["parrafos"].append(r)

    lineas = [f'Corte IDH — Resoluciones localizadas para "{caso}" ({len(por_resolucion)}).', ""]
    for _, grupo in por_resolucion.items():
        r = grupo["ref"]
        lineas.append(re.sub(r",?\s*p[áa]rr\.\s*[\d\s,y-]+\.?$", "", r["cita"], flags=re.I))
        if r["pais"]:
            marca = " — CASO CONTRA MÉXICO, vinculante directo" if _bjdh_es_mexico(r) else ""
            lineas.append(f"Estado demandado: {r['pais']}{marca}")
        if r["tipo"]:
            lineas.append(f"Tipo de resolución: {r['tipo']} "
                          f"({BJDH_NOMBRE_RANGO[_bjdh_rango_resolucion(r['tipo'])]})")
        lineas.append(f"Párrafos localizados en esta consulta: {len(grupo['parrafos'])}")
        lineas.append("")
        for p in grupo["parrafos"][:limite]:
            if not p["texto"]:
                continue
            lineas.append(f"Párr. {p.get('parrafo') or '?'}.")
            lineas.append(f'"{p["texto"]}"')
        if r["url_doc"]:
            lineas.append(f"Sentencia: {r['url_doc']}")
        if r["url_ficha"]:
            lineas.append(f"Ficha técnica: {r['url_ficha']}")
        lineas.append("")
    lineas.append("Para más párrafos usa buscar_corteidh con el nombre del caso y un tema concreto.")
    return "\n".join(lineas)


@mcp.tool()
async def investigar_criterio_corteidh(
    tema: str,
    limite: int = 8,
    incluir_texto: bool = True,
) -> str:
    """Investigación jerárquica del corpus interamericano: consulta el BJDH por etapas
    y devuelve el criterio más pertinente ya jerarquizado.

    Los casos contra México van primero porque vinculan de forma directa al Estado
    mexicano (art. 1º constitucional y expediente Varios 912/2010); después las
    opiniones consultivas y sentencias de fondo, y al final el resto.

    ÚSALA cuando el usuario quiera saber "qué ha dicho la Corte IDH" sobre un tema,
    fundar un control de convencionalidad o preparar un escrito.

    Args:
        tema: Tema a investigar, p. ej. "prisión preventiva oficiosa".
        limite: Máximo de criterios a devolver.
        incluir_texto: Si True (default), incluye el texto íntegro de cada párrafo.

    Returns:
        Criterios jerarquizados en formato de cita judicial, con su texto y link.
    """
    if not tema or not tema.strip():
        return "Indica el tema a investigar en el corpus interamericano."

    recolectados: list[dict] = []
    vistos: set = set()
    notas: list[str] = []
    etapas = [("todos", [1, 2, 3]), ("opiniones", [1])]

    async with _bjdh_client() as client:
        await _bjdh_sesion(client)
        for coleccion, paginas in etapas:
            for page in paginas:
                try:
                    frag = await _bjdh_post(client, {
                        "q": tema, "page": page, "s": "INITIAL_PAGINATED",
                        "coleccionBJDH": BJDH_COLECCIONES[coleccion],
                    })
                except Exception as e:
                    notas.append(f"(etapa {coleccion} p.{page}: {e})")
                    continue
                items = _bjdh_parsear(frag)
                if not items:
                    break
                for r in items:
                    clave = f"{r['serie']}|{r['parrafo']}|{r['cita'][:60]}"
                    if clave in vistos:
                        continue
                    vistos.add(clave)
                    recolectados.append(r)

    if not recolectados:
        return (f'Sin criterios de la Corte IDH sobre "{tema}". {" ".join(notas)}\n'
                f'Prueba explorar_corteidh(indice="temas_relevantes") para ubicar el '
                f'concepto doctrinal exacto.')

    ordenados = _bjdh_ordenar(recolectados)
    seleccion = ordenados[:limite]
    mexicanos = sum(1 for r in ordenados if _bjdh_es_mexico(r))

    enc = "\n".join([
        f'INVESTIGACIÓN — Corte IDH: "{tema}"',
        f"{len(recolectados)} párrafos revisados · {mexicanos} de casos contra México · "
        f"se presentan los {len(seleccion)} más pertinentes.",
        "Prelación aplicada: casos contra México (vinculantes directos vía art. 1º "
        "constitucional y expediente Varios 912/2010) → Opinión Consultiva/Fondo → "
        "Excepciones Preliminares → Supervisión de cumplimiento; a igualdad, año más reciente.",
    ])
    salida = _bjdh_formatear(seleccion, enc, incluir_texto)
    if notas:
        salida += f"\nIncidencias durante el barrido: {' '.join(notas)}"
    return salida + ("\nRecuerda: al citar un criterio interamericano incluye la cita "
                     "oficial completa y su link.")


# ---- CourtListener: derecho estadounidense, con la llave del propio usuario ----
#
# El servidor remoto lo comparte todo el mundo y no tiene login, así que la llave
# NO puede ser la de Gonzalo: los cupos de CourtListener son de 125 consultas al
# día por cuenta y se agotarían con dos personas. Además, la letra chica de las
# membresías de Free Law Project excluye sostener herramientas de terceros.
#
# La solución es un llavero por conversación: el usuario pega su llave gratuita
# con configurar_courtlistener y vive en memoria, atada al objeto de sesión MCP.
#
# Por qué WeakKeyDictionary y no un diccionario normal con el id de la sesión:
# `id()` se recicla cuando el recolector de basura libera un objeto, y una sesión
# nueva podría caer en la misma dirección y HEREDAR la llave de otra persona. Con
# referencias débiles la entrada desaparece junto con la sesión, y no hay forma de
# que dos conversaciones se crucen.
#
# A propósito NO se lee ninguna variable de entorno aquí: si existiera, bastaría
# con definirla para que todos los usuarios compartieran un solo cupo, que es
# justo lo que este diseño evita.

CL_BASE = "https://www.courtlistener.com/api/rest/v4"
CL_SITIO = "https://www.courtlistener.com"
CL_TROZO = 12000
CL_MAX_TEXTO_CITAS = 60000

_CL_LLAVES: "_weakref.WeakKeyDictionary" = _weakref.WeakKeyDictionary()

CL_COMO_OBTENERLA = "\n".join([
    "Cómo conseguir la llave (gratuita, dos minutos):",
    f"1. Crea una cuenta en {CL_SITIO}/sign-in/",
    f"2. Copia tu token en {CL_SITIO}/profile/api-token/",
    "3. Aquí mismo, pídeme: «configura mi llave de CourtListener» y pégala.",
])


def _cl_sesion():
    """El objeto de sesión MCP, que es lo más parecido a 'esta conversación'."""
    try:
        return mcp.get_context().session
    except Exception:
        return None


def _cl_limpiar_llave(v: str) -> str:
    """Quita el ruido con el que suele llegar una llave pegada a mano.

    Dos casos vistos en la práctica: el marcador del manifiesto sin sustituir
    —`${user_config...}`, que mandado a CourtListener devuelve 401 y le hace creer
    al usuario que su llave es inválida cuando nunca puso ninguna— y el encabezado
    completo ('Token abc123') en vez del token pelón."""
    v = (v or "").strip()
    if "${" in v or "user_config" in v:
        return ""
    return re.sub(r"^Token\s+", "", v, flags=re.I).strip()


def _cl_llave() -> str:
    s = _cl_sesion()
    return _CL_LLAVES.get(s, "") if s is not None else ""


def _cl_sin_llave() -> str:
    return "\n".join([
        "Para consultar derecho estadounidense necesitas tu propia llave de CourtListener.",
        "",
        "No uso una llave mía a propósito: el cupo de CourtListener es por cuenta "
        "(125 consultas al día en el plan gratuito), así que una llave compartida entre "
        "todos los usuarios se agotaría el primer día. Con la tuya, el cupo es tuyo.",
        "",
        CL_COMO_OBTENERLA,
        "",
        "Las fuentes mexicanas del conector —SCJN, TFJA, DOF y Corte IDH— no necesitan "
        "ninguna llave y siguen funcionando con normalidad.",
    ])


async def _cl_fetch(ruta: str, method: str = "GET", form: dict | None = None,
                    llave: str | None = None):
    """Llama al API de CourtListener. La llave nunca se escribe en un mensaje de
    error ni en un log: si algo falla, se dice qué falló, no con qué credencial."""
    clave = llave if llave is not None else _cl_llave()
    if not clave:
        raise RuntimeError(_cl_sin_llave())

    cabeceras = {
        "Authorization": f"Token {clave}",
        "Accept": "application/json",
        "User-Agent": HEADERS["User-Agent"],
    }
    if form:
        cabeceras["Content-Type"] = "application/x-www-form-urlencoded"

    async with httpx.AsyncClient(headers=cabeceras, timeout=30) as client:
        if form:
            r = await client.post(f"{CL_BASE}{ruta}", data=form)
        else:
            r = await client.request(method, f"{CL_BASE}{ruta}")

    if r.status_code in (401, 403):
        raise RuntimeError(
            f"CourtListener rechazó la llave ({r.status_code}). Revisa que sea el token "
            f"completo de {CL_SITIO}/profile/api-token/ y que siga vigente.")
    if r.status_code == 429:
        detalle = ""
        try:
            d = r.json()
            detalle = str(d.get("wait_until") or d.get("wait_util") or d.get("detail") or "")
        except Exception:
            pass

        # Distinguir CUÁL de los tres límites se topó cambia por completo el consejo.
        # El de 5 por minuto se libera en segundos; el diario, mañana. Antes se
        # anunciaban los tres juntos y "125 al día" hacía creer al abogado que había
        # perdido la jornada cuando solo tenía que esperar seis segundos.
        segundos = re.search(r"available in (\d+) second", detalle)
        por_minuto = "5/min" in detalle or bool(segundos)
        if por_minuto:
            espera = f" Se libera en {segundos.group(1)} segundos." if segundos else \
                     " Se libera en menos de un minuto."
            raise RuntimeError(
                "Pausa de CourtListener: se topó el límite de 5 peticiones por minuto." +
                espera + " No se agotó tu cupo diario y no es una falla del conector; "
                "espera unos segundos y repite la consulta.")
        raise RuntimeError(
            "Cupo de CourtListener agotado. El plan gratuito permite 50 peticiones por "
            "hora y 125 al día, en ventana móvil." +
            (f" El servidor indica: {detalle}." if detalle else "") +
            " No es una falla del conector ni de la consulta: hay que esperar a que se "
            "libere. Para más volumen, Free Law Project vende membresías en "
            "https://free.law/membership/.")
    if r.status_code != 200:
        raise RuntimeError(f"CourtListener respondió {r.status_code}.")
    if not r.text.strip():
        return None
    try:
        return r.json()
    except Exception:
        extracto = re.sub(r"\s+", " ", _strip_html(r.text))[:120]
        raise RuntimeError(
            f"CourtListener respondió algo que no es JSON (posible cambio de API): '{extracto}'")


def _cl_link(absolute_url: str | None) -> str:
    return f"{CL_SITIO}{absolute_url}" if absolute_url else ""


def _cl_nombre(d: dict) -> str:
    """Nombre del caso, prefiriendo el corto.

    `case_name_full` de un asunto consolidado trae a todas las partes de los cuatro
    casos acumulados y ocupa media pantalla: el de Obergefell son 300 caracteres con
    cuatro gobernadores dentro. Solo se usa cuando no hay nombre corto o cuando el
    largo todavía es legible."""
    corto = _strip_html(d.get("caseName") or d.get("case_name") or "").strip()
    largo = _strip_html(d.get("caseNameFull") or d.get("case_name_full") or "").strip()
    if corto:
        return corto if len(largo) > 120 or not largo else largo
    return largo or "(sin nombre)"


def _cl_cita(d: dict) -> str:
    """La cita como la leería un abogado: nombre, repertorio, tribunal y año."""
    nombre = _strip_html(d.get("caseName") or d.get("case_name") or "").strip()
    citas = [c for c in (d.get("citation") or []) if c]
    anio = str(d.get("dateFiled") or d.get("date_filed") or "")[:4]
    tribunal = d.get("court_citation_string") or d.get("court_id") or ""
    dentro = " ".join(x for x in (tribunal, anio) if x)
    cita = nombre
    if citas:
        cita += f", {citas[0]}"
    if dentro:
        cita += f" ({dentro})"
    return cita.strip()


def _cl_texto_opinion(o: dict) -> str:
    """Cada fuente de CourtListener llena un campo distinto: Harvard trae XML,
    Lawbox y Columbia su propio HTML, y las raspadas texto plano."""
    for campo in ("html_with_citations", "html", "html_lawbox", "html_columbia",
                  "xml_harvard", "plain_text"):
        t = _strip_html(o.get(campo) or "").strip()
        if len(t) > 40:
            return t
    return ""


@mcp.tool()
async def ayuda_derecho_eeuu() -> str:
    """Explica cómo habilitar las tools de derecho ESTADOUNIDENSE de este conector.

    No consulta nada ni necesita llave: solo explica. Úsala cuando el usuario pida
    jurisprudencia de Estados Unidos y no haya configurado su llave todavía, o
    cuando pregunte si el conector sirve para derecho estadounidense.
    """
    ya = "SÍ" if _cl_llave() else "NO"
    return "\n".join([
        "DERECHO ESTADOUNIDENSE EN KRITERIUSMX",
        "",
        "Este conector puede consultar jurisprudencia de Estados Unidos —tribunales "
        "federales y de los 50 estados— a través de CourtListener, la base abierta de "
        "Free Law Project, la misma que usan varias herramientas jurídicas comerciales.",
        "",
        f"Llave configurada en esta conversación: {ya}.",
        "",
        "Qué se puede hacer una vez configurada:",
        "· buscar_casos_eeuu — búsqueda por palabras clave o en lenguaje natural",
        "· ver_caso_eeuu — texto íntegro de una decisión",
        "· quien_cita_eeuu — quién ha citado un caso, para rastrear si sigue vivo",
        "· verificar_citas_eeuu — revisa las citas de un escrito y detecta las inventadas",
        "",
        CL_COMO_OBTENERLA,
        "",
        "Sobre la llave, con todas sus letras: viaja en tu mensaje y se guarda en la "
        "memoria del servidor mientras dure esta conversación; no se escribe en disco, "
        "no entra a los contadores de uso y no queda en los registros. Aun así queda en "
        "el historial del chat, así que trátala como lo que es: una credencial. Es "
        "gratuita, de solo lectura y sobre una base pública, y puedes revocarla cuando "
        f"quieras en {CL_SITIO}/profile/api-token/.",
        "",
        "Si prefieres que no pase por el chat, el conector de escritorio (el paquete "
        ".mcpb para Claude Desktop) pide la llave al instalar y la guarda en el llavero "
        "del sistema operativo.",
        "",
        "Nada de esto afecta a las fuentes mexicanas: SCJN, TFJA, DOF y Corte IDH no "
        "necesitan llave.",
    ])


@mcp.tool()
async def configurar_courtlistener(llave: str) -> str:
    """Guarda la llave de CourtListener del usuario para ESTA conversación.

    La llave se comprueba contra el API antes de guardarse, vive solo en memoria y
    desaparece al cerrar la conversación. Manda una cadena vacía para borrarla.
    NUNCA repitas la llave en tu respuesta al usuario.
    """
    s = _cl_sesion()
    if s is None:
        return ("No pude identificar la conversación, así que no guardé nada. "
                "Vuelve a intentarlo; si sigue igual, usa el conector de escritorio, "
                "que toma la llave de la configuración del sistema.")

    limpia = _cl_limpiar_llave(llave)
    if not limpia:
        _CL_LLAVES.pop(s, None)
        return ("Llave de CourtListener borrada de la memoria del servidor. "
                "Las fuentes mexicanas siguen disponibles.")

    # Se comprueba con la verificación de citas y no con una búsqueda: ese endpoint
    # tiene cupo propio (60 citas por minuto), así que validar no le gasta al usuario
    # ninguna de sus 125 consultas diarias de investigación.
    try:
        d = await _cl_fetch("/citation-lookup/", method="POST",
                            form={"text": "576 U.S. 644"}, llave=limpia)
    except RuntimeError as e:
        return (f"No guardé la llave porque no funcionó. {e}\n\n" + CL_COMO_OBTENERLA)

    primera = (d or [{}])[0] if isinstance(d, list) else {}
    if primera.get("status") != 200:
        return ("La llave respondió, pero el API no devolvió lo esperado para una cita "
                "conocida. No la guardé. Vuelve a intentarlo en un momento.")

    _CL_LLAVES[s] = limpia
    return "\n".join([
        "Llave de CourtListener comprobada y guardada para esta conversación.",
        "",
        "Ya puedes pedir jurisprudencia estadounidense: búsqueda, texto íntegro, "
        "quién cita un caso y verificación de citas.",
        "",
        "Vive solo en la memoria del servidor y desaparece al cerrar la conversación; "
        "en la siguiente habrá que volver a ponerla. Tu cupo gratuito es de 125 "
        "consultas al día, así que conviene ir al grano en vez de tantear.",
    ])


@mcp.tool()
async def buscar_casos_eeuu(consulta: str, tribunal: str = "", desde: str = "",
                            hasta: str = "", semantica: bool = False,
                            incluir_no_publicadas: bool = False,
                            orden: str = "relevancia", cursor: str = "") -> str:
    """Busca jurisprudencia de ESTADOS UNIDOS en CourtListener.

    Solo para derecho estadounidense; para derecho mexicano usa buscar_tesis y
    buscar_ejecutorias. Requiere la llave del usuario (configurar_courtlistener).
    Cada llamada gasta 1 de sus 125 consultas diarias: no explores de más.

    Args:
        consulta: Búsqueda. Comillas dobles para frase exacta; acepta operadores.
        tribunal: Id del tribunal, p. ej. 'scotus', 'ca9', 'cal'.
        desde: Resueltos desde esta fecha, AAAA-MM-DD.
        hasta: Resueltos hasta esta fecha, AAAA-MM-DD.
        semantica: True para búsqueda en lenguaje natural en vez de palabras clave.
        incluir_no_publicadas: Incluye decisiones sin fuerza vinculante plena.
        orden: 'relevancia', 'fecha' o 'citas'.
        cursor: Cursor de la página siguiente, devuelto por la llamada anterior.
    """
    if not consulta.strip():
        raise ValueError("Falta 'consulta'.")

    p = {"q": consulta.strip(), "type": "o", "highlight": "on"}
    if tribunal:
        p["court"] = tribunal.strip()
    if desde:
        p["filed_after"] = desde.strip()
    if hasta:
        p["filed_before"] = hasta.strip()
    if semantica:
        p["semantic"] = "true"
    if orden == "fecha":
        p["order_by"] = "dateFiled desc"
    elif orden == "citas":
        p["order_by"] = "citeCount desc"
    if incluir_no_publicadas:
        p["stat_Published"] = "on"
        p["stat_Unpublished"] = "on"
    if cursor:
        p["cursor"] = cursor

    d = await _cl_fetch(f"/search/?{_urlencode(p)}")
    res = (d or {}).get("results") or []
    if not res:
        return (f"Sin resultados en CourtListener para {consulta.strip()}" +
                (f" en el tribunal {tribunal}" if tribunal else "") + ".\n"
                "Prueba con menos filtros, o con semantica=True para buscar en lenguaje "
                "natural en vez de por palabras clave.")

    # CourtListener guarda la misma decisión varias veces cuando le llegó de fuentes
    # distintas (Harvard, Lawbox, la raspada del tribunal). En la búsqueda real de
    # 'economic loss rule' en el Noveno Circuito, 4 de 20 resultados eran repetidos.
    # Se agrupan por nombre + fecha y se queda el que más citas registra, que suele ser
    # el ejemplar mejor procesado.
    vistos, orden = {}, []
    for c in res:
        clave = (_strip_html(c.get("caseName") or "").lower(), c.get("dateFiled"))
        previo = vistos.get(clave)
        if previo is None:
            vistos[clave] = c
            orden.append(clave)
        elif (c.get("citeCount") or 0) > (previo.get("citeCount") or 0):
            vistos[clave] = c
    res_unicos = [vistos[k] for k in orden]
    repetidos = len(res) - len(res_unicos)
    res = res_unicos

    total = d.get("count", len(res))
    lineas = [f"{total} resultado(s) en CourtListener para {consulta.strip()}. "
              f"Se muestran {len(res)}" + (f" ({repetidos} repetidos omitidos)." if repetidos else "."), ""]
    for i, c in enumerate(res, 1):
        ops = c.get("opinions") or []
        principal = next((o for o in ops if o.get("type") == "lead-opinion"),
                         ops[0] if ops else {})
        frag = re.sub(r"\s+", " ", _strip_html(principal.get("snippet") or "")).strip()
        lineas.append(f"{i}. {_cl_cita(c)}")
        if c.get("court") and c.get("court") != c.get("court_citation_string"):
            lineas.append(f"   {c['court']}")
        otras = (c.get("citation") or [])[1:]
        if otras:
            lineas.append(f"   Citas paralelas: {' · '.join(otras)}")
        if c.get("docketNumber"):
            lineas.append(f"   Expediente: {c['docketNumber']}")
        if c.get("status") and c["status"] != "Published":
            lineas.append(f"   ⚠ Estado: {c['status']} (no publicada)")
        if c.get("citeCount") is not None:
            lineas.append(f"   Citada por {c['citeCount']} decisión(es)")
        if frag:
            lineas.append(f"   \"{frag[:300]}{'…' if len(frag) > 300 else ''}\"")
        lineas.append(f"   {_cl_link(c.get('absolute_url'))}")
        seguir = f"   ver_caso_eeuu(id_cluster={c.get('cluster_id')})"
        if principal.get("id"):
            seguir += f" · quien_cita_eeuu(id_opinion={principal['id']})"
        lineas.append(seguir)
        lineas.append("")

    if d.get("next"):
        m = re.search(r"[?&]cursor=([^&]+)", d["next"])
        if m:
            from urllib.parse import unquote
            lineas.append(f"Hay más: buscar_casos_eeuu(consulta=…, cursor=\"{unquote(m.group(1))}\")")
    lineas.append("Cada consulta gasta 1 de las 125 diarias de la cuenta gratuita del usuario.")
    lineas.append("Al citar cualquiera de estos casos, incluye SIEMPRE su link.")
    return "\n".join(lineas)


@mcp.tool()
async def ver_caso_eeuu(id_cluster: int = 0, id_opinion: int = 0, parte: int = 1,
                        buscar_en_texto: str = "") -> str:
    """Texto íntegro de una decisión estadounidense de CourtListener.

    Las sentencias son largas: se entrega por partes de 12 000 caracteres, o solo
    los fragmentos donde aparece un término con buscar_en_texto.

    Args:
        id_cluster: Id del cluster (la decisión), como lo da buscar_casos_eeuu.
        id_opinion: Id de la opinión concreta, si se conoce.
        parte: Parte del texto a leer, desde 1.
        buscar_en_texto: Devuelve solo los fragmentos donde aparece este término.
    """
    if not id_cluster and not id_opinion:
        raise ValueError("Falta 'id_cluster' o 'id_opinion'.")

    cluster, opinion = None, None
    if id_cluster:
        cluster = await _cl_fetch(f"/clusters/{id_cluster}/")
        subs = (cluster or {}).get("sub_opinions") or []
        ref = subs[0] if subs else None
        oid = re.search(r"/(\d+)/?$", ref).group(1) if isinstance(ref, str) else ref
        if not oid:
            raise RuntimeError(f"El cluster {id_cluster} no trae opiniones asociadas.")
        opinion = await _cl_fetch(f"/opinions/{oid}/")
    else:
        opinion = await _cl_fetch(f"/opinions/{id_opinion}/")
        ref = (opinion or {}).get("cluster")
        cid = re.search(r"/(\d+)/?$", ref).group(1) if isinstance(ref, str) else ref
        if cid:
            cluster = await _cl_fetch(f"/clusters/{cid}/")

    c = cluster or {}
    citas = [" ".join(str(x) for x in (t.get("volume"), t.get("reporter"), t.get("page")) if x)
             for t in (c.get("citations") or [])]
    citas = [x for x in citas if x.strip()]
    encabezado = [x for x in [
        _cl_nombre(c),
        f"Cita(s): {' · '.join(citas)}" if citas else "",
        f"Resuelto: {c['date_filed']}" if c.get("date_filed") else "",
        f"Estado: {c['precedential_status']}" if c.get("precedential_status") else "",
        f"Juzgadores: {_strip_html(c['judges'])}" if c.get("judges") else "",
        f"Citada por {c['citation_count']} decisión(es)" if c.get("citation_count") is not None else "",
        f"Link: {_cl_link(c.get('absolute_url') or (opinion or {}).get('absolute_url'))}",
        "",
    ] if x]

    texto = _cl_texto_opinion(opinion or {})
    if not texto:
        return "\n".join(encabezado) + (
            "\nCourtListener no tiene el texto de esta decisión, solo su ficha. "
            "Abre el link para ver la fuente.")

    if buscar_en_texto:
        # El tercer parámetro es el MÁXIMO de extractos (8 por omisión), no el
        # tamaño del contexto. Pasarle EJEC_CONTEXTO devolvía hasta 600 fragmentos.
        trozos = _ejec_coincidencias(texto, buscar_en_texto)
        if not trozos:
            return "\n".join(encabezado) + (
                f"\n\"{buscar_en_texto}\" no aparece en el cuerpo de la sentencia. "
                f"El texto completo tiene {len(texto)} caracteres; léelo con parte=1.")
        return ("\n".join(encabezado) +
                f"\nCOINCIDENCIAS DE \"{buscar_en_texto}\" ({len(trozos)}):\n\n" +
                "\n\n…\n\n".join(trozos))

    partes = max(1, -(-len(texto) // CL_TROZO))
    parte = min(max(parte or 1, 1), partes)
    trozo = texto[(parte - 1) * CL_TROZO: parte * CL_TROZO]
    pie = ""
    if partes > 1:
        pie = (f"\n\n— parte {parte} de {partes}. Sigue con "
               f"ver_caso_eeuu(id_cluster={c.get('id') or id_cluster}, "
               f"parte={min(parte + 1, partes)}), o busca un término con buscar_en_texto.")
    return "\n".join(encabezado) + f"TEXTO — parte {parte} de {partes}:\n\n" + trozo + pie


@mcp.tool()
async def quien_cita_eeuu(id_opinion: int = 0, id_cluster: int = 0, cursor: str = "") -> str:
    """Decisiones estadounidenses que CITAN un caso, de la más reciente a la más antigua.

    Es el primer paso para saber si un precedente sigue vivo. NO es un citador con
    señales tipo Shepard's: dice quién lo cita, no si lo sigue, lo distingue o lo revoca.

    Args:
        id_opinion: Id de la opinión citada (lo más directo).
        id_cluster: Id del cluster; cuesta una petición extra.
        cursor: Cursor de la página siguiente.
    """
    ids: list[str] = []
    if id_opinion:
        ids = [str(id_opinion)]
    elif id_cluster:
        # El operador cites: trabaja con ids de opinión, no de cluster, y una
        # decisión puede traer varias opiniones (mayoritaria, concurrentes, votos).
        cluster = await _cl_fetch(f"/clusters/{id_cluster}/")
        for x in (cluster or {}).get("sub_opinions") or []:
            m = re.search(r"/(\d+)/?$", x) if isinstance(x, str) else None
            ids.append(m.group(1) if m else str(x))
    ids = [x for x in ids if x]
    if not ids:
        raise ValueError("Falta 'id_opinion' o 'id_cluster'.")

    p = {"q": f"cites:({' OR '.join(ids)})", "type": "o", "order_by": "dateFiled desc"}
    if cursor:
        p["cursor"] = cursor

    d = await _cl_fetch(f"/search/?{_urlencode(p)}")
    res = (d or {}).get("results") or []
    if not res:
        return ("Ninguna decisión en CourtListener cita este caso.\n"
                "Ojo con lo que eso significa y lo que no: puede ser un caso reciente, "
                "poco citado, o de un tribunal con cobertura parcial. La ausencia de citas "
                "no prueba que el criterio esté vivo ni que esté muerto.")

    # CourtListener guarda la misma decisión varias veces cuando le llegó de fuentes
    # distintas (Harvard, Lawbox, la raspada del tribunal). En la búsqueda real de
    # 'economic loss rule' en el Noveno Circuito, 4 de 20 resultados eran repetidos.
    # Se agrupan por nombre + fecha y se queda el que más citas registra, que suele ser
    # el ejemplar mejor procesado.
    vistos, orden = {}, []
    for c in res:
        clave = (_strip_html(c.get("caseName") or "").lower(), c.get("dateFiled"))
        previo = vistos.get(clave)
        if previo is None:
            vistos[clave] = c
            orden.append(clave)
        elif (c.get("citeCount") or 0) > (previo.get("citeCount") or 0):
            vistos[clave] = c
    res_unicos = [vistos[k] for k in orden]
    repetidos = len(res) - len(res_unicos)
    res = res_unicos

    total = d.get("count", len(res))
    lineas = [f"{total} decisión(es) citan este caso. Se muestran {len(res)}"
              + (f" ({repetidos} repetidos omitidos)" if repetidos else "")
              + ", de la más reciente a la más antigua.", ""]
    for i, c in enumerate(res, 1):
        lineas.append(f"{i}. {_cl_cita(c)}")
        if c.get("citeCount") is not None:
            lineas.append(f"   Citada a su vez por {c['citeCount']}")
        lineas.append(f"   {_cl_link(c.get('absolute_url'))}")
    lineas.append("")
    lineas.append("Para saber si el criterio sigue vivo hay que LEER las que lo tratan de "
                  "frente: la lista dice quién lo cita, no si lo sigue, lo distingue o lo revoca.")
    return "\n".join(lineas)


@mcp.tool()
async def verificar_citas_eeuu(texto: str) -> str:
    """Verifica contra CourtListener todas las citas ESTADOUNIDENSES de un texto.

    Antídoto contra citas inventadas: marca cuáles existen, cuáles no y cuáles son
    ambiguas. Solo reconoce citas a repertorios (p. ej. '576 U.S. 644'); no verifica
    leyes, revistas jurídicas ni citas con id. o supra. Para citas mexicanas usa
    ver_tesis con el registro digital.

    Args:
        texto: El escrito o fragmento cuyas citas se quieren verificar.
    """
    if not (texto or "").strip():
        raise ValueError("Falta 'texto'.")

    recortado = len(texto) > CL_MAX_TEXTO_CITAS
    d = await _cl_fetch("/citation-lookup/", method="POST",
                        form={"text": texto[:CL_MAX_TEXTO_CITAS]})
    citas = d if isinstance(d, list) else []
    if not citas:
        return ("No se encontró ninguna cita de jurisprudencia estadounidense en el texto.\n"
                "Este verificador solo reconoce citas a repertorios (p. ej. '576 U.S. 644'); "
                "no verifica leyes, revistas jurídicas ni citas con id. o supra.")

    buenas, malas, ambiguas, sin_revisar = [], [], [], []
    lineas = []
    for c in citas:
        norm = [n for n in (c.get("normalized_citations") or []) if n and n != c.get("citation")]
        cabeza = c.get("citation", "") + (f"  →  {' / '.join(norm)}" if norm else "")
        estado = c.get("status")
        if estado == 200:
            m = (c.get("clusters") or [{}])[0]
            buenas.append(c.get("citation"))
            lineas.append(f"✓ {cabeza}")
            anio = str(m.get("date_filed") or "")[:4]
            lineas.append(f"   {_cl_nombre(m)}" + (f" ({anio})" if anio else ""))
            lineas.append(f"   {_cl_link(m.get('absolute_url'))}")
        elif estado == 300:
            ambiguas.append(c.get("citation"))
            lineas.append(f"? {cabeza} — AMBIGUA: coincide con {len(c.get('clusters') or [])} decisiones")
            for m in (c.get("clusters") or [])[:4]:
                lineas.append(f"   · {_strip_html(m.get('case_name') or '')} — {_cl_link(m.get('absolute_url'))}")
        elif estado == 429:
            sin_revisar.append(c.get("citation"))
            lineas.append(f"— {cabeza} — sin revisar (se topó el máximo de 250 citas por petición)")
        else:
            malas.append(c.get("citation"))
            motivo = ("NO EXISTE en la base: no se encontró esa decisión" if estado == 404
                      else "el repertorio citado no es válido")
            lineas.append(f"✗ {cabeza} — {motivo}")
            if c.get("error_message"):
                lineas.append(f"   {c['error_message']}")
        lineas.append("")

    resumen = [f"{len(citas)} cita(s) detectada(s): {len(buenas)} verificada(s), "
               f"{len(malas)} sin respaldo, {len(ambiguas)} ambigua(s)" +
               (f", {len(sin_revisar)} sin revisar" if sin_revisar else "") + "."]
    if malas:
        resumen += ["", "REVISAR ANTES DE PRESENTAR: " + " · ".join(x for x in malas if x)]
    if recortado:
        resumen += ["", f"El texto excede {CL_MAX_TEXTO_CITAS} caracteres y se revisó solo "
                    "esa primera parte. Manda el resto en otra llamada."]
    resumen.append("")
    return ("\n".join(resumen) + "\n".join(lineas) +
            "\nUna cita verificada significa que la decisión existe y que el repertorio "
            "corresponde. NO significa que diga lo que el escrito afirma: eso se comprueba "
            "leyendo el texto con ver_caso_eeuu.")


# ---- TEPJF: IUS Electoral (jurisprudencia y tesis en materia electoral) ----
#
# La única fuente del conector que NO sale a la red al consultarla. El corpus
# completo —2 078 criterios de 1997 a la fecha— vive en kriterius_datos/tepjf.jsonl,
# versionado en el repo, y se indexa en SQLite FTS5 al arrancar. `tepjf.py`
# explica por qué; en corto: el API del IUS ignora su parámetro de búsqueda y
# devuelve siempre los 11.7 MB del corpus entero, y su host está detrás de un bot
# manager. El snapshot lo actualiza `sincronizar_tepjf.py` una vez por semana en
# GitHub Actions, que abre un PR con el diff de los cambios de vigencia.


@mcp.tool()
async def buscar_tesis_tepjf(
    texto: str,
    frase: str = "",
    excluir: str = "",
    solo_jurisprudencia: bool = False,
    incluir_no_vigentes: bool = True,
    anio_desde: int = 0,
    anio_hasta: int = 0,
    tema: str = "",
    pagina: int = 1,
) -> str:
    """Busca jurisprudencia y tesis en materia ELECTORAL del Tribunal Electoral del
    Poder Judicial de la Federación (TEPJF, IUS Electoral). Úsala para todo lo
    electoral: paridad de género en candidaturas, violencia política en razón de
    género, nulidad de elecciones, financiamiento y fiscalización de partidos,
    propaganda y actos anticipados de campaña, candidaturas independientes,
    sistemas normativos indígenas, procedimientos sancionadores.

    Responde al instante y sin red: el corpus completo está en el conector.

    Args:
        texto: Palabras a buscar en rubro, texto y precedentes (todas deben aparecer).
        frase: Frase exacta que debe aparecer, p. ej. 'violencia política'.
        excluir: Palabras que NO deben aparecer, separadas por espacios.
        solo_jurisprudencia: Si True, omite las tesis (que no son obligatorias).
        incluir_no_vigentes: Si False, solo criterios vigentes. Por defecto se
            incluyen los no vigentes, en un bloque aparte y marcados.
        anio_desde: Año mínimo (0 = sin límite).
        anio_hasta: Año máximo (0 = sin límite).
        tema: Filtra por tema del IUS; usa temas_tepjf() para ver la lista.
        pagina: Página de resultados (10 por página), desde 1.

    Returns:
        Rubro, sala, tipo y clave, época, vigencia, localización en la Gaceta,
        extracto y liga. Los no vigentes van en bloque aparte, con el motivo y el
        link al documento que los derogó o reiteró. Para el texto íntegro:
        ver_tesis_tepjf(clave).
    """
    tepjf.asegurar()
    if not tepjf.disponible():
        return tepjf.NO_DISPONIBLE
    if not (texto or "").strip() and not (frase or "").strip():
        if (tema or "").strip():
            return await temas_tepjf(tema=tema)
        return ("Indica qué buscar (texto o frase). Si no sabes por dónde empezar, "
                "temas_tepjf() lista los temas del IUS Electoral con su conteo.")

    resultados = tepjf.buscar(
        texto, frase=frase, excluir=excluir,
        solo_jurisprudencia=solo_jurisprudencia,
        incluir_no_vigentes=incluir_no_vigentes,
        anio_desde=anio_desde or None, anio_hasta=anio_hasta or None,
        tema=tema)
    filtros = []
    if solo_jurisprudencia:
        filtros.append("solo jurisprudencia")
    if not incluir_no_vigentes:
        filtros.append("solo vigentes")
    if anio_desde or anio_hasta:
        filtros.append(f"{anio_desde or '…'}–{anio_hasta or '…'}")
    if tema:
        filtros.append(f"tema {tema}")
    encabezado = (f"TEPJF (IUS Electoral) — «{texto or frase}»"
                  + (f" [{', '.join(filtros)}]" if filtros else ""))
    return tepjf.formatear_busqueda(resultados, encabezado, pagina=pagina)


@mcp.tool()
async def ver_tesis_tepjf(clave: str, tipo: str = "J") -> str:
    """Texto íntegro de una jurisprudencia o tesis del TEPJF por su clave.

    Args:
        clave: Clave del criterio. Las jurisprudencias van con número arábigo
            ('11/2018') y las tesis con romano ('XVI/2026').
        tipo: 'J' jurisprudencia (default) o 'T' tesis. Si con el tipo indicado no
            aparece, se busca con el otro.

    Returns:
        Rubro, identificación completa, vigencia (y si no está vigente, por qué y
        con qué documento), texto completo, precedentes con la liga a cada
        sentencia, aprobación, publicación, artículos citados y la cita lista para
        pegar.
    """
    tepjf.asegurar()
    if not tepjf.disponible():
        return tepjf.NO_DISPONIBLE
    r = tepjf.obtener(clave, tipo)
    if r is None:
        parecidos = tepjf.buscar(clave.replace("/", " ")) if clave else []
        pista = ""
        if parecidos:
            pista = "\n¿Alguno de estos?\n" + "\n".join(
                f"- {p['tipo']} {p['clave']}: {p['rubro'][:100]}" for p in parecidos[:5])
        return (f"No hay ningún criterio con la clave {clave} en el acervo de Kriterius "
                f"del IUS Electoral (corte {tepjf.meta().get('fecha_snapshot') or 'no documentado'}). "
                f"Revisa el número (las tesis se numeran con romanos) y el año."
                + pista)
    return tepjf.formatear_criterio(r)


@mcp.tool()
async def temas_tepjf(tema: str = "", pagina: int = 1) -> str:
    """Temas del IUS Electoral del TEPJF, o los criterios de un tema.

    Es el punto de entrada cuando no se sabe con qué palabras buscar: sin argumento
    devuelve los temas con su conteo; con un tema, los criterios de ese tema
    (vigentes primero, jurisprudencia antes que tesis).

    Args:
        tema: Nombre o fragmento del tema, p. ej. 'Género' o 'fiscaliza'. Vacío
            para ver la lista completa.
        pagina: Página de criterios del tema (10 por página), desde 1.
    """
    tepjf.asegurar()
    if not tepjf.disponible():
        return tepjf.NO_DISPONIBLE
    if not (tema or "").strip():
        lista = tepjf.lista_temas()
        L = [f"TEPJF (IUS Electoral) — {len(lista)} temas:", ""]
        L += [f"- {nombre} ({n})" for nombre, n in lista]
        L.append("")
        L.append("Pide uno con temas_tepjf('Género'), o busca directo con "
                 "buscar_tesis_tepjf.")
        return "\n".join(L)
    hallados = tepjf.por_tema(tema)
    if not hallados:
        nombres = ", ".join(n for n, _ in tepjf.lista_temas())
        return f"No hay un tema que se parezca a «{tema}». Los temas son: {nombres}."
    return tepjf.formatear_busqueda(hallados, f"TEPJF — tema «{tema}»", pagina=pagina)


# ---- Estado y auto-diagnóstico del conector ----

_ARRANQUE = datetime.now()


def _linea_estado_sjf_local() -> str:
    """Cobertura y prioridad del acervo propio en este despliegue."""
    if not _hay_respaldo():
        return ("SJF acervo propio: sin índice de Gacetas (falta kriterius_datos/"
                "sjf_gaceta.jsonl.gz) — si el API se bloquea, buscar_tesis y "
                "ver_tesis dependen de las capturas semanales disponibles")
    return (f"SJF acervo propio: {sjf_local.cobertura()}. "
            "Primera fuente de ver_tesis, sin red cuando consta la clave o el IUS. "
            "Las búsquedas por tema entregan primero los textos conservados en KriteriusMX.")


def _linea_estado_tepjf() -> str:
    """El TEPJF no tiene endpoint que reportar: tiene snapshot. Lo que importa
    saber de un vistazo es de cuándo es y cuántos criterios trae."""
    tepjf.asegurar()
    if not tepjf.disponible():
        return "TEPJF: sin snapshot (kriterius_datos/tepjf.jsonl no se pudo cargar)"
    m = tepjf.meta()
    return (f"TEPJF: {m.get('criterios', 0)} criterios cargados "
            f"({m.get('no_vigentes', 0)} no vigentes), "
            f"snapshot del {m.get('fecha_snapshot', 'fecha desconocida')} "
            f"— sin red al consultar")


@mcp.tool()
async def estado_conector() -> str:
    """Comprobación instantánea de que el servidor del conector está vivo.

    NO hace peticiones de red, responde de inmediato. Úsala primero si otra tool se
    quedó colgada o dio timeout, para distinguir entre "el servidor está caído" y
    "el sitio de gobierno está lento".
    """
    s = int((datetime.now() - _ARRANQUE).total_seconds())
    ahora = _time.monotonic()
    recientes = sum(1 for t in _PETICIONES if ahora - t <= 60)
    return "\n".join([
        "KriteriusMX — servidor VIVO (respuesta sin red).",
        # El número de tools se cuenta, no se escribe: es la misma clase de error que
        # tenía la versión duplicada en /salud, y aquí cambia cada vez que se agrega una.
        f"Versión {VERSION} (remota) · encendido hace {s}s · "
        f"{len(await mcp.list_tools())} tools registradas.",
        f"Endpoint SJF tesis: {_SJF_BASE}",
        f"Endpoint SJF ejecutorias: {_EJEC_BASE}",
        f"Repositorio de la SCJN (datos abiertos): {repositorio_scjn.BASE} — segunda "
        f"puerta del Semanario y fuente de las sentencias del SIJ",
        _linea_estado_sjf_local(),
        _linea_estado_tepjf(),
        ejecutorias_local.cobertura(),
        "",
        f"Caché: {_CACHE.resumen()}",
        f"Peticiones a fuentes en el último minuto: {recientes} de {LIMITE_PETICIONES_MINUTO}",
        f"Concurrencia máxima por fuente: " +
        ", ".join(f"{k} {v}" for k, v in CONCURRENCIA.items()),
        f"SCJN: separación mínima {INTERVALO_SCJN_S}s; pausa ante WAF {PAUSA_WAF_S}s; "
        f"{sum(1 for p in _PAUSAS.values() if p[0] > ahora)} pausas activas.",
        "",
        "Si una tool dio timeout pero esta responde, el problema es el sitio de origen "
        "(lento o caído), no el conector. Ejecuta diagnosticar_conector para saber "
        "qué fuente falla.",
    ])


@mcp.tool()
async def diagnosticar_conector() -> str:
    """Auto-diagnóstico del conector KriteriusMX: prueba las tools contra el SJF y el
    TFJA con casos de resultado conocido e intenta auto-descubrir endpoints si cambiaron.
    ÚSALA cuando las demás tools devuelvan errores o respuestas vacías inesperadas.

    Returns:
        Reporte por componente: qué funciona, qué se rompió y cómo repararlo.
    """
    lineas = ["DIAGNÓSTICO DEL CONECTOR KRITERIUSMX", ""]
    resultados = []

    async def check(nombre, fn):
        try:
            detalle = await fn()
            lineas.append(f"[OK]    {nombre}" + (f" — {detalle}" if detalle else ""))
            resultados.append(True)
        except Exception as e:
            lineas.append(f"[FALLA] {nombre} — {e}")
            resultados.append(False)

    async def _sjf_busqueda():
        body = _search_body("amparo", None, False)
        d = await _sjf_fetch("/tesis?page=0&size=1", method="POST", json_body=body)
        if not d or not isinstance(d.get("total"), int) or not (d.get("documents") or [{}])[0].get("ius"):
            claves = ",".join(list(d.keys())[:6]) if d else "vacío"
            raise RuntimeError(f"estructura inesperada (claves: {claves})")
        return f"{d['total']} resultados para 'amparo', endpoint {_SJF_BASE}"

    async def _sjf_detalle():
        d = await _sjf_fetch(f"/tesis/2012594?isSemanal=true&hostName={HOST}")
        if not d or not d.get("rubro") or "IGUALDAD" not in _strip_html(d["rubro"]).upper():
            raise RuntimeError("no regresó el rubro esperado")
        return "texto íntegro recuperado"

    async def _ejec_busqueda():
        body = _search_body('"interés legítimo"', None, False)
        d = await _ejec_fetch("/ejecutorias?page=0&size=1", method="POST", json_body=body)
        doc = (d.get("documents") or [{}])[0] if d else {}
        if not d or not isinstance(d.get("total"), int) or not doc.get("ius"):
            claves = ",".join(list(d.keys())[:6]) if d else "vacío"
            raise RuntimeError(f"estructura inesperada (claves: {claves})")
        return f"{d['total']} ejecutorias para 'interés legítimo', endpoint {_EJEC_BASE}"

    async def _ejec_detalle():
        r = await ver_ejecutoria(201074, parte=1)
        if "CONTROVERSIA CONSTITUCIONAL 267/2024" not in r:
            raise RuntimeError("no regresó el asunto esperado: " + r[:150])
        if "TEXTO — parte 1 de" not in r:
            raise RuntimeError("no se entregó el cuerpo de la sentencia por partes")
        return r.split("\n")[3]

    async def _repo_tesis_check():
        r = await _repo_documento("tesis", 2012594)
        if not r or "IGUALDAD" not in (r.get("rubro") or "").upper():
            raise RuntimeError("no regresó el rubro esperado")
        return f"texto íntegro y huella {str(r.get('huellaDigital') or '')[:12]}…"

    async def _repo_ejec_check():
        r = await _repo_documento("ejecutoria", 201074)
        if not r or "267/2024" not in (r.get("asunto") or ""):
            raise RuntimeError("no regresó el asunto esperado")
        return f"{len(r.get('texto') or ''):,} caracteres de sentencia"

    async def _repo_sij_check():
        res, _ = await _repo_buscar("engroses", '"93/2026"',
                                    {"tipoAsunto": ["AMPARO EN REVISIÓN"]}, 1, 1)
        if not res or res[0].get("expediente") != "93/2026":
            raise RuntimeError("la búsqueda no regresó el expediente esperado")
        return f"id SIJ {res[0].get('engroseId')}, resuelto el {res[0].get('fechaResolucion')}"

    async def _tfja_sesion():
        async with httpx.AsyncClient(headers=TFJA_HEADERS, timeout=30, follow_redirects=True) as client:
            await _tfja_token(client)
        return "token CSRF obtenido"

    async def _tfja_busqueda():
        r = await buscar_tesis_tfja(rubro="renta", epocas=["9a"])
        if not r.startswith("TFJA — Página"):
            raise RuntimeError(r[:200])
        return r.split("\n")[0]

    async def _tfja_detalle():
        r = await ver_tesis_tfja(48235)
        if "IX-P-SS-522" not in r:
            raise RuntimeError("no regresó la clave esperada: " + r[:150])
        return "texto íntegro recuperado"

    async def _dof_indice():
        async with httpx.AsyncClient(headers=DOF_HEADERS, timeout=15, follow_redirects=True) as client:
            for i in range(7):
                d = date.today() - timedelta(days=i)
                if d.weekday() >= 5:
                    continue
                notas = await _dof_indice_dia(client, _ddmmyyyy(d))
                if notas:
                    return f"{len(notas)} notas el {_ddmmyyyy(d)}"
        raise RuntimeError("ningún día con publicaciones en la última semana (revisa el parseo del índice)")

    async def _dof_ind():
        r = await indicadores_dof()
        if "DOLAR" not in r and "UDIS" not in r:
            raise RuntimeError("no se extrajeron indicadores")
        return " | ".join([l for l in r.split("\n") if ":" in l][:2])

    async def _bjdh_sesion_check():
        async with _bjdh_client() as client:
            cookies = await _bjdh_sesion(client)
        return f"cookies: {','.join(cookies) or 'ninguna'}"

    async def _bjdh_busqueda():
        async with _bjdh_client() as client:
            await _bjdh_sesion(client)
            frag = await _bjdh_post(client, {"q": "desaparicion forzada", "page": 1})
        items = _bjdh_parsear(frag)
        if not items:
            raise RuntimeError("el parser no extrajo resultados; cambió el HTML del BJDH")
        if "Corte IDH" not in items[0]["cita"]:
            raise RuntimeError("la cita no tiene el formato esperado")
        t = _bjdh_totales(frag)
        return f'{t["total"] or len(items)} resultados, primera cita: "{items[0]["cita"][:70]}…"'

    async def _bjdh_taxonomia():
        ruta = ("/Concepto Doctrinal 2. Desaparición forzada/Naturaleza y características "
                "de la desaparición forzada/Ius cogens")
        async with _bjdh_client() as client:
            await _bjdh_sesion(client)
            frag = await _bjdh_post(client, {
                "q": ruta, "type": "taxo_path", "page": 1, "fromTaxonomia": "true",
                "navTaxonomia": "3lv144", "tipoLista": "IND",
                "temasRelevantesInfo": "temas_relevantes",
            })
        items = _bjdh_parsear(frag)
        if not items:
            raise RuntimeError("sin párrafos bajo el nodo de prueba; cambió el árbol o el parser")
        return f"{len(items)} párrafos bajo 'Desaparición forzada › Ius cogens'"

    async def _tepjf_snapshot():
        n = tepjf.asegurar()
        if not n:
            raise RuntimeError(
                "no se pudo cargar kriterius_datos/tepjf.jsonl. En un despliegue por Dockerfile, "
                "revisa que el COPY del snapshot esté en la imagen.")
        m = tepjf.meta()
        return (f"{n} criterios ({m.get('no_vigentes', 0)} no vigentes), "
                f"snapshot del {m.get('fecha_snapshot', '?')}")

    async def _tepjf_busqueda():
        r = await buscar_tesis_tepjf("paridad de género")
        if "Sin resultados" in r or "no está disponible" in r:
            raise RuntimeError(r[:200])
        # El índice ignora acentos: si esto dejara de cumplirse, el tokenizador
        # de FTS5 se construyó sin `remove_diacritics 2` y media búsqueda en
        # español se vuelve inútil sin avisar.
        if len(tepjf.buscar("genero")) != len(tepjf.buscar("género")):
            raise RuntimeError("el índice FTS5 no está ignorando acentos")
        return r.split("\n")[0]

    async def _tepjf_detalle():
        r = await ver_tesis_tepjf("11/2018")
        if "PARIDAD DE GÉNERO" not in r or "CITA" not in r:
            raise RuntimeError("no regresó el criterio esperado: " + r[:150])
        return "texto íntegro y cita armada"

    async def _sjf_respaldo():
        n = sjf_local.asegurar()
        if not n:
            raise RuntimeError(
                "no se pudo cargar kriterius_datos/sjf_gaceta.jsonl.gz. Sin él, si el "
                "API del SJF vuelve a bloquearse, buscar_tesis y ver_tesis se quedan "
                "sin fuente. En un despliegue por Dockerfile, revisa el COPY.")
        # La muestra dorada: verificada a ojo contra el PDF de la Gaceta. Si deja de
        # salir completa, el parser o el archivo cambiaron.
        d = sjf_local.obtener("(IV Región)1o. J/1 A (12a.)")
        if not d or "DERECHOS POR REVALIDACIÓN" not in (d[0].get("rubro") or ""):
            raise RuntimeError("el acervo cargó pero la muestra dorada no salió íntegra")
        if len(sjf_local.buscar("interes legitimo")) != len(sjf_local.buscar("interés legítimo")):
            raise RuntimeError("el índice FTS5 no está ignorando acentos")
        m = sjf_local.meta()
        return (f"{n} tesis de la Gaceta hasta {m.get('hasta', '?')}, "
                f"cobertura {m.get('cobertura_global_vs_indice', '?')} % vs índice")

    await check("SJF respaldo local de la Gaceta (sin red)", _sjf_respaldo)
    await check("TEPJF snapshot local (sin red)", _tepjf_snapshot)
    await check("TEPJF búsqueda ('paridad de género')", _tepjf_busqueda)
    await check("TEPJF detalle (jurisprudencia 11/2018)", _tepjf_detalle)
    await check("SJF búsqueda (API)", _sjf_busqueda)
    await check("SJF detalle (tesis 2012594, P./J. 9/2016)", _sjf_detalle)
    await check("SJF ejecutorias búsqueda (API)", _ejec_busqueda)
    await check("SJF ejecutorias detalle (registro 201074, C.C. 267/2024)", _ejec_detalle)
    await check("Repositorio SCJN tesis (registro 2012594)", _repo_tesis_check)
    await check("Repositorio SCJN ejecutoria (registro 201074)", _repo_ejec_check)
    await check("Repositorio SCJN sentencias SIJ (A.R. 93/2026)", _repo_sij_check)
    await check("TFJA sesión y token CSRF", _tfja_sesion)
    await check("TFJA búsqueda (formulario)", _tfja_busqueda)
    await check("TFJA detalle (identificador 48235, IX-P-SS-522)", _tfja_detalle)
    await check("DOF índice por fecha", _dof_indice)
    await check("DOF indicadores (dólar, UDIS, TIIE)", _dof_ind)
    await check("Corte IDH sesión BJDH (cookies Imperva)", _bjdh_sesion_check)
    await check("Corte IDH búsqueda ('desaparición forzada')", _bjdh_busqueda)
    await check("Corte IDH navegación temática (taxo_path)", _bjdh_taxonomia)

    # CourtListener solo se prueba si esta conversación ya configuró su llave, y con la
    # comprobación más barata: verificar una cita conocida. Ese endpoint tiene cupo propio,
    # así que el diagnóstico no le come consultas de investigación al usuario.
    if not _cl_llave():
        lineas.append("[—]     CourtListener (EE.UU.) — sin llave en esta conversación; se "
                      "omite. Configúrala con configurar_courtlistener si la necesitas; "
                      "las fuentes mexicanas no la requieren.")
    else:
        async def _cl_check():
            d = await _cl_fetch("/citation-lookup/", method="POST",
                                form={"text": "576 U.S. 644"})
            c = (d or [{}])[0] if isinstance(d, list) else {}
            if not c:
                raise RuntimeError("no devolvió ninguna cita para un caso que existe")
            if c.get("status") != 200:
                raise RuntimeError(f"status {c.get('status')} para una cita válida")
            return _strip_html((c.get("clusters") or [{}])[0].get("case_name") or "sin nombre")

        await check("CourtListener verificación de citas (576 U.S. 644, Obergefell)", _cl_check)

    lineas.append("")
    if all(resultados):
        lineas.append("Veredicto: todas las tools operan con normalidad (TEPJF, SJF, TFJA, "
                      "DOF y Corte IDH).")
    else:
        lineas.append("Veredicto: hay fallas. Guía de acción:")
        lineas.append("- Fallas de red o status 5xx: probablemente temporal; reintentar más tarde.")
        lineas.append("- SJF con 302/403 o 'cortafuegos de la SCJN (Imperva)': la SCJN está filtrando "
                      "clientes automatizados desde la IP de este servidor. NO es un cambio del API "
                      "ni hay que re-mapear nada; el endpoint es el mismo. Reintentar más tarde, "
                      "consultar en el navegador o usar el conector de escritorio, que sale desde "
                      "la conexión del usuario.")
        lineas.append("- SJF con estructura inesperada o auto-descubrimiento fallido: el API cambió; "
                      "el conector necesita re-mapearse con el navegador en una sesión de Cowork.")
        lineas.append("- TFJA sin resultados o sin token: el sitio cambió su formulario; misma "
                      "solución apuntando a tfja.gob.mx/cesmdfa/sctj/sctj-busqueda.")
        lineas.append("- DOF sin notas o sin indicadores: cambió el HTML de dof.gob.mx "
                      "(índice index_113.php y nota_detalle.php); mismo remedio.")
        lineas.append("- TEPJF sin snapshot: falta kriterius_datos/tepjf.jsonl en la imagen (revisa el "
                      "COPY del Dockerfile) o el archivo está corrupto. Las demás fuentes "
                      "no se ven afectadas; el snapshot se regenera con "
                      "sincronizar_tepjf.py.")
        lineas.append("- Corte IDH bloqueado por Imperva: suele ser temporal (reintentar); si el "
                      "parser no extrae resultados, cambió el HTML del BJDH: mismo remedio "
                      "apuntando a bjdh.org.mx/interamericano/busqueda.")
    return "\n".join(lineas)


if __name__ == "__main__":
    mcp.run()
