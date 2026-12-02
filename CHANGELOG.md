# Changelog

Alle relevanten Aenderungen dieses Projekts. Format: Datum, Bereich, Inhalt.

## 2026-12-02 — Diagramme (1.0.0-rc2)

- Das Planungsdiagramm zeigt modellierten Haushaltsverbrauch, Netzbezug des Haushalts und Batterieenergie getrennt von Live-Messwerten.

## 2026-11-29 — HA-Theme (1.0.0-rc1)

- README beschreibt Ersteinrichtung und optionale CCU-Steuerung direkt fuer Home Assistant.
- README dokumentiert die Ersteinrichtung mit Beispielkonfiguration, gebuendelter CLI und Recorder-Voraussetzungen; lokale Sitzungs- und SQLite-Nebendateien bleiben ausgeschlossen.
- Seitenleisten-Panel uebernimmt das aktive HA-Theme fuer Karten, Texte, Eingaben und Diagramme; Hell-/Dunkel-Wechsel ohne Neuladen.
- Bei Fehlern beim Vorbereiten eines Entwurfs protokolliert Home Assistant den Fehlertyp und die Codestelle, aber keine privaten Daten.
- Das Admin-Panel zeigt die letzten zehn abgeschlossenen Entwurfsversuche mit Berliner Zeit, Zieldatum und Ergebnis.
- Entwurfsversuche zeigen fehlende Preis-/Solarintervalle oder den Fehlertyp und die Codestelle auch ohne Zugriff auf das HA-Log.
- Die native HA-Integration prueft registrierte Forecast.Solar- und Tibber-Aktionen statt ihrer UI-Metadaten, damit verfuegbare Aktionen nicht faelschlich abgelehnt werden.
- AGPL-3.0-only fuer dieses Repository hinzugefuegt; MaxxiChargeV2 als Ursprungsprojekt genannt.
- Eigenstaendige Home-Assistant-Integration `maxxi_tariff_planner`:
  vendored Planner-Core unter
  `custom_components/maxxi_tariff_planner/core/`, native
  Config-Flow-Einrichtung mit ausdruecklichem
  Read-only-App-Cloud-Opt-in, Admin-Seitenleisten-Panel.
- HA uebernimmt Aufzeichnung (`record`), Entwurfs-Scheduling
  (`run_due` mit nativem HA-Reader statt REST/Token) und den
  bestehenden abgesicherten Apply-Worker (nur mit
  `manual_apply`-Flag; `pending_reboot` separat). Die
  23:48-Berlin-Uebergabe, Startkanten- und Firmware-Schutz
  bleiben unveraendert.
- Panel: bestehende Draft-/Review-/Status-Darstellung,
  eingeklappbarer Konfigurationsbereich (alle
  Version-3-Felder, SOC-Ziel und Solar-Bias-Schnellfelder,
  Advanced-JSON), Flags mit Bestaetigungsdialog,
  staleness-sicherer Revisionstoken.
