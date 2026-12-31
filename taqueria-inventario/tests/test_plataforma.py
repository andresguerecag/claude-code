"""
Pruebas del backend con una base de datos temporal (SQLite), sin tocar la
base real ni los JSON del proyecto.

    cd taqueria-inventario && python -m pytest -q
"""
from __future__ import annotations

import base64
import importlib
import os
import shutil
import sqlite3
from datetime import date
from pathlib import Path

import pytest

APP = Path(__file__).resolve().parents[1] / "app"


@pytest.fixture(scope="module")
def cliente(tmp_path_factory):
    tmp = tmp_path_factory.mktemp("tgrill")
    os.environ["APP_USUARIO"] = "maestro"
    os.environ["APP_PASSWORD"] = "clave-maestra"
    os.environ.pop("DATABASE_URL", None)
    for nombre in ("recetas.json", "mapeo_manual.json", "categorias_gasto.json"):
        shutil.copy(APP / nombre, tmp / nombre)

    from app import caja, colchon, compras, db, historial, historial_dinero, notificaciones, operacion, reconciliacion, respaldo, sucursales, usuarios
    importlib.reload(db)
    base = tmp / "historial.db"
    for modulo in (caja, colchon, compras, historial, historial_dinero, notificaciones, operacion, sucursales, usuarios):
        modulo.DB_PATH = base
    respaldo.SQLITE_PATH = base
    reconciliacion.RECETAS_PATH = tmp / "recetas.json"
    reconciliacion.MAPEO_MANUAL_PATH = tmp / "mapeo_manual.json"
    caja.RECETAS_PATH = tmp / "recetas.json"
    caja._menu_ordenado = False

    from app import main
    importlib.reload(main)
    from fastapi.testclient import TestClient
    c = TestClient(main.app)
    c.base = base
    c.main = main
    return c


def auth(usuario: str, clave: str) -> dict:
    return {"Authorization": "Basic " + base64.b64encode(f"{usuario}:{clave}".encode()).decode()}


MAESTRO = auth("maestro", "clave-maestra")


def test_pagina_sin_version_1_en_el_menu(cliente):
    r = cliente.get("/", headers=MAESTRO)
    assert r.status_code == 200
    html = r.text
    assert "Versión 1 · anterior" not in html
    assert "en construcción" not in html
    for grupo in ("Operación", "Administración", "Sistema"):
        assert f'data-grupo="{grupo}"' in html
    assert 'class="barra-inferior"' in html


def test_sin_sesion_pide_contrasena(cliente):
    assert cliente.get("/api/yo").status_code == 401


def test_dos_perfiles_y_migracion_de_los_anteriores(cliente):
    r = cliente.get("/api/yo", headers=MAESTRO).json()
    assert r["roles"] == {"dueno": "Dueño", "gerente": "Gerente", "sucursal": "Encargado", "cajero": "Cajero"}
    for usuario, rol in (("dueno1", "dueno"), ("caja1", "sucursal")):
        r = cliente.post("/api/usuarios", headers=MAESTRO, json={
            "usuario": usuario, "nombre": usuario, "rol": rol, "sucursal": "Santa Catarina" if rol == "sucursal" else "",
            "password": "secreto123"})
        assert r.status_code == 200, r.text
    assert cliente.post("/api/usuarios", headers=MAESTRO, json={
        "usuario": "x", "nombre": "x", "rol": "cajero", "password": "secreto123"}).status_code == 400
    # un usuario con perfil anterior se convierte solo
    con = sqlite3.connect(cliente.base)
    con.execute("UPDATE usuarios SET rol = 'encargada' WHERE usuario = 'caja1'")
    con.execute("UPDATE usuarios SET rol = 'administracion' WHERE usuario = 'dueno1'")
    con.commit(); con.close()
    roles = {u["usuario"]: u["rol"] for u in cliente.get("/api/usuarios", headers=MAESTRO).json()}
    assert roles == {"caja1": "sucursal", "dueno1": "dueno"}


def test_permisos_de_sucursal(cliente):
    caja = auth("caja1", "secreto123")
    hoy = date.today().isoformat()
    permitidos = [
        ("GET", "/api/v2/menu"), ("GET", "/api/v2/formas-pago"), ("GET", f"/api/v2/ventas?fecha={hoy}&sucursal=Santa Catarina"),
        ("GET", f"/api/v2/corte?fecha={hoy}&sucursal=Santa Catarina"), ("GET", f"/api/v2/inventario-dia?fecha={hoy}&sucursal=Santa Catarina"),
        ("GET", f"/api/v2/salidas?fecha={hoy}&sucursal=Santa Catarina"),
        ("GET", "/api/v2/categorias-gasto"),
    ]
    for metodo, ruta in permitidos:
        assert cliente.request(metodo, ruta, headers=caja).status_code == 200, ruta
    prohibidos = [
        ("GET", "/api/usuarios"), ("GET", "/api/v2/liquidaciones"), ("GET", "/api/v2/saldos?desde=2026-01-01&hasta=2026-12-31"),
        ("GET", "/api/v2/respaldo.xlsx"), ("GET", "/api/v2/pareto"), ("POST", "/api/v2/menu/completo"),
        ("POST", "/api/v2/formas-pago"), ("GET", "/api/historial"), ("GET", "/api/compras"),
        # el encargado no ve el resumen del día, compras ni analítica (eso es del gerente y el dueño)
        ("GET", f"/api/v2/resumen-dia?fecha={hoy}"), ("GET", "/api/v2/compras"), ("GET", "/api/v2/analitica"),
    ]
    for metodo, ruta in prohibidos:
        assert cliente.request(metodo, ruta, headers=caja, json={}).status_code == 403, ruta


def test_nadie_se_quita_permisos_a_si_mismo(cliente):
    dueno = auth("dueno1", "secreto123")
    r = cliente.post("/api/usuarios/dueno1", headers=dueno, json={"nombre": "dueno1", "rol": "sucursal", "activo": True})
    assert r.status_code == 400


def test_precio_apps_y_salidas_en_el_corte(cliente):
    caja = auth("caja1", "secreto123")
    hoy = date.today().isoformat()
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu", headers=caja).json()}
    orden = menu["ORDP"]
    assert orden["precio"] == 85 and orden["precio_plataforma"] == 110
    # en Uber se cobra el precio de apps; la sucursal la pone el servidor
    v = cliente.post("/api/v2/ventas", headers=caja, json={
        "fecha": hoy, "hora": "13:00", "sucursal": "Otra", "forma_pago": "Uber",
        "items": [{"clave": "ORDP", "cantidad": 2}]}).json()
    assert v["total"] == 220 and v["sucursal"] == "Santa Catarina"
    v = cliente.post("/api/v2/ventas", headers=caja, json={
        "fecha": hoy, "hora": "13:05", "sucursal": "Santa Catarina", "forma_pago": "Efectivo",
        "items": [{"clave": "ORDP", "cantidad": 2}], "recibido": 200}).json()
    assert v["total"] == 170 and v["cambio"] == 30
    # una salida de efectivo baja lo que debe haber en caja
    r = cliente.post("/api/v2/salidas", headers=caja, json={
        "fecha": hoy, "sucursal": "Santa Catarina", "concepto": "Hielo", "categoria": "COMIDA EMPLEADOS", "monto": 50})
    assert r.status_code == 200
    salidas = cliente.get(f"/api/v2/salidas?fecha={hoy}&sucursal=Santa Catarina", headers=caja).json()
    assert [s["concepto"] for s in salidas] == ["Hielo"]
    corte = cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=Santa Catarina", headers=caja).json()
    assert corte["efectivo"]["esperado"] == 120
    assert cliente.post("/api/v2/salidas", headers=caja, json={
        "fecha": hoy, "sucursal": "Santa Catarina", "concepto": "x", "categoria": "y", "monto": 0}).status_code == 400
    assert cliente.delete(f"/api/v2/salidas/{salidas[0]['id']}", headers=caja).status_code == 200
    corte = cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=Santa Catarina", headers=caja).json()
    assert corte["efectivo"]["esperado"] == 170


def test_catalogo_de_sucursales(cliente):
    nombres = [x["nombre"] for x in cliente.get("/api/sucursales", headers=MAESTRO).json()]
    assert "Santa Catarina" in nombres and "García" in nombres
    # un usuario de sucursal necesita una sucursal del catálogo
    for suc in ("", "Monterrey"):
        r = cliente.post("/api/usuarios", headers=MAESTRO, json={
            "usuario": "sinsuc", "nombre": "x", "rol": "sucursal", "sucursal": suc, "password": "secreto123"})
        assert r.status_code == 400
    assert cliente.post("/api/usuarios", headers=MAESTRO, json={
        "usuario": "garcia1", "nombre": "Caja García", "rol": "sucursal", "sucursal": "García", "password": "secreto123"}).status_code == 200
    # el dueño no puede trabajar con una sucursal que no existe
    hoy = date.today().isoformat()
    assert cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=Inventada", headers=MAESTRO).status_code == 400


def test_una_sucursal_no_ve_ni_toca_la_otra(cliente):
    hoy = date.today().isoformat()
    santa, garcia = auth("caja1", "secreto123"), auth("garcia1", "secreto123")
    assert cliente.get("/api/v2/sucursales", headers=garcia).json() == ["García"]
    venta = cliente.post("/api/v2/ventas", headers=garcia, json={
        "fecha": hoy, "hora": "15:00", "sucursal": "Santa Catarina", "forma_pago": "Efectivo",
        "items": [{"clave": "TAP", "cantidad": 3}]}).json()
    assert venta["sucursal"] == "García"          # aunque pidió otra, cae en la suya
    # lo que pide García siempre es de García
    ventas = cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=Santa Catarina", headers=garcia).json()
    assert ventas and {v["sucursal"] for v in ventas} == {"García"}
    corte = cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=Santa Catarina", headers=garcia).json()
    assert corte["sucursal"] == "García"
    # el resumen lo ve el gerente, y solo el de su sucursal
    cliente.post("/api/usuarios", headers=MAESTRO, json={"usuario": "ger_res", "nombre": "g", "rol": "gerente", "sucursal": "García", "password": "secreto123"})
    resumen = cliente.get(f"/api/v2/resumen-dia?fecha={hoy}", headers=auth("ger_res", "secreto123")).json()
    assert [x["sucursal"] for x in resumen["sucursales"]] == ["García"]
    # no puede cancelar ventas ni borrar salidas de Santa Catarina
    de_santa = cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=Santa Catarina", headers=santa).json()[0]
    assert cliente.post(f"/api/v2/ventas/{de_santa['id']}/cancelar", headers=garcia).status_code == 403
    assert cliente.post(f"/api/v2/ventas/{de_santa['id']}/solicitar-cancelacion", headers=garcia,
                        json={"motivo": "prueba"}).status_code == 404
    cliente.post("/api/v2/salidas", headers=santa, json={
        "fecha": hoy, "sucursal": "Santa Catarina", "concepto": "Gas", "categoria": "COMIDA EMPLEADOS", "monto": 30})
    salida = cliente.get(f"/api/v2/salidas?fecha={hoy}", headers=santa).json()[0]
    assert cliente.delete(f"/api/v2/salidas/{salida['id']}", headers=garcia).status_code == 404
    assert cliente.get(f"/api/v2/salidas?fecha={hoy}", headers=garcia).json() == []
    # el dueño sí ve las dos
    resumen = cliente.get(f"/api/v2/resumen-dia?fecha={hoy}", headers=MAESTRO).json()
    assert {"García", "Santa Catarina"} <= {x["sucursal"] for x in resumen["sucursales"]}


def test_renombrar_y_juntar_sucursales(cliente):
    hoy = date.today().isoformat()
    assert cliente.post("/api/sucursales", headers=MAESTRO, json={"nombre": "Sta Catarina"}).status_code == 200
    cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "16:00", "sucursal": "Sta Catarina", "forma_pago": "Efectivo",
        "items": [{"clave": "TAP", "cantidad": 1}]})
    antes = len(cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=Santa Catarina", headers=MAESTRO).json())
    r = cliente.post("/api/sucursales/Sta Catarina", headers=MAESTRO, json={"nuevo_nombre": "Santa Catarina"}).json()
    assert r["movidos"].get("ventas") == 1
    assert "Sta Catarina" not in [x["nombre"] for x in r["sucursales"]]
    despues = len(cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=Santa Catarina", headers=MAESTRO).json())
    assert despues == antes + 1


def test_menu_consolidado_con_queso_y_extras(cliente):
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu?vendibles=true", headers=MAESTRO).json()}
    assert menu["PAPCQ"]["variante_de"] == "PAPS" and menu["PAPS"]["variante_de"] is None
    extras = {m["nombre"]: m["precio"] for m in menu.values() if m["categoria"] == "Extras"}
    assert extras == {"Chorizo extra": 15, "Tortillas extra": 15, "Frijoles extra": 15, "Medio aguacate": 15, "Salchicha": 15,
                      "Champiñones": 15, "Nopales": 15, "Queso extra": 15, "Guacamole": 25}
    hoy = date.today().isoformat()
    v = cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "14:00", "sucursal": "García", "forma_pago": "Efectivo",
        "items": [{"clave": "PAPCQ", "cantidad": 2, "extras": ["AGUACATE", "EXTRAT"]}]}).json()
    assert v["total"] == 2 * (130 + 15 + 15)
    assert [i["clave"] for i in v["items"]] == ["PAPCQ", "AGUACATE", "EXTRAT"]
    assert v["items"][1]["es_extra"] and v["items"][1]["cantidad"] == 2
    # un platillo no puede ir como extra
    r = cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "14:01", "sucursal": "García", "forma_pago": "Efectivo",
        "items": [{"clave": "PAPS", "cantidad": 1, "extras": ["TAP"]}]})
    assert r.status_code == 400
    # guardar el platillo desde Menú no pierde la liga "con queso"
    cliente.post("/api/v2/menu/completo", headers=MAESTRO, json={
        "clave": "PAPCQ", "nombre": "Parrillada personal con queso", "categoria": "Parrilladas", "precio": 130,
        "precio_plataforma": 174, "activo": True, "insumos": {"carne": 0.12}})
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu", headers=MAESTRO).json()}
    assert menu["PAPCQ"]["variante_de"] == "PAPS"


def test_extra_de_plataforma(cliente):
    hoy = date.today().isoformat()
    # viene con 20% para lo que no tiene precio apps
    assert cliente.get("/api/v2/ajustes-plataforma", headers=MAESTRO).json()["pct_plataforma"] == 20
    v = cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "15:00", "sucursal": "García", "forma_pago": "Uber",
        "items": [{"clave": "AGUACATE", "cantidad": 1}, {"clave": "TAP", "cantidad": 1}]}).json()
    assert v["total"] == 18 + 23
    assert cliente.post("/api/v2/ajustes-plataforma", headers=MAESTRO, json={"pct_plataforma": 30}).json()["pct_plataforma"] == 30
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu?vendibles=true", headers=MAESTRO).json()}
    assert menu["AGUACATE"]["precio_apps"] == 20      # 15 * 1.3 = 19.5 -> 20
    assert menu["TAP"]["precio_apps"] == 23           # tiene su precio apps propio
    v = cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "15:01", "sucursal": "García", "forma_pago": "DiDi",
        "items": [{"clave": "TAP", "cantidad": 1, "extras": ["AGUACATE"]}]}).json()
    assert v["total"] == 23 + 20
    # el % solo lo cambia el dueño
    assert cliente.post("/api/v2/ajustes-plataforma", headers=auth("garcia1", "secreto123"), json={"pct_plataforma": 0}).status_code == 403


def test_compras_por_sucursal(cliente):
    hoy = date.today().isoformat()
    # compras es del gerente (y del dueño)
    for u, suc in (("ger_cg", "García"), ("ger_cs", "Santa Catarina")):
        cliente.post("/api/usuarios", headers=MAESTRO, json={"usuario": u, "nombre": u, "rol": "gerente", "sucursal": suc, "password": "secreto123"})
    garcia, santa = auth("ger_cg", "secreto123"), auth("ger_cs", "secreto123")
    assert cliente.get("/api/v2/compras", headers=auth("garcia1", "secreto123")).status_code == 403
    r = cliente.post("/api/v2/compras", headers=garcia, json={
        "fecha": hoy, "ingrediente": "Tortillas", "proveedor": "Tortillería", "cantidad": 10, "unidad": "kg",
        "precio_total": 250, "sucursal": "Santa Catarina"})
    assert r.status_code == 200
    cliente.post("/api/v2/compras", headers=santa, json={
        "fecha": hoy, "ingrediente": "Queso", "proveedor": "Sam's", "precio_total": 400})
    d = cliente.get(f"/api/v2/compras?desde={hoy}&hasta={hoy}", headers=garcia).json()
    assert [c["ingrediente"] for c in d["compras"]] == ["Tortillas"] and d["compras"][0]["sucursal"] == "García"
    assert d["resumen"]["total"] == 250 and not d["puede_editar"]
    id_compra = d["compras"][0]["id"]
    # la sucursal no puede corregir ni borrar
    assert cliente.post(f"/api/v2/compras/{id_compra}", headers=garcia, json={"fecha": hoy, "ingrediente": "x", "precio_total": 1}).status_code == 403
    assert cliente.delete(f"/api/v2/compras/{id_compra}", headers=garcia).status_code == 403
    # el dueño ve todas, corrige y borra
    todas = cliente.get(f"/api/v2/compras?desde={hoy}&hasta={hoy}", headers=MAESTRO).json()
    assert {c["sucursal"] for c in todas["compras"]} >= {"García", "Santa Catarina"} and todas["puede_editar"]
    assert cliente.post(f"/api/v2/compras/{id_compra}", headers=MAESTRO, json={
        "fecha": hoy, "ingrediente": "Tortillas de maíz", "proveedor": "Tortillería", "cantidad": 10, "unidad": "kg", "precio_total": 260}).status_code == 200
    d = cliente.get(f"/api/v2/compras?desde={hoy}&hasta={hoy}&sucursal=García", headers=MAESTRO).json()
    assert d["compras"][0]["precio_total"] == 260 and d["compras"][0]["sucursal"] == "García"
    assert cliente.delete(f"/api/v2/compras/{id_compra}", headers=MAESTRO).status_code == 200


def test_avisos_configurables(cliente):
    hoy = date.today().isoformat()
    dueno = auth("dueno1", "secreto123")
    # dueno1 quiere avisos de García; el maestro no eligió nada
    assert cliente.post("/api/v2/notificaciones/preferencias", headers=dueno, json={"preferencias": [
        {"tipo": "corte_caja", "sucursal": "García"}, {"tipo": "alerta", "sucursal": "García"},
        {"tipo": "inventado", "sucursal": "García"}]}).status_code == 200
    cliente.post("/api/v2/corte", headers=auth("garcia1", "secreto123"), json={"fecha": hoy, "efectivo_contado": 1})
    d = cliente.get("/api/v2/notificaciones", headers=dueno).json()
    titulos = [a["titulo"] for a in d["avisos"]]
    assert "Corte de caja en García" in titulos and "Efectivo en García" in titulos   # faltante -> alerta
    assert d["sin_leer"] == 2 and len(d["preferencias"]) == 2
    assert cliente.get("/api/v2/notificaciones", headers=MAESTRO).json()["avisos"] == []
    # un usuario de sucursal solo puede elegir la suya
    cliente.post("/api/v2/notificaciones/preferencias", headers=auth("caja1", "secreto123"), json={"preferencias": [
        {"tipo": "corte_caja", "sucursal": "García"}, {"tipo": "corte_caja", "sucursal": "Santa Catarina"}]})
    prefs = cliente.get("/api/v2/notificaciones", headers=auth("caja1", "secreto123")).json()["preferencias"]
    assert prefs == [{"tipo": "corte_caja", "sucursal": "Santa Catarina"}]
    cliente.post("/api/v2/notificaciones/leidas", headers=dueno)
    assert cliente.get("/api/v2/notificaciones", headers=dueno).json()["sin_leer"] == 0


def test_borrar_datos_de_prueba_de_un_dia(cliente):
    hoy = date.today().isoformat()
    cliente.post("/api/sucursales", headers=MAESTRO, json={"nombre": "Santa"})
    cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": "2026-01-02", "hora": "10:00", "sucursal": "Santa", "forma_pago": "Efectivo", "items": [{"clave": "TAP", "cantidad": 1}]})
    cliente.post("/api/v2/corte", headers=MAESTRO, json={"fecha": "2026-01-02", "sucursal": "Santa", "efectivo_contado": 18})
    dias = cliente.get("/api/sucursales/Santa/datos", headers=MAESTRO).json()
    assert dias == [{"fecha": "2026-01-02", "datos": {"ventas": 1, "cortes de caja": 1}}]
    assert cliente.delete("/api/sucursales/Santa/datos/2026-01-02", headers=auth("garcia1", "secreto123")).status_code == 403
    r = cliente.delete("/api/sucursales/Santa/datos/2026-01-02", headers=MAESTRO).json()
    assert r["borrados"]["ventas"] == 1
    assert cliente.get("/api/sucursales/Santa/datos", headers=MAESTRO).json() == []
    con = sqlite3.connect(cliente.base)
    huerfanos = con.execute("SELECT COUNT(*) FROM venta_items WHERE venta_id NOT IN (SELECT id FROM ventas)").fetchone()[0]
    con.close()
    assert huerfanos == 0
    # lo de otras sucursales sigue
    assert cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=García", headers=MAESTRO).json()


def test_entrar_con_pantalla_y_sesion(cliente):
    from fastapi.testclient import TestClient
    c = TestClient(cliente.main.app)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"
    assert c.get("/login").status_code == 200
    assert "www-authenticate" not in {k.lower() for k in c.get("/api/yo").headers}
    assert c.post("/api/login", json={"usuario": "garcia1", "password": "mala"}).status_code == 401
    assert c.post("/api/login", json={"usuario": "garcia1", "password": "secreto123"}).status_code == 200
    assert c.get("/api/yo").json()["usuario"] == "garcia1"
    assert c.get("/").status_code == 200
    # cambiar la contraseña cierra las sesiones abiertas
    cliente.post("/api/usuarios/garcia1/password", headers=MAESTRO, json={"password": "otra-clave"})
    assert c.get("/api/yo").status_code == 401
    assert c.post("/api/login", json={"usuario": "maestro", "password": "clave-maestra"}).status_code == 200
    assert c.get("/api/yo").json()["rol"] == "dueno"
    c.post("/api/logout")
    assert c.get("/api/yo").status_code == 401


def test_efectivo_didi_y_cargo_de_envio(cliente):
    hoy = "2026-02-03"
    formas = [f["forma_pago"] for f in cliente.get("/api/v2/formas-pago", headers=MAESTRO).json()]
    assert "Efectivo DiDi" in formas
    v = cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "19:00", "sucursal": "García", "forma_pago": "Efectivo DiDi", "recibido": 200,
        "cargo_envio": 30, "items": [{"clave": "TAP", "cantidad": 2}]}).json()
    # precio de apps (23) + envío; se cobró en efectivo y da cambio
    assert v["total"] == 2 * 23 + 30 and v["cambio"] == 200 - 76
    assert v["items"][-1]["clave"] == "ENVIO" and v["items"][-1]["importe"] == 30
    cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": hoy, "hora": "19:05", "sucursal": "García", "forma_pago": "Efectivo", "items": [{"clave": "TAB", "cantidad": 1}]})
    corte = cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=García", headers=MAESTRO).json()
    assert corte["efectivo"]["ventas_en_efectivo"] == 76 + 21     # las dos entran a la caja
    assert (corte["efectivo"]["ventas_caja"], corte["efectivo"]["ventas_efectivo_didi"]) == (21, 76)
    # el envío no descuenta inventario ni sale como platillo sin receta
    from app import caja
    assert "ENVIO" not in {p.clave for p in caja.ventas_para_inventario(hoy, "García")}
    for malo in (-5, 5000, "abc"):
        r = cliente.post("/api/v2/ventas", headers=MAESTRO, json={
            "fecha": hoy, "hora": "19:10", "sucursal": "García", "forma_pago": "Efectivo",
            "cargo_envio": malo, "items": [{"clave": "TAP", "cantidad": 1}]})
        assert r.status_code == 400, malo


def test_cancelar_solo_gerente_y_dueno_la_caja_pide(cliente):
    hoy = "2026-02-04"
    for usuario, rol, suc in (("gerente_g", "gerente", "García"), ("gerente_s", "gerente", "Santa Catarina")):
        r = cliente.post("/api/usuarios", headers=MAESTRO, json={
            "usuario": usuario, "nombre": usuario, "rol": rol, "sucursal": suc, "password": "secreto123"})
        assert r.status_code == 200, r.text
    caja_g, ger_g, ger_s = auth("garcia1", "otra-clave"), auth("gerente_g", "secreto123"), auth("gerente_s", "secreto123")
    nueva = lambda: cliente.post("/api/v2/ventas", headers=caja_g, json={
        "fecha": hoy, "hora": "13:00", "sucursal": "García", "forma_pago": "Efectivo",
        "items": [{"clave": "TAP", "cantidad": 1}]}).json()
    v1, v2, v3 = nueva(), nueva(), nueva()
    assert "id" in v1, v1
    # la caja no cancela ni ve/resuelve solicitudes
    assert cliente.post(f"/api/v2/ventas/{v1['id']}/cancelar", headers=caja_g).status_code == 403
    assert cliente.get("/api/v2/cancelaciones", headers=caja_g).status_code == 403
    # pide con motivo (obligatorio) y no dos veces
    url = f"/api/v2/ventas/{v1['id']}/solicitar-cancelacion"
    assert cliente.post(url, headers=caja_g, json={"motivo": ""}).status_code == 400
    assert cliente.post(url, headers=caja_g, json={"motivo": "Se cobró doble"}).status_code == 200
    assert cliente.post(url, headers=caja_g, json={"motivo": "otra vez"}).status_code == 400
    assert cliente.post(f"/api/v2/ventas/{v2['id']}/solicitar-cancelacion", headers=caja_g, json={"motivo": "Cliente se fue"}).status_code == 200
    ventas = {v["id"]: v for v in cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=García", headers=caja_g).json()}
    assert ventas[v1["id"]]["cancelacion_pendiente"] and ventas[v1["id"]]["estado"] == "pagada"
    # el gerente de García las ve; el de Santa Catarina no, ni puede resolverlas
    sols = cliente.get("/api/v2/cancelaciones", headers=ger_g).json()
    assert [s["venta"]["id"] for s in sols] == [v1["id"], v2["id"]] and sols[0]["motivo"] == "Se cobró doble"
    assert cliente.get("/api/v2/cancelaciones", headers=ger_s).json() == []
    assert cliente.post(f"/api/v2/cancelaciones/{sols[0]['id']}", headers=ger_s, json={"aprobar": True}).status_code == 404
    # aprueba una (se cancela) y rechaza la otra (sigue pagada)
    assert cliente.post(f"/api/v2/cancelaciones/{sols[0]['id']}", headers=ger_g, json={"aprobar": True}).status_code == 200
    assert cliente.post(f"/api/v2/cancelaciones/{sols[1]['id']}", headers=ger_g, json={"aprobar": False}).status_code == 200
    assert cliente.post(f"/api/v2/cancelaciones/{sols[1]['id']}", headers=ger_g, json={"aprobar": True}).status_code == 400
    ventas = {v["id"]: v for v in cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=García", headers=caja_g).json()}
    assert ventas[v1["id"]]["estado"] == "cancelada" and ventas[v2["id"]]["estado"] == "pagada"
    assert not ventas[v2["id"]]["cancelacion_pendiente"]
    # el gerente y el dueño cancelan directo; el gerente de otra sucursal no
    assert cliente.post(f"/api/v2/ventas/{v3['id']}/cancelar", headers=ger_s).status_code == 404
    assert cliente.post(f"/api/v2/ventas/{v3['id']}/cancelar", headers=ger_g).status_code == 200
    assert cliente.post(f"/api/v2/ventas/{v2['id']}/cancelar", headers=MAESTRO).status_code == 200
    assert cliente.get("/api/v2/cancelaciones", headers=MAESTRO).json() == []
    # el gerente no entra a lo de administración
    assert cliente.get("/api/usuarios", headers=ger_g).status_code == 403


def test_inventario_en_orden_del_control_diario_y_guacamole_en_apps(cliente):
    r = cliente.get("/api/v2/inventario-dia?fecha=2026-02-05&sucursal=García", headers=MAESTRO).json()
    assert [p["producto"] for p in r["productos"]] == [
        "ARRACHERA CRUDO", "ARRACHERA COCIDA", "BISTEK COCIDO", "PIERNA CRUDA", "TROMPO MONTADO", "TROMPO COCIDO",
        "CORTADILLO CRUDO", "POZOLE", "FRIJOLES CHARROS", "QUESO CHIHUAHUA", "CHORIZO", "TOCINO", "TORTILLA",
        "TELERA", "REFRESCO 600", "AGUA CIEL"]
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu", headers=MAESTRO).json()}
    import math
    pct = cliente.get("/api/v2/ajustes-plataforma", headers=MAESTRO).json()["pct_plataforma"]
    # ya no se queda en $25 en apps: sube con el extra de plataforma como los demás
    assert menu["GUACAMOLE"]["precio"] == 25 and menu["GUACAMOLE"]["precio_apps"] == math.ceil(25 * (1 + pct / 100)) > 25


def test_especial_frijoles_con_carne_y_queso(cliente):
    m = {x["clave"]: x for x in cliente.get("/api/v2/menu?insumos=true", headers=MAESTRO).json()}["FRIJCYQ"]
    assert m["nombre"] == "Frijoles con carne y queso" and m["precio"] == 40 and m["activo"]
    assert m["insumos"] == {"carne": 0.025, "queso": 0.025}


def test_para_llevar_en_caja_y_siempre_en_apps(cliente):
    base = {"fecha": "2026-02-06", "hora": "14:00", "sucursal": "García", "items": [{"clave": "TAP", "cantidad": 1}]}
    aqui = cliente.post("/api/v2/ventas", headers=MAESTRO, json={**base, "forma_pago": "Efectivo"}).json()
    llevar = cliente.post("/api/v2/ventas", headers=MAESTRO, json={**base, "forma_pago": "Efectivo", "para_llevar": True}).json()
    uber = cliente.post("/api/v2/ventas", headers=MAESTRO, json={**base, "forma_pago": "Uber"}).json()
    assert (aqui["para_llevar"], llevar["para_llevar"], uber["para_llevar"]) == (False, True, True)


def test_venta_atrasada_con_precio_solo_dueno(cliente):
    base = {"fecha": "2026-02-07", "hora": "17:30", "sucursal": "García", "forma_pago": "DiDi",
            "items": [{"clave": "PIRCHA", "cantidad": 2, "precio": 75, "extras": [{"clave": "EXTRAT", "precio": 15}, "EXTRACHOR"]}]}
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu", headers=MAESTRO).json()}
    v = cliente.post("/api/v2/ventas", headers=MAESTRO, json=base).json()
    chor = menu["EXTRACHOR"]["precio_apps"]
    assert [i["precio_unitario"] for i in v["items"]] == [75, 15, chor] and v["total"] == 2 * (75 + 15 + chor)
    # la caja no puede poner precios: manda el menú
    c = cliente.post("/api/v2/ventas", headers=auth("garcia1", "otra-clave"), json=base).json()
    assert c["items"][0]["precio_unitario"] != 75


def test_analitica_solo_duenos_y_cifras(cliente):
    from datetime import date as _d, timedelta
    hasta = _d(2027, 3, 31)
    dia = lambda n: (hasta - timedelta(days=n)).isoformat()
    for u, rol in (("caja_an", "sucursal"), ("ger_an", "gerente")):
        cliente.post("/api/usuarios", headers=MAESTRO, json={"usuario": u, "nombre": u, "rol": rol, "sucursal": "García", "password": "secreto123"})
    caja_g, ger = auth("caja_an", "secreto123"), auth("ger_an", "secreto123")
    url = f"/api/v2/analitica?periodo=7&hasta={hasta.isoformat()}"
    # solo dueños, aunque lleguen por la URL
    assert cliente.get(url, headers=caja_g).status_code == 403
    assert cliente.get(url, headers=ger).status_code == 403
    vacio = cliente.get(url, headers=MAESTRO).json()
    assert vacio["kpis"]["venta"] == 0 and vacio["platillos"] == []
    menu = {m["clave"]: m for m in cliente.get("/api/v2/menu", headers=MAESTRO).json()}
    tap, ordb, tap_apps = menu["TAP"]["precio"], menu["ORDB"]["precio"], menu["TAP"]["precio_apps"]
    venta = lambda fecha, hora, forma, items, **extra: cliente.post("/api/v2/ventas", headers=MAESTRO, json={
        "fecha": fecha, "hora": hora, "sucursal": extra.pop("suc", "García"), "forma_pago": forma, "items": items, **extra}).json()
    venta(dia(0), "13:10", "Efectivo", [{"clave": "TAP", "cantidad": 4}])                   # 84 comedor
    venta(dia(0), "20:05", "Tarjeta", [{"clave": "ORDB", "cantidad": 1}], para_llevar=True)  # 98 para llevar
    cancelada = venta(dia(1), "21:00", "Efectivo", [{"clave": "ORDB", "cantidad": 5}])
    venta(dia(1), "21:30", "Efectivo", [{"clave": "TAP", "cantidad": 1}], suc="Santa Catarina")  # 21
    venta(dia(8), "14:00", "Efectivo", [{"clave": "TAP", "cantidad": 2}])                   # periodo anterior: 42
    cliente.post(f"/api/v2/ventas/{cancelada['id']}/cancelar", headers=MAESTRO)
    r = cliente.get(url, headers=MAESTRO).json()
    k = r["kpis"]
    assert (k["venta"], k["tickets"], k["dias_con_venta"]) == (5 * tap + ordb, 3, 2)
    assert k["ticket_promedio"] == round((5 * tap + ordb) / 3, 2) and k["promedio_diario"] == (5 * tap + ordb) / 2
    assert r["anterior"]["venta"] == 2 * tap and k["var_venta"] == round((5 * tap + ordb - 2 * tap) / (2 * tap) * 100, 1)
    assert [(s["sucursal"], s["venta"]) for s in r["por_sucursal"]][:2] == [("García", 4 * tap + ordb), ("Santa Catarina", tap)]
    assert {m["nombre"]: m["venta"] for m in r["mix_canal"]} == {"Comedor": 5 * tap, "Para llevar": ordb}
    assert sum(p["ingreso"] for p in r["platillos"]) == 5 * tap + ordb and r["platillos"][-1]["acumulado"] == 100
    assert r["pareto"]["total"] == 2 and len(r["serie"]) == 7 and r["serie"][-1]["venta"] == 4 * tap + ordb
    celda = next(c for c in r["calor"]["celdas"] if c["dia"] == hasta.weekday() and c["hora"] == 20)
    assert celda["venta"] == ordb
    # una sucursal: desglose por turno
    g = cliente.get(url + "&alcance=García", headers=MAESTRO).json()
    assert g["por_sucursal"] == [] and {t["turno"]: t["venta"] for t in g["por_turno"]} == {"Mañana": 0, "Comida": 4 * tap, "Noche": ordb}
    # una captura atrasada aparece sola (sincronización por firma)
    venta(dia(3), "15:00", "Uber", [{"clave": "TAP", "cantidad": 1}])
    r2 = cliente.get(url, headers=MAESTRO).json()
    assert r2["kpis"]["venta"] == 5 * tap + ordb + tap_apps and any(m["nombre"] == "Apps / delivery" for m in r2["mix_canal"])
    assert cliente.get(f"/api/v2/analitica?periodo=nada", headers=MAESTRO).status_code == 400


def test_cajero_solo_caja_y_gerente_ve_resumen(cliente):
    hoy = date.today().isoformat()
    for u, rol in (("cajero_g", "cajero"), ("ger_g2", "gerente")):
        r = cliente.post("/api/usuarios", headers=MAESTRO, json={"usuario": u, "nombre": u, "rol": rol, "sucursal": "García", "password": "secreto123"})
        assert r.status_code == 200, r.text
    # el cajero no se convierte en otro perfil al reiniciar la lista
    assert {u["usuario"]: u["rol"] for u in cliente.get("/api/usuarios", headers=MAESTRO).json()}["cajero_g"] == "cajero"
    cajero, gerente = auth("cajero_g", "secreto123"), auth("ger_g2", "secreto123")
    for ruta in ("/api/v2/menu", "/api/v2/formas-pago", "/api/v2/sucursales", f"/api/v2/ventas?fecha={hoy}", "/api/v2/notificaciones", "/api/yo"):
        assert cliente.get(ruta, headers=cajero).status_code == 200, ruta
    v = cliente.post("/api/v2/ventas", headers=cajero, json={"fecha": hoy, "forma_pago": "Efectivo", "recibido": 100,
                                                             "items": [{"clave": "TAP", "cantidad": 1}]})
    assert v.status_code == 200 and v.json()["sucursal"] == "García"
    venta = v.json()["id"]
    assert cliente.post(f"/api/v2/ventas/{venta}/cancelar", headers=cajero).status_code == 403
    assert cliente.post(f"/api/v2/ventas/{venta}/solicitar-cancelacion", headers=cajero, json={"motivo": "error"}).status_code == 200
    for metodo, ruta in (("GET", f"/api/v2/corte?fecha={hoy}"), ("GET", f"/api/v2/inventario-dia?fecha={hoy}"),
                         ("GET", f"/api/v2/salidas?fecha={hoy}"), ("GET", f"/api/v2/resumen-dia?fecha={hoy}"),
                         ("GET", "/api/v2/compras"), ("GET", "/api/v2/cancelaciones"), ("POST", "/api/v2/salidas"),
                         ("POST", "/api/v2/inventario-dia"), ("GET", "/api/v2/analitica"), ("GET", "/api/usuarios")):
        assert cliente.request(metodo, ruta, headers=cajero, json={}).status_code == 403, ruta
    # gerente: resumen, compras y cancelaciones sí; analítica y usuarios no
    for ruta in (f"/api/v2/resumen-dia?fecha={hoy}", "/api/v2/compras", "/api/v2/cancelaciones", f"/api/v2/corte?fecha={hoy}"):
        assert cliente.get(ruta, headers=gerente).status_code == 200, ruta
    for ruta in ("/api/v2/analitica", "/api/usuarios", "/api/v2/liquidaciones"):
        assert cliente.get(ruta, headers=gerente).status_code == 403, ruta
