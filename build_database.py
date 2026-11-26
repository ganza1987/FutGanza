"""
build_database.py

Este script hace 3 cosas, en orden:
1. Se conecta a tu base de datos en Supabase.
2. Se conecta a la API de API-Football.
3. Para cada liga que le digas (Suecia y Noruega), descarga los partidos
   ya jugados y sus estadisticas (corners, tarjetas, tiros, goles) y los
   guarda en la tabla "partidos" de Supabase.

Si vuelves a correr el script varias veces, no duplica partidos: actualiza
los que ya existen y anade solo los nuevos.

COMO SE USA (resumen, mas abajo esta la guia paso a paso completa):
    python build_database.py

Necesitas tener configuradas 2 variables de entorno antes de correrlo:
    DATABASE_URL       -> la cadena de conexion de Supabase (pooler, puerto 6543)
    API_FOOTBALL_KEY   -> tu clave de API-Football
"""

import os
import time
import sys
from datetime import date
import requests
import psycopg2

from temporadas import extraer_temporada_actual

# ---------------------------------------------------------------------------
# CONFIGURACION: aqui defines que ligas y que temporada quieres descargar
# ---------------------------------------------------------------------------

LIGAS = [
    {"api_league_id": 113, "nombre": "Allsvenskan", "pais": "Suecia"},
    {"api_league_id": 103, "nombre": "Eliteserien", "pais": "Noruega"},
    {"api_league_id": 119, "nombre": "Superliga", "pais": "Dinamarca"},
    {"api_league_id": 164, "nombre": "Urvalsdeild", "pais": "Islandia"},
    {"api_league_id": 244, "nombre": "Veikkausliiga", "pais": "Finlandia"},
    {"api_league_id": 283, "nombre": "Liga I", "pais": "Rumania"},
    {"api_league_id": 169, "nombre": "Super League", "pais": "China"},
    {"api_league_id": 98, "nombre": "J1 League", "pais": "Japon"},
    {"api_league_id": 288, "nombre": "Premier Soccer League", "pais": "Sudafrica"},
    {"api_league_id": 253, "nombre": "Major League Soccer", "pais": "EEUU"},
]

# La temporada de cada liga se pregunta a la API (ver temporadas.py). Durante
# estos dias tras arrancar una temporada nueva se repasa tambien la anterior,
# para no perder sus ultimos resultados.
DIAS_REPASO_TEMPORADA_ANTERIOR = 60

API_BASE_URL = "https://v3.football.api-sports.io"

# Cuantos segundos esperar entre llamadas a la API para no pasarte del limite
PAUSA_ENTRE_LLAMADAS = 1.0


# ---------------------------------------------------------------------------
# CONEXION A SUPABASE
# ---------------------------------------------------------------------------

def conectar_db():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        print("ERROR: no encuentro la variable de entorno DATABASE_URL.")
        print("Revisa el paso 3 de la guia antes de continuar.")
        sys.exit(1)
    return psycopg2.connect(database_url)


def crear_tablas_si_no_existen(conn):
    with conn.cursor() as cur:
        cur.execute("""
            CREATE TABLE IF NOT EXISTS ligas (
                id SERIAL PRIMARY KEY,
                api_league_id INT UNIQUE NOT NULL,
                nombre TEXT NOT NULL,
                pais TEXT
            );
        """)
        cur.execute("""
            CREATE TABLE IF NOT EXISTS partidos (
                id SERIAL PRIMARY KEY,
                api_fixture_id INT UNIQUE NOT NULL,
                liga_id INT REFERENCES ligas(id),
                fecha TIMESTAMP,
                equipo_local TEXT,
                equipo_visitante TEXT,
                goles_local INT,
                goles_visitante INT,
                corners_local INT,
                corners_visitante INT,
                tarjetas_amarillas_local INT,
                tarjetas_amarillas_visitante INT,
                tarjetas_rojas_local INT,
                tarjetas_rojas_visitante INT,
                tiros_totales_local INT,
                tiros_totales_visitante INT,
                tiros_puerta_local INT,
                tiros_puerta_visitante INT
            );
        """)
    conn.commit()
    print("Tablas listas (creadas si no existian).")


def guardar_liga_si_no_existe(conn, liga):
    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO ligas (api_league_id, nombre, pais)
            VALUES (%s, %s, %s)
            ON CONFLICT (api_league_id) DO NOTHING
            RETURNING id;
        """, (liga["api_league_id"], liga["nombre"], liga["pais"]))
        fila = cur.fetchone()
        if fila is None:
            # ya existia, la buscamos
            cur.execute("SELECT id FROM ligas WHERE api_league_id = %s", (liga["api_league_id"],))
            fila = cur.fetchone()
    conn.commit()
    return fila[0]


# ---------------------------------------------------------------------------
# LLAMADAS A LA API-FOOTBALL
# ---------------------------------------------------------------------------

def cabeceras_api():
    api_key = os.environ.get("API_FOOTBALL_KEY")
    if not api_key:
        print("ERROR: no encuentro la variable de entorno API_FOOTBALL_KEY.")
        sys.exit(1)
    return {"x-apisports-key": api_key}


def pedir_api(endpoint, params):
    """GET a API-Football que tambien falla con los errores "blandos": clave
    invalida o cuota agotada llegan como 200 OK con la respuesta vacia y el
    aviso en "errors". Tratarlos como vacio guardaba estadisticas a 0 encima de
    las buenas."""
    resp = requests.get(f"{API_BASE_URL}/{endpoint}", headers=cabeceras_api(), params=params, timeout=30)
    resp.raise_for_status()
    data = resp.json()
    if data.get("errors"):
        raise requests.exceptions.RequestException(f"API-Football: {data['errors']}")
    return data


def obtener_temporada_actual(league_id):
    return extraer_temporada_actual(pedir_api("leagues", {"id": league_id, "current": "true"}))


def obtener_partidos_finalizados(league_id, season):
    """Devuelve la lista de partidos ya jugados (status FT) de una liga/temporada."""
    return pedir_api("fixtures", {"league": league_id, "season": season, "status": "FT"}).get("response", [])


def ids_con_resultado(conn, fixture_ids):
    with conn.cursor() as cur:
        cur.execute(
            "SELECT api_fixture_id FROM partidos WHERE api_fixture_id = ANY(%s) AND goles_local IS NOT NULL",
            (list(fixture_ids),),
        )
        return {fila[0] for fila in cur.fetchall()}


def partidos_a_ingerir(conn, league_id):
    """Partidos finalizados de la temporada actual y, si acaba de empezar,
    tambien los de la anterior que aun no tengan resultado guardado."""
    temporada = obtener_temporada_actual(league_id)
    if temporada is None:
        print("La API no marca ninguna temporada activa para esta liga.")
        return []
    year, inicio = temporada
    print(f"Temporada activa: {year}")
    partidos = obtener_partidos_finalizados(league_id, year)
    if inicio and (date.today() - inicio).days <= DIAS_REPASO_TEMPORADA_ANTERIOR:
        anteriores = obtener_partidos_finalizados(league_id, year - 1)
        ya = ids_con_resultado(conn, [f["fixture"]["id"] for f in anteriores])
        partidos = [f for f in anteriores if f["fixture"]["id"] not in ya] + partidos
    return partidos


def obtener_estadisticas_partido(fixture_id, intentos=3):
    """
    Devuelve las estadisticas (corners, tarjetas, tiros) de un partido, o None
    si la API sigue fallando tras `intentos` intentos. Antes un solo error 500 de
    la API en UN partido (visto el 10, 16 y 18 de octubre de 2026) tiraba toda la
    ingesta y dejaba sin guardar el resto de partidos y ligas.
    """
    for intento in range(1, intentos + 1):
        try:
            return pedir_api("fixtures/statistics", {"fixture": fixture_id}).get("response", [])
        except requests.exceptions.RequestException as e:
            print(f"    (intento {intento}/{intentos} fallido para el partido {fixture_id}: {e})")
            if intento < intentos:
                time.sleep(2 * intento)
    return None


def extraer_valor_stat(stats_equipo, nombre_stat):
    """Busca un valor concreto (ej. 'Corner Kicks') dentro de las stats de un equipo."""
    for item in stats_equipo.get("statistics", []):
        if item.get("type") == nombre_stat:
            valor = item.get("value")
            if valor is None:
                return 0
            if isinstance(valor, str) and valor.endswith("%"):
                return int(valor.replace("%", ""))
            return int(valor)
    return 0


# ---------------------------------------------------------------------------
# GUARDAR UN PARTIDO EN LA BASE DE DATOS
# ---------------------------------------------------------------------------

def guardar_partido(conn, liga_id, fixture, stats_response):
    fixture_id = fixture["fixture"]["id"]
    fecha = fixture["fixture"]["date"]
    equipo_local = fixture["teams"]["home"]["name"]
    equipo_visitante = fixture["teams"]["away"]["name"]
    goles_local = fixture["goals"]["home"]
    goles_visitante = fixture["goals"]["away"]

    corners_local = corners_visitante = 0
    tarjetas_am_local = tarjetas_am_visitante = 0
    tarjetas_rj_local = tarjetas_rj_visitante = 0
    tiros_tot_local = tiros_tot_visitante = 0
    tiros_puerta_local = tiros_puerta_visitante = 0

    if len(stats_response) == 2:
        stats_local = stats_response[0]
        stats_visitante = stats_response[1]

        corners_local = extraer_valor_stat(stats_local, "Corner Kicks")
        corners_visitante = extraer_valor_stat(stats_visitante, "Corner Kicks")

        tarjetas_am_local = extraer_valor_stat(stats_local, "Yellow Cards")
        tarjetas_am_visitante = extraer_valor_stat(stats_visitante, "Yellow Cards")

        tarjetas_rj_local = extraer_valor_stat(stats_local, "Red Cards")
        tarjetas_rj_visitante = extraer_valor_stat(stats_visitante, "Red Cards")

        tiros_tot_local = extraer_valor_stat(stats_local, "Total Shots")
        tiros_tot_visitante = extraer_valor_stat(stats_visitante, "Total Shots")

        tiros_puerta_local = extraer_valor_stat(stats_local, "Shots on Goal")
        tiros_puerta_visitante = extraer_valor_stat(stats_visitante, "Shots on Goal")

    with conn.cursor() as cur:
        cur.execute("""
            INSERT INTO partidos (
                api_fixture_id, liga_id, fecha, equipo_local, equipo_visitante,
                goles_local, goles_visitante,
                corners_local, corners_visitante,
                tarjetas_amarillas_local, tarjetas_amarillas_visitante,
                tarjetas_rojas_local, tarjetas_rojas_visitante,
                tiros_totales_local, tiros_totales_visitante,
                tiros_puerta_local, tiros_puerta_visitante
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s, %s,
                %s, %s,
                %s, %s,
                %s, %s,
                %s, %s,
                %s, %s
            )
            ON CONFLICT (api_fixture_id) DO UPDATE SET
                goles_local = EXCLUDED.goles_local,
                goles_visitante = EXCLUDED.goles_visitante,
                corners_local = EXCLUDED.corners_local,
                corners_visitante = EXCLUDED.corners_visitante,
                tarjetas_amarillas_local = EXCLUDED.tarjetas_amarillas_local,
                tarjetas_amarillas_visitante = EXCLUDED.tarjetas_amarillas_visitante,
                tarjetas_rojas_local = EXCLUDED.tarjetas_rojas_local,
                tarjetas_rojas_visitante = EXCLUDED.tarjetas_rojas_visitante,
                tiros_totales_local = EXCLUDED.tiros_totales_local,
                tiros_totales_visitante = EXCLUDED.tiros_totales_visitante,
                tiros_puerta_local = EXCLUDED.tiros_puerta_local,
                tiros_puerta_visitante = EXCLUDED.tiros_puerta_visitante;
        """, (
            fixture_id, liga_id, fecha, equipo_local, equipo_visitante,
            goles_local, goles_visitante,
            corners_local, corners_visitante,
            tarjetas_am_local, tarjetas_am_visitante,
            tarjetas_rj_local, tarjetas_rj_visitante,
            tiros_tot_local, tiros_tot_visitante,
            tiros_puerta_local, tiros_puerta_visitante,
        ))
    conn.commit()


# ---------------------------------------------------------------------------
# PROGRAMA PRINCIPAL
# ---------------------------------------------------------------------------

def main():
    print("Conectando a Supabase...")
    conn = conectar_db()
    crear_tablas_si_no_existen(conn)

    total_guardados = 0
    saltados = 0
    ligas_fallidas = []

    for liga in LIGAS:
        print(f"\n--- Procesando {liga['nombre']} ({liga['pais']}) ---")
        liga_id = guardar_liga_si_no_existe(conn, liga)

        print("Pidiendo partidos finalizados a API-Football...")
        try:
            partidos = partidos_a_ingerir(conn, liga["api_league_id"])
        except requests.exceptions.RequestException as e:
            print(f"::warning::{liga['nombre']}: no se pudieron pedir los partidos ({e}); se salta la liga.")
            ligas_fallidas.append(liga["nombre"])
            continue
        print(f"Encontrados {len(partidos)} partidos finalizados.")

        for i, fixture in enumerate(partidos, start=1):
            fixture_id = fixture["fixture"]["id"]
            local = fixture["teams"]["home"]["name"]
            visitante = fixture["teams"]["away"]["name"]
            print(f"  [{i}/{len(partidos)}] {local} vs {visitante} (fixture {fixture_id})")

            stats = obtener_estadisticas_partido(fixture_id)
            if stats is None:
                # No se guarda nada de este partido (ni con estadisticas a 0): la
                # proxima ingesta lo reintenta, y si ya estaba guardado no se pisa.
                saltados += 1
                continue
            guardar_partido(conn, liga_id, fixture, stats)
            total_guardados += 1

            time.sleep(PAUSA_ENTRE_LLAMADAS)

    conn.close()
    print(f"\nListo. Se guardaron/actualizaron {total_guardados} partidos en total.")
    if saltados or ligas_fallidas:
        print(
            f"::warning::Ingesta incompleta: {saltados} partido(s) saltados por errores de la API"
            + (f" y ligas sin procesar: {', '.join(ligas_fallidas)}" if ligas_fallidas else "")
            + ". Se reintentan en la siguiente ejecucion."
        )
    if len(ligas_fallidas) == len(LIGAS):
        print("::error::Ninguna liga se pudo procesar (revisa la clave y la cuota de API-Football).")
        sys.exit(1)


if __name__ == "__main__":
    main()
