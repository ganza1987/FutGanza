"""Metodo "mercado", EN PRUEBA y sin dinero (desde noviembre de 2026).

Sin modelo propio: avisa cuando una casa del usuario paga mas que el precio
justo, que se saca de las cuotas de Pinnacle quitando el margen. Usa solo la
captura recien hecha, para no avisar de cuotas viejas.

Lo que hay que averiguar es si esas cuotas existen de verdad al ir a apostar:
el usuario contesta al bot con /vista <numero> <cuota que ve | no>.

Los parametros se fijaron antes de empezar la prueba; cambiarlos a mitad
invalida la comparacion.
"""
import json
import os
from datetime import timedelta
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extras

# De las casas del usuario, las unicas con cuotas en API-Football
CASAS = ("Bet365", "William Hill")
REFERENCIA = "Pinnacle"
VENTAJA_MINIMA = 0.02
MAX_ANTIGUEDAD_HORAS = 2

# mercado de la API -> (parejas o trios de resultados que se excluyen)
MERCADOS = {
    "Match Winner": [("Home", "Draw", "Away")],
    "Both Teams Score": [("Yes", "No")],
    "Goals Over/Under": [(f"Over {l}", f"Under {l}") for l in (1.5, 2.5, 3.5)],
    "Total - Home": [("Over 1.5", "Under 1.5")],
    "Total - Away": [("Over 1.5", "Under 1.5")],
    "Corners Over Under": [(f"Over {l}", f"Under {l}") for l in (7.5, 8.5, 9.5, 10.5, 11.5)],
}


def get_conn():
    return psycopg2.connect(os.environ["DATABASE_URL"])


def crear_tabla(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS alertas_mercado (
                id SERIAL PRIMARY KEY,
                fixture_id INT NOT NULL,
                partido TEXT NOT NULL,
                inicio TIMESTAMP NOT NULL,
                mercado TEXT NOT NULL,
                seleccion TEXT NOT NULL,
                casa TEXT NOT NULL,
                cuota NUMERIC NOT NULL,
                prob_justa NUMERIC NOT NULL,
                detectada TIMESTAMP NOT NULL DEFAULT LOCALTIMESTAMP,
                cuota_vista NUMERIC,           -- 0 = ya no estaba
                resultado TEXT NOT NULL DEFAULT 'pending',
                valor_cierre NUMERIC,          -- cuota * prob. justa de la ultima captura - 1
                UNIQUE (fixture_id, mercado, seleccion)
            )
        """)
    conn.commit()


def sin_margen(odds: dict, mercado: str, sels: tuple) -> dict | None:
    """Probabilidades justas por el metodo de potencia (con cuotas altas es
    menos optimista que repartir el margen a partes iguales)."""
    try:
        inv = [1 / odds[mercado][s] for s in sels]
    except (KeyError, ZeroDivisionError):
        return None
    lo, hi = 0.5, 3.0
    for _ in range(50):
        k = (lo + hi) / 2
        if sum(i ** k for i in inv) > 1:
            lo = k
        else:
            hi = k
    return {s: i ** k for s, i in zip(sels, inv)}


def agrupar_por_casa(filas) -> dict:
    """filas de (casa, markets) de UNA captura -> {casa: {mercado: {valor: cuota}}}"""
    casas = {}
    for casa, markets in filas:
        lista = markets if isinstance(markets, list) else json.loads(markets)
        casas[casa] = {
            b.get("name"): {str(v.get("value")): float(v["odd"]) for v in b.get("values", []) if v.get("odd")}
            for b in lista
        }
    return casas


def buscar_oportunidades(casas: dict) -> list[dict]:
    referencia = casas.get(REFERENCIA, {})
    encontradas = []
    for mercado, grupos in MERCADOS.items():
        for sels in grupos:
            justas = sin_margen(referencia, mercado, sels)
            if not justas:
                continue
            for sel in sels:
                precios = [(casas[c][mercado][sel], c) for c in CASAS if sel in casas.get(c, {}).get(mercado, {})]
                if not precios:
                    continue
                cuota, casa = max(precios)
                if cuota * justas[sel] - 1 > VENTAJA_MINIMA:
                    encontradas.append({"mercado": mercado, "seleccion": sel, "casa": casa,
                                        "cuota": cuota, "prob_justa": justas[sel]})
    return encontradas


def cuota_minima(prob_justa: float) -> float:
    return (1 + VENTAJA_MINIMA) / prob_justa


def etiqueta(mercado: str, seleccion: str, local: str, visitante: str) -> str:
    if mercado == "Match Winner":
        return {"Home": f"Gana {local}", "Draw": "Empate", "Away": f"Gana {visitante}"}[seleccion]
    if mercado == "Both Teams Score":
        return "Ambos marcan: " + ("Si" if seleccion == "Yes" else "No")
    lado, linea = seleccion.split()
    lado = "Mas" if lado == "Over" else "Menos"
    que = {"Goals Over/Under": "goles", "Corners Over Under": "corners",
           "Total - Home": f"goles de {local}", "Total - Away": f"goles de {visitante}"}[mercado]
    return f"{lado} de {linea} {que}"


def acierto(mercado, seleccion, gl, gv, cl, cv) -> bool | None:
    if mercado == "Match Winner":
        return {"Home": gl > gv, "Draw": gl == gv, "Away": gl < gv}[seleccion]
    if mercado == "Both Teams Score":
        return (gl > 0 and gv > 0) == (seleccion == "Yes")
    if mercado == "Corners Over Under":
        if cl is None or cv is None or cl + cv == 0:  # 0-0 = sin estadisticas
            return None
        total = cl + cv
    else:
        total = {"Goals Over/Under": gl + gv, "Total - Home": gl, "Total - Away": gv}[mercado]
    lado, linea = seleccion.split()
    return total > float(linea) if lado == "Over" else total < float(linea)


def _ultima_captura(cur, fixture_id, antes_de=None):
    """(hora, casas) de la captura mas reciente del partido, o (None, {})."""
    cur.execute(
        "SELECT bookmaker_nombre, markets, capturada_en FROM cuotas "
        "WHERE fixture_id::text = %s AND capturada_en < COALESCE(%s, 'infinity'::timestamp) "
        "ORDER BY capturada_en DESC LIMIT 200",
        (str(fixture_id), antes_de),
    )
    filas = cur.fetchall()
    if not filas:
        return None, {}
    hora = filas[0][2]
    return hora, agrupar_por_casa((f[0], f[1]) for f in filas if hora - f[2] <= timedelta(minutes=30))


def liquidar(conn):
    """Anota acierto/fallo y valor al cierre de las alertas ya jugadas."""
    crear_tabla(conn)
    with conn.cursor() as cur:
        cur.execute("""
            SELECT a.id, a.fixture_id, a.mercado, a.seleccion, a.cuota, a.detectada, p.fecha,
                   p.goles_local, p.goles_visitante, p.corners_local, p.corners_visitante
            FROM alertas_mercado a JOIN partidos p ON p.api_fixture_id = a.fixture_id
            WHERE a.resultado = 'pending' AND p.goles_local IS NOT NULL
        """)
        for aid, fid, mercado, sel, cuota, detectada, inicio, gl, gv, cl, cv in cur.fetchall():
            ok = acierto(mercado, sel, gl, gv, cl, cv)
            resultado = "sin_dato" if ok is None else ("hit" if ok else "miss")
            valor = None
            hora, casas = _ultima_captura(cur, fid, inicio)
            if hora and hora > detectada:
                for sels in MERCADOS[mercado]:
                    if sel in sels and (justas := sin_margen(casas.get(REFERENCIA, {}), mercado, sels)):
                        valor = float(cuota) * justas[sel] - 1
            cur.execute("UPDATE alertas_mercado SET resultado = %s, valor_cierre = %s WHERE id = %s",
                        (resultado, valor, aid))
    conn.commit()


def detectar(conn) -> list[str]:
    """Guarda las oportunidades nuevas de los partidos por jugar y devuelve el
    texto de cada aviso (sin repetir las ya avisadas)."""
    liquidar(conn)
    avisos = []
    with conn.cursor() as cur:
        cur.execute("""
            SELECT DISTINCT p.api_fixture_id, p.equipo_local, p.equipo_visitante, p.fecha
            FROM partidos p JOIN cuotas c ON c.fixture_id::text = p.api_fixture_id::text
            WHERE p.goles_local IS NULL AND p.fecha > LOCALTIMESTAMP
              AND c.capturada_en > LOCALTIMESTAMP - make_interval(hours => %s)
            ORDER BY p.fecha
        """, (MAX_ANTIGUEDAD_HORAS,))
        for fid, local, visitante, inicio in cur.fetchall():
            _, casas = _ultima_captura(cur, fid)
            for o in buscar_oportunidades(casas):
                cur.execute("""
                    INSERT INTO alertas_mercado
                        (fixture_id, partido, inicio, mercado, seleccion, casa, cuota, prob_justa)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (fixture_id, mercado, seleccion) DO NOTHING
                    RETURNING id
                """, (fid, f"{local} vs {visitante}", inicio, o["mercado"], o["seleccion"],
                      o["casa"], o["cuota"], o["prob_justa"]))
                nueva = cur.fetchone()
                if not nueva:
                    continue
                hora = inicio.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("Europe/Madrid"))
                avisos.append(
                    f"#{nueva[0]} *{local} vs {visitante}* ({hora:%d/%m %H:%M})\n"
                    f"{etiqueta(o['mercado'], o['seleccion'], local, visitante)}\n"
                    f"{o['casa']}: *{o['cuota']:.2f}* (minima {cuota_minima(o['prob_justa']):.2f})"
                )
    conn.commit()
    return avisos


def mensaje_avisos(avisos: list[str]) -> str:
    return "\n\n".join(
        ["🧪 *PRUEBA metodo mercado* (no apostar todavia)"]
        + avisos
        + ["Mira la cuota en la casa y contesta con el numero:\n/vista 12 1.85\n/vista 12 no (si ya no esta)"]
    )


def registrar_vista(conn, alerta_id: int, cuota: float) -> str:
    """cuota=0 significa que ya no estaba. Devuelve el texto de respuesta."""
    crear_tabla(conn)
    with conn.cursor() as cur:
        cur.execute("UPDATE alertas_mercado SET cuota_vista = %s WHERE id = %s RETURNING prob_justa",
                    (cuota, alerta_id))
        fila = cur.fetchone()
    conn.commit()
    if not fila:
        return f"No existe la alerta #{alerta_id}."
    if not cuota:
        return f"Anotado: #{alerta_id} ya no estaba."
    minima = cuota_minima(float(fila[0]))
    estado = "sigue compensando" if cuota >= minima - 0.005 else "ya no compensa"
    return f"Anotado: #{alerta_id} a {cuota:.2f}, {estado} (minima {minima:.2f})."


def resumen(conn) -> str:
    liquidar(conn)
    with conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor) as cur:
        cur.execute("SELECT * FROM alertas_mercado")
        filas = cur.fetchall()
    lineas = ["🧪 *Prueba metodo mercado*", f"Alertas: {len(filas)}"]
    revisadas = [f for f in filas if f["cuota_vista"] is not None]
    if revisadas:
        validas = sum(float(f["cuota_vista"]) >= cuota_minima(float(f["prob_justa"])) - 0.005 for f in revisadas)
        lineas.append(f"Comprobadas por ti: {len(revisadas)}, seguian compensando {validas} ({100 * validas / len(revisadas):.0f}%)")
    else:
        lineas.append("Aun no has comprobado ninguna con /vista.")
    jugadas = [f for f in filas if f["resultado"] in ("hit", "miss")]
    if jugadas:
        roi = 100 * sum(float(f["cuota"]) - 1 if f["resultado"] == "hit" else -1 for f in jugadas) / len(jugadas)
        lineas.append(f"Jugadas: {len(jugadas)}, ROI en papel {roi:+.1f}% (con pocas apuestas es casi todo suerte)")
    cierres = [float(f["valor_cierre"]) for f in filas if f["valor_cierre"] is not None]
    if cierres:
        lineas.append(f"Valor frente a la ultima cuota: {100 * sum(cierres) / len(cierres):+.1f}% ({len(cierres)} alertas)")
    return "\n".join(lineas)
