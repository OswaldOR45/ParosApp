"""Planta PF: entrada de la aplicación.   streamlit run app.py"""
import json
import logging
from pathlib import Path

import streamlit as st

from datos.almacen import Almacen, Local, Sheets
from datos.planta import Planta
from nucleo.config import MANDOS, NOMBRE_ROL
from vistas import acceso, administracion, odoo, operador, trazabilidad, validar
from vistas.comun import estilo

st.set_page_config(page_title="Planta PF", page_icon="🏭", layout="centered")


@st.cache_resource
def planta() -> Planta:
    try:
        s = st.secrets.to_dict()
    except FileNotFoundError as e:
        if "parsing" in str(e):          # el archivo existe pero está mal escrito
            st.error("secrets.toml está mal escrito, por eso no me conecto a Google Sheets. "
                     "Revisa que cada línea sea  nombre = \"valor\",  sin llaves { } ni comas al final.")
            st.stop()
        s = {}
    if s:
        a = Almacen(Sheets(s["gcp_service_account"], s["app"]["base_key"], s["app"]["privado_key"]))
        a.preparar()             # agrega hojas o columnas que falten; no borra ni cambia datos
        return Planta(a)
    semilla = json.loads((Path(__file__).parent / "datos/semilla.json").read_text(encoding="utf-8"))
    return Planta(Almacen(Local(semilla=semilla), segundos_cache=0))


def main():
    estilo()
    p = planta()
    local = isinstance(p.a.r, Local)
    if local:
        st.caption("**Modo local:** datos de prueba en esta PC, no en Google Sheets.")
    yo = st.session_state.get("yo")
    if yo and not p.sigue_activo(yo):
        st.session_state.clear()
        yo = None
    if not yo:
        acceso.ver(p, local)
        return

    P = st.Page
    if yo["rol"] in MANDOS:
        paginas = [P(lambda: validar.ver(p, yo), title="Validar turno", icon=":material/fact_check:", url_path="validar"),
                   P(lambda: odoo.ver(p, yo), title="Para Odoo", icon=":material/list_alt:", url_path="odoo"),
                   P(lambda: trazabilidad.ver(p, yo), title="Trazabilidad", icon=":material/search:", url_path="lote"),
                   P(lambda: administracion.ver(p, yo), title="Administración", icon=":material/settings:", url_path="admin")]
        pag = st.navigation(paginas)
    else:
        pag = st.navigation([P(lambda: operador.ver(p, yo), title="Mi turno", url_path="turno")], position="hidden")
    barra = st.container(horizontal=True, vertical_alignment="center", horizontal_alignment="distribute")
    barra.markdown(f"**{yo['nombre']}**  \n:gray[{NOMBRE_ROL[yo['rol']]}"
               + (f", grupo {yo['grupo']}]" if yo["grupo"] else "]"))
    if barra.button("Salir"):
        st.session_state.clear()
        st.rerun()
    pag.run()


try:
    main()
except (ConnectionError, TimeoutError, OSError):
    logging.exception("Sin conexión con la base")
    st.error("No hay conexión con la base de datos. Revisa el WiFi y vuelve a intentar.")
except Exception as e:                                   # noqa: BLE001
    if type(e).__module__.startswith("gspread"):
        logging.exception("Error de Google Sheets")
        st.error("Google Sheets no respondió. Espera un minuto y vuelve a intentar; lo ya enviado está guardado.")
    else:
        raise