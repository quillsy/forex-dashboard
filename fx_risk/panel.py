"""Isolated Streamlit view of daily FX risk. Only numeric summaries enter the browser."""
from base64 import b64encode
from hashlib import sha256
from html import escape
import json
from pathlib import Path
import re

from . import context, ecb_input

ASSETS = {
    "frame.html": "0c1e12cd3e721dc847b838eb5a9e59b314325fb8bb0683cf82724d8902665f52",
    "model.js": "dab89cedc6a765b141973410b95c983cd3623b9eabf7adfebf63bd9bd947c881",
    "screen.js": "5043166c7bcca394a99ca80cf64643e42fb60c79044fd4c588e5a58b723a439d",
    "styles.css": "2c46fee3b256faedb551001415815f4560b08084fb552b1d114ef002d1e8eb30"
}


# The private outer frame and opaque content frame exchange only a height in pixels.
# Nothing from the calculation or the input fields is sent back to Python.
_RESIZE = """(() => {
  function receive(event) {
    if (event.source !== parent || event.data !== 'fx:measure' || event.ports.length !== 1) return;
    removeEventListener("message", receive);
    const port = event.ports[0];
    const main = document.querySelector("main");
    let last = 0;
    function fit(){
      const n = Math.ceil(main.getBoundingClientRect().height);
      if (n > 0 && n !== last) { last = n; port.postMessage(n); }
    }
    const observer = new ResizeObserver(fit);
    observer.observe(main);
    fit();
  }
  addEventListener("message", receive);
})();"""

_SHELL = """<!doctype html><html lang="de"><head><meta charset="utf-8">
<style>html,body{margin:0;padding:0}iframe{display:block;width:100%;border:0}</style></head>
<body><iframe id="risk" title="Risiko und Szenarien" sandbox="allow-scripts"
referrerpolicy="no-referrer" height="850"></iframe>
<script>
const frame = document.getElementById("risk");
frame.addEventListener("load", () => {
  const pipe = new MessageChannel();
  pipe.port1.onmessage = e => {
    if (Number.isInteger(e.data) && e.data > 0 && e.data <= 6000)
      frame.height = String(e.data + 3);
  };
  frame.contentWindow.postMessage("fx:measure", "*", [pipe.port2]);
}, {once:true});
</script></body></html>"""


def _container(document):
    # The only extra authorized script measures the size of the reviewed local panel.
    integrity = b64encode(sha256(_RESIZE.encode()).digest()).decode()
    locked = document.replace("script-src ", "script-src 'sha256-" + integrity + "' ", 1)
    locked = locked.replace("</body>", "<script>" + _RESIZE + "</script></body>", 1)
    return _SHELL.replace('height="850"', 'height="850" srcdoc="' + escape(locked, quote=True) + '"', 1)


def _asset(name):
    path = Path(__file__).resolve().parent / "ui" / name
    if path.resolve() != path or not path.is_file() or path.stat().st_size > 96_000:
        raise ValueError("Darstellung fehlt")
    blob = path.read_bytes()
    if sha256(blob).hexdigest() != ASSETS[name]:
        raise ValueError("Darstellung weicht ab")
    return blob.decode("utf-8")


def _checksum(text):
    return b64encode(sha256(text.encode("utf-8")).digest()).decode("ascii")


def document(model):
    # All strings in this model are local field names, currency codes and ISO dates.
    payload = json.dumps(model, ensure_ascii=True, separators=(",", ":"), allow_nan=False)
    if len(payload) > 750_000 or re.search(r'[<>&/\\@]', payload):
        raise ValueError("Ungültiges Datenformat")
    template = _asset("frame.html")
    style = _asset("styles.css").strip()
    code = "\n".join((_asset("model.js"), "(function(localModel){",
                      _asset("screen.js"), "})(" + payload + ");"))
    for name, value in (("JS", _checksum(code)), ("CSS", _checksum(style)),
                        ("STYLE", style), ("SCRIPT", code)):
        token = "@@" + name + "@@"
        if template.count(token) != 1:
            raise ValueError("Vorlage unvollständig")
        template = template.replace(token, value)
    if (template.count("<script>") != 1 or template.count("</script>") != 1
            or "connect-src 'none'" not in template
            or re.search(r"https?://|<form\b|<iframe\b|\bfetch\s*\(|localStorage"
                         r"|sendBeacon|XMLHttpRequest|document\.cookie|window\.parent"
                         r"|WebSocket|window\.open|sessionStorage|<object\b", template, re.I)):
        raise ValueError("Externe Verbindung nicht erlaubt")
    return template


def build_model(dates, rows):
    from . import risk_math, risk_review
    if ecb_input.CCY != risk_math.CCY:
        raise ValueError("Abweichende Währungsbasis")
    model = risk_math.aggregate(dates, rows)
    model.update(risk_review.review(dates, rows))
    return model


def build_frame(dates, rows):
    return _container(document(build_model(dates, rows)))


_CAUSE = {
    "bulletin": "Die sieben Tageskurse der EZB sind für diesen Stand noch nicht vollständig bestätigt.",
    "revision": "Die Tagesmeldung ist für die ausgewählte Datenversion noch nicht bestätigt.",
    "checking": "Das EZB-Archiv wird geprüft. Die Anzeige aktualisiert sich beim nächsten Seitenaufruf automatisch.",
    "clock": "Der Referenztag hat während der Prüfung gewechselt.",
    "paused": "Die Abfrage bei der EZB pausiert vorübergehend.",
    "missing": "Das EZB-Archiv ist gerade nicht erreichbar.",
    "delayed": "Im EZB-Archiv fehlt die erwartete Veröffentlichung noch.",
    "early": "Der neue Referenztag wird ab 16 Uhr Frankfurter Zeit geprüft.",
    "invalid": "Die Kurshistorie hat die Vollständigkeitsprüfung nicht bestanden.",
    "mismatch": "Tagesmeldung und Archiv widersprechen sich. Die Ansicht bleibt bis zum bestätigten Abgleich gesperrt.",
    "history_mismatch": "Für einen früheren Referenztag ist der Widerspruch zwischen Tagesmeldung und Archiv noch offen.",
    "calculation": "Die Auswertung konnte nicht vollständig geprüft werden.",
}


def _show(ui, bulletin, fallback, version):
    if ui.toggle("Risiko und Szenarien einblenden", value=False, key="fx_risk_daily_view",
                 help="Korrelation, Volatilität, Marktphasen, Value at Risk, Monte Carlo und Risk Parity. "
                      "Nur zur Analyse. Der Server prüft den fälligen EZB-Stand. Bei einem neuen Stand werden die Eingaben zurückgesetzt.") is not True:
        return
    try:
        # The host already revalidates the open page. No separate permanent timer or scheduled job.
        view = context.current(bulletin, fallback, version)
        if view.current is None:
            reason = _CAUSE.get(view.status, _CAUSE["missing"])
            message = f"{reason} Erwarteter EZB-Stand {view.due:%d.%m.%Y}."
            if view.conflict_day:
                message += f" Abweichung vom {view.conflict_day:%d.%m.%Y}."
            if view.previous:
                message += f" Letzter geprüfter Stand {view.previous:%d.%m.%Y}."
            if view.exhausted:
                message += " Die Versuche für diesen Stand sind ausgeschöpft. Die nächste Prüfung erfolgt am nächsten Referenztag."
            elif view.retry_at:
                message += f" Erneute Prüfung frühestens am {view.retry_at:%d.%m.%Y um %H:%M UTC}."
            if view.status in ("bulletin", "checking", "revision"):
                ui.info(message)
            else:
                ui.warning(message + " Für diesen Stand werden keine Schätzwerte angezeigt.")
            return
        snap = view.current
        verification = "7 von 7 Kursen mit der Tagesmeldung abgeglichen"
        ui.caption(f"EZB-Archiv vom {snap.day:%d.%m.%Y} · abgerufen am "
                   f"{snap.fetched:%d.%m.%Y um %H:%M UTC} · {verification}.")
        ui.iframe(snap.frame, width="stretch", height="content")
    except Exception:
        ui.warning("Die Risikoanalyse ist vorübergehend nicht verfügbar. Der übrige Marktkontext bleibt nutzbar.")


def show_panel(ui, bulletin, fallback=None):
    if callable(getattr(ui, "fragment", None)) and callable(getattr(ui, "iframe", None)):
        ui.fragment(_show)(ui, bulletin, fallback, context.selected() if bulletin else None)
    else:
        ui.caption("Die Risikoansicht benötigt eine aktuelle Streamlit-Version.")
