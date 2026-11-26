"""Temporada activa de una liga segun API-Football (/leagues?id=X&current=true).

No se puede deducir del año del calendario: las ligas europeas usan el año en
que EMPIEZA la temporada (2026/27 es 2026), asi que a partir de enero el año
actual deja de coincidir.
"""
from datetime import date


def extraer_temporada_actual(data: dict) -> tuple[int, date | None] | None:
    """(año, fecha de inicio) de la temporada marcada como actual, o None."""
    for liga in data.get("response", []):
        for t in liga.get("seasons", []):
            if t.get("current"):
                inicio = t.get("start")
                return t["year"], date.fromisoformat(inicio) if inicio else None
    return None
