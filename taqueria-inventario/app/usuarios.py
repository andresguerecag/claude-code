"""
Usuarios, perfiles y permisos.

Cuatro perfiles (todos menos el dueño atados a una sucursal):
  - dueno     -> acceso total (Operacion, Administracion y Sistema)
  - gerente   -> todo Operacion (resumen del dia, caja, corte, inventario,
                 compras) y ademas cancela ventas y aprueba o rechaza las
                 solicitudes de cancelacion de su sucursal
  - sucursal  -> "Encargado": caja, corte del dia (efectivo de caja y
                 Efectivo DiDi, con salidas) e inventario del dia
  - cajero    -> solo la caja: cobrar, ver las ventas de hoy y pedir
                 cancelaciones
Encargado y cajero no cancelan ventas: solo piden la cancelacion.

La clave interna "sucursal" se queda para el encargado para no migrar
usuarios. Perfiles anteriores: administracion -> dueno; encargada -> sucursal.

El usuario/contraseña de las variables de entorno APP_USUARIO/APP_PASSWORD
sigue funcionando siempre como acceso maestro con perfil de dueño, para que
nunca nadie se quede fuera aunque se borren o desactiven todos los usuarios.

Las contraseñas se guardan con PBKDF2 (sal por usuario), nunca en texto.
"""
from __future__ import annotations

import hashlib
import secrets
import sqlite3
import time
from pathlib import Path

from . import db

DB_PATH = Path(__file__).parent / "historial.db"
ROLES = {
    "dueno": "Dueño",
    "gerente": "Gerente",
    "sucursal": "Encargado",
    "cajero": "Cajero",
}
ROLES_ANTERIORES = {"administracion": "dueno", "encargada": "sucursal"}
ITERACIONES = 200_000

_DDL = """CREATE TABLE IF NOT EXISTS usuarios (
    usuario TEXT PRIMARY KEY,
    nombre TEXT NOT NULL,
    rol TEXT NOT NULL,
    sucursal TEXT,
    hash TEXT NOT NULL,
    sal TEXT NOT NULL,
    activo INTEGER NOT NULL DEFAULT 1
)"""

# Cada peticion del navegador trae usuario y contraseña (HTTP Basic). Para no
# recalcular PBKDF2 (lento a proposito) en cada una, se recuerda por unos
# minutos que esa combinacion ya fue verificada. Cualquier cambio a usuarios
# vacia esta memoria.
_cache: dict[tuple[str, str], tuple[float, dict]] = {}
_CACHE_SEGUNDOS = 300


def _conectar():
    if db.usando_postgres():
        con = db.conectar()
        clave = ("pg", db.DATABASE_URL, "usuarios")
    else:
        con = sqlite3.connect(DB_PATH)
        clave = ("sqlite", str(DB_PATH), "usuarios")
    db.una_vez(clave, lambda: _preparar_esquema(con))
    return con


def _preparar_esquema(con) -> None:
    """Una sola vez por arranque: la tabla y la conversion de perfiles
    anteriores."""
    cur = con.cursor()
    cur.execute(_DDL)
    for viejo, nuevo in ROLES_ANTERIORES.items():
        cur.execute(_sql(con, "UPDATE usuarios SET rol = ? WHERE rol = ?"), (nuevo, viejo))
    con.commit()


def _sql(con, consulta: str) -> str:
    return consulta if isinstance(con, sqlite3.Connection) else consulta.replace("?", "%s")


def _consultar(consulta: str, params: tuple = ()) -> list[tuple]:
    con = _conectar()
    cur = con.cursor()
    cur.execute(_sql(con, consulta), params)
    filas = cur.fetchall()
    con.close()
    return filas


def _ejecutar(consulta: str, params: tuple = ()) -> None:
    con = _conectar()
    cur = con.cursor()
    cur.execute(_sql(con, consulta), params)
    con.commit()
    con.close()
    _cache.clear()
    _cache_sesion.clear()


def _hash(password: str, sal: str) -> str:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(sal), ITERACIONES).hex()


def _validar(usuario: str, nombre: str, rol: str) -> None:
    if not usuario or not usuario.replace(".", "").replace("_", "").replace("-", "").isalnum():
        raise ValueError("El usuario solo puede tener letras, números, punto, guion o guion bajo.")
    if not nombre.strip():
        raise ValueError("Falta el nombre.")
    if rol not in ROLES:
        raise ValueError("Perfil desconocido.")


def hay_usuarios() -> bool:
    return bool(_consultar("SELECT COUNT(*) FROM usuarios")[0][0])


def listar() -> list[dict]:
    filas = _consultar("SELECT usuario, nombre, rol, sucursal, activo FROM usuarios ORDER BY rol, nombre")
    filas = [(u, n, ROLES_ANTERIORES.get(r, r), s, a) for u, n, r, s, a in filas]
    return [{"usuario": u, "nombre": n, "rol": r, "rol_nombre": ROLES.get(r, r), "sucursal": s or "", "activo": bool(a)}
            for u, n, r, s, a in filas]


def _sucursal_valida(rol: str, sucursal: str | None) -> str | None:
    """Gerente, encargado y cajero: obligatoria y del catálogo. Dueño: ninguna (ve todas)."""
    if rol == "dueno":
        return None
    from . import sucursales
    sucursal = (sucursal or "").strip()
    if not sucursal:
        raise ValueError("Elige la sucursal de este usuario.")
    if not sucursales.existe(sucursal):
        raise ValueError(f"La sucursal «{sucursal}» no está dada de alta o está desactivada.")
    return sucursal


def crear(usuario: str, nombre: str, rol: str, sucursal: str | None, password: str) -> None:
    usuario = usuario.strip().lower()
    _validar(usuario, nombre, rol)
    sucursal = _sucursal_valida(rol, sucursal)
    if len(password) < 6:
        raise ValueError("La contraseña debe tener al menos 6 caracteres.")
    if _consultar("SELECT 1 FROM usuarios WHERE usuario = ?", (usuario,)):
        raise ValueError(f"Ya existe el usuario {usuario}.")
    sal = secrets.token_hex(16)
    _ejecutar("INSERT INTO usuarios (usuario, nombre, rol, sucursal, hash, sal, activo) VALUES (?, ?, ?, ?, ?, ?, 1)",
              (usuario, nombre.strip(), rol, sucursal, _hash(password, sal), sal))


def actualizar(usuario: str, nombre: str, rol: str, sucursal: str | None, activo: bool) -> None:
    _validar(usuario, nombre, rol)
    sucursal = _sucursal_valida(rol, sucursal)
    _ejecutar("UPDATE usuarios SET nombre = ?, rol = ?, sucursal = ?, activo = ? WHERE usuario = ?",
              (nombre.strip(), rol, sucursal, 1 if activo else 0, usuario))


def cambiar_password(usuario: str, password: str) -> None:
    if len(password) < 6:
        raise ValueError("La contraseña debe tener al menos 6 caracteres.")
    sal = secrets.token_hex(16)
    _ejecutar("UPDATE usuarios SET hash = ?, sal = ? WHERE usuario = ?", (_hash(password, sal), sal, usuario))


def eliminar(usuario: str) -> None:
    _ejecutar("DELETE FROM usuarios WHERE usuario = ?", (usuario,))


def verificar(usuario: str, password: str) -> dict | None:
    """El usuario si la contraseña es correcta y esta activo; si no, None."""
    usuario = (usuario or "").strip().lower()
    clave_cache = (usuario, hashlib.sha256(password.encode("utf-8")).hexdigest())
    guardado = _cache.get(clave_cache)
    if guardado and time.time() - guardado[0] < _CACHE_SEGUNDOS:
        return guardado[1]
    filas = _consultar("SELECT usuario, nombre, rol, sucursal, hash, sal, activo FROM usuarios WHERE usuario = ?", (usuario,))
    if not filas:
        return None
    u, nombre, rol, sucursal, h, sal, activo = filas[0]
    if not activo or not secrets.compare_digest(_hash(password, sal), h):
        return None
    datos = {"usuario": u, "nombre": nombre, "rol": ROLES_ANTERIORES.get(rol, rol), "sucursal": sucursal or "", "maestro": False}
    _cache[clave_cache] = (time.time(), datos)
    return datos


def huella(hash_guardado: str) -> str:
    """Pedazo del hash de la contraseña: cambia si se cambia la contraseña."""
    return hashlib.sha256((hash_guardado or "").encode()).hexdigest()[:12]


def entrar(usuario: str, password: str) -> tuple[dict, str] | None:
    """Datos del usuario y la huella para su sesión, si la contraseña es buena."""
    datos = verificar(usuario, password)
    if not datos:
        return None
    filas = _consultar("SELECT hash FROM usuarios WHERE usuario = ?", (datos["usuario"],))
    return datos, huella(filas[0][0]) if filas else ""


_cache_sesion: dict[tuple[str, str], tuple[float, dict | None]] = {}


def por_sesion(usuario: str, huella_cookie: str) -> dict | None:
    """El usuario de una cookie, si sigue activo y no cambió su contraseña."""
    clave = (usuario, huella_cookie)
    guardado = _cache_sesion.get(clave)
    if guardado and time.time() - guardado[0] < _CACHE_SEGUNDOS:
        return guardado[1]
    filas = _consultar("SELECT usuario, nombre, rol, sucursal, hash, activo FROM usuarios WHERE usuario = ?", (usuario,))
    datos = None
    if filas:
        u, nombre, rol, sucursal, h, activo = filas[0]
        if activo and secrets.compare_digest(huella(h), huella_cookie):
            datos = {"usuario": u, "nombre": nombre, "rol": ROLES_ANTERIORES.get(rol, rol), "sucursal": sucursal or "", "maestro": False}
    _cache_sesion[clave] = (time.time(), datos)
    return datos


# --- permisos ------------------------------------------------------------------

def _es(path: str, *prefijos: str) -> bool:
    return any(path == p or path.startswith(p + "/") or path.startswith(p + "?") for p in prefijos)


# Lo que puede tocar cada perfil (lectura, escritura). Cada uno incluye al
# anterior. Todo lo demas (menu, cuentas, liquidaciones, 80/20, analitica,
# respaldo, usuarios y lo anterior) es solo del dueno.
_CAJERO = (("/api/v2/notificaciones", "/api/v2/menu", "/api/v2/formas-pago", "/api/v2/sucursales", "/api/v2/ventas"),
           ("/api/v2/notificaciones", "/api/v2/ventas"))
_ENCARGADO = (_CAJERO[0] + ("/api/v2/corte", "/api/v2/inventario-dia", "/api/v2/salidas", "/api/v2/categorias-gasto"),
              _CAJERO[1] + ("/api/v2/corte", "/api/v2/inventario-dia", "/api/v2/salidas"))
_GERENTE_OP = (_ENCARGADO[0] + ("/api/v2/resumen-dia", "/api/v2/compras", "/api/v2/cancelaciones"),
               _ENCARGADO[1] + ("/api/v2/compras", "/api/v2/cancelaciones"))
_PERMISOS = {"cajero": _CAJERO, "sucursal": _ENCARGADO, "gerente": _GERENTE_OP}
# Perfiles que pueden cancelar ventas (los demas solo piden la cancelacion).
PUEDEN_CANCELAR = {"dueno", "gerente"}


def permitido(rol: str, metodo: str, path: str) -> bool:
    rol = ROLES_ANTERIORES.get(rol, rol)
    if rol == "dueno":
        return True
    # lo que cualquiera con sesion necesita para cargar la pagina
    if path in ("/", "/favicon.ico", "/sw.js") or _es(path, "/static", "/api/yo"):
        return True
    if rol not in _PERMISOS:
        return False
    lectura, escritura = _PERMISOS[rol]
    return _es(path, *(lectura if metodo == "GET" else escritura))
