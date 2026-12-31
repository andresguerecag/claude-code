"""Resume una sola vez todo el historial de ventas en las tablas de
analítica (tgrill_ventas_diarias y tgrill_platillos_diarios).

No es obligatorio: el dashboard hace lo mismo solo la primera vez que se
abre. Sirve para dejarlo listo de antemano o para revisar cuántos días hay.

    DATABASE_URL=... python3 scripts/backfill_analitica.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import analitica, db  # noqa: E402

print("Base:", "Postgres (DATABASE_URL)" if db.usando_postgres() else "SQLite local")
print(analitica.sincronizar())
