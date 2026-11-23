"""
================================================================================
 vida_toneladas.py — Vida de piezas en TONELADAS producidas (complemento Weibull)
--------------------------------------------------------------------------------
 Cruza los cambios de pieza que registra mantenimiento (ACRS) y producción
 (PAROSV2) con las toneladas por turno de la hoja «Producción».

 Pregunta que responde: «¿Cuántas toneladas aguantó cada pieza entre un cambio
 y el siguiente, y cuántas lleva la que está montada hoy?»

 Uso:
   python vida_toneladas.py --xlsx "Base de Datos Producción 2026.xlsx"
   (el libro debe traer las hojas Producción, PAROSV2, ACRS y cat_componentes)

 Reglas:
   · Toneladas por turno (1 = 05–13, 2 = 13–21, 3 = 21–05 del día siguiente;
     el turno 3 lleva la fecha del día en que EMPIEZA — verificado contra los
     grupos de los paros nocturnos).
   · Dentro de un turno, las toneladas se reparten en proporción al tiempo en
     que la línea estuvo CORRIENDO (se excluyen sus paros). Así, un cambio a
     media jornada no se queda con toneladas producidas antes o después.
   · Serie por equipo:
       Extrusor, Secador, Coater, Enfriador, Envasado -> Extrusión de SU línea
       Molienda, Dosificación, General                -> Dosificación total
                                                          (molinos compartidos:
                                                          Azteca, 1000 y 1400)
   · Solo un REEMPLAZO reinicia la vida (Reparación / Ajuste / Revisión no).
     El reemplazo en paro programado es PREVENTIVO (vida cortada, no fallida).
   · La vida antes del primer cambio registrado se desconoce y no se reporta.
   · Plato / dado: se cambian por TAPONAMIENTO (maíz, metal) y el plato se
     limpia y se reutiliza. Se reporta como «toneladas entre taponamientos»
     (indicador de proceso), no como vida de la pieza.
================================================================================
"""
from __future__ import annotations

import argparse
import bisect
import os
import re
from datetime import timedelta

import numpy as np
import pandas as pd

import analisis_paros as ap

INICIO_TURNO = {1: 5, 2: 13, 3: 21}
HORAS_TURNO = 8
EQUIPOS_PLANTA = {"MOLIENDA", "DOSIFICACION", "GENERAL"}
LINEAS = {"L1": "LINEA 1", "L2": "LINEA 2"}
PLANTA = "PLANTA (Dosificación)"


# ------------------------------------------------------------------------------
# 1) PRODUCCIÓN POR TURNO
# ------------------------------------------------------------------------------
def leer_produccion(ruta: str) -> tuple[pd.DataFrame, pd.DataFrame]:
    """
    Hoja «Producción»: tres tablas lado a lado. Devuelve (extrusion, dosificacion)
    con columnas: inicio, fin, linea_n, toneladas, producto, grupo.
    """
    import openpyxl
    wb = openpyxl.load_workbook(ruta, read_only=True, data_only=True)
    filas = list(wb["Producción"].iter_rows(values_only=True))
    # Encabezados en la fila donde aparece «Toneladas Totales»
    i_enc = next(i for i, r in enumerate(filas[:20])
                 if any(str(v).strip() == "Toneladas Totales" for v in r if v is not None))
    enc = [str(v).strip() if v is not None else "" for v in filas[i_enc]]

    def bloque(c0: int, c1: int) -> pd.DataFrame:
        cols = enc[c0:c1]
        d = pd.DataFrame([r[c0:c1] for r in filas[i_enc + 1:]], columns=cols)
        return d.dropna(how="all")

    # Dosificación: col 0..7 (la 1.ª celda del encabezado es una fecha suelta)
    j_ext = enc.index("Fecha")                       # 1.ª «Fecha» = Extrusión
    dos = bloque(0, j_ext - 1)
    dos.columns = ["fecha", "turno", "grupo", "operador", "producto", "toneladas",
                   "linea"] + list(dos.columns[7:])
    ext = bloque(j_ext, j_ext + 7)
    ext.columns = ["fecha", "turno", "operador", "grupo", "linea", "producto", "toneladas"]

    def limpiar(d: pd.DataFrame) -> pd.DataFrame:
        d = d.copy()
        d["fecha"] = pd.to_datetime(d["fecha"], errors="coerce", dayfirst=True).dt.normalize()
        d["turno"] = pd.to_numeric(d["turno"], errors="coerce")
        d["toneladas"] = pd.to_numeric(
            d["toneladas"].astype(str).str.replace("..", ".", regex=False).str.strip(),
            errors="coerce")
        d = d.dropna(subset=["fecha", "turno", "toneladas"])
        d = d[d["turno"].isin([1, 2, 3]) & (d["toneladas"] > 0)]
        d["inicio"] = d["fecha"] + pd.to_timedelta(d["turno"].map(INICIO_TURNO), unit="h")
        d["fin"] = d["inicio"] + timedelta(hours=HORAS_TURNO)
        return d

    ext, dos = limpiar(ext), limpiar(dos)
    ext["linea_n"] = ext["linea"].astype(str).str.strip().str.upper().map(LINEAS)
    ext = ext.dropna(subset=["linea_n"])
    dos["linea_n"] = PLANTA
    return ext, dos


# ------------------------------------------------------------------------------
# 2) CONTADOR DE TONELADAS ACUMULADAS
# ------------------------------------------------------------------------------
class ContadorToneladas:
    """
    toneladas(t): toneladas acumuladas de una serie desde el inicio hasta t.
    Reparte cada turno según el tiempo en que la línea estuvo corriendo.
    """

    def __init__(self, prod: pd.DataFrame, reloj: "ap.RelojOperacion | None",
                 linea_reloj: str | None):
        t = (prod.groupby(["inicio", "fin"], as_index=False)["toneladas"].sum()
                 .sort_values("inicio"))
        self.ini = list(t["inicio"])
        self.fin = list(t["fin"])
        self.ton = t["toneladas"].to_numpy(float)
        self.acum = np.concatenate([[0.0], np.cumsum(self.ton)])
        self.reloj, self.linea = reloj, linea_reloj
        self._op = {}

    def _op_turno(self, i):
        if i not in self._op:
            self._op[i] = (self.reloj.operacion_entre(self.linea, self.ini[i], self.fin[i])
                           if self.reloj and self.linea else HORAS_TURNO)
        return self._op[i]

    def toneladas(self, t) -> float:
        if pd.isna(t) or not self.ini:
            return float("nan")
        i = bisect.bisect_right(self.ini, t) - 1          # turno que empezó antes de t
        if i < 0:
            return 0.0
        base = self.acum[i]
        if t >= self.fin[i]:
            return float(self.acum[i + 1])
        op_tot = self._op_turno(i)
        if self.reloj and self.linea and op_tot > 0.05:
            frac = self.reloj.operacion_entre(self.linea, self.ini[i], t) / op_tot
        else:                                              # sin dato de paros: uniforme
            frac = (t - self.ini[i]).total_seconds() / (HORAS_TURNO * 3600)
        return float(base + self.ton[i] * min(max(frac, 0.0), 1.0))

    def entre(self, a, b) -> float:
        return max(self.toneladas(b) - self.toneladas(a), 0.0)

    @property
    def corte(self):
        return self.fin[-1] if self.fin else pd.NaT


def serie_para(equipo: str, linea_n: str) -> str | None:
    if ap._norm(equipo) in EQUIPOS_PLANTA:
        return PLANTA
    return linea_n if linea_n in LINEAS.values() else None


# ------------------------------------------------------------------------------
# 3) TABLA DE VIDA POR TONELADAS
# ------------------------------------------------------------------------------
def _f(t):
    return "" if pd.isna(t) else f"{t:%d-%b-%Y %H:%M}"


def tabla_vida(cierres: pd.DataFrame, contadores: dict, reloj, corte) -> pd.DataFrame:
    ren = cierres[cierres["evento"].isin(["FALLA", "PREVENTIVO"])
                  & (cierres["componente_n"] != "")].copy()
    ren["serie"] = [serie_para(e, l) for e, l in zip(ren["equipo"], ren["linea_n"])]
    filas = []
    for (serie, eq, comp), g in ren.groupby(["serie", "equipo", "componente_n"], dropna=False):
        g = g.sort_values("inicio").drop_duplicates("cadena", keep="last")
        nombre, linea = g["componente"].iloc[0], g["linea"].iloc[0]
        cont = contadores.get(serie)
        lin_reloj = linea if serie != PLANTA else None

        def fila(prev, hasta, cur):
            ton = cont.entre(prev["fin"], hasta) if cont else float("nan")
            h_op = (reloj.operacion_entre(lin_reloj, prev["fin"], hasta) if lin_reloj
                    else (hasta - prev["fin"]).total_seconds() / 3600)
            return {
                "Pieza / Refacción": nombre,
                "Línea": linea if serie != PLANTA else "Compartida (L1 + L2)",
                "Equipo": eq,
                "Última fecha de cambio": _f(prev["fin"]),
                "Nueva fecha de cambio": _f(hasta) if cur is not None else f"— en uso al {corte:%d-%b-%Y}",
                "Toneladas producidas en el rango": round(ton, 1),
                "Horas de operación": round(h_op, 1),
                "Días calendario": round((hasta - prev["fin"]).total_seconds() / 86400, 1),
                "Ton / h de operación": round(ton / h_op, 1) if h_op > 0 else None,
                "Tipo de cambio": ("Falla" if cur["evento"] == "FALLA" else "Preventivo")
                                  if cur is not None else "—",
                "Estado": "Vida cerrada" if cur is not None else "En uso (vida abierta)",
                "Serie de toneladas": "Dosificación total" if serie == PLANTA else f"Extrusión {linea}",
                "ID paro último cambio": prev["id_paro"],
                "ID paro nuevo cambio": cur["id_paro"] if cur is not None else "",
            }

        regs = [r for _, r in g.iterrows()]
        for prev, cur in zip(regs[:-1], regs[1:]):
            filas.append(fila(prev, cur["inicio"], cur))
        filas.append(fila(regs[-1], corte, None))
    out = pd.DataFrame(filas)
    if out.empty:
        return out
    out["_f"] = pd.to_datetime(out["Última fecha de cambio"], format="%d-%b-%Y %H:%M", errors="coerce")
    out = out.sort_values(["Equipo", "Pieza / Refacción", "_f"]).drop(columns="_f")
    return out


# ------------------------------------------------------------------------------
# 4) PLATO / DADO (taponamiento) y NAVAJAS (desgaste)
# ------------------------------------------------------------------------------
_CAUSA = [("Metal / material extraño", r"METAL|IMAN|TORNILLO|FIERRO|MATERIAL EXTR"),
          ("Maíz / harina gruesa", r"MAIZ|GRANO|GRUES|TROZO|PEDAZO"),
          ("Taponamiento (sin detalle)", r"TAP[OAÓ]|OBSTRU"),
          ("Calidad / figura", r"FIGURA|CALIDAD|SALIENDO MAL|DEFORM")]


def _causa(txt):
    t = ap._norm(txt)
    for n, p in _CAUSA:
        if re.search(p, t):
            return n
    return "Sin causa en la descripción"


def _producto_en(ext: pd.DataFrame, linea_n: str, t):
    """(producto corriendo en t, ¿hubo cambio de producto?) según Extrusión."""
    e = ext[ext["linea_n"] == linea_n]
    act = e[(e["inicio"] <= t) & (e["fin"] > t)]
    ant = e[e["fin"] <= t].sort_values("inicio").tail(1)
    if act.empty:
        act = ant
    if act.empty:
        return "sin dato", False
    prod = act.sort_values("toneladas")["producto"].iloc[-1]
    cambio = act["producto"].nunique() > 1 or (not ant.empty and ant["producto"].iloc[-1] != prod)
    return str(prod), bool(cambio)


def intervalos(eventos: pd.DataFrame, patron: str, contadores, reloj, ventana_h=2.0,
               ext: pd.DataFrame | None = None):
    ev = eventos[eventos["descripcion"].fillna("").apply(ap._norm).str.contains(patron)
                 | eventos["motivo_n"].str.contains(patron)]
    ev = ev[ev["inicio"].notna() & ev["linea_n"].isin(LINEAS.values())].sort_values("inicio")
    det = []
    for ln, g in ev.groupby("linea_n"):
        grupos, act = [], None
        for r in g.itertuples():
            if act is not None and r.inicio - act["fin"] <= timedelta(hours=ventana_h):
                act["fin"] = max(act["fin"], r.fin)
                act["desc"] += " / " + str(r.descripcion)
                act["n"] += 1
            else:
                act = {"inicio": r.inicio, "fin": r.fin, "desc": str(r.descripcion),
                       "n": 1, "linea": r.linea}
                grupos.append(act)
        cont = contadores[ln]
        for prev, cur in zip(grupos[:-1], grupos[1:]):
            ton = cont.entre(prev["fin"], cur["inicio"])
            h = reloj.operacion_entre(ln, prev["fin"], cur["inicio"])
            prod, cambio = _producto_en(ext, ln, cur["inicio"]) if ext is not None else ("", False)
            det.append({"Línea": cur["linea"], "Cambio": _f(cur["inicio"]),
                        "Producto corriendo": prod,
                        "¿Coincide con cambio de producto?": "Sí" if cambio else "No",
                        "Toneladas desde el cambio anterior": round(ton, 1),
                        "Horas de operación desde el anterior": round(h, 1),
                        "Causa en la descripción": _causa(cur["desc"]),
                        "Registros agrupados": cur["n"],
                        "Descripción": cur["desc"][:180]})
    return pd.DataFrame(det)


def resumen_intervalos(det: pd.DataFrame, nombre: str) -> pd.DataFrame:
    filas = []
    for ln, g in det.groupby("Línea"):
        t = g["Toneladas desde el cambio anterior"]
        h = g["Horas de operación desde el anterior"]
        cv = lambda x: x.std() / x.mean() if x.mean() > 0 and len(x) > 1 else np.nan
        filas.append({"Indicador": nombre, "Línea": ln, "Intervalos": len(g),
                      "Mediana (t)": round(t.median(), 0),
                      "P25–P75 (t)": f"{t.quantile(.25):.0f} – {t.quantile(.75):.0f}",
                      "Mediana (h op.)": round(h.median(), 1),
                      "CV toneladas": round(cv(t), 2), "CV horas": round(cv(h), 2),
                      "Intervalos < 50 t": int((t < 50).sum()),
                      "Sin causa": f"{(g['Causa en la descripción'] == 'Sin causa en la descripción').mean():.0%}"})
    return pd.DataFrame(filas)


def taponamiento_por_producto(det: pd.DataFrame, ext: pd.DataFrame) -> pd.DataFrame:
    """Toneladas por taponamiento según el producto que corría (sin contar los
    cambios de plato que coinciden con un cambio de producto)."""
    if det.empty:
        return det
    ton = ext.groupby(["linea_n", "producto"])["toneladas"].sum()
    filas = []
    for (ln, pr), g in det.groupby(["Línea", "Producto corriendo"]):
        n_tap = int((g["¿Coincide con cambio de producto?"] == "No").sum())
        t = float(ton.get((ap._norm(ln), pr), 0.0))
        filas.append({"Línea": ln, "Producto": pr, "Toneladas producidas": round(t, 0),
                      "Cambios de plato": len(g), "…de ellos por cambio de producto": len(g) - n_tap,
                      "Taponamientos": n_tap,
                      "Toneladas por taponamiento": round(t / n_tap, 0) if n_tap else None})
    out = pd.DataFrame(filas)
    out = out[out["Toneladas producidas"] >= 100]       # productos con volumen suficiente
    return out.sort_values("Toneladas por taponamiento", na_position="last")


# ------------------------------------------------------------------------------
# 5) HORAS vs TONELADAS: ¿cuál predice mejor?
# ------------------------------------------------------------------------------
def comparar_medidas(vida: pd.DataFrame) -> pd.DataFrame:
    if vida.empty:
        return pd.DataFrame()
    c = vida[vida["Estado"] == "Vida cerrada"]
    filas = []
    for (eq, pz, ln), g in c.groupby(["Equipo", "Pieza / Refacción", "Línea"]):
        t, h = g["Toneladas producidas en el rango"], g["Horas de operación"]
        filas.append({"Equipo": eq, "Pieza / Refacción": pz, "Línea": ln,
                      "Vidas cerradas": len(g),
                      "Toneladas (prom.)": round(t.mean(), 0),
                      "Horas op. (prom.)": round(h.mean(), 1),
                      "CV toneladas": round(t.std() / t.mean(), 2) if len(g) > 1 else None,
                      "CV horas": round(h.std() / h.mean(), 2) if len(g) > 1 else None,
                      "Lectura": ("Se necesitan ≥ 3 vidas cerradas para comparar"
                                  if len(g) < 3 else
                                  "Toneladas predice mejor" if t.std() / t.mean() < h.std() / h.mean()
                                  else "Horas predice mejor")})
    return pd.DataFrame(filas)


# ------------------------------------------------------------------------------
# 6) ORQUESTACIÓN
# ------------------------------------------------------------------------------
def correr(ruta_xlsx: str) -> dict:
    paros, acrs, cat = ap.cargar_desde_xlsx(ruta_xlsx)
    eventos, info = ap.construir_eventos(paros)
    eventos = ap.unir_cadenas_falla(eventos)
    reloj = ap.RelojOperacion(eventos)
    cierres = ap.construir_cierres(eventos, acrs, paros, cat)
    ext, dos = leer_produccion(ruta_xlsx)
    t0 = eventos["inicio"].min().normalize()
    ext, dos = ext[ext["inicio"] >= t0], dos[dos["inicio"] >= t0]

    cont = {ln: ContadorToneladas(ext[ext["linea_n"] == ln], reloj, ln)
            for ln in LINEAS.values()}
    cont[PLANTA] = ContadorToneladas(dos, None, None)
    corte = min(c.corte for c in cont.values())

    vida = tabla_vida(cierres, cont, reloj, corte)
    plato = intervalos(eventos, r"PLATO|DADO", cont, reloj, ext=ext)
    navajas = intervalos(eventos[~eventos["descripcion"].fillna("").apply(ap._norm)
                                 .str.contains("PLATO|DADO")], r"NAVAJA", cont, reloj, ext=ext)
    solo_tap = plato[plato["¿Coincide con cambio de producto?"] == "No"] if not plato.empty else plato
    resumen = pd.concat([resumen_intervalos(solo_tap, "Toneladas entre taponamientos de plato/dado"),
                         resumen_intervalos(navajas, "Toneladas por juego de navajas")],
                        ignore_index=True)

    turnos = pd.concat([ext, dos])
    prod = (turnos.assign(Serie=turnos["linea_n"].replace({"LINEA 1": "Extrusión L1",
                                                            "LINEA 2": "Extrusión L2"}))
                  .groupby(["Serie", turnos["inicio"].dt.to_period("M").astype(str)])["toneladas"]
                  .sum().round(0).unstack(0).reset_index().rename(columns={"inicio": "Mes"}))
    p99 = ext.groupby(["inicio", "linea_n"])["toneladas"].sum()
    atip = p99[p99 > 80]
    notas = pd.DataFrame({"Nota": [
        f"Datos de paros: {eventos['inicio'].min():%d/%m/%Y} a {eventos['inicio'].max():%d/%m/%Y}. "
        f"Producción hasta {corte:%d/%m/%Y %H:%M}.",
        f"Reemplazos registrados en ACRS: {int(cierres['evento'].isin(['FALLA','PREVENTIVO']).sum())} "
        "(solo Reemplazo reinicia la vida de la pieza).",
        "La vida anterior al primer cambio registrado es desconocida (no hay fecha de instalación); "
        "por eso cada pieza empieza a contar desde su primer cambio en ACRS.",
        "Equipos compartidos (molinos Azteca, 1000 y 1400; dosificación) usan toneladas de Dosificación, "
        "que corre ~15 % arriba de Extrusión.",
        "Dentro del turno del cambio, las toneladas se reparten según el tiempo en que la línea estuvo "
        "corriendo (se excluyen sus paros).",
        f"Turnos con más de 80 t en una línea (posible turno de 12 h o error de captura): {len(atip)}.",
        "Plato / dado: se cambian por taponamiento y se reutilizan tras limpiarlos. El indicador mide "
        "cada cuántas toneladas se tapa el extrusor, no la vida del plato.",
        "Los cambios de plato que coinciden con un cambio de producto (el turno anterior corría otro "
        "producto) no se cuentan como taponamiento: deberían capturarse como «Cambio de Producto».",
        "CV = desviación estándar / promedio. Entre horas y toneladas, la medida con CV más bajo es la "
        "que mejor anticipa el siguiente cambio.",
    ]})
    return {"Vida por toneladas": vida, "Horas vs toneladas": comparar_medidas(vida),
            "Plato y navajas - resumen": resumen,
            "Taponamiento por producto": taponamiento_por_producto(plato, ext),
            "Plato y dado - detalle": plato,
            "Navajas - detalle": navajas, "Producción usada": prod, "Notas": notas}


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--xlsx", required=True)
    a.add_argument("--salida", default=ap.CARPETA_SALIDA)
    args = a.parse_args()
    r = correr(args.xlsx)
    os.makedirs(args.salida, exist_ok=True)
    ruta = os.path.join(args.salida, "vida_por_toneladas.xlsx")
    with pd.ExcelWriter(ruta, engine="openpyxl") as xw:
        for n, d in r.items():
            d.to_excel(xw, sheet_name=n[:31], index=False)
            ws = xw.sheets[n[:31]]
            for i, c in enumerate(d.columns, 1):
                largo = max([len(str(c))] + [len(str(v)) for v in d[c].head(200)])
                ws.column_dimensions[ws.cell(1, i).column_letter].width = min(max(10, largo + 2), 60)
            ws.freeze_panes = "A2"
    for n in ("Plato y navajas - resumen", "Taponamiento por producto"):
        print(f"\n== {n} ==")
        print(r[n].to_string(index=False))
    print(f"\nReporte: {ruta}")


if __name__ == "__main__":
    main()
