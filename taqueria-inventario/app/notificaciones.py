"""
Avisos configurables.

Cada usuario elige qué avisos quiere y de qué sucursales (por ejemplo, la
dueña: corte de caja, corte de inventario y alertas de García; otro usuario,
ninguno). Los avisos se generan solos:
  - corte_caja:        se guardó el efectivo contado del corte de una sucursal;
  - corte_inventario:  se guardó el conteo del inventario del día;
  - alerta:            el sistema detectó algo fuera de lo normal (faltante o
                       sobrante de efectivo, merma fuera de tolerancia).
Si el mismo corte se vuelve a guardar el mismo día, el aviso se reemplaza
(vuelve a aparecer como nuevo) en vez de duplicarse.

Se ven en la campana de la plataforma y, con la plataforma abierta, como
notificación del navegador.
"""
from __future__ import annotations

import sqlite3
from pathlib import Path

from . import db

DB_PATH = Path(__file__).parent / "historial.db"
TIPOS = {
    "corte_caja": "Corte de caja",
    "corte_inventario": "Corte de inventario",
    "alerta": "Alertas del sistema",
    "cancelacion": "Solicitudes de cancelación",
}
_LIMITE = 60


def _conectar():
    if db.usando_postgres():
        con = db.conectar()
        clave, serial, ts = ("pg", db.DATABASE_URL, "notificaciones"), "SERIAL PRIMARY KEY", "TIMESTAMP NOT NULL DEFAULT now()"
    else:
        con = sqlite3.connect(DB_PATH)
        clave, serial, ts = ("sqlite", str(DB_PATH), "notificaciones"), "INTEGER PRIMARY KEY AUTOINCREMENT", "TEXT NOT NULL DEFAULT (datetime('now'))"

    def preparar():
        cur = con.cursor()
        cur.execute("""CREATE TABLE IF NOT EXISTS notif_prefs (
            usuario TEXT NOT NULL, tipo TEXT NOT NULL, sucursal TEXT NOT NULL,
            PRIMARY KEY (usuario, tipo, sucursal))""")
        cur.execute(f"""CREATE TABLE IF NOT EXISTS notificaciones (
            id {serial}, tipo TEXT NOT NULL, sucursal TEXT NOT NULL, fecha TEXT NOT NULL,
            titulo TEXT NOT NULL, detalle TEXT, creado_en {ts})""")
        cur.execute("""CREATE TABLE IF NOT EXISTS notif_leidas (
            usuario TEXT PRIMARY KEY, ultimo_id INTEGER NOT NULL)""")
        con.commit()
    db.una_vez(clave, preparar)
    return con


def _sql(con, consulta: str) -> str:
    return consulta if isinstance(con, sqlite3.Connection) else consulta.replace("?", "%s")


def _consultar(consulta: str, params: tuple = ()) -> list[tuple]:
    con = _conectar()
    cur = con.cursor()
    cur.execute(_sql(con, consulta), params)
    filas = cur.fetchall()
    con.close()
    return filas


def _ejecutar(consultas: list[tuple[str, tuple]]) -> None:
    con = _conectar()
    cur = con.cursor()
    for consulta, params in consultas:
        cur.execute(_sql(con, consulta), params)
    con.commit()
    con.close()


# --- preferencias -----------------------------------------------------------

def preferencias(usuario: str) -> list[dict]:
    return [{"tipo": t, "sucursal": s} for t, s in
            _consultar("SELECT tipo, sucursal FROM notif_prefs WHERE usuario = ?", (usuario,))]


def guardar_preferencias(usuario: str, elegidas: list[dict], permitidas: list[str]) -> None:
    """`elegidas`: [{tipo, sucursal}]. Solo se guardan tipos conocidos y
    sucursales que el usuario puede ver."""
    limpias = {(str(e.get("tipo")), str(e.get("sucursal"))) for e in elegidas or []}
    limpias = {(t, s) for t, s in limpias if t in TIPOS and s in permitidas}
    _ejecutar([("DELETE FROM notif_prefs WHERE usuario = ?", (usuario,))] +
              [("INSERT INTO notif_prefs (usuario, tipo, sucursal) VALUES (?, ?, ?)", (usuario, t, s)) for t, s in sorted(limpias)])


# --- avisos -----------------------------------------------------------------

def emitir(tipo: str, sucursal: str, fecha: str, titulo: str, detalle: str = "", reemplazar: bool = True) -> None:
    consultas = []
    if reemplazar:
        consultas.append(("DELETE FROM notificaciones WHERE tipo = ? AND sucursal = ? AND fecha = ? AND titulo = ?",
                          (tipo, sucursal, fecha, titulo)))
    consultas.append(("INSERT INTO notificaciones (tipo, sucursal, fecha, titulo, detalle) VALUES (?, ?, ?, ?, ?)",
                      (tipo, sucursal, fecha, titulo, detalle)))
    _ejecutar(consultas)


def quitar(tipo: str, sucursal: str, fecha: str, titulo_empieza: str) -> None:
    _ejecutar([("DELETE FROM notificaciones WHERE tipo = ? AND sucursal = ? AND fecha = ? AND titulo LIKE ?",
                (tipo, sucursal, fecha, titulo_empieza + "%"))])


def para(usuario: str) -> dict:
    """Los avisos que eligió este usuario, más nuevos primero."""
    prefs = {(p["tipo"], p["sucursal"]) for p in preferencias(usuario)}
    leidas = _consultar("SELECT ultimo_id FROM notif_leidas WHERE usuario = ?", (usuario,))
    ultimo = leidas[0][0] if leidas else 0
    filas = _consultar("SELECT id, tipo, sucursal, fecha, titulo, detalle, creado_en FROM notificaciones ORDER BY id DESC")
    avisos = []
    for i, t, s, f, titulo, detalle, creado in filas:
        if (t, s) not in prefs:
            continue
        avisos.append({"id": i, "tipo": t, "tipo_nombre": TIPOS.get(t, t), "sucursal": s, "fecha": f,
                       "titulo": titulo, "detalle": detalle or "", "creado_en": str(creado)[:16], "nuevo": i > ultimo})
        if len(avisos) >= _LIMITE:
            break
    return {"avisos": avisos, "sin_leer": sum(a["nuevo"] for a in avisos)}


def marcar_leidas(usuario: str) -> None:
    filas = _consultar("SELECT COALESCE(MAX(id), 0) FROM notificaciones")
    _ejecutar([("DELETE FROM notif_leidas WHERE usuario = ?", (usuario,)),
               ("INSERT INTO notif_leidas (usuario, ultimo_id) VALUES (?, ?)", (usuario, filas[0][0]))])


# --- lo que detecta el sistema ----------------------------------------------

def tras_corte_caja(fecha: str, sucursal: str) -> None:
    from . import operacion
    try:
        r = operacion.resumen_del_dia(fecha, solo=sucursal)["sucursales"][0]
    except Exception:
        return
    c = r["caja"]
    emitir("corte_caja", sucursal, fecha, f"Corte de caja en {sucursal}",
           f"{fecha}: vendido ${r['total_vendido']:,.2f} en {r['num_ventas']} venta{'' if r['num_ventas'] == 1 else 's'}. {c['texto']}.")
    if c["estado"] == "alerta":
        emitir("alerta", sucursal, fecha, f"Efectivo en {sucursal}", f"{fecha}: {c['texto']}.")
    else:
        quitar("alerta", sucursal, fecha, "Efectivo en")


def tras_corte_inventario(fecha: str, sucursal: str) -> None:
    from . import operacion
    try:
        r = operacion.resumen_del_dia(fecha, solo=sucursal)["sucursales"][0]
    except Exception:
        return
    inv = r["inventario"]
    emitir("corte_inventario", sucursal, fecha, f"Inventario en {sucursal}", f"{fecha}: {inv['texto']}.")
    if inv["estado"] == "alerta":
        emitir("alerta", sucursal, fecha, f"Merma en {sucursal}", f"{fecha}: {inv['texto']}.")
    else:
        quitar("alerta", sucursal, fecha, "Merma en")
