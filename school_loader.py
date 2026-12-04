#!/usr/bin/env python3
"""
Liest automatisch die Berufsschul-Unterlagen einer bestimmten Kalenderwoche
aus ~/GoogleDrive/Ausbildung/ aus (.docx, .pptx, .pdf, .txt, .md).
Enthaelt RLP-Schulferien- und Feiertags-Erkennung sowie Datenschutz-Bereinigung.
"""

from __future__ import annotations

import datetime as dt
import io
import os
import re
import shutil
import subprocess
import sys
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pymupdf


def detect_gdrive_root() -> Path:
    """Erkennt das lokale Google-Drive-Wurzelverzeichnis (Linux/macOS & Windows Google Drive for Desktop)."""
    env_override = os.environ.get("BERICHTSHEFT_GDRIVE_DIR", "").strip()
    if env_override:
        return Path(env_override).expanduser()

    home = Path.home()
    if sys.platform == "win32":
        # Google Drive for Desktop (typischerweise G:\Meine Ablage oder G:\My Drive)
        drive_order = ["G"] + [c for c in "DEFHIJKLMNOPQRSTUVWXYZ" if c != "G"]
        for letter in drive_order:
            for sub in ("Meine Ablage", "My Drive"):
                cand = Path(f"{letter}:\\{sub}")
                if (cand / "Ausbildung").is_dir():
                    return cand
        for letter in drive_order:
            for sub in ("Meine Ablage", "My Drive"):
                cand = Path(f"{letter}:\\{sub}")
                if cand.is_dir():
                    return cand
        for local_cand in (home / "GoogleDrive", home / "Google Drive"):
            if local_cand.is_dir():
                return local_cand
        return home / "GoogleDrive"

    for cand in (home / "GoogleDrive", home / "Google Drive"):
        if cand.is_dir():
            return cand
    return home / "GoogleDrive"


def detect_default_school_dir() -> Path:
    """Erkennt den Standard-Berufsschulordner plattformuebergreifend."""
    env_override = os.environ.get("BERICHTSHEFT_SCHOOL_DIR", "").strip()
    if env_override:
        return Path(env_override).expanduser()

    gdrive_ausbildung = detect_gdrive_root() / "Ausbildung"
    if gdrive_ausbildung.is_dir():
        return gdrive_ausbildung

    if sys.platform == "win32":
        home = Path.home()
        for alt in (
            home / "OneDrive" / "Ausbildung",
            home / "Documents" / "Ausbildung",
            home / "Dokumente" / "Ausbildung",
        ):
            if alt.is_dir():
                return alt
    return gdrive_ausbildung


GDRIVE_MOUNT_ROOT = detect_gdrive_root()
DEFAULT_SCHOOL_DIR = detect_default_school_dir()
EXCLUDED_DIRS = {"arbeit", "berichtsheft"}
SUPPORTED_EXTS = {".docx", ".pptx", ".pdf", ".txt", ".md"}

MAX_RAW_FILE_BYTES = 25 * 1024 * 1024  # 25 MB
MAX_XML_UNPACK_BYTES = 8 * 1024 * 1024  # 8 MB

# Offizielle Schulferien Rheinland-Pfalz (KMK, inkl. Start- und Endtag)
RLP_SCHOOL_HOLIDAYS: list[tuple[dt.date, dt.date, str]] = [
    (dt.date(2026, 3, 30), dt.date(2026, 4, 10), "Osterferien RLP 2026"),
    (dt.date(2026, 6, 29), dt.date(2026, 8, 7), "Sommerferien RLP 2026"),
    (dt.date(2026, 10, 5), dt.date(2026, 10, 16), "Herbstferien RLP 2026"),
    (dt.date(2026, 12, 23), dt.date(2027, 1, 8), "Weihnachtsferien RLP 2026/2027"),
    (dt.date(2027, 3, 22), dt.date(2027, 4, 2), "Osterferien RLP 2027"),
    (dt.date(2027, 6, 28), dt.date(2027, 8, 6), "Sommerferien RLP 2027"),
    (dt.date(2027, 10, 4), dt.date(2027, 10, 15), "Herbstferien RLP 2027"),
    (dt.date(2027, 12, 23), dt.date(2028, 1, 7), "Weihnachtsferien RLP 2027/2028"),
]

# Gesetzliche Feiertage in RLP (2026-2027), relevant fuer Montag-Berufsschule und Wochenhinweise
RLP_PUBLIC_HOLIDAYS: dict[dt.date, str] = {
    dt.date(2026, 1, 1): "Neujahr",
    dt.date(2026, 4, 3): "Karfreitag",
    dt.date(2026, 4, 6): "Ostermontag",
    dt.date(2026, 5, 1): "Tag der Arbeit",
    dt.date(2026, 5, 14): "Christi Himmelfahrt",
    dt.date(2026, 5, 25): "Pfingstmontag",
    dt.date(2026, 6, 4): "Fronleichnam",
    dt.date(2026, 10, 3): "Tag der Deutschen Einheit",
    dt.date(2026, 11, 1): "Allerheiligen",
    dt.date(2026, 12, 25): "1. Weihnachtstag",
    dt.date(2026, 12, 26): "2. Weihnachtstag",
    dt.date(2027, 1, 1): "Neujahr",
    dt.date(2027, 3, 26): "Karfreitag",
    dt.date(2027, 3, 29): "Ostermontag",
    dt.date(2027, 5, 1): "Tag der Arbeit",
    dt.date(2027, 5, 6): "Christi Himmelfahrt",
    dt.date(2027, 5, 17): "Pfingstmontag",
    dt.date(2027, 5, 27): "Fronleichnam",
    dt.date(2027, 10, 3): "Tag der Deutschen Einheit",
    dt.date(2027, 11, 1): "Allerheiligen",
    dt.date(2027, 12, 25): "1. Weihnachtstag",
    dt.date(2027, 12, 26): "2. Weihnachtstag",
}

NON_DATE_PREFIX_RE = re.compile(
    r"(?:aufgabe|kapitel|lernfeld|lf|uebung|übung|nr\.?|teil|version|blatt|modul|v)\s*$",
    re.IGNORECASE,
)


@dataclass
class SchoolFile:
    subject: str
    filename: str
    matched_date: str
    excerpt: str
    file_path: str = ""


def check_rlp_school_holiday(week_monday: dt.date) -> Optional[str]:
    """Prueft, ob der Berufsschultag (Montag) in den RLP-Schulferien oder auf einem Feiertag liegt."""
    if week_monday in RLP_PUBLIC_HOLIDAYS:
        return f"Feiertag ({RLP_PUBLIC_HOLIDAYS[week_monday]})"
    for start, end, label in RLP_SCHOOL_HOLIDAYS:
        if start <= week_monday <= end:
            return label
    return None


def find_week_public_holidays(week_monday: dt.date) -> list[tuple[dt.date, str]]:
    """Gibt gesetzliche RLP-Feiertage in der Arbeitswoche (Mo..Fr) zurueck."""
    found = []
    for offset in range(5):
        day = week_monday + dt.timedelta(days=offset)
        if day in RLP_PUBLIC_HOLIDAYS:
            found.append((day, RLP_PUBLIC_HOLIDAYS[day]))
    return found


def diagnose_missing_school(
    week_monday: dt.date,
    day_minutes_by_iso: dict[str, int],
) -> tuple[str, bool]:
    """
    Prueft, warum keine Berufsschul-Dateien fuer diese Woche gefunden wurden.
    Gibt (erklaerung, ist_warnung) zurueck:
    - ist_warnung=False -> nachvollziehbar schulfrei (Ferien, Feiertag oder volle Betriebswoche)
    - ist_warnung=True  -> Montag war nicht im Betrieb und keine Ferien -> wahrscheinlich Dateien vergessen/falsch datiert
    """
    holiday = check_rlp_school_holiday(week_monday)
    if holiday:
        return f"Schulfrei erkannt: {holiday} (Berufsschul-Block bleibt leer).", False

    year_hint = ""
    if week_monday.year >= 2028:
        year_hint = " Hinweis: RLP-Ferientabelle ist aktuell nur bis Anfang 2028 hinterlegt."

    monday_iso = week_monday.isoformat()
    monday_mins = day_minutes_by_iso.get(monday_iso, 0)
    total_mins = sum(day_minutes_by_iso.values())
    worked_days = sum(1 for m in day_minutes_by_iso.values() if m >= 60)

    if monday_mins >= 240:
        return (
            f"Betriebswoche/schulfrei erkannt: Am Montag {week_monday.strftime('%d.%m.%y')} "
            f"im Betrieb gearbeitet (gesamt {total_mins / 60:.1f} h an {worked_days} Tagen) -> "
            "kein Berufsschulunterricht in dieser Woche."
        ), False

    if worked_days >= 5 or total_mins >= 38 * 60:
        return (
            f"Betriebswoche/schulfrei erkannt: {total_mins / 60:.1f} h an {worked_days} Tagen "
            "im Betrieb gearbeitet -> kein Berufsschulunterricht in dieser Woche."
        ), False

    return (
        f"ACHTUNG: Am Montag ({week_monday.strftime('%d.%m.%y')}) wurde nicht im Betrieb gearbeitet "
        f"(gesamt nur {total_mins / 60:.1f} h) und es sind keine RLP-Ferien, aber in Google Drive "
        f"wurden keine Berufsschul-Dateien fuer diese KW gefunden (evtl. bewegliche Ferientage, "
        f"anderes Datum im Dateinamen oder noch nicht hochgeladen).{year_hint}"
    ), True


def _clean_subject_name(folder_name: str) -> str:
    """Entfernt Lehrernamen / Platzhalter aus den Ordnernamen."""
    norm = re.sub(r"[_]+", " ", folder_name).strip()
    low = norm.lower()
    if low.startswith("bwl"):
        return "BWL"
    if low.startswith("programmieren"):
        return "Programmieren"
    if low.startswith("netzwerktechnik"):
        return "Netzwerktechnik"
    if low.startswith("xyz"):
        return "IT-Fachunterricht"
    parts = norm.split()
    return parts[0] if parts else "Berufsschule"


def _extract_date_from_filename(
    name: str,
    default_year: int,
    fallback_mtime_date: Optional[dt.date] = None,
    week_monday: Optional[dt.date] = None,
) -> Optional[dt.date]:
    """
    Erkennt Datumsangaben im Dateinamen (YYYY-MM-DD, DD.MM.YYYY, DD-MM-YYYY, DD.MM.YY, DD.MM).
    Nutzt re.finditer und schuetzt gegen Fehlmatches wie 'Aufgabe 2.10', '10.5.3 Routing' oder IP-Adressen.
    """
    # 1. YYYY-MM-DD oder YYYY.MM.DD
    for m in re.finditer(r"(?<!\d)(20\d{2})[-._](\d{1,2})[-._](\d{1,2})(?!\d)", name):
        try:
            return dt.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            continue

    # 2. DD.MM.YYYY oder DD-MM-YYYY
    for m in re.finditer(r"(?<![\d.])(\d{1,2})[-.](\d{1,2})[-.](20\d{2})(?!\d)", name):
        try:
            return dt.date(int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue

    # 3. DD.MM.YY oder DD-MM-YY (z. B. 26.10.26)
    for m in re.finditer(r"(?<![\d.])(\d{1,2})[-.](\d{1,2})[-.](\d{2})(?![\d.])", name):
        try:
            return dt.date(2000 + int(m.group(3)), int(m.group(2)), int(m.group(1)))
        except ValueError:
            continue

    # 4. DD.MM ohne Jahr (z. B. "Aufgaben Onlineunterricht 28.09")
    # Streng abgesichert gegen Kapitelnummern ("Aufgabe 2.10") und IPs ("10.5.3", "192.168.10.1")
    for m in re.finditer(r"(?<![\d.])(\d{1,2})\.(\d{1,2})(?![\d.])", name):
        prefix = name[: m.start()]
        if NON_DATE_PREFIX_RE.search(prefix):
            continue
        day_val, month_val = int(m.group(1)), int(m.group(2))
        # Plausibilisierung des Jahres gegen mtime & Jahreswechsel-KW
        candidate_years = [default_year]
        if week_monday is not None:
            friday_year = (week_monday + dt.timedelta(days=4)).year
            if friday_year != default_year:
                candidate_years.append(friday_year)
        if fallback_mtime_date is not None and fallback_mtime_date.year not in candidate_years:
            # Wenn die Datei aus einem anderen Jahr stammt (> 90 Tage von default_year entfernt),
            # hat mtime-Jahr Vorrang vor einer falschen Vorjahres-Zuordnung.
            try:
                in_default = dt.date(default_year, month_val, day_val)
                if abs((fallback_mtime_date - in_default).days) > 90:
                    candidate_years.insert(0, fallback_mtime_date.year)
            except ValueError:
                pass
        for yr in candidate_years:
            try:
                return dt.date(yr, month_val, day_val)
            except ValueError:
                continue

    return None


def _sanitize_school_excerpt(text: str) -> str:
    """Entfernt offensichtliche Lehrernamen/E-Mails aus Schulnotizen vor Weiterverarbeitung."""
    t = re.sub(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b", "", text)
    t = re.sub(
        r"\b(?:Frau|Fr\.|Herrn?|Hr\.)\s+(?:(?:Dr\.|Prof\.)\s+)?[A-ZÄÖÜ][a-zäöüß-]+\b",
        "Lehrkraft",
        t,
    )
    return re.sub(r"\n{3,}", "\n\n", t).strip()


def _load_bytes(path: Path) -> bytes:
    """
    Liest Datei-Bytes lokal (mit Groessenlimit). Falls rclone mount fuer ein natives Google Doc
    0 Bytes liefert, wird es direkt ueber 'rclone cat gdrive:<rel_path>' exportiert.
    """
    try:
        st = path.stat()
        if st.st_size > MAX_RAW_FILE_BYTES:
            return b""
        if st.st_size > 0:
            data = path.read_bytes()
            if data:
                return data
    except OSError:
        pass

    if not shutil.which("rclone"):
        return b""

    try:
        rel = path.resolve().relative_to(GDRIVE_MOUNT_ROOT.resolve())
        res = subprocess.run(
            ["rclone", "cat", f"gdrive:{rel.as_posix()}"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=20,
            check=False,
        )
        if res.returncode == 0 and res.stdout and len(res.stdout) <= MAX_RAW_FILE_BYTES:
            return res.stdout
    except Exception:
        pass
    return b""


def _read_zip_xml_safely(zf: zipfile.ZipFile, member_name: str) -> Optional[ET.Element]:
    info = zf.getinfo(member_name)
    if info.file_size > MAX_XML_UNPACK_BYTES:
        return None
    return ET.fromstring(zf.read(member_name))


def _is_docx_priority_paragraph(p: ET.Element) -> bool:
    """Erkennt Ueberschriften, Aufzaehlungen und fett markierte Absaetze in DOCX-XML."""
    for elem in p.iter():
        tag = elem.tag
        if tag.endswith("}pStyle"):
            for val in elem.attrib.values():
                low = str(val).lower()
                if any(k in low for k in ("heading", "berschrift", "title", "titel", "list")):
                    return True
        elif tag.endswith("}numPr"):
            return True
        elif tag.endswith("}b"):
            # <w:b w:val="0"/> oder "false" ausschliessen
            vals = [str(v).lower() for v in elem.attrib.values()]
            if not vals or any(v not in {"0", "false"} for v in vals):
                return True
    return False


def _read_docx_text(path: Path, max_chars: int = 4000) -> str:
    data = _load_bytes(path)
    if not data:
        return ""
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            if "word/document.xml" not in zf.namelist():
                return ""
            root = _read_zip_xml_safely(zf, "word/document.xml")
            if root is None:
                return ""
        priority_lines: list[str] = []
        body_lines: list[str] = []
        for p in root.iter():
            if p.tag.endswith("}p"):
                texts = [t.text for t in p.iter() if t.tag.endswith("}t") and t.text]
                line = "".join(texts).strip()
                if not line:
                    continue
                if _is_docx_priority_paragraph(p):
                    priority_lines.append(line)
                else:
                    body_lines.append(line)

        # Struktur (Ueberschriften/Fett/Listen) zuerst, danach Fliesstext bis zum Limit
        combined: list[str] = []
        if priority_lines:
            combined.append("[Kernpunkte / Ueberschriften]")
            combined.extend(priority_lines)
        if body_lines:
            if priority_lines:
                combined.append("[Weitere Notizen]")
            combined.extend(body_lines)
        return _sanitize_school_excerpt("\n".join(combined))[:max_chars]
    except Exception:
        return ""


def _pptx_slide_number(name: str) -> int:
    m = re.search(r"slide(\d+)\.xml$", name)
    return int(m.group(1)) if m else 0


def _read_pptx_text(path: Path, max_chars: int = 4000) -> str:
    data = _load_bytes(path)
    if not data:
        return ""
    try:
        chunks: list[str] = []
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            slide_names = sorted(
                (n for n in zf.namelist() if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                key=_pptx_slide_number,
            )
            for sname in slide_names[:25]:
                root = _read_zip_xml_safely(zf, sname)
                if root is None:
                    continue
                texts = [t.text.strip() for t in root.iter() if t.tag.endswith("}t") and t.text and t.text.strip()]
                if texts:
                    chunks.append(" ".join(texts))
        return _sanitize_school_excerpt("\n".join(chunks))[:max_chars]
    except Exception:
        return ""


def _read_pdf_text(path: Path, max_chars: int = 4000) -> str:
    data = _load_bytes(path)
    if not data:
        return ""
    try:
        with pymupdf.open(stream=data, filetype="pdf") as doc:
            parts = []
            for page in doc[:12]:
                txt = page.get_text("text").strip()
                if txt:
                    parts.append(txt)
        return _sanitize_school_excerpt("\n".join(parts))[:max_chars]
    except Exception:
        return ""


def _read_file_excerpt(path: Path, max_chars: int = 4000) -> str:
    ext = path.suffix.lower()
    if ext == ".docx":
        return _read_docx_text(path, max_chars=max_chars)
    if ext == ".pptx":
        return _read_pptx_text(path, max_chars=max_chars)
    if ext == ".pdf":
        return _read_pdf_text(path, max_chars=max_chars)
    if ext in {".txt", ".md"}:
        data = _load_bytes(path)
        return _sanitize_school_excerpt(data.decode("utf-8", errors="replace"))[:max_chars] if data else ""
    return ""


def find_school_files_for_week(
    week_monday: dt.date,
    school_root: Path = DEFAULT_SCHOOL_DIR,
) -> list[SchoolFile]:
    """
    Sucht alle Berufsschul-Dateien aus school_root, deren Dateinamen-Datum
    (oder Fallback: Aenderungsdatum) in der Woche week_monday..week_friday liegt.
    """
    if not school_root.is_dir():
        return []

    week_friday = week_monday + dt.timedelta(days=4)
    results: list[SchoolFile] = []

    for sub in sorted(school_root.iterdir()):
        if not sub.is_dir():
            continue
        if sub.name.lower() in EXCLUDED_DIRS or sub.name.startswith("."):
            continue

        subject = _clean_subject_name(sub.name)
        for path in sorted(sub.rglob("*")):
            if not path.is_file():
                continue
            if path.name.startswith((".", "~lock")):
                continue
            if path.suffix.lower() not in SUPPORTED_EXTS:
                continue

            try:
                mtime_date = dt.date.fromtimestamp(path.stat().st_mtime)
            except OSError:
                mtime_date = None

            fname_date = _extract_date_from_filename(
                path.stem,
                default_year=week_monday.year,
                fallback_mtime_date=mtime_date,
                week_monday=week_monday,
            )
            file_date = fname_date if fname_date is not None else mtime_date
            if file_date is None:
                continue

            if week_monday <= file_date <= week_friday:
                excerpt = _read_file_excerpt(path)
                results.append(
                    SchoolFile(
                        subject=subject,
                        filename=path.name,
                        matched_date=file_date.isoformat(),
                        excerpt=excerpt,
                        file_path=str(path),
                    )
                )

    return results
