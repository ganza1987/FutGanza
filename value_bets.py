"""
value_bets.py

Automatiza lo que hasta ahora haciamos a mano en el editor SQL de Supabase:

1. Calcula la probabilidad de cada partido para 4 mercados de goles ya
   validados (BTTS, Over 2.5 goles, Local +1.5, Visitante +1.5) usando el
   modelo Poisson + calibracion de Platt validado con split temporal
   riguroso, MAS corners -- pero para corners no se limita a la linea 8.5:
   calcula la probabilidad para CUALQUIER linea que ofrezca cada casa
   (8.5, 9.5, 10.5...), usando una correccion de Platt propia por linea
   (interpolada entre las lineas validadas), ya que reutilizar la
   correccion de 8.5 en otras lineas se demostro que rompe la calibracion.
2. Cruza esa probabilidad con las cuotas guardadas en la tabla "cuotas":
   quita el margen de la casa (vig) usando el par Yes/No (o Over/Under),
   calcula el consenso (mediana) entre todas las casas disponibles, y la
   mejor cuota individual para saber donde apostarias.
3. Marca como "pick de valor" cualquier combinacion donde nuestra
   probabilidad supere el consenso del mercado por un margen de seguridad
   (15 puntos porcentuales por defecto -- ver MARGEN_SEGURIDAD_PP).

Dos modos de uso:

    python value_bets.py
        Modo EN VIVO: busca picks de valor entre los partidos que tienen
        cuotas guardadas pero SIN resultado todavia (partidos futuros o en
        juego). Pensado para ejecutarse a diario junto al resto de tareas
        programadas. Si TELEGRAM_TOKEN y NOTIFY_CHAT_IDS estan
        configurados, ademas manda un mensaje por cada pick detectado.

    python value_bets.py --backtest
        Modo BACKTEST: usa unicamente partidos que YA tienen resultado
        final Y cuotas guardadas, para medir que rendimiento (ROI, %
        acierto) habria dado el sistema si hubieras apostado siempre que
        detectaba valor. Se recomienda repetir este modo de vez en cuando,
        segun se acumulen mas dias de cuotas guardadas -- con pocos casos
        (como ahora) el resultado no es fiable estadisticamente todavia.

    python value_bets.py --verificar
        Solo verifica los picks en vivo pendientes (ver si ya se jugaron),
        sin buscar nuevos ni hacer backtest.

    python value_bets.py --resumen
        Muestra el rendimiento acumulado de los picks en vivo ya
        guardados (aciertos, ROI), sin buscar nuevos.

Variables de entorno necesarias: DATABASE_URL (las mismas que ya usas en
el resto del proyecto). Opcionales para notificar por Telegram:
TELEGRAM_TOKEN, NOTIFY_CHAT_IDS (mismas que ya usa el bot principal).
"""

import os
import sys
import math
import argparse
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
import requests

import calibracion_mercado
import metodo_mercado

DATABASE_URL = os.getenv("DATABASE_URL", "")

# Notificacion por Telegram (opcional): si estas dos variables estan
# configuradas (son las MISMAS que ya usa el bot principal, TELEGRAM_TOKEN
# y NOTIFY_CHAT_IDS -- hay que darlas de alta tambien como secretos de
# GitHub Actions si se quiere que el workflow automatico notifique), se
# manda un mensaje cada vez que se detecta y guarda un pick de valor
# nuevo. Si no estan configuradas, el script sigue funcionando igual y
# simplemente no notifica (no es obligatorio para nada del resto de
# funcionalidad).
TELEGRAM_TOKEN = os.getenv("TELEGRAM_TOKEN", "")
NOTIFY_CHAT_IDS = [c.strip() for c in os.getenv("NOTIFY_CHAT_IDS", "").split(",") if c.strip()]


# Telegram rechaza mensajes de mas de 4096 caracteres (HTTP 400). Se deja
# margen por debajo para no rozar el limite exacto.
TELEGRAM_MAX_CHARS = 3900


def _partir_mensaje(mensaje: str, limite: int = TELEGRAM_MAX_CHARS) -> list[str]:
    """Parte un mensaje largo en trozos de como mucho `limite` caracteres,
    cortando siempre entre parrafos (bloques separados por linea en blanco)
    para no dejar un pick a medias entre dos mensajes."""
    trozos, actual = [], ""
    for parrafo in mensaje.split("\n\n"):
        candidato = f"{actual}\n\n{parrafo}" if actual else parrafo
        if len(candidato) <= limite:
            actual = candidato
            continue
        if actual:
            trozos.append(actual)
        actual = parrafo[:limite]  # un parrafo suelto nunca deberia pasar del limite
    if actual:
        trozos.append(actual)
    return trozos


envios_fallidos = 0  # si no es 0 al terminar, la ejecucion sale en rojo


def notificar_telegram(mensaje: str):
    """Manda un mensaje a todos los chats configurados en NOTIFY_CHAT_IDS.
    Si falta el token o no hay chats configurados, no hace nada (no es un
    error -- la notificacion es opcional).

    Si el mensaje supera el limite de Telegram se manda en varios trozos
    (antes se rechazaba entero y el fallo solo quedaba en el log, sin que
    llegara ningun aviso). Si Telegram rechaza el formato Markdown (ej. un
    nombre de equipo con guion bajo o asterisco), se reintenta en texto
    plano para que el aviso llegue igualmente."""
    global envios_fallidos
    if not TELEGRAM_TOKEN or not NOTIFY_CHAT_IDS:
        return
    url = f"https://api.telegram.org/bot{TELEGRAM_TOKEN}/sendMessage"
    for chat_id in NOTIFY_CHAT_IDS:
        for trozo in _partir_mensaje(mensaje):
            try:
                r = requests.post(url, json={"chat_id": chat_id, "text": trozo, "parse_mode": "Markdown"}, timeout=15)
                if r.status_code == 400 and "parse entities" in r.text:
                    r = requests.post(url, json={"chat_id": chat_id, "text": trozo}, timeout=15)
                if r.status_code != 200:
                    envios_fallidos += 1
                    print(f"[AVISO] No se pudo notificar a {chat_id}: {r.text}\n{trozo}")
            except Exception as e:
                envios_fallidos += 1
                # Sin la URL del error: lleva el token dentro
                print(f"[AVISO] Error notificando a Telegram: {type(e).__name__}\n{trozo}")


# Liga sin datos reales de corners/tarjetas (Urvalsdeild, Islandia) --
# se excluye siempre de esos mercados. Ver sesion de analisis de corners.
LIGA_ID_SIN_CORNERS = 14

# Corte de fecha para separar "pasado" (con el que se calculan las fuerzas
# de ataque/defensa) del resto. Por defecto, hoy -- es decir, se usa TODO
# el historico disponible para calcular fuerzas, tal como hace el bot en
# produccion. En modo --backtest, este corte se ajusta automaticamente
# para no hacer trampa (nunca se usan partidos del propio periodo de
# prueba para calcular las fuerzas de los equipos).
MARGEN_SEGURIDAD_PP = 15.0  # puntos porcentuales de ventaja minima exigida (metodo actual)

# Metodo alternativo en evaluacion EN PARALELO (ver sesion de analisis
# "edge de mercado", 2026-09-12): en vez de comparar puntos porcentuales de
# probabilidad, compara el valor esperado real usando la cuota ofrecida
# (EV = nuestra_prob * cuota - 1). El metodo de puntos favorece de forma
# estructural las apuestas de cuota muy alta/probabilidad baja frente a
# mercados que rondan el 50% (btts, over25): un backtest de comparacion
# (2121 apuestas candidatas, 248 partidos) mostro que EV>10% selecciona
# ~6x mas apuestas y las reparte de forma mucho mas uniforme entre
# mercados, con un ROI mas modesto pero sobre una muestra mucho mayor
# (+3.4% en 327 apuestas) frente al metodo de puntos (+12.9% pero solo
# en 55 apuestas -- posible ruido con tan poca muestra). Ninguno de los
# dos metodos decide todavia que apuestas se marcan como "de valor" en
# exclusiva: ambos se calculan y guardan para cada candidata (ver
# modo_en_vivo) y se comparan con --comparar segun se acumulen mas
# resultados reales, antes de descartar uno de los dos.
MARGEN_EV = 0.10  # valor esperado minimo (10%) para el metodo alternativo

# Coeficientes de calibracion de Platt (slope, intercept), validados con
# split temporal riguroso (fuerza 2023-24 -> calibracion 2025 -> prueba
# ciega en 2026). Ver sesion "corners/goles/btts".
PLATT = {
    "btts": (0.1079, 0.3977),
    "over25": (0.2178, 0.4273),
    "home_goals": (0.5742, 0.1132),
    "away_goals": (0.2156, -0.1592),
}

# Correccion de Platt para el modelo COMBINADO de BTTS (media de la lambda
# de goles y la lambda "traducida" de tiros a puerta). Validado con split
# temporal riguroso: reduce el error medio de ~2.8pp (solo goles) a
# ~1.8pp, y a diferencia del modelo de solo tiros a puerta, SI mantiene
# capacidad de diferenciar partidos (rango de 12.7pp entre deciles, frente
# a solo 1.1pp con tiros a puerta en solitario). Solo se ha validado para
# BTTS -- los otros mercados de goles (over25, home_goals, away_goals)
# siguen usando el modelo de solo-goles de siempre.
PLATT_BTTS_COMBINADO = (0.4246, 0.1867)

# Correccion de Platt POR LINEA de corners (no solo 8.5). Cada casa de
# apuestas ofrece una linea distinta segun el partido, y validamos que la
# correccion de 8.5 NO se puede reutilizar sin mas en otras lineas (el
# error se dispara cuanto mas lejos de 8.5 esta la linea) -- pero SI se
# puede calcular una correccion propia por linea, porque a diferencia de
# partir los datos por liga (donde la muestra se reduce mucho), aqui
# TODOS los partidos de calibracion sirven para cualquier linea (es el
# mismo modelo de fuerzas, solo cambia donde se corta la Poisson).
# Validado con split temporal riguroso en las lineas 9.5 y 11.5 (mejora de
# ~8pp de error a ~2-4pp). Para lineas intermedias se interpola
# linealmente entre los dos puntos mas cercanos; fuera del rango 7.5-11.5
# se usa el coeficiente del extremo mas cercano (extrapolar mas alla no
# esta validado).
CORNERS_PLATT_PUNTOS = [
    (7.5, 0.2885, 0.6670),
    (8.5, 0.2953, 0.3493),
    (9.5, 0.3098, 0.0028),
    (10.5, 0.3400, -0.2797),
    (11.5, 0.3623, -0.5418),
]


def _platt_corners(linea: float) -> tuple[float, float]:
    """Interpola (o extrapola, acotando a los extremos) la correccion de
    Platt para una linea de corners cualquiera, a partir de la tabla
    validada en CORNERS_PLATT_PUNTOS."""
    puntos = CORNERS_PLATT_PUNTOS
    if linea <= puntos[0][0]:
        return puntos[0][1], puntos[0][2]
    if linea >= puntos[-1][0]:
        return puntos[-1][1], puntos[-1][2]
    for (x0, s0, i0), (x1, s1, i1) in zip(puntos, puntos[1:]):
        if x0 <= linea <= x1:
            t = (linea - x0) / (x1 - x0)
            return s0 + t * (s1 - s0), i0 + t * (i1 - i0)
    return puntos[-1][1], puntos[-1][2]  # nunca deberia llegar aqui

# Mapeo condicion -> (nombre de mercado en la cuota, valor a buscar, valor opuesto)
# Corners NO va aqui -- se trata aparte porque la linea (8.5, 9.5, 10.5...)
# cambia segun la casa y el partido. Ver extraer_lineas_corners() y
# predecir_corners_linea() mas abajo.
MERCADOS = {
    "btts": ("Both Teams Score", "Yes", "No"),
    "over25": ("Goals Over/Under", "Over 2.5", "Under 2.5"),
    "home_goals": ("Total - Home", "Over 1.5", "Under 1.5"),
    "away_goals": ("Total - Away", "Over 1.5", "Under 1.5"),
}

MERCADO_CORNERS = "Corners Over Under"


def get_conn():
    if not DATABASE_URL:
        raise RuntimeError("DATABASE_URL no configurada")
    return psycopg2.connect(DATABASE_URL)


def _platt(p_raw: float, slope: float, intercept: float) -> float:
    p_raw = min(max(p_raw, 0.01), 0.99)
    logit = math.log(p_raw / (1 - p_raw))
    return 1 / (1 + math.exp(-(intercept + slope * logit)))


def _poisson_cdf(lam: float, k_max: int) -> float:
    """P(X <= k_max) para X ~ Poisson(lam)."""
    pmf = math.exp(-lam)
    cdf = pmf
    for k in range(1, k_max + 1):
        pmf *= lam / k
        cdf += pmf
    return cdf


# ---------------------------------------------------------------------------
# PASO 1: fuerzas de ataque/defensa (goles y corners) a partir del historico
# ---------------------------------------------------------------------------

def calcular_fuerzas(conn, fecha_corte: str | None = None):
    """Calcula, para cada liga y equipo, las fuerzas de ataque/defensa de
    goles y de corners, usando todos los partidos anteriores a fecha_corte
    (o todo el historico si no se especifica). Devuelve un diccionario con
    todo lo necesario para predecir cualquier partido futuro."""
    where_fecha = "WHERE fecha < %s" if fecha_corte else ""
    params = (fecha_corte,) if fecha_corte else ()

    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)

    # En `partidos` tambien hay partidos FUTUROS con cuotas (goles NULL). Un equipo que solo tiene partidos
    # futuros (liga nueva en las cuotas) da avg() = NULL: se ignora en vez de romper todo el calculo
    # (la deteccion de valor fallaba asi desde el 2026-10-24).
    # --- Goles ---
    cur.execute(f"""
        SELECT liga_id, avg(goles_local) as avg_home, avg(goles_visitante) as avg_away
        FROM partidos {where_fecha} GROUP BY liga_id
    """, params)
    liga_avg_goles = {r["liga_id"]: (float(r["avg_home"]), float(r["avg_away"])) for r in cur.fetchall()
                  if r["avg_home"] is not None and r["avg_away"] is not None}

    cur.execute(f"""
        SELECT liga_id, equipo_local as team, avg(goles_local) as gf, avg(goles_visitante) as ga
        FROM partidos {where_fecha} GROUP BY liga_id, equipo_local
    """, params)
    team_home_goles = {(r["liga_id"], r["team"]): (float(r["gf"]), float(r["ga"])) for r in cur.fetchall()
                   if r["gf"] is not None and r["ga"] is not None}

    cur.execute(f"""
        SELECT liga_id, equipo_visitante as team, avg(goles_visitante) as gf, avg(goles_local) as ga
        FROM partidos {where_fecha} GROUP BY liga_id, equipo_visitante
    """, params)
    team_away_goles = {(r["liga_id"], r["team"]): (float(r["gf"]), float(r["ga"])) for r in cur.fetchall()
                   if r["gf"] is not None and r["ga"] is not None}

    # --- Corners (excluye filas 0-0 contaminadas) ---
    where_corners = where_fecha + (" AND" if where_fecha else "WHERE") + \
        " NOT (corners_local=0 AND corners_visitante=0)"
    cur.execute(f"""
        SELECT liga_id, avg(corners_local) as avg_home, avg(corners_visitante) as avg_away
        FROM partidos {where_corners} GROUP BY liga_id
    """, params)
    liga_avg_corners = {r["liga_id"]: (float(r["avg_home"]), float(r["avg_away"])) for r in cur.fetchall()
                  if r["avg_home"] is not None and r["avg_away"] is not None}

    cur.execute(f"""
        SELECT liga_id, equipo_local as team, avg(corners_local) as gf, avg(corners_visitante) as ga
        FROM partidos {where_corners} GROUP BY liga_id, equipo_local
    """, params)
    team_home_corners = {(r["liga_id"], r["team"]): (float(r["gf"]), float(r["ga"])) for r in cur.fetchall()
                   if r["gf"] is not None and r["ga"] is not None}

    cur.execute(f"""
        SELECT liga_id, equipo_visitante as team, avg(corners_visitante) as gf, avg(corners_local) as ga
        FROM partidos {where_corners} GROUP BY liga_id, equipo_visitante
    """, params)
    team_away_corners = {(r["liga_id"], r["team"]): (float(r["gf"]), float(r["ga"])) for r in cur.fetchall()
                   if r["gf"] is not None and r["ga"] is not None}

    # --- Tiros a puerta (excluye filas 0-0 contaminadas). Se usan SOLO
    # para BTTS: combinado con el modelo de goles, reduce el ruido de la
    # "suerte" en el resultado (un tiro que da en el palo y entra, etc.)
    # sin perder la capacidad de diferenciar partidos que tiene el modelo
    # de goles solo. Validado con split temporal riguroso -- SOLO para
    # BTTS, no para los otros mercados de goles (no se ha comprobado ahi).
    where_shots = where_fecha + (" AND" if where_fecha else "WHERE") + \
        " NOT (tiros_puerta_local=0 AND tiros_puerta_visitante=0)"
    cur.execute(f"""
        SELECT liga_id, avg(tiros_puerta_local) as avg_home, avg(tiros_puerta_visitante) as avg_away
        FROM partidos {where_shots} GROUP BY liga_id
    """, params)
    liga_avg_shots = {r["liga_id"]: (float(r["avg_home"]), float(r["avg_away"])) for r in cur.fetchall()
                  if r["avg_home"] is not None and r["avg_away"] is not None}

    cur.execute(f"""
        SELECT liga_id, equipo_local as team, avg(tiros_puerta_local) as gf, avg(tiros_puerta_visitante) as ga
        FROM partidos {where_shots} GROUP BY liga_id, equipo_local
    """, params)
    team_home_shots = {(r["liga_id"], r["team"]): (float(r["gf"]), float(r["ga"])) for r in cur.fetchall()
                   if r["gf"] is not None and r["ga"] is not None}

    cur.execute(f"""
        SELECT liga_id, equipo_visitante as team, avg(tiros_puerta_visitante) as gf, avg(tiros_puerta_local) as ga
        FROM partidos {where_shots} GROUP BY liga_id, equipo_visitante
    """, params)
    team_away_shots = {(r["liga_id"], r["team"]): (float(r["gf"]), float(r["ga"])) for r in cur.fetchall()
                   if r["gf"] is not None and r["ga"] is not None}

    return {
        "liga_avg_goles": liga_avg_goles,
        "team_home_goles": team_home_goles,
        "team_away_goles": team_away_goles,
        "liga_avg_corners": liga_avg_corners,
        "team_home_corners": team_home_corners,
        "team_away_corners": team_away_corners,
        "liga_avg_shots": liga_avg_shots,
        "team_home_shots": team_home_shots,
        "team_away_shots": team_away_shots,
    }


def predecir_partido(fuerzas: dict, liga_id: int, home: str, away: str) -> dict | None:
    """Calcula las 5 probabilidades calibradas para un partido, dado el
    diccionario de fuerzas ya calculado. Devuelve None si falta algun dato
    (equipo nuevo, liga sin datos suficientes, etc.) -- nunca inventa un
    numero a medias."""
    la_g = fuerzas["liga_avg_goles"].get(liga_id)
    th_g = fuerzas["team_home_goles"].get((liga_id, home))
    ta_g = fuerzas["team_away_goles"].get((liga_id, away))
    if not (la_g and th_g and ta_g):
        return None

    avg_home_g, avg_away_g = la_g
    gf_home, _ = th_g
    _, ga_away = ta_g
    attack_home = gf_home / avg_home_g
    defense_away = ga_away / avg_home_g
    ta_full = fuerzas["team_away_goles"].get((liga_id, away))
    th_full = fuerzas["team_home_goles"].get((liga_id, home))
    attack_away = ta_full[0] / avg_away_g
    defense_home = th_full[1] / avg_away_g

    lh = avg_home_g * attack_home * defense_away
    lav = avg_away_g * attack_away * defense_home

    lt = lh + lav
    p_over25_raw = 1 - math.exp(-lt) * (1 + lt + (lt ** 2) / 2)
    p_home15_raw = 1 - math.exp(-lh) * (1 + lh)
    p_away15_raw = 1 - math.exp(-lav) * (1 + lav)

    resultado = {
        "over25": round(_platt(p_over25_raw, *PLATT["over25"]) * 100, 1),
        "home_goals": round(_platt(p_home15_raw, *PLATT["home_goals"]) * 100, 1),
        "away_goals": round(_platt(p_away15_raw, *PLATT["away_goals"]) * 100, 1),
    }

    # BTTS: modelo combinado (media de lambda de goles y lambda de tiros a
    # puerta "traducida" a goles via tasa de conversion de la liga), si
    # hay datos de tiros a puerta disponibles; si no, cae al modelo de
    # solo goles (con su propia calibracion) para no dejar el mercado sin
    # cubrir.
    la_s = fuerzas["liga_avg_shots"].get(liga_id)
    th_s = fuerzas["team_home_shots"].get((liga_id, home))
    ta_s = fuerzas["team_away_shots"].get((liga_id, away))
    if la_s and th_s and ta_s:
        avg_home_s, avg_away_s = la_s
        attack_home_s = th_s[0] / avg_home_s
        defense_away_s = ta_s[1] / avg_home_s
        attack_away_s = ta_s[0] / avg_away_s
        defense_home_s = th_s[1] / avg_away_s
        conv_home = avg_home_g / avg_home_s
        conv_away = avg_away_g / avg_away_s
        lh_s = avg_home_s * attack_home_s * defense_away_s * conv_home
        lav_s = avg_away_s * attack_away_s * defense_home_s * conv_away

        lh_comb = (lh + lh_s) / 2
        lav_comb = (lav + lav_s) / 2
        p_btts_raw = (1 - math.exp(-lh_comb)) * (1 - math.exp(-lav_comb))
        resultado["btts"] = round(_platt(p_btts_raw, *PLATT_BTTS_COMBINADO) * 100, 1)
    else:
        p_btts_raw = (1 - math.exp(-lh)) * (1 - math.exp(-lav))
        resultado["btts"] = round(_platt(p_btts_raw, *PLATT["btts"]) * 100, 1)

    return resultado


def lambda_corners_total(fuerzas: dict, liga_id: int, home: str, away: str) -> float | None:
    """Devuelve el numero esperado de corners totales (lambda) para un
    partido, o None si falta algun dato o la liga no tiene datos reales de
    corners (ver LIGA_ID_SIN_CORNERS). Se reutiliza tanto para la linea
    8.5 como para cualquier otra linea que ofrezca la casa."""
    if liga_id == LIGA_ID_SIN_CORNERS:
        return None
    la_c = fuerzas["liga_avg_corners"].get(liga_id)
    th_c = fuerzas["team_home_corners"].get((liga_id, home))
    ta_c = fuerzas["team_away_corners"].get((liga_id, away))
    if not (la_c and th_c and ta_c):
        return None
    avg_home_c, avg_away_c = la_c
    attack_home_c = th_c[0] / avg_home_c
    defense_away_c = ta_c[1] / avg_home_c
    attack_away_c = ta_c[0] / avg_away_c
    defense_home_c = th_c[1] / avg_away_c
    lhc = avg_home_c * attack_home_c * defense_away_c
    lavc = avg_away_c * attack_away_c * defense_home_c
    return lhc + lavc


def predecir_corners_linea(fuerzas: dict, liga_id: int, home: str, away: str, linea: float) -> float | None:
    """Probabilidad calibrada de que los corners totales superen "linea"
    (por ejemplo 8.5, 9.5, 10.5...), usando la correccion de Platt
    especifica de esa linea (interpolada si hace falta). Devuelve None si
    no hay datos suficientes."""
    ltc = lambda_corners_total(fuerzas, liga_id, home, away)
    if ltc is None:
        return None
    p_raw = 1 - _poisson_cdf(ltc, math.floor(linea))
    slope, intercept = _platt_corners(linea)
    return round(_platt(p_raw, slope, intercept) * 100, 1)


# ---------------------------------------------------------------------------
# PASO 2: cuotas -- de-vig y consenso
# ---------------------------------------------------------------------------

def obtener_cuotas_partido(conn, fixture_id) -> dict:
    """Devuelve, para un fixture, {mercado: {valor: [cuotas de cada casa]}}."""
    cur = conn.cursor()
    cur.execute("SELECT markets FROM cuotas WHERE fixture_id::text = %s", (str(fixture_id),))
    filas = cur.fetchall()

    cuotas = {}
    for (markets_json,) in filas:
        import json
        markets = markets_json if isinstance(markets_json, list) else json.loads(markets_json)
        for bet in markets:
            nombre = bet.get("name")
            for val in bet.get("values", []):
                valor = val.get("value")
                odd = val.get("odd")
                if odd is None:
                    continue
                try:
                    odd = float(odd)
                except (TypeError, ValueError):
                    continue
                cuotas.setdefault(nombre, {}).setdefault(valor, []).append(odd)
    return cuotas


def extraer_lineas_corners(cuotas: dict) -> list[float]:
    """Devuelve la lista de lineas de corners (8.5, 9.5, 10.5...) para las
    que hay tanto el lado "Over X" como "Under X" en el mercado "Corners
    Over Under" de este partido, RESTRINGIDO a las 5 lineas EXACTAS que
    hemos validado (ver CORNERS_PLATT_PUNTOS: 7.5, 8.5, 9.5, 10.5, 11.5).

    Las casas ofrecen decenas de lineas por partido -- no solo enteras y
    en .5, tambien en cuartos (7.75, 8.25, 9.75...) y numeros enteros (8,
    9, 10, 11). Solo hemos ajustado y comprobado la correccion de Platt en
    los 5 puntos exactos de la tabla; interpolar tambien para esas lineas
    intermedias (que no son nada raras, aparecen constantemente) demostro
    dar resultados malos en el backtest -- ROI negativo y muy irregular en
    TODAS las lineas no validadas. Asi que aqui se exige coincidencia
    exacta (con un margen minimo por redondeos de coma flotante), no un
    rango."""
    import re
    lineas_validas = {p[0] for p in CORNERS_PLATT_PUNTOS}
    mercado = cuotas.get(MERCADO_CORNERS, {})
    lineas_over = set()
    lineas_under = set()
    for valor in mercado:
        m = re.match(r"^(Over|Under)\s+([\d.]+)$", valor.strip())
        if not m:
            continue
        numero = float(m.group(2))
        if not any(abs(numero - lv) < 0.01 for lv in lineas_validas):
            continue
        if m.group(1) == "Over":
            lineas_over.add(numero)
        else:
            lineas_under.add(numero)
    return sorted(lineas_over & lineas_under)


def consenso_y_mejor_corners(cuotas: dict, linea: float):
    """Igual que consenso_y_mejor(), pero para una linea de corners
    concreta dentro del mercado 'Corners Over Under'."""
    valor_over = f"Over {linea:g}"
    valor_under = f"Under {linea:g}"
    return consenso_y_mejor(cuotas, MERCADO_CORNERS, valor_over, valor_under)


def consenso_y_mejor(cuotas: dict, mercado: str, valor: str, opuesto: str):
    """Devuelve (probabilidad_consenso_sin_vig, mejor_cuota) para un
    mercado/valor concreto, o (None, None) si no hay datos suficientes."""
    lado = cuotas.get(mercado, {}).get(valor, [])
    contra = cuotas.get(mercado, {}).get(opuesto, [])
    if not lado or not contra:
        return None, None

    mejor_cuota = max(lado)

    # Emparejar de forma simple: usamos la media de cada lado por casa no
    # es trivial sin saber que cuota es de que casa aqui, asi que hacemos
    # una aproximacion razonable: probabilidad implicita media de cada
    # lado, normalizada entre si (quita la mayor parte del vig).
    prob_lado = sum(1 / o for o in lado) / len(lado)
    prob_contra = sum(1 / o for o in contra) / len(contra)
    prob_consenso = (prob_lado / (prob_lado + prob_contra)) * 100
    return round(prob_consenso, 1), mejor_cuota


# ---------------------------------------------------------------------------
# Picks detectados en vivo: guardarlos y verificarlos mas tarde
# ---------------------------------------------------------------------------
# Tabla nueva, separada de todo lo demas (no toca picks_historial del bot
# de Telegram ni ninguna tabla existente). Sirve para que "modo en vivo"
# deje registro de cada pick que detecta, y poder comprobar mas adelante
# -- una vez el partido se haya jugado -- si acerto o no.

def crear_tabla_value_picks(conn):
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS value_picks_historial (
            id SERIAL PRIMARY KEY,
            fixture_id INT NOT NULL,
            condicion TEXT NOT NULL,
            partido TEXT,
            mercado TEXT,
            nuestra_prob NUMERIC,
            consenso NUMERIC,
            edge NUMERIC,
            mejor_cuota NUMERIC,
            fecha_deteccion TIMESTAMP DEFAULT NOW(),
            resultado TEXT DEFAULT 'pending'
        )
    """)
    # Columnas para la comparacion en paralelo de metodos (ver MARGEN_EV mas
    # arriba). ADD COLUMN IF NOT EXISTS es seguro sobre la tabla ya existente:
    # las filas antiguas quedan con estas columnas en NULL (se tratan como
    # "metodo desconocido, la fila es de antes de la comparacion" en
    # resumen_picks_en_vivo, nunca se inventan valores para ellas).
    cur.execute("ALTER TABLE value_picks_historial ADD COLUMN IF NOT EXISTS ev NUMERIC")
    cur.execute("ALTER TABLE value_picks_historial ADD COLUMN IF NOT EXISTS pasa_pp BOOLEAN")
    cur.execute("ALTER TABLE value_picks_historial ADD COLUMN IF NOT EXISTS pasa_ev BOOLEAN")
    conn.commit()


def _ya_registrado(conn, fixture_id, condicion) -> bool:
    """Comprueba si este fixture+condicion ya se guardo en una ejecucion
    anterior (el mismo partido pendiente se re-analiza en cada ejecucion del
    cron hasta que se juega, y sin esta comprobacion se duplicaba la fila
    cada vez -- ver sesion de analisis "edge de mercado", 2026-09-12, donde
    118 de 119 filas resultaron ser duplicados del mismo hallazgo)."""
    cur = conn.cursor()
    cur.execute(
        "SELECT 1 FROM value_picks_historial WHERE fixture_id = %s AND condicion = %s LIMIT 1",
        (fixture_id, condicion)
    )
    return cur.fetchone() is not None


def guardar_picks_detectados(conn, encontrados: list[dict]):
    """Inserta cada pick detectado en value_picks_historial (una sola vez
    por fixture+condicion, ver _ya_registrado), con resultado='pending'
    hasta que verificar_picks_pendientes() los resuelva mas adelante."""
    crear_tabla_value_picks(conn)
    cur = conn.cursor()
    nuevos = []
    for p in encontrados:
        if _ya_registrado(conn, p["fixture_id"], p["condicion"]):
            continue
        cur.execute("""
            INSERT INTO value_picks_historial
                (fixture_id, condicion, partido, mercado, nuestra_prob, consenso, edge,
                 mejor_cuota, ev, pasa_pp, pasa_ev)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, (p["fixture_id"], p["condicion"], p["partido"], p["mercado"],
              p["nuestra_prob"], p["consenso"], p["edge"], p["mejor_cuota"],
              p["ev"], p["pasa_pp"], p["pasa_ev"]))
        nuevos.append(p)
    conn.commit()
    return nuevos


def _acierto_condicion(condicion: str, goles_local, goles_visitante, corners_local, corners_visitante):
    """Misma logica que resultados_reales/corners_reales en modo_backtest,
    reutilizada aqui para no duplicar (y no desincronizar) el criterio de
    acierto entre el backtest y la verificacion de picks en vivo."""
    if condicion == "btts":
        return (goles_local or 0) > 0 and (goles_visitante or 0) > 0
    if condicion == "over25":
        return (goles_local or 0) + (goles_visitante or 0) > 2
    if condicion == "home_goals":
        return (goles_local or 0) > 1.5
    if condicion == "away_goals":
        return (goles_visitante or 0) > 1.5
    if condicion.startswith("corners_"):
        if corners_local is None or corners_visitante is None:
            return None
        linea = float(condicion.split("_", 1)[1])
        return (corners_local + corners_visitante) > linea
    return None


def verificar_picks_pendientes(conn):
    """Recorre los picks guardados con resultado='pending', comprueba
    contra "partidos" si ya tienen resultado final, y actualiza a 'hit' o
    'miss' segun corresponda. Devuelve (verificados, siguen_pendientes)."""
    crear_tabla_value_picks(conn)
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM value_picks_historial WHERE resultado = 'pending'")
    pendientes = cur.fetchall()

    if not pendientes:
        return 0, 0

    verificados = 0
    cur2 = conn.cursor()
    for p in pendientes:
        cur.execute(
            "SELECT goles_local, goles_visitante, corners_local, corners_visitante "
            "FROM partidos WHERE api_fixture_id = %s",
            (p["fixture_id"],)
        )
        partido = cur.fetchone()
        if not partido or partido["goles_local"] is None:
            continue  # el partido todavia no se ha jugado (o no esta en partidos)

        acierto = _acierto_condicion(
            p["condicion"], partido["goles_local"], partido["goles_visitante"],
            partido["corners_local"], partido["corners_visitante"]
        )
        if acierto is None:
            continue

        resultado = "hit" if acierto else "miss"
        cur2.execute(
            "UPDATE value_picks_historial SET resultado = %s WHERE id = %s",
            (resultado, p["id"])
        )
        verificados += 1

    conn.commit()
    return verificados, len(pendientes) - verificados


# ---------------------------------------------------------------------------
# MODO EN VIVO
# ---------------------------------------------------------------------------

def modo_en_vivo(conn):
    verificados, siguen_pendientes = verificar_picks_pendientes(conn)
    if verificados:
        print(f"Verificados {verificados} picks de rondas anteriores (ya se jugaron).")
    if siguen_pendientes:
        print(f"{siguen_pendientes} picks siguen pendientes (su partido aun no se ha jugado).")

    print("Calculando fuerzas de ataque/defensa con todo el historico disponible...")
    fuerzas = calcular_fuerzas(conn)

    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""
        SELECT DISTINCT p.api_fixture_id, p.liga_id, p.equipo_local, p.equipo_visitante
        FROM partidos p
        JOIN cuotas c ON c.fixture_id::text = p.api_fixture_id::text
        WHERE p.goles_local IS NULL
    """)
    fixtures = cur.fetchall()

    if not fixtures:
        print("No hay partidos con cuotas guardadas y sin resultado todavia. Nada que analizar.")
        return

    print(f"Analizando {len(fixtures)} partidos con cuotas guardadas...\n")
    encontrados = []

    for row in fixtures:
        probs = predecir_partido(fuerzas, row["liga_id"], row["equipo_local"], row["equipo_visitante"])
        if not probs:
            continue
        cuotas = obtener_cuotas_partido(conn, row["api_fixture_id"])
        for cond_id, prob in probs.items():
            mercado, valor, opuesto = MERCADOS[cond_id]
            prob_consenso, mejor_cuota = consenso_y_mejor(cuotas, mercado, valor, opuesto)
            if prob_consenso is None:
                continue
            edge = prob - prob_consenso
            ev = (prob / 100 * mejor_cuota) - 1
            pasa_pp = edge > MARGEN_SEGURIDAD_PP
            pasa_ev = ev > MARGEN_EV
            if pasa_pp or pasa_ev:
                encontrados.append({
                    "fixture_id": row["api_fixture_id"],
                    "condicion": cond_id,
                    "partido": f"{row['equipo_local']} vs {row['equipo_visitante']}",
                    "mercado": f"{mercado} ({valor})",
                    "nuestra_prob": prob,
                    "consenso": prob_consenso,
                    "edge": round(edge, 1),
                    "ev": round(ev, 3),
                    "pasa_pp": pasa_pp,
                    "pasa_ev": pasa_ev,
                    "mejor_cuota": mejor_cuota,
                })

        # Corners: cualquier linea que ofrezca la casa, no solo 8.5
        for linea in extraer_lineas_corners(cuotas):
            prob_c = predecir_corners_linea(fuerzas, row["liga_id"], row["equipo_local"], row["equipo_visitante"], linea)
            if prob_c is None:
                continue
            prob_consenso, mejor_cuota = consenso_y_mejor_corners(cuotas, linea)
            if prob_consenso is None:
                continue
            edge = prob_c - prob_consenso
            ev = (prob_c / 100 * mejor_cuota) - 1
            pasa_pp = edge > MARGEN_SEGURIDAD_PP
            pasa_ev = ev > MARGEN_EV
            if pasa_pp or pasa_ev:
                encontrados.append({
                    "fixture_id": row["api_fixture_id"],
                    "condicion": f"corners_{linea:g}",
                    "partido": f"{row['equipo_local']} vs {row['equipo_visitante']}",
                    "mercado": f"Corners Over Under (Over {linea:g})",
                    "nuestra_prob": prob_c,
                    "consenso": prob_consenso,
                    "edge": round(edge, 1),
                    "ev": round(ev, 3),
                    "pasa_pp": pasa_pp,
                    "pasa_ev": pasa_ev,
                    "mejor_cuota": mejor_cuota,
                })

    if not encontrados:
        print("No se ha detectado ningun pick con valor (ni por puntos > "
              f"{MARGEN_SEGURIDAD_PP} ni por EV > {MARGEN_EV:.0%}) en este momento.")
        return

    nuevos = guardar_picks_detectados(conn, encontrados)
    if not nuevos:
        print(f"Los {len(encontrados)} picks detectados ya estaban guardados de una ejecucion anterior (mismo partido, sin jugarse todavia). Nada nuevo que notificar.")
        return

    # Solo se lista lo NUEVO: antes se listaban tambien los ya avisados en
    # rondas anteriores que seguian cumpliendo, y el mensaje crecia hasta
    # superar el limite de Telegram (4096) y dejaba de llegar.
    nuevos.sort(key=lambda x: x["edge"], reverse=True)
    print(f"{'='*70}\n{len(nuevos)} PICKS DE VALOR NUEVOS (de {len(encontrados)} detectados; guardados para verificar mas tarde)\n{'='*70}")
    for p in nuevos:
        metodo = "puntos+EV" if p["pasa_pp"] and p["pasa_ev"] else ("puntos" if p["pasa_pp"] else "EV")
        print(f"\n{p['partido']}")
        print(f"  Mercado: {p['mercado']}  |  Metodo: {metodo}")
        print(f"  Nuestra probabilidad: {p['nuestra_prob']}%  |  Consenso mercado: {p['consenso']}%")
        print(f"  Ventaja: +{p['edge']} puntos  |  EV: {p['ev']:+.0%}  |  Mejor cuota disponible: {p['mejor_cuota']}")

    lineas_msg = [f"🎯 *{len(nuevos)} pick(s) de valor nuevo(s)*\n"]
    for p in nuevos:
        metodo = "puntos+EV" if p["pasa_pp"] and p["pasa_ev"] else ("puntos" if p["pasa_pp"] else "EV")
        lineas_msg.append(
            f"*{p['partido']}*\n"
            f"{p['mercado']} · _metodo: {metodo}_\n"
            f"Nuestra prob: {p['nuestra_prob']}% | Mercado: {p['consenso']}% | Ventaja: +{p['edge']}pp | EV: {p['ev']:+.0%}\n"
            f"Mejor cuota: {p['mejor_cuota']}\n"
        )
    lineas_msg.append("_Se estan comparando dos metodos en paralelo (puntos vs EV) -- revisa con --comparar antes de confiar del todo._")
    notificar_telegram("\n".join(lineas_msg))


# ---------------------------------------------------------------------------
# MODO BACKTEST
# ---------------------------------------------------------------------------

def modo_backtest(conn):
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("""
        SELECT DISTINCT p.api_fixture_id, p.liga_id, p.equipo_local, p.equipo_visitante,
               p.goles_local, p.goles_visitante, p.corners_local, p.corners_visitante, p.fecha
        FROM partidos p
        JOIN cuotas c ON c.fixture_id::text = p.api_fixture_id::text
        WHERE p.goles_local IS NOT NULL
        ORDER BY p.fecha
    """)
    partidos = cur.fetchall()

    if not partidos:
        print("No hay partidos con resultado Y cuotas guardadas todavia. Nada que hacer backtest.")
        return

    fecha_corte = min(p["fecha"] for p in partidos)
    print(f"Backtest: {len(partidos)} partidos con resultado y cuotas "
          f"(desde {fecha_corte.date()}).")
    print("Calculando fuerzas SOLO con partidos anteriores a esa fecha (sin trampas)...")
    fuerzas = calcular_fuerzas(conn, fecha_corte=fecha_corte.isoformat())

    con_valor = []
    sin_valor = []

    for row in partidos:
        probs = predecir_partido(fuerzas, row["liga_id"], row["equipo_local"], row["equipo_visitante"])
        if not probs:
            continue
        cuotas = obtener_cuotas_partido(conn, row["api_fixture_id"])

        resultados_reales = {
            "btts": (row["goles_local"] or 0) > 0 and (row["goles_visitante"] or 0) > 0,
            "over25": (row["goles_local"] or 0) + (row["goles_visitante"] or 0) > 2,
            "home_goals": (row["goles_local"] or 0) > 1.5,
            "away_goals": (row["goles_visitante"] or 0) > 1.5,
        }

        for cond_id, prob in probs.items():
            mercado, valor, opuesto = MERCADOS[cond_id]
            prob_consenso, mejor_cuota = consenso_y_mejor(cuotas, mercado, valor, opuesto)
            if prob_consenso is None:
                continue
            edge = prob - prob_consenso
            acierto = resultados_reales[cond_id]
            entrada = {"acierto": acierto, "mejor_cuota": mejor_cuota, "edge": edge, "mercado": cond_id}
            (con_valor if edge > MARGEN_SEGURIDAD_PP else sin_valor).append(entrada)

        # Corners: cualquier linea que ofrezca la casa, no solo 8.5
        corners_reales = None
        if row["corners_local"] is not None and row["corners_visitante"] is not None:
            corners_reales = row["corners_local"] + row["corners_visitante"]
        for linea in extraer_lineas_corners(cuotas):
            if corners_reales is None:
                continue
            prob_c = predecir_corners_linea(fuerzas, row["liga_id"], row["equipo_local"], row["equipo_visitante"], linea)
            if prob_c is None:
                continue
            prob_consenso, mejor_cuota = consenso_y_mejor_corners(cuotas, linea)
            if prob_consenso is None:
                continue
            edge = prob_c - prob_consenso
            acierto = corners_reales > linea
            entrada = {"acierto": acierto, "mejor_cuota": mejor_cuota, "edge": edge, "mercado": f"corners_{linea:g}"}
            (con_valor if edge > MARGEN_SEGURIDAD_PP else sin_valor).append(entrada)

    def resumen(nombre, lista):
        if not lista:
            print(f"\n{nombre}: sin datos.")
            return
        n = len(lista)
        aciertos = sum(1 for x in lista if x["acierto"])
        beneficio = sum((x["mejor_cuota"] - 1) if x["acierto"] else -1 for x in lista)
        roi = 100 * beneficio / n
        print(f"\n{nombre}:")
        print(f"  Apuestas: {n}  |  Aciertos: {aciertos} ({100*aciertos/n:.1f}%)")
        print(f"  Beneficio: {beneficio:+.2f} unidades  |  ROI: {roi:+.1f}%")

    print(f"\n{'='*70}\nRESULTADO DEL BACKTEST\n{'='*70}")
    resumen(f"Con valor (edge > {MARGEN_SEGURIDAD_PP} puntos)", con_valor)
    resumen("Sin valor (resto)", sin_valor)

    print(f"\n{'='*70}\nDESGLOSE POR MERCADO (todas las apuestas, con y sin valor)\n{'='*70}")
    todas = con_valor + sin_valor
    por_mercado: dict[str, list] = {}
    for x in todas:
        por_mercado.setdefault(x["mercado"], []).append(x)
    for mercado in sorted(por_mercado):
        resumen(f"  {mercado}", por_mercado[mercado])

    if len(con_valor) < 20:
        print(f"\nAVISO: solo {len(con_valor)} apuestas en el grupo 'con valor'. "
              "Con una muestra tan pequena, el resultado NO es estadisticamente "
              "fiable todavia -- repite este backtest cuando se acumulen mas dias "
              "de cuotas guardadas.")


def resumen_picks_en_vivo(conn):
    """Muestra el rendimiento acumulado de los picks detectados en modo en
    vivo y ya guardados en value_picks_historial: cuantos han acertado,
    fallado, o siguen pendientes de que se juegue su partido."""
    crear_tabla_value_picks(conn)
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM value_picks_historial ORDER BY fecha_deteccion")
    filas = cur.fetchall()

    if not filas:
        print("Todavia no se ha guardado ningun pick en vivo. Ejecuta 'python value_bets.py' (sin flags) para empezar a detectarlos.")
        return

    pendientes = [f for f in filas if f["resultado"] == "pending"]
    resueltos = [f for f in filas if f["resultado"] in ("hit", "miss")]

    print(f"{'='*70}\nRESUMEN DE PICKS EN VIVO GUARDADOS\n{'='*70}")
    print(f"Total guardados: {len(filas)}  |  Pendientes: {len(pendientes)}  |  Resueltos: {len(resueltos)}")

    if resueltos:
        aciertos = sum(1 for f in resueltos if f["resultado"] == "hit")
        beneficio = sum((float(f["mejor_cuota"]) - 1) if f["resultado"] == "hit" else -1 for f in resueltos)
        n = len(resueltos)
        print(f"\nDe los resueltos: {aciertos} aciertos ({100*aciertos/n:.1f}%)  |  "
              f"Beneficio: {beneficio:+.2f} unidades  |  ROI: {100*beneficio/n:+.1f}%")
        if n < 20:
            print("\nAVISO: menos de 20 picks resueltos. Con una muestra tan pequena, "
                  "el resultado NO es estadisticamente fiable todavia.")
    else:
        print("\nAun no hay ningun pick resuelto (todos siguen pendientes de jugarse).")


def _stats_grupo(lista: list) -> dict | None:
    """Aciertos/beneficio/ROI de un grupo de picks resueltos, o None si esta
    vacio. Compartido entre la version de consola y la version que se manda
    por Telegram para no desincronizar el calculo entre las dos."""
    if not lista:
        return None
    n = len(lista)
    aciertos = sum(1 for x in lista if x["resultado"] == "hit")
    retornos = [(float(x["mejor_cuota"]) - 1) if x["resultado"] == "hit" else -1.0 for x in lista]
    beneficio = sum(retornos)
    media = beneficio / n
    # Error estandar del ROI (en puntos): con cuotas altas (~3) una apuesta suelta rinde
    # +2 o -1, asi que el ROI de pocas decenas de apuestas es muy ruidoso. Se enseña en el
    # resumen semanal para no leer +10% como si fuera una señal.
    se_roi = 100 * (math.sqrt(sum((r - media) ** 2 for r in retornos) / (n - 1)) / math.sqrt(n)) if n > 1 else None
    partidos = len({x.get("fixture_id") for x in lista if x.get("fixture_id") is not None})
    return {"n": n, "aciertos": aciertos, "pct": 100 * aciertos / n,
            "beneficio": beneficio, "roi": 100 * media, "se_roi": se_roi, "partidos": partidos}


def _calcular_comparacion(conn) -> dict:
    """Trae los picks en vivo ya resueltos y los agrupa por que metodo(s)
    los selecciono. Ver MARGEN_EV para el porque de esta comparacion.
    Las filas anteriores al 2026-09-12 tienen pasa_pp/pasa_ev en NULL (no
    existian estas columnas) y se excluyen de la comparacion por metodo,
    aunque cuentan en el total general."""
    crear_tabla_value_picks(conn)
    cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    cur.execute("SELECT * FROM value_picks_historial WHERE resultado IN ('hit', 'miss') ORDER BY fecha_deteccion")
    resueltos = cur.fetchall()
    con_metodo = [f for f in resueltos if f["pasa_pp"] is not None]

    solo_pp = [f for f in con_metodo if f["pasa_pp"] and not f["pasa_ev"]]
    solo_ev = [f for f in con_metodo if f["pasa_ev"] and not f["pasa_pp"]]
    ambos = [f for f in con_metodo if f["pasa_pp"] and f["pasa_ev"]]

    return {
        "total_resueltos": len(resueltos),
        "sin_metodo": len(resueltos) - len(con_metodo),
        "con_metodo": len(con_metodo),
        "solo_pp": _stats_grupo(solo_pp),
        "solo_ev": _stats_grupo(solo_ev),
        "ambos": _stats_grupo(ambos),
        "total_pp": _stats_grupo(solo_pp + ambos),
        "total_ev": _stats_grupo(solo_ev + ambos),
    }


def comparar_metodos_en_vivo(conn):
    """Compara el rendimiento REAL (picks en vivo ya resueltos) del metodo
    de puntos porcentuales vs el metodo de EV, ejecutandose en paralelo
    desde el 2026-09-12 (ver MARGEN_EV). Pensado para revisar periodicamente
    (ej. cada semana) como va evolucionando cada metodo con datos frescos,
    antes de decidir si se sustituye el metodo de puntos por el de EV, se
    mantienen los dos, o se descarta el de EV."""
    c = _calcular_comparacion(conn)

    print(f"{'='*70}\nCOMPARACION DE METODOS (picks en vivo ya resueltos)\n{'='*70}")
    print(f"Total resueltos: {c['total_resueltos']}  |  Sin dato de metodo (previos a la comparacion): {c['sin_metodo']}")

    if not c["con_metodo"]:
        print("\nTodavia no hay ningun pick resuelto con ambos metodos calculados. "
              "Vuelve a mirar cuando se hayan jugado mas partidos.")
        return

    def imprimir(nombre, s):
        if not s:
            print(f"\n{nombre}: sin datos todavia.")
            return
        print(f"\n{nombre}: {s['n']} apuestas  |  {s['aciertos']} aciertos ({s['pct']:.1f}%)  |  "
              f"Beneficio: {s['beneficio']:+.2f}u  |  ROI: {s['roi']:+.1f}%")

    imprimir("Solo metodo de PUNTOS (pp>15, no cumple EV>10%)", c["solo_pp"])
    imprimir("Solo metodo de EV (EV>10%, no cumple pp>15)", c["solo_ev"])
    imprimir("Ambos metodos coinciden", c["ambos"])
    imprimir("TODO lo seleccionado por puntos (solo_pp + ambos)", c["total_pp"])
    imprimir("TODO lo seleccionado por EV (solo_ev + ambos)", c["total_ev"])

    if c["con_metodo"] < 30:
        print(f"\nAVISO: solo {c['con_metodo']} picks resueltos con ambos metodos calculados. "
              "Todavia es pronto para sacar conclusiones -- sigue acumulando y vuelve a mirar.")


# Muestra minima por metodo antes de siquiera insinuar que uno va mejor que
# el otro en el resumen semanal -- por debajo de esto, cualquier diferencia
# de ROI es mas probable que sea ruido que una señal real.
MUESTRA_MINIMA_RECOMENDACION = 30
# Diferencia de ROI (puntos) a partir de la cual el resumen semanal se
# atreve a decir "X va mejor" en vez de "van parecidos".
DIFERENCIA_ROI_NOTABLE = 10.0


def enviar_resumen_semanal_telegram(conn):
    """Pensado para la tarea programada semanal (ver
    .github/workflows/comparacion_semanal.yml): calcula la comparacion de
    metodos y el resumen general de picks en vivo, y manda un mensaje de
    Telegram en espanol interpretando los numeros -- sin usar ningun LLM,
    es pura logica sobre datos ya calculados, igual que el resto del
    proyecto. Si no hay TELEGRAM_TOKEN/NOTIFY_CHAT_IDS configurados,
    notificar_telegram() simplemente no hace nada (no es un error)."""
    c = _calcular_comparacion(conn)

    lineas = ["📊 *Revision semanal: puntos vs EV*\n"]

    if not c["con_metodo"]:
        lineas.append(
            f"Todavia no hay ningun pick resuelto desde que arranco la comparacion "
            f"({c['total_resueltos']} resueltos en total, todos de antes del 2026-09-12). "
            "Vuelve la semana que viene."
        )
        mensaje = "\n".join(lineas)
        print(mensaje)
        notificar_telegram(mensaje)
        return

    def linea_stats(nombre, s):
        if not s:
            return f"*{nombre}*: sin datos todavia"
        margen = f" (±{1.96 * s['se_roi']:.0f} pts de margen)" if s.get("se_roi") is not None else ""
        partidos = f" en {s['partidos']} partidos" if s.get("partidos") else ""
        return f"*{nombre}*: {s['n']} apuestas{partidos}, {s['pct']:.0f}% aciertos, ROI {s['roi']:+.1f}%{margen}"

    # Los dos metodos NO son independientes: lo que cumple PUNTOS casi siempre cumple tambien
    # EV (el de puntos es el mas exigente). Por eso se enseñan tres grupos que no se solapan
    # y se compara "lo mejor" (cumple los dos, o solo puntos) contra "lo que EV añade".
    solo_pp, solo_ev, ambos = c["solo_pp"], c["solo_ev"], c["ambos"]
    lineas.append(linea_stats("Metodo PUNTOS (ventaja>15pp)", c["total_pp"]))
    lineas.append(linea_stats("Metodo EV (EV>10%)", c["total_ev"]))
    if solo_ev:
        lineas.append(linea_stats("Lo que EV añade ademas de PUNTOS", solo_ev))
    lineas.append("")
    # Explicacion en lenguaje llano (pedida por el usuario el 2026-10-20: no se entendia que es "puntos").
    lineas.append(
        "_Que es cada metodo: PUNTOS apuesta solo cuando creemos que algo es 15 puntos mas probable de lo que "
        "cree el mercado (el mas exigente). EV apuesta cuando la ganancia media esperada, con la mejor cuota, "
        "supera el 10% (el mas amplio)."
        + (" Todo lo de PUNTOS esta tambien dentro de EV." if not solo_pp else "")
        + " ROI +10% = por cada euro apostado se recuperan 1,10 euros de media._"
    )
    lineas.append("")

    if c["con_metodo"] < MUESTRA_MINIMA_RECOMENDACION:
        lineas.append(
            f"⚠️ Solo {c['con_metodo']} picks resueltos con los dos metodos calculados "
            f"(minimo para fiarse: {MUESTRA_MINIMA_RECOMENDACION}). Es pronto para sacar "
            "conclusiones -- toca seguir esperando."
        )
    else:
        a, b = c["total_pp"], solo_ev  # grupos disjuntos
        if not a or not b or a.get("se_roi") is None or b.get("se_roi") is None:
            lineas.append("Falta algun grupo con apuestas resueltas para poder compararlos -- toca seguir esperando.")
        else:
            diferencia = a["roi"] - b["roi"]
            error = math.sqrt(a["se_roi"] ** 2 + b["se_roi"] ** 2)
            margen = 1.96 * error
            lineas.append(
                f"Comparacion limpia (PUNTOS frente a lo que solo añade EV): diferencia de ROI {diferencia:+.1f} pts, "
                f"margen de error ±{margen:.0f} pts."
            )
            if abs(diferencia) <= margen or min(a["n"], b["n"]) < MUESTRA_MINIMA_RECOMENDACION:
                lineas.append(
                    "👉 Todavia NO se puede decir que uno vaya mejor: la diferencia cabe dentro del margen de error "
                    "(es ruido con esta muestra). Con cuotas de ~3, hacen falta cientos de apuestas mas."
                )
            elif diferencia > 0:
                lineas.append("👉 PUNTOS va mejor que lo que añade EV, y la diferencia ya supera el margen de error.")
            else:
                lineas.append("👉 Lo que añade EV va mejor que PUNTOS, y la diferencia ya supera el margen de error.")
        lineas.append(
            "_Aviso: el ROI se calcula con la MEJOR cuota entre casas; con la de tu casa sera algo menor. "
            "Varias apuestas son del mismo partido, asi que no son del todo independientes._"
        )

    mensaje = "\n".join(lineas)
    print(mensaje)
    notificar_telegram(mensaje)


def main():
    global MARGEN_SEGURIDAD_PP
    parser = argparse.ArgumentParser(description="Deteccion de picks de valor y backtesting.")
    parser.add_argument("--backtest", action="store_true",
                         help="Modo backtest: mide el rendimiento historico en vez de buscar picks nuevos.")
    parser.add_argument("--verificar", action="store_true",
                         help="Solo verifica los picks en vivo pendientes (ver si ya se jugaron), sin buscar nuevos ni hacer backtest.")
    parser.add_argument("--resumen", action="store_true",
                         help="Muestra el rendimiento acumulado de los picks en vivo ya guardados (aciertos, ROI), sin buscar nuevos.")
    parser.add_argument("--comparar", action="store_true",
                         help="Compara el rendimiento real del metodo de puntos vs el metodo de EV (ver MARGEN_EV), corriendo en paralelo desde 2026-09-12.")
    parser.add_argument("--resumen-semanal", action="store_true",
                         help="Como --comparar, pero ademas manda un mensaje de Telegram interpretando los numeros. Pensado para la tarea programada semanal.")
    parser.add_argument("--margen", type=float, default=None,
                         help=f"Margen de seguridad en puntos porcentuales (por defecto {MARGEN_SEGURIDAD_PP}).")
    args = parser.parse_args()

    if args.margen is not None:
        MARGEN_SEGURIDAD_PP = args.margen

    conn = get_conn()
    try:
        if args.verificar:
            verificados, siguen_pendientes = verificar_picks_pendientes(conn)
            print(f"Verificados {verificados} picks (se jugaron ya). Siguen pendientes: {siguen_pendientes}.")
        elif args.resumen:
            resumen_picks_en_vivo(conn)
        elif args.comparar:
            comparar_metodos_en_vivo(conn)
        elif args.resumen_semanal:
            enviar_resumen_semanal_telegram(conn)
            if metodo_mercado.ENVIAR_AVISOS:
                texto = metodo_mercado.resumen(conn)
                print(texto)
                notificar_telegram(texto)
            texto = calibracion_mercado.mensaje(calibracion_mercado.observaciones(conn))
            print(texto)
            notificar_telegram(texto)
        elif args.backtest:
            modo_backtest(conn)
        else:
            modo_en_vivo(conn)
    finally:
        conn.close()
    if envios_fallidos:
        sys.exit(f"::error::Telegram rechazo {envios_fallidos} envio(s)")


if __name__ == "__main__":
    main()
