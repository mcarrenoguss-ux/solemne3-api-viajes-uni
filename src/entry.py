"""API REST «Viajes a la universidad» · Taller de Programación II (Solemne 3).

Recurso: viajes (cada traslado a la universidad, con su duración y su atraso).
Base de datos: Cloudflare D1 (SQLite), conectada con el nombre DB.

Rutas:
  GET    /                  presentación de la API y lista de rutas
  GET    /viajes            lista de viajes (filtros: ?medio= ?fecha= ?estado=)
  GET    /viajes/resumen    estadísticas: puntualidad y medio de transporte más puntual
  GET    /viajes/{id}       obtiene un viaje
  POST   /viajes            crea un viaje (cuerpo JSON con los 6 campos)
  PUT    /viajes/{id}       reemplaza un viaje completo
  PATCH  /viajes/{id}       modifica solo los campos enviados
  DELETE /viajes/{id}       elimina un viaje

Protecciones:
  - 25 peticiones cada 10 segundos por IP (429 si se supera)
  - cuerpo JSON de hasta 2 KB (413 si es mayor)
  - textos de hasta 60 caracteres, rangos numéricos y fechas válidas (400)
  - máximo 100 viajes guardados (409 si la tabla está llena)
  - las lecturas devuelven como máximo 100 filas
"""
import json
import math
import re
from datetime import date
from urllib.parse import urlparse, parse_qs

from js import Object
from pyodide.ffi import to_js
from workers import Response, WorkerEntrypoint

VERSION = "1.0.0"
CAMPOS = ["ruta", "medio", "fecha", "hora_salida", "duracion_min", "atraso_min"]
MEDIOS_VALIDOS = ["Micro", "Metro", "Colectivo", "Auto", "Bicicleta", "A pie"]

# Topes: acotan cuánto puede crecer la base aunque alguien abuse de la API.
MAX_VIAJES = 100      # filas que puede tener la tabla
MAX_TEXTO = 60        # caracteres de la ruta
MAX_DURACION = 600    # minutos (10 horas)
MAX_ATRASO = 240      # minutos (4 horas)
MAX_CUERPO = 2048     # bytes del JSON recibido

# Clasificación del atraso (minutos de atraso respecto de la hora de clases).
ESTADOS_SQL = {
    "a tiempo": "atraso_min = 0",
    "atraso leve": "atraso_min BETWEEN 1 AND 10",
    "atraso grave": "atraso_min > 10",
}

RE_FECHA = re.compile(r"^\d{4}-\d{2}-\d{2}$")
RE_HORA = re.compile(r"^([01]\d|2[0-3]):[0-5]\d$")

# Cabeceras CORS: permiten que una página web de otro dominio use la API.
CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, PUT, PATCH, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}

CREAR_TABLA = """
CREATE TABLE IF NOT EXISTS viajes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ruta TEXT NOT NULL,
    medio TEXT NOT NULL,
    fecha TEXT NOT NULL,
    hora_salida TEXT NOT NULL,
    duracion_min INTEGER NOT NULL,
    atraso_min INTEGER NOT NULL
)
"""


# ---------------------------------------------------------------- utilidades
def responder(datos, estado=200, extra=None):
    """Convierte un diccionario de Python en una respuesta HTTP con JSON."""
    cabeceras = dict(CORS)
    if extra:
        cabeceras.update(extra)
    return Response.json(datos, status=estado, headers=cabeceras)


def clasificar_estado(atraso_min):
    """Estado del viaje según los minutos de atraso."""
    if atraso_min == 0:
        return "A tiempo"
    if atraso_min <= 10:
        return "Atraso leve"
    return "Atraso grave"


def con_estado(fila):
    """Agrega a la fila un campo calculado (no se guarda en la base)."""
    fila["estado"] = clasificar_estado(fila["atraso_min"])
    return fila


def es_entero(valor, minimo, maximo):
    return (
        isinstance(valor, int)
        and not isinstance(valor, bool)
        and minimo <= valor <= maximo
    )


def validar(datos, parcial=False):
    """Revisa el cuerpo JSON. Devuelve un mensaje de error o None si está bien.

    parcial=False (POST y PUT): exige los seis campos.
    parcial=True (PATCH): exige al menos uno.
    """
    if not isinstance(datos, dict):
        return "El cuerpo debe ser un objeto JSON."
    desconocidos = [c for c in datos if c not in CAMPOS]
    if desconocidos:
        return f"Campos no permitidos: {desconocidos}. Use solo {CAMPOS}."
    if parcial and not datos:
        return f"Envíe al menos un campo de {CAMPOS}."
    if not parcial:
        faltan = [c for c in CAMPOS if c not in datos]
        if faltan:
            return f"Faltan campos: {faltan}."

    if "ruta" in datos:
        ruta = datos["ruta"]
        if not isinstance(ruta, str) or not ruta.strip():
            return "'ruta' debe ser un texto no vacío."
        if len(ruta.strip()) > MAX_TEXTO:
            return f"'ruta' admite como máximo {MAX_TEXTO} caracteres."

    if "medio" in datos and datos["medio"] not in MEDIOS_VALIDOS:
        return f"'medio' debe ser uno de {MEDIOS_VALIDOS}."

    if "fecha" in datos:
        fecha = datos["fecha"]
        if not isinstance(fecha, str) or not RE_FECHA.match(fecha):
            return "'fecha' debe tener el formato AAAA-MM-DD (por ejemplo 2026-11-30)."
        try:
            date.fromisoformat(fecha)
        except ValueError:
            return "'fecha' no es una fecha válida del calendario."

    if "hora_salida" in datos:
        hora = datos["hora_salida"]
        if not isinstance(hora, str) or not RE_HORA.match(hora):
            return "'hora_salida' debe tener el formato HH:MM de 24 horas (por ejemplo 07:30)."

    if "duracion_min" in datos and not es_entero(datos["duracion_min"], 1, MAX_DURACION):
        return f"'duracion_min' debe ser un número entero entre 1 y {MAX_DURACION}."

    if "atraso_min" in datos and not es_entero(datos["atraso_min"], 0, MAX_ATRASO):
        return f"'atraso_min' debe ser un número entero entre 0 y {MAX_ATRASO}."

    return None


# ------------------------------------------------------------------ Worker
def rechazar_constante(nombre):
    """json.loads acepta NaN e Infinity, que no son JSON estándar: los rechazamos."""
    raise ValueError(nombre)


class Default(WorkerEntrypoint):
    tabla_lista = False  # la tabla se crea una sola vez por instancia del Worker

    async def consultar(self, sql, *parametros):
        """Ejecuta SQL en D1 y devuelve la lista de filas como diccionarios."""
        consulta = self.env.DB.prepare(sql)
        if parametros:
            consulta = consulta.bind(*parametros)
        resultado = await consulta.run()
        return resultado.results.to_py()

    async def buscar(self, id_viaje):
        filas = await self.consultar("SELECT * FROM viajes WHERE id = ?", id_viaje)
        return filas[0] if filas else None

    async def leer_json(self, request):
        """Lee el cuerpo de la petición. Devuelve (datos, error, código)."""
        largo = request.headers.get("Content-Length")
        if largo and largo.isdigit() and int(largo) > MAX_CUERPO:
            return None, f"El cuerpo supera los {MAX_CUERPO} bytes.", 413
        texto = await request.text()
        if len(texto.encode("utf-8")) > MAX_CUERPO:
            return None, f"El cuerpo supera los {MAX_CUERPO} bytes.", 413
        try:
            return json.loads(texto, parse_constant=rechazar_constante), None, 400
        except Exception:
            return None, "El cuerpo no es un JSON válido.", 400

    async def preparar_tabla(self):
        if not Default.tabla_lista:
            await self.consultar(CREAR_TABLA)
            Default.tabla_lista = True

    async def permitido(self, request):
        """Límite de peticiones por IP (binding LIMITADOR de wrangler.toml)."""
        ip = request.headers.get("CF-Connecting-IP") or "desconocida"
        resultado = await self.env.LIMITADOR.limit(
            to_js({"key": ip}, dict_converter=Object.fromEntries)
        )
        return resultado.success

    async def resumen(self):
        """Estadísticas de puntualidad: la lógica propia de esta API."""
        por_medio = await self.consultar(
            "SELECT medio, COUNT(*) AS viajes, "
            "ROUND(AVG(duracion_min), 1) AS duracion_promedio_min, "
            "ROUND(AVG(atraso_min), 1) AS atraso_promedio_min, "
            "SUM(CASE WHEN atraso_min = 0 THEN 1 ELSE 0 END) AS a_tiempo "
            "FROM viajes GROUP BY medio ORDER BY medio"
        )
        total = sum(f["viajes"] for f in por_medio)
        if total == 0:
            return {"total_viajes": 0, "mensaje": "Aún no hay viajes registrados.", "por_medio": []}

        a_tiempo = sum(f["a_tiempo"] for f in por_medio)
        atraso_total = sum(f["atraso_promedio_min"] * f["viajes"] for f in por_medio)
        duracion_total = sum(f["duracion_promedio_min"] * f["viajes"] for f in por_medio)
        mas_puntual = min(por_medio, key=lambda f: f["atraso_promedio_min"])
        return {
            "total_viajes": total,
            "porcentaje_a_tiempo": round(100 * a_tiempo / total, 1),
            "atraso_promedio_min": round(atraso_total / total, 1),
            "duracion_promedio_min": round(duracion_total / total, 1),
            "medio_mas_puntual": mas_puntual["medio"],
            "por_medio": por_medio,
        }

    async def fetch(self, request):
        metodo = request.method

        # 0. Límite de velocidad: frena a quien envía demasiadas peticiones.
        if not await self.permitido(request):
            return responder(
                {"error": "Demasiadas peticiones. Espere 10 segundos."},
                429,
                {"Retry-After": "10"},
            )

        url = urlparse(request.url)
        partes = [p for p in url.path.split("/") if p]  # "/viajes/3" -> ["viajes", "3"]

        # Preflight CORS: el navegador pregunta qué métodos se permiten.
        if metodo == "OPTIONS":
            return Response(None, status=204, headers=CORS)

        # Ruta raíz: presentación de la API.
        if not partes:
            if metodo != "GET":
                return responder({"error": "Método no permitido."}, 405, {"Allow": "GET"})
            return responder({
                "api": "Viajes a la universidad",
                "descripcion": "Registro de viajes a la universidad con su duración y su atraso.",
                "version": VERSION,
                "endpoints": [
                    "GET /viajes",
                    "GET /viajes?medio=Micro",
                    "GET /viajes?fecha=2026-11-30",
                    "GET /viajes?estado=Atraso grave",
                    "GET /viajes/resumen",
                    "GET /viajes/{id}",
                    "POST /viajes",
                    "PUT /viajes/{id}",
                    "PATCH /viajes/{id}",
                    "DELETE /viajes/{id}",
                ],
            })

        if partes[0] != "viajes" or len(partes) > 2:
            return responder({"error": "Ruta no encontrada.", "ruta": url.path}, 404)

        try:
            await self.preparar_tabla()  # crea la tabla la primera vez

            # ---------- /viajes (colección) ----------
            if len(partes) == 1:
                if metodo == "GET":
                    consulta = parse_qs(url.query)
                    condiciones, parametros = [], []

                    medio = consulta.get("medio", [None])[0]
                    if medio:
                        condiciones.append("lower(medio) = lower(?)")
                        parametros.append(medio[:30])

                    fecha = consulta.get("fecha", [None])[0]
                    if fecha:
                        condiciones.append("fecha = ?")
                        parametros.append(fecha[:10])

                    estado = consulta.get("estado", [None])[0]
                    if estado:
                        condicion = ESTADOS_SQL.get(estado.strip().lower())
                        if condicion is None:
                            return responder(
                                {"error": "'estado' debe ser 'A tiempo', 'Atraso leve' o 'Atraso grave'."},
                                400,
                            )
                        condiciones.append(condicion)  # texto fijo del diccionario, no del usuario

                    donde = (" WHERE " + " AND ".join(condiciones)) if condiciones else ""
                    filas = await self.consultar(
                        f"SELECT * FROM viajes{donde} ORDER BY fecha DESC, hora_salida DESC LIMIT ?",
                        *parametros, MAX_VIAJES,
                    )
                    return responder({"total": len(filas), "viajes": [con_estado(f) for f in filas]})

                if metodo == "POST":
                    datos, error, codigo = await self.leer_json(request)
                    if error:
                        return responder({"error": error}, codigo)
                    error = validar(datos)
                    if error:
                        return responder({"error": error}, 400)
                    total = (await self.consultar("SELECT COUNT(*) AS n FROM viajes"))[0]["n"]
                    if total >= MAX_VIAJES:
                        return responder(
                            {"error": f"Se alcanzó el máximo de {MAX_VIAJES} viajes. "
                                      "Elimine alguno antes de crear otro."},
                            409,
                        )
                    filas = await self.consultar(
                        "INSERT INTO viajes (ruta, medio, fecha, hora_salida, duracion_min, atraso_min) "
                        "VALUES (?, ?, ?, ?, ?, ?) RETURNING *",
                        datos["ruta"].strip(), datos["medio"], datos["fecha"],
                        datos["hora_salida"], datos["duracion_min"], datos["atraso_min"],
                    )
                    nuevo = con_estado(filas[0])
                    return responder(nuevo, 201, {"Location": f"/viajes/{nuevo['id']}"})

                return responder({"error": "Método no permitido."}, 405, {"Allow": "GET, POST"})

            # ---------- /viajes/resumen ----------
            if partes[1] == "resumen":
                if metodo != "GET":
                    return responder({"error": "Método no permitido."}, 405, {"Allow": "GET"})
                return responder(await self.resumen())

            # ---------- /viajes/{id} (un elemento) ----------
            if not partes[1].isdigit():
                return responder({"error": "El id debe ser un número entero."}, 400)
            id_viaje = int(partes[1])
            actual = await self.buscar(id_viaje)
            if actual is None:
                return responder({"error": f"No existe el viaje {id_viaje}."}, 404)

            if metodo == "GET":
                return responder(con_estado(actual))

            if metodo in ("PUT", "PATCH"):
                datos, error, codigo = await self.leer_json(request)
                if error:
                    return responder({"error": error}, codigo)
                error = validar(datos, parcial=(metodo == "PATCH"))
                if error:
                    return responder({"error": error}, 400)
                nuevo = {**actual, **datos}  # PATCH: mezcla; PUT: ya trae todo
                filas = await self.consultar(
                    "UPDATE viajes SET ruta = ?, medio = ?, fecha = ?, hora_salida = ?, "
                    "duracion_min = ?, atraso_min = ? WHERE id = ? RETURNING *",
                    nuevo["ruta"].strip(), nuevo["medio"], nuevo["fecha"],
                    nuevo["hora_salida"], nuevo["duracion_min"], nuevo["atraso_min"],
                    id_viaje,
                )
                return responder(con_estado(filas[0]))

            if metodo == "DELETE":
                await self.consultar("DELETE FROM viajes WHERE id = ?", id_viaje)
                return responder({"mensaje": f"Viaje {id_viaje} eliminado.", "eliminado": actual})

            return responder({"error": "Método no permitido."}, 405,
                             {"Allow": "GET, PUT, PATCH, DELETE"})

        except Exception as e:
            # El detalle va al registro del Worker, no al cliente: no revelamos el interior.
            print("Error interno:", repr(e))
            return responder({"error": "Error interno del servidor."}, 500)
