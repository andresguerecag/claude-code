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

    from app import caja, colchon, compras, db, historial, historial_dinero, operacion, reconciliacion, respaldo, usuarios
    importlib.reload(db)
    base = tmp / "historial.db"
    for modulo in (caja, colchon, compras, historial, historial_dinero, operacion, usuarios):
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
            "usuario": usuario, "nombre": usuario, "rol": rol, "sucursal": "Santa" if rol == "sucursal" else "",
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
        ("GET", "/api/v2/menu"), ("GET", "/api/v2/formas-pago"), ("GET", f"/api/v2/ventas?fecha={hoy}&sucursal=Santa"),
        ("GET", f"/api/v2/corte?fecha={hoy}&sucursal=Santa"), ("GET", f"/api/v2/inventario-dia?fecha={hoy}&sucursal=Santa"),
        ("GET", f"/api/v2/resumen-dia?fecha={hoy}"), ("GET", f"/api/v2/salidas?fecha={hoy}&sucursal=Santa"),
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
    assert v["total"] == 220 and v["sucursal"] == "Santa"
    v = cliente.post("/api/v2/ventas", headers=caja, json={
        "fecha": hoy, "hora": "13:05", "sucursal": "Santa", "forma_pago": "Efectivo",
        "items": [{"clave": "ORDP", "cantidad": 2}], "recibido": 200}).json()
    assert v["total"] == 170 and v["cambio"] == 30
    # una salida de efectivo baja lo que debe haber en caja
    r = cliente.post("/api/v2/salidas", headers=caja, json={
        "fecha": hoy, "sucursal": "Santa", "concepto": "Hielo", "categoria": "COMIDA EMPLEADOS", "monto": 50})
    assert r.status_code == 200
    salidas = cliente.get(f"/api/v2/salidas?fecha={hoy}&sucursal=Santa", headers=caja).json()
    assert [s["concepto"] for s in salidas] == ["Hielo"]
    corte = cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=Santa", headers=caja).json()
    assert corte["efectivo"]["esperado"] == 120
    assert cliente.post("/api/v2/salidas", headers=caja, json={
        "fecha": hoy, "sucursal": "Santa", "concepto": "x", "categoria": "y", "monto": 0}).status_code == 400
    assert cliente.delete(f"/api/v2/salidas/{salidas[0]['id']}", headers=caja).status_code == 200
    corte = cliente.get(f"/api/v2/corte?fecha={hoy}&sucursal=Santa", headers=caja).json()
    assert corte["efectivo"]["esperado"] == 170
