# Berichtsheft-Generator (v1.0.0)

Automatisierter, datenschutzorientierter IHK-Wochenbericht-Generator fuer IT-Auszubildende.
Kombiniert Zeiteintraege aus **Clockodo** (rein lesende REST-API oder lokale Screenshot-OCR) mit **Berufsschul-Notizen** (z. B. aus Google Drive via `rclone`), anonymisiert alle Kundendaten lokal ueber Python + **Ollama (`qwen3:8b`)**, verfeinert optional ueber `agy` und fuellt direkt deine ausfuellbare **IHK-PDF-Vorlage (AcroForm)** aus.

---

## Features & Datenschutz-Architektur

1. **Rein lesende Clockodo-API (`clockodo_api.py`):**
   - Ausschliesslich ein einziger HTTP-`GET`-Aufruf (`allow_redirects=False`, `verify=True`) gegen eine strikte Read-Only-Allowlist (`/api/v4/users/me`, `/api/v2/users`, `/api/v2/entries`, `/api/v3/customers`). Kein `POST`, `PUT`, `PATCH` oder `DELETE`.
   - Zugangsdaten liegen getrennt vom Repository unter `~/.config/berichtsheft/clockodo.env` (`chmod 600`, atomar geschrieben).
   - Filtert strikt auf die eigene `users_id` (keine Kollegen-Eintraege).
   - Baut lokal im RAM eine dynamische Kunden-Sperrliste auf (inkl. Bindestrich-Namen, Umlaut-Varianten und Genitiv) und entfernt Kundennamen, interne Arbeitszeiten, Ticketnummern, E-Mails, Telefonnummern, UNC-Pfade, private IPs und Asset-Codes deterministisch **vor** jeder KI.
   - Weder Ollama noch `agy` sehen jemals deinen API-Key oder Clockodo.
2. **Offline Screenshot-OCR Fallback (`clockodo_ocr.py`):**
   - Liest Clockodo-Tagesansichten lokal per Tesseract-OCR aus und schneidet Kunde/Abteilung/interne Arbeitszeit deterministisch weg.
3. **Automatischer Berufsschul-Import (`school_loader.py`):**
   - Liest passende Fach-Dateien (`.docx`, `.pptx`, `.pdf`, `.txt`, `.md`, inkl. nativer Google Docs via `rclone cat`) fuer die gewaehlte Kalenderwoche aus `~/GoogleDrive/Ausbildung/` (konfigurierbar via `--schule-dir`).
   - Integrierter Ferien-, Feiertags- und Betriebswoche-Check.
4. **Lokale Vorverarbeitung + optionaler Feinschliff (`llm_writer.py`):**
   - Gewichtet und aggregiert Aufgaben nach Zeitaufwand und formuliert sie lokal ueber **Ollama (`qwen3:8b`, `think: false`)** vor, gefolgt von einem zweiten lokalen Datenschutz-Feinfilter (fail-closed bei Fehler oder ohne TTY).
   - Interaktiver Datenschutz-Check (`[J=Ja / e=Bearbeiten / n=Lokal bleiben]`) vor dem optionalen sprachlichen Feinschliff ueber `agy`.
5. **Sicherer PDF-Export (`pdf_filler.py`):**
   - Atomares Speichern, Schutz vor Ueberschreiben bestehender/unterschriebener PDFs (ohne `--force`), automatische 40-Stunden-Wochennorm (`Betrieb + Unterweisung + Berufsschule = 40 h`), WinAnsi-Normalisierung und Box-Ueberlaufpruefung.

---

## Voraussetzungen & Installation

- Python >= 3.11 + [`uv`](https://docs.astral.sh/uv/)
- [Ollama](https://ollama.com/) (empfohlen: `ollama pull qwen3:8b`; unter Arch Linux mit Intel Arc iGPU zusaetzlich `ollama-vulkan` + `OLLAMA_VULKAN=1` + `OLLAMA_IGPU_ENABLE=1`)
- Optional: `tesseract` (nur fuer Screenshot-OCR), `rclone` (fuer Google Drive), `agy` (fuer optionalen Cloud-Feinschliff)

```bash
git clone https://github.com/csx5/berichtsheft-generator.git
cd berichtsheft-generator
uv sync
```

### PDF-Vorlage ablegen
Lege deine ausfuellbare IHK-Wochenbericht-Vorlage unter `templates/berichtsheft_vorlage.pdf` ab (siehe [templates/README.md](templates/README.md)). Alle `*.pdf`-Dateien werden per `.gitignore` ignoriert.

### Clockodo-API einmalig einrichten (optional)
```bash
uv run python berichtsheft.py --setup-clockodo
uv run python berichtsheft.py --test-clockodo
```

---

## Nutzung

```bash
# Aktuelle Woche
uv run python berichtsheft.py

# Einzelne Kalenderwoche
uv run python berichtsheft.py --kw 39

# Mehrere Wochen hintereinander (bestehende PDFs werden automatisch geschuetzt)
uv run python berichtsheft.py --kw 39-46

# 100 % offline ohne agy
uv run python berichtsheft.py --kw 39 --no-agy

# Screenshot-Modus erzwingen
uv run python berichtsheft.py --screenshots pfad/zu/screenshots/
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
