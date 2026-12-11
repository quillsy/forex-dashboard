# Economic Surprise – getrennte erste Research-Version

## Bedienung

Unter **Research & Modelle → Quellenforschung → Economic Surprise & Optionskontext**.
Die Eingabe und sämtliche privaten Journalwerte werden ausschließlich nach der
bestehenden Betreiberanmeldung angezeigt. Der öffentliche Zweig liest das Journal
nicht. Neue API-Schlüssel, Konten, Netzwerkabfragen oder Collector-Zeitpläne sind
für diese erste Version nicht erforderlich.

1. Vor dem Termin die genaue Originalreihe, Währung, Transformation, Einheit,
   Bereinigung, Frequenz und Bezugsperiode abgleichen. Eine feste Kennung für
   Originalreihe und Konsensumfrage über die Zeit beibehalten.
2. Den zu diesem Zeitpunkt vorliegenden Konsens mit öffentlichem HTTPS-Beleg
   erfassen. Der Server setzt die Erfassungszeit; sie ist nicht rückdatierbar.
   Eingaben ab dem geplanten Veröffentlichungstermin werden abgewiesen.
3. Nach der Veröffentlichung den passenden Erstwert und den tatsächlichen
   Veröffentlichungszeitpunkt dokumentieren. Einheit, Bezugsperiode, Bereinigung
   und Transformation müssen zum eingefrorenen Konsens passen. Die Quelle wird
   nicht automatisch abgerufen oder verifiziert. Die Kennzeichnung lautet
   deshalb ausdrücklich *manuell dokumentiert*.
4. Spätere Revisionen als zusätzliche Ereignisse erfassen. Sie ersetzen weder
   den Erstwert noch den ursprünglichen Konsens oder Surprise-Wert.
5. Den privaten JSON-Nachweis regelmäßig exportieren. Die App speichert lokal
   unter `.economic_surprise_ledger.json`, mit Dateisperre und atomarem Austausch.
   Journal, Sperre und temporäre Dateien sind aus Git ausgeschlossen. Streamlit
   Community Cloud bietet für solche lokalen Dateien keinen dauerhaften Speicher.
   Diese Version besitzt bewusst keinen ungeprüften Historien-Import und keine
   automatische Wiederherstellung aus unbestätigten Zeitstempeln. Ein Export ist
   ein lesbarer Nachweis, kein zugesagter Restore-Service.

## Integrierter Optionsstatus

Optionsquellen-Links und der private Anschlussstatus erscheinen direkt nach dem
bestehenden Betreiber-Gate, vor dem Lesen des Surprise-Journals. Ein beschädigtes
Journal blendet sie nicht mehr aus. Ein Optionsfehler sperrt seinerseits weder
die Surprise-Ansicht noch die bestehenden manuellen Eingaben.

`options_context.render_private_options_status` benötigt keinen Token, privaten
Dateipfad oder Netzwerkclient. Der bestehende App-Aufruf übergibt keinen Reader;
der Standardzustand bleibt deshalb ausdrücklich **nicht verbunden**. Nur eine
später separat geprüfte Backend-Verdrahtung kann einen Reader injizieren. Keine
Konfiguration über Formular, Query-Parameter oder Nutzer-Upload. Auch eine
empfangene Antwort erteilt keine Quellen-/Metadaten-/CORE-Freigabe; Payloads,
Preise und IV werden hier weder dargestellt noch zurückgegeben oder gecacht.
Keine Kontraktgröße100, Prämienwährung oder IV-Jahresbasis wird angenommen und
keine Put/Call-/Skew-Kennzahl aus fehlenden Daten berechnet.

Die manuelle Surprise-Erfassung, prospektiven Zeitprüfungen, Revisionshistorie,
Standardisierung und privaten Exportfunktionen bleiben unverändert. Ohne
Journalhistorie bleiben die Kennzahlen N/A. Ein automatischer Konsens-/Optionsfeed,
privater HTTPS-Dienst, neue Transportcredentials oder physische Retention sind
weiterhin nicht eingerichtet. Ein erfolgreicher Offline-Test ist kein
Quellen-/Live-/Free-Konto-Nachweis.

## Methodik und Grenzen der Surprise-Berechnung

Alle Parameter betreffen ausschließlich die neue Research-Ansicht.
CORE, bestehende Surprise-/Backtest-Pfade, 2Y-Pipeline, Snapshots, Pair-Gate und
Research05 bleiben unangetastet. Die alte unaufgerufene Funktion
`compute_currency_surprise_score` mit historischen Beispielen wird nicht benutzt.

- Rohabweichung: Erstwert minus vorab erfasster Konsens, in der Originaleinheit.
- Standardisierung: mindestens zwölf frühere Prognosefehler derselben Währung,
  Originalreihenkennung, Kennzahl, Bereinigung, Frequenz und Konsensumfrage.
  Stichprobenstandardabweichung aus maximal 36 solchen Fehlern. Die historischen
  Istwerte müssen bereits **vor** der aktuellen Veröffentlichung erfasst worden
  sein. Kein aktueller oder späterer Fehler wird in seinen eigenen Nenner gerechnet.
- Fehlende/konstante Fehlerhistorie liefert `N/A`, nie eine erfundene Streuung.
  Null als tatsächlicher Konsens/Erstwert/Fehler bleibt gültig.
- Arbeitslosenquoten werden für die wirtschaftliche Einordnung invertiert.
  Wachstum, Arbeitsmarkt und Inflation bleiben getrennt. Höhere Inflation ist
  keine automatische bullische Währungsbewertung.
- Einzelne standardisierte Werte sind auf ±3 σ begrenzt. Gleichzeitig
  veröffentlichte Kennzahlen derselben Kategorie und Währung werden gemittelt,
  sodass z. B. Headline/Core-Inflation nicht zwei Stimmen erhält. Unterschiedliche
  UTC-Offsets desselben Zeitpunkts bilden dieselbe Releasegruppe.
- Der Index ist der Mittelwert der zeitlich abgeschwächten Releasegruppen eines
  90-Kalendertage-Fensters. Halbwertszeit: **zehn Kalendertage**, ausdrücklich keine
  Feiertags-/Handelstagsmodellierung. Die Parameter sind Research-Defaults und
  keine optimierte oder bewiesenermaßen profitable Strategie.
- Mindestens drei Gruppen erforderlich. Enthält eine erfasste Gruppe des
  Fensters noch nicht standardisierbare Werte, bleibt der Kategorieindex gesperrt.
  Die angezeigte Abdeckung zählt nur dokumentierte Journalgruppen; sie behauptet
  keine vollständige Abdeckung aller tatsächlichen Marktveröffentlichungen.
- Hashverkettung erkennt nachträgliche Inkonsistenzen, ist aber kein externer
  Zeitstempel und kein Beweis, dass eine manuelle Angabe wahr oder eine Quelle
  zur Nutzung freigegeben ist. Es werden keine Markt-Konsenswerte erfunden.

Die Standardisierungsidee folgt der veröffentlichten Methodik in
[Banca d'Italia, QEF 959, Anhang A](https://www.bancaditalia.it/pubblicazioni/qef/2025-0959/QEF_959.pdf).
Die konkrete Fenster-/Skalierungs-/Gruppierungsversion ist ein eigener,
unvalidierter Research-Entwurf, kein Citi-/Bloomberg-Index.

## Optionsdaten – dokumentarischer Stand 7. Dezember 2026

| Zweck | Öffentlicher Nachweis | Grenze / nächster Beleg |
|---|---|---|
| Volumen und Open Interest | [CME FX-Berichtsübersicht](https://www.cmegroup.com/market-data/browse-data/fx-volume.html) | Existenz des Berichts ist kein kostenloser Automations-/Speichervertrag. Keine Optionswerte übernommen. |
| OI nach Strike und Verfall | [CME Open Interest Profile](https://www.cmegroup.com/tools-information/quikstrike/options-open-interest-profile.html) | Seite beschreibt interaktive Verfallanalyse und zeigt Anmeldungshinweis. UI-Zugang nicht als freie API interpretiert. |
| Skew und Laufzeiten | [CME FX Options Vol Converter](https://www.cmegroup.com/articles/2026/the-fx-options-vol-converter.html) | Futures-/OTC-Konventionen und Währungsrichtung müssen harmonisiert werden. Keine implizite Volatilität aus fremden Einzelquotes berechnet. |
| CVOL | [CME Methodik und Zugang](https://www.cmegroup.com/market-data/cme-group-benchmark-administration/cme-group-volatility-indexes.html) | 30-Tage-Risikomaß; nicht als 1-/2-Wochen-IV ausgeben. Historische Datensätze werden über DataMine lizenziert. |
| Nutzung | [CME Data Terms](https://www.cmegroup.com/trading/market-data-explanation-disclaimer.html) | Website enthält ausdrücklich Einschränkungen u. a. für systematische Extraktion/Software-/abgeleitete Nutzung. Keine ungeprüfte Übernahme; in dieser Version nur externe Links. |

Eine spätere Datenanbindung verlangt mindestens einen ausdrücklich passenden
Zugangs-/Nutzungsvertrag, Kontraktkennung, Basis-/Quotierungsrichtung, Verfall,
Strike bzw. Delta-Konvention, Preisart, Timestamp/Verzug und Qualitätskennzeichen.
Put/Call-Volumen und Put/Call-OI getrennt auswerten. Kein automatischer
Richtungsschluss aus einem Quotienten oder einem großen Strike. CFTC Combined
enthält Futures-äquivalente deltaangepasste Positionen, keine Optionskette:
[CFTC-Erklärung](https://www.cftc.gov/MarketReports/CommitmentsofTraders/ExplanatoryNotes/index.htm).

## Abnahme vor Produktion

Offline-Tests müssen erfundene/im Nachhinein erfasste Erwartungen, fehlende
Werte, doppelte Eingaben, ungültige Zeitzonen, Revisionen, Mischdefinitionen,
zukünftige Informationsstände, Dateikorruption und Schreibausfälle abdecken.
Keine Produktionsfreigabe eines automatischen Konsens-/Optionsfeeds. Die
technische Oberfläche allein belegt weder Datenvollständigkeit noch zusätzlichen
Handelsnutzen. Öffentliches Repository und persönliche Nutzungsabsicht werden
nicht miteinander gleichgesetzt; Journalwerte gelangen nicht in den PR.
