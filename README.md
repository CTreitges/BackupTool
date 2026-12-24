# BackupTool

Automatisches Backup-Tool fuer Windows, das Ordner im Hintergrund synchronisiert und geloeschte Dateien sicher im Papierkorb aufbewahrt -- ideal fuer OneDrive-zu-NAS-Backups.

---

## Schnellstart

1. **BackupToolTray.exe** starten (Doppelklick)
2. Das gruene Icon erscheint unten rechts im System-Tray
3. **Rechtsklick** auf das Icon > **Settings...**
4. Im Tab **Folder Pairs** auf **Add...** klicken
5. Quellordner (z.B. OneDrive) und Zielordner (z.B. NAS-Laufwerk) auswaehlen
6. Fertig -- die Synchronisation startet sofort

---

## Was ist im Ordner?

| Datei | Beschreibung |
|---|---|
| **BackupToolTray.exe** | Die Haupt-App. Diese Datei starten! Zeigt ein Icon im System-Tray und synchronisiert im Hintergrund. |
| `_internal/` | Benoetigt fuer die EXE -- nicht loeschen, nicht veraendern. |

> **Wichtig:** `_internal/` muss im selben Ordner wie die EXE liegen, sonst startet das Programm nicht.

---

## Bedienung

### System-Tray-Menue (Rechtsklick auf das Icon)

| Menue-Eintrag | Funktion |
|---|---|
| **Start Sync** | Synchronisation starten |
| **Stop Sync** | Synchronisation anhalten |
| **Restart Sync** | Synchronisation neu starten (z.B. nach Aenderungen) |
| **Settings...** | Einstellungen oeffnen (Ordnerpaare, Optionen, Status) |
| **Open Log** | Log-Datei oeffnen (hilfreich bei Problemen) |
| **Quit** | Programm beenden |

### Icon-Farben

| Farbe | Bedeutung |
|---|---|
| Gruen | Synchronisation laeuft |
| Grau | Synchronisation gestoppt |
| Gelb | Bitte nachsehen, zum Beispiel ist ein Quellordner leer -- es wird nichts verschoben oder geloescht |
| Rot | Fehler aufgetreten, zum Beispiel fehlt ein Laufwerk oder eine Datei liess sich nicht kopieren -- Details in den Settings unter "Status" und im Log |

---

## Einstellungen

Ueber **Rechtsklick > Settings...** oeffnet sich ein Fenster mit drei Tabs:

### Tab: Folder Pairs

Hier verwaltest du deine Ordnerpaare:

- **Add...** -- Neues Ordnerpaar hinzufuegen (Quell- und Zielordner auswaehlen)
- **Remove** -- Ausgewaehltes Paar loeschen
- **Enable / Disable** -- Einzelne Paare ein-/ausschalten, ohne sie zu loeschen

Die Liste zeigt live den Status jedes Paares an: Sync-Fortschritt in Prozent, letzter Sync-Zeitpunkt und eventuelle Fehler.

### Tab: Settings

| Einstellung | Standard | Beschreibung |
|---|---|---|
| **Retention (Tage)** | 30 | So lange bleiben geloeschte Dateien im Papierkorb, bevor sie endgueltig entfernt werden (1--3650 Tage) |
| **Scan-Intervall (Min.)** | 30 | Alle X Minuten wird ein vollstaendiger Abgleich durchgefuehrt (1--1440 Min.) |
| **Log-Level** | INFO | Detailgrad der Protokollierung (DEBUG = sehr ausfuehrlich, ERROR = nur Fehler) |
| **Autostart (Desktop)** | -- | BackupTool startet automatisch mit Windows (Tray-Icon) |
| **Autostart Headless** | -- | Fuer Server: Startet ohne Oberflaeche als geplante Aufgabe |

### Tab: Status

Zeigt den aktuellen Zustand der Synchronisation:
- Laeuft der Sync?
- Wann war der letzte vollstaendige Scan?
- Wann wurde der Papierkorb zuletzt aufgeraeumt?
- Aufgetretene Fehler

---

## Wie funktioniert die Synchronisation?

BackupTool synchronisiert Dateien **in eine Richtung**: von der Quelle zum Ziel.

1. **Echtzeit-Ueberwachung** -- Aenderungen im Quellordner werden sofort erkannt und kopiert
2. **Regelmaessiger Vollabgleich** -- Zusaetzlich wird alle 30 Minuten (einstellbar) ein kompletter Vergleich durchgefuehrt
3. **Papierkorb statt Loeschen** -- Wird eine Datei in der Quelle geloescht oder geaendert, kommt ihre bisherige Fassung im Ziel in einen `__RecycleBin__`-Ordner
4. **Automatische Bereinigung** -- Nach Ablauf der Aufbewahrungsfrist (Standard: 30 Tage) werden Papierkorb-Dateien endgueltig geloescht

### Was passiert, wenn etwas nicht stimmt?

- **Quelle fehlt** (Laufwerk nicht angeschlossen): rotes Icon. Die Sicherung bleibt, wie sie ist.
- **Quelle ist leer** (zum Beispiel OneDrive abgemeldet): gelbes Icon. Die Sicherung bleibt, wie sie ist, auch der Papierkorb wird nicht aufgeraeumt. Hast du die Quelle wirklich geleert, entferne das Ordnerpaar.
- **Eine Datei laesst sich nicht kopieren**: rotes Icon mit dem Dateinamen. Alle anderen Dateien werden gesichert.

### Welche Ordnerpaare gehen nicht?

Die Sicherung liegt immer unter `Zielordner\Name des Quellordners`. Darum lehnt BackupTool ab:

- zwei Quellordner mit gleichem Namen und demselben Zielordner -- nimm fuer einen ein anderes Ziel
- ein ganzes Laufwerk als Quelle -- waehle einen Ordner. Ein schon eingerichtetes Laufwerk wird weiter kopiert, geloeschte Dateien bleiben dann aber in der Sicherung
- eine Sicherung, die in ihrer eigenen Quelle liegt, auch ueber den Umweg eines anderen Paars

Erlaubt ist die Sicherung einer Sicherung: ein zweites Paar darf den Sicherungsordner des ersten als Quelle haben.

Gibt es so ein Paar schon in den Einstellungen, wird das Icon rot und es wird nichts angefasst, bis du es aenderst.

### Was wird automatisch ignoriert?

Temporaere und Systemdateien werden uebersprungen:
`~$*`, `*.tmp`, `*.part`, `desktop.ini`, `thumbs.db`

Der eigene Ordner `C:\ProgramData\BackupTool` wird nie gesichert, auch wenn er in einer Quelle liegt.

---

## Papierkorb (Recycle Bin)

Geloeschte und ueberschriebene Dateien landen nicht sofort im Nichts, sondern im Ordner `__RecycleBin__` innerhalb des jeweiligen Zielordners.
Von einer Datei, die sich oft aendert, liegt dort jede alte Fassung. Bei grossen Dateien braucht das Platz: Eine kuerzere Aufbewahrung in den Settings hilft.

- Dateien werden mit Zeitstempel gespeichert: `2026-03-13_143022__dokument.docx`
- Die Ordnerstruktur wird beibehalten
- Nach Ablauf der eingestellten Aufbewahrungsfrist werden sie automatisch entfernt
- Leere Unterordner im Papierkorb werden ebenfalls aufgeraeumt

So kannst du versehentlich geloeschte Dateien einfach wiederherstellen, indem du sie aus dem `__RecycleBin__`-Ordner zurueckkopierst.

---

## Wo speichert BackupTool seine Daten?

| Datei / Ordner | Pfad |
|---|---|
| Konfiguration | `C:\ProgramData\BackupTool\config.json` |
| Log-Datei | `C:\ProgramData\BackupTool\backuptool.log` |
| Status | `C:\ProgramData\BackupTool\status.json` |
| Papierkorb | `__RecycleBin__` im jeweiligen Zielordner |

---

## Haeufige Fragen

**Muss ich die App als Administrator starten?**
Nein. Fuer den normalen Betrieb ueber das Tray-Icon sind keine Admin-Rechte noetig.

**Dienst und Tray-App laufen beide -- wird doppelt gesichert?**
Nein. Es arbeitet immer nur einer. Laeuft die Tray-App, sichert sie; ist sie beendet, uebernimmt der Dienst.

**Kann ich mehrere Ordnerpaare gleichzeitig synchronisieren?**
Ja, beliebig viele. Jedes Paar wird unabhaengig synchronisiert.

**Was passiert bei einem Netzwerkausfall?**
Die Synchronisation versucht es beim naechsten Intervall erneut. Fehler werden im Status-Tab angezeigt.

**Kann ich den Zielordner auch auf einer externen Festplatte haben?**
Ja, jeder Ordner, auf den Windows zugreifen kann (lokale Laufwerke, Netzlaufwerke, USB), funktioniert.

**Wie stelle ich eine geloeschte Datei wieder her?**
Navigiere zum `__RecycleBin__`-Ordner im Zielverzeichnis und kopiere die Datei zurueck. Der Dateiname enthaelt das Loeschdatum.

---

## Deinstallation

1. Rechtsklick auf das Tray-Icon > **Quit**
2. Den BackupTool-Ordner einfach loeschen
3. Optional: `C:\ProgramData\BackupTool\` loeschen, um Konfiguration und Logs zu entfernen
