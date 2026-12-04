#!/usr/bin/env python3
"""
CLI-Tool: Clockodo (rein lesende API oder Screenshots) + Google Drive Berufsschule ->
lokaler 1-Pass-Datenschutz-Filter (qwen3:8b) -> Gruppierung & Feinschliff ueber agy
(Gemini 4 Hydrogen) -> IHK-PDF.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from dataclasses import asdict
from pathlib import Path

from clockodo_api import (
    CONFIG_FILE as CLOCKODO_CONFIG_FILE,
    _fetch_all_customer_names,
    fetch_week_reports,
    get_own_user_id,
    interactive_setup as setup_clockodo_interactive,
    load_credentials as load_clockodo_credentials,
    scrub_customer_terms,
)
from clockodo_ocr import (
    DayReport,
    _clean_orphaned_prepositions,
    _sanitize_task_text,
    extract_day_from_screenshot,
    inspect_clockodo_header,
)
from llm_writer import (
    DEFAULT_AGY_EFFORT,
    DEFAULT_AGY_MODEL,
    DEFAULT_MODEL,
    SYSTEM_PROMPT,
    aggregate_weighted_tasks,
    anonymize_bullets_with_ollama,
    anonymize_tasks_with_ollama,
    build_user_prompt,
    format_tasks_with_ollama,
    is_agy_available,
    polish_with_agy,
    summarize_school_with_ollama,
)
from pdf_filler import (
    DEFAULT_TEMPLATE,
    fill_berichtsheft_pdf,
    format_decimal_hours,
    inspect_existing_pdf,
    minutes_to_decimal_str,
    read_betrieb_bullets_from_pdf,
    week_info_from_dates,
)
from school_loader import (
    DEFAULT_SCHOOL_DIR,
    SchoolFile,
    diagnose_missing_school,
    find_school_files_for_week,
    find_week_public_holidays,
)

PROJECT_DIR = Path(__file__).resolve().parent
GDRIVE_OUTPUT_DIR = DEFAULT_SCHOOL_DIR / "Berichtsheft"
LOCAL_FALLBACK_OUTPUT_DIR = PROJECT_DIR / "output"
TRAINING_DATASET = PROJECT_DIR / "training" / "dataset.jsonl"
STYLE_HISTORY_FILE = PROJECT_DIR / "training" / "style_history.jsonl"
CAELESTIA_SCREENSHOTS_DIR = Path.home() / ".cache" / "caelestia" / "screenshots"
IMAGE_EXTS = {".png", ".jpg", ".jpeg", ".webp", ".bmp"}


def default_output_dir() -> Path:
    env_out = os.environ.get("BERICHTSHEFT_OUTPUT_DIR", "").strip()
    if env_out:
        return Path(env_out).expanduser()
    if GDRIVE_OUTPUT_DIR.is_dir():
        return GDRIVE_OUTPUT_DIR
    return LOCAL_FALLBACK_OUTPUT_DIR


def default_screenshots_dir() -> Path:
    """Gibt den Standard-Screenshot-Ordner fuer Linux (Caelestia) bzw. Windows zurueck."""
    if sys.platform == "win32":
        home = Path.home()
        for cand in (
            home / "Pictures" / "Screenshots",
            home / "OneDrive" / "Pictures" / "Screenshots",
            home / "Bilder" / "Bildschirmfotos",
            home / "OneDrive" / "Bilder" / "Bildschirmfotos",
        ):
            if cand.is_dir():
                return cand
        return home / "Pictures" / "Screenshots"
    return CAELESTIA_SCREENSHOTS_DIR


def _default_editor_cmd() -> list[str]:
    """Ermittelt den bevorzugten Texteditor plattformuebergreifend."""
    env_editor = os.environ.get("EDITOR", "").strip()
    if env_editor:
        return shlex.split(env_editor, posix=(os.name != "nt"))
    if sys.platform == "win32":
        return ["notepad.exe"]
    return ["nano"]


def _configure_console_utf8() -> None:
    """Sichert saubere UTF-8-Ausgabe fuer deutsche Umlaute in Windows-Terminals."""
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            reconf = getattr(stream, "reconfigure", None)
            if callable(reconf):
                try:
                    reconf(encoding="utf-8", errors="replace")
                except Exception:
                    pass


def _is_image_file(p: Path) -> bool:
    if not p.is_file():
        return False
    if p.suffix.lower() in IMAGE_EXTS:
        return True
    try:
        with p.open("rb") as fh:
            head = fh.read(12)
        return (
            head.startswith(b"\x89PNG\r\n\x1a\n")
            or head.startswith(b"\xff\xd8\xff")
            or head.startswith(b"RIFF")
        )
    except OSError:
        return False


def auto_detect_latest_clockodo_week(max_scan: int = 15) -> list[Path]:
    """
    Sucht ab den neuesten Dateien im Standard-Screenshot-Ordner automatisch
    alle Clockodo-Screenshots der zuletzt fotografierten Kalenderwoche zusammen.
    """
    shots_dir = default_screenshots_dir()
    if not shots_dir.is_dir():
        return []

    candidates = [p for p in shots_dir.iterdir() if _is_image_file(p)]
    candidates.sort(key=lambda p: p.stat().st_mtime, reverse=True)

    target_week: tuple[int, int] | None = None
    by_date: dict[str, Path] = {}
    undated: list[Path] = []
    non_clockodo_after_hit = 0

    for path in candidates[:max_scan]:
        is_clockodo, date_iso = inspect_clockodo_header(path)
        if not is_clockodo:
            if target_week is not None:
                non_clockodo_after_hit += 1
                if non_clockodo_after_hit >= 3:
                    break
            continue

        non_clockodo_after_hit = 0
        if date_iso:
            d = dt.date.fromisoformat(date_iso)
            iso_wk = (d.isocalendar().year, d.isocalendar().week)
            if target_week is None:
                target_week = iso_wk
            elif iso_wk != target_week:
                break
            by_date.setdefault(date_iso, path)
        else:
            if target_week is None or len(by_date) + len(undated) < 5:
                undated.append(path)

    selected = [by_date[d] for d in sorted(by_date.keys())]
    selected.extend(reversed(undated))
    return selected


def collect_screenshots(paths: list[str], last_n: int = 0) -> list[Path]:
    files: list[Path] = []

    if len(paths) == 1 and paths[0].isdigit() and not Path(paths[0]).exists():
        last_n = int(paths[0])
        paths = []

    shots_dir = default_screenshots_dir()
    if last_n > 0:
        if shots_dir.is_dir():
            candidates = [p for p in shots_dir.iterdir() if _is_image_file(p)]
            candidates.sort(key=lambda p: p.stat().st_mtime)
            files.extend(candidates[-last_n:])
        else:
            print(f"Warnung: Screenshot-Ordner nicht gefunden: {shots_dir}", file=sys.stderr)

    for raw in paths:
        p = Path(raw).expanduser()
        if p.is_dir():
            for child in sorted(p.iterdir()):
                if _is_image_file(child):
                    files.append(child)
        elif p.is_file():
            files.append(p)
        else:
            print(f"Warnung: Pfad nicht gefunden: {p}", file=sys.stderr)

    if not files and not paths and last_n <= 0:
        print(f"[Auto] Suche neueste Clockodo-Woche in {shots_dir}...")
        files = auto_detect_latest_clockodo_week()

    return files


def _resolve_api_week_monday(kw: int | None, year: int | None, vom: str | None) -> dt.date:
    """Bestimmt den Montag der Zielwoche fuer den Clockodo-API-Abruf."""
    today = dt.date.today()
    if vom:
        for fmt in ("%d.%m.%y", "%d.%m.%Y", "%Y-%m-%d"):
            try:
                d = dt.datetime.strptime(vom.strip(), fmt).date()
                return d - dt.timedelta(days=d.weekday())
            except ValueError:
                continue
        raise ValueError(f"Datumsformat fuer --vom nicht erkannt ({vom!r}). Erwartet z. B. 14.09.26.")

    if kw is not None:
        iso_year = year or today.isocalendar().year
        try:
            return dt.date.fromisocalendar(iso_year, kw, 1)
        except ValueError as exc:
            raise ValueError(f"Kalenderwoche {kw} existiert im Jahr {iso_year} nicht.") from exc

    return today - dt.timedelta(days=today.weekday())


def parse_kw_specs(specs: list[str] | None) -> list[int]:
    """
    Parst Kalenderwochen-Angaben wie ['39'], ['39-46'], ['39,40,42'], ['39', '40', '41']
    oder gemischt ['39-41,45'] in eine deduplizierte Liste von KW-Zahlen.
    """
    if not specs:
        return []
    result: list[int] = []
    seen: set[int] = set()
    for raw in specs:
        for part in raw.split(","):
            token = part.strip()
            if not token:
                continue
            if "-" in token:
                bounds = token.split("-", 1)
                if len(bounds) != 2 or not bounds[0].strip().isdigit() or not bounds[1].strip().isdigit():
                    raise SystemExit(f"Fehler: Ungueltiger KW-Bereich {token!r}. Beispiel: --kw 39-46")
                start_kw, end_kw = int(bounds[0].strip()), int(bounds[1].strip())
                if not (1 <= start_kw <= 53 and 1 <= end_kw <= 53) or start_kw > end_kw:
                    raise SystemExit(f"Fehler: Ungueltiger KW-Bereich {token!r} (erwartet 1..53, Start <= Ende).")
                for k in range(start_kw, end_kw + 1):
                    if k not in seen:
                        seen.add(k)
                        result.append(k)
            else:
                if not token.isdigit():
                    raise SystemExit(f"Fehler: Ungueltige Kalenderwoche {token!r}. Beispiel: --kw 39 oder --kw 39-46")
                k = int(token)
                if not (1 <= k <= 53):
                    raise SystemExit(f"Fehler: Kalenderwoche {k} liegt ausserhalb von 1..53.")
                if k not in seen:
                    seen.add(k)
                    result.append(k)
    return result


def compute_normalized_betrieb_hours(
    schule_hours: float = 0.0,
    unterweisung_hours: float = 0.0,
    weekly_target: float = 40.0,
) -> float:
    """Berechnet Betriebsstunden so, dass Betrieb + Unterweisung + Berufsschule immer 40 h ergeben."""
    return max(0.0, round((weekly_target - schule_hours - unterweisung_hours) * 4) / 4.0)


def _resolve_signature_date(datum_arg: str, week_monday: dt.date | None) -> str:
    s = datum_arg.strip()
    if not s:
        return ""
    low = s.lower()
    if low == "heute":
        return dt.date.today().strftime("%d.%m.%Y")
    if low == "freitag" and week_monday is not None:
        return (week_monday + dt.timedelta(days=4)).strftime("%d.%m.%Y")
    return s


def append_training_example(
    anonymized_input_bullets: list[str],
    final_bullets: list[str],
    max_bullets: int = 10,
) -> bool:
    """
    Speichert ein vollstaendig anonymisiertes Trainingsbeispiel im reinen ChatML/TRL-JSONL-Format
    mit Rechten 0600 und Duplikatschutz. Niemals ungepruefte Rohdaten uebergeben!
    """
    TRAINING_DATASET.parent.mkdir(parents=True, exist_ok=True)
    user_content = build_user_prompt(
        [b[2:] if b.startswith("- ") else b for b in anonymized_input_bullets],
        max_bullets=max_bullets,
    )
    assistant_content = "\n".join(final_bullets)
    digest = hashlib.sha256(f"{user_content}\n===\n{assistant_content}".encode("utf-8")).hexdigest()

    # Duplikatpruefung
    if TRAINING_DATASET.is_file():
        for existing_line in TRAINING_DATASET.read_text(encoding="utf-8").splitlines():
            try:
                obj = json.loads(existing_line)
                msgs = obj.get("messages", [])
                if len(msgs) >= 3:
                    ex_digest = hashlib.sha256(
                        f"{msgs[1].get('content', '')}\n===\n{msgs[2].get('content', '')}".encode("utf-8")
                    ).hexdigest()
                    if ex_digest == digest:
                        return False
            except Exception:
                continue

    record = {
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": user_content},
            {"role": "assistant", "content": assistant_content},
        ]
    }
    fd = os.open(str(TRAINING_DATASET), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
    with os.fdopen(fd, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, ensure_ascii=False) + "\n")
    os.chmod(TRAINING_DATASET, stat.S_IRUSR | stat.S_IWUSR)
    return True


def load_style_examples(
    exclude_kw: int | None = None,
    max_weeks: int = 2,
    history_path: Path = STYLE_HISTORY_FILE,
) -> list[list[str]]:
    """Laedt die letzten fertigen, anonymisierten Wochen aus der persoenlichen Stil-Historie."""
    if not history_path.is_file():
        return []
    examples: list[list[str]] = []
    try:
        for line in history_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            obj = json.loads(line)
            rec_kw = obj.get("kw")
            if exclude_kw is not None and rec_kw == exclude_kw:
                continue
            bullets = obj.get("bullets")
            if isinstance(bullets, list):
                cleaned = [str(b).strip() for b in bullets if str(b).strip()]
                if cleaned:
                    examples.append(cleaned)
    except Exception:
        return []
    return examples[-max_weeks:]


def save_style_history(
    kw: int | None,
    bullets: list[str],
    history_path: Path = STYLE_HISTORY_FILE,
    max_entries: int = 20,
) -> bool:
    """
    Speichert finalisierte, anonymisierte Wochen-Stichpunkte (chmod 600, atomar) als
    persoenliche Stil-Referenz fuer kuenftige Wochen.
    """
    norm_bullets = [
        b if b.startswith("- ") else f"- {b.lstrip('-*• ').strip()}"
        for b in (ln.strip() for ln in bullets)
        if b
    ]
    if not norm_bullets:
        return False

    history_path.parent.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    if history_path.is_file():
        for line in history_path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                obj = json.loads(line)
                if isinstance(obj, dict) and isinstance(obj.get("bullets"), list):
                    records.append(obj)
            except Exception:
                continue

    if kw is not None:
        records = [r for r in records if r.get("kw") != kw]
    records = [r for r in records if r.get("bullets") != norm_bullets]
    records.append({"kw": kw, "bullets": norm_bullets})
    records = records[-max_entries:]

    tmp_fd, tmp_name = tempfile.mkstemp(prefix=".style_history_", suffix=".tmp", dir=str(history_path.parent))
    try:
        with os.fdopen(tmp_fd, "w", encoding="utf-8") as fh:
            for rec in records:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
        os.chmod(tmp_name, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(tmp_name, history_path)
        os.chmod(history_path, stat.S_IRUSR | stat.S_IWUSR)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return True


def load_previous_week_bullets(out_dir: Path, kw: int | None) -> list[str]:
    """Liest die betrieblichen Stichpunkte der Vorwoche (KW - 1) fuer sprachliche Abwechslung."""
    if kw is None or kw <= 1:
        return []
    prev_pdf = out_dir / f"Berichtsheft_kw{kw - 1:02d}.pdf"
    if not prev_pdf.is_file():
        return []
    try:
        return read_betrieb_bullets_from_pdf(prev_pdf)
    except Exception:
        return []


def _edit_bullets_in_editor(bullets: list[str]) -> list[str]:
    editor_cmd = _default_editor_cmd()
    with tempfile.NamedTemporaryFile("w+", suffix=".txt", encoding="utf-8", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write("# Pruefe und bereinige die Zeilen vor dem Senden an agy (Zeilen mit # werden ignoriert)\n")
        tmp.write("\n".join(bullets) + "\n")
    try:
        subprocess.run([*editor_cmd, str(tmp_path)], check=False)
        edited = []
        for ln in tmp_path.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if not s or s.startswith("#"):
                continue
            if not s.startswith("- "):
                s = f"- {s.lstrip('-*• ').strip()}"
            edited.append(s)
        return edited or bullets
    finally:
        tmp_path.unlink(missing_ok=True)


def _edit_final_in_editor(
    bullets: list[str],
    school_bullets: list[str],
    editable_school: bool = True,
) -> tuple[list[str], list[str]]:
    editor_cmd = _default_editor_cmd()
    with tempfile.NamedTemporaryFile("w+", suffix=".txt", encoding="utf-8", delete=False) as tmp:
        tmp_path = Path(tmp.name)
        tmp.write("# === BETRIEB ===\n")
        tmp.write("\n".join(bullets) + "\n")
        if editable_school:
            tmp.write("\n# === BERUFSSCHULE ===\n")
            if school_bullets:
                tmp.write("\n".join(school_bullets) + "\n")
    try:
        subprocess.run([*editor_cmd, str(tmp_path)], check=False)
        new_betr: list[str] = []
        new_sch: list[str] = []
        section = "betrieb"
        for ln in tmp_path.read_text(encoding="utf-8").splitlines():
            s = ln.strip()
            if not s:
                continue
            if s.startswith("#"):
                if "BERUFSSCHULE" in s.upper():
                    section = "schule"
                elif "BETRIEB" in s.upper():
                    section = "betrieb"
                continue
            if not s.startswith("- "):
                s = f"- {s.lstrip('-*• ').strip()}"
            if section == "schule" and editable_school:
                new_sch.append(s)
            else:
                new_betr.append(s)
        return (new_betr or bullets), (new_sch if editable_school else school_bullets)
    finally:
        tmp_path.unlink(missing_ok=True)


def _review_final_bullets(
    bullets: list[str],
    school_bullets: list[str],
    editable_school: bool = True,
) -> tuple[bool, list[str], list[str]]:
    """
    Schneller interaktiver Zeilen-Check vor dem PDF-Export (nur im Einzelmodus mit TTY):
    Enter speichert sofort, eine Nummer (z. B. 3 oder S2) aendert/loescht gezielt eine Zeile.
    """
    cur_betr = list(bullets)
    cur_sch = list(school_bullets)

    def _print_preview() -> None:
        print("\n=== Entwurf vor PDF-Export ===")
        print("Betriebliche Taetigkeiten:")
        for idx, line in enumerate(cur_betr, 1):
            len_note = f"  [Hinweis: {len(line)} Zeichen]" if len(line) > 74 else ""
            print(f"  {idx:2d}. {line}{len_note}")
        if editable_school and cur_sch:
            print("Berufsschule:")
            for idx, line in enumerate(cur_sch, 1):
                len_note = f"  [Hinweis: {len(line)} Zeichen]" if len(line) > 74 else ""
                print(f"  S{idx}. {line}{len_note}")

    _print_preview()
    while True:
        try:
            ans = input(
                "\nSpeichern? [Enter=OK / Nr. (z. B. 3, S2)=Aendern / +=Neu / e=Editor / q=Abbrechen]: "
            ).strip()
        except EOFError:
            return True, cur_betr, cur_sch

        low = ans.lower()
        if low in {"", "j", "ja", "y", "yes", "ok"}:
            return True, cur_betr, cur_sch
        if low in {"q", "quit", "a", "abbrechen"}:
            return False, cur_betr, cur_sch
        if low in {"e", "edit", "editor"}:
            cur_betr, cur_sch = _edit_final_in_editor(cur_betr, cur_sch, editable_school=editable_school)
            _print_preview()
            continue
        if low == "+":
            try:
                new_ln = input("Neue Betriebs-Zeile: ").strip()
            except EOFError:
                continue
            if new_ln:
                if not new_ln.startswith("- "):
                    new_ln = f"- {new_ln.lstrip('-*• ').strip()}"
                cur_betr.append(new_ln)
                _print_preview()
            continue
        if low == "s+" and editable_school:
            try:
                new_ln = input("Neue Berufsschul-Zeile: ").strip()
            except EOFError:
                continue
            if new_ln:
                if not new_ln.startswith("- "):
                    new_ln = f"- {new_ln.lstrip('-*• ').strip()}"
                cur_sch.append(new_ln)
                _print_preview()
            continue
        if low.isdigit():
            idx = int(low) - 1
            if 0 <= idx < len(cur_betr):
                print(f"Aktuell [{idx + 1}]: {cur_betr[idx]}")
                try:
                    repl = input("Neu (Enter=behalten, '-'=loeschen): ").strip()
                except EOFError:
                    continue
                if repl == "-":
                    if len(cur_betr) > 1:
                        cur_betr.pop(idx)
                    else:
                        print("Mindestens eine Zeile muss erhalten bleiben.")
                elif repl:
                    cur_betr[idx] = repl if repl.startswith("- ") else f"- {repl.lstrip('-*• ').strip()}"
                _print_preview()
                continue
        if editable_school and low.startswith("s") and low[1:].isdigit():
            idx = int(low[1:]) - 1
            if 0 <= idx < len(cur_sch):
                print(f"Aktuell [S{idx + 1}]: {cur_sch[idx]}")
                try:
                    repl = input("Neu (Enter=behalten, '-'=loeschen): ").strip()
                except EOFError:
                    continue
                if repl == "-":
                    cur_sch.pop(idx)
                elif repl:
                    cur_sch[idx] = repl if repl.startswith("- ") else f"- {repl.lstrip('-*• ').strip()}"
                _print_preview()
                continue
        print("Ungueltige Eingabe. Enter=Speichern, Nummer (z. B. 2 oder S1), +, e oder q.")


def _confirm_before_agy(
    draft_bullets: list[str],
    school_files: list[SchoolFile],
    agy_model: str,
) -> tuple[bool, list[str]]:
    """
    Fail-closed Datenschutz-Kontrollpunkt vor dem Senden an agy:
    Zeigt exakt an, welche lokal anonymisierten Clockodo-Aufgaben und Google-Drive-Schuldateien
    an agy uebergeben werden. Ohne TTY -> lokal bleiben!
    """
    print("\n=== Datenschutz-Check (wird an agy gesendet) ===")
    print(f"Betriebliche Aufgaben (lokal anonymisiert, {len(draft_bullets)} Eintraege):")
    for line in draft_bullets:
        print(f"  {line}")
    if school_files:
        print(f"Berufsschul-Dateien aus Google Drive ({len(school_files)}, direkt fuer agy freigegeben):")
        for sf in school_files:
            snippet = " ".join(sf.excerpt.split())[:100]
            print(f"  - [{sf.matched_date}] ({sf.subject}) {sf.filename}: {snippet or '(wird bei Bedarf direkt gelesen)'}")
    else:
        print("Berufsschul-Dateien: keine fuer diese KW gefunden")

    if not sys.stdin.isatty():
        print("Hinweis: Kein interaktives Terminal erkannt -> bleibe fail-closed 100 % lokal (nutze -y fuer agy).")
        return False, draft_bullets

    while True:
        try:
            ans = input(
                f"\nAn agy ({agy_model}) zur Gruppierung & Formulierung senden? [J=Ja / e=Bearbeiten / n=Lokal bleiben]: "
            ).strip().lower()
        except EOFError:
            return False, draft_bullets

        if ans in {"", "j", "ja", "y", "yes"}:
            return True, draft_bullets
        if ans in {"n", "nein", "no"}:
            return False, draft_bullets
        if ans in {"e", "edit", "b", "bearbeiten"}:
            draft_bullets = _edit_bullets_in_editor(draft_bullets)
            print("\nAktualisierte Liste:")
            for line in draft_bullets:
                print(f"  {line}")
            continue
        print("Bitte J (Enter), e oder n eingeben.")


def _check_overwrite_allowed(out_path: Path, force: bool, batch_mode: bool) -> tuple[bool, str]:
    """
    Schuetzt bestehende (insbesondere bereits unterschriebene) PDFs vor versehentlichem Ueberschreiben.
    """
    info = inspect_existing_pdf(out_path)
    if not info["exists"]:
        return True, ""
    if force:
        return True, ""

    signed_note = " (ACHTUNG: scheint bereits unterschrieben/datiert zu sein!)" if info["signed"] else ""
    if batch_mode:
        return False, f"Existiert bereits{signed_note} — uebersprungen (nutze --force zum Ueberschreiben)"

    if not sys.stdin.isatty():
        return False, f"Zieldatei {out_path} existiert bereits{signed_note}. Nutze --force zum Ueberschreiben."

    try:
        ans = input(f"\nZieldatei {out_path} existiert bereits{signed_note}. Ueberschreiben? [j/N]: ").strip().lower()
    except EOFError:
        return False, "Abgebrochen (Zieldatei existiert bereits)."

    if ans in {"j", "ja", "y", "yes"}:
        return True, ""
    return False, "Nicht ueberschrieben."


def _safety_scrub_bullets(
    bullets: list[str],
    customer_blocklist: list[str],
    preserve_meta_tag: bool = False,
) -> list[str]:
    """
    Sicherheitsnetz nach dem LLM: prueft auf evtl. durchgerutschte Kundenbegriffe/Asset-Codes
    und greift nur ein, wenn tatsaechlich ein Treffer bereinigt werden muss.
    """
    cleaned: list[str] = []
    seen: set[str] = set()
    meta_re = re.compile(r"^(\[\d+\s*min(?:\s*\|[^\]]+)?\])\s*(.*)$", flags=re.IGNORECASE)
    for ln in bullets:
        body = ln[2:] if ln.startswith("- ") else ln
        meta_prefix = ""
        if preserve_meta_tag:
            m = meta_re.match(body.strip())
            if m:
                meta_prefix = m.group(1)
                body = m.group(2)
        body = _sanitize_task_text(body)
        if customer_blocklist:
            body = scrub_customer_terms(body, customer_blocklist)
        body = _clean_orphaned_prepositions(body).strip(" .")
        if not body:
            continue
        full = f"{meta_prefix} {body}".strip() if meta_prefix else body
        dedupe_key = full.lower() if preserve_meta_tag else body.lower()
        if dedupe_key not in seen:
            seen.add(dedupe_key)
            cleaned.append(f"- {full}")
    return cleaned or bullets


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Erstellt ein IHK-Berichtsheft-PDF aus Clockodo (API oder Screenshots) und Google Drive Schulnotizen."
    )
    parser.add_argument(
        "inputs",
        nargs="*",
        help="Optional: Screenshots, Ordner oder Zahl N (leer = Clockodo-API wenn eingerichtet, sonst letzte Clockodo-Screenshots)",
    )
    parser.add_argument(
        "--setup-clockodo",
        action="store_true",
        help=f"Clockodo E-Mail & API-Key sicher in {CLOCKODO_CONFIG_FILE} (chmod 600) einrichten",
    )
    parser.add_argument(
        "--test-clockodo",
        action="store_true",
        help="Prueft die rein lesende Clockodo-API-Verbindung (GET /api/v4/users/me)",
    )
    parser.add_argument("--api", action="store_true", help="Clockodo-API (rein lesend) erzwingen")
    parser.add_argument("--screenshots", action="store_true", help="Screenshot-OCR statt Clockodo-API verwenden")
    parser.add_argument(
        "--last",
        type=int,
        default=0,
        metavar="N",
        help="Nimmt automatisch die letzten N Screenshots aus ~/.cache/caelestia/screenshots",
    )
    parser.add_argument(
        "-o",
        "--out",
        help="Zielpfad fuer das PDF (Standard: ~/GoogleDrive/Ausbildung/Berichtsheft/Berichtsheft_kwXX.pdf)",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Bestehende PDF-Dateien ohne Rueckfrage ueberschreiben (Vorsicht bei unterschriebenen Berichten)",
    )
    parser.add_argument(
        "--kw",
        nargs="+",
        help="Eine oder mehrere Kalenderwochen, z. B. --kw 39, --kw 39-46 oder --kw 39 40 42",
    )
    parser.add_argument("--jahr", type=int, help="Jahr fuer --kw (Standard: aktuelles Jahr)")
    parser.add_argument("--vom", help="Ausbildungswoche vom (DD.MM.YY)")
    parser.add_argument("--bis", help="Ausbildungswoche bis zum (DD.MM.YY)")
    parser.add_argument("--ausbildungsjahr", default="", help="Optionales Ueberschreiben des Feldes 'Ausbildungsjahr'")
    parser.add_argument(
        "--betrieb-stunden",
        type=float,
        help="Gesamtstunden 'Betriebliche Taetigkeiten' manuell setzen (sonst automatisch 40 - Schule - Unterweisung)",
    )
    parser.add_argument(
        "--echte-stunden",
        action="store_true",
        help="Echte gestempelte Clockodo-Stunden statt automatischer 40-Stunden-Norm nutzen",
    )
    parser.add_argument(
        "--nur-ticket-stunden",
        action="store_true",
        help="Nur die Stunden der sichtbaren Kundentickets zaehlen",
    )
    parser.add_argument(
        "--unterweisung",
        default="",
        help="Optionaler Text fuer 'Unterweisungen, betrieblicher Unterricht, sonstige Schulungen'",
    )
    parser.add_argument("--unterweisung-stunden", type=float, default=None, help="Stunden fuer Unterweisungen")
    parser.add_argument(
        "--schule",
        default="",
        help="Manueller Text fuer 'Themen des Berufsschulunterrichts' (ueberschreibt Google Drive Auto-Import)",
    )
    parser.add_argument(
        "--schule-stunden",
        type=float,
        default=None,
        help="Stunden fuer Berufsschule (Standard: automatisch 8, wenn Schuldateien gefunden werden)",
    )
    parser.add_argument(
        "--schule-dir",
        default=str(DEFAULT_SCHOOL_DIR),
        help=f"Google-Drive-Schulordner (Standard: {DEFAULT_SCHOOL_DIR})",
    )
    parser.add_argument(
        "--no-schule",
        action="store_true",
        help="Keinen automatischen Berufsschul-Import aus Google Drive durchfuehren",
    )
    parser.add_argument(
        "--datum",
        default="",
        help="Unterschriftsdatum Auszubildender (z. B. 21.11.2026, 'heute' oder 'freitag')",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_MODEL,
        help=f"Lokales Ollama-Modell fuer Stufe 1 (Standard: {DEFAULT_MODEL})",
    )
    parser.add_argument(
        "--agy-model",
        default=DEFAULT_AGY_MODEL,
        help=f"Antigravity-Modell fuer Stufe 2 Feinschliff (Standard: {DEFAULT_AGY_MODEL})",
    )
    parser.add_argument(
        "--agy-effort",
        default=DEFAULT_AGY_EFFORT,
        help=f"Antigravity Effort (Standard: {DEFAULT_AGY_EFFORT})",
    )
    parser.add_argument(
        "--no-agy",
        action="store_true",
        help="100 %% lokal bleiben (kein Feinschliff ueber agy)",
    )
    parser.add_argument(
        "-y",
        "--yes",
        action="store_true",
        help="Datenschutz-Bestaetigung vor agy automatisch mit Ja beantworten",
    )
    parser.add_argument(
        "--max-zeilen",
        type=int,
        default=10,
        help="Maximale Anzahl Stichpunkte im Block Betriebliche Taetigkeiten (Standard: 10)",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="Gefilterte Eintraege direkt ohne LLM und ohne agy ins PDF schreiben",
    )
    parser.add_argument(
        "--save-training",
        action="store_true",
        help="Speichert vollstaendig anonymisierte Paare in training/dataset.jsonl (0600)",
    )
    parser.add_argument(
        "--template",
        default=str(DEFAULT_TEMPLATE),
        help="Pfad zur ausfuellbaren PDF-Vorlage",
    )
    return parser.parse_args()


def _process_single_week(
    args: argparse.Namespace,
    use_api: bool,
    creds,
    target_kw: int | None,
    batch_mode: bool = False,
    preloaded_user_id: int | None = None,
    preloaded_customer_names: list[str] | None = None,
) -> tuple[Path | None, str]:
    """Verarbeitet eine einzelne Kalenderwoche und liefert (pdf_pfad, status_text) zurueck."""
    # Fruehe Bestandspruefung im Batch-Modus (spart API/LLM-Zeit bei schon fertigen PDFs)
    if batch_mode and target_kw is not None and not args.force:
        candidate_out = default_output_dir() / f"Berichtsheft_kw{target_kw:02d}.pdf"
        allowed, reason = _check_overwrite_allowed(candidate_out, force=False, batch_mode=True)
        if not allowed:
            print(f"  [Uebersprungen] {candidate_out.name}: {reason}")
            return None, reason

    days: list[DayReport] = []
    weighted_entries: list[tuple[str, int, str, str]] = []
    dates: list[str] = []
    customer_blocklist: list[str] = []
    week_monday: dt.date | None = None

    if use_api:
        week_monday = _resolve_api_week_monday(target_kw, args.jahr, args.vom if not batch_mode else None)
        iso_kw = week_monday.isocalendar().week
        week_friday = week_monday + dt.timedelta(days=4)
        print(
            f"[1/4] Lade eigene Clockodo-Eintraege fuer KW {iso_kw:02d} "
            f"({week_monday.strftime('%d.%m.%y')} - {week_friday.strftime('%d.%m.%y')}) "
            "rein lesend per GET..."
        )
        days, customer_blocklist = fetch_week_reports(
            week_monday,
            creds,
            sanitize=True,
            return_blocklist=True,
            my_user_id=preloaded_user_id,
            all_customer_names=preloaded_customer_names,
        )
        if not days:
            prev_kw = (week_monday - dt.timedelta(days=7)).isocalendar().week
            msg = f"Keine eigenen Clockodo-Eintraege fuer KW {iso_kw:02d} (evtl. Urlaub/Krank)."
            if batch_mode:
                print(f"  [Uebersprungen] {msg}")
                return None, msg
            raise RuntimeError(f"{msg} Fuer die vorherige Woche nutze z. B.: berichtsheft --kw {prev_kw}")

        print(f"  -> Lokale Kunden-Sperrliste aktiv ({len(customer_blocklist)} Begriffe im RAM gefiltert).")

        for report in days:
            if report.date:
                dates.append(report.date)
            print(
                f"  - {report.date}: {len(report.entries)} Taetigkeiten "
                f"(Tageszeit: {minutes_to_decimal_str(report.day_total_minutes)} h, "
                f"{report.skipped_internal} interne Bloecke ignoriert)"
            )
            for entry in report.entries:
                weighted_entries.append((entry.task, entry.minutes, report.date or "", entry.category))
    else:
        files = collect_screenshots(args.inputs, last_n=args.last)
        if not files:
            raise RuntimeError(
                "Keine gueltigen Clockodo-Screenshots gefunden. "
                "Nutze 'berichtsheft --setup-clockodo' fuer die API, 'berichtsheft 4' oder gib Pfade an."
            )

        print(f"[1/4] Lese {len(files)} Screenshot(s) lokal per OCR aus (Kunde/Abteilung/Intern wird gefiltert)...")
        for f in files:
            report = extract_day_from_screenshot(f, sanitize=True)
            days.append(report)
            if report.date:
                dates.append(report.date)
            day_label = report.date or f.name
            print(
                f"  - {day_label}: {len(report.entries)} Taetigkeiten "
                f"(Tageszeit: {minutes_to_decimal_str(report.day_total_minutes)} h, "
                f"{report.skipped_internal} interne Bloecke ignoriert)"
            )
            for entry in report.entries:
                weighted_entries.append((entry.task, entry.minutes, report.date or "", entry.category))

        # Warnung, wenn Screenshots aus unterschiedlichen Wochen stammen
        distinct_weeks = {
            (dt.date.fromisoformat(d).isocalendar().year, dt.date.fromisoformat(d).isocalendar().week)
            for d in dates
        }
        if len(distinct_weeks) > 1:
            print(f"  [Warnung] Screenshots stammen aus mehreren Kalenderwochen: {sorted(distinct_weeks)}", file=sys.stderr)

    weighted_tasks = aggregate_weighted_tasks(weighted_entries)
    if not weighted_tasks:
        msg = f"Keine verwertbaren Ticket-Taetigkeiten fuer KW {target_kw or '?'} gefunden."
        if batch_mode:
            print(f"  [Uebersprungen] {msg}")
            return None, msg
        raise RuntimeError(msg)

    # Zeitraum & Kalenderwoche bestimmen
    if week_monday is not None:
        auto_from = week_monday.strftime("%d.%m.%y")
        auto_to = (week_monday + dt.timedelta(days=4)).strftime("%d.%m.%y")
        auto_kw = week_monday.isocalendar().week
    else:
        auto_from, auto_to, auto_kw = week_info_from_dates(dates)
        if dates:
            first_d = sorted(dt.date.fromisoformat(d) for d in dates)[0]
            week_monday = first_d - dt.timedelta(days=first_d.weekday())

    week_from = (args.vom if not batch_mode else None) or auto_from
    week_to = (args.bis if not batch_mode else None) or auto_to
    kw = target_kw or auto_kw

    # Hinweis bei gesetzlichen Feiertagen in dieser Arbeitswoche
    if week_monday is not None:
        week_holidays = find_week_public_holidays(week_monday)
        if week_holidays:
            hol_str = ", ".join(f"{d.strftime('%d.%m.')} {lbl}" for d, lbl in week_holidays)
            print(f"  [Info] Gesetzlicher Feiertag (RLP) in dieser Woche: {hol_str}")

    # Zielpfad bestimmen & Ueberschreibschutz pruefen (vor LLM-Arbeit)
    if args.out and not batch_mode:
        out_path = Path(args.out).expanduser()
    else:
        fname = f"Berichtsheft_kw{kw:02d}.pdf" if kw else "Berichtsheft_neu.pdf"
        out_path = default_output_dir() / fname

    allowed, skip_reason = _check_overwrite_allowed(out_path, force=args.force, batch_mode=batch_mode)
    if not allowed:
        if batch_mode:
            print(f"  [Uebersprungen] {out_path.name}: {skip_reason}")
            return None, skip_reason
        print(skip_reason, file=sys.stderr)
        return None, skip_reason

    # Berufsschul-Dateien aus Google Drive fuer diese Woche suchen + Ferien-/Betriebswoche-Check
    school_files: list[SchoolFile] = []
    if not args.no_schule and not args.schule and week_monday is not None:
        school_root = Path(args.schule_dir).expanduser()
        print(f"[2/4] Pruefe Google Drive ({school_root}) fuer Woche ab {week_monday.isoformat()}...")
        school_files = find_school_files_for_week(week_monday, school_root=school_root)
        if school_files:
            print(f"  -> {len(school_files)} Berufsschul-Datei(en) gefunden:")
            for sf in school_files:
                print(f"     - [{sf.matched_date}] ({sf.subject}) {sf.filename}")
        else:
            day_mins = {d.date: d.day_total_minutes for d in days if d.date}
            reason, is_warn = diagnose_missing_school(week_monday, day_mins)
            prefix = "  [WARNUNG]" if is_warn else "  [Info]"
            print(f"{prefix} {reason}")
    else:
        print("[2/4] Automatischer Google-Drive-Schulimport uebersprungen.")

    # Kontext fuer natuerliche Abwechslung & persoenlichen Stil laden
    prev_week_bullets = load_previous_week_bullets(out_path.parent, kw)
    style_examples = load_style_examples(exclude_kw=kw)
    if prev_week_bullets and kw:
        print(f"  -> Vorwoche (KW {kw - 1:02d}) geladen ({len(prev_week_bullets)} Punkte fuer sprachliche Abwechslung).")
    if style_examples:
        print(f"  -> Persoenliche Stil-Historie geladen ({len(style_examples)} Woche(n)).")

    # Stufe 1 (lokal): 1-Pass-Anonymisierung via Ollama -> Stufe 2: Gruppierung & Feinschliff via agy
    school_bullets: list[str] = []
    agy_succeeded = False
    anonymized_draft: list[str] = []

    agy_available = (not args.no_agy) and is_agy_available()
    if not args.no_agy and not agy_available:
        print("  [Info] agy ist auf diesem System nicht installiert -> nutze automatisch 100 % lokalen Ollama-Modus.")

    if args.no_llm:
        print("[3/4] --no-llm aktiv: uebernehme gefilterte Zeilen direkt.")
        bullets = [f"- {t}" for t in weighted_tasks[: args.max_zeilen]]
        anonymized_draft = list(bullets)
    elif agy_available:
        print(f"[3/4] Lokale 1-Pass-Anonymisierung via Ollama ({args.model}) fuer {len(weighted_tasks)} Aufgaben...")
        anonymizer_ok = True
        anonymized_tasks: list[str] = []
        try:
            anonymized_tasks = anonymize_tasks_with_ollama(weighted_tasks, model=args.model)
            anonymized_tasks = _safety_scrub_bullets(
                anonymized_tasks,
                customer_blocklist,
                preserve_meta_tag=True,
            )
            anonymized_draft = list(anonymized_tasks)
        except Exception as exc:
            anonymizer_ok = False
            print(
                f"  [WARNUNG] Lokaler Datenschutz-Filter fehlgeschlagen ({exc}). "
                "Deaktiviere agy sicherheitshalber fuer diese Woche (fail-closed).",
                file=sys.stderr,
            )

        use_agy = anonymizer_ok
        if use_agy and not args.yes:
            use_agy, anonymized_tasks = _confirm_before_agy(anonymized_tasks, school_files, args.agy_model)
            anonymized_draft = list(anonymized_tasks)

        if use_agy:
            print(f"  -> Gruppierung & Feinschliff ueber agy ({args.agy_model})...")
            try:
                bullets, school_bullets = polish_with_agy(
                    anonymized_tasks,
                    [asdict(sf) for sf in school_files],
                    agy_model=args.agy_model,
                    agy_effort=args.agy_effort,
                    max_betrieblich=args.max_zeilen,
                    previous_week_bullets=prev_week_bullets,
                    style_examples=style_examples,
                )
                agy_succeeded = True
            except Exception as exc:
                print(
                    f"Warnung: agy-Feinschliff fehlgeschlagen ({exc}). Formuliere stattdessen lokal mit Ollama.",
                    file=sys.stderr,
                )
                bullets = format_tasks_with_ollama(
                    anonymized_tasks,
                    model=args.model,
                    max_bullets=args.max_zeilen,
                    previous_week_bullets=prev_week_bullets,
                    style_examples=style_examples,
                )
                bullets = _safety_scrub_bullets(bullets, customer_blocklist)
                if school_files:
                    try:
                        school_bullets = summarize_school_with_ollama(
                            [asdict(sf) for sf in school_files], model=args.model
                        )
                    except Exception as sch_exc:
                        print(f"Warnung: Lokale Schul-Zusammenfassung fehlgeschlagen ({sch_exc}).", file=sys.stderr)
        else:
            print(f"  -> Bleibe 100 % lokal — formuliere mit Ollama ({args.model})...")
            local_input = anonymized_tasks if anonymizer_ok else weighted_tasks
            bullets = format_tasks_with_ollama(
                local_input,
                model=args.model,
                max_bullets=args.max_zeilen,
                previous_week_bullets=prev_week_bullets,
                style_examples=style_examples,
            )
            if not anonymizer_ok:
                try:
                    bullets = anonymize_bullets_with_ollama(bullets, model=args.model)
                except Exception as exc:
                    print(f"  [WARNUNG] Lokaler Datenschutz-Feinfilter fehlgeschlagen ({exc}).", file=sys.stderr)
            bullets = _safety_scrub_bullets(bullets, customer_blocklist)
            if not anonymized_draft:
                anonymized_draft = list(bullets)
            if school_files:
                print(f"  -> Fasse {len(school_files)} Berufsschul-Datei(en) lokal mit Ollama ({args.model}) zusammen...")
                try:
                    school_bullets = summarize_school_with_ollama(
                        [asdict(sf) for sf in school_files], model=args.model
                    )
                except Exception as sch_exc:
                    print(f"Warnung: Lokale Schul-Zusammenfassung fehlgeschlagen ({sch_exc}).", file=sys.stderr)
    else:
        print(f"[3/4] 100 % lokale Formulierung & Anonymisierung via Ollama ({args.model})...")
        bullets = format_tasks_with_ollama(
            weighted_tasks,
            model=args.model,
            max_bullets=args.max_zeilen,
            previous_week_bullets=prev_week_bullets,
            style_examples=style_examples,
        )
        print(f"  -> Lokaler Datenschutz-Feinfilter via Ollama ({args.model})...")
        try:
            bullets = anonymize_bullets_with_ollama(bullets, model=args.model)
        except Exception as exc:
            print(f"  [WARNUNG] Lokaler Datenschutz-Feinfilter fehlgeschlagen ({exc}).", file=sys.stderr)
        bullets = _safety_scrub_bullets(bullets, customer_blocklist)
        anonymized_draft = list(bullets)
        if school_files:
            print(f"  -> Fasse {len(school_files)} Berufsschul-Datei(en) lokal mit Ollama ({args.model}) zusammen...")
            try:
                school_bullets = summarize_school_with_ollama(
                    [asdict(sf) for sf in school_files], model=args.model
                )
            except Exception as sch_exc:
                print(f"Warnung: Lokale Schul-Zusammenfassung fehlgeschlagen ({sch_exc}).", file=sys.stderr)

    # Schneller interaktiver Zeilen-Check vor dem PDF-Export (nur Einzelmodus mit TTY, ohne -y)
    if not args.no_llm and not args.yes and not batch_mode and sys.stdin.isatty():
        approved, bullets, school_bullets = _review_final_bullets(
            bullets,
            school_bullets,
            editable_school=not bool(args.schule),
        )
        if not approved:
            print("Abgebrochen, kein PDF geschrieben.")
            return None, "Abgebrochen durch Benutzer"

    # Persoenliche Stil-Historie mit den finalen anonymisierten Stichpunkten aktualisieren
    if not args.no_llm and bullets:
        try:
            save_style_history(kw, bullets)
        except Exception as exc:
            print(f"  [Hinweis] Stil-Historie konnte nicht gespeichert werden ({exc}).", file=sys.stderr)

    # Trainingsdaten nur speichern, wenn vollstaendig anonymisiert und hochwertig (agy oder manuell bestaetigt)
    if args.save_training and bullets and anonymized_draft and (agy_succeeded or args.no_agy):
        saved = append_training_example(anonymized_draft, bullets, max_bullets=args.max_zeilen)
        if saved:
            print(f"  -> Vollstaendig anonymisiertes Trainingsbeispiel gespeichert in {TRAINING_DATASET} (chmod 600)")
        else:
            print("  -> Trainingsbeispiel bereits vorhanden (Duplikat uebersprungen).")

    # Berufsschul-Text & Stunden final bestimmen
    if args.schule:
        sch_text = args.schule.replace("\\n", "\n")
    elif school_bullets:
        sch_text = "\n".join(school_bullets)
    else:
        sch_text = ""

    if args.schule_stunden is not None:
        sch_hours_num = float(args.schule_stunden)
        sch_hours = format_decimal_hours(sch_hours_num)
    elif sch_text:
        sch_hours_num = 8.0
        sch_hours = "8"
    else:
        sch_hours_num = 0.0
        sch_hours = ""

    unt_text = args.unterweisung.replace("\\n", "\n")
    if args.unterweisung_stunden is not None:
        unt_hours_num = float(args.unterweisung_stunden)
        unt_hours = format_decimal_hours(unt_hours_num)
    else:
        unt_hours_num = 0.0
        unt_hours = ""

    # Gesamtstunden Betrieb bestimmen (Standard: immer exakt 40 h gesamt fuer die Woche)
    clockodo_hours_str = minutes_to_decimal_str(sum(d.day_total_minutes for d in days))
    if args.betrieb_stunden is not None:
        betrieb_hours_str = format_decimal_hours(args.betrieb_stunden)
    elif args.echte_stunden:
        betrieb_hours_str = clockodo_hours_str
    elif args.nur_ticket_stunden:
        betrieb_hours_str = minutes_to_decimal_str(sum(d.ticket_minutes for d in days))
    else:
        norm_hours = compute_normalized_betrieb_hours(sch_hours_num, unt_hours_num, weekly_target=40.0)
        betrieb_hours_str = format_decimal_hours(norm_hours)

    azubi_date = _resolve_signature_date(args.datum, week_monday)

    print(f"[4/4] Schreibe PDF (atomar): {out_path}")
    out_path, overflow_warnings = fill_berichtsheft_pdf(
        output_path=out_path,
        betrieblich_bullets=bullets,
        betrieblich_hours=betrieb_hours_str,
        week_from=week_from,
        week_to=week_to,
        unterweisungen_text=unt_text,
        unterweisungen_hours=unt_hours,
        berufsschule_text=sch_text,
        berufsschule_hours=sch_hours,
        azubi_date=azubi_date,
        ausbildungsjahr=args.ausbildungsjahr,
        template_path=args.template,
    )

    for warn in overflow_warnings:
        print(f"  [Warnung] {warn}", file=sys.stderr)

    print("\n=== Fertiges Berichtsheft ===")
    print(f"Woche:            {week_from} - {week_to} (KW {kw if kw else '?'})")
    print(f"Betrieb-Stunden:  {betrieb_hours_str} (Clockodo gestempelt: {clockodo_hours_str} h)")
    for line in bullets:
        print(f"  {line}")
    if sch_text:
        print(f"\nBerufsschule ({sch_hours} h):")
        for line in sch_text.splitlines():
            print(f"  {line}")
    print(f"\nGespeichert unter: {out_path}")
    return out_path, f"OK ({betrieb_hours_str} h Betrieb" + (f" + {sch_hours} h Schule)" if sch_hours else ")")


def main() -> None:
    _configure_console_utf8()
    args = parse_args()

    if args.setup_clockodo:
        setup_clockodo_interactive()
        return

    if args.test_clockodo:
        creds = load_clockodo_credentials()
        if creds is None:
            print(
                f"Keine Zugangsdaten in {CLOCKODO_CONFIG_FILE} gefunden. "
                "Starte 'berichtsheft --setup-clockodo' oder trage E-Mail & API-Key dort ein.",
                file=sys.stderr,
            )
            sys.exit(1)
        user_id = get_own_user_id(creds)
        print(f"Clockodo-Verbindung OK (rein lesend). Deine User-ID: {user_id}")
        return

    kw_list = parse_kw_specs(args.kw)

    if kw_list and args.vom:
        print("Fehler: --kw und --vom koennen nicht gleichzeitig angegeben werden.", file=sys.stderr)
        sys.exit(1)

    creds = load_clockodo_credentials()
    explicit_screenshots = bool(args.screenshots or args.inputs or args.last > 0)
    use_api = args.api or (creds is not None and not explicit_screenshots)

    if use_api and creds is None:
        print(
            f"Fehler: --api verlangt gueltige Zugangsdaten in {CLOCKODO_CONFIG_FILE}. "
            "Fuehre zuerst 'berichtsheft --setup-clockodo' aus.",
            file=sys.stderr,
        )
        sys.exit(1)

    if len(kw_list) > 1:
        if not use_api:
            print("Fehler: Mehrere Kalenderwochen (--kw 39-46) funktionieren nur im Clockodo-API-Modus.", file=sys.stderr)
            sys.exit(1)
        if args.out:
            print("Fehler: --out kann nicht zusammen mit mehreren Kalenderwochen genutzt werden.", file=sys.stderr)
            sys.exit(1)
        if any([args.vom, args.bis, args.schule, args.unterweisung]):
            print(
                "Fehler: Wochenspezifische Flags (--vom, --bis, --schule, --unterweisung) "
                "koennen nicht im Mehrfach-KW-Serienlauf verwendet werden.",
                file=sys.stderr,
            )
            sys.exit(1)

        print(f"=== Serienlauf fuer {len(kw_list)} Kalenderwochen: {', '.join(f'KW {k:02d}' for k in kw_list)} ===")
        preloaded_uid = get_own_user_id(creds)
        preloaded_customers = _fetch_all_customer_names(creds)
        print(f"Clockodo-Basisdaten vorgeladen (User-ID {preloaded_uid}, {len(preloaded_customers)} Kunden fuer lokale Sperrliste).\n")

        summary: list[tuple[int, Path | None, str]] = []
        for idx, k in enumerate(kw_list, 1):
            print(f"\n==================== [{idx}/{len(kw_list)}] KW {k:02d} ====================")
            try:
                out_path, status = _process_single_week(
                    args=args,
                    use_api=True,
                    creds=creds,
                    target_kw=k,
                    batch_mode=True,
                    preloaded_user_id=preloaded_uid,
                    preloaded_customer_names=preloaded_customers,
                )
            except Exception as exc:
                print(f"  [FEHLER] KW {k:02d}: {exc}", file=sys.stderr)
                out_path, status = None, f"FEHLER: {exc}"
            summary.append((k, out_path, status))

        print("\n================ ZUSAMMENFASSUNG ================")
        for k, out_path, status in summary:
            if out_path is not None:
                print(f"  KW {k:02d}: {status} -> {out_path}")
            else:
                print(f"  KW {k:02d}: UEBERSPRUNGEN/FEHLER ({status})")
        return

    single_kw = kw_list[0] if kw_list else None
    try:
        _process_single_week(
            args=args,
            use_api=use_api,
            creds=creds,
            target_kw=single_kw,
            batch_mode=False,
        )
    except Exception as exc:
        print(f"Fehler: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nAbgebrochen.", file=sys.stderr)
        sys.exit(130)
