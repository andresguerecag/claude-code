"""
Catálogo de sucursales.

La sucursal ya no se escribe a mano: existe una lista oficial (Santa
Catarina, García y las que se agreguen) y todo lo demás la toma de aquí.
- Un usuario "Sucursal / Caja" tiene una sucursal asignada de esta lista y
  todo lo que registra cae ahí, sin poder cambiarla ni ver las demás.
- El dueño ve todas y elige cuál revisar.

La primera vez se siembra con Santa Catarina y García, más cualquier nombre
que ya aparezca en los datos (ventas, cortes, conteos, salidas, usuarios,
compras), para no dejar huérfano nada de lo ya capturado. Si alguno está
mal escrito, se corrige con "renombrar", que también puede juntarlo con
una sucursal que ya existe.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import db

DB_PATH = Path(__file__).parent / "historial.db"
SUCURSALES_INICIALES = ["Santa Catarina", "García"]

_DDL = """CREATE TABLE IF NOT EXISTS sucursales (
    nombre TEXT PRIMARY KEY,
    activa INTEGER NOT NULL DEFAULT 1
)"""

# Tablas de la plataforma que guardan una sucursal: (tabla, columnas que
# junto con la sucursal forman la llave primaria, o () si no tiene).
TABLAS_CON_SUCURSAL = [
    ("ventas", ()),
    ("cortes_caja", ("fecha",)),
    ("conteos_inventario", ("fecha", "producto")),
    ("salidas_efectivo", ()),
    ("usuarios", ()),
    ("compras", ()),
    ("cancelaciones", ()),
]


def _es_sqlite(con) -> bool:
    return isinstance(con, sqlite3.Connection)


def _sql(con, consulta: str) -> str:
    return consulta if _es_sqlite(con) else consulta.replace("?", "%s")


def _tabla_existe(con, tabla: str) -> bool:
    cur = con.cursor()
    if _es_sqlite(con):
        cur.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (tabla,))
    else:
        cur.execute("SELECT 1 FROM information_schema.tables WHERE table_schema = current_schema() AND table_name = %s", (tabla,))
    return cur.fetchone() is not None


def _conectar():
    if db.usando_postgres():
        con = db.conectar()
        clave = ("pg", db.DATABASE_URL, "sucursales")
    else:
        con = sqlite3.connect(DB_PATH)
        clave = ("sqlite", str(DB_PATH), "sucursales")
    db.una_vez(clave, lambda: _preparar(con))
    return con


def _preparar(con) -> None:
    """Una sola vez por arranque: la tabla y, si está vacía, la siembra."""
    cur = con.cursor()
    cur.execute(_DDL)
    con.commit()
    cur.execute("SELECT COUNT(*) FROM sucursales")
    if cur.fetchone()[0]:
        return
    nombres = set(SUCURSALES_INICIALES)
    for tabla, _ in TABLAS_CON_SUCURSAL:
        if _tabla_existe(con, tabla):
            cur.execute(f"SELECT DISTINCT sucursal FROM {tabla} WHERE sucursal IS NOT NULL")
            nombres |= {(s or "").strip() for (s,) in cur.fetchall()}
    for nombre in sorted(n for n in nombres if n):
        cur.execute(_sql(con, "INSERT INTO sucursales (nombre, activa) VALUES (?, 1)"), (nombre,))
    con.commit()


def listar(incluir_inactivas: bool = False) -> list[dict]:
    con = _conectar()
    cur = con.cursor()
    cur.execute("SELECT nombre, activa FROM sucursales ORDER BY nombre")
    filas = cur.fetchall()
    con.close()
    lista = [{"nombre": n, "activa": bool(a)} for n, a in filas]
    return lista if incluir_inactivas else [s for s in lista if s["activa"]]


def nombres_activos() -> list[str]:
    return [s["nombre"] for s in listar()]


def existe(nombre: str, solo_activas: bool = True) -> bool:
    nombre = (nombre or "").strip()
    return any(s["nombre"] == nombre for s in listar(incluir_inactivas=not solo_activas))


def _limpio(nombre: str) -> str:
    nombre = " ".join((nombre or "").split())
    if not nombre:
        raise ValueError("Escribe el nombre de la sucursal.")
    if len(nombre) > 60:
        raise ValueError("El nombre es demasiado largo.")
    return nombre


def crear(nombre: str) -> None:
    nombre = _limpio(nombre)
    if existe(nombre, solo_activas=False):
        raise ValueError(f"Ya existe la sucursal «{nombre}».")
    con = _conectar()
    cur = con.cursor()
    cur.execute(_sql(con, "INSERT INTO sucursales (nombre, activa) VALUES (?, 1)"), (nombre,))
    con.commit()
    con.close()


def activar(nombre: str, activa: bool) -> None:
    con = _conectar()
    cur = con.cursor()
    cur.execute(_sql(con, "UPDATE sucursales SET activa = ? WHERE nombre = ?"), (1 if activa else 0, nombre))
    con.commit()
    con.close()


def renombrar(actual: str, nuevo: str) -> dict:
    """Cambia el nombre en el catálogo y en todos los datos. Si `nuevo` ya
    existe, junta las dos: todo lo de `actual` pasa a `nuevo`. Donde ambas
    tienen un registro del mismo día (corte o conteo), se queda el de
    `nuevo`. Regresa cuántos registros se movieron por tabla."""
    nuevo = _limpio(nuevo)
    if not existe(actual, solo_activas=False):
        raise ValueError(f"No existe la sucursal «{actual}».")
    if nuevo == actual:
        return {}
    juntar = existe(nuevo, solo_activas=False)
    # que existan todas las tablas antes de moverlas
    from . import caja, colchon, compras, operacion, usuarios
    for preparar in (caja._consultar, operacion._consultar, usuarios._consultar):
        try:
            preparar("SELECT 1")
        except Exception:
            pass
    if not db.usando_postgres():
        colchon._conectar_sqlite().close()
        compras._conectar_sqlite().close()
    else:
        db.inicializar_tablas()

    con = _conectar()
    cur = con.cursor()
    movidos = {}
    for tabla, llave in TABLAS_CON_SUCURSAL:
        if not _tabla_existe(con, tabla):
            continue
        if llave:
            condicion = " AND ".join(f"t2.{c} = {tabla}.{c}" for c in llave)
            cur.execute(_sql(con, f"DELETE FROM {tabla} WHERE sucursal = ? AND EXISTS "
                                  f"(SELECT 1 FROM {tabla} t2 WHERE t2.sucursal = ? AND {condicion})"), (actual, nuevo))
        cur.execute(_sql(con, f"UPDATE {tabla} SET sucursal = ? WHERE sucursal = ?"), (nuevo, actual))
        if cur.rowcount:
            movidos[tabla] = cur.rowcount
    if juntar:
        cur.execute(_sql(con, "DELETE FROM sucursales WHERE nombre = ?"), (actual,))
    else:
        cur.execute(_sql(con, "UPDATE sucursales SET nombre = ? WHERE nombre = ?"), (nuevo, actual))
    con.commit()
    con.close()
    usuarios._cache.clear()
    return movidos


# --- datos de prueba ---------------------------------------------------------
# Tablas con datos de un día: (tabla, nombre para mostrar). La de ventas
# arrastra sus platillos (venta_items).
TABLAS_POR_DIA = [
    ("ventas", "ventas"),
    ("cortes_caja", "cortes de caja"),
    ("conteos_inventario", "renglones de inventario"),
    ("salidas_efectivo", "salidas de efectivo"),
    ("compras", "compras"),
]


def datos_por_dia(nombre: str) -> list[dict]:
    """Por cada día con algo capturado en la sucursal, cuánto hay de cada cosa."""
    con = _conectar()
    cur = con.cursor()
    dias: dict[str, dict] = {}
    for tabla, etiqueta in TABLAS_POR_DIA:
        if not _tabla_existe(con, tabla):
            continue
        cur.execute(_sql(con, f"SELECT fecha, COUNT(*) FROM {tabla} WHERE sucursal = ? GROUP BY fecha"), (nombre,))
        for fecha, n in cur.fetchall():
            dias.setdefault(str(fecha), {})[etiqueta] = n
    con.close()
    return [{"fecha": f, "datos": d} for f, d in sorted(dias.items(), reverse=True)]


def borrar_dia(nombre: str, fecha: str) -> dict:
    """Borra de verdad todo lo de esa sucursal en ese día (ventas con sus
    platillos, cortes, inventario, salidas, compras y avisos)."""
    if not existe(nombre, solo_activas=False):
        raise ValueError(f"No existe la sucursal «{nombre}».")
    con = _conectar()
    cur = con.cursor()
    borrados = {}
    if _tabla_existe(con, "venta_items"):
        cur.execute(_sql(con, "DELETE FROM venta_items WHERE venta_id IN (SELECT id FROM ventas WHERE sucursal = ? AND fecha = ?)"), (nombre, fecha))
    if _tabla_existe(con, "cancelaciones"):
        cur.execute(_sql(con, "DELETE FROM cancelaciones WHERE venta_id IN (SELECT id FROM ventas WHERE sucursal = ? AND fecha = ?)"), (nombre, fecha))
    for tabla, etiqueta in TABLAS_POR_DIA + [("notificaciones", "avisos")]:
        if _tabla_existe(con, tabla):
            cur.execute(_sql(con, f"DELETE FROM {tabla} WHERE sucursal = ? AND fecha = ?"), (nombre, fecha))
            if cur.rowcount:
                borrados[etiqueta] = cur.rowcount
    con.commit()
    con.close()
    return borrados
