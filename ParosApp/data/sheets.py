"""
Capa de acceso a datos (Google Sheets) — ESCRITURA Y LECTURA POR NOMBRE.
El código empata cada dato con su columna usando el ENCABEZADO de la fila 1,
no por posición. Inmune a reordenar columnas o a columnas de sobra.
"""
import re
import unicodedata

import streamlit as st
import pandas as pd
import gspread
from google.oauth2.service_account import Credentials

from config import settings

SCOPES = ["https://www.googleapis.com/auth/spreadsheets"]


# --- Normalización de encabezados (ignora acentos, mayúsculas y espacios) --
def _norm(texto) -> str:
    s = str(texto)
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode()
    s = re.sub(r"\s+", " ", s).strip().upper()
    return s


# --- Conexión --------------------------------------------------------------
@st.cache_resource
def _get_client():
    creds = Credentials.from_service_account_info(
        st.secrets["gcp_service_account"], scopes=SCOPES
    )
    return gspread.authorize(creds)


@st.cache_resource
def _get_spreadsheet():
    return _get_client().open_by_key(st.secrets["app"]["spreadsheet_key"])


def _ws(nombre: str):
    return _get_spreadsheet().worksheet(nombre)


# --- Mapa encabezado_normalizado -> índice de columna (1-based) ------------
def _mapa_columnas(ws):
    header = ws.row_values(1)
    return {_norm(h): i + 1 for i, h in enumerate(header) if str(h).strip()}, header


# --- Lectura (cacheada 60s) -----------------------------------------------
@st.cache_data(ttl=60)
def leer_paros() -> pd.DataFrame:
    registros = _ws(settings.HOJA_PAROS).get_all_records()
    df = pd.DataFrame(registros)
    if df.empty:
        return df
    # Renombra columnas de la hoja -> claves internas, para que las vistas
    # trabajen con nombres estables (turno, equipo, motivo, etc.).
    inverso = {_norm(v): k for k, v in settings.FIELD_TO_HEADER.items()}
    df = df.rename(columns={c: inverso.get(_norm(c), c) for c in df.columns})
    return df


# --- Escritura: append seguro ante concurrencia ---------------------------
def guardar_paro(registro: dict):
    """registro usa claves internas (turno, area, motivo, ...)."""
    ws = _ws(settings.HOJA_PAROS)
    mapa, header = _mapa_columnas(ws)
    fila = [""] * len(header)
    faltantes = []
    for clave, valor in registro.items():
        encabezado = settings.FIELD_TO_HEADER.get(clave)
        if encabezado is None:
            continue
        idx = mapa.get(_norm(encabezado))
        if idx is None:
            faltantes.append(encabezado)
            continue
        fila[idx - 1] = valor
    if faltantes:
        raise ValueError(
            "No encontré estas columnas en la hoja: " + ", ".join(faltantes)
            + ". Encabezados detectados: " + ", ".join(header)
        )
    ws.append_row(fila, value_input_option="USER_ENTERED")
    leer_paros.clear()

    from utils.telegram_notify import notificar_paro
    notificar_paro(registro)


def actualizar_paro(id_paro: str, campos: dict):
    """Actualiza un paro existente (lo usa Mantenimiento). Busca por ID_PARO."""
    ws = _ws(settings.HOJA_PAROS)
    mapa, _ = _mapa_columnas(ws)
    col_id = mapa.get(_norm(settings.FIELD_TO_HEADER["id_paro"]))
    if col_id is None:
        raise ValueError("La hoja no tiene columna ID_PARO.")
    ids = ws.col_values(col_id)
    fila = next((r for r, v in enumerate(ids, start=1) if v == str(id_paro)), None)
    if fila is None:
        raise ValueError(f"No se encontró el paro {id_paro}")
    for clave, valor in campos.items():
        encabezado = settings.FIELD_TO_HEADER.get(clave)
        idx = mapa.get(_norm(encabezado)) if encabezado else None
        if idx:
            ws.update_cell(fila, idx, valor)
    leer_paros.clear()


# --- Paros en curso (multi-turno) -----------------------------------------

@st.cache_data(ttl=10)
def leer_paros_en_curso() -> pd.DataFrame:
    """
    Devuelve solo los paros PADRE que están marcados como PARO_EN_CURSO = SÍ.
    Los hijos (ES_CONTINUACION = SÍ) no aparecen aquí; se cargan aparte
    con leer_hijos_de_paro().
    TTL corto (30s) porque el estado cambia frecuentemente.
    """
    df = leer_paros()
    if df.empty:
        return df
    # Solo padres en curso (no hijos)
    en_curso = df.get("paro_en_curso", pd.Series(dtype=str)).fillna("").str.strip().str.upper().isin({"SÍ", "SI"})
    es_hijo  = df.get("es_continuacion", pd.Series(dtype=str)).fillna("").str.strip().str.upper().isin({"SÍ", "SI"})
    return df[en_curso & ~es_hijo].copy()


@st.cache_data(ttl=30)
def leer_hijos_de_paro(id_paro_padre: str) -> pd.DataFrame:
    """
    Devuelve todos los tramos hijos de un paro padre, ordenados por timestamp.
    """
    df = leer_paros()
    if df.empty:
        return df
    es_hijo = df.get("es_continuacion", pd.Series(dtype=str)).fillna("").str.strip().str.upper().isin({"SÍ", "SI"})
    padre   = df.get("paro_padre", pd.Series(dtype=str)).fillna("").str.strip() == str(id_paro_padre)
    resultado = df[es_hijo & padre].copy()
    if "timestamp" in resultado.columns:
        resultado = resultado.sort_values("timestamp")
    return resultado


def cerrar_tramo_en_curso(id_paro: str, hora_fin_str: str, dur_str: str,
                           grupo: str, continua: bool, id_hijo: str = "") -> None:
    """
    Cierra el tramo actual de un paro en curso y, si continúa, crea el hijo.

    id_paro       : ID del paro padre (siempre).
    hora_fin_str  : Hora de fin del tramo actual en formato 'HH:MM'.
    dur_str       : Duración del tramo actual en formato 'H:MM'.
    grupo         : Grupo (A/B/C) del supervisor que atiende este tramo.
    continua      : True = crear hijo para el siguiente turno.
                    False = marcar el evento como completamente cerrado.
    id_hijo       : Si continúa, el ID pre-generado para el registro hijo.
    """
    # Cierra un tramo HIJO que quedó abierto (registros del esquema anterior).
    # El tramo cerrado NUNCA queda "en curso": esa bandera solo la lleva el
    # PADRE. Escribe en la columna correcta (programado / no programado).
    df = leer_paros()
    fila = df[df.get("id_paro", pd.Series(dtype=str)).astype(str) == str(id_paro)]
    es_prog = (not fila.empty
               and str(fila.iloc[0].get("ini_prog", "")).strip() != "")
    sufijo = "prog" if es_prog else "noprog"
    campos = {
        f"fin_{sufijo}": hora_fin_str,
        f"dur_{sufijo}": dur_str,
        "paro_en_curso": "",
    }
    if grupo:
        campos["turno"] = grupo
    actualizar_paro(id_paro, campos)

    leer_paros_en_curso.clear()
    leer_hijos_de_paro.clear()
    leer_paros.clear()


def guardar_hijo_en_curso(registro_hijo: dict) -> None:
    """
    Guarda un registro hijo (tramo siguiente) heredando datos del padre.
    El registro_hijo ya viene completo desde la vista.
    """
    guardar_paro(registro_hijo)
    leer_paros_en_curso.clear()
    leer_hijos_de_paro.clear()


# --- Catálogos (usa defaults; lee pestañas cat_* si existen) ---------------
@st.cache_data(ttl=300)
def cargar_catalogos() -> dict:
    base = settings.catalogos_default()
    try:
        motivos = _ws(settings.HOJA_MOTIVOS).get_all_records()
        if motivos:
            base["motivos"] = [m["motivo"] for m in motivos]
            base["tipo_por_motivo"] = {m["motivo"]: m["tipo_paro"] for m in motivos}
    except Exception:
        pass
    try:
        equipos = _ws(settings.HOJA_EQUIPOS).get_all_records()
        if equipos:
            base["equipos"] = sorted({e["equipo"] for e in equipos})
    except Exception:
        pass
    return base


# --- Catálogo dinámico de componentes (por equipo) -------------------------
@st.cache_data(ttl=300)
def leer_componentes(equipo: str) -> list:
    """
    Devuelve los componentes del catálogo para `equipo`, filtrando los activos.
    Si la pestaña no existe o está vacía, devuelve [] (la app sigue funcionando
    y el usuario podrá agregar el primer componente desde la vista).

    Encabezados esperados en la fila 1 de `cat_componentes`:
        EQUIPO | COMPONENTE | ACTIVO   (orden libre; se empata por nombre)
    """
    try:
        registros = _ws(settings.HOJA_COMPONENTES).get_all_records()
    except Exception:
        return []
    if not registros:
        return []

    eq_target = _norm(equipo)
    nombres = []
    for r in registros:
        norm = {_norm(k): v for k, v in r.items()}
        if _norm(norm.get("EQUIPO", "")) != eq_target:
            continue
        # Si no hay columna ACTIVO o está vacía, asumimos activo.
        activo = _norm(norm.get("ACTIVO", "SI"))
        if activo not in ("SI", "S", "TRUE", "1", ""):
            continue
        nombre = str(norm.get("COMPONENTE", "")).strip()
        if nombre:
            nombres.append(nombre)
    return sorted(set(nombres), key=lambda s: s.lower())


def agregar_componente(equipo: str, componente: str):
    """
    Agrega un componente al catálogo. Devuelve (nombre_final, era_nuevo).

    Si ya existe una entrada equivalente (comparación normalizada — ignora
    acentos, mayúsculas y espacios), NO duplica: devuelve el nombre tal como
    está guardado y era_nuevo = False. Esto previene fragmentación silenciosa.
    """
    nombre = " ".join(str(componente).split()).strip()
    if not nombre:
        raise ValueError("El nombre del componente no puede estar vacío.")

    for ex in leer_componentes(equipo):
        if _norm(ex) == _norm(nombre):
            return ex, False  # ya existe -> reutilizar

    ws = _ws(settings.HOJA_COMPONENTES)
    mapa, header = _mapa_columnas(ws)
    fila = [""] * len(header)
    for clave, valor in {"EQUIPO": equipo, "COMPONENTE": nombre, "ACTIVO": "SÍ"}.items():
        idx = mapa.get(_norm(clave))
        if idx:
            fila[idx - 1] = valor
    ws.append_row(fila, value_input_option="USER_ENTERED")
    leer_componentes.clear()
    return nombre, True

# --- ACRs: cierre por empresa, separado de PAROSV2 -------------------------
@st.cache_data(ttl=60)
def leer_acrs() -> pd.DataFrame:
    """
    Lee la hoja ACRS. Cada fila = un cierre de una empresa para un ID_PARO.
    Un paro 'AMBOS' tendrá hasta 2 filas aquí (una por RSI, una por STEO).
    """
    try:
        registros = _ws(settings.HOJA_ACRS).get_all_records()
    except Exception:
        return pd.DataFrame(columns=["id_paro", "empresa"])
    df = pd.DataFrame(registros)
    if df.empty:
        return pd.DataFrame(columns=["id_paro", "empresa"])
    inverso = {_norm(v): k for k, v in settings.FIELD_TO_HEADER_ACR.items()}
    df = df.rename(columns={c: inverso.get(_norm(c), c) for c in df.columns})
    return df


def guardar_acr(registro: dict):
    """
    Agrega una fila nueva en ACRS (un cierre de una empresa para un paro).
    registro usa claves internas (id_paro, empresa, causa_raiz, ...).
    """
    ws = _ws(settings.HOJA_ACRS)
    mapa, header = _mapa_columnas(ws)
    # Columnas opcionales nuevas (p. ej. EQUIPO_COMPONENTE): si la hoja aún no
    # las tiene y el registro trae valor, se agregan al final del encabezado.
    nuevas = [settings.FIELD_TO_HEADER_ACR[c] for c in settings.ACR_COLUMNAS_OPCIONALES
              if str(registro.get(c, "")).strip()
              and _norm(settings.FIELD_TO_HEADER_ACR[c]) not in mapa]
    if nuevas:
        n_hdr = len(header)
        if ws.col_count < n_hdr + len(nuevas):
            ws.add_cols(n_hdr + len(nuevas) - ws.col_count)
        for k, enc in enumerate(nuevas, start=1):
            ws.update_cell(1, n_hdr + k, enc)
        mapa, header = _mapa_columnas(ws)
    fila = [""] * len(header)
    faltantes = []
    for clave, valor in registro.items():
        encabezado = settings.FIELD_TO_HEADER_ACR.get(clave)
        if encabezado is None:
            continue
        idx = mapa.get(_norm(encabezado))
        if idx is None:
            if clave not in settings.ACR_COLUMNAS_OPCIONALES:
                faltantes.append(encabezado)
            continue
        fila[idx - 1] = valor
    if faltantes:
        raise ValueError(
            "No encontré estas columnas en ACRS: " + ", ".join(faltantes)
            + ". Encabezados detectados: " + ", ".join(header)
        )
    ws.append_row(fila, value_input_option="USER_ENTERED")
    leer_acrs.clear()


# --- ROL DE TURNOS: excepciones de horas trabajadas por grupo (para TND) ---
@st.cache_data(ttl=120)
def leer_rol_turnos() -> pd.DataFrame:
    """
    Devuelve columnas: fecha (date), grupo (A/B/C), horas (float), nota.
    Si la hoja no existe o está vacía -> DataFrame vacío (todo es turno normal).
    Para la misma fecha+grupo se queda la ÚLTIMA fila capturada.
    """
    vacio = pd.DataFrame(columns=["fecha", "grupo", "horas", "nota", "registrado",
                                  "hora_inicio", "hora_fin"])
    try:
        valores = _ws(settings.HOJA_ROL_TURNOS).get_all_values()
    except Exception:
        return vacio
    if len(valores) < 2:
        return vacio
    enc = [_norm(h) for h in valores[0]]
    df = pd.DataFrame([r + [""] * (len(enc) - len(r)) for r in valores[1:]], columns=enc)
    if not {"FECHA", "GRUPO", "HORAS"} <= set(df.columns):
        return vacio

    fecha = pd.to_datetime(df["FECHA"], format="%Y-%m-%d", errors="coerce")
    fecha = fecha.fillna(pd.to_datetime(df["FECHA"], dayfirst=True, errors="coerce"))

    def _hhmm(col):
        """'5:00', '05:00:00' o vacío -> 'HH:MM' o ''."""
        def f(v):
            p = str(v).strip().split(":")
            try:
                h, m = int(p[0]), int(p[1])
            except (ValueError, IndexError):
                return ""
            return f"{h % 24:02d}:{m:02d}" if 0 <= h <= 24 and 0 <= m < 60 else ""
        return df.get(col, pd.Series("", index=df.index)).map(f)

    out = pd.DataFrame({
        "fecha": fecha.dt.date,
        "grupo": df["GRUPO"].astype(str).str.strip().str.upper(),
        "horas": pd.to_numeric(df["HORAS"].astype(str).str.replace(",", "."),
                               errors="coerce"),
        "nota": df.get("NOTA", pd.Series("", index=df.index)).astype(str).str.strip(),
        "registrado": df.get("REGISTRADO", pd.Series("", index=df.index)).astype(str).str.strip(),
        "hora_inicio": _hhmm("HORA_INICIO"),
        "hora_fin": _hhmm("HORA_FIN"),
    })
    # Un horario a medias no sirve: o los dos o ninguno.
    incompleto = (out["hora_inicio"] == "") | (out["hora_fin"] == "")
    out.loc[incompleto, ["hora_inicio", "hora_fin"]] = ""
    out = out.dropna(subset=["fecha", "horas"])
    out = out[out["grupo"] != ""]
    return out.drop_duplicates(["fecha", "grupo"], keep="last").reset_index(drop=True)


def guardar_rol_turnos(filas: list[dict]) -> int:
    """
    Agrega excepciones de turno. filas = [{"fecha": date, "grupo": "A",
    "horas": 12, "nota": "..."}]. Crea la hoja si no existe. Devuelve cuántas
    filas escribió.
    """
    if not filas:
        return 0
    try:
        ws = _ws(settings.HOJA_ROL_TURNOS)
    except Exception:
        ws = _get_spreadsheet().add_worksheet(
            title=settings.HOJA_ROL_TURNOS, rows=1000,
            cols=len(settings.ENCABEZADOS_ROL))
        ws.append_row(settings.ENCABEZADOS_ROL, value_input_option="RAW")

    # Escribe por NOMBRE de encabezado. Si la hoja es anterior al horario
    # (sin HORA_INICIO / HORA_FIN), agrega esas columnas al final.
    header = [h for h in ws.row_values(1)]
    faltan = [h for h in settings.ENCABEZADOS_ROL if _norm(h) not in {_norm(x) for x in header}]
    if faltan:
        if ws.col_count < len(header) + len(faltan):
            ws.add_cols(len(header) + len(faltan) - ws.col_count)
        for k, h in enumerate(faltan, start=1):
            ws.update_cell(1, len(header) + k, h)
        header += faltan
    pos = {_norm(h): i for i, h in enumerate(header)}

    from utils.tiempo import ahora_mx
    sello = ahora_mx().strftime("%Y-%m-%d %H:%M:%S")
    datos = []
    for f in filas:
        valores = {"FECHA": f["fecha"].strftime("%Y-%m-%d"),
                   "GRUPO": str(f["grupo"]).upper(), "HORAS": f["horas"],
                   "NOTA": f.get("nota", ""), "REGISTRADO": sello,
                   "HORA_INICIO": f.get("hora_inicio", "") or "",
                   "HORA_FIN": f.get("hora_fin", "") or ""}
        fila = [""] * len(header)
        for k, v in valores.items():
            fila[pos[_norm(k)]] = v
        datos.append(fila)
    # RAW: fecha y horas se guardan como texto (AAAA-MM-DD, HH:MM) y no
    # dependen del idioma de la hoja de cálculo.
    ws.append_rows(datos, value_input_option="RAW")
    leer_rol_turnos.clear()
    return len(datos)