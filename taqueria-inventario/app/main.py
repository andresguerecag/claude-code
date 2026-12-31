"""
App web sencilla: arrastras el "Formato de corte" (excel que manda la
sucursal cada noche) y el reporte de ventas de Wansoft, y te regresa el
reporte de conciliacion de inventario del dia.
"""
import logging
import os
import re
import secrets
import tempfile
from datetime import date
from pathlib import Path

from fastapi import Body, Depends, FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles

_logger = logging.getLogger("uvicorn.error")

from . import analitica, asesor_compras, caja, db, colchon, operacion, compras, dinero, exportar, historial, historial_dinero, notificaciones, pareto, reconciliacion, respaldo, resumen_ia, sesiones, sucursales, usuarios

STATIC_DIR = Path(__file__).parent / "static"

# Acceso maestro: usuario/contraseña de variables de entorno (nunca escritos
# en el código). Siempre funciona, con perfil de dueño, aunque se borren o
# desactiven todos los usuarios del panel -- así nadie se queda fuera.
# Además, cada persona puede tener su propio usuario con su perfil
# (ver usuarios.py). Sin acceso maestro configurado y sin usuarios creados,
# la app queda abierta (útil para correrla local en tu compu).
_APP_USUARIO = os.environ.get("APP_USUARIO")
_APP_PASSWORD = os.environ.get("APP_PASSWORD")
_seguridad = HTTPBasic(auto_error=False)


# Lo que se puede abrir sin haber entrado: la pantalla de entrada y lo que
# necesita para verse.
_PUBLICO = ("/login", "/api/login", "/api/logout", "/static/logo.jpg", "/favicon.ico", "/sw.js")


def _maestro() -> dict:
    return {"usuario": _APP_USUARIO, "nombre": "Acceso maestro", "rol": "dueno", "sucursal": "", "maestro": True}


def requiere_acceso(request: Request, credenciales: HTTPBasicCredentials | None = Depends(_seguridad)):
    if request.url.path in _PUBLICO:
        request.state.usuario = None
        return
    maestro_configurado = bool(_APP_USUARIO and _APP_PASSWORD)
    usuario = None
    # 1) sesión con cookie (la pantalla de entrada)
    sesion = sesiones.leer(request.cookies.get(sesiones.COOKIE))
    if sesion:
        nombre, huella = sesion
        if maestro_configurado and nombre == _APP_USUARIO and secrets.compare_digest(huella, sesiones.huella_maestra()):
            usuario = _maestro()
        else:
            usuario = usuarios.por_sesion(nombre, huella)
    # 2) usuario y contraseña en la petición (para herramientas y pruebas)
    if usuario is None and credenciales is not None:
        if (maestro_configurado
                and secrets.compare_digest(credenciales.username, _APP_USUARIO)
                and secrets.compare_digest(credenciales.password, _APP_PASSWORD)):
            usuario = _maestro()
        else:
            usuario = usuarios.verificar(credenciales.username, credenciales.password)
    if usuario is None:
        if not maestro_configurado and not usuarios.hay_usuarios():
            usuario = {"usuario": "local", "nombre": "Uso local", "rol": "dueno", "sucursal": "", "maestro": True}
        else:
            # Sin la ventanita del navegador: la página manda a /login.
            if request.method == "GET" and request.url.path == "/":
                raise HTTPException(status_code=303, headers={"Location": "/login"})
            raise HTTPException(status_code=401, detail="Tu sesión terminó. Vuelve a entrar.")
    if not usuarios.permitido(usuario["rol"], request.method, request.url.path):
        raise HTTPException(status_code=403, detail="Tu perfil no tiene acceso a esta sección.")
    request.state.usuario = usuario


app = FastAPI(title="Conciliacion de inventario - Taqueria", dependencies=[Depends(requiere_acceso)])


@app.exception_handler(db.BaseDeDatosNoDisponible)
def manejar_base_no_disponible(request: Request, exc: Exception):
    """La base de datos (Supabase) no contestó a tiempo: 503 con un mensaje
    claro. La caja lo trata como "sin conexión" y guarda la venta para
    subirla después."""
    _logger.error("Base de datos no disponible en %s: %s", request.url.path, exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "La base de datos no responde en este momento. La caja sigue cobrando y sube las ventas sola cuando regrese."},
    )


@app.exception_handler(Exception)
def manejar_error_inesperado(request: Request, exc: Exception):
    """Si algo truena sin que lo hayamos previsto, esto evita que el
    navegador reciba una pagina de error en HTML (que no se puede leer como
    JSON y confunde con un mensaje tipo "Unexpected token") -- en vez de
    eso regresa el mensaje real del error, para poder diagnosticarlo."""
    _logger.exception("Error inesperado en %s", request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Error inesperado del servidor ({type(exc).__name__}): {exc}"},
    )


def _detectar_metadatos_wansoft(path_wansoft: str) -> dict:
    """
    Lee del propio reporte de Wansoft (sin que la usuaria tenga que
    tecleerlo):
      - la fecha completa ('Reporte del: 2026-09-05 al 2026-09-05')
      - el nombre de la sucursal ('Sucursal: T-Grill Sucursal Santa Catarina')
    """
    import openpyxl

    wb = openpyxl.load_workbook(path_wansoft, data_only=True)
    ws = wb[wb.sheetnames[0]]
    fecha_completa = dia = sucursal = None
    for row in ws.iter_rows(min_row=1, max_row=10):
        for cell in row:
            if not isinstance(cell.value, str):
                continue
            texto = cell.value.strip()
            if fecha_completa is None and "reporte del" in texto.lower():
                m = re.search(r"(\d{4}-\d{2}-\d{2})", texto)
                if m:
                    fecha_completa = m.group(1)
                    dia = fecha_completa.split("-")[2]
            if sucursal is None and texto.lower().startswith("sucursal:"):
                sucursal = texto.split(":", 1)[1].strip()
    return {"fecha": fecha_completa, "dia": dia, "sucursal": sucursal}


def _resolver_fecha_dia_sucursal(path_wansoft: str, fecha_elegida: str | None) -> dict:
    """Decide que dia/hoja usar. Si la usuaria elige una fecha a mano (nuevo
    selector), esa manda -- pero si el propio Wansoft trae una fecha
    distinta, se avisa en vez de proceder callado (podria ser que subio el
    archivo de otro dia por error)."""
    meta = _detectar_metadatos_wansoft(path_wansoft)
    if meta["sucursal"] is None:
        raise HTTPException(
            status_code=400,
            detail="No pude encontrar la sucursal ('Sucursal: ...') en el archivo que subiste como Wansoft. "
            "Verifica que sea el reporte 'Ventas Por Platillo Por Grupo' que exporta Wansoft "
            "(no otro archivo, como el control diario que se lleva aparte).",
        )

    if fecha_elegida:
        dia = fecha_elegida.split("-")[-1]
        if meta["dia"] and meta["dia"] != dia:
            raise HTTPException(
                status_code=400,
                detail=f"Elegiste el dia {dia}, pero el reporte de Wansoft dice que es del dia {meta['dia']}. "
                "Verifica que subiste el Wansoft del mismo dia que elegiste.",
            )
        return {"dia": dia, "fecha": fecha_elegida, "sucursal": meta["sucursal"], "origen": "La fecha que elegiste"}

    if meta["dia"] is None:
        raise HTTPException(
            status_code=400,
            detail="No pude encontrar la fecha ('Reporte del: ...') en el archivo de Wansoft. "
            "Verifica que sea el reporte de Ventas Por Platillo Por Grupo sin editar, o elige la fecha a mano.",
        )
    return {"dia": meta["dia"], "fecha": meta["fecha"], "sucursal": meta["sucursal"], "origen": "El reporte de Wansoft"}


def _elegir_hoja(path_formato_corte: str, dia: str, origen_fecha: str = "la fecha indicada") -> str:
    import openpyxl

    wb = openpyxl.load_workbook(path_formato_corte, read_only=True)
    for candidato in (dia, dia.lstrip("0") or "0", dia.zfill(2)):
        if candidato in wb.sheetnames:
            return candidato
    raise HTTPException(
        status_code=400,
        detail=f"{origen_fecha} es del dia {dia}, pero el formato de corte no tiene una hoja para ese dia. "
        "Verifica que subiste el 'Formato de corte' correcto (no el 'Formato de efectivo').",
    )


@app.post("/api/reconciliar")
async def reconciliar(
    formato_corte: UploadFile = File(...),
    wansoft: UploadFile = File(...),
    fecha: str | None = Form(None),
):
    with tempfile.TemporaryDirectory() as tmp:
        path_corte = Path(tmp) / "formato_corte.xlsx"
        path_wansoft = Path(tmp) / "wansoft.xlsx"
        path_corte.write_bytes(await formato_corte.read())
        path_wansoft.write_bytes(await wansoft.read())

        info = _resolver_fecha_dia_sucursal(str(path_wansoft), fecha)
        hoja = _elegir_hoja(str(path_corte), info["dia"], origen_fecha=info["origen"])

        try:
            reporte = reconciliacion.generar_reporte(
                path_formato_corte=str(path_corte),
                hoja_corte=hoja,
                path_wansoft=str(path_wansoft),
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        reporte["dia_detectado"] = info["dia"]
        reporte["fecha"] = info["fecha"]
        reporte["sucursal"] = info["sucursal"]
        historial.guardar_reporte(info["fecha"], info["sucursal"], reporte)
        return reporte


@app.get("/api/historial")
def ver_historial(sucursal: str | None = None, desde: str | None = None, hasta: str | None = None):
    return historial.listar_historial(sucursal=sucursal, desde=desde, hasta=hasta)


@app.delete("/api/historial/{fecha}/{sucursal}")
def borrar_reporte_historial(fecha: str, sucursal: str):
    historial.eliminar_reporte(fecha, sucursal)
    return {"ok": True}


@app.get("/api/dashboard")
def ver_dashboard(sucursal: str | None = None, desde: str | None = None, hasta: str | None = None):
    return historial.dashboard(sucursal=sucursal, desde=desde, hasta=hasta)


@app.get("/api/mermas")
def ver_mermas(sucursal: str | None = None, desde: str | None = None, hasta: str | None = None, insumo: str | None = None):
    return historial.mermas_detalle(sucursal=sucursal, desde=desde, hasta=hasta, insumo=insumo)


@app.get("/api/resumen-ia/disponible")
def resumen_ia_disponible():
    return {"disponible": resumen_ia.disponible()}


@app.get("/api/resumen-ia")
def ver_resumen_ia(sucursal: str | None = None, desde: str | None = None, hasta: str | None = None):
    datos = historial.dashboard(sucursal=sucursal, desde=desde, hasta=hasta)
    texto = resumen_ia.generar_resumen(datos)
    if texto is None:
        raise HTTPException(status_code=503, detail="El resumen con IA no está configurado (falta ANTHROPIC_API_KEY).")
    return {"resumen": texto}


@app.get("/api/pendientes-acumulados")
def ver_pendientes_acumulados():
    """Platillos no identificados de todo el historial, sumados y ordenados
    por volumen -- para priorizar una sesión de afinar recetas."""
    return historial.pendientes_acumulados()


@app.get("/api/historial/{fecha}/{sucursal}")
def ver_reporte_historial(fecha: str, sucursal: str):
    reporte = historial.obtener_reporte(fecha, sucursal)
    if reporte is None:
        raise HTTPException(status_code=404, detail="No hay reporte guardado para esa fecha y sucursal.")
    return reporte


@app.post("/api/exportar")
async def exportar_reporte(
    formato_corte: UploadFile = File(...),
    wansoft: UploadFile = File(...),
    fecha: str | None = Form(None),
):
    """Regenera el mismo reporte y lo entrega como Excel descargable."""
    with tempfile.TemporaryDirectory() as tmp:
        path_corte = Path(tmp) / "formato_corte.xlsx"
        path_wansoft = Path(tmp) / "wansoft.xlsx"
        path_corte.write_bytes(await formato_corte.read())
        path_wansoft.write_bytes(await wansoft.read())

        info = _resolver_fecha_dia_sucursal(str(path_wansoft), fecha)
        hoja = _elegir_hoja(str(path_corte), info["dia"], origen_fecha=info["origen"])

        try:
            reporte = reconciliacion.generar_reporte(
                path_formato_corte=str(path_corte), hoja_corte=hoja, path_wansoft=str(path_wansoft),
            )
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
        reporte["dia_detectado"] = info["dia"]
        reporte["fecha"] = info["fecha"]
        reporte["sucursal"] = info["sucursal"]

    buffer = exportar.generar_excel_reporte(reporte)
    nombre_archivo = f"conciliacion_{info['fecha']}_{info['sucursal'].replace(' ', '-')}.xlsx"
    return StreamingResponse(
        buffer,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{nombre_archivo}"'},
    )


@app.post("/api/mapeo")
def guardar_mapeo(payload: dict = Body(...)):
    """Guarda la correccion manual de una clave no identificada: a que clave
    de receta corresponde, o IGNORAR si no debe entrar al calculo (ej.
    refrescos, que se comparan distinto)."""
    clave = payload.get("clave")
    receta_o_ignorar = payload.get("receta_o_ignorar")
    if not clave or not receta_o_ignorar:
        raise HTTPException(status_code=400, detail="Falta 'clave' o 'receta_o_ignorar'.")
    reconciliacion.guardar_mapeo_manual(clave, receta_o_ignorar)
    return {"ok": True}


@app.get("/api/mapeo")
def listar_mapeo():
    """Todos los mapeos manuales guardados, para poder revisarlos y
    corregirlos (ej. algo marcado como 'ignorar' que ahora si se quiere
    contemplar)."""
    return reconciliacion.listar_mapeo_manual()


@app.delete("/api/mapeo/{clave}")
def eliminar_mapeo(clave: str):
    reconciliacion.eliminar_mapeo_manual(clave)
    return {"ok": True}


@app.get("/api/recetas")
def listar_recetas():
    return reconciliacion.listar_recetas()


@app.post("/api/recetas")
def guardar_receta(payload: dict = Body(...)):
    clave = payload.get("clave")
    nombre = payload.get("nombre", "")
    receta_por_unidad = payload.get("receta_por_unidad", {})
    if not clave:
        raise HTTPException(status_code=400, detail="Falta 'clave'.")
    try:
        reconciliacion.guardar_receta(clave, nombre, receta_por_unidad)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.delete("/api/recetas/{clave}")
def eliminar_receta(clave: str):
    reconciliacion.eliminar_receta(clave)
    return {"ok": True}


def _leer_fecha_hoja_corte(path_corte: str, hoja: str) -> str | None:
    return dinero.leer_fecha_del_corte(path_corte, hoja)


@app.post("/api/dinero/reconciliar")
async def reconciliar_dinero(
    formato_corte: UploadFile = File(...),
    sucursal: str = Form(...),
    fecha: str = Form(...),
):
    """A diferencia del inventario, aqui solo se sube el Formato de corte
    (no hace falta Wansoft) -- pero ese archivo no trae el nombre de la
    sucursal, asi que se pide en el formulario. La fecha exacta se toma del
    propio archivo cuando esta disponible (mas confiable que lo que se
    escriba a mano)."""
    if not sucursal.strip():
        raise HTTPException(status_code=400, detail="Falta indicar la sucursal.")
    with tempfile.TemporaryDirectory() as tmp:
        path_corte = Path(tmp) / "formato_corte.xlsx"
        path_corte.write_bytes(await formato_corte.read())

        dia = fecha.split("-")[-1] if fecha else ""
        if not dia:
            raise HTTPException(status_code=400, detail="Falta indicar la fecha.")
        hoja = _elegir_hoja(str(path_corte), dia, origen_fecha="La fecha que indicaste")

        try:
            reporte = dinero.generar_reporte_dinero(str(path_corte), hoja)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))

        fecha_detectada = _leer_fecha_hoja_corte(str(path_corte), hoja) or fecha
        reporte["fecha"] = fecha_detectada
        reporte["sucursal"] = sucursal.strip()
        historial_dinero.guardar_reporte(fecha_detectada, sucursal.strip(), reporte)
        return reporte


@app.get("/api/dinero/historial")
def ver_historial_dinero(sucursal: str | None = None, desde: str | None = None, hasta: str | None = None):
    return historial_dinero.listar_historial(sucursal=sucursal, desde=desde, hasta=hasta)


@app.get("/api/dinero/historial/{fecha}/{sucursal}")
def ver_reporte_historial_dinero(fecha: str, sucursal: str):
    reporte = historial_dinero.obtener_reporte(fecha, sucursal)
    if reporte is None:
        raise HTTPException(status_code=404, detail="No hay reporte de dinero guardado para esa fecha y sucursal.")
    return reporte


@app.delete("/api/dinero/historial/{fecha}/{sucursal}")
def borrar_reporte_historial_dinero(fecha: str, sucursal: str):
    historial_dinero.eliminar_reporte(fecha, sucursal)
    return {"ok": True}


@app.get("/api/dinero/dashboard")
def ver_dashboard_dinero(sucursal: str | None = None, desde: str | None = None, hasta: str | None = None):
    return historial_dinero.dashboard(sucursal=sucursal, desde=desde, hasta=hasta)


@app.get("/api/dinero/pendientes-acumulados")
def ver_pendientes_acumulados_dinero():
    return historial_dinero.pendientes_acumulados()


@app.get("/api/dinero/categorias")
def listar_categorias_gasto():
    return dinero.listar_categorias()


@app.post("/api/dinero/categorias")
def guardar_categoria_gasto(payload: dict = Body(...)):
    nombre = payload.get("nombre")
    grupo = payload.get("grupo", "General")
    if not nombre:
        raise HTTPException(status_code=400, detail="Falta 'nombre'.")
    try:
        dinero.guardar_categoria(nombre, grupo)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@app.delete("/api/dinero/categorias/{nombre}")
def eliminar_categoria_gasto(nombre: str):
    dinero.eliminar_categoria(nombre)
    return {"ok": True}


@app.post("/api/dinero/mapeo")
def guardar_mapeo_gasto(payload: dict = Body(...)):
    """Asigna manualmente un concepto de gasto en texto libre (ej. 'SUPER')
    a una categoria fija, o IGNORAR si no debe contar (nunca se adivina)."""
    concepto = payload.get("concepto")
    categoria_o_ignorar = payload.get("categoria_o_ignorar")
    if not concepto or not categoria_o_ignorar:
        raise HTTPException(status_code=400, detail="Falta 'concepto' o 'categoria_o_ignorar'.")
    dinero.guardar_mapeo_gasto(concepto, categoria_o_ignorar)
    return {"ok": True}


@app.get("/api/dinero/colchon")
def ver_colchon(sucursal: str, mes: str):
    """mes en formato 'YYYY-MM'."""
    return colchon.calcular_debo_tener(sucursal, mes)


@app.post("/api/dinero/colchon/inicial")
def guardar_colchon_inicial(payload: dict = Body(...)):
    """Colchon inicial del mes (el sobrante real del mes anterior) -- se
    captura a mano, nunca se asume $0."""
    sucursal = payload.get("sucursal")
    mes = payload.get("mes")
    monto = payload.get("monto")
    if not sucursal or not mes or monto is None:
        raise HTTPException(status_code=400, detail="Falta 'sucursal', 'mes' o 'monto'.")
    colchon.guardar_colchon_inicial(sucursal, mes, float(monto))
    return {"ok": True}


@app.post("/api/dinero/colchon/salida")
def agregar_salida_efectivo(payload: dict = Body(...)):
    """Registra una salida grande de efectivo (nomina, compra al mayoreo) --
    usa las mismas categorias que los gastos chicos del corte diario."""
    fecha = payload.get("fecha")
    sucursal = payload.get("sucursal")
    concepto = payload.get("concepto")
    categoria = payload.get("categoria")
    monto = payload.get("monto")
    if not fecha or not sucursal or not concepto or not categoria or monto is None:
        raise HTTPException(status_code=400, detail="Falta algun campo obligatorio.")
    nuevo_id = colchon.agregar_salida_efectivo(fecha, sucursal, concepto, categoria, float(monto))
    return {"ok": True, "id": nuevo_id}


@app.delete("/api/dinero/colchon/salida/{id_salida}")
def eliminar_salida_efectivo(id_salida: int):
    colchon.eliminar_salida_efectivo(id_salida)
    return {"ok": True}


@app.get("/api/v2/pareto")
def ver_pareto(desde: str | None = None, hasta: str | None = None, sucursal: str | None = None):
    """80/20 de insumos por costo y por cantidad, sobre las compras reales."""
    return pareto.analisis(desde=desde, hasta=hasta, sucursal=sucursal)


# --- Versión 2: caja, corte del día, cuentas y Quicken -------------------------

def _sucursal_para(request: Request, pedida: str | None) -> str:
    """La sucursal con la que trabaja esta petición. Un usuario de sucursal
    SIEMPRE usa la suya (aunque pida otra): así no puede leer ni escribir
    datos de otra sucursal. El dueño elige, pero solo del catálogo."""
    u = request.state.usuario
    if u.get("rol") != "dueno":
        if not u.get("sucursal"):
            raise HTTPException(status_code=403, detail="Tu usuario no tiene sucursal asignada. Pide al dueño que te la asigne en Sistema → Usuarios.")
        return u["sucursal"]
    pedida = (pedida or "").strip()
    if not pedida:
        raise HTTPException(status_code=400, detail="Elige la sucursal.")
    if not sucursales.existe(pedida, solo_activas=False):
        raise HTTPException(status_code=400, detail=f"La sucursal «{pedida}» no está dada de alta. Agrégala en Sistema → Sucursales.")
    return pedida


def _avisar(fn, *args) -> None:
    """Genera los avisos de un corte; si algo falla, el corte ya quedó guardado."""
    try:
        fn(*args)
    except Exception:
        _logger.exception("No se pudo generar el aviso")


@app.get("/api/v2/notificaciones")
def v2_notificaciones(request: Request):
    u = request.state.usuario
    datos = notificaciones.para(u["usuario"])
    datos["preferencias"] = notificaciones.preferencias(u["usuario"])
    datos["tipos"] = notificaciones.TIPOS
    datos["sucursales"] = v2_sucursales(request)
    return datos


@app.post("/api/v2/notificaciones/preferencias")
def v2_guardar_preferencias(request: Request, payload: dict = Body(...)):
    u = request.state.usuario
    notificaciones.guardar_preferencias(u["usuario"], payload.get("preferencias") or [], v2_sucursales(request))
    return {"preferencias": notificaciones.preferencias(u["usuario"])}


@app.post("/api/v2/notificaciones/leidas")
def v2_notificaciones_leidas(request: Request):
    notificaciones.marcar_leidas(request.state.usuario["usuario"])
    return {"ok": True}


def _valor_error(fn, *args, **kwargs):
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


@app.get("/api/v2/menu")
def v2_menu(vendibles: bool = False, insumos: bool = False):
    return caja.listar_menu(solo_vendibles=vendibles, con_insumos=insumos)


@app.get("/api/v2/categorias-menu")
def v2_categorias_menu():
    return caja.CATEGORIAS


@app.post("/api/v2/menu/completo")
def v2_guardar_platillo_completo(payload: dict = Body(...)):
    """Nombre, categoria, precio y lo que lleva el platillo, en un solo paso."""
    precio = payload.get("precio")
    clave = _valor_error(
        caja.guardar_platillo_con_insumos,
        payload.get("clave"), str(payload.get("nombre", "")).strip(), payload.get("categoria"),
        float(precio) if precio not in (None, "") else None,
        bool(payload.get("activo", True)), payload.get("insumos") or {},
        float(payload["precio_plataforma"]) if payload.get("precio_plataforma") not in (None, "") else None,
        payload["variante_de"] if "variante_de" in payload else caja._SIN_CAMBIO,
    )
    return {"ok": True, "clave": clave}


@app.get("/api/v2/ajustes-plataforma")
def v2_ajustes_plataforma():
    return {"pct_plataforma": caja.pct_plataforma()}


@app.post("/api/v2/ajustes-plataforma")
def v2_guardar_ajustes_plataforma(payload: dict = Body(...)):
    pct = payload.get("pct_plataforma")
    _valor_error(caja.guardar_pct_plataforma, float(pct) if pct not in (None, "") else None)
    return {"pct_plataforma": caja.pct_plataforma()}


@app.post("/api/v2/menu")
def v2_guardar_platillo(payload: dict = Body(...)):
    precio = payload.get("precio")
    _valor_error(
        caja.guardar_platillo,
        str(payload.get("clave", "")), str(payload.get("nombre", "")),
        float(precio) if precio not in (None, "") else None,
        payload.get("categoria"), payload.get("receta"), bool(payload.get("activo", True)),
    )
    return {"ok": True}


@app.delete("/api/v2/menu/{clave}")
def v2_eliminar_platillo(clave: str):
    caja.eliminar_platillo(clave)
    return {"ok": True}


@app.get("/api/v2/formas-pago")
def v2_formas_pago():
    return caja.listar_formas_pago()


@app.post("/api/v2/formas-pago")
def v2_guardar_comision(payload: dict = Body(...)):
    def num(campo):
        v = payload.get(campo)
        return float(v) if v not in (None, "") else None
    dia = payload.get("dia_deposito")
    _valor_error(
        caja.guardar_comision, str(payload.get("forma_pago", "")), num("comision_pct"),
        payload.get("iva_comision"), num("ret_isr_pct"), num("ret_iva_pct"),
        int(dia) if dia not in (None, "") else None,
    )
    return {"ok": True}


@app.get("/api/v2/liquidaciones")
def v2_liquidaciones(semanas: int = 8):
    return caja.liquidaciones(semanas=max(1, min(semanas, 26)))


@app.post("/api/v2/liquidaciones")
def v2_guardar_liquidacion(payload: dict = Body(...)):
    monto = payload.get("monto")
    _valor_error(
        caja.guardar_liquidacion, str(payload.get("forma_pago", "")), str(payload.get("semana", "")),
        float(monto) if monto not in (None, "") else None, payload.get("fecha"), str(payload.get("notas") or ""),
    )
    return caja.liquidaciones()


@app.post("/api/v2/ventas")
def v2_registrar_venta(request: Request, payload: dict = Body(...)):
    recibido = payload.get("recibido")
    # Un usuario de sucursal siempre cobra en la suya.
    sucursal = _sucursal_para(request, payload.get("sucursal"))
    return _valor_error(
        caja.registrar_venta,
        str(payload.get("fecha", "")), str(payload.get("hora", "")), sucursal,
        str(payload.get("forma_pago", "")), payload.get("items") or [],
        float(recibido) if recibido not in (None, "") else None,
        payload.get("id_local"),
        payload.get("cargo_envio") or None,
        bool(payload.get("para_llevar")),
        request.state.usuario.get("rol") == "dueno",
    )


@app.get("/api/v2/ventas")
def v2_listar_ventas(request: Request, fecha: str, sucursal: str | None = None):
    return caja.listar_ventas(fecha, _sucursal_para(request, sucursal))


def _venta_de_mi_sucursal(request: Request, venta_id: int) -> dict:
    venta = caja.obtener_venta(venta_id)
    if venta is None or venta["sucursal"] != _sucursal_para(request, venta["sucursal"]):
        raise HTTPException(status_code=404, detail="Esa venta no existe en tu sucursal.")
    return venta


def _puede_cancelar(request: Request) -> None:
    if request.state.usuario.get("rol") not in usuarios.PUEDEN_CANCELAR:
        raise HTTPException(status_code=403, detail="Solo el gerente o el dueño pueden cancelar ventas. Pide la cancelación.")


def _quien(request: Request) -> str:
    u = request.state.usuario
    return u.get("nombre") or u.get("usuario") or ""


@app.post("/api/v2/ventas/{venta_id}/cancelar")
def v2_cancelar_venta(request: Request, venta_id: int):
    _puede_cancelar(request)
    venta = _venta_de_mi_sucursal(request, venta_id)
    caja.cancelar_venta(venta_id, _quien(request))
    _avisar(notificaciones.quitar, "cancelacion", venta["sucursal"], venta["fecha"], f"Cancelación pedida · folio {venta['folio']} ")
    return {"ok": True}


@app.post("/api/v2/ventas/{venta_id}/solicitar-cancelacion")
def v2_solicitar_cancelacion(request: Request, venta_id: int, payload: dict = Body(...)):
    """La caja pide cancelar una venta; el gerente o el dueño la resuelve."""
    venta = _venta_de_mi_sucursal(request, venta_id)
    _valor_error(caja.solicitar_cancelacion, venta_id, str(payload.get("motivo") or ""), _quien(request))
    _avisar(notificaciones.emitir, "cancelacion", venta["sucursal"], venta["fecha"],
            f"Cancelación pedida · folio {venta['folio']} · {venta['sucursal']}",
            f"{_quien(request)} pide cancelar el folio {venta['folio']} ({venta['total']:,.2f}): {str(payload.get('motivo') or '').strip()[:120]}")
    return {"ok": True}


@app.get("/api/v2/cancelaciones")
def v2_cancelaciones(request: Request, sucursal: str | None = None):
    """Solicitudes pendientes: el gerente ve las de su sucursal; el dueño, las
    de la sucursal elegida o, sin elegir, todas."""
    _puede_cancelar(request)
    u = request.state.usuario
    suc = _sucursal_para(request, sucursal) if (u.get("rol") != "dueno" or sucursal) else None
    return caja.cancelaciones_pendientes(suc)


@app.post("/api/v2/cancelaciones/{cancelacion_id}")
def v2_resolver_cancelacion(request: Request, cancelacion_id: int, payload: dict = Body(...)):
    _puede_cancelar(request)
    c = caja.obtener_cancelacion(cancelacion_id)
    if c is None or c["sucursal"] != _sucursal_para(request, c["sucursal"]):
        raise HTTPException(status_code=404, detail="Esa solicitud no existe en tu sucursal.")
    _valor_error(caja.resolver_cancelacion, cancelacion_id, bool(payload.get("aprobar")), _quien(request))
    venta = caja.obtener_venta(c["venta_id"])
    if venta:
        _avisar(notificaciones.quitar, "cancelacion", venta["sucursal"], venta["fecha"], f"Cancelación pedida · folio {venta['folio']} ")
    return {"ok": True}


@app.get("/api/v2/sucursales")
def v2_sucursales(request: Request):
    """Las sucursales con las que puede trabajar este usuario."""
    u = request.state.usuario
    if u.get("rol") != "dueno":
        return [u["sucursal"]] if u.get("sucursal") else []
    return sucursales.nombres_activos()


@app.get("/api/sucursales")
def listar_sucursales():
    return sucursales.listar(incluir_inactivas=True)


@app.post("/api/sucursales")
def crear_sucursal(payload: dict = Body(...)):
    _valor_error(sucursales.crear, str(payload.get("nombre", "")))
    return sucursales.listar(incluir_inactivas=True)


@app.get("/api/sucursales/{nombre}/datos")
def datos_sucursal(nombre: str):
    return sucursales.datos_por_dia(nombre)


@app.delete("/api/sucursales/{nombre}/datos/{fecha}")
def borrar_datos_sucursal(nombre: str, fecha: str):
    return {"borrados": _valor_error(sucursales.borrar_dia, nombre, fecha)}


@app.post("/api/sucursales/{nombre}")
def editar_sucursal(nombre: str, payload: dict = Body(...)):
    movidos = {}
    if payload.get("nuevo_nombre") not in (None, ""):
        movidos = _valor_error(sucursales.renombrar, nombre, str(payload["nuevo_nombre"]))
        nombre = " ".join(str(payload["nuevo_nombre"]).split())
    if "activa" in payload:
        sucursales.activar(nombre, bool(payload["activa"]))
    return {"sucursales": sucursales.listar(incluir_inactivas=True), "movidos": movidos}


@app.get("/api/v2/corte")
def v2_corte(request: Request, fecha: str, sucursal: str | None = None):
    sucursal = _sucursal_para(request, sucursal)
    return caja.corte_del_dia(fecha, sucursal)


@app.post("/api/v2/corte")
def v2_guardar_conteo(request: Request, payload: dict = Body(...)):
    contado = payload.get("efectivo_contado")
    sucursal = _sucursal_para(request, payload.get("sucursal"))
    if not payload.get("fecha") or contado in (None, ""):
        raise HTTPException(status_code=400, detail="Falta fecha o efectivo contado.")
    caja.guardar_conteo_efectivo(payload["fecha"], sucursal, float(contado), str(payload.get("notas") or ""))
    _avisar(notificaciones.tras_corte_caja, payload["fecha"], sucursal)
    return caja.corte_del_dia(payload["fecha"], sucursal)


@app.post("/api/v2/inventario")
async def v2_inventario(formato_corte: UploadFile = File(...), fecha: str = Form(...), sucursal: str = Form(...)):
    """Consumo teorico con las ventas de la caja propia vs. inventario fisico
    del formato de corte. No se guarda en el historial: durante el piloto el
    reporte oficial sigue siendo el de Wansoft (Versión 1)."""
    ventas = caja.ventas_para_inventario(fecha, sucursal)
    if not ventas:
        raise HTTPException(status_code=400, detail="No hay ventas de la caja ese día en esa sucursal.")
    with tempfile.TemporaryDirectory() as tmp:
        path_corte = Path(tmp) / "formato_corte.xlsx"
        path_corte.write_bytes(await formato_corte.read())
        hoja = _elegir_hoja(str(path_corte), fecha.split("-")[-1], origen_fecha="La fecha del corte")
        try:
            reporte = reconciliacion.generar_reporte(path_formato_corte=str(path_corte), hoja_corte=hoja, ventas=ventas)
        except ValueError as e:
            raise HTTPException(status_code=400, detail=str(e))
    reporte["fecha"] = fecha
    reporte["sucursal"] = sucursal
    return reporte


@app.get("/api/v2/inventario-dia")
def v2_inventario_dia(request: Request, fecha: str, sucursal: str | None = None):
    sucursal = _sucursal_para(request, sucursal)
    conteo = operacion.conteo_del_dia(fecha, sucursal)
    comp = operacion.comparativo_del_dia(fecha, sucursal)
    conteo["comparativo"] = comp["comparativo"] if comp else None
    conteo["pendientes"] = comp["platillos_no_identificados"] if comp else []
    return conteo


@app.post("/api/v2/inventario-dia")
def v2_guardar_inventario_dia(request: Request, payload: dict = Body(...)):
    sucursal = _sucursal_para(request, payload.get("sucursal"))
    fecha = str(payload.get("fecha", ""))
    if not fecha:
        raise HTTPException(status_code=400, detail="Falta la fecha.")
    _valor_error(operacion.guardar_conteo, fecha, sucursal, payload.get("productos") or [])
    _avisar(notificaciones.tras_corte_inventario, fecha, sucursal)
    return v2_inventario_dia(request, fecha, sucursal)


@app.get("/api/v2/resumen-dia")
def v2_resumen_dia(request: Request, fecha: str):
    """El dueño ve todas las sucursales; un usuario de sucursal, solo la suya."""
    u = request.state.usuario
    if u.get("rol") == "dueno":
        return operacion.resumen_del_dia(fecha)
    return operacion.resumen_del_dia(fecha, solo=_sucursal_para(request, None))


@app.get("/api/v2/categorias-gasto")
def v2_categorias_gasto():
    return dinero.listar_categorias()


@app.get("/api/v2/salidas")
def v2_salidas(request: Request, fecha: str, sucursal: str | None = None):
    """Salidas de efectivo de un día (las mismas que descuenta el corte)."""
    sucursal = _sucursal_para(request, sucursal)
    return colchon.listar_salidas_efectivo(sucursal, fecha)


@app.post("/api/v2/salidas")
def v2_registrar_salida(request: Request, payload: dict = Body(...)):
    sucursal = _sucursal_para(request, payload.get("sucursal"))
    fecha = str(payload.get("fecha", ""))
    concepto = str(payload.get("concepto", "")).strip()
    categoria = str(payload.get("categoria", "")).strip()
    monto = payload.get("monto")
    if not fecha or not sucursal or not concepto or not categoria or monto in (None, ""):
        raise HTTPException(status_code=400, detail="Falta concepto, categoría o monto.")
    if float(monto) <= 0:
        raise HTTPException(status_code=400, detail="El monto debe ser mayor a cero.")
    nuevo_id = colchon.agregar_salida_efectivo(fecha, sucursal, concepto, categoria, float(monto))
    return {"ok": True, "id": nuevo_id}


@app.delete("/api/v2/salidas/{id_salida}")
def v2_borrar_salida(request: Request, id_salida: int):
    suc = colchon.sucursal_de_salida(id_salida)
    if suc is None or suc != _sucursal_para(request, suc):
        raise HTTPException(status_code=404, detail="Esa salida no existe en tu sucursal.")
    colchon.eliminar_salida_efectivo(id_salida)
    return {"ok": True}


@app.get("/api/v2/saldos")
def v2_saldos(desde: str, hasta: str, sucursal: str | None = None):
    return caja.saldos_estimados(desde, hasta, sucursal or None)


@app.get("/api/v2/quicken.csv")
def v2_quicken_csv(cuenta: str, desde: str, hasta: str, sucursal: str | None = None):
    import io
    contenido = caja.csv_quicken(cuenta, desde, hasta, sucursal or None)
    nombre = f"quicken_{cuenta.replace(' ', '-')}_{desde}_a_{hasta}.csv"
    return StreamingResponse(
        io.BytesIO(contenido.encode("utf-8-sig")),
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="{nombre}"'},
    )


# --- usuarios y permisos -------------------------------------------------------

@app.get("/api/yo")
def quien_soy(request: Request):
    return {**request.state.usuario, "roles": usuarios.ROLES}


@app.get("/api/usuarios")
def listar_usuarios():
    return usuarios.listar()


@app.post("/api/usuarios")
def crear_usuario(payload: dict = Body(...)):
    _valor_error(usuarios.crear, str(payload.get("usuario", "")), str(payload.get("nombre", "")),
                 str(payload.get("rol", "")), payload.get("sucursal"), str(payload.get("password", "")))
    return {"ok": True}


def _no_a_ti_mismo(request: Request, usuario: str, accion: str):
    if request.state.usuario.get("usuario") == usuario and not request.state.usuario.get("maestro"):
        raise HTTPException(status_code=400, detail=f"No puedes {accion} tu propio usuario.")


@app.post("/api/usuarios/{usuario}")
def actualizar_usuario(request: Request, usuario: str, payload: dict = Body(...)):
    rol = str(payload.get("rol", ""))
    activo = bool(payload.get("activo", True))
    if not activo or rol != "dueno":
        _no_a_ti_mismo(request, usuario, "desactivar o quitarle permisos a")
    _valor_error(usuarios.actualizar, usuario, str(payload.get("nombre", "")), rol, payload.get("sucursal"), activo)
    return {"ok": True}


@app.post("/api/usuarios/{usuario}/password")
def cambiar_password_usuario(usuario: str, payload: dict = Body(...)):
    _valor_error(usuarios.cambiar_password, usuario, str(payload.get("password", "")))
    return {"ok": True}


@app.delete("/api/usuarios/{usuario}")
def eliminar_usuario(request: Request, usuario: str):
    _no_a_ti_mismo(request, usuario, "borrar")
    usuarios.eliminar(usuario)
    return {"ok": True}


@app.get("/api/v2/respaldo.xlsx")
def descargar_respaldo():
    """Toda la base de datos en un Excel (una hoja por tabla), para tenerla
    respaldada fuera del servidor."""
    import io
    from datetime import date
    contenido, _resumen = respaldo.generar_excel()
    return StreamingResponse(
        io.BytesIO(contenido),
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="respaldo_tgrill_{date.today().isoformat()}.xlsx"'},
    )


# --- compras desde Operación (cada sucursal ve y registra solo las suyas;
# corregir o borrar una compra, solo el dueño) ---
def _datos_compra(payload: dict) -> tuple:
    def num(campo):
        v = payload.get(campo)
        try:
            return float(v) if v not in (None, "") else None
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail=f"El campo {campo} debe ser un número.")
    precio = num("precio_total")
    if not payload.get("fecha") or not str(payload.get("ingrediente", "")).strip() or precio is None:
        raise HTTPException(status_code=400, detail="Falta fecha, ingrediente o precio.")
    return (str(payload["fecha"]), str(payload.get("ingrediente", "")), str(payload.get("proveedor", "")),
            num("cantidad"), (str(payload.get("unidad") or "").strip() or None), precio, str(payload.get("notas") or ""))


def _solo_dueno(request: Request) -> None:
    if request.state.usuario.get("rol") != "dueno":
        raise HTTPException(status_code=403, detail="Solo el dueño puede corregir o borrar compras.")


@app.get("/api/v2/analitica")
def v2_analitica(request: Request, periodo: str = "30", alcance: str = "todas", hasta: str | None = None):
    """Analítica histórica: SOLO dueños (cualquier otro perfil recibe 403,
    aunque llegue por la URL). `hasta` es la fecha local del navegador."""
    if request.state.usuario.get("rol") != "dueno":
        raise HTTPException(status_code=403, detail="La analítica es solo para dueños.")
    alcance = (alcance or "todas").strip()
    if alcance != "todas" and not sucursales.existe(alcance, solo_activas=False):
        raise HTTPException(status_code=400, detail=f"No existe la sucursal «{alcance}».")
    try:
        fin = date.fromisoformat(hasta) if hasta else date.today()
    except ValueError:
        raise HTTPException(status_code=400, detail="Fecha inválida.")
    return _valor_error(analitica.consultar, alcance, periodo, fin)


@app.get("/api/v2/compras")
def v2_compras(request: Request, desde: str | None = None, hasta: str | None = None,
               sucursal: str | None = None, ingrediente: str | None = None, proveedor: str | None = None):
    """Compras de un periodo con su desglose. El dueño puede ver todas
    (sin sucursal) o una; un usuario de sucursal, solo las de la suya."""
    u = request.state.usuario
    suc = _sucursal_para(request, sucursal) if (u.get("rol") != "dueno" or sucursal) else None
    lista = compras.listar_compras(ingrediente=ingrediente, proveedor=proveedor, desde=desde, hasta=hasta)
    if suc:
        lista = [c for c in lista if (c["sucursal"] or "") == suc]
    return {"compras": lista, "resumen": compras.resumen(lista), "puede_editar": u.get("rol") == "dueno"}


@app.post("/api/v2/compras")
def v2_registrar_compra(request: Request, payload: dict = Body(...)):
    fecha, ingrediente, proveedor, cantidad, unidad, precio, notas = _datos_compra(payload)
    sucursal = _sucursal_para(request, payload.get("sucursal"))
    nuevo_id = _valor_error(compras.agregar_compra, fecha, ingrediente, proveedor, cantidad, unidad, precio, notas, sucursal)
    return {"ok": True, "id": nuevo_id}


@app.post("/api/v2/compras/{id_compra}")
def v2_corregir_compra(request: Request, id_compra: int, payload: dict = Body(...)):
    _solo_dueno(request)
    actual = compras.obtener_compra(id_compra)
    if actual is None:
        raise HTTPException(status_code=404, detail="Esa compra no existe.")
    fecha, ingrediente, proveedor, cantidad, unidad, precio, notas = _datos_compra(payload)
    sucursal = _sucursal_para(request, payload["sucursal"]) if payload.get("sucursal") else actual["sucursal"]
    _valor_error(compras.actualizar_compra, id_compra, fecha, ingrediente, proveedor, cantidad, unidad, precio, notas, sucursal)
    return {"ok": True}


@app.delete("/api/v2/compras/{id_compra}")
def v2_borrar_compra(request: Request, id_compra: int):
    _solo_dueno(request)
    if compras.obtener_compra(id_compra) is None:
        raise HTTPException(status_code=404, detail="Esa compra no existe.")
    compras.eliminar_compra(id_compra)
    return {"ok": True}


@app.get("/api/compras")
def listar_compras(
    ingrediente: str | None = None, proveedor: str | None = None,
    desde: str | None = None, hasta: str | None = None, sucursal: str | None = None,
):
    return compras.listar_compras(ingrediente=ingrediente, proveedor=proveedor, desde=desde, hasta=hasta, sucursal=sucursal)


@app.post("/api/compras")
def agregar_compra(payload: dict = Body(...)):
    fecha = payload.get("fecha")
    ingrediente = payload.get("ingrediente")
    proveedor = payload.get("proveedor")
    cantidad = payload.get("cantidad")
    unidad = payload.get("unidad")
    precio_total = payload.get("precio_total")
    notas = payload.get("notas", "")
    sucursal = payload.get("sucursal")
    if not fecha or not ingrediente or not proveedor or precio_total is None:
        raise HTTPException(status_code=400, detail="Falta fecha, ingrediente, proveedor o precio.")
    try:
        nuevo_id = compras.agregar_compra(
            fecha, ingrediente, proveedor,
            float(cantidad) if cantidad not in (None, "") else None,
            unidad or None, float(precio_total), notas, sucursal or None,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True, "id": nuevo_id}


@app.delete("/api/compras/{id_compra}")
def eliminar_compra(id_compra: int):
    compras.eliminar_compra(id_compra)
    return {"ok": True}


@app.get("/api/compras/comparar")
def comparar_precio_compra(ingrediente: str, precio_total: float, cantidad: float | None = None, unidad: str | None = None):
    return compras.comparar_precio(ingrediente, cantidad, unidad, precio_total)


@app.get("/api/compras/sugerencias-proveedor")
def sugerencias_proveedor(proveedor: str):
    """"Voy a comprar a X" -- que ingredientes ya se han comprado ahi antes
    y si conviene aprovechar o mejor comprarlos en otro proveedor."""
    return compras.sugerir_por_proveedor(proveedor)


@app.get("/api/compras/asesor/disponible")
def asesor_disponible():
    return {"disponible": asesor_compras.disponible()}


@app.post("/api/compras/asesor")
def preguntar_asesor(payload: dict = Body(...)):
    pregunta = payload.get("pregunta")
    ingrediente = payload.get("ingrediente")
    precio_total = payload.get("precio_total")
    cantidad = payload.get("cantidad")
    unidad = payload.get("unidad")
    if not pregunta or not ingrediente or precio_total is None:
        raise HTTPException(status_code=400, detail="Falta la pregunta, el ingrediente o el precio.")
    respuesta = asesor_compras.preguntar(pregunta, ingrediente, cantidad, unidad, float(precio_total))
    if respuesta is None:
        raise HTTPException(status_code=503, detail="El asesor con IA no está configurado (falta ANTHROPIC_API_KEY).")
    return {"respuesta": respuesta}


_SERVICE_WORKER = """
// Guarda la página y sus archivos en el navegador para que la caja abra
// aunque se caiga el internet. Siempre intenta primero la red (así cada
// deploy se ve de inmediato) y solo usa lo guardado si no hay conexión.
const CACHE = 'tgrill-v1';
self.addEventListener('install', e => {
  self.skipWaiting();
  e.waitUntil(caches.open(CACHE).then(c => c.addAll(['/', '/static/logo.jpg'])).catch(() => {}));
});
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  const url = new URL(e.request.url);
  if (e.request.method !== 'GET' || url.origin !== location.origin) return;
  if (!(e.request.mode === 'navigate' || url.pathname.startsWith('/static/'))) return;
  e.respondWith(
    fetch(e.request).then(r => {
      if (r.ok) { const copia = r.clone(); caches.open(CACHE).then(c => c.put(e.request, copia)); }
      return r;
    }).catch(() => caches.match(e.request).then(r => r || caches.match('/')))
  );
});
"""


@app.get("/sw.js")
def service_worker():
    from fastapi.responses import Response
    return Response(_SERVICE_WORKER, media_type="application/javascript", headers={"Cache-Control": "no-cache"})


@app.get("/login")
def pantalla_login():
    return HTMLResponse(_PANTALLA_LOGIN)


@app.post("/api/login")
def login(request: Request, payload: dict = Body(...)):
    nombre = str(payload.get("usuario", "")).strip()
    password = str(payload.get("password", ""))
    if _APP_USUARIO and _APP_PASSWORD and secrets.compare_digest(nombre, _APP_USUARIO) and secrets.compare_digest(password, _APP_PASSWORD):
        cookie = sesiones.crear(_APP_USUARIO, sesiones.huella_maestra())
    else:
        entrada = usuarios.entrar(nombre, password)
        if not entrada:
            pista = (" Escribe tu usuario (por ejemplo «caja»), no un correo." if "@" in nombre
                     else " Revisa mayúsculas y minúsculas en la contraseña.")
            raise HTTPException(status_code=401, detail="Usuario o contraseña incorrectos." + pista)
        datos, huella = entrada
        cookie = sesiones.crear(datos["usuario"], huella)
    respuesta = JSONResponse({"ok": True})
    seguro = request.headers.get("x-forwarded-proto", request.url.scheme) == "https"
    respuesta.set_cookie(sesiones.COOKIE, cookie, max_age=sesiones.DURACION_SEGUNDOS, httponly=True, samesite="lax", secure=seguro)
    return respuesta


@app.post("/api/logout")
def logout():
    respuesta = JSONResponse({"ok": True})
    respuesta.delete_cookie(sesiones.COOKIE)
    return respuesta


_PANTALLA_LOGIN = """<!DOCTYPE html>
<html lang="es"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="theme-color" content="#141411"><title>Entrar · T-Grill</title>
<link rel="icon" href="/static/logo.jpg">
<style>
  * { box-sizing: border-box; }
  body { margin: 0; min-height: 100vh; display: grid; place-items: center; background: #F5F3EF; color: #141411;
         font-family: Inter, system-ui, -apple-system, "Segoe UI", sans-serif; padding: 20px; }
  form { width: 100%; max-width: 360px; background: #fff; border: 1px solid #e5e2dc; border-radius: 16px; padding: 28px 24px; box-shadow: 0 8px 30px rgba(20,20,17,.06); }
  .marca { display: flex; align-items: center; gap: 12px; margin-bottom: 22px; }
  .marca img { width: 44px; height: 44px; border-radius: 50%; }
  .marca b { display: block; font-size: 18px; } .marca span { font-size: 13px; color: #6b6b63; }
  label { display: block; font-size: 13px; font-weight: 600; margin: 14px 0 6px; }
  input { width: 100%; font: inherit; font-size: 16px; padding: 12px; border: 1px solid #d8d4cc; border-radius: 10px; background: #fff; }
  input:focus { outline: 2px solid #C8421A; outline-offset: 1px; border-color: #C8421A; }
  button { width: 100%; margin-top: 22px; padding: 13px; font: inherit; font-weight: 600; font-size: 16px; color: #fff; background: #C8421A; border: none; border-radius: 10px; cursor: pointer; }
  button:disabled { opacity: .6; }
  label.ver { display: flex; align-items: center; gap: 8px; font-weight: 500; margin-top: 10px; }
  label.ver input { width: auto; }
  .error { color: #B42318; font-size: 14px; min-height: 20px; margin: 12px 0 0; }
  .nota { font-size: 12px; color: #6b6b63; margin: 14px 0 0; text-align: center; }
</style></head><body>
<form id="f">
  <div class="marca"><img src="/static/logo.jpg" alt="" onerror="this.style.display='none'"><div><b>T-Grill</b><span>Toolkit · uso interno</span></div></div>
  <label for="u">Usuario</label><input id="u" name="username" autocomplete="username" autocapitalize="none" required autofocus>
  <label for="p">Contraseña</label><input id="p" name="password" type="password" autocomplete="current-password" autocapitalize="none" autocorrect="off" spellcheck="false" required>
  <label class="ver"><input type="checkbox" id="ver"> Mostrar contraseña</label>
  <p class="error" id="e" role="alert"></p>
  <button id="b">Entrar</button>
  <p class="nota">La sesión se queda abierta 60 días en este dispositivo.</p>
</form>
<script>
document.getElementById('ver').addEventListener('change', ev => { document.getElementById('p').type = ev.target.checked ? 'text' : 'password'; });
document.getElementById('f').addEventListener('submit', async ev => {
  ev.preventDefault();
  const b = document.getElementById('b'), e = document.getElementById('e');
  b.disabled = true; e.textContent = '';
  try {
    const r = await fetch('/api/login', { method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ usuario: document.getElementById('u').value, password: document.getElementById('p').value }) });
    if (r.ok) { location.replace('/'); return; }
    e.textContent = (await r.json().catch(() => ({}))).detail || 'No se pudo entrar.';
  } catch { e.textContent = 'Sin conexión. Intenta de nuevo.'; }
  b.disabled = false;
});
</script></body></html>"""


@app.get("/")
def index():
    return FileResponse(STATIC_DIR / "index.html")


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
