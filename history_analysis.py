"""Read-only views of archived public CORE scores and actual forward observations."""
from datetime import date, timedelta
from pathlib import Path

from live_data import CURRENCIES, FACTORS, MODEL
from signal_history import load_public_history


def _read(ui, base, quote):
    if base not in CURRENCIES or quote not in CURRENCIES or base == quote:
        ui.info("Bitte zwei unterschiedliche Währungen für den Vergleich auswählen.")
        return None
    try:
        # Older workers can still have the previous reader in memory.
        import signal_history
        options = ({"pair": (base, quote)}
                   if getattr(signal_history, "SUPPORTS_PAIR_HISTORY", False) else {})
        return load_public_history(Path(__file__).with_name("live_signals.json"), **options)
    except (OSError, ValueError, RecursionError):
        ui.warning("Die Historie konnte nicht sicher gelesen werden. Die Auswertung bleibt gesperrt.")
        return None


def _explain_holds(ui, row, newer=None):
    """Read only fixed historical labels, including during a rolling update."""
    import signal_history
    labels = getattr(signal_history, "archived_gap_labels", None)
    if not callable(labels):
        return
    newer_labels = labels(newer) if newer else ()
    reasons = [reason for reason in labels(row) if reason not in newer_labels]
    if reasons:
        ui.caption(f"{row['currency']} am {_date(row['date'])} · " + " / ".join(reasons))


def _date(day):
    return date.fromisoformat(day).strftime("%d.%m.%Y")


def archived_inflation_time(record):
    """Format only the separate check added by the verified archive projection."""
    if not isinstance(record, dict) or record.get("currency") not in ("GBP", "CAD"):
        return None
    from live_data import _strict_stamp
    stamp = _strict_stamp(record.get("archived_inflation_check"))
    if stamp is None:
        return None
    for field in ("missing_factors", "hourly_without_timestamp"):
        if not isinstance(record.get(field), list) or "Inflation" in record[field]:
            return None
    completed = _strict_stamp(record.get("collector_completed_at"))
    checked = _strict_stamp(record.get("eligibility_checked_at"))
    if (completed and checked and stamp <= completed <= checked
            and checked - stamp < timedelta(hours=1)):
        return stamp
    return None


def _points(value):
    if value is None:
        return "N/A"
    text = f"{value:+.2g}" if 0 < abs(value) < 0.005 else f"{value:+.2f}"
    return text.replace(".", ",")


def pair_history_gap(currencies):
    """Explain a missing pair history from the validated currency projection only."""
    if not currencies:
        return "Für den Paarvergleich fehlen geprüfte Währungsstände im Archiv."
    by_batch = {}
    common = set(FACTORS)
    for _, record in currencies:
        missing = record["missing_factors"]
        common.intersection_update(missing)
        if record["data_quality"] == 100 and not missing and record["core_score"] is not None:
            batch = (record["date"], record["collector_completed_at"])
            by_batch.setdefault(batch, set()).add(record["currency"])
    if any(len(codes) >= 2 for codes in by_batch.values()):
        return ("Es gibt vollständig belegte Währungen aus demselben Lauf. Für ein auswertbares Paar "
                "müssen auch die gewählte Kombination, der Einstiegskurs und der gespeicherte "
                "Signalstand zusammenpassen.")
    note = ("In den geprüften Archivdaten erreichten nie zwei Währungen im selben Lauf "
            "die erforderlichen 100 % CORE-Abdeckung.")
    if common:
        labels = ", ".join("BIP" if name == "GDP" else name for name in FACTORS if name in common)
        verb = "fehlte" if len(common) == 1 else "fehlten"
        coverage = f"in allen {len(currencies)} Währungsständen" if len(currencies) != 1 else "im einzigen Währungsstand"
        note += f" {labels} {verb} {coverage}."
    return note


def _comparison(current, previous):
    """Compare adjacent verified observations, never jump over a change of basis."""
    if previous is None:
        return None, "Kein früherer geprüfter Stand vorhanden."
    if (previous["currency"] != current["currency"]
            or previous["model_version"] != current["model_version"]):
        return None, "Währung oder Modell weicht ab."
    if previous["date"] >= current["date"] or (
            previous["collector_completed_at"] >= current["collector_completed_at"]):
        return None, "Es fehlen zwei zeitlich aufeinanderfolgende Datenläufe."
    if set(current["missing_factors"]) != set(previous["missing_factors"]):
        return None, "Die verfügbaren Faktoren haben sich geändert."
    if current.get("provisional_factors", []) != previous.get("provisional_factors", []):
        return None, "Die Kennzeichnung als amtlich vorläufig hat sich geändert."
    if current["core_score"] is None or previous["core_score"] is None:
        return None, "Die Abdeckung lag bei mindestens einem Stand unter 50 %."
    return current["core_score"] - previous["core_score"], None


def render_history_comparison(ui, base, quote):
    ui.subheader("Historischer CORE-Vergleich")
    history = _read(ui, base, quote)
    if history is None:
        return
    currencies, _, _ = history
    by_code = {code: {} for code in (base, quote)}
    for _, record in currencies:
        if record["currency"] in by_code:
            by_code[record["currency"]][record["date"]] = record
    dates = sorted(set(by_code[base]) | set(by_code[quote]), reverse=True)
    if not dates:
        ui.info("Für diese Währungen fehlen geprüfte historische Stände.")
        return
    ui.caption(f"{MODEL} · {_date(dates[-1])} bis {_date(dates[0])} · {len(dates)} Stichtage. "
               "Verglichen wird je Währung mit dem vorherigen belegten Stand. "
               "Die Punktänderung misst keine Wechselkursrendite.")
    day = ui.selectbox("Stichtag der Aufzeichnung (UTC)", dates, format_func=_date,
                       key="fx_history_as_of")
    if date.fromisoformat(day).weekday() >= 5:
        ui.caption("Wochenendstand · Das Datum bezeichnet die Archivprüfung in UTC. "
                   "Es belegt keinen neuen Börsenschluss oder Kurs an diesem Tag.")
    for code, col in zip((base, quote), ui.columns(2)):
        records = by_code[code]
        current = records.get(day)
        if current is None:
            col.info(f"{code} · Für diesen Stichtag fehlt ein geprüfter Stand.")
            continue
        prior_day = max((d for d in records if d < day), default=None)
        prior = records.get(prior_day)
        change, reason = _comparison(current, prior)
        delta = None if change is None else f"{_points(change)} Punkte"
        col.metric(f"{code} · Archiv am {_date(day)}", _points(current["core_score"]),
                   delta=delta, delta_color="off")
        missing = ", ".join(current["missing_factors"]) or "keine"
        col.caption(f"Abdeckung {current['data_quality']:g} % · Fehlend {missing}")
        if current["core_score"] is None and current["data_quality"] < 50:
            col.caption("Am gewählten Stichtag lag die Abdeckung unter 50 %. "
                        "Spätere Bestätigungen ändern den damaligen Stand nicht.")
        _explain_holds(col, current)
        if prior:
            _explain_holds(col, prior, current)
        for dated in (current, prior):
            if dated and dated.get("provisional_factors"):
                col.caption(f"{_date(dated['date'])} · Amtlich vorläufig · "
                            + ", ".join(dated["provisional_factors"]))
            stamp = archived_inflation_time(dated)
            if stamp is not None:
                col.caption(f"{_date(dated['date'])} · Inflationsprüfung aus dem Sammellauf "
                            f"vom {stamp:%d.%m.%Y} um {stamp.time().isoformat()} UTC.")
            if dated and dated["hourly_without_timestamp"]:
                col.caption(f"{_date(dated['date'])} · Einzelne Prüfzeit fehlt für "
                            + ", ".join(dated["hourly_without_timestamp"]) + ".")
        if prior:
            col.caption(f"Vergleich vom {_date(prior_day)} · CORE {_points(prior['core_score'])} "
                        f"· Abdeckung {prior['data_quality']:g} %")
        if reason:
            col.caption("Kein Vergleich möglich. " + reason)
        else:
            changed = []
            for name in FACTORS:
                value = current["factor_scores"][name]
                if value is not None:
                    difference = value - prior["factor_scores"][name]
                    if abs(difference) >= 0.005:
                        changed.append(f"{name} {_points(difference)}")
            col.caption("Faktoränderungen in Punkten · " + " · ".join(changed) if changed else
                        "Keine Faktoränderung ab 0,005 Punkten.")
    ui.caption("Die Werte beruhen auf damals gespeicherten Beobachtungen. "
               "Bei Lücken können mehrere Tage zwischen zwei Ständen liegen.")


def render_forward_status(ui, base, quote):
    ui.subheader("Beobachtete Paarergebnisse")
    history = _read(ui, base, quote)
    if history is None:
        return
    currencies, pairs, excluded = history
    pair = f"{base}/{quote}"
    selected = [row for row in pairs if row["FX-Paar"] == pair]
    if not selected:
        ui.info(f"{pair} · Keine auswertbare Paaraufzeichnung. Erforderlich sind "
                "100 % CORE für beide Währungen im selben Lauf und ein gültiger Einstiegskurs.")
        for code in (base, quote):
            # The public projection is newest first. Historical evidence is not a live check.
            latest = next((r for _, r in currencies if r["currency"] == code), None)
            if latest:
                missing = ", ".join(latest["missing_factors"]) or "keine"
                ui.caption(f"{code} · Letzter archivierter Stand vom {_date(latest['date'])} · "
                           f"{latest['data_quality']:g} % Abdeckung · Fehlend {missing}")
                _explain_holds(ui, latest)
                if latest.get("provisional_factors"):
                    ui.caption(f"{code} · Amtlich vorläufig · " + ", ".join(latest["provisional_factors"]))
        if excluded["invalid_entry"]:
            ui.caption(f"Im gesamten Archiv wurden {excluded['invalid_entry']} Paaraufzeichnungen "
                       "wegen ungültiger Einstiegskurse ausgeschlossen.")
        return
    directional = [row for row in selected if row["Signal"] != "NEUTRAL"]
    ui.caption(f"{pair} · {_date(selected[-1]['Datum'])} bis {_date(selected[0]['Datum'])} · "
               f"{len(selected)} Aufzeichnungen, davon {len(selected) - len(directional)} neutral.")
    if not directional:
        ui.info("Nur neutrale Beobachtungen vorhanden. Für diese gibt es keine Handelsrendite.")
        return
    complete = sum(row["Status"] == "COMPLETED" for row in directional)
    ui.write(f"Mit Richtung · {complete} vollständig erfasst · {len(directional) - complete} noch offen")
    ui.caption("Je Zeitraum zählen nur Beobachtungen mit Richtung. Ein Ergebnis mit 0 % ist ausgewertet. "
               "Die Zeiträume zählen beobachtete Handelstage ab dem Einstieg.")
    for col, horizons in zip(ui.columns(2), ((1, 3, 5), (10, 15, 20))):
        for horizon in horizons:
            pending = sum(row[f"Rendite {horizon}T"] == "Offen" for row in directional)
            label = "1 Handelstag" if horizon == 1 else f"{horizon} Handelstage"
            col.write(f"**{label}** · {len(directional) - pending} ausgewertet · {pending} offen")
    ui.caption("Die Einzelwerte stehen in der Signalhistorie. Die Anzahl ist keine Trefferquote.")
