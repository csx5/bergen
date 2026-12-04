#!/usr/bin/env python3
"""
Fuellt eine ausfuellbare IHK-Berichtsheft-Vorlage (AcroForm) 100 % lokal per PyMuPDF aus.
Enthaelt atomares Speichern, Signatur-/Bestandspruefung, WinAnsi-Normalisierung
und rechnerische Ueberlaufpruefung fuer alle 3 Textboxen.
"""

from __future__ import annotations

import datetime as dt
import os
import secrets
import textwrap
from pathlib import Path
from typing import Optional

import pymupdf


DEFAULT_TEMPLATE = Path(__file__).parent / "templates" / "berichtsheft_vorlage.pdf"

# Geschaetzte visuelle Grenzen bei 10pt AcroForm-Schrift in der IHK-Berichtsheft-Vorlage
BOX_CHARS_PER_LINE = 78
BOX_MAX_VISUAL_LINES = {
    "Betriebliche Tätigkeiten": 12,
    "Unterweisungen, betrieblicher Unterricht, sonstige Schulungen": 10,
    "Themen des Berufsschulunterrichts": 10,
}

REQUIRED_WIDGETS = frozenset({"Betriebliche Tätigkeiten", "Stunden"})


def normalize_winansi(text: str) -> str:
    """Ersetzt typografische Sonderzeichen durch sichere Standard-PDF-Zeichen."""
    replacements = {
        "\u2013": "-",  # en-dash
        "\u2014": "-",  # em-dash
        "\u201e": '"',  # „
        "\u201c": '"',  # “
        "\u201d": '"',  # ”
        "\u2018": "'",  # ‘
        "\u2019": "'",  # ’
        "\u2026": "...",  # …
        "\u2192": "->",  # →
        "\u00a0": " ",  # NBSP
        "\u2022": "-",  # •
    }
    out = text
    for src, dst in replacements.items():
        out = out.replace(src, dst)
    return out


def normalize_short_date(val: str) -> str:
    """Normalisiert ein Datum auf DD.MM.YY (Format der Vorlage)."""
    s = val.strip()
    if not s:
        return ""
    for fmt in ("%d.%m.%y", "%d.%m.%Y", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt).strftime("%d.%m.%y")
        except ValueError:
            continue
    return s


def format_decimal_hours(hours: float) -> str:
    """Formatiert Stunden im Stil der Vorlage: z. B. 31.5 -> '31,5', 8.0 -> '8'."""
    rounded = round(hours * 4) / 4.0  # auf Viertelstunden runden
    if abs(rounded - round(rounded)) < 1e-6:
        return str(int(round(rounded)))
    return f"{rounded:.2f}".rstrip("0").rstrip(".").replace(".", ",")


def minutes_to_decimal_str(minutes: int) -> str:
    return format_decimal_hours(minutes / 60.0)


def week_info_from_dates(iso_dates: list[str]) -> tuple[str, str, Optional[int]]:
    """Berechnet (Montag DD.MM.YY, Freitag DD.MM.YY, ISO-KW) aus einer Liste von ISO-Daten."""
    parsed = sorted(dt.date.fromisoformat(d) for d in iso_dates if d)
    if not parsed:
        return "", "", None
    ref = parsed[0]
    monday = ref - dt.timedelta(days=ref.weekday())
    friday = monday + dt.timedelta(days=4)
    kw = ref.isocalendar().week
    return monday.strftime("%d.%m.%y"), friday.strftime("%d.%m.%y"), kw


def estimate_visual_lines(text: str, chars_per_line: int = BOX_CHARS_PER_LINE) -> int:
    """Schaetzt die Anzahl visueller Zeilen inklusive automatischem Zeilenumbruch im PDF-Feld."""
    if not text.strip():
        return 0
    total = 0
    for raw_line in text.splitlines():
        if not raw_line.strip():
            total += 1
        else:
            wrapped = textwrap.wrap(raw_line, width=chars_per_line, break_long_words=True)
            total += max(1, len(wrapped))
    return total


def check_box_overflows(field_values: dict[str, str]) -> list[str]:
    """Prueft alle 3 Textboxen auf moeglichen visuellen Zeilenueberlauf und liefert Warnungen."""
    warnings: list[str] = []
    for field_name, max_lines in BOX_MAX_VISUAL_LINES.items():
        val = field_values.get(field_name, "")
        vis_lines = estimate_visual_lines(val)
        if vis_lines > max_lines:
            warnings.append(
                f"Moeglicher Text-Ueberlauf im Feld '{field_name}': "
                f"ca. {vis_lines} visuelle Zeilen (Empfehlung: max. {max_lines})."
            )
    return warnings


def read_betrieb_bullets_from_pdf(path: str | Path) -> list[str]:
    """Liest die ausgefuellten 'Betriebliche Taetigkeiten'-Zeilen aus einem vorhandenen PDF."""
    p = Path(path)
    if not p.is_file():
        return []
    try:
        with pymupdf.open(str(p)) as doc:
            if len(doc) == 0:
                return []
            for w in doc[0].widgets():
                if w.field_name == "Betriebliche Tätigkeiten":
                    raw = str(w.field_value or "").strip()
                    if not raw:
                        return []
                    return [ln.strip() for ln in raw.splitlines() if ln.strip()]
    except Exception:
        return []
    return []


def inspect_existing_pdf(path: str | Path) -> dict:
    """
    Prueft, ob eine bestehende PDF-Datei bereits ausgefuellt oder unterschrieben ist
    (z. B. gesetztes Unterschriftsdatum oder Ink-/Signatur-Annotationen).
    """
    p = Path(path)
    info = {"exists": p.is_file(), "signed": False, "details": []}
    if not info["exists"]:
        return info

    try:
        with pymupdf.open(str(p)) as doc:
            if len(doc) == 0:
                return info
            page = doc[0]
            # 1. Unterschriftsdatums-Felder pruefen
            for w in page.widgets():
                if w.field_name in {
                    "Datum Unterschrift Auszubildender",
                    "Datum Unterschrift Ausbildender oder Ausbilderin",
                } and str(w.field_value or "").strip():
                    info["signed"] = True
                    info["details"].append(f"{w.field_name}={w.field_value!r}")
            # 2. Handschriftliche/Ink/Stamp-Annotationen pruefen
            for annot in page.annots() or []:
                atype = annot.type[1] if annot.type else ""
                if atype in {"Ink", "Stamp", "FreeText", "Sig"}:
                    info["signed"] = True
                    info["details"].append(f"Annotation:{atype}")
    except Exception:
        pass
    return info


def _format_hours_box(hours_str: str) -> str:
    """Vertikale Ausrichtung analog zu Beispiel-PDF ('\\r\\r31,5')."""
    clean = hours_str.strip()
    if not clean:
        return ""
    return f"\r\r{clean}"


def _format_bullets(lines: list[str]) -> str:
    formatted = []
    for raw in lines:
        line = normalize_winansi(" ".join(raw.split()).strip())
        if not line:
            continue
        if not line.startswith("- "):
            line = f"- {line}"
        formatted.append(line)
    return "\n".join(formatted)


def fill_berichtsheft_pdf(
    output_path: str | Path,
    betrieblich_bullets: list[str],
    betrieblich_hours: str,
    week_from: str = "",
    week_to: str = "",
    unterweisungen_text: str = "",
    unterweisungen_hours: str = "",
    berufsschule_text: str = "",
    berufsschule_hours: str = "",
    azubi_date: str = "",
    ausbildungsjahr: str = "",
    template_path: str | Path = DEFAULT_TEMPLATE,
) -> tuple[Path, list[str]]:
    """
    Fuellt die IHK-Vorlage aus und speichert das neue PDF atomar unter output_path.
    Gibt (zielpfad, overflow_warnungen) zurueck.
    """
    tpl = Path(template_path)
    if not tpl.is_file():
        raise FileNotFoundError(f"PDF-Vorlage nicht gefunden: {tpl}")

    out = Path(output_path)
    out.parent.mkdir(parents=True, exist_ok=True)

    betr_str = _format_bullets(betrieblich_bullets)
    unt_str = normalize_winansi(unterweisungen_text.strip())
    sch_str = normalize_winansi(berufsschule_text.strip())

    updates: dict[str, str] = {
        "Betriebliche Tätigkeiten": betr_str,
        "Stunden": _format_hours_box(betrieblich_hours),
        "Unterweisungen, betrieblicher Unterricht, sonstige Schulungen": unt_str,
        "Stunden_1": _format_hours_box(unterweisungen_hours),
        "Themen des Berufsschulunterrichts": sch_str,
        "Stunden_2": _format_hours_box(berufsschule_hours),
    }
    if week_from:
        updates["Ausbildungswoche vom"] = normalize_short_date(week_from)
    if week_to:
        updates["bis zum"] = normalize_short_date(week_to)
    if azubi_date:
        updates["Datum Unterschrift Auszubildender"] = normalize_winansi(azubi_date.strip())
    if ausbildungsjahr:
        updates["Ausbildungsjahr"] = normalize_winansi(ausbildungsjahr.strip())

    overflow_warnings = check_box_overflows(updates)

    tmp_path = out.parent / f".{out.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp.pdf"
    matched_fields: set[str] = set()
    try:
        with pymupdf.open(str(tpl)) as doc:
            page = doc[0]
            for widget in page.widgets():
                name = widget.field_name
                if name in updates:
                    widget.field_value = updates[name]
                    widget.update()
                    matched_fields.add(name)

            missing_required = REQUIRED_WIDGETS - matched_fields
            if missing_required:
                raise RuntimeError(
                    f"PDF-Vorlage {tpl} enthaelt erwartete Pflichtfelder nicht: {sorted(missing_required)}"
                )

            doc.need_appearances(True)
            doc.save(str(tmp_path), garbage=3, deflate=True)

        os.replace(str(tmp_path), str(out))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise

    return out, overflow_warnings
