# Tarifplaner für MaxxiCharge CCU V2 in Home Assistant

**Deutsch** | [English](README.en.md)

Eine eigenständige Home-Assistant-Custom-Integration für die
**originale MaxxiCharge CCU V2** (`type: 2`). Sie plant Lade- und
Haltefenster für den nächsten Tag anhand des aufgezeichneten
Haushaltsverbrauchs, der PV-Prognose von Forecast.Solar und der Preise
eines EPEX-Spot-**Total-Price**-Sensors (Energy-Charts). Standardmäßig
liest sie nur Daten. Änderungen an der CCU sind abgesichert und müssen
ausdrücklich aktiviert werden.

Erfordert **Home Assistant ab Version 2026.11.0**. Es sind keine
externen Python-Abhängigkeiten nötig; der Planer-Kern wird unter
`custom_components/maxxi_tariff_planner/core/` mitgeliefert.

![Entwurf des MaxxiCharge-Planers für den nächsten Tag mit Netzpreisen, Solarprognose, Lade- und Haltefenstern sowie einem ausgerichteten Diagramm des modellierten Haushaltsverbrauchs, des Netzbezugs und der gespeicherten Energie](docs/screenshots/planner-overview.png)

*Beispielentwurf. Die Diagramme zeigen Modellwerte, keine Live-Messungen. Die Kostenschätzung entspricht nicht deiner Stromabrechnung.*

## Was die Integration macht

- Liest Telemetrie aus der Maxxisun-**App-Cloud**, um den
  Haushaltsverbrauch aufzuzeichnen. Die Einrichtung erfordert eine
  ausdrückliche Einwilligung in den lesenden App-Cloud-Zugriff.
- Versucht zwischen 15:15 und 22:45 Uhr (Europe/Berlin) alle 15 Minuten,
  einen Entwurf für den nächsten Tag zu erstellen. Die nur für Admins
  sichtbare **MaxxiCharge**-Seitenleiste zeigt den vorgeschlagenen
  Zeitplan, das Preis-/Solardiagramm, den CCU-Status und die letzten
  Planungsversuche. Ein erfolgreicher Entwurf beendet weitere Versuche
  für dieses Zieldatum.
- Unter dem Tarifdiagramm teilen sich modellierter Haushaltsverbrauch,
  Netzbezug des Haushalts (ohne Batterieladung) und gespeicherte
  Energie dieselbe Zeitachse. Es sind Entwurfsschätzwerte, keine
  Live-Messwerte.
- **Standardmäßig wird nichts auf die CCU geschrieben.** In der
  **MaxxiCharge**-Seitenleiste können Admins **Manual Apply**
  aktivieren, um einen Entwurf zu prüfen und seinen Zeitplan an die
  CCU zu senden. **Auto-apply** und **Pending-setting recovery reboot**
  sind separate Einstellungen, beide standardmäßig deaktiviert und nur
  bei aktivem Manual Apply verfügbar. Siehe
  [Planer-Konfiguration](#planer-konfiguration).
- Kosten sind **Schätzwerte**, keine Beträge aus deiner Stromabrechnung.
  Der EPEX-Total-Price spiegelt die in Home Assistant konfigurierten
  Aufschläge und Steuern wider und ist kein verifizierter
  Endkundentarif.

## Erstinstallation

### 1. Voraussetzungen prüfen

- Die **originale MaxxiCharge CCU V2** und Zugang zu ihrem
  Maxxisun-App-Konto.
- Eine **Maxxisun-App-Client-Kennung**, die für den App-Cloud-Zugriff
  berechtigt ist. Sie ist von der Konto-E-Mail und dem
  Bestätigungscode getrennt. Die Integration liefert keine Kennung mit
  und stellt auch keine aus. Wenn du keine hast, frage bei Maxxisun
  nach einem unterstützten Zugang. Ohne Kennung kann der Planer keine
  Verbindung zur App-Cloud aufbauen.
- Home Assistant **2026.11.0 oder neuer**, auf **EUR** eingestellt.
- [Forecast.Solar](https://www.home-assistant.io/integrations/forecast_solar/)
  für die PV-Anlage konfiguriert, mit verfügbarer Aktion
  `forecast_solar.get_forecast`.
- Ein EPEX-Spot-**Total-Price**-Sensor auf Energy-Charts-Basis für
  **DE-LU** mit **15-Minuten**-Preisen, zum Beispiel aus
  [ha_epex_spot](https://github.com/mampfes/ha_epex_spot). Konfiguriere
  deine Aufschläge und Steuern in dieser Integration.
- Shell-Zugang mit Python 3 zum
  Home-Assistant-Konfigurationsverzeichnis (das Verzeichnis mit
  `configuration.yaml`). Führe die Befehle für private Dateien und die
  Anmeldung als das Konto aus, unter dem Home Assistant läuft.

### 2. MaxxiCharge Tariff Planner von GitHub installieren

Wähle eine Methode:

- **HACS:** Öffne **HACS > Custom repositories** (im Menü), füge
  `https://github.com/sstelmasik/maxxi-tariff-planner-ha` als
  **Integration** hinzu. Suche anschließend nach **MaxxiCharge Tariff
  Planner** und lade die Integration herunter.
- **Manuell:** Lade das [GitHub-Quellarchiv](https://github.com/sstelmasik/maxxi-tariff-planner-ha/archive/refs/heads/main.zip)
  herunter und entpacke es. Kopiere den Ordner
  `custom_components/maxxi_tariff_planner/` in das
  `custom_components/`-Verzeichnis von Home Assistant, sodass
  `manifest.json` innerhalb von
  `custom_components/maxxi_tariff_planner/` liegt.

### 3. Private Konfiguration erstellen

Setze `HA_CONFIG` auf dein tatsächliches
Home-Assistant-Konfigurationsverzeichnis (zum Beispiel `/config` im
Home-Assistant-Container). Verwende echte Pfade, keine Symlinks.
Führe in derselben Shell aus:

```sh
HA_CONFIG=/path/to/home-assistant/config
PRIVATE="$HA_CONFIG/.maxxi_tariff_planner"
umask 077
install -d -m 0700 "$PRIVATE" "$PRIVATE/config" "$PRIVATE/data" \
  "$PRIVATE/data/daily-drafts" "$PRIVATE/data/reviews"
```

Lege `$PRIVATE/config/app-client-api-key` mit deiner
App-Client-Kennung als einziger Zeile an. Speichere das untenstehende
Beispiel als `$PRIVATE/config/planner-inputs.json`, ersetze dann den
Preis-Sensor und die Forecast.Solar-Eintrags-ID und passe die
Batteriegrenzen und PV-Werte an dein System an. Um die
Forecast.Solar-Eintrags-ID zu finden, führe
`{{ config_entry_id('sensor.your_forecast_solar_sensor') }}` in
**Entwicklerwerkzeuge > Template** mit einem deiner
Forecast.Solar-Sensoren aus.

```json
{
  "version": 3,
  "ha_url": "http://127.0.0.1:8123",
  "allow_http": true,
  "price_entity_id": "sensor.epex_spot_data_total_price",
  "price_provider": "epex_spot_energy_charts",
  "market_area": "DE-LU",
  "price_interval_minutes": 15,
  "forecast_solar_entries": ["REPLACE_WITH_CONFIG_ENTRY_ID"],
  "pv_entries_are_disjoint": true,
  "battery": {
    "usable_capacity_kwh": 5,
    "reserve_kwh": 0.5,
    "charge_efficiency": 0.9,
    "discharge_efficiency": 0.9,
    "max_discharge_w": 1000,
    "max_battery_charge_w": 1500,
    "max_grid_charge_w": 1950,
    "soc_basis": "fraction_of_usable_capacity_assumption",
    "initial_energy_timing": "hold_received_soc_until_forecast_start",
    "max_initial_offset_seconds": 3600
  },
  "pv": {
    "energy_basis": "ac_equivalent_assumption",
    "energy_factor": 0.9
  }
}
```

Stelle sicher, dass beide Dateien dem Konto gehören, unter dem Home
Assistant läuft:

```sh
chmod 0600 "$PRIVATE/config/app-client-api-key" "$PRIVATE/config/planner-inputs.json"
```

Halte diese Dateien aus dem Repository heraus. `ha_url` und
`allow_http` sind Schemafelder; die Integration liest
Home-Assistant-Daten über die internen APIs. Es wird kein
Home-Assistant-Token benötigt.

### 4. Sitzung für den lesenden App-Cloud-Zugriff erstellen

Führe den Anmeldebefehl mit der installierten Integration aus. Er
kontaktiert die Maxxisun-App-Cloud, schreibt aber nicht auf die CCU:

```sh
PYTHONPATH="$HA_CONFIG/custom_components/maxxi_tariff_planner" \
  python3 -m core probe-energy --allow-live \
  --api-key-file "$PRIVATE/config/app-client-api-key" \
  --session-file "$PRIVATE/config/session.json"
```

Gib deine Maxxisun-Konto-E-Mail und den Bestätigungscode ein und
wähle bei Aufforderung deine CCU aus. Der Befehl legt `session.json`
an. Nur der Dateieigentümer hat Zugriff (`0600`); die Datei ist
nicht verschlüsselt. Gib
private Dateien oder eine Terminal-Aufzeichnung der Anmeldung nicht
weiter.

### 5. Integration in Home Assistant hinzufügen

Starte Home Assistant neu. Wähle unter **Einstellungen > Geräte und
Dienste > Integration hinzufügen** die Option **MaxxiCharge Tariff
Planner** und bestätige die Einwilligung zum lesenden
App-Cloud-Zugriff, um die Einrichtung abzuschließen.

<img src="docs/screenshots/setup-read-only-consent.png" alt="MaxxiCharge-Einrichtungsdialog mit dem Zustimmungskästchen für den lesenden App-Cloud-Zugriff" width="480">

Öffne **MaxxiCharge** in der Seitenleiste, während du als
Administrator angemeldet bist.

![MaxxiCharge Tariff Planner mit einem eingerichteten Integrationseintrag](docs/screenshots/setup-complete.png)

### 6. Auf den ersten Entwurf warten

Die Integration beginnt, den Haushaltsverbrauch einmal pro Minute
aufzuzeichnen, und legt ihre eigene `data/recordings.sqlite3` an.
Prüfe in der Seitenleiste auf `record ok` und lasse Home Assistant
laufen, damit sie Verlaufsdaten für die ausgewählte CCU sammeln kann.
Bei einer Neuinstallation braucht der Planer nutzbare Messwerte vom
Vortag, also erwarte am ersten Tag keinen Entwurf. Sobald genug
Verlauf sowie die benötigten Preise und die Solarprognose vorliegen,
erscheint der erste Entwurf im Planungsfenster am Nachmittag oder
Abend (15:15-22:45 Uhr Europe/Berlin).

Entwürfe lassen sich bei abgeschalteter CCU-Steuerung prüfen. Falls
kein Entwurf erscheint, siehe
[Letzte Planungsversuche](#letzte-planungsversuche).

## Letzte Planungsversuche

Klappe **Recent draft attempts** im Admin-Seitenleisten-Panel auf, um
die letzten 10 abgeschlossenen Versuche zu sehen — neueste zuerst,
mit Berliner Zeitstempeln, Zieldaten und Ergebnissen. **Refresh**
aktualisiert die Liste, ohne den Planer auszuführen. Eingabefehler
zeigen die Anzahl fehlender Preis-/Solarintervalle oder einen
bereinigten Fehlertyp mit Codestelle, sofern verfügbar. Ältere
Versuche haben eventuell keine gespeicherte Diagnose.

Wenn das Panel `No draft for tomorrow yet` meldet, prüfe vor dem
Ändern von Einstellungen den neuesten Versuch. Bei fehlenden
Intervallen prüfe die EPEX-Total-Price-Reihe und die
Forecast.Solar-Prognose. Ein erfolgreicher Aufzeichnungszyklus
bedeutet nicht, dass diese Planungseingaben bereitstehen.

Die native Home-Assistant-Integration prüft, ob
`forecast_solar.get_forecast` registriert ist — nicht, ob die
UI-Beschreibung eine bestimmte Feldmenge auflistet. Du kannst die
lesende Aktion in **Entwicklerwerkzeuge → Aktionen** testen: Wähle
den konfigurierten Forecast.Solar-Eintrag und fordere eine
Stundenprognose an; eine erfolgreiche Antwort enthält `wh_period`.
Der Planer validiert die zurückgegebenen Daten trotzdem.

## Planer-Konfiguration

Der einklappbare Bereich **Planner configuration** bearbeitet jeden
erlaubten Version-3-Schlüssel (erweitertes JSON) plus Schnellfelder
für das Ladezustandsziel (SOC) am Tagesende und den
Solarprognose-Biasfaktor (`pv.forecast_bias_factor`, `(0,2]`,
Standard `1.0` neutral — eine vorläufige Schätzung, einmalig je
Stunden-Wh angewendet, getrennt von `energy_factor`; fehlende PV
bleibt unbekannt). Speichern schreibt `planner-inputs.json` atomar
und nur, wenn die angezeigte Revision unverändert ist (veraltet →
aktualisieren und erneut versuchen). Transportfelder lassen sich
nicht überschreiben.

Die CCU-Steuerung ist optional. In der **MaxxiCharge**-Seitenleiste:

- **Manual Apply:** Schalte **Enable manual Apply to the CCU** in
  **Planner configuration** ein und bestätige die Änderung.
  **Apply to CCU** prüft vor dem Senden den Entwurf und ob die CCU eine
  unterstützte Firmware für die originale CCU V2 nutzt. Die Änderung
  darf weder ein aktives Zeitfenster unterbrechen noch den restlichen
  Zeitplan für heute verändern. Der gespeicherte Zeitplan
  wiederholt sich täglich, bis er ersetzt wird. Manual Apply kann
  einen abgesicherten Neustart ausführen, falls der neue Zeitplan bei
  der Verifikation ausstehend bleibt.
- **Auto-apply:** Wähle bei aktivem Manual Apply **Enable
  auto-apply** und klicke **Save preference**. Die Einstellung wird
  gespeichert und ist standardmäßig aus. Falls vor 23:48 Uhr
  (Europe/Berlin) aktiviert, stellt Home Assistant den unveränderten
  Entwurf für den nächsten Tag in dieser Minute zur Übernahme bereit.
  Wenn du eine Änderung über **Edit** speicherst oder den Entwurf über
  **Skip** überspringst, wird er nicht automatisch übernommen.
  Ein verpasstes Zeitfenster wird nicht nachgeholt.
- **Pending-setting recovery reboot:** Dieses separate Opt-in
  erfordert ebenfalls Manual Apply. Wenn wiederholte
  Planungsversuche durch ausstehende CCU-Einstellungen blockiert
  sind, kann Home Assistant einen abgesicherten Neustart pro
  Europe/Berlin-Planungstag versuchen. Dieser Neustart kann
  **beliebige** ausstehende CCU-Einstellungen anwenden, nicht nur
  Zeitplanänderungen.

Das Speichern von Einstellungen löst für sich genommen keinen
Schreibvorgang aus. **Edit** und **Skip** speichern nur deine
Entscheidung, ohne etwas an die CCU zu senden.

### Konfigurationsfelder (Version 3)

Jeder Schlüssel unten liegt in `config/planner-inputs.json` und lässt
sich über das erweiterte JSON des Panels oder die Schnellfelder
bearbeiten. Einstellungen auf Anbieterseite — EPEX-Aufschläge und
-Steuern im Preis-Sensor sowie die Geometrie der PV-Anlage — gehören
den jeweiligen Home-Assistant-Integrationen (z. B. EPEX Spot,
Forecast.Solar) und sind **nicht** Teil dieses Dokuments.

| Schlüssel | Bedeutung | Grenzen / Werte |
| --- | --- | --- |
| `version` | Konfigurationsschema-Version | muss `3` sein |
| `price_entity_id` | EPEX-**Total-Price**-Sensor-Entität | `sensor.*` |
| `price_provider` | Kennung der Preisquelle | `epex_spot_energy_charts` |
| `market_area` | EPEX-Liefergebiet | `DE-LU` |
| `price_interval_minutes` | Sensorintervall | `15` |
| `forecast_solar_entries` | Forecast.Solar-Konfigurationseintrags-IDs | nicht leere Liste |
| `pv_entries_are_disjoint` | PV-Einträge teilen keine Module | `true` |
| `no_hold_periods` | Optionale Zeiten ohne Haltefenster | Liste von HH:MM-Bereichen |
| `ha_url`, `allow_http` | Nur Transport, aus Kompatibilität mit dem Kern beibehalten | beibehalten; nicht in der UI editierbar |
| `battery.usable_capacity_kwh` | Nutzbare DC-Kapazität | `> 0` |
| `battery.reserve_kwh` | Energiereserve | `0 … usable_capacity_kwh` |
| `battery.charge_efficiency` / `discharge_efficiency` | Wirkungsgradanteile | `(0, 1]` |
| `battery.max_discharge_w` / `max_battery_charge_w` | DC-Leistungsgrenzen | `> 0` |
| `battery.max_grid_charge_w` | AC-Netzladegrenze | `0 …` Kern-`MAX_GRID_CHARGE_W` |
| `battery.soc_basis` | SOC-Interpretation | `fraction_of_usable_capacity_assumption` |
| `battery.initial_energy_timing` | Halten der Anfangsenergie | `hold_received_soc_until_forecast_start` |
| `battery.max_initial_offset_seconds` | Toleranz Empfang-gegen-Start | `0 … 3600` |
| `battery.end_soc_target_percent` | Optionales Ladezustandsziel (SOC) am Tagesende | `0 … 100` (nur v3) |
| `battery.state_source` + `capacity_basis` + `reserve_soc_percent` | Optionale app-gemeldete Speichervariante | `app_reported_storage`; Kapazität `reported_capacity_as_usable_assumption`; Zeitpunkt `hold_received_storage_energy_until_forecast_start`; Reserve `0 … 100` (nur v3, ersetzt die expliziten Batterieschlüssel) |
| `pv.energy_basis` | Interpretation der PV-Energie | `ac_equivalent_assumption` |
| `pv.energy_factor` | AC-Umrechnungs-/Verlustfaktor | `(0, 1]` |
| `pv.forecast_bias_factor` | Optionale Korrektur der Solarprognose | `(0, 2]`, Standard `1.0` neutral (nur v3) |
| `pv.night_zero_basis` + `pv.ha_home_matches_pv_site` | Optionale modellierte PV-Nacht-Null | `ha_home_full_hour_below_minus_2_degrees_assumption` oder `ha_home_full_quarter_below_minus_2_degrees_assumption`; Standortübereinstimmung `true` (nur v3) |
| `pv.site_shading_zero_assumption` | Optionales Verschattungsmodell | Opt-in-Wert (nur v3) |

Genaue Standardwerte und Grenzen kommen aus dem mitgelieferten
Kern-Validator (`core/planning_inputs.py`); das Panel zeigt das
aktuelle Dokument, sodass du immer die tatsächlich geltenden Werte
bearbeitest.

## Offline-Tests

Führe vom Checkout-Root die Offline-Suite ohne
Home-Assistant-Instanz oder Geräteverbindung aus:

```sh
PYTHONDONTWRITEBYTECODE=1 python3 -m unittest discover -s tests -v
```

Die Tests verwenden Home-Assistant-Platzhalter. Um das Admin-Panel zu
sehen oder eine tatsächliche Installation zu verifizieren, führe die
Integration in Home Assistant aus.

## Lizenz und Herstellerbezug

Der Projektcode in diesem Repository, einschließlich des
mitgelieferten Planer-Kerns, steht unter der [GNU Affero General
Public License](LICENSE), ausschließlich Version 3 (`AGPL-3.0-only`).

Dieses Projekt ist inoffiziell und steht in keiner Verbindung zu
Maxxihandel GmbH oder Maxxisun und wird von diesen nicht
unterstützt. Produktnamen kennzeichnen nur Kompatibilität. Die
Softwarelizenz gewährt keine Rechte an Software, Marken, APIs oder
Zugangsdaten Dritter. Halte Zugangsdaten, Gerätedaten und private
Laufzeitdateien aus der Versionskontrolle heraus.
