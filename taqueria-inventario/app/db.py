"""
Conexion opcional a Postgres (Supabase) para que el historial, las recetas
y el mapeo manual sobrevivan aunque el hosting gratis borre el disco local
en cada redeploy.

Si la variable de entorno DATABASE_URL esta configurada, todo se guarda ahi.
Si NO esta configurada (como al correr la app en tu compu para probar),
se sigue usando SQLite/JSON local -- no necesitas internet ni cuenta de
Supabase para desarrollar o probar.
"""
from __future__ import annotations

import os

DATABASE_URL = os.environ.get("DATABASE_URL")


def usando_postgres() -> bool:
    return bool(DATABASE_URL)


# Si la base de datos no contesta, mejor fallar rápido con un mensaje claro
# que dejar la petición colgada (antes, una conexión atorada podía congelar
# la plataforma completa).
CONNECT_TIMEOUT_SEGUNDOS = 8


class BaseDeDatosNoDisponible(Exception):
    pass


def conectar():
    import psycopg2
    try:
        return psycopg2.connect(DATABASE_URL, connect_timeout=CONNECT_TIMEOUT_SEGUNDOS)
    except psycopg2.OperationalError as e:
        raise BaseDeDatosNoDisponible(str(e).strip().splitlines()[0] if str(e).strip() else "sin respuesta") from e


# Crear tablas y agregar columnas ("acomodar el esquema") toma un candado
# exclusivo sobre la tabla en Postgres. Si se hace en cada consulta, las
# peticiones que llegan al mismo tiempo se estorban entre si (deadlock) o
# se quedan esperando. Por eso se hace UNA sola vez por arranque del
# servidor y por base de datos, con un candado para que dos peticiones
# simultaneas no lo hagan a la vez. Si falla (p. ej. la base no contesta),
# no se marca como hecho y se reintenta en la siguiente peticion.
import threading

_preparados: set = set()
_candado_esquema = threading.RLock()


def una_vez(clave, funcion) -> None:
    if clave in _preparados:
        return
    with _candado_esquema:
        if clave in _preparados:
            return
        funcion()
        _preparados.add(clave)


def columna_existe_pg(cur, tabla: str, columna: str) -> bool:
    cur.execute(
        "SELECT 1 FROM information_schema.columns WHERE table_schema = current_schema() "
        "AND table_name = %s AND column_name = %s",
        (tabla, columna),
    )
    return cur.fetchone() is not None


def agregar_columna_pg(cur, tabla: str, columna: str, tipo: str) -> None:
    """Agrega la columna solo si no existe (sin pedir el candado exclusivo
    cuando ya esta)."""
    if not columna_existe_pg(cur, tabla, columna):
        cur.execute(f"ALTER TABLE {tabla} ADD COLUMN IF NOT EXISTS {columna} {tipo}")


def inicializar_tablas():
    if not usando_postgres():
        return
    una_vez(("pg", DATABASE_URL, "base"), _crear_tablas)


def _crear_tablas():
    con = conectar()
    with con, con.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reportes (
                fecha TEXT NOT NULL,
                sucursal TEXT NOT NULL,
                reporte_json TEXT NOT NULL,
                creado_en TIMESTAMP NOT NULL DEFAULT now(),
                PRIMARY KEY (fecha, sucursal)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS recetas (
                clave TEXT PRIMARY KEY,
                nombre TEXT NOT NULL,
                receta_json TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mapeo_manual (
                clave TEXT PRIMARY KEY,
                valor TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS reportes_dinero (
                fecha TEXT NOT NULL,
                sucursal TEXT NOT NULL,
                reporte_json TEXT NOT NULL,
                creado_en TIMESTAMP NOT NULL DEFAULT now(),
                PRIMARY KEY (fecha, sucursal)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS categorias_gasto (
                nombre TEXT PRIMARY KEY,
                grupo TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS mapeo_gastos (
                concepto TEXT PRIMARY KEY,
                valor TEXT NOT NULL
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS salidas_efectivo (
                id SERIAL PRIMARY KEY,
                fecha TEXT NOT NULL,
                sucursal TEXT NOT NULL,
                concepto TEXT NOT NULL,
                categoria TEXT NOT NULL,
                monto DOUBLE PRECISION NOT NULL,
                creado_en TIMESTAMP NOT NULL DEFAULT now()
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS colchon_inicial (
                sucursal TEXT NOT NULL,
                anio_mes TEXT NOT NULL,
                monto DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (sucursal, anio_mes)
            )
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS compras (
                id SERIAL PRIMARY KEY,
                fecha TEXT NOT NULL,
                ingrediente TEXT NOT NULL,
                proveedor TEXT NOT NULL,
                cantidad DOUBLE PRECISION,
                unidad TEXT,
                precio_total DOUBLE PRECISION NOT NULL,
                notas TEXT,
                creado_en TIMESTAMP NOT NULL DEFAULT now()
            )
        """)
        # ADD COLUMN IF NOT EXISTS por si la tabla ya se habia creado antes
        # de que "sucursal" existiera -- no truena en despliegues ya vivos.
        agregar_columna_pg(cur, "compras", "sucursal", "TEXT")
    con.close()
