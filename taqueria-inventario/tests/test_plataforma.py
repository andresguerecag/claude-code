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

    from app import caja, colchon, compras, db, historial, historial_dinero, operacion, reconciliacion, respaldo, sucursales, usuarios
    importlib.reload(db)
    base = tmp / "historial.db"
    for modulo in (caja, colchon, compras, historial, historial_dinero, operacion, sucursales, usuarios):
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
    assert r["roles"] == {"dueno": "Dueño", "sucursal": "Sucursal / Caja"}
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
        ("GET", f"/api/v2/resumen-dia?fecha={hoy}"), ("GET", f"/api/v2/salidas?fecha={hoy}&sucursal=Santa Catarina"),
        ("GET", "/api/v2/categorias-gasto"),
    ]
    for metodo, ruta in permitidos:
        assert cliente.request(metodo, ruta, headers=caja).status_code == 200, ruta
    prohibidos = [
        ("GET", "/api/usuarios"), ("GET", "/api/v2/liquidaciones"), ("GET", "/api/v2/saldos?desde=2026-01-01&hasta=2026-12-31"),
        ("GET", "/api/v2/respaldo.xlsx"), ("GET", "/api/v2/pareto"), ("POST", "/api/v2/menu/completo"),
        ("POST", "/api/v2/formas-pago"), ("GET", "/api/historial"), ("GET", "/api/compras"),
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
    resumen = cliente.get(f"/api/v2/resumen-dia?fecha={hoy}", headers=garcia).json()
    assert [x["sucursal"] for x in resumen["sucursales"]] == ["García"]
    # no puede cancelar ventas ni borrar salidas de Santa Catarina
    de_santa = cliente.get(f"/api/v2/ventas?fecha={hoy}&sucursal=Santa Catarina", headers=santa).json()[0]
    assert cliente.post(f"/api/v2/ventas/{de_santa['id']}/cancelar", headers=garcia).status_code == 404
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
