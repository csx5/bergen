#!/usr/bin/env python3
"""
Lokale Berichtsheft-Formulierung ueber Ollama (100 % offline, Standard: qwen3:8b)
sowie optionaler Feinschliff ueber Antigravity CLI (gemini-4-hydrogen-low).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
from collections import defaultdict
from pathlib import Path
from typing import Sequence

import requests

from clockodo_ocr import _clean_orphaned_prepositions

OLLAMA_URL = "http://127.0.0.1:11434/api/chat"
DEFAULT_MODEL = "qwen3:8b"

_LOCAL_AGY = Path.home() / ".local" / "bin" / "agy"
AGY_BIN = str(_LOCAL_AGY) if _LOCAL_AGY.exists() else "agy"
DEFAULT_AGY_MODEL = "gemini-4-hydrogen-low"
DEFAULT_AGY_EFFORT = "low"

MAX_SCHOOL_CONTEXT_CHARS = 10000


def _ollama_chat_payload(
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    num_predict: int,
    top_p: float | None = None,
) -> dict:
    """Baut den Ollama-/api/chat-Payload (deaktiviert Thinking-Overhead bei Qwen3-Modellen)."""
    options: dict[str, float | int] = {
        "temperature": temperature,
        "num_predict": num_predict,
    }
    if top_p is not None:
        options["top_p"] = top_p

    payload: dict = {
        "model": model,
        "stream": False,
        "options": options,
        "messages": messages,
    }
    if "qwen3" in model.lower() or "deepseek-r1" in model.lower():
        payload["think"] = False
    return payload

SYSTEM_PROMPT = """Du bist ein Assistent fuer einen IT-Auszubildenden (Fachbereich Technik) und schreibst die fertigen Stichpunkte fuer den IHK-Wochenbericht ("Betriebliche Taetigkeiten").

Deine Aufgabe:
Formuliere rohe, kurze Ticket-Notizen aus einer Zeiterfassung in saubere, fertige Berichtsheft-Eintraege um (sachlicher IT-Stil wie "behoben", "eingerichtet", "ueberprueft", "Grundeinrichtung eines Computers").

Strenge Regeln:
1. Kopiere die Ticket-Notizen NICHT 1:1. Formuliere jeden Eintrag zu einer vollstaendigen, professionellen Taetigkeitsbeschreibung um (keine Fragezeichen, keine abgehackten Stichworte wie "Termin morgen +", keine kaputten Fragmente).
2. Verwende AUSSCHLIESSLICH Inhalte aus den uebergebenen Notizen. Erfinde KEINE komplett neuen Aufgaben.
3. GEWICHTUNG: Wenn Zeitangaben wie "[135 min]" vor einer Notiz stehen, priorisiere groessere Aufgaben (>= 60 min) als eigene Stichpunkte und buendle sehr kurze Tickets (< 20 min) thematisch. Uebernimm die Minutenangaben NIEMALS in die Ausgabe.
4. DATENSCHUTZ: Entferne ausnahmslos JEDEN konkreten Firmen-, Kunden-, Vereins-, Orts-, Stadt-, Projekt- oder Personennamen (z. B. "Serverwartung Musterfirma 2026" -> "Wöchentliche Serverwartung durchgeführt", "Mini-PC in Beispielstadt" -> "Austausch eines Mini-PCs", "Anfrage von Max Mustermann" -> "Support-Anfragen bearbeitet"). Allgemeine Formulierungen wie "bei Kunden" sind erlaubt. Entferne ausserdem ALLE Server-, PC- oder Asset-Codes (wie prod02, pc990001, wks1234, dc01), Ticketnummern und Uhrzeiten.
5. Interne Arbeitszeit niemals erwaehnen.
6. Jeder Stichpunkt beginnt mit "- ", steht auf genau einer Zeile und hat maximal 72 Zeichen.
7. Fasse aehnliche oder doppelte Aufgaben der Woche konsequent zu EINEM Stichpunkt zusammen. Gib maximal 10 Stichpunkte insgesamt aus.
8. Gib NUR die fertige Liste aus, ohne Einleitung und ohne Schlusssatz. Verwende echte deutsche Umlaute (ä, ö, ü, ß)."""

FEW_SHOT_USER = """Formuliere diese rohen Wochen-Notizen als fertige IHK-Berichtsheft-Stichpunkte (maximal 10 Zeilen):

- [180 min] Neuer PC Grundeinrichtung
- [120 min] Drucker einrichten + Share Ordner
- [90 min] Sharepoint aufsetzen
- [75 min] VPN + Netzlaufwerk Problem
- [60 min] Backups pruefen
- [45 min] Outlook synct nicht mehr bei Anwenderin
- [30 min] Shared Mailbox anlegen
- [25 min] Win11 Kompatibilitaet pruefen PC
- [20 min] Teams Planner geht nicht
- [15 min] Laptop startet nicht"""

FEW_SHOT_ASSISTANT = """- Grundeinrichtung eines Computers durchgeführt
- Einrichtung von Drucker und geteiltem Ordner
- SharePoint-Einrichtung bei Kunden
- Konfigurationsprobleme mit geteiltem Ordner und VPN behoben
- Überprüfung, ob alle Backups bei Kunden noch aktuell sind
- Outlook-Synchronisationsprobleme behoben
- Einrichten eines geteilten Postfachs
- PC auf Zukunftsfähigkeit überprüft (z. B. Windows 11-Support)
- Probleme mit der Teams-Planner-Funktion behoben
- Laptop-Startprobleme behoben"""


def aggregate_weighted_tasks(entries: Sequence[tuple[str, int]]) -> list[str]:
    """
    Aggregiert identische (case-insensitiv) Aufgaben einer Woche, summiert ihre Minuten
    und sortiert absteigend nach Zeitaufwand (Hauptaufgaben zuerst).
    """
    totals: dict[str, int] = defaultdict(int)
    display: dict[str, str] = {}
    for task, mins in entries:
        clean = " ".join(task.split()).strip()
        if not clean:
            continue
        key = clean.lower()
        totals[key] += max(0, int(mins))
        if key not in display or len(clean) > len(display[key]):
            display[key] = clean

    ranked = sorted(totals.items(), key=lambda item: (-item[1], display[item[0]].lower()))
    out: list[str] = []
    for key, total_mins in ranked:
        label = display[key]
        if total_mins > 0:
            out.append(f"[{total_mins} min] {label}")
        else:
            out.append(label)
    return out


def build_user_prompt(raw_tasks: Sequence[str], max_bullets: int = 10) -> str:
    numbered = "\n".join(f"- {t}" for t in raw_tasks if t.strip())
    return (
        f"Formuliere diese rohen Wochen-Notizen als fertige IHK-Berichtsheft-Stichpunkte "
        f"(maximal {max_bullets} Zeilen):\n\n"
        f"{numbered}"
    )


def _clean_llm_output(text: str, max_bullets: int = 10) -> list[str]:
    # Eventuelle <think>...</think>-Bloecke von Reasoning-Modellen sicher entfernen
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    bullets: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if re.match(r"^[-*•]\s+", line):
            line = re.sub(r"^[-*•]\s+", "", line).strip()
        elif re.match(r"^\d+[.)]\s+", line):
            line = re.sub(r"^\d+[.)]\s+", "", line).strip()
        else:
            if line.endswith(":") or (len(bullets) == 0 and "stichpunkt" in line.lower()):
                continue
        # Dauer-Tags ([135 min]) und Ticketnummern entfernen, falls das Modell sie uebernommen hat
        line = re.sub(r"^\[\d+\s*min\]\s*", "", line, flags=re.IGNORECASE)
        line = re.sub(r"#\d{3,}\s*", "", line)
        line = re.sub(r"\s*\(\d+[:.,]\d+\s*h\)\s*$", "", line, flags=re.IGNORECASE)
        line = re.sub(
            r"\(\s*(?:[a-z]{2,5}[-_]?\d{2,}|(?:prod|test|dev|srv|dc|hv|esx|app|sql|fs|fw|sw|ap|nas|wks|pc|nb|lt|ws|mc)[-_]?\d{1,4})\s*\)",
            "",
            line,
            flags=re.IGNORECASE,
        )
        line = re.sub(
            r"\b(?:Frau|Fr\.)\s+(?:(?:Dr\.|Prof\.)\s+)?[A-ZÄÖÜ][a-zäöüß-]+(?:\s+[A-ZÄÖÜ][a-zäöüß-]+)?\b",
            "Anwenderin",
            line,
        )
        line = re.sub(
            r"\b(?:Herrn?|Hr\.)\s+(?:(?:Dr\.|Prof\.)\s+)?[A-ZÄÖÜ][a-zäöüß-]+(?:\s+[A-ZÄÖÜ][a-zäöüß-]+)?\b",
            "Anwender",
            line,
        )
        line = _clean_orphaned_prepositions(line).strip(" .")
        if not line or "interne arbeitszeit" in line.lower():
            continue
        norm_key = line.lower()
        if norm_key in seen:
            continue
        seen.add(norm_key)
        bullets.append(f"- {line}")

    return bullets[:max_bullets]


def format_tasks_with_ollama(
    raw_tasks: Sequence[str],
    model: str = DEFAULT_MODEL,
    max_bullets: int = 10,
    ollama_url: str = OLLAMA_URL,
    timeout: int = 240,
) -> list[str]:
    if not raw_tasks:
        return []

    payload = _ollama_chat_payload(
        model=model,
        temperature=0.2,
        top_p=0.9,
        num_predict=768,
        messages=[
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": FEW_SHOT_USER},
            {"role": "assistant", "content": FEW_SHOT_ASSISTANT},
            {"role": "user", "content": build_user_prompt(raw_tasks, max_bullets=max_bullets)},
        ],
    )

    resp = requests.post(ollama_url, json=payload, timeout=timeout)
    resp.raise_for_status()
    data = resp.json()
    content = data.get("message", {}).get("content", "")
    return _clean_llm_output(content, max_bullets=max_bullets)


def anonymize_bullets_with_ollama(
    bullets: Sequence[str],
    model: str = DEFAULT_MODEL,
    ollama_url: str = OLLAMA_URL,
    timeout: int = 180,
) -> list[str]:
    """
    Dedizierter zweiter lokaler Datenschutz-Durchlauf (NER / Anonymisierung) auf den
    ~8-10 Entwurfszeilen. Entfernt zuverlaessig Personen-, Firmen-, Ortsnamen und interne Tags.
    Darf durch das Entfernen identisch gewordene Zeilen zusammenfassen.
    """
    if not bullets:
        return []

    bullet_text = "\n".join(bullets)
    prompt = f"""Du bist ein strenger Datenschutz-Pruefer fuer ein deutsches IT-Berichtsheft.
Pruefe jede einzelne Zeile unten auf JEDEN verbleibenden konkreten Eigennamen und entferne oder neutralisiere ihn grammatikalisch sauber:
- Personennamen (Vor- und/oder Nachnamen, z. B. "Max Mustermann", "Frau Beispiel") -> weglassen oder "einem Anwender" / "einer Anwenderin"
- Firmen-, Kunden-, Vereins- oder Projektnamen (z. B. "Musterfirma GmbH", "Beispiel AG") -> weglassen oder "bei Kunden"
- Orts- und Staedtenamen (z. B. "in Beispielstadt", "Standort Nord") -> weglassen
- Interne Gruppen- oder Geraetetags (z. B. "[Gruppe 2]", "prod02", "pc990001") -> weglassen

ERLAUBT bleiben alle gaengigen IT-Technik-, Software- und Hardwarebegriffe (z. B. Windows, Linux, Outlook, Microsoft, OneDrive, M365, Teams, SharePoint, Exchange, Intune, Entra, Active Directory, AD, GPO, NAS, VPN, VLAN, DNS, DHCP, RDP, BIOS, UEFI, BitLocker, Proxmox, Hyper-V, VMware, ESXi, Veeam, Sophos, Fortinet, Cisco, Ubiquiti, UniFi, DATEV, Starface, Avira, McAfee, AnyDesk, TeamViewer, Nextcloud, Kyocera, HP, Dell, Lenovo, Terra, Processing, Python, PowerShell, SQL).

Wenn zwei Zeilen nach dem Entfernen von Namen inhaltlich identisch werden, fasse sie zu EINER sauberen Zeile zusammen.
Achte darauf, dass keine verwaisten Praepositionen wie "von bearbeitet" stehen bleiben.
Gib NUR die bereinigte Liste als "- ..."-Zeilen zurueck (keine Erklaerungen, echte deutsche Umlaute):

{bullet_text}"""

    payload = _ollama_chat_payload(
        model=model,
        temperature=0.1,
        num_predict=600,
        messages=[{"role": "user", "content": prompt}],
    )
    resp = requests.post(ollama_url, json=payload, timeout=timeout)
    resp.raise_for_status()
    content = resp.json().get("message", {}).get("content", "")
    cleaned = _clean_llm_output(content, max_bullets=len(bullets))
    return cleaned or list(bullets)


def _format_school_context(school_files: Sequence[dict]) -> str:
    """
    Formatiert Berufsschul-Notizen mit fairem Budget pro Fach und OHNE rohe Dateinamen
    (damit evtl. in Dateinamen enthaltene Lehrernamen nicht an externe Modelle gehen).
    """
    if not school_files:
        return "(Keine Berufsschul-Dateien fuer diese Woche gefunden)"

    by_subject: dict[str, list[dict]] = defaultdict(list)
    for sf in school_files:
        by_subject[str(sf.get("subject") or "Berufsschule")].append(sf)

    per_subject_budget = max(800, MAX_SCHOOL_CONTEXT_CHARS // max(1, len(by_subject)))
    blocks: list[str] = []
    total_len = 0

    for subject, items in by_subject.items():
        per_item_budget = max(400, per_subject_budget // len(items))
        subject_parts = [f"=== Fach: {subject} ==="]
        for sf in items:
            date_str = str(sf.get("matched_date") or "")
            body = str(sf.get("excerpt") or "").strip()
            if body:
                subject_parts.append(f"[{date_str}]\n{body[:per_item_budget]}")
            else:
                # Fallback nur wenn kein Text extrahierbar war: Dateiname ohne Erweiterung
                stem = Path(str(sf.get("filename") or "")).stem
                subject_parts.append(f"[{date_str}] Thema: {stem}")
        block = "\n\n".join(subject_parts)
        if total_len + len(block) > MAX_SCHOOL_CONTEXT_CHARS:
            remaining = MAX_SCHOOL_CONTEXT_CHARS - total_len
            if remaining > 100:
                blocks.append(block[:remaining])
            break
        blocks.append(block)
        total_len += len(block)

    return "\n\n---\n\n".join(blocks)


def summarize_school_with_ollama(
    school_files: Sequence[dict],
    model: str = DEFAULT_MODEL,
    max_bullets: int = 7,
    ollama_url: str = OLLAMA_URL,
    timeout: int = 120,
) -> list[str]:
    """Lokale Offline-Zusammenfassung der Berufsschul-Dateien ueber Ollama."""
    if not school_files:
        return []
    prompt = (
        "Fasse die folgenden Berufsschul-Unterlagen dieser Woche in maximal "
        f"{max_bullets} kurzen, sachlichen Stichpunkten fuer den IHK-Wochenbericht "
        "(Block 'Themen des Berufsschulunterrichts') zusammen.\n"
        "Regeln:\n"
        "- Jede Zeile beginnt mit '- ', maximal 70 Zeichen pro Zeile.\n"
        "- Beruecksichtige alle aufgefuehrten Faecher ausgewogen (z. B. '- Programmieren: ...' oder direkt das Thema).\n"
        "- Keine Lehrernamen, keine Dateinamen, keine Einleitung, nur die Stichpunkte.\n"
        "- Echte deutsche Umlaute (ä, ö, ü, ß).\n\n"
        f"{_format_school_context(school_files)}"
    )
    payload = _ollama_chat_payload(
        model=model,
        temperature=0.2,
        num_predict=600,
        messages=[{"role": "user", "content": prompt}],
    )
    resp = requests.post(ollama_url, json=payload, timeout=timeout)
    resp.raise_for_status()
    content = resp.json().get("message", {}).get("content", "")
    return _clean_llm_output(content, max_bullets=max_bullets)


def _extract_json_block(text: str) -> dict:
    """
    Extrahiert robust ein JSON-Objekt aus der agy-Antwort (auch bei Code-Fences,
    ANSI-Codes oder zusaetzlichen geschweiften Klammern im Text).
    """
    cleaned = re.sub(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])", "", text).strip()

    # 1. Bevorzugt expliziten ```json ... ``` Block pruefen
    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    for candidate in reversed(fenced):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    # 2. Raw-Decoder an jeder '{'-Position (bevorzugt Objekte mit Schluessel 'betrieblich')
    decoder = json.JSONDecoder()
    found_dicts: list[dict] = []
    idx = 0
    while idx < len(cleaned):
        brace = cleaned.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(cleaned, brace)
            if isinstance(obj, dict):
                if "betrieblich" in obj:
                    return obj
                found_dicts.append(obj)
            idx = max(brace + 1, end)
        except json.JSONDecodeError:
            idx = brace + 1

    if found_dicts:
        return found_dicts[-1]

    raise ValueError(f"Kein gueltiges JSON in agy-Antwort gefunden: {cleaned[:200]!r}")


def polish_with_agy(
    draft_betrieblich: Sequence[str],
    school_files: Sequence[dict],
    agy_model: str = DEFAULT_AGY_MODEL,
    agy_effort: str = DEFAULT_AGY_EFFORT,
    max_betrieblich: int = 10,
    max_schule: int = 7,
    timeout: int = 90,
) -> tuple[list[str], list[str]]:
    """
    Stufe 2 (Feinschliff ueber Antigravity CLI / Gemini 4 Hydrogen):
    Bekommt NUR den lokal anonymisierten Betrieb-Entwurf plus anonymisierte Berufsschul-Notizen
    und liefert saubere, druckreife IHK-Berichtsheft-Stichpunkte als JSON zurueck.
    """
    draft_text = "\n".join(draft_betrieblich)
    school_text = _format_school_context(school_files)

    prompt = f"""Du machst den sprachlichen Feinschliff fuer den IHK-Wochenbericht eines IT-Auszubildenden (Fachbereich Technik).
Nutze KEINE Tools und lies KEINE Dateien — arbeite ausschliesslich mit dem unten stehenden Text.

Stil-Referenz (exakt dieser knappe, natuerliche IHK-Stil):
{FEW_SHOT_ASSISTANT}

AUFGABE 1 - "betrieblich" (maximal {max_betrieblich} Zeilen):
- Verfeinere die folgenden bereits vorformulierten betrieblichen Stichpunkte fuer den IHK-Ausbildungsnachweis.
- Du darfst Formulierungen bewusst leicht abrunden, sprachlich glaetten und um natuerlichen IT-Alltagskontext ergaenzen (z. B. fehlende Verben oder allgemeinen Rahmen wie "bei Kunden", "im Netzwerk", "analysiert und behoben", "eingerichtet und getestet"), sodass jeder Punkt fuer sich allein sofort verstaendlich und sinnvoll klingt.
- Erfinde aber keine komplett neuen Aufgaben, die gar nicht im Entwurf vorkommen.
- Fasse doppelte oder sehr aehnliche Punkte sinnvoll zu EINEM Punkt zusammen.
- Entferne ausnahmslos JEDEN eventuell noch enthaltenen konkreten Firmen-, Kunden-, Vereins-, Orts-, Stadt-, Projekt- oder Personennamen sowie Geraete-/Servercodes (wie prod02, pc990001).
- Maximal 72 Zeichen pro Zeile, echte deutsche Umlaute (ä, ö, ü, ß).

AUFGABE 2 - "berufsschule" (maximal {max_schule} Zeilen):
- Wenn unten Berufsschul-Notizen stehen, fasse die behandelten Themen aller aufgefuehrten Faecher ausgewogen in knappen, sachlichen Stichpunkten zusammen (gerne mit Fach-Einordnung, ohne Lehrernamen, ohne Dateinamen, max. 72 Zeichen pro Zeile).
- Wenn keine Berufsschul-Dateien angegeben sind, gib fuer "berufsschule" eine leere Liste [] zurueck.

ANTWORTFORMAT:
Gib AUSSCHLIESSLICH valides JSON ohne jeden Zusatztext zurueck:
{{"betrieblich": ["Punkt 1", "Punkt 2"], "berufsschule": ["Thema 1", "Thema 2"]}}

--- BETRIEBLICHER ENTWURF ---
{draft_text}

--- BERUFSSCHUL-UNTERLAGEN DIESER WOCHE ---
{school_text}
"""

    cmd = [
        AGY_BIN,
        "--disable-slash-commands",
        "--model",
        agy_model,
        "--effort",
        agy_effort,
        "-p",
        prompt,
    ]

    proc = subprocess.run(
        cmd,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
    )
    if proc.returncode != 0 or not proc.stdout.strip():
        err = proc.stderr.strip() or f"Exit-Code {proc.returncode}"
        raise RuntimeError(f"agy-Aufruf fehlgeschlagen: {err[:250]}")

    parsed = _extract_json_block(proc.stdout)
    raw_betr = parsed.get("betrieblich")
    raw_sch = parsed.get("berufsschule")

    if not isinstance(raw_betr, list):
        raise ValueError(f"Ungueltiges agy-JSON: 'betrieblich' ist keine Liste ({type(raw_betr).__name__}).")
    if raw_sch is not None and not isinstance(raw_sch, list):
        raw_sch = []

    betr_lines = _clean_llm_output(
        "\n".join(f"- {str(x)}" for x in raw_betr if isinstance(x, (str, int, float))),
        max_bullets=max_betrieblich,
    )
    sch_lines = _clean_llm_output(
        "\n".join(f"- {str(x)}" for x in (raw_sch or []) if isinstance(x, (str, int, float))),
        max_bullets=max_schule,
    )

    # Nie einen guten Entwurf durch eine leere Antwort ueberschreiben
    if not betr_lines:
        raise ValueError("agy lieferte eine leere Liste fuer 'betrieblich'.")

    return betr_lines, sch_lines
