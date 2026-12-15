"""
Lógica compartida por «Mantenimiento» (completar paros) y «Dashboard Mtto».

Tenerla en un solo lugar garantiza que el número de pendientes, la duración
de cada evento y el tiempo de intervención salgan IGUAL en las dos pantallas.
"""
import re
import unicodedata

import numpy as np
import pandas as pd

from datetime import datetime, time, timedelta

from config import settings

from utils.tiempo import ahora_mx, hhmm_a_horas, hoy_mx

LEGACY = {"SI", "SÍ"}
TIPO_REVISION = "Revisión / Diagnóstico"
SIN_COMPONENTE = "—"          # se guarda cuando una intervención no lleva pieza

# Texto de ayuda para que el técnico elija bien: alimenta el análisis Weibull.
AYUDA_TIPOS = {
    "Reemplazo": "se puso una pieza nueva o reconstruida",
    "Reparación": "se reparó la misma pieza y se volvió a montar",
    "Ajuste": "se calibró, apretó o alineó sin cambiar piezas",
    "Revisión / Diagnóstico": "se revisó o diagnosticó sin cambiar ni reparar nada",
}

COLOR_REPARACION = "#2a78d6"
COLOR_ESPERA = "#eda100"
COLOR_TIPO = {"Reemplazo": "#6250d6", "Reparación": "#1baf7a",
              "Ajuste": "#eda100", "Revisión / Diagnóstico": "#9CA3AF"}


def _norm(texto) -> str:
    s = unicodedata.normalize("NFKD", str(texto or "")).encode("ascii", "ignore").decode()
    return re.sub(r"\s+", " ", s).strip().upper()


def es_multiequipo(equipo, area, linea) -> bool:
    """Paro general / de planta / de ambas líneas: mantenimiento suele tocar
    piezas de varios equipos, así que el cierre pide el equipo de cada pieza."""
    return (_norm(equipo) in settings.EQUIPOS_MULTI
            or _norm(area) in settings.AREAS_MULTI
            or _norm(linea) in settings.LINEAS_MULTI)


def separar_equipos(eq_str: str, n: int, defecto: str = "") -> list[str]:
    """'Extrusor | Secador' -> lista de n equipos alineada con los componentes.
    Si la columna viene vacía o no cuadra (cierres viejos), usa `defecto`."""
    eqs = [e.strip() for e in str(eq_str or "").split("|")] if str(eq_str or "").strip() else []
    eqs = ["" if e == SIN_COMPONENTE else e for e in eqs]
    if len(eqs) != n:
        return [defecto] * n
    return [e or defecto for e in eqs]


def _txt(df, col):
    return (df[col].fillna("").astype(str).str.strip() if col in df.columns
            else pd.Series("", index=df.index))


def a_fecha(serie: pd.Series) -> pd.Series:
    """Texto -> datetime64[ns] de NumPy (nunca Arrow), para que las restas de
    fechas funcionen igual en cualquier versión de pandas / pyarrow."""
    f = pd.to_datetime(serie.astype(object), errors="coerce")
    return pd.Series(f.to_numpy(dtype="datetime64[ns]"), index=serie.index)


def a_num(serie) -> pd.Series:
    """Cualquier columna -> float64 de NumPy (nunca Arrow, aun si está vacía).
    En Streamlit Cloud (pandas 3 + pyarrow), map/apply sobre una columna de
    texto vacía devuelve tipo texto Arrow y las restas de horas truenan."""
    if not isinstance(serie, pd.Series):
        serie = pd.Series(serie)
    vals = pd.to_numeric(serie.astype(object), errors="coerce")
    return pd.Series(np.asarray(vals, dtype="float64"), index=serie.index)


def horas_col(df: pd.DataFrame, col: str) -> pd.Series:
    """Columna 'H:MM' -> horas float64 (0 si falta o está vacía)."""
    if col not in df.columns:
        return pd.Series(0.0, index=df.index, dtype="float64")
    return a_num([hhmm_a_horas(v) for v in df[col].astype(object)]).set_axis(df.index).fillna(0.0)


def fmt_h(horas) -> str:
    """1.8333 -> '1:50'."""
    try:
        m = int(round(float(horas) * 60))
    except (TypeError, ValueError):
        return "—"
    return f"{m // 60}:{m % 60:02d}"


def visibles(empresa: str) -> set:
    if empresa == "RSI":
        return {"RSI", "AMBOS"} | LEGACY
    if empresa == "STEO":
        return {"STEO", "AMBOS"} | LEGACY
    return {"RSI", "STEO", "AMBOS"} | LEGACY


def eventos(df: pd.DataFrame) -> pd.DataFrame:
    """
    Un renglón por EVENTO (padre) con la duración TOTAL de sus tramos.
    Columnas añadidas: fecha (datetime), h_paro, n_tramos, en_curso.
    """
    if df.empty:
        return df
    d = df.copy()
    d["id_paro"] = _txt(d, "id_paro")
    d["h_tramo"] = horas_col(d, "dur_prog") + horas_col(d, "dur_noprog")
    hijo = _txt(d, "es_continuacion").str.upper().isin(LEGACY)
    padre = _txt(d, "paro_padre")
    hijos = d[hijo]
    ev = d[~hijo].copy()
    extra = a_num(ev["id_paro"].map(
        hijos.groupby(padre[hijos.index])["h_tramo"].sum())).fillna(0.0)
    ev["h_paro"] = a_num(ev["h_tramo"]) + extra
    ev["n_tramos"] = 1 + ev["id_paro"].map(padre[hijos.index].value_counts()).fillna(0).astype(int)
    ev["en_curso"] = _txt(ev, "paro_en_curso").str.upper().isin(LEGACY)
    ev["fecha"] = a_fecha(_txt(ev, "timestamp"))
    ev["apoyo"] = _txt(ev, "necesita_acr").str.upper()
    for c in ("linea", "equipo", "area", "motivo", "descripcion", "turno"):
        ev[c] = _txt(ev, c)
    return ev


def cerrados_set(acrs: pd.DataFrame) -> set:
    if acrs.empty or "id_paro" not in acrs.columns or "empresa" not in acrs.columns:
        return set()
    return set(zip(_txt(acrs, "id_paro"), _txt(acrs, "empresa").str.upper()))


def empresas_faltantes(id_paro: str, apoyo: str, cerrados: set, empresa: str) -> list:
    """Empresas que aún deben cerrar este paro (según quién está viendo)."""
    if empresa in ("RSI", "STEO"):
        return [] if (id_paro, empresa) in cerrados else [empresa]
    if apoyo == "AMBOS":
        return [e for e in ("RSI", "STEO") if (id_paro, e) not in cerrados]
    if apoyo in ("RSI", "STEO"):
        return [] if (id_paro, apoyo) in cerrados else [apoyo]
    # legacy SI/SÍ: basta un cierre de cualquiera
    return [] if any(c[0] == id_paro for c in cerrados) else ["RSI", "STEO"]


def pendientes(ev: pd.DataFrame, acrs: pd.DataFrame, empresa: str) -> pd.DataFrame:
    """Paros que necesitan cierre de `empresa` (ADMIN: de cualquiera)."""
    if ev.empty:
        return ev
    cerr = cerrados_set(acrs)
    p = ev[ev["apoyo"].isin(visibles(empresa)) & ~ev["en_curso"]].copy()
    p["faltan"] = [empresas_faltantes(i, a, cerr, empresa)
                   for i, a in zip(p["id_paro"], p["apoyo"])]
    p = p[p["faltan"].str.len() > 0]
    # Resta en NumPy: con pandas 3 + pyarrow reciente, Timestamp − columna Arrow
    # lanza ArrowNotImplementedError (pasó en Streamlit Cloud, Python 3.14).
    hoy = np.datetime64(hoy_mx().to_datetime64(), "D")
    dias_f = p["fecha"].to_numpy(dtype="datetime64[ns]").astype("datetime64[D]")
    dias = (hoy - dias_f).astype("timedelta64[D]").astype(np.int64)
    p["dias"] = np.where(np.isnat(dias_f), 0, dias)
    return p.sort_values("fecha")


def _min(hhmm) -> int | None:
    s = str(hhmm or "").strip()
    try:
        h, m = s.split(":")[:2]
        return int(h) * 60 + int(m)
    except ValueError:
        return None


def horas_intervencion(grupo: pd.DataFrame) -> float:
    """
    Horas en que AL MENOS una empresa estuvo trabajando en el paro: unión de
    los intervalos INI_INT–FIN_INT (RSI y STEO pueden trabajar a la vez; no se
    suman dos veces). Si faltan horas, se usa la mayor DUR_INT.
    """
    tramos = []
    for ini, fin in zip(grupo.get("ini_int", []), grupo.get("fin_int", [])):
        a, b = _min(ini), _min(fin)
        if a is None or b is None:
            tramos = None
            break
        if b <= a:
            b += 24 * 60
        tramos.append((a, b))
    if tramos:
        tramos.sort()
        tot, (ca, cb) = 0, tramos[0]
        for a, b in tramos[1:]:
            if a <= cb:
                cb = max(cb, b)
            else:
                tot += cb - ca
                ca, cb = a, b
        return (tot + cb - ca) / 60.0
    h = horas_col(grupo, "dur_int")
    return float(h.max()) if len(h) else 0.0


def separar_componentes(comp: str, tipo: str) -> list[tuple[str, str]]:
    """'A | — | B' + 'Reemplazo | Revisión | Ajuste' -> pares alineados."""
    cs = [c.strip() for c in str(comp or "").split("|")] if str(comp or "").strip() else []
    ts = [t.strip() for t in str(tipo or "").split("|")] if str(tipo or "").strip() else []
    if len(cs) == len(ts):
        pares = list(zip(cs, ts))
    elif len(ts) == 1:
        pares = [(c, ts[0]) for c in cs] or [("", ts[0])]
    else:
        # Cierres viejos: la app omitía el componente vacío de una Revisión.
        ts2 = list(ts)
        extra = []
        while len(ts2) > len(cs) and TIPO_REVISION in ts2:
            ts2.remove(TIPO_REVISION)
            extra.append(("", TIPO_REVISION))
        pares = (list(zip(cs, ts2)) if len(ts2) == len(cs)
                 else [(c, ts[0]) for c in cs]) + extra
    return [("" if c in ("", SIN_COMPONENTE) else c, t or "Sin tipo") for c, t in pares]


# ---------------------------------------------------------------------------
# MTBF / MTTR por empresa
# ---------------------------------------------------------------------------
MOTIVOS_FALLA = {"MTTTO CORRECTIVO", "INSTRUMENTACION"}
LINEAS_PLANTA = ("Línea 1", "Línea 2")
LINEA_AMBAS = "Línea 1 y 2"


def _norm(t) -> str:
    import unicodedata
    s = unicodedata.normalize("NFKD", str(t or "")).encode("ascii", "ignore").decode()
    return " ".join(s.upper().split())


def intervalos_paro(df: pd.DataFrame) -> pd.DataFrame:
    """
    Un intervalo [inicio, fin) por TRAMO capturado (padres e hijos), con su línea.
    inicio = fecha del TIMESTAMP + hora de inicio; si esa hora es mayor que la de
    captura, el tramo empezó el día anterior. fin = inicio + duración del tramo.
    """
    if df.empty:
        return pd.DataFrame(columns=["linea", "inicio", "fin"])
    ts = a_fecha(_txt(df, "timestamp"))
    ini_txt = _txt(df, "ini_noprog").where(_txt(df, "ini_noprog") != "", _txt(df, "ini_prog"))
    horas = (horas_col(df, "dur_prog") + horas_col(df, "dur_noprog")).to_numpy()
    filas = []
    for t, hhmm, h, ln in zip(ts, ini_txt, horas, _txt(df, "linea")):
        m = _min(hhmm)
        if pd.isna(t) or m is None or h <= 0:
            continue
        ini = t.normalize() + timedelta(minutes=m)
        if ini > t + timedelta(minutes=30):
            ini -= timedelta(days=1)
        filas.append((ln, ini, ini + timedelta(hours=float(h))))
    return pd.DataFrame(filas, columns=["linea", "inicio", "fin"])


def horas_operacion(intervalos: pd.DataFrame, linea: str, ini, fin) -> float:
    """
    Horas en que la(s) línea(s) estuvieron corriendo entre las fechas ini y fin
    (ambas inclusivas): calendario − UNIÓN de sus paros (cualquier motivo).
    «Todas» = Línea 1 + Línea 2. Un paro «Línea 1 y 2» detiene ambas.
    """
    a = pd.Timestamp(datetime.combine(ini, time.min))
    b = pd.Timestamp(datetime.combine(fin, time.min)) + pd.Timedelta(days=1)
    b = min(b, pd.Timestamp(ahora_mx().replace(tzinfo=None)))
    if b <= a:
        return 0.0
    lineas = list(LINEAS_PLANTA) if linea not in LINEAS_PLANTA else [linea]
    total = 0.0
    for ln in lineas:
        sel = intervalos[intervalos["linea"].isin([ln, LINEA_AMBAS])]
        tramos = sorted((max(x, a), min(y, b)) for x, y in zip(sel["inicio"], sel["fin"])
                        if y > a and x < b)
        parado, cur = 0.0, None
        for x, y in tramos:
            if cur and x <= cur[1]:
                cur = (cur[0], max(cur[1], y))
            else:
                if cur:
                    parado += (cur[1] - cur[0]).total_seconds()
                cur = (x, y)
        if cur:
            parado += (cur[1] - cur[0]).total_seconds()
        total += max((b - a).total_seconds() - parado, 0.0) / 3600
    return total


def fallas_de_empresa(ev: pd.DataFrame, acrs: pd.DataFrame, empresa: str) -> pd.DataFrame:
    """
    Fallas de equipo (MTTTO Correctivo / Instrumentación, una por paro) que le
    tocan a `empresa`: se le pidió apoyo (empresa o AMBOS) o la cerró en ACRS.
    Agrega h_int = horas de intervención de ESA empresa (su DUR_INT), NaN si
    aún no la cierra.
    """
    if ev.empty:
        return ev.assign(h_int=pd.Series(dtype="float64"))
    f = ev[ev["motivo"].map(_norm).isin(MOTIVOS_FALLA)].copy()
    a = acrs[acrs["empresa"] == empresa] if not acrs.empty else acrs
    h = (a.groupby("id_paro")["h_int"].sum() if not a.empty
         else pd.Series(dtype="float64"))
    pedida = f["apoyo"].isin([empresa, "AMBOS"])
    cerrada = f["id_paro"].isin(h.index)
    f = f[pedida | cerrada].copy()
    f["h_int"] = a_num(f["id_paro"].map(h))
    return f


def mtbf_mttr(fallas: pd.DataFrame, horas_op: float) -> dict:
    n = len(fallas)
    con_cierre = fallas["h_int"].dropna()
    con_cierre = con_cierre[con_cierre > 0]
    mtbf = horas_op / n if n else None
    mttr = float(con_cierre.mean()) if len(con_cierre) else None
    disp = mtbf / (mtbf + mttr) if mtbf and mttr is not None else None
    return {"fallas": n, "con_cierre": len(con_cierre), "horas_op": horas_op,
            "mtbf": mtbf, "mttr": mttr, "disp": disp}

