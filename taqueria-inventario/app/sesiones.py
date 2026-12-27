"""
Sesiones con cookie, para no pedir usuario y contraseña a cada rato.

Antes la app usaba la ventanita de usuario/contraseña del navegador (HTTP
Basic). Los navegadores la olvidan seguido (sobre todo en celular, al cerrar
la pestaña o pasar la app a segundo plano), y por eso "se salía". Ahora se
entra una vez con una pantalla propia y queda una cookie firmada que dura
60 días en ese dispositivo.

La cookie lleva el usuario, cuándo vence y una huella de su contraseña: si
se cambia la contraseña o se desactiva al usuario, las sesiones de ese
usuario dejan de servir. Se firma con SESSION_SECRET (si existe en Render) o
con una llave derivada de la contraseña maestra y la base de datos, que no
cambia al reiniciar el servidor.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import os
import secrets
import time

COOKIE = "tg_sesion"
DURACION_SEGUNDOS = 60 * 24 * 3600


def _llave() -> bytes:
    propia = os.environ.get("SESSION_SECRET")
    if propia:
        return propia.encode()
    base = (os.environ.get("APP_PASSWORD", "") + "|" + os.environ.get("DATABASE_URL", ""))
    if base == "|":
        global _aleatoria
        try:
            return _aleatoria
        except NameError:
            _aleatoria = secrets.token_bytes(32)
            return _aleatoria
    return hashlib.sha256(("tgrill-sesion|" + base).encode()).digest()


def _firma(texto: str) -> str:
    return hmac.new(_llave(), texto.encode(), hashlib.sha256).hexdigest()[:40]


def crear(usuario: str, huella: str) -> str:
    vence = int(time.time()) + DURACION_SEGUNDOS
    cuerpo = base64.urlsafe_b64encode(f"{usuario}|{vence}|{huella}".encode()).decode().rstrip("=")
    return f"{cuerpo}.{_firma(cuerpo)}"


def leer(valor: str | None) -> tuple[str, str] | None:
    """(usuario, huella) si la cookie es válida y no ha vencido."""
    if not valor or "." not in valor:
        return None
    cuerpo, firma = valor.rsplit(".", 1)
    if not hmac.compare_digest(firma, _firma(cuerpo)):
        return None
    try:
        usuario, vence, huella = base64.urlsafe_b64decode(cuerpo + "=" * (-len(cuerpo) % 4)).decode().split("|", 2)
        if int(vence) < time.time():
            return None
    except (ValueError, UnicodeDecodeError):
        return None
    return usuario, huella


def huella_maestra() -> str:
    return "m" + hashlib.sha256(os.environ.get("APP_PASSWORD", "").encode()).hexdigest()[:12]
