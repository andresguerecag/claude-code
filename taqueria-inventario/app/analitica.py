"""
Analítica histórica (solo dueños).

Las ventas de la caja (`ventas` + `venta_items`) son tickets crudos. Para que
consultar 30, 90 o 365 días sea rápido, cada día de cada sucursal se resume
en dos tablas:

  tgrill_ventas_diarias    (fecha, sucursal)          venta, tickets, ticket
                           promedio, venta por forma de pago, por canal y
                           por hora.
  tgrill_platillos_diarios (fecha, sucursal, clave)   unidades e ingreso de
                           cada platillo (la clave es la del menú).

En la base no hay sucursal_id ni platillo_id: la sucursal es su nombre (la
llave de `sucursales`) y el platillo es la `clave` del menú.

Cómo se mantienen al día sin tocar el cobro: cada día resumido guarda una
"firma" (número de ventas, total cobrado, canceladas e id más alto). Antes de
consultar se compara contra la firma real de `ventas` (una sola consulta
agrupada) y solo se recalculan los días que cambiaron: ventas nuevas,
capturas atrasadas o cancelaciones. La primera vez eso mismo es el backfill
de todo el historial (también: scripts/backfill_analitica.py).

Seguridad: la app tiene sus propios usuarios (no usa Supabase Auth) y entra
a Postgres con un solo usuario de base, así que una política RLS no puede
distinguir a un dueño de un cajero. El candado real es el servidor: el
endpoint solo responde a dueños. Además, en Postgres estas tablas tienen RLS
prendido y SIN políticas, y se les quitan los permisos a los roles públicos
de Supabase (anon, authenticated): la API pública de Supabase no puede
leerlas. La app las usa como dueña de las tablas, a la que RLS no aplica.
"""
from __future__ import annotations

import json
import sqlite3
import threading
from datetime import date, timedelta

from . import caja, db

PERIODOS = {"hoy": 1, "7": 7, "30": 30, "90": 90, "ano": 365}
DIAS_BASE_META = 90          # la meta del gauge: promedio diario de los 90 días anteriores
PARETO_CORTE = 0.80
CANAL_APPS, CANAL_LLEVAR, CANAL_COMEDOR = "Apps / delivery", "Para llevar", "Comedor"
# Turnos sacados de la hora de cada venta (no hay turnos ni cajas en la base).
TURNOS = [("Mañana", 0, 12), ("Comida", 13, 16), ("Noche", 17, 23)]

_DDL = [
    """CREATE TABLE IF NOT EXISTS tgrill_ventas_diarias (
        fecha TEXT NOT NULL,
        sucursal TEXT NOT NULL,
        venta_total {real} NOT NULL DEFAULT 0,
        tickets INTEGER NOT NULL DEFAULT 0,
        ticket_promedio {real} NOT NULL DEFAULT 0,
        canceladas INTEGER NOT NULL DEFAULT 0,
        por_forma TEXT NOT NULL DEFAULT '{{}}',
        por_canal TEXT NOT NULL DEFAULT '{{}}',
        por_hora TEXT NOT NULL DEFAULT '{{}}',
        firma TEXT NOT NULL,
        actualizado_en {ts},
        PRIMARY KEY (fecha, sucursal)
    )""",
    """CREATE TABLE IF NOT EXISTS tgrill_platillos_diarios (
        fecha TEXT NOT NULL,
        sucursal TEXT NOT NULL,
        clave TEXT NOT NULL,
        nombre TEXT NOT NULL,
        categoria TEXT,
        unidades {real} NOT NULL DEFAULT 0,
        ingreso {real} NOT NULL DEFAULT 0,
        PRIMARY KEY (fecha, sucursal, clave)
    )""",
]
_TABLAS = ("tgrill_ventas_diarias", "tgrill_platillos_diarios")
_candado = threading.Lock()


def _conectar():
    con = caja._conectar()          # asegura las tablas de la caja
    pg = not isinstance(con, sqlite3.Connection)

    def preparar():
        tipos = ({"real": "DOUBLE PRECISION", "ts": "TIMESTAMP NOT NULL DEFAULT now()"} if pg
                 else {"real": "REAL", "ts": "TEXT NOT NULL DEFAULT (datetime('now'))"})
        cur = con.cursor()
        for ddl in _DDL:
            cur.execute(ddl.format(**tipos))
        cur.execute("CREATE INDEX IF NOT EXISTS tgrill_platillos_diarios_fecha ON tgrill_platillos_diarios (fecha)")
        if pg:
            for t in _TABLAS:
                cur.execute(f"ALTER TABLE {t} ENABLE ROW LEVEL SECURITY")
            # Roles públicos de Supabase (solo existen en Supabase).
            cur.execute("SELECT rolname FROM pg_roles WHERE rolname IN ('anon', 'authenticated')")
            for (rol,) in cur.fetchall():
                cur.execute(f"REVOKE ALL ON {', '.join(_TABLAS)} FROM {rol}")
        con.commit()
    db.una_vez(("analitica", db.DATABASE_URL if pg else str(caja.DB_PATH)), preparar)
    return con, pg


def _q(pg: bool, sql: str) -> str:
    return sql.replace("?", "%s") if pg else sql


def canal_de(forma_pago: str, para_llevar) -> str:
    if forma_pago in caja.PLATAFORMAS:
        return CANAL_APPS
    return CANAL_LLEVAR if para_llevar else CANAL_COMEDOR


# --- resumen diario (upsert) ----------------------------------------------------

def _resumir_dia(cur, pg: bool, fecha: str, sucursal: str, firma: str, menu: dict) -> None:
    cur.execute(_q(pg, "SELECT id, hora, forma_pago, total, para_llevar, estado FROM ventas WHERE fecha = ? AND sucursal = ?"),
                (fecha, sucursal))
    ventas = cur.fetchall()
    pagadas = [v for v in ventas if v[5] == "pagada"]
    por_forma: dict[str, list] = {}
    por_canal: dict[str, list] = {}
    por_hora: dict[str, list] = {}
    for _, hora, forma, total, llevar, _ in pagadas:
        total = float(total or 0)
        for d, k in ((por_forma, forma), (por_canal, canal_de(forma, llevar))):
            d.setdefault(k, [0.0, 0])
            d[k][0] += total
            d[k][1] += 1
        try:
            h = str(int(str(hora)[:2]))
        except ValueError:
            h = "-1"
        por_hora.setdefault(h, [0.0, 0])
        por_hora[h][0] += total
        por_hora[h][1] += 1
    venta = round(sum(float(v[3] or 0) for v in pagadas), 2)
    tickets = len(pagadas)

    platillos: dict[str, list] = {}
    if pagadas:
        ids = [v[0] for v in pagadas]
        marcas = ", ".join(["?"] * len(ids))
        cur.execute(_q(pg, f"SELECT clave, nombre, cantidad, importe FROM venta_items WHERE venta_id IN ({marcas})"), tuple(ids))
        for clave, nombre, cantidad, importe in cur.fetchall():
            if clave == caja.CLAVE_ENVIO:
                continue
            m = menu.get(clave) or {}
            p = platillos.setdefault(clave, [m.get("nombre") or (nombre or clave).removeprefix("+ "), m.get("categoria"), 0.0, 0.0])
            p[2] += float(cantidad or 0)
            p[3] += float(importe or 0)

    redondo = lambda d: {k: [round(v[0], 2), v[1]] for k, v in d.items()}
    cur.execute(_q(pg, "DELETE FROM tgrill_ventas_diarias WHERE fecha = ? AND sucursal = ?"), (fecha, sucursal))
    cur.execute(_q(pg, "DELETE FROM tgrill_platillos_diarios WHERE fecha = ? AND sucursal = ?"), (fecha, sucursal))
    cur.execute(_q(pg, "INSERT INTO tgrill_ventas_diarias (fecha, sucursal, venta_total, tickets, ticket_promedio, canceladas, "
                       "por_forma, por_canal, por_hora, firma) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)"),
                (fecha, sucursal, venta, tickets, round(venta / tickets, 2) if tickets else 0.0,
                 len(ventas) - tickets, json.dumps(redondo(por_forma), ensure_ascii=False),
                 json.dumps(redondo(por_canal), ensure_ascii=False), json.dumps(redondo(por_hora)), firma))
    for clave, (nombre, categoria, unidades, ingreso) in platillos.items():
        cur.execute(_q(pg, "INSERT INTO tgrill_platillos_diarios (fecha, sucursal, clave, nombre, categoria, unidades, ingreso) "
                           "VALUES (?, ?, ?, ?, ?, ?, ?)"),
                    (fecha, sucursal, clave, nombre, categoria, round(unidades, 3), round(ingreso, 2)))


def sincronizar() -> dict:
    """Recalcula solo los días cuya firma cambió (y borra los días que ya no
    tienen ventas, p. ej. datos de prueba borrados). La primera vez resume
    todo el historial. Devuelve cuántos días se recalcularon."""
    with _candado:
        con, pg = _conectar()
        try:
            cur = con.cursor()
            cur.execute("SELECT fecha, sucursal, COUNT(*), "
                        "COALESCE(SUM(CASE WHEN estado = 'pagada' THEN total ELSE 0 END), 0), "
                        "SUM(CASE WHEN estado = 'cancelada' THEN 1 ELSE 0 END), MAX(id) "
                        "FROM ventas GROUP BY fecha, sucursal")
            reales = {(str(f), s): f"{n}|{float(t):.2f}|{c or 0}|{m}" for f, s, n, t, c, m in cur.fetchall()}
            cur.execute("SELECT fecha, sucursal, firma FROM tgrill_ventas_diarias")
            guardadas = {(str(f), s): firma for f, s, firma in cur.fetchall()}
            cambiados = [k for k, firma in reales.items() if guardadas.get(k) != firma]
            sobrantes = [k for k in guardadas if k not in reales]
            if cambiados:
                menu = {m["clave"]: m for m in caja.listar_menu()}
                for fecha, sucursal in sorted(cambiados):
                    _resumir_dia(cur, pg, fecha, sucursal, reales[(fecha, sucursal)], menu)
            for fecha, sucursal in sobrantes:
                for t in _TABLAS:
                    cur.execute(_q(pg, f"DELETE FROM {t} WHERE fecha = ? AND sucursal = ?"), (fecha, sucursal))
            con.commit()
        finally:
            con.close()
    return {"recalculados": len(cambiados), "borrados": len(sobrantes), "dias": len(reales)}


# --- consulta del dashboard -----------------------------------------------------

def _var(actual: float, anterior: float) -> float | None:
    return round((actual - anterior) / anterior * 100, 1) if anterior else None


def _rangos(periodo: str, hasta: date) -> dict:
    n = PERIODOS[periodo]
    inicio = hasta - timedelta(days=n - 1)
    return {"n": n, "inicio": inicio, "fin": hasta,
            "ant_inicio": inicio - timedelta(days=n), "ant_fin": inicio - timedelta(days=1),
            "base_inicio": inicio - timedelta(days=DIAS_BASE_META), "base_fin": inicio - timedelta(days=1)}


def _sumar(filas: list[dict]) -> dict:
    venta = round(sum(f["venta"] for f in filas), 2)
    tickets = sum(f["tickets"] for f in filas)
    dias = len({f["fecha"] for f in filas if f["tickets"]})
    return {"venta": venta, "tickets": tickets, "dias_con_venta": dias,
            "ticket_promedio": round(venta / tickets, 2) if tickets else 0.0,
            "promedio_diario": round(venta / dias, 2) if dias else 0.0,
            "ordenes_dia": round(tickets / dias, 1) if dias else 0.0}


def _mezcla(filas: list[dict], campo: str, anteriores: list[dict]) -> list[dict]:
    act: dict[str, list] = {}
    ant: dict[str, float] = {}
    for f in filas:
        for k, (v, n) in f[campo].items():
            act.setdefault(k, [0.0, 0])
            act[k][0] += v
            act[k][1] += n
    for f in anteriores:
        for k, (v, _) in f[campo].items():
            ant[k] = ant.get(k, 0.0) + v
    total = sum(v for v, _ in act.values())
    return sorted([{"nombre": k, "venta": round(v, 2), "tickets": n, "pct": round(v / total * 100, 1) if total else 0.0,
                    "var": _var(v, ant.get(k, 0.0))} for k, (v, n) in act.items()], key=lambda x: -x["venta"])


def consultar(alcance: str, periodo: str, hasta: date) -> dict:
    """Todo lo que pinta el dashboard, para `alcance` ("todas" o una
    sucursal) y `periodo` (hoy, 7, 30, 90, ano) que termina en `hasta`."""
    if periodo not in PERIODOS:
        raise ValueError("Periodo desconocido.")
    sincronizar()
    r = _rangos(periodo, hasta)
    con, pg = _conectar()
    try:
        cur = con.cursor()
        filtro, params = ("", ()) if alcance == "todas" else (" AND sucursal = ?", (alcance,))
        cur.execute(_q(pg, "SELECT fecha, sucursal, venta_total, tickets, por_forma, por_canal, por_hora "
                           "FROM tgrill_ventas_diarias WHERE fecha >= ? AND fecha <= ?" + filtro),
                    (r["base_inicio"].isoformat(), r["fin"].isoformat(), *params))
        dias = [{"fecha": str(f), "sucursal": s, "venta": float(v), "tickets": int(t), "por_forma": json.loads(pf),
                 "por_canal": json.loads(pc), "por_hora": json.loads(ph)} for f, s, v, t, pf, pc, ph in cur.fetchall()]
        cur.execute(_q(pg, "SELECT fecha, clave, nombre, categoria, unidades, ingreso FROM tgrill_platillos_diarios "
                           "WHERE fecha >= ? AND fecha <= ?" + filtro),
                    (r["ant_inicio"].isoformat(), r["fin"].isoformat(), *params))
        platos = cur.fetchall()
        cur.execute("SELECT MIN(fecha) FROM tgrill_ventas_diarias")
        desde = cur.fetchone()[0]
    finally:
        con.close()

    en = lambda a, b: [d for d in dias if a.isoformat() <= d["fecha"] <= b.isoformat()]
    actual, anterior, base = en(r["inicio"], r["fin"]), en(r["ant_inicio"], r["ant_fin"]), en(r["base_inicio"], r["base_fin"])
    kpi, kpi_ant, kpi_base = _sumar(actual), _sumar(anterior), _sumar(base)
    kpi["var_venta"] = _var(kpi["venta"], kpi_ant["venta"])
    kpi["var_ticket"] = _var(kpi["ticket_promedio"], kpi_ant["ticket_promedio"])
    kpi["var_ordenes"] = _var(kpi["ordenes_dia"], kpi_ant["ordenes_dia"])
    kpi["var_promedio"] = _var(kpi["promedio_diario"], kpi_ant["promedio_diario"])

    # Resumen por sucursal (franquicia) o por turno (una sucursal).
    por_sucursal, por_turno = [], []
    if alcance == "todas":
        from . import sucursales as catalogo
        nombres = set(catalogo.nombres_activos()) | {d["sucursal"] for d in actual}
        for s in nombres:
            v = sum(d["venta"] for d in actual if d["sucursal"] == s)
            va = sum(d["venta"] for d in anterior if d["sucursal"] == s)
            por_sucursal.append({"sucursal": s, "venta": round(v, 2), "tickets": sum(d["tickets"] for d in actual if d["sucursal"] == s),
                                 "pct": round(v / kpi["venta"] * 100, 1) if kpi["venta"] else 0.0, "var": _var(v, va)})
        por_sucursal.sort(key=lambda x: (-x["venta"], x["sucursal"]))
    else:
        for nombre, de, a in TURNOS:
            v = n = 0
            for d in actual:
                for h, (vh, nh) in d["por_hora"].items():
                    if de <= int(h) <= a:
                        v += vh
                        n += nh
            por_turno.append({"turno": nombre, "rango": f"{de:02d}:00–{a:02d}:59", "venta": round(v, 2), "tickets": n,
                              "pct": round(v / kpi["venta"] * 100, 1) if kpi["venta"] else 0.0})

    # Serie: por día (o por hora si el periodo es hoy).
    if periodo == "hoy":
        horas: dict[int, float] = {}
        for d in actual:
            for h, (vh, _) in d["por_hora"].items():
                if int(h) >= 0:
                    horas[int(h)] = horas.get(int(h), 0.0) + vh
        rango = range(min(horas, default=12), max(horas, default=22) + 1)
        serie = [{"etiqueta": f"{h:02d}:00", "venta": round(horas.get(h, 0.0), 2)} for h in rango]
    else:
        por_fecha: dict[str, float] = {}
        for d in actual:
            por_fecha[d["fecha"]] = por_fecha.get(d["fecha"], 0.0) + d["venta"]
        serie = [{"etiqueta": (r["inicio"] + timedelta(days=i)).isoformat(),
                  "venta": round(por_fecha.get((r["inicio"] + timedelta(days=i)).isoformat(), 0.0), 2)} for i in range(r["n"])]

    # Mapa de calor: día de la semana (0 = lunes) x hora.
    calor: dict[tuple[int, int], list] = {}
    for d in actual:
        dow = date.fromisoformat(d["fecha"]).weekday()
        for h, (vh, nh) in d["por_hora"].items():
            if int(h) >= 0:
                c = calor.setdefault((dow, int(h)), [0.0, 0])
                c[0] += vh
                c[1] += nh
    horas_calor = sorted({h for _, h in calor}) or list(range(12, 23))
    horas_calor = list(range(min(horas_calor), max(horas_calor) + 1))
    mapa = [{"dia": dw, "hora": h, "venta": round(calor.get((dw, h), [0, 0])[0], 2), "tickets": calor.get((dw, h), [0, 0])[1]}
            for dw in range(7) for h in horas_calor]

    # Platillos: ranking, % acumulado y Pareto 80/20.
    act_p: dict[str, dict] = {}
    ant_p: dict[str, float] = {}
    for fecha, clave, nombre, categoria, unidades, ingreso in platos:
        if r["inicio"].isoformat() <= str(fecha) <= r["fin"].isoformat():
            p = act_p.setdefault(clave, {"clave": clave, "nombre": nombre, "categoria": categoria or "", "unidades": 0.0, "ingreso": 0.0})
            p["unidades"] += float(unidades)
            p["ingreso"] += float(ingreso)
        else:
            ant_p[clave] = ant_p.get(clave, 0.0) + float(ingreso)
    total_p = sum(p["ingreso"] for p in act_p.values())
    ranking, acumulado = [], 0.0
    for p in sorted(act_p.values(), key=lambda x: (-x["ingreso"], x["nombre"])):
        antes = acumulado
        acumulado += p["ingreso"]
        ranking.append({**p, "unidades": round(p["unidades"], 2), "ingreso": round(p["ingreso"], 2),
                        "pct": round(p["ingreso"] / total_p * 100, 2) if total_p else 0.0,
                        "acumulado": round(acumulado / total_p * 100, 2) if total_p else 0.0,
                        # está en el 80% si cuando empezó aún no se llegaba al corte
                        "top80": total_p > 0 and antes / total_p < PARETO_CORTE,
                        "var": _var(p["ingreso"], ant_p.get(p["clave"], 0.0)), "nuevo": p["clave"] not in ant_p})

    meta = kpi_base["promedio_diario"]
    return {
        "alcance": alcance, "periodo": periodo,
        "rango": {k: r[k].isoformat() for k in ("inicio", "fin", "ant_inicio", "ant_fin", "base_inicio", "base_fin")},
        "historial_desde": str(desde) if desde else None,
        "kpis": kpi, "anterior": kpi_ant,
        "ritmo": {"promedio_diario": kpi["promedio_diario"], "meta_diaria": meta,
                  "cumplimiento": round(kpi["promedio_diario"] / meta * 100, 1) if meta else None,
                  "dias_base": kpi_base["dias_con_venta"]},
        "por_sucursal": por_sucursal, "por_turno": por_turno,
        "mix_canal": _mezcla(actual, "por_canal", anterior), "mix_forma": _mezcla(actual, "por_forma", anterior),
        "serie": serie, "serie_por": "hora" if periodo == "hoy" else "dia",
        "calor": {"horas": horas_calor, "celdas": mapa},
        "platillos": ranking,
        "pareto": {"top": sum(1 for p in ranking if p["top80"]), "total": len(ranking)},
    }
