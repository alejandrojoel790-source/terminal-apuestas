import os
import re
import time
import unicodedata
from pathlib import Path
from datetime import datetime, timezone
from urllib.parse import quote, quote_plus

import pandas as pd
import requests

# ============================================================
# SISTEMA MOLINA - ACTUALIZACION DE RESULTADOS
# ============================================================

BASE_URL = "https://api.isportsapi.com"
DATA_DIR = Path(__file__).resolve().parent / "Data"
FECHA_INICIO = pd.Timestamp("2023-01-01")

COLUMNAS = [
    "Date", "Home", "Away", "HG", "AG",
    "League", "Season", "Country", "Round",
    "Status", "SourceLeagueName",
    "SourceLeagueId", "MatchId"
]

OBLIGATORIAS = ["Date", "Home", "Away", "HG", "AG"]

LIGAS = {
    "BL1": (
        "Bundesliga",
        "BL1_2026.csv",
        "Germany",
        {
            "german bundesliga",
            "germany bundesliga",
            "bundesliga",
            "ger d1"
        }
    ),
    "ELC": (
        "Championship",
        "ELC_2026.csv",
        "England",
        {
            "english football league championship",
            "england championship",
            "english championship",
            "english league championship",
            "efl championship",
            "eng lch",
            "eng ch",
            "eng lc"
        }
    ),
    "LMX": (
        "Liga MX",
        "LMX_2026.csv",
        "Mexico",
        {
            "mexico liga mx",
            "mexican liga mx",
            "liga mx",
            "mexico primera division",
            "mexican primera division",
            "mexico primera division liga mx",
            "mex d1",
            "mex pr"
        }
    ),
}


# ============================================================
# NORMALIZACION DE DATOS
# ============================================================

def normalizar(texto):
    texto = unicodedata.normalize(
        "NFKD", str(texto)
    ).encode("ascii", "ignore").decode()

    return re.sub(
        r"[^a-z0-9]+", " ", texto.lower()
    ).strip()


def es_femenil(texto):
    return bool(
        re.search(
            r"\b(women|woman|female|femenil|femenina|femenino|ladies|girls)\b",
            normalizar(texto)
        )
    )


# ============================================================
# CONEXION SEGURA CON iSPORTS
# ============================================================

def api_get(path, params=None):

    clave = os.environ.get(
        "ISPORTS_API_KEY", ""
    ).strip()

    if not clave:
        raise RuntimeError(
            "Falta ISPORTS_API_KEY en las variables de entorno."
        )

    params = dict(params or {}, api_key=clave)

    def seguro(valor):
        texto = str(valor)

        for secreto in {
            clave,
            quote(clave, safe=""),
            quote_plus(clave)
        }:
            texto = texto.replace(secreto, "[OCULTO]")

        return " ".join(texto.split())[:300]

    try:
        response = requests.get(
            BASE_URL + path,
            params=params,
            timeout=40,
            allow_redirects=False
        )

    except requests.RequestException as exc:
        raise RuntimeError(
            f"Error de conexion con iSports "
            f"({type(exc).__name__})."
        ) from None

    try:
        payload = response.json()

    except ValueError:
        raise RuntimeError(
            f"iSports HTTP {response.status_code}: "
            "respuesta no JSON."
        ) from None

    if not isinstance(payload, dict):
        raise RuntimeError(
            f"iSports HTTP {response.status_code}: "
            "formato JSON inesperado."
        )

    codigo = seguro(
        payload.get("code", "ausente")
    )

    mensaje = seguro(
        payload.get("message")
        or payload.get("msg")
        or "Sin mensaje del proveedor"
    )

    if (
        response.status_code != 200
        or payload.get("code") not in (0, "0")
    ):
        raise RuntimeError(
            f"iSports HTTP {response.status_code} | "
            f"Codigo API: {codigo} | "
            f"Mensaje: {mensaje}"
        )

    contenido = payload.get("data")

    if isinstance(contenido, list):
        return contenido

    if isinstance(contenido, dict):
        listas = [
            valor for valor in contenido.values()
            if isinstance(valor, list)
        ]

        if len(listas) == 1:
            return listas[0]

    raise RuntimeError(
        "Formato de datos inesperado de iSports."
    )


# ============================================================
# CARGAR HISTORIAL EXISTENTE
# ============================================================

def leer_historial(ruta):

    if not ruta.exists():
        return pd.DataFrame(columns=COLUMNAS)

    df = pd.read_csv(
        ruta,
        dtype={
            "SourceLeagueId": "string",
            "MatchId": "string"
        }
    )

    if not set(OBLIGATORIAS).issubset(df.columns):
        raise RuntimeError(
            f"CSV existente invalido: {ruta.name}. "
            "No se modificara."
        )

    return df


# ============================================================
# IDENTIFICAR LIGAS
# ============================================================

def detectar_liga(codigo, catalogo, anterior):

    nombre, _, _, aliases = LIGAS[codigo]

    manual = os.environ.get(
        f"ISPORTS_LEAGUE_ID_{codigo}", ""
    ).strip()

    ids_anteriores = set()

    if "SourceLeagueId" in anterior:
        ids_anteriores = {
            str(x).strip()
            for x in anterior["SourceLeagueId"].dropna()
            if str(x).strip()
        }

    candidatos = {}

    for item in catalogo:

        if not isinstance(item, dict):
            continue

        league_id = str(
            item.get("leagueId")
            or item.get("id")
            or ""
        )

        nombres = [
            item.get(k, "")
            for k in (
                "name",
                "shortName",
                "leagueName",
                "leagueShortName"
            )
        ]

        if not league_id:
            continue

        if es_femenil(" ".join(map(str, nombres))):
            continue

        if manual and league_id == manual:
            return league_id

        if any(
            normalizar(n) in aliases
            for n in nombres
        ):
            candidatos[league_id] = nombres

    if manual:
        raise RuntimeError(
            f"El ID manual de {nombre} no aparece "
            "en el catalogo valido."
        )

    comunes = ids_anteriores.intersection(candidatos)

    if len(comunes) == 1:
        return next(iter(comunes))

    if len(candidatos) == 1:
        return next(iter(candidatos))

    print(
        f"Candidatos exactos de {nombre}: "
        f"{candidatos}"
    )

    raise RuntimeError(
        f"No se pudo identificar {nombre} "
        f"sin ambiguedad. Configura "
        f"ISPORTS_LEAGUE_ID_{codigo}."
    )


# ============================================================
# CONVERSION DE FECHAS Y MARCADORES
# ============================================================

def timestamp_a_fecha(valor):

    try:
        ts = int(valor)

        if ts > 10_000_000_000:
            ts //= 1000

        return datetime.fromtimestamp(
            ts,
            tz=timezone.utc
        ).date().isoformat()

    except (
        ValueError,
        TypeError,
        OverflowError,
        OSError
    ):
        return None


def goles_validos(valor):

    try:
        n = float(valor)

        if n >= 0 and n.is_integer():
            return int(n)

        return None

    except (ValueError, TypeError, OverflowError):
        return None


# ============================================================
# PROCESAMIENTO DE PARTIDOS TERMINADOS
# ============================================================

def convertir_partidos(partidos, codigo, league_id):

    nombre, _, pais, _ = LIGAS[codigo]

    filas = []

    hoy = datetime.now(
        timezone.utc
    ).date().isoformat()

    for item in partidos:

        if not isinstance(item, dict):
            continue

        status = str(
            item.get("status", "")
        ).lower()

        if status not in {
            "-1",
            "ft",
            "finished",
            "complete",
            "completed"
        }:
            continue

        if str(item.get("leagueId", "")) != league_id:
            continue

        fecha = timestamp_a_fecha(
            item.get("matchTime")
        )

        if not fecha:
            continue

        if fecha < FECHA_INICIO.date().isoformat():
            continue

        if fecha > hoy:
            continue

        home = str(
            item.get("homeName") or ""
        ).strip()

        away = str(
            item.get("awayName") or ""
        ).strip()

        if not home or not away:
            continue

        texto = (
            f"{item.get('leagueName', '')} "
            f"{home} {away}"
        )

        if es_femenil(texto):
            continue

        extra = item.get("extraExplain") or {}

        # Marcador de tiempo reglamentario.

        if (
            isinstance(extra, dict)
            and str(extra.get("extraTimeStatus"))
            in {"1", "2"}
        ):
            hg = goles_validos(
                extra.get("homeScore")
            )

            ag = goles_validos(
                extra.get("awayScore")
            )

        else:
            hg = goles_validos(
                item.get("homeScore")
            )

            ag = goles_validos(
                item.get("awayScore")
            )

        if hg is None or ag is None:
            continue

        dt = pd.Timestamp(fecha)

        temporada = (
            dt.year
            if dt.month >= 7
            else dt.year - 1
        )

        filas.append({
            "Date": fecha,
            "Home": home,
            "Away": away,
            "HG": hg,
            "AG": ag,
            "League": nombre,
            "Season": item.get("season") or temporada,
            "Country": pais,
            "Round": item.get("round", ""),
            "Status": "FT",
            "SourceLeagueName": (
                item.get("leagueName") or nombre
            ),
            "SourceLeagueId": league_id,
            "MatchId": str(
                item.get("matchId") or ""
            )
        })

    return pd.DataFrame(
        filas,
        columns=COLUMNAS
    )


# ============================================================
# ACTUALIZAR CSV SIN BORRAR HISTORIAL
# ============================================================

def guardar_liga(ruta, anterior, nuevos):

    if nuevos.empty:
        raise RuntimeError(
            "No hay resultados terminados validos. "
            "El CSV existente queda intacto."
        )

    df = pd.concat(
        [anterior, nuevos],
        ignore_index=True
    )

    df["Date"] = df["Date"].map(
        lambda x: pd.to_datetime(
            x,
            errors="coerce",
            utc=True
        )
    ).dt.strftime("%Y-%m-%d")

    for col in ("Home", "Away"):
        df[col] = df[col].astype(
            "string"
        ).str.strip()

    for col in ("HG", "AG"):
        df[col] = pd.to_numeric(
            df[col],
            errors="coerce"
        )

    valido = (
        df[OBLIGATORIAS].notna().all(axis=1)
        & df["Home"].ne("")
        & df["Away"].ne("")
    )

    valido &= (
        (df["HG"] >= 0)
        & (df["AG"] >= 0)
        & (df["HG"] % 1 == 0)
        & (df["AG"] % 1 == 0)
    )

    if not valido.all():
        raise RuntimeError(
            "Se encontraron filas invalidas. "
            "No se sobrescribira el historial."
        )

    df[["HG", "AG"]] = df[
        ["HG", "AG"]
    ].astype(int)

    # Eliminar duplicados por ID.

    con_id = (
        df["MatchId"].notna()
        & df["MatchId"].astype(str).str.strip().ne("")
    )

    df = df.loc[
        ~(
            con_id
            & df.duplicated(
                subset=["MatchId"],
                keep="last"
            )
        )
    ].copy()

    # Eliminar duplicados de archivos antiguos.

    df["_home"] = df["Home"].map(normalizar)
    df["_away"] = df["Away"].map(normalizar)

    df = df.drop_duplicates(
        subset=["Date", "_home", "_away"],
        keep="last"
    )

    df = df.drop(
        columns=["_home", "_away"]
    ).sort_values(
        ["Date", "Home", "Away"],
        ascending=[False, True, True]
    )

    # Comprobar que la fecha maxima no retroceda.

    if not anterior.empty:

        anterior_max = anterior["Date"].map(
            lambda x: pd.to_datetime(
                x,
                errors="coerce",
                utc=True
            )
        ).max()

        nueva_max = pd.Timestamp(
            df["Date"].max(),
            tz="UTC"
        )

        if (
            pd.notna(anterior_max)
            and nueva_max < anterior_max.normalize()
        ):
            raise RuntimeError(
                "La fecha maxima retrocederia. "
                "Se conserva el CSV original."
            )

    # Guardado seguro mediante archivo temporal.

    tmp = ruta.with_suffix(".csv.tmp")

    df.to_csv(
        tmp,
        index=False,
        encoding="utf-8-sig"
    )

    os.replace(tmp, ruta)

    print("=" * 60)
    print(f"ARCHIVO ACTUALIZADO: {ruta.name}")
    print(f"Partidos anteriores: {len(anterior)}")
    print(f"Partidos actuales: {len(df)}")
    print(f"Ultimo partido: {df['Date'].max()}")

    ultimo_nuevo = pd.Timestamp(
        nuevos["Date"].max()
    )

    dias = (
        pd.Timestamp(
            datetime.now(timezone.utc).date()
        ) - ultimo_nuevo
    ).days

    if dias > 30:
        print(
            "AVISO: La API no devolvio resultados "
            "de los ultimos 30 dias. Puede ser "
            "receso o datos desactualizados."
        )

    print("=" * 60)


# ============================================================
# PROGRAMA PRINCIPAL
# ============================================================

def main():

    DATA_DIR.mkdir(
        parents=True,
        exist_ok=True
    )

    print("=" * 60)
    print("SISTEMA MOLINA")
    print("ACTUALIZACION DE RESULTADOS")
    print("=" * 60)

    try:
        catalogo = api_get(
            "/sport/football/league/basic"
        )

    except RuntimeError as exc:
        print(f"ERROR: {exc}")
        return 1

    errores = []

    for i, (
        codigo,
        (nombre, archivo, _, _)
    ) in enumerate(LIGAS.items()):

        if i:
            time.sleep(61)

        try:

            ruta = DATA_DIR / archivo

            anterior = leer_historial(ruta)

            league_id = detectar_liga(
                codigo,
                catalogo,
                anterior
            )

            params = {
                "leagueId": league_id
            }

            # Consultar temporada vigente.

            season = os.environ.get(
                f"ISPORTS_SEASON_{codigo}",
                ""
            ).strip()

            if season:
                params["season"] = season

            print(
                f"Consultando {nombre} | "
                f"ID: {league_id} | "
                f"Temporada: {season or 'actual'}"
            )

            partidos = api_get(
                "/sport/football/schedule/basic",
                params
            )

            print(
                f"Partidos recibidos: "
                f"{len(partidos)}"
            )

            nuevos = convertir_partidos(
                partidos,
                codigo,
                league_id
            )

            guardar_liga(
                ruta,
                anterior,
                nuevos
            )

        except Exception as exc:

            detalle = (
                str(exc)
                if isinstance(exc, RuntimeError)
                else type(exc).__name__
            )

            print(
                f"ERROR en {nombre}: {detalle}"
            )

            errores.append(nombre)

    if errores:

        print(
            "Actualizacion incompleta: "
            + ", ".join(errores)
        )

        return 1

    print("=" * 60)
    print("ACTUALIZACION FINALIZADA CORRECTAMENTE")
    print("=" * 60)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
