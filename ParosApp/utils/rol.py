"""
Rol de turnos: lógica pura (sin Streamlit) para la pestaña «Rol de turnos».

Conceptos
---------
- Día de turno D: de las 05:00 del día D a las 05:00 del día D+1 (el turno
  nocturno lleva la fecha del día en que EMPIEZA, igual que Producción).
- Cada grupo, cada día, tiene un estado:
    · normal       → 8 h sin horario (la app usa los cortes 05/13/21)
    · descanso     → 0 h
    · especial     → horas + horario (entrada/salida), p. ej. 12 h 17:00–05:00
    · sin_horario  → horas distintas de 8 capturadas antes de que existiera el
                     horario (registros viejos)
- ROL_TURNOS solo guarda EXCEPCIONES; lo que no está registrado es normal.
- Cobertura del día: con horarios se buscan HUECOS (horas sin nadie) y
  TRASLAPES (dos grupos a la vez = horas extra). Los grupos «normal» se acomodan
  en los cortes 05-13 / 13-21 / 21-05 que menos choquen con los especiales.
"""
from __future__ import annotations

from datetime import date, timedelta
from itertools import combinations

import pandas as pd

from config import settings

GRUPOS = ["A", "B", "C"]
MIN_DIA = 1440
PASO_MIN = 15            # selector de hora en pasos de 15 minutos
HORA_CORTE = settings.INTERVALOS_TURNO[0][0]          # "05:00"

# Atajos de un toque: etiqueta -> (horas, entrada, salida)
PRESETS = {
    "No trabajó": (0, "", ""),
    "Normal 8 h": (8, "", ""),
    "12 h día 05–17": (12, "05:00", "17:00"),
    "12 h noche 17–05": (12, "17:00", "05:00"),
}
PERSONALIZADO = "Personalizado"
DIAS_CORTO = ["Lun", "Mar", "Mié", "Jue", "Vie", "Sáb", "Dom"]


# ---------------------------------------------------------------- horas
def a_min(hhmm) -> int | None:
    """'17:30' -> 1050. Vacío o inválido -> None."""
    s = str(hhmm or "").strip()
    if ":" not in s:
        return None
    try:
        h, m = map(int, s.split(":")[:2])
    except ValueError:
        return None
    if not (0 <= h <= 24 and 0 <= m < 60):
        return None
    return (h * 60 + m) % MIN_DIA


def a_hhmm(minutos: int) -> str:
    m = int(minutos) % MIN_DIA
    return f"{m // 60:02d}:{m % 60:02d}"


CORTE = a_min(HORA_CORTE)


def rel(minuto_del_dia: int) -> int:
    """Minutos desde las 05:00 del día de turno (0..1439)."""
    return (minuto_del_dia - CORTE) % MIN_DIA


def duracion_min(entrada, salida) -> int:
    """Minutos entre entrada y salida; si la salida es menor, cruza medianoche.
    Entrada = salida se toma como 24 h."""
    a, b = a_min(entrada), a_min(salida)
    if a is None or b is None:
        return 0
    d = (b - a) % MIN_DIA
    return d or MIN_DIA


def horas_de(entrada, salida) -> float:
    return round(duracion_min(entrada, salida) / 60, 2)


def intervalo(entrada, salida) -> tuple[int, int] | None:
    """Intervalo relativo al día de turno: (inicio, fin) con 0 = 05:00.
    `fin` puede pasar de 1440 si el turno termina después de las 05:00 del día
    siguiente (ese pedazo se cruza con el día siguiente)."""
    a = a_min(entrada)
    if a is None:
        return None
    ini = rel(a)
    return ini, ini + duracion_min(entrada, salida)


# ----------------------------------------------------------- estado del rol
def _registro_normal(fecha, grupo):
    return {"fecha": fecha, "grupo": grupo, "horas": float(settings.HORAS_TURNO_NORMAL),
            "ini": "", "fin": "", "nota": "", "registrado": "", "tipo": "normal"}


def clasificar(horas: float, ini: str, fin: str) -> str:
    if horas == 0:
        return "descanso"
    if ini and fin:
        return "especial"
    if abs(horas - settings.HORAS_TURNO_NORMAL) < 1e-6:
        return "normal"
    return "sin_horario"


def estado_rol(rol: pd.DataFrame, fechas) -> dict:
    """{(fecha, grupo): registro} para todas las fechas pedidas y los 3 grupos.
    Lo no registrado en ROL_TURNOS = turno normal de 8 h."""
    out = {(f, g): _registro_normal(f, g) for f in fechas for g in GRUPOS}
    if rol is None or rol.empty:
        return out
    fset = set(fechas)
    for r in rol.itertuples(index=False):
        if r.fecha not in fset or r.grupo not in GRUPOS:
            continue
        ini = str(getattr(r, "hora_inicio", "") or "")
        fin = str(getattr(r, "hora_fin", "") or "")
        h = float(r.horas)
        out[(r.fecha, r.grupo)] = {
            "fecha": r.fecha, "grupo": r.grupo, "horas": h, "ini": ini, "fin": fin,
            "nota": str(getattr(r, "nota", "") or ""),
            "registrado": str(getattr(r, "registrado", "") or ""),
            "tipo": clasificar(h, ini, fin),
        }
    return out


def etiqueta_preset(reg: dict) -> str:
    """Qué atajo corresponde a un registro (para preseleccionar la edición)."""
    for nombre, (h, i, f) in PRESETS.items():
        if abs(reg["horas"] - h) < 1e-6 and reg["ini"] == i and reg["fin"] == f:
            return nombre
    if reg["tipo"] == "normal":
        return "Normal 8 h"
    if reg["tipo"] == "descanso":
        return "No trabajó"
    return PERSONALIZADO


# ---------------------------------------------------------------- cobertura
def _union(intervalos):
    tramos = sorted((max(0, a), min(MIN_DIA, b)) for a, b in intervalos if b > 0 and a < MIN_DIA)
    out = []
    for a, b in tramos:
        if b <= a:
            continue
        if out and a <= out[-1][1]:
            out[-1] = (out[-1][0], max(out[-1][1], b))
        else:
            out.append((a, b))
    return out


def _solape(x, y) -> int:
    return max(0, min(x[1], y[1], MIN_DIA) - max(x[0], y[0], 0))


def cobertura_dia(estado: dict, fecha: date) -> dict:
    """
    Revisa el día de turno `fecha`. Devuelve:
      modo        : 'horario' (se revisan huecos y traslapes) | 'suma' (hay
                    registros sin horario: solo se puede revisar la suma) |
                    'paro' (nadie trabajó)
      barras      : [(etiqueta, ini, fin, clase)] para dibujar la línea de tiempo
                    clase ∈ especial | normal | arrastre
      huecos      : [(ini, fin)] sin ningún grupo
      traslapes   : [(etq1, etq2, ini, fin)]
      min_hueco, min_extra, suma_h, ok, texto
    """
    del_dia = [estado[(fecha, g)] for g in GRUPOS]
    previo = fecha - timedelta(days=1)
    barras = []

    # Turnos del día anterior que se pasan de las 05:00 de hoy (p. ej. 21:00–09:00)
    for g in GRUPOS:
        r = estado.get((previo, g))
        if r and r["tipo"] == "especial":
            iv = intervalo(r["ini"], r["fin"])
            if iv and iv[1] > MIN_DIA:
                barras.append((f"{g} (turno de ayer)", 0, iv[1] - MIN_DIA, "arrastre"))

    suma_h = sum(r["horas"] for r in del_dia)
    if all(r["tipo"] == "descanso" for r in del_dia) and not barras:
        return {"modo": "paro", "barras": [], "huecos": [], "traslapes": [], "min_hueco": 0,
                "min_extra": 0, "suma_h": 0, "ok": True, "texto": "Sin operación (paro de planta)",
                "corto": "Paro de planta"}

    if any(r["tipo"] == "sin_horario" for r in del_dia):
        ok = abs(suma_h - 24) < 0.01
        return {"modo": "suma", "barras": [], "huecos": [], "traslapes": [], "min_hueco": 0,
                "min_extra": 0, "suma_h": suma_h, "ok": ok,
                "texto": (f"{suma_h:g} h ✔" if ok else
                          f"Suman {suma_h:g} h (sin horario; deben ser 24 h)"),
                "corto": f"✔ {suma_h:g} h" if ok else f"⚠ {suma_h:g} h"}

    for r in del_dia:
        if r["tipo"] == "especial":
            a, b = intervalo(r["ini"], r["fin"])
            barras.append((r["grupo"], a, b, "especial"))

    # Grupos normales: a los cortes 05-13 / 13-21 / 21-05 que menos choquen
    normales = [r["grupo"] for r in del_dia if r["tipo"] == "normal"]
    if normales:
        cortes = [(rel(a_min(i)), rel(a_min(i)) + duracion_min(i, f))
                  for i, f in settings.INTERVALOS_TURNO]
        ocupado = [(a, b) for _, a, b, _ in barras]
        libres = sorted(cortes, key=lambda c: (sum(_solape(c, o) for o in ocupado), c[0]))
        etq = "Turno normal" + (f" ({normales[0]})" if len(normales) == 1
                                else f" ({' / '.join(normales)})")
        for c in libres[:len(normales)]:
            barras.append((etq, c[0], c[1], "normal"))

    tramos = [(a, b) for _, a, b, _ in barras]
    union = _union(tramos)
    huecos, cursor = [], 0
    for a, b in union:
        if a > cursor:
            huecos.append((cursor, a))
        cursor = max(cursor, b)
    if cursor < MIN_DIA:
        huecos.append((cursor, MIN_DIA))
    huecos = [h for h in huecos if h[1] - h[0] >= 1]

    traslapes = []
    for (e1, a1, b1, c1), (e2, a2, b2, c2) in combinations(barras, 2):
        if c1 == c2 == "normal":
            continue                      # cortes normales no se traslapan entre sí
        s = _solape((a1, b1), (a2, b2))
        if s >= 1:
            traslapes.append((e1, e2, max(a1, a2), max(a1, a2) + s))

    min_hueco = sum(b - a for a, b in huecos)
    min_extra = sum(b - a for _, _, a, b in traslapes)
    if min_hueco:
        texto = f"Hueco {min_hueco / 60:g} h"
        corto = f"⚠ Hueco {min_hueco / 60:g} h"
    elif min_extra:
        texto = f"24 h ✔ · +{min_extra / 60:g} h extra"
        corto = f"✔ +{min_extra / 60:g} h extra"
    else:
        texto = corto = "24 h ✔"
    return {"modo": "horario", "barras": barras, "huecos": huecos, "traslapes": traslapes,
            "min_hueco": min_hueco, "min_extra": min_extra, "suma_h": suma_h,
            "ok": min_hueco == 0, "texto": texto, "corto": corto}


def hora_rel(minutos_rel: int) -> str:
    """Minutos desde las 05:00 -> 'HH:MM' de reloj."""
    return a_hhmm(CORTE + minutos_rel)


# ---------------------------------------------------------------- plantillas
def plantilla_vacaciones(ini: date, fin: date, sale: str, de_dia: str, nota: str = "") -> list[dict]:
    """El grupo `sale` descansa; `de_dia` cubre 05–17 y el otro 17–05."""
    otro = next(g for g in GRUPOS if g not in (sale, de_dia))
    nota = nota or f"Vacaciones grupo {sale}"
    filas = []
    for d in pd.date_range(ini, fin, freq="D").date:
        filas.append({"fecha": d, "grupo": sale, "horas": 0, "hora_inicio": "", "hora_fin": "", "nota": nota})
        filas.append({"fecha": d, "grupo": de_dia, "horas": 12, "hora_inicio": "05:00",
                      "hora_fin": "17:00", "nota": nota})
        filas.append({"fecha": d, "grupo": otro, "horas": 12, "hora_inicio": "17:00",
                      "hora_fin": "05:00", "nota": nota})
    return filas


def plantilla_paro_planta(ini: date, fin: date, nota: str = "") -> list[dict]:
    nota = nota or "Paro de planta"
    return [{"fecha": d, "grupo": g, "horas": 0, "hora_inicio": "", "hora_fin": "", "nota": nota}
            for d in pd.date_range(ini, fin, freq="D").date for g in GRUPOS]
