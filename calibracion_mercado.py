"""Sesgo del mercado: lo que las cuotas dicen que pasara frente a lo que pasa.

Para cada apuesta posible (resultado 1X2, ambos marcan, lineas de goles y de
corners) se toma la probabilidad de las casas -- media de las que tienen cuota,
sin margen, en la ultima captura anterior al partido -- y se compara con lo que
ocurrio. Como el margen de error depende de cuantos partidos hay (las apuestas
de un mismo partido no son independientes), se calcula agrupando por partido.

La pista que se seguia: en el tramo del 70-80% las cuotas parecian quedarse
cortas (+7.3 puntos con 249 casos, solo 8 tipos de apuesta). Con todas las lineas
y los dos lados (17.346 casos en 866 partidos) desaparece: +0.7 pp (±2.6) quitando
el margen por potencia. Con el reparto proporcional sale mas alto (+1.8 y +4.1 en
80%+) porque ese metodo infravalora a los favoritos: por eso se fija la potencia.
Lo que se mide aqui no depende de la frescura de las cuotas.

CRITERIO FIJADO EL 2026-12-13, ANTES DE TENER MAS DATOS (no cambiarlo despues de
ver resultados): el tramo se considera candidato solo con al menos 1.000 casos Y
una diferencia mayor que su margen de error. Aun asi, un candidato no es una
apuesta: habria que comprobar que el precio que paga una casa de verdad supera
la probabilidad real, y eso necesita cuotas actuales.
"""
import json
import math
import os
import statistics as st
from datetime import timedelta

import psycopg2

import metodo_mercado as mm

TRAMO_CLAVE = (0.70, 0.80)
MIN_CASOS = 1000
MIN_CASAS = 4

MERCADOS = [("Match Winner", ("Home", "Draw", "Away")), ("Both Teams Score", ("Yes", "No"))]
MERCADOS += [("Goals Over/Under", (f"Over {l}", f"Under {l}")) for l in (1.5, 2.5, 3.5)]
MERCADOS += [(m, ("Over 1.5", "Under 1.5")) for m in ("Total - Home", "Total - Away")]
MERCADOS += [("Corners Over Under", (f"Over {l}", f"Under {l}")) for l in (7.5, 8.5, 9.5, 10.5, 11.5)]

TRAMOS = [(0, 0.3), (0.3, 0.4), (0.4, 0.5), (0.5, 0.6), (0.6, 0.7), (0.7, 0.8), (0.8, 1.0001)]


def _devig_proporcional(odds, mercado, sels):
    try:
        inv = [1 / odds[mercado][s] for s in sels]
    except (KeyError, ZeroDivisionError):
        return None
    return {s: i / sum(inv) for s, i in zip(sels, inv)}


def observaciones(conn, metodo=mm.sin_margen) -> list[tuple]:
    """[(partido, probabilidad del mercado, ocurrio 0/1)] de todos los partidos jugados."""
    obs = []
    with conn.cursor() as cur:
        cur.execute("""
            SELECT p.api_fixture_id::text, p.fecha, p.goles_local, p.goles_visitante, p.corners_local, p.corners_visitante,
                   (SELECT max(c.capturada_en) FROM cuotas c WHERE c.fixture_id::text = p.api_fixture_id::text AND c.capturada_en < p.fecha)
            FROM partidos p WHERE p.goles_local IS NOT NULL
        """)
        partidos = [f for f in cur.fetchall() if f[6] is not None]
        for fid, fecha, gl, gv, cl, cv, ultima in partidos:
            cur.execute(
                "SELECT bookmaker_nombre, markets FROM cuotas WHERE fixture_id::text = %s AND capturada_en <= %s AND capturada_en > %s",
                (fid, ultima, ultima - timedelta(minutes=30)))
            casas = mm.agrupar_por_casa(cur.fetchall())
            for mercado, sels in MERCADOS:
                ps = [q for c in casas.values() if (q := metodo(c, mercado, sels))]
                if len(ps) < MIN_CASAS:
                    continue
                for s in sels:
                    ok = mm.acierto(mercado, s, gl, gv, cl, cv)
                    if ok is not None:
                        obs.append((fid, st.mean(q[s] for q in ps), 1.0 if ok else 0.0))
    return obs


def tabla(obs: list[tuple]) -> list[dict]:
    filas = []
    for lo, hi in TRAMOS:
        sub = [o for o in obs if lo <= o[1] < hi]
        if len(sub) < 20:
            continue
        n = len(sub)
        dice = st.mean(o[1] for o in sub)
        real = st.mean(o[2] for o in sub)
        por_partido: dict[str, float] = {}
        for o in sub:
            por_partido[o[0]] = por_partido.get(o[0], 0.0) + (o[2] - dice)
        margen = 1.96 * math.sqrt(sum(v * v for v in por_partido.values())) / n
        filas.append({"lo": lo, "hi": min(hi, 1.0), "casos": n, "partidos": len(por_partido),
                      "dice": 100 * dice, "real": 100 * real, "dif": 100 * (real - dice), "margen": 100 * margen})
    return filas


def estado_criterio(filas: list[dict]) -> str:
    f = next((x for x in filas if (x["lo"], x["hi"]) == (TRAMO_CLAVE[0], round(TRAMO_CLAVE[1], 2))), None)
    if not f:
        return "Tramo 70-80%: sin casos todavia."
    base = f"Tramo 70-80%: {f['casos']} casos (minimo {MIN_CASOS}), diferencia {f['dif']:+.1f} pp (±{f['margen']:.1f})."
    if f["casos"] < MIN_CASOS:
        return base + " Faltan casos: sin conclusion."
    if f["dif"] - f["margen"] > 0:
        return base + " CANDIDATO: supera su margen. Falta comprobar con cuotas reales de una casa."
    return base + " No supera su margen: sin ventaja demostrada."


def mensaje(obs: list[tuple]) -> str:
    filas = tabla(obs)
    partidos = len({o[0] for o in obs})
    lineas = ["📈 *Sesgo del mercado*", f"_{len(obs)} apuestas posibles en {partidos} partidos_", "```",
              "mercado  casos  ocurrio  dif(±)"]
    for f in filas:
        lineas.append(f"{f['lo']*100:2.0f}-{f['hi']*100:3.0f}%  {f['casos']:5d}  {f['real']:5.1f}%  {f['dif']:+5.1f}({f['margen']:.1f})")
    lineas += ["```", estado_criterio(filas), "_Criterio fijado el 13/12/2026: mas de 1.000 casos y diferencia mayor que su margen._"]
    return "\n".join(lineas)


if __name__ == "__main__":
    c = psycopg2.connect(os.environ["DATABASE_URL"])
    c.set_session(readonly=True)
    metodo = _devig_proporcional if "--proporcional" in os.sys.argv else mm.sin_margen
    print(mensaje(observaciones(c, metodo)))
