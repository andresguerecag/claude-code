"""Llena una base SQLite LOCAL con ~120 días de ventas de ejemplo para ver
el dashboard de analítica con datos mientras no haya historial real.

Nunca toca producción: se niega a correr si DATABASE_URL está configurada.
Los datos de ejemplo viven solo en el archivo SQLite que indiques (por
defecto uno aparte, no el historial.db de la app).

    python3 scripts/datos_demo_analitica.py /tmp/demo.db            # solo llenar
    python3 scripts/datos_demo_analitica.py /tmp/demo.db --servir   # y abrir la app
                                       # en http://127.0.0.1:8770 (usuario demo / demo)
"""
import os
import random
import sys
from datetime import date, timedelta
from pathlib import Path

if os.environ.get("DATABASE_URL"):
    sys.exit("DATABASE_URL está configurada: este script solo llena una base SQLite local de prueba.")

args = [a for a in sys.argv[1:] if not a.startswith("--")]
destino = Path(args[0] if args else "demo_analitica.db").resolve()
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app  # noqa: E402
from app import (caja, colchon, compras, historial, historial_dinero, notificaciones,  # noqa: E402
                 operacion, sucursales, usuarios)

# Todos los módulos apuntan al archivo de prueba (igual que las pruebas).
for modulo in (caja, colchon, compras, historial, historial_dinero, notificaciones, operacion, sucursales, usuarios):
    modulo.DB_PATH = destino
ya_tiene = destino.exists() and caja.listar_ventas((date.today()).isoformat())

random.seed(7)
for s in ("García", "Santa Catarina"):
    if not sucursales.existe(s, solo_activas=False):
        sucursales.crear(s)
menu = [m for m in caja.listar_menu(solo_vendibles=True) if m["categoria"] not in ("Extras",)]
populares = sorted(menu, key=lambda m: m["clave"])[:12]
formas = ["Efectivo"] * 6 + ["Tarjeta"] * 3 + ["Uber", "DiDi", "Rappi", "Efectivo DiDi"]
hoy = date.today()
n = 0
for d in ([] if ya_tiene else range(120, -1, -1)):
    fecha = hoy - timedelta(days=d)
    for suc, factor in (("García", 1.0), ("Santa Catarina", 0.7)):
        tickets = int(random.gauss(30 if fecha.weekday() < 4 else 45, 6) * factor)
        for _ in range(max(tickets, 0)):
            hora = f"{random.choice([13, 14, 14, 15, 18, 19, 20, 20, 21, 21, 22]):02d}:{random.randint(0, 59):02d}"
            items = [{"clave": random.choice(populares if random.random() < .8 else menu)["clave"], "cantidad": random.choice([1, 1, 2])}
                     for _ in range(random.choice([1, 1, 2, 3]))]
            caja.registrar_venta(fecha.isoformat(), hora, suc, random.choice(formas), items, para_llevar=random.random() < .25)
            n += 1
print(f"{n} ventas de ejemplo en {destino}")

if "--servir" in sys.argv:
    import uvicorn
    os.environ.setdefault("APP_USUARIO", "demo")
    os.environ.setdefault("APP_PASSWORD", "demo")
    from app import main
    main._APP_USUARIO, main._APP_PASSWORD = os.environ["APP_USUARIO"], os.environ["APP_PASSWORD"]
    uvicorn.run(main.app, host="127.0.0.1", port=8770)
