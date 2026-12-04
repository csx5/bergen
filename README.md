# Berichtsheft-Generator (v1.0.5)

Automatisierter, datenschutzorientierter IHK-Wochenbericht-Generator fuer IT-Auszubildende (Linux, macOS & Windows).
Kombiniert Zeiteintraege aus **Clockodo** (rein lesende REST-API oder lokale Screenshot-OCR) mit **Berufsschul-Notizen** (z. B. aus Google Drive via `rclone` oder Google Drive for Desktop unter Windows), anonymisiert alle Kundendaten lokal ueber Python + **Ollama (`qwen3:8b`)**, verfeinert optional ueber `agy` und fuellt direkt deine ausfuellbare **IHK-PDF-Vorlage (AcroForm)** aus.

---

## Features & Datenschutz-Architektur

1. **Rein lesende Clockodo-API (`clockodo_api.py`):**
   - Ausschliesslich ein einziger HTTP-`GET`-Aufruf (`allow_redirects=False`, `verify=True`) gegen eine strikte Read-Only-Allowlist (`/api/v4/users/me`, `/api/v2/users`, `/api/v2/entries`, `/api/v3/customers`). Kein `POST`, `PUT`, `PATCH` oder `DELETE`.
   - Zugangsdaten liegen getrennt vom Repository unter `~/.config/berichtsheft/clockodo.env` (Linux/macOS, `chmod 600`) bzw. `%APPDATA%\berichtsheft\clockodo.env` (Windows).
   - Filtert strikt auf die eigene `users_id` (keine Kollegen-Eintraege).
   - Baut lokal im RAM eine dynamische Kunden-Sperrliste auf (inkl. Bindestrich-Namen, Umlaut-Varianten und Genitiv) und entfernt Kundennamen, interne Arbeitszeiten, Ticketnummern, E-Mails, Telefonnummern, UNC-Pfade, private IPs und Asset-Codes deterministisch **vor** jeder KI.
   - Weder Ollama noch `agy` sehen jemals deinen API-Key oder Clockodo.
2. **Offline Screenshot-OCR Fallback (`clockodo_ocr.py`):**
   - Liest Clockodo-Tagesansichten lokal per Tesseract-OCR aus und schneidet Kunde/Abteilung/interne Arbeitszeit deterministisch weg (funktioniert unter Linux, macOS & Windows).
3. **Automatischer Berufsschul-Import (`school_loader.py`):**
   - Liest passende Fach-Dateien (`.docx`, `.pptx`, `.pdf`, `.txt`, `.md`, inkl. nativer Google Docs via `rclone cat`) fuer die gewaehlte Kalenderwoche aus `~/GoogleDrive/Ausbildung/` bzw. unter Windows automatisch aus Google Drive for Desktop (`G:\Meine Ablage\Ausbildung`, `G:\My Drive\Ausbildung` oder `BERICHTSHEFT_SCHOOL_DIR` / `--schule-dir`).
   - Priorisiert Ueberschriften, fette Begriffe und Listenpunkte in `.docx` (bis 4000 Zeichen pro Datei, bis 25 PPTX-Folien, bis 12 PDF-Seiten).
   - Integrierter Ferien-, Feiertags- und Betriebswoche-Check.
4. **Lokale 1-Pass-Anonymisierung + Cloud-Gruppierung (`llm_writer.py`):**
   - Gewichtet und aggregiert Aufgaben nach Gesamtminuten, Mehrtaegigkeit (`2 Tage`) und neutraler Leistungskategorie (Allowlist wie `Wartung`, `Support`, `Einrichtung`).
   - **Standardmodus:** **Ollama (`qwen3:8b`, `think: false`)** bereinigt alle Einzelaufgaben lokal in einem einzigen schnellen Durchgang (fail-closed bei Fehler oder ohne TTY); nach dem Datenschutz-Check uebernimmt `agy` die Gruppierung, Priorisierung und natuerliche Formulierung inkl. Vorwochen-Abgleich und persoenlicher Stil-Historie (`training/style_history.jsonl`, `chmod 600`).
   - **Offline-Modus (`--no-agy`):** Komplette Formulierung, Datenschutz-Feinfilter und Schul-Zusammenfassung laufen 100 % lokal ueber Ollama.
   - Interaktiver Zeilen-Check vor dem PDF-Export (`[Enter=OK / Nr.=Aendern / +=Neu / e=Editor / q=Abbrechen]`).
5. **Sicherer PDF-Export (`pdf_filler.py`):**
   - Atomares Speichern, Schutz vor Ueberschreiben bestehender/unterschriebener PDFs (ohne `--force`), automatische 40-Stunden-Wochennorm (`Betrieb + Unterweisung + Berufsschule = 40 h`), WinAnsi-Normalisierung und Box-Ueberlaufpruefung.

---

## Automatische Installation (alle Abhaengigkeiten)

Die Installationsskripte richten vollautomatisch `uv`, Python 3.11-3.14 inkl. `.venv` (`pillow`, `pymupdf`, `requests`, sowie `tzdata` unter Windows), **Ollama + `qwen3:8b`**, **Tesseract-OCR (inkl. Deutsch/Englisch)** sowie den globalen Befehl `berichtsheft` ein und fuehren am Ende den Selbsttest aus.

### Linux / macOS (`install.sh`)

```bash
# Direkt aus GitHub installieren:
curl -fsSL https://raw.githubusercontent.com/csx5/bergen/main/install.sh | bash

# Oder im geklonten Repository:
./install.sh
```

Nuetzliche Optionen fuer `install.sh`: `--yes`, `--check-only`, `--skip-ollama`, `--skip-ocr`, `--with-rclone`, `--model <name>`, `--uninstall`.

> Hinweis (Arch Linux mit Intel Arc iGPU): Fuer GPU-Beschleunigung kann zusaetzlich `ollama-vulkan` mit `OLLAMA_VULKAN=1` und `OLLAMA_IGPU_ENABLE=1` genutzt werden.

### Windows 10 / 11 (`install.ps1`)

```powershell
# Direkt in PowerShell installieren:
irm https://raw.githubusercontent.com/csx5/bergen/main/install.ps1 | iex

# Oder im geklonten Repository:
.\install.ps1
```

Was die Windows-Integration zusaetzlich einrichtet:
- Globaler CLI-Launcher `berichtsheft.cmd` & `berichtsheft.ps1` unter `%LOCALAPPDATA%\berichtsheft\bin` (automatisch im Benutzer-`PATH`).
- Startmenue-Verknuepfungen (`Berichtsheft-Generator`, `Berichtsheft Clockodo-Setup`, `Berichtsheft Vorlagen-Ordner`; optional `-DesktopShortcut`).
- Automatische Erkennung von Google Drive for Desktop (`G:\Meine Ablage\Ausbildung` / `G:\My Drive\Ausbildung`), Standard-Screenshot-Ordner (`Pictures\Screenshots`), Notepad als Editor-Fallback sowie `tzdata` fuer Zeitzonen.
- Nuetzliche Optionen fuer `install.ps1`: `-Yes`, `-CheckOnly`, `-SkipOllama`, `-SkipOcr`, `-DesktopShortcut`, `-NoStartMenu`, `-Model <name>`, `-Uninstall`.

### PDF-Vorlage ablegen
Lege deine ausfuellbare IHK-Wochenbericht-Vorlage unter `templates/berichtsheft_vorlage.pdf` ab (siehe [templates/README.md](templates/README.md)). Alle `*.pdf`-Dateien werden per `.gitignore` ignoriert.

### Clockodo-API einmalig einrichten (optional)
```bash
berichtsheft --setup-clockodo
berichtsheft --test-clockodo
```

---

## Nutzung

```bash
# Aktuelle Woche
berichtsheft

# Einzelne Kalenderwoche
berichtsheft --kw 39

# Mehrere Wochen hintereinander (bestehende PDFs werden automatisch geschuetzt)
berichtsheft --kw 39-46

# 100 % offline ohne agy
berichtsheft --kw 39 --no-agy

# Screenshot-Modus erzwingen
berichtsheft --screenshots pfad/zu/screenshots/
```

Wichtige Flags:
- `--force` : Bestehende PDF-Dateien ueberschreiben.
- `-y` / `--yes` : Datenschutz-Rueckfrage vor `agy` automatisch bestaetigen.
- `--datum heute` / `--datum freitag` / `--datum DD.MM.YYYY` : Unterschriftsdatum eintragen.
- `--ausbildungsjahr "1. Ausbildungsjahr"` : Feld `Ausbildungsjahr` ueberschreiben.
- `--echte-stunden` / `--betrieb-stunden 32` : 40-Stunden-Norm ueberschreiben.
- `--schule-dir <pfad>` / `--no-schule` : Schulordner anpassen oder deaktivieren.
- `--unterweisung "- Thema" --unterweisung-stunden 0.5` : Unterweisungs-Block fuellen.
- `--save-training` : Speichert anonymisierte Paare (`chmod 600`) in `training/dataset.jsonl`.

---

## Sicherheitstests ausfuehren

```bash
uv run python tests/test_clockodo_safety.py
```

Prueft u. a. per AST-Audit, dass `clockodo_api.py` ausschliesslich genau ein `requests.get(allow_redirects=False, verify=True)` ohne fremde HTTP-Module enthaelt, sowie Allowlist, Redirect-Blockade, DST-Intervallberechnung, PII-Scrubber, Schul-Datumsparser, Fail-Closed-Verhalten und PDF-Roundtrip.

## Lizenz

MIT – siehe [LICENSE](LICENSE).
