#!/usr/bin/env python3
"""
Lokaler Clockodo-Screenshot-Extraktor (100 % offline, Datenschutz-Filter vor jedem LLM).

Erkennt die Tagesansicht von Clockodo ("Time entries"), filtert hart:
- linke Kalender-Spalte (wird nie gelesen)
- Kunde & Abteilung / Leistung (Kopfzeile jeder Karte wird verworfen)
- Ticketnummern (#12345)
- Eintraege mit "interne Arbeitszeit" (werden komplett uebersprungen)
- Personen- & typische Geraetenamen im Tickettext (optional sanitiert)
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Optional

from PIL import Image


MONTH_MAP = {
    "january": 1, "januar": 1, "jan": 1,
    "february": 2, "februar": 2, "feb": 2,
    "march": 3, "maerz": 3, "märz": 3, "mar": 3,
    "april": 4, "apr": 4,
    "may": 5, "mai": 5,
    "june": 6, "juni": 6, "jun": 6,
    "july": 7, "juli": 7, "jul": 7,
    "august": 8, "aug": 8,
    "september": 9, "sep": 9, "sept": 9,
    "october": 10, "oktober": 10, "oct": 10, "okt": 10,
    "november": 11, "nov": 11,
    "december": 12, "dezember": 12, "dec": 12, "dez": 12,
}


@dataclass
class TimeEntry:
    task: str
    minutes: int
    duration_str: str
    time_range: str = ""
    category: str = ""


@dataclass
class DayReport:
    source_file: str
    date: Optional[str]  # ISO YYYY-MM-DD
    entries: list[TimeEntry]
    ticket_minutes: int
    day_total_minutes: int
    skipped_internal: int = 0


def _find_tesseract_bin() -> str:
    """Findet die Tesseract-Binary (PATH sowie typische Windows-Installationspfade)."""
    found = shutil.which("tesseract")
    if found:
        return found
    if sys.platform == "win32":
        candidates = [
            Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "Tesseract-OCR" / "tesseract.exe",
            Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")) / "Tesseract-OCR" / "tesseract.exe",
            Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Tesseract-OCR" / "tesseract.exe",
        ]
        for cand in candidates:
            if cand.is_file():
                return str(cand)
    return "tesseract"


def _run_tesseract(img: Image.Image, lang: str = "deu+eng", psm: int = 6, tsv: bool = False) -> str:
    tmp_path: Optional[Path] = None
    try:
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
            tmp_path = Path(tmp.name)
        img.save(str(tmp_path))
        cmd = [_find_tesseract_bin(), str(tmp_path), "stdout", "-l", lang, "--psm", str(psm)]
        if tsv:
            cmd.append("tsv")
        try:
            out = subprocess.check_output(cmd, stderr=subprocess.DEVNULL, timeout=30)
        except FileNotFoundError as exc:
            hint = (
                "Bitte 'install.ps1 -WithOcr' ausfuehren oder Tesseract-OCR installieren."
                if sys.platform == "win32"
                else "Bitte Paket 'tesseract' installieren (oder './install.sh --with-ocr')."
            )
            raise RuntimeError(f"Tesseract OCR nicht gefunden. {hint}") from exc
        except subprocess.TimeoutExpired as exc:
            raise RuntimeError("Tesseract OCR hat das Zeitlimit (30s) ueberschritten.") from exc
        return out.decode("utf-8", errors="replace")
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def _parse_tsv_lines(tsv_text: str) -> list[dict]:
    """Gruppiert Tesseract-TSV-Woerter nach Zeilen mit Bounding-Box."""
    grouped: dict[tuple[int, int, int], list[dict]] = {}
    for row in tsv_text.splitlines()[1:]:
        cols = row.split("\t")
        if len(cols) < 12:
            continue
        word = cols[11].strip()
        if not word:
            continue
        key = (int(cols[2]), int(cols[3]), int(cols[4]))
        grouped.setdefault(key, []).append(
            {
                "x": int(cols[6]),
                "y": int(cols[7]),
                "w": int(cols[8]),
                "h": int(cols[9]),
                "text": word,
            }
        )

    lines = []
    for words in grouped.values():
        words.sort(key=lambda item: item["x"])
        x0 = min(w["x"] for w in words)
        y0 = min(w["y"] for w in words)
        x1 = max(w["x"] + w["w"] for w in words)
        y1 = max(w["y"] + w["h"] for w in words)
        lines.append(
            {
                "x0": x0,
                "y0": y0,
                "x1": x1,
                "y1": y1,
                "text": " ".join(w["text"] for w in words),
            }
        )
    lines.sort(key=lambda item: item["y0"])
    return lines


def _parse_date_from_text(raw: str) -> Optional[str]:
    """Extrahiert ein ISO-Datum aus englischem oder deutschem Text."""
    cleaned = re.sub(r"(?<=\d)O(?=\D|\b)", "0", raw)
    cleaned = re.sub(r"(?<=\b)l(?=\d)", "1", cleaned)
    cleaned = re.sub(r"(\d)([A-Za-zÄÖÜäöüß])", r"\1 \2", cleaned)
    cleaned = re.sub(r"([A-Za-zÄÖÜäöüß])(\d)", r"\1 \2", cleaned)

    # Muster 1: "10 November 2026" oder "10. November 2026"
    m = re.search(r"(\d{1,2})\.?\s+([A-Za-zÄÖÜäöüß]+)\s+(20\d{2})", cleaned)
    if m:
        day = int(m.group(1))
        month_name = m.group(2).lower()
        year = int(m.group(3))
        month = MONTH_MAP.get(month_name)
        if month:
            try:
                return dt.date(year, month, day).isoformat()
            except ValueError:
                pass

    # Muster 2: "10.11.2026"
    m2 = re.search(r"(\d{1,2})\.(\d{1,2})\.(20\d{2})", cleaned)
    if m2:
        try:
            return dt.date(int(m2.group(3)), int(m2.group(2)), int(m2.group(1))).isoformat()
        except ValueError:
            pass

    return None


def _read_caelestia_bar_title(im: Image.Image) -> str:
    """Liest den gedrehten Fenstertitel aus der linken Caelestia-Leiste (immer sichtbar, auch gescrollt)."""
    w, h = im.size
    bar = im.crop((0, int(h * 0.22), int(w * 0.034), int(h * 0.85)))
    bar_rot = bar.rotate(90, expand=True)
    bar_rot = bar_rot.resize((bar_rot.width * 2, bar_rot.height * 2), Image.LANCZOS)
    return _run_tesseract(bar_rot, lang="eng+deu", psm=6).strip()


def _extract_date(im: Image.Image) -> Optional[str]:
    """Liest das Datum bevorzugt aus der Caelestia-Titelzeile, sonst aus der Clockodo-Kopfzeile."""
    bar_title = _read_caelestia_bar_title(im)
    date_iso = _parse_date_from_text(bar_title)
    if date_iso:
        return date_iso

    w, h = im.size
    crop = im.crop((int(w * 0.22), int(h * 0.06), int(w * 0.65), int(h * 0.16)))
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    raw = _run_tesseract(crop, lang="eng+deu", psm=6)
    return _parse_date_from_text(raw)


def inspect_clockodo_header(image_path: str | Path) -> tuple[bool, Optional[str]]:
    """
    Prueft schnell und zuverlaessig (auch bei heruntergescrollter Seite), ob ein Screenshot
    Clockodo Timetable zeigt, und liefert gleichzeitig das ISO-Datum zurueck.
    """
    try:
        im = Image.open(image_path).convert("RGB")
    except Exception:
        return False, None
    w, h = im.size
    if w < 800 or h < 500:
        return False, None

    # 1. Schnellste und robusteste Pruefung: Caelestia-Fenstertitel links
    bar_title = _read_caelestia_bar_title(im)
    bar_low = bar_title.lower()
    if "clockodo" in bar_low and ("timetable" in bar_low or "zeiterfassung" in bar_low):
        date_iso = _parse_date_from_text(bar_title)
        if not date_iso:
            crop = im.crop((int(w * 0.22), int(h * 0.06), int(w * 0.65), int(h * 0.16)))
            crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
            date_iso = _parse_date_from_text(_run_tesseract(crop, lang="eng+deu", psm=6))
        return True, date_iso

    # Wenn die Caelestia-Leiste klar einen anderen Fenstertitel zeigt, sofort abbrechen
    if len(bar_low) >= 10 and "zen" not in bar_low and "clockodo" not in bar_low:
        return False, None

    # 2. Fallback (falls ohne Caelestia-Leiste aufgenommen): Clockodo-Sidebar + Timetable-Kopfzeile
    side = im.crop((0, 0, int(w * 0.26), int(h * 0.30)))
    side_low = _run_tesseract(side, lang="eng", psm=6).lower()
    if "clocko" in side_low or "my.clockodo.com" in side_low:
        top = im.crop((int(w * 0.18), 0, int(w * 0.65), int(h * 0.12)))
        top_low = _run_tesseract(top, lang="eng+deu", psm=6).lower()
        if "timetable" in top_low or "zeiterfassung" in top_low:
            return True, _extract_date(im)

    return False, None


def is_clockodo_screenshot(image_path: str | Path) -> bool:
    ok, _ = inspect_clockodo_header(image_path)
    return ok


def _find_time_entries_bar_x(im: Image.Image) -> int:
    """
    Findet dynamisch die X-Position der farbigen linken Balken der Clockodo-'Time entries'-Karten.
    Funktioniert unabhaengig von Browser-Sidebar oder Fenstergroesse.
    """
    w, h = im.size
    px = im.load()

    # 1. Suche nach der Ueberschrift "Time entries" oder "Zeiteintraege"
    header_crop = im.crop((int(w * 0.30), int(h * 0.14), int(w * 0.80), int(h * 0.26)))
    tsv = _run_tesseract(header_crop, lang="eng+deu", psm=6, tsv=True)
    lines = _parse_tsv_lines(tsv)
    anchor_x: Optional[int] = None
    for line in lines:
        low = line["text"].lower()
        if "time entries" in low or "zeiteintr" in low:
            anchor_x = int(w * 0.30) + line["x0"]
            break

    if anchor_x is not None:
        scan_min = max(0, anchor_x - 25)
        scan_max = min(w - 1, anchor_x + 45)
    else:
        # Fallback fuer Standard-Vollbildansicht (rechts vom Kalender-Trenner)
        scan_min = int(w * 0.472)
        scan_max = int(w * 0.52)

    best_x = scan_min
    best_count = -1
    y0, y1 = int(h * 0.09), int(h * 0.90)
    for x in range(scan_min, scan_max):
        cnt = 0
        for y in range(y0, y1):
            r, g, b = px[x, y]
            if max(r, g, b) - min(r, g, b) > 55:
                cnt += 1
        if cnt > best_count:
            best_count = cnt
            best_x = x

    return best_x


def _detect_cards(im: Image.Image, bar_x: int) -> list[tuple[int, int]]:
    """Erkennt alle Zeiteintrag-Karten ueber ihren farbigen linken Randbalken."""
    _, h = im.size
    px = im.load()
    y_start, y_end = int(h * 0.09), int(h * 0.92)

    bar_ys = [
        y
        for y in range(y_start, y_end)
        if max(px[bar_x, y]) - min(px[bar_x, y]) > 55
    ]

    cards: list[tuple[int, int]] = []
    if not bar_ys:
        return cards

    seg_start = prev = bar_ys[0]
    for y in bar_ys[1:]:
        if y > prev + 6:
            if prev - seg_start >= 28:
                cards.append((seg_start, prev))
            seg_start = y
        prev = y
    if prev - seg_start >= 28:
        cards.append((seg_start, prev))
    return cards


def _parse_duration(text: str) -> tuple[int, str, str]:
    """Parst Dauer ('0:50 h') und Zeitraum ('08:00 - 08:50') aus der rechten Spalte."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    minutes = 0
    dur_str = ""
    time_range = ""

    for ln in lines:
        cleaned = ln.replace("O", "0").replace("o", "0")
        m_dur = re.search(r"(\d{1,2})\s*[:.]\s*(\d{2})\s*h\b", cleaned, re.IGNORECASE)
        if m_dur and not dur_str:
            hrs, mins = int(m_dur.group(1)), int(m_dur.group(2))
            minutes = hrs * 60 + mins
            dur_str = f"{hrs}:{mins:02d} h"
            continue
        m_rng = re.search(r"(\d{2}[:.]\d{2})\s*[-–—]\s*(\d{2}[:.]\d{2})", cleaned)
        if m_rng and not time_range:
            time_range = f"{m_rng.group(1).replace('.', ':')} - {m_rng.group(2).replace('.', ':')}"

    return minutes, dur_str, time_range


def _line_ink_brightness(img: Image.Image, box: dict) -> float:
    """
    Misst die mittlere Helligkeit der dunklen Textpixel in einer Zeile.
    Clockodo: Kunde/Leistung ist dunkel (~30-65), Ticketbeschreibung ist grau (~90-145).
    """
    x0 = max(0, box["x0"])
    y0 = max(0, box["y0"])
    x1 = min(img.width, box["x1"])
    y1 = min(img.height, box["y1"])
    if x1 <= x0 or y1 <= y0:
        return 255.0

    crop = img.crop((x0, y0, x1, y1)).convert("L")
    pixels = sorted(p for p in crop.getdata() if p < 210)
    if not pixels:
        return 255.0
    # Unterstes Viertel = eigentliche Schriftfarbe (ohne Anti-Aliasing-Rand)
    sample = pixels[: max(1, len(pixels) // 4)]
    return sum(sample) / len(sample)


def _clean_orphaned_prepositions(text: str) -> str:
    """Bereinigt verwaiste Praepositionen, die nach dem Entfernen eines Namens uebrig bleiben."""
    t = re.sub(
        r"\b(?:bei|beim|fuer|für|von|vom|an|am|in|im|mit|zu|zum|zur)\s+(?:der\s+|dem\s+|den\s+)?(?=(?:bearbeitet|behoben|durchgeführt|durchgefuehrt|eingerichtet|geprüft|geprueft|gelöst|geloest|untersucht|erstellt|konfiguriert|dokumentiert|aktualisiert|installiert|getestet)\b|[,.!?;:]|$)",
        "",
        text,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\(\s*\)", "", t)
    t = re.sub(r"\s{2,}", " ", t).strip(" -–—|,;:")
    return t


def _sanitize_task_text(text: str) -> str:
    """
    Entfernt Ticketnummern, Hostnamen/Asset-Tags, E-Mails, Telefonnummern, UNC-Pfade,
    interne Tags und Anreden mit Personennamen deterministisch vor jeder weiteren Verarbeitung.
    """
    # Ticketnummern (#12345, #1234) entfernen
    t = re.sub(r"#\d{3,}\s*", "", text)
    # E-Mail-Adressen entfernen
    t = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "", t)
    # UNC-Netzwerkpfade (\\srv-muster\freigabe) neutralisieren
    t = re.sub(r"\\\\[A-Za-z0-9._-]+(?:\\[^\s,;]+)*", "Netzwerkfreigabe", t)
    # Telefonnummern (+49 ..., 0123/..., 0170-...) entfernen
    t = re.sub(r"(?<!\w)(?:\+49|0049|0)\s*[\d\s./()-]{7,}\d(?!\w)", "", t)
    # Private/interne IPv4-Adressen neutralisieren
    t = re.sub(r"\b(?:10|172\.(?:1[6-9]|2\d|3[01])|192\.168)\.\d{1,3}\.\d{1,3}\b", "Netzwerkgeraet", t)
    # Eingeklammerte Geraete-/Asset-Codes komplett entfernen, z. B. "(pc990001)", "(prod02)"
    t = re.sub(
        r"\(\s*(?:[a-z]{2,5}[-_]?\d{2,}|(?:prod|test|dev|srv|dc|hv|esx|app|sql|fs|fw|sw|ap|nas|wks|pc|nb|lt|ws|mc)[-_]?\d{1,4})\s*\)",
        "",
        t,
        flags=re.IGNORECASE,
    )
    # Typische Server-/Hostnamen neutralisieren
    t = re.sub(r"\bnas[-_]?[0o]{1,3}\d+\b", "NAS-System", t, flags=re.IGNORECASE)
    t = re.sub(
        r"\b(?:prod|test|dev|srv|dc|hv|esx|app|sql|fs|fw|sw|ap)[-_]?\d{1,4}\b",
        "",
        t,
        flags=re.IGNORECASE,
    )
    t = re.sub(r"\b(?:wks|pc|nb|lt|ws|mc)[-_]?\d{3,}\b", "Workstation", t, flags=re.IGNORECASE)
    # Allgemeine Asset-Codes mit >= 5 Ziffern (z. B. ab2601001)
    t = re.sub(r"\b[a-z]{2,4}[-_]?\d{5,}\b", "Workstation", t, flags=re.IGNORECASE)
    # Interne Gruppen-/Kategorie-Tags in eckigen Klammern entfernen
    t = re.sub(r"\[\s*[^\]]{1,30}\s*\]", "", t)
    # Personennamen nach Anrede inkl. Titel & Doppel-/Vor+Nachnamen neutralisieren
    t = re.sub(
        r"\b(?:Frau|Fr\.)\s+(?:(?:Dr\.|Prof\.)\s+)?[A-ZÄÖÜ][a-zäöüß-]+(?:\s+[A-ZÄÖÜ][a-zäöüß-]+)?\b",
        "Anwenderin",
        t,
    )
    t = re.sub(
        r"\b(?:Herrn?|Hr\.)\s+(?:(?:Dr\.|Prof\.)\s+)?[A-ZÄÖÜ][a-zäöüß-]+(?:\s+[A-ZÄÖÜ][a-zäöüß-]+)?\b",
        "Anwender",
        t,
    )
    return _clean_orphaned_prepositions(t)


def _extract_bottom_total_minutes(im: Image.Image) -> Optional[int]:
    """Liest die Tagesgesamtzeit aus der unteren Clockodo-Leiste (z. B. '8:00 h')."""
    w, h = im.size
    crop = im.crop((int(w * 0.84), int(h * 0.90), int(w * 0.985), int(h * 0.99)))
    crop = crop.resize((crop.width * 2, crop.height * 2), Image.LANCZOS)
    raw = _run_tesseract(crop, lang="eng", psm=6)
    mins, dur_str, _ = _parse_duration(raw)
    return mins if dur_str else None


def extract_day_from_screenshot(image_path: str | Path, sanitize: bool = True) -> DayReport:
    path = Path(image_path)
    im = Image.open(path).convert("RGB")
    w, h = im.size

    date_iso = _extract_date(im)
    bar_x = _find_time_entries_bar_x(im)
    cards = _detect_cards(im, bar_x)

    panel_width = max(1, int(w * 0.975) - bar_x)
    icon_offset = int(panel_width * 0.042)
    right_col_x = bar_x + int(panel_width * 0.80)
    left_col_end_x = bar_x + int(panel_width * 0.78)

    entries: list[TimeEntry] = []
    skipped_internal = 0
    all_card_minutes = 0

    for y0, y1 in cards:
        # 1. Rechte Spalte: Dauer + Zeitraum
        r_crop = im.crop((right_col_x, y0, int(w * 0.98), y1))
        r_crop = r_crop.resize((r_crop.width * 2, r_crop.height * 2), Image.LANCZOS)
        r_raw = _run_tesseract(r_crop, lang="eng", psm=6)
        minutes, dur_str, time_range = _parse_duration(r_raw)
        all_card_minutes += minutes

        # 2. Linke Spalte: NUR Beschreibung (Kunde/Abteilung hart verwerfen)
        l_crop = im.crop((bar_x + icon_offset, y0, left_col_end_x, y1))
        l_big = l_crop.resize((l_crop.width * 2, l_crop.height * 2), Image.LANCZOS)
        tsv = _run_tesseract(l_big, lang="deu+eng", psm=6, tsv=True)
        lines = _parse_tsv_lines(tsv)
        if not lines:
            continue

        full_text_low = " ".join(ln["text"] for ln in lines).lower()

        # Regel 1: Interne Arbeitszeit nicht erwaehnen (Stunden zaehlen aber weiter zur Tageszeit)
        if "interne arbeitszeit" in full_text_low or "nicht am kunden" in full_text_low:
            skipped_internal += 1
            continue

        # Regel 2: Beschreibung suchen (bevorzugt ab Ticketnummer #12345)
        desc_lines: list[str] = []
        ticket_idx = next(
            (i for i, ln in enumerate(lines) if re.search(r"#\d{3,}", ln["text"])),
            None,
        )
        if ticket_idx is not None:
            first_line = re.sub(r"^.*?#\d{3,}\s*", "", lines[ticket_idx]["text"])
            desc_lines = [first_line] + [ln["text"] for ln in lines[ticket_idx + 1 :]]
        else:
            # Fallback: Beschreibungszeilen sind in Clockodo grauer als die fette Kunde/Abteilung-Zeile
            # und liegen unterhalb der ersten Zeile.
            if len(lines) >= 2:
                first_bright = _line_ink_brightness(l_big, lines[0])
                for ln in lines[1:]:
                    # Kopfzeile hat "/" oder "(Techniker in Ausbildung)" -> ueberspringen
                    if "/" in ln["text"] or "techniker in ausbildung" in ln["text"].lower():
                        continue
                    b = _line_ink_brightness(l_big, ln)
                    if b >= first_bright + 12 or b >= 80:
                        desc_lines.append(ln["text"])

        raw_task = " ".join(part for part in desc_lines if part).strip()
        if not raw_task:
            # Kein Beschreibungstext (z. B. nur Kunde/Abteilung ohne Tickettext) -> aus Datenschutzgruenden ueberspringen
            continue

        task = _sanitize_task_text(raw_task) if sanitize else re.sub(r"#\d{3,}\s*", "", raw_task).strip()
        if not task:
            continue

        entries.append(
            TimeEntry(
                task=task,
                minutes=minutes,
                duration_str=dur_str or f"{minutes // 60}:{minutes % 60:02d} h",
                time_range=time_range,
            )
        )

    ticket_minutes = sum(e.minutes for e in entries)
    bottom_total = _extract_bottom_total_minutes(im)
    day_total_minutes = bottom_total if bottom_total is not None else all_card_minutes

    return DayReport(
        source_file=str(path),
        date=date_iso,
        entries=entries,
        ticket_minutes=ticket_minutes,
        day_total_minutes=day_total_minutes,
        skipped_internal=skipped_internal,
    )


def main() -> None:
    if len(sys.argv) < 2:
        print("Nutzung: clockodo_ocr.py <screenshot1.png> [screenshot2.png ...]")
        sys.exit(1)

    results = [asdict(extract_day_from_screenshot(p)) for p in sys.argv[1:]]
    print(json.dumps(results, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
