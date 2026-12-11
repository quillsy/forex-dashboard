"""Operator-only options status. No credentials, IO, prices or provider client."""


def render_private_options_status(st, reader=None, *, operator_authorized=False):
    """The optional reader must come from trusted backend wiring, never UI input.

    Production callers currently pass no reader: importing/rerendering cannot
    enable a feed. An injected response is not a data or licence qualification.
    No payload is returned to the page, printed, exported or cached here.
    """
    if operator_authorized is not True:
        return
    if reader is None:
        st.caption("Privater Optionsdatenweg vorbereitet; noch kein HTTPS-Relay verbunden.")
        return
    try:
        response = reader.read(operator_authorized=True)
    except Exception as error:
        if error.args == ("source_quarantined",):
            st.warning("Optionsquelle gesperrt: Quellen-/Kontozustand erfordert Prüfung.")
        else:
            st.warning("Privater Options-Snapshot derzeit nicht verlässlich verfügbar.")
        return
    if response is None:
        st.warning("Privater Options-Snapshot derzeit nicht verlässlich verfügbar.")
        return
    st.caption("Private Antwort empfangen. Optionswerte bleiben bis zur gesonderten "
               "Quellen- und Metadatenfreigabe gesperrt; keine CORE- oder Signalfreigabe.")
