"""
Analisis diario de "Ligas con datos" (las 10 ligas de build_database.py).

YA NO HAY BUCLE AQUI (2026-09-25): antes start_scheduler() era un while True
que comprobaba la hora cada 60 s y obligaba a Render a mantener la app
despierta 24/7 -- el cupo gratuito de Render son 750 h/mes POR CUENTA
(compartidas entre BaloncestoGanza, FutGanza y HandGanza) y se agoto a
media semana. Ahora estas funciones las llama run_analisis.py desde GitHub
Actions (analisis_manana.yml y analisis_mediodia.yml):
- 06:00 Madrid ("manana"): la jornada completa (30 h vista) + deteccion de valor.
- 12:30 Madrid ("mediodia"): SOLO actualiza cuotas + deteccion de valor (manda
  unicamente los picks nuevos, deduplicados); no repite el listado.
El bucle tambien disparaba avisos desde fixtures.json, un archivo con 3
partidos de octubre-noviembre de 2025 (feature muerta): eliminado.
"""

import os
import asyncio
import logging
import httpx
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo

from analyzer import analyze_match, analyze_match_with_picks
from bot_handler import send_message, split_message
from database import add_pick, get_pending_picks_to_verify, update_pick_result
from odds_handler import fetch_and_store_odds, guardar_partido_pendiente
import metodo_mercado
import value_bets
from temporadas import extraer_temporada_actual

logger = logging.getLogger(__name__)

# Fallos que no cortan la ejecucion pero deben dejarla en rojo (ver run_analisis.py)
errores: list[str] = []

ALERT_HOURS      = int(os.getenv("ALERT_HOURS", "2"))
CHAT_IDS_ENV     = os.getenv("NOTIFY_CHAT_IDS", "")
APIFOOTBALL_KEY  = os.getenv("APIFOOTBALL_KEY") or os.getenv("API_FOOTBALL_KEY", "")
APIFOOTBALL_URL  = "https://v3.football.api-sports.io"

# ── Candado anti-solapamiento: evita que dos analisis corran a la vez ─────────
_analysis_running = False

# ── Picks diarios (ranking de mayor probabilidad, cualquier mercado) ──────────
MIN_CONFIANZA_PICK   = 70   # % minimo por defecto para que un pick aparezca en el ranking
MAX_PICKS_MOSTRADOS  = 10   # techo de picks a mostrar (si hay menos, se muestran menos)

# btts/over25 usan una calibracion Platt con pendiente baja (ver PLATT_BTTS y
# PLATT_OVER25 en analyzer.py): su probabilidad calibrada casi siempre cae en
# una banda estrecha (~55-65%) incluso cuando el partido es un caso claro, asi
# que con el umbral general de 70% practicamente nunca aparecian en el
# ranking (corners/tarjetas si tienen rango suficiente para superar 70% con
# regularidad en estas ligas). Se les da un umbral mas bajo, propio de su
# rango de calibracion, en vez de bajar la exigencia para todos los mercados.
MIN_CONFIANZA_PICK_POR_MERCADO = {
    "btts": 60,
    "over25": 60,
}

# ── League definitions ─────────────────────────────────────────────────────────

# Estas son las 10 ligas que ya tienen partidos guardados en Supabase
# (las mismas que ingiere build_database.py). IDs de API-Football.
# Son las UNICAS ligas que este scheduler analiza automaticamente.
LIGAS_CON_DATOS = {
    113: "Allsvenskan (Suecia)",
    103: "Eliteserien (Noruega)",
    119: "Superliga (Dinamarca)",
    164: "Úrvalsdeild (Islandia)",
    244: "Veikkausliiga (Finlandia)",
    283: "Liga I (Rumanía)",
    169: "Super League (China)",
    98:  "J1 League (Japón)",
    288: "Premier Soccer League (Sudáfrica)",
    253: "Major League Soccer (EEUU)",
}

# Horarios (hora España) para "Ligas con datos": primera revision y repaso de mediodia
LIGAS_CON_DATOS_SEND_HOUR     = 6    # 06:00 AM Spain
LIGAS_CON_DATOS_SEND_HOUR_2   = 12   # 12:30 PM Spain
LIGAS_CON_DATOS_SEND_MINUTE_2 = 30


def get_notify_chat_ids() -> list[str]:
    if not CHAT_IDS_ENV:
        return []
    return [c.strip() for c in CHAT_IDS_ENV.split(",") if c.strip()]


async def apif_get(endpoint: str, params: dict) -> dict:
    headers = {
        "x-apisports-key": APIFOOTBALL_KEY,
        "x-rapidapi-host": "v3.football.api-sports.io",
    }
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.get(f"{APIFOOTBALL_URL}/{endpoint}", headers=headers, params=params)
            r.raise_for_status()
            return r.json()
    except Exception as e:
        logger.warning(f"apif_get({endpoint}): {e}")
        return {"_error": str(e)}


async def get_todays_fixtures(league_id: int, season: int) -> list[dict]:
    """Get today's fixtures for a league."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    data = await apif_get("fixtures", {
        "league": league_id,
        "season": season,
        "date": today,
    })
    return data.get("response", [])


async def get_current_season(league_id: int, diag: dict) -> int | None:
    """Temporada activa de la liga (ver temporadas.py). None si no se puede
    saber; si es por un error de la API, queda anotado en diag."""
    data = await apif_get("leagues", {"id": league_id, "current": "true"})
    error = data.get("_error") or data.get("errors")
    temporada = None if error else extraer_temporada_actual(data)
    if temporada is None:
        diag[league_id] = {"raw": 0, "error": error or None}
        return None
    return temporada[0]


async def get_upcoming_fixtures(league_id: int, season: int, hours_ahead: int = 30, diag: dict | None = None) -> list[dict]:
    """Partidos de una liga en las proximas `hours_ahead` horas desde ahora
    (30h por defecto).

    Sustituye a get_todays_fixtures() como fuente para el analisis diario.
    El filtro por fecha UTC exacta (date=hoy) dejaba un hueco real con
    ligas de horario nocturno EEUU como MLS: un partido a las 02:00 hora
    Espana no aparecia ni en el analisis de las 12:30 del dia anterior
    (porque esa hora cae en "manana" en UTC) ni en el de las 06:00
    (porque para entonces ya habia empezado). Ver bug de horarios MLS.

    La API de API-Football solo filtra por dia (from/to), no por hora
    exacta, asi que pedimos el rango de dias que cubre la ventana y
    afinamos por hora exacta aqui, quedandonos solo con los partidos
    cuyo kickoff cae entre ahora y ahora+hours_ahead.

    diag (opcional): si se pasa un dict, se rellena con
    diag[league_id] = {"raw": N, "error": mensaje_o_None} para poder
    diagnosticar directamente en el mensaje de Telegram si un dia no
    aparecen partidos (sin depender de bucear en los logs de Render).
    """
    now = datetime.now(timezone.utc)
    window_end = now + timedelta(hours=hours_ahead)
    data = await apif_get("fixtures", {
        "league": league_id,
        "season": season,
        "from": now.strftime("%Y-%m-%d"),
        "to": window_end.strftime("%Y-%m-%d"),
    })
    response = data.get("response", [])
    if diag is not None:
        # API-Football, al agotar la cuota diaria, no da un error HTTP: responde
        # 200 OK con "results": 0 y un aviso dentro de su propio campo "errors"
        # (p.ej. {"requests": "You have reached the request limit..."}). Sin
        # esto, apif_get lo ve como una respuesta valida y vacia, indistinguible
        # de "no hay partidos de verdad" (bug reportado: /picks decia "no hay
        # partidos" en las 10 ligas a la vez sin ningun error visible).
        soft_errors = data.get("errors")
        diag[league_id] = {
            "raw": len(response),
            "error": data.get("_error") or (soft_errors if soft_errors else None),
        }

    filtered = []
    for fix in response:
        kickoff = fix.get("fixture", {}).get("date")
        if not kickoff:
            continue
        try:
            kickoff_dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
        except Exception:
            continue
        if now <= kickoff_dt <= window_end:
            filtered.append(fix)
    return filtered


def format_picks_message(all_picks: list[dict], region_name: str) -> str:
    """Construye el mensaje de ranking de picks del dia: los que superen su
    umbral minimo de confianza (MIN_CONFIANZA_PICK_POR_MERCADO si el mercado
    tiene uno propio, si no MIN_CONFIANZA_PICK), ordenados de mayor a menor
    probabilidad, con un maximo de MAX_PICKS_MOSTRADOS."""
    filtrados = [
        p for p in all_picks
        if p["probability"] >= MIN_CONFIANZA_PICK_POR_MERCADO.get(p["id"], MIN_CONFIANZA_PICK)
    ]

    if not filtrados:
        return (
            f"🎯 *TOP PICKS DEL DÍA — {region_name.upper()}*\n"
            f"_Ningún pick superó el {MIN_CONFIANZA_PICK}% de confianza hoy._"
        )

    filtrados.sort(key=lambda p: p["probability"], reverse=True)
    top = filtrados[:MAX_PICKS_MOSTRADOS]

    lines = [f"🎯 *TOP PICKS DEL DÍA — {region_name.upper()}* ({len(top)})\n"]
    for i, p in enumerate(top, 1):
        muestra = f" _(muestra: {p['sample']})_" if p.get("sample") else ""
        lines.append(
            f"{i}. *{p['home']} vs {p['away']}* ({p['league']})\n"
            f"   {p['label']}: *{p['probability']}%*{muestra}\n"
            f"   💡 {p['reason']}"
        )
    return "\n\n".join(lines)


# ── Verificacion automatica de picks (backtesting) ─────────────────────────────

# Solo estas condiciones describen un resultado DE ESTE partido concreto y por
# tanto se pueden verificar contra el marcador final. Las demas (forma
# reciente, invicto, H2H...) describen datos PREVIOS al partido, no algo que
# "acierte o falle" con el resultado de hoy, asi que se excluyen de las
# estadisticas de precision (se marcan como 'no_verificable').
VERIFIABLE_CONDITIONS = {"btts", "over25", "over15", "home_goals", "away_goals"}


def _evaluate_condition(condicion_id: str, home_goals: int, away_goals: int) -> bool | None:
    """Compara la condicion contra el marcador final real. Devuelve True
    (acierto), False (fallo) o None si la condicion no es evaluable asi."""
    if condicion_id == "btts":
        return home_goals > 0 and away_goals > 0
    if condicion_id == "over25":
        return (home_goals + away_goals) > 2.5
    if condicion_id == "over15":
        return (home_goals + away_goals) > 1.5
    if condicion_id == "home_goals":
        return home_goals > 1.5
    if condicion_id == "away_goals":
        return away_goals > 1.5
    return None


async def verify_pending_picks():
    """Revisa los picks pendientes cuyo partido ya deberia haber acabado
    (kickoff + 3h de margen) contra el resultado real en API-Football, y
    actualiza hit/miss en la base de datos. Se llama al principio de cada
    ejecucion programada para ir poniendose al dia."""
    try:
        pendientes = get_pending_picks_to_verify(older_than_hours=3)
    except Exception as e:
        logger.error(f"verify_pending_picks: error leyendo pendientes: {e}")
        return

    if not pendientes:
        return

    fixture_ids = {p["fixture_id"] for p in pendientes if p["fixture_id"]}
    resultados_por_fixture: dict[str, tuple[int, int]] = {}
    for fid in fixture_ids:
        data = await apif_get("fixtures", {"id": fid})
        response = data.get("response", [])
        if not response:
            continue
        fixture_data = response[0]
        status = fixture_data.get("fixture", {}).get("status", {}).get("short")
        if status != "FT":
            continue  # aun no ha terminado (aplazado, en curso...) - lo dejamos pendiente
        gh = fixture_data.get("goals", {}).get("home")
        ga = fixture_data.get("goals", {}).get("away")
        if gh is None or ga is None:
            continue
        resultados_por_fixture[str(fid)] = (gh, ga)
        await asyncio.sleep(0.3)

    revisados = 0
    for p in pendientes:
        resultado_partido = resultados_por_fixture.get(str(p["fixture_id"]))
        if resultado_partido is None:
            continue
        gh, ga = resultado_partido
        try:
            if p["condicion_id"] not in VERIFIABLE_CONDITIONS:
                update_pick_result(p["id"], "no_verificable")
            else:
                acierto = _evaluate_condition(p["condicion_id"], gh, ga)
                update_pick_result(p["id"], "hit" if acierto else "miss")
            revisados += 1
        except Exception as e:
            logger.error(f"verify_pending_picks: error actualizando pick {p['id']}: {e}")

    logger.info(f"verify_pending_picks: {revisados}/{len(pendientes)} picks pendientes revisados "
                f"({len(resultados_por_fixture)} partidos con resultado final disponible)")


async def send_daily_analysis(leagues: dict, region_name: str, region_emoji: str, solo_cuotas: bool = False):
    """Punto de entrada publico: evita que dos analisis se ejecuten en paralelo
    (ej. un /picks manual mientras ya esta corriendo el analisis programado, o
    un reintento duplicado de Telegram). Si ya hay uno en curso, avisa y sale."""
    global _analysis_running
    if _analysis_running:
        logger.warning(f"send_daily_analysis({region_name}) omitido: ya hay un analisis en curso.")
        for chat_id in get_notify_chat_ids():
            await send_message(chat_id,
                "⏳ Ya hay un análisis en curso ahora mismo. Espera a que termine antes de lanzar otro."
            )
        return
    _analysis_running = True
    try:
        await _send_daily_analysis_impl(leagues, region_name, region_emoji, solo_cuotas=solo_cuotas)
    finally:
        _analysis_running = False


async def _send_daily_analysis_impl(leagues: dict, region_name: str, region_emoji: str, solo_cuotas: bool = False):
    """Generic daily analysis sender for any set of leagues.

    solo_cuotas=True (repaso de mediodia): hace TODO lo que prepara el terreno
    -- verifica picks pendientes, guarda los partidos pendientes y captura sus
    cuotas -- pero NO manda el listado de partidos ni genera el analisis de
    cada uno (que es lo que gasta llamadas a Claude y repetia casi el mismo
    mensaje de la manana). Asi la jornada se ve UNA vez al dia y el repaso solo
    aporta cuotas nuevas, de las que luego sale la deteccion de valor."""
    chat_ids = get_notify_chat_ids()
    if not chat_ids:
        logger.warning("No NOTIFY_CHAT_IDS configured.")
        return

    await verify_pending_picks()

    all_fixtures = []
    diag: dict = {}
    cuotas_fallidas = 0

    logger.info(f"Fetching {region_name} fixtures for {datetime.now(timezone.utc).strftime('%Y-%m-%d')}...")

    for league_id, league_name in leagues.items():
        season = await get_current_season(league_id, diag)
        if season is None:
            continue
        fixtures = await get_upcoming_fixtures(league_id, season, diag=diag)
        for fix in fixtures:
            home = fix["teams"]["home"]["name"]
            away = fix["teams"]["away"]["name"]
            kickoff = fix["fixture"]["date"]
            fixture_id = fix["fixture"]["id"]

            # Descarta partidos cuyo kickoff ya paso respecto al momento en
            # que corre este analisis. Sin este filtro, un partido de la
            # noche anterior en EEUU (ej. MLS) puede caer dentro del "dia
            # UTC" de hoy pero ya estar en curso o terminado cuando el
            # scheduler corre a las 06:00 hora Espana (bug de horarios MLS).
            try:
                kickoff_dt = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
            except Exception:
                kickoff_dt = None
            if kickoff_dt is not None and kickoff_dt <= datetime.now(timezone.utc):
                logger.info(f"Omitiendo {home} vs {away} ({league_name}): kickoff {kickoff} ya paso.")
                continue

            all_fixtures.append({
                "home": home,
                "away": away,
                "league": league_name,
                "kickoff": kickoff,
                "fixture_id": fixture_id,
            })
            # Guarda el partido en "partidos" ANTES de jugarse (sin
            # resultado todavia) -- necesario para que value_bets.py
            # (modo en vivo) pueda encontrarlo mas tarde y detectar valor
            # en tiempo real. Es seguro: nunca sobrescribe datos si el
            # partido ya existiera por otro motivo (ver ON CONFLICT DO
            # NOTHING dentro de guardar_partido_pendiente).
            if kickoff_dt is not None:
                guardar_partido_pendiente(fixture_id, league_id, kickoff_dt, home, away)
            if await fetch_and_store_odds(fixture_id, league_id) is None:
                cuotas_fallidas += 1
        await asyncio.sleep(0.5)

    fallidas = [leagues[i] for i, info in diag.items() if info.get("error")]
    if fallidas and len(fallidas) == len(leagues):
        detalle = str(next(iter(diag.values()))["error"])[:150]
        for chat_id in chat_ids:
            await send_message(chat_id,
                f"⚠️ {region_name}: API-Football ha fallado en todas las ligas.\n{detalle}"
            )
        # Excepcion para que run_analisis libere la reserva y se reintente
        raise RuntimeError(f"API-Football ha fallado en todas las ligas: {detalle}")
    if fallidas:
        errores.append(f"API-Football fallo en: {', '.join(fallidas)}")
    if cuotas_fallidas:
        errores.append(f"No se pudieron descargar las cuotas de {cuotas_fallidas} partido(s)")

    # Aqui y no al final: con las cuotas recien capturadas
    await _ejecutar_metodo_mercado()

    if solo_cuotas:
        logger.info(
            f"{region_name}: {len(all_fixtures)} partidos con cuotas actualizadas "
            f"(modo solo_cuotas: no se envia listado ni analisis)."
        )
        return

    if not all_fixtures:
        logger.info(f"No {region_name} fixtures today.")
        diag_lines = []
        for league_id, league_name in leagues.items():
            info = diag.get(league_id, {})
            if info.get("error"):
                diag_lines.append(f"- {league_name}: ERROR ({str(info['error'])[:80]})")
            else:
                diag_lines.append(f"- {league_name}: {info.get('raw', '?')} partidos en bruto de la API")
        diag_text = "\n".join(diag_lines)
        for chat_id in chat_ids:
            await send_message(chat_id,
                f"{region_emoji} *Análisis diario — {region_name}*\n"
                f"_No hay partidos programados hoy._\n\n"
                f"🔧 _Diagnóstico (por si esto no cuadra con lo que esperabas):_\n"
                f"{diag_text}"
            )
        return

    today_str = datetime.now(timezone.utc).strftime("%d/%m/%Y")
    header = (
        f"{region_emoji} *ANÁLISIS DIARIO — {region_name.upper()}*\n"
        f"📅 {today_str} · {len(all_fixtures)} partido{'s' if len(all_fixtures) != 1 else ''}\n\n"
        f"_Generando análisis... puede tardar unos minutos._"
    )
    for chat_id in chat_ids:
        await send_message(chat_id, header)

    all_picks: list[dict] = []

    for i, fix in enumerate(all_fixtures, 1):
        home       = fix["home"]
        away       = fix["away"]
        league     = fix["league"]
        kickoff    = fix["kickoff"]
        fixture_id = fix["fixture_id"]

        try:
            ko = datetime.fromisoformat(kickoff.replace("Z", "+00:00"))
            spain_ko = ko.astimezone(ZoneInfo("Europe/Madrid"))
            ko_str = spain_ko.strftime("%H:%M")
            ko_date_str = spain_ko.strftime("%d/%m/%Y")
        except Exception:
            ko_str = "?"
            ko_date_str = None

        logger.info(f"Analyzing [{i}/{len(all_fixtures)}]: {home} vs {away} ({league})")

        try:
            report, picks = await analyze_match_with_picks(home, away, match_date=ko_date_str)
            fecha_line = f" ({ko_date_str})" if ko_date_str else ""
            prefix = f"🏆 *{league}* · ⏰ {ko_str}h{fecha_line}\n\n"
            full_report = prefix + report
            for chat_id in chat_ids:
                for chunk in split_message(full_report):
                    await send_message(chat_id, chunk)
                    await asyncio.sleep(0.3)

            for p in picks:
                all_picks.append({**p, "home": home, "away": away, "league": league})
                try:
                    add_pick(
                        fecha=datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        liga=league, equipo_local=home, equipo_visitante=away,
                        fixture_id=fixture_id, kickoff=kickoff,
                        condicion_id=p["id"], condicion_label=p["label"],
                        probabilidad=p["probability"], muestra=p.get("sample"),
                    )
                except Exception as e:
                    logger.error(f"No se pudo guardar el pick en la BD ({home} vs {away}, {p['id']}): {e}")
        except Exception as e:
            logger.error(f"Error analyzing {home} vs {away}: {e}")
            for chat_id in chat_ids:
                await send_message(chat_id,
                    f"❌ Error analizando *{home} vs {away}* ({league})"
                )

        await asyncio.sleep(3)

    for chat_id in chat_ids:
        await send_message(chat_id,
            f"✅ *{region_name} — Análisis completado*\n"
            f"_{len(all_fixtures)} partidos procesados · Usa /stats para tu seguimiento_"
        )

    picks_message = format_picks_message(all_picks, region_name)
    for chat_id in chat_ids:
        for chunk in split_message(picks_message):
            await send_message(chat_id, chunk)
            await asyncio.sleep(0.3)


async def send_daily_ligas_con_datos_analysis():
    await send_daily_analysis(LIGAS_CON_DATOS, "Ligas con datos", "📊")
    await _ejecutar_deteccion_de_valor()


async def send_daily_ligas_con_datos_analysis_mediodia():
    """Repaso de mediodia: solo actualiza cuotas y detecta valor (que manda,
    ella sola y deduplicada, los picks NUEVOS). No repite el listado de la
    jornada: ver solo_cuotas en _send_daily_analysis_impl."""
    await send_daily_analysis(LIGAS_CON_DATOS, "Ligas con datos (repaso mediodía)", "📊", solo_cuotas=True)
    await _ejecutar_deteccion_de_valor()


async def _ejecutar_metodo_mercado():
    """Alertas en prueba del metodo mercado (ver metodo_mercado.py)."""
    def _run():
        conn = metodo_mercado.get_conn()
        try:
            avisos = metodo_mercado.detectar(conn)
        finally:
            conn.close()
        fallidos = metodo_mercado.enviar_avisos(avisos) if metodo_mercado.ENVIAR_AVISOS else 0
        if fallidos:
            errores.append(f"Telegram rechazo {fallidos} alerta(s) del metodo mercado")

    try:
        await asyncio.to_thread(_run)
    except Exception as e:
        logger.error(f"Error en el metodo mercado: {e}")
        errores.append(f"Fallo el metodo mercado: {e}")


async def _ejecutar_deteccion_de_valor():
    """Corre value_bets.py justo despues de cada ciclo, para no esperar al
    cron de value_bets_diario.yml (que llega con horas de retraso y queda como
    red de seguridad; la deduplicacion evita avisos repetidos).

    value_bets.py es sincrono (psycopg2), por eso va en un hilo aparte."""
    def _run():
        conn = value_bets.get_conn()
        try:
            value_bets.modo_en_vivo(conn)  # ya verifica pendientes como primer paso
        finally:
            conn.close()

    try:
        await asyncio.to_thread(_run)
    except Exception as e:
        logger.error(f"Error ejecutando deteccion de valor tras el analisis: {e}")
        # No se relanza: el analisis ya se envio y reintentar lo duplicaria
        errores.append(f"Fallo la deteccion de valor: {e}")
