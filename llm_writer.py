#!/usr/bin/env python3
"""
Lokale Berichtsheft-Vorverarbeitung ueber Ollama (100 % offline, Standard: qwen3:8b)
sowie hochwertiger Feinschliff & Zusammenfassung ueber Antigravity CLI (gemini-4-hydrogen-low).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Sequence

import requests

from clockodo_ocr import _clean_orphaned_prepositions

def _resolve_ollama_url() -> str:
    host = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").strip()
    if not host:
        host = "http://127.0.0.1:11434"
    if not host.startswith(("http://", "https://")):
        host = f"http://{host}"
    return host.rstrip("/") + "/api/chat"


OLLAMA_URL = _resolve_ollama_url()
DEFAULT_MODEL = os.environ.get("BERICHTSHEFT_MODEL", "").strip() or "qwen3:8b"


def _resolve_agy_bin() -> str:
    """Findet die agy-CLI plattformuebergreifend (PATH inkl. .exe/.cmd auf Windows + typische Pfade)."""
    found = shutil.which("agy")
    if found:
        return found
    home = Path.home()
    candidates = [home / ".local" / "bin" / "agy"]
    if sys.platform == "win32":
        local_app = Path(os.environ.get("LOCALAPPDATA", ""))
        candidates = [
            home / ".local" / "bin" / "agy.exe",
            home / ".local" / "bin" / "agy.cmd",
            local_app / "Programs" / "antigravity" / "agy.exe",
            local_app / "antigravity" / "agy.exe",
        ] + candidates
    for cand in candidates:
        if cand.is_file():
            return str(cand)
    return "agy"


AGY_BIN = _resolve_agy_bin()
DEFAULT_AGY_MODEL = "gemini-4-hydrogen-low"
DEFAULT_AGY_EFFORT = "low"

# Wird automatisch aktiviert, wenn Ollama einen GPU-/CUDA-/PTX-Treiberfehler meldet
_FORCE_OLLAMA_CPU = os.environ.get("BERICHTSHEFT_OLLAMA_CPU", "").strip().lower() in {"1", "true", "yes"}
_GPU_ERROR_MARKERS = (
    "cuda",
    "ptx",
    "vulkan",
    "rocm",
    "cublas",
    "0xc0000409",
    "llama-server process has terminated",
    "llama runner process has terminated",
    "unsupported toolchain",
)


def is_agy_available() -> bool:
    """Prueft, ob die agy-CLI auf diesem System tatsaechlich vorhanden ist."""
    if shutil.which("agy"):
        return True
    p = Path(AGY_BIN)
    return p.is_file()

MAX_SCHOOL_CONTEXT_CHARS_OFFLINE = 10000
MAX_SCHOOL_CONTEXT_CHARS_AGY = 24000

ALLOWED_IT_TERMS_HINT = (
    "Windows, Linux, Outlook, Microsoft, OneDrive, M365, Teams, SharePoint, Exchange, "
    "Intune, Entra, Active Directory, AD, GPO, NAS, Synology, QNAP, VPN, VLAN, DNS, DHCP, "
    "RDP, BIOS, UEFI, BitLocker, Proxmox, Hyper-V, VMware, ESXi, Veeam, Acronis, Sophos, "
    "Fortinet, FortiGate, WatchGuard, Cisco, Ubiquiti, UniFi, MikroTik, DATEV, Starface, "
    "3CX, Avira, McAfee, AnyDesk, TeamViewer, Nextcloud, Kyocera, Brother, Canon, HP, "
    "Dell, Lenovo, Terra, Processing, Python, PowerShell, SQL, Docker, Git"
)


def _ollama_chat_payload(
    model: str,
    messages: list[dict[str, str]],
    temperature: float,
    num_predict: int,
    top_p: float | None = None,
    num_ctx: int = 4096,
) -> dict:
    """Baut den Ollama-/api/chat-Payload (deaktiviert Thinking-Overhead & begrenzt KV-Cache-RAM)."""
    options: dict[str, float | int] = {
        "temperature": temperature,
        "num_predict": num_predict,
        "num_ctx": num_ctx,
    }
    if _FORCE_OLLAMA_CPU:
        options["num_gpu"] = 0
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
        # Zusaetzliches /no_think fuer kleinere Qwen3-Varianten (z. B. qwen3:4b),
        # die sonst trotz think=false englischen Denktext ausgeben koennen.
        if "qwen3" in model.lower() and messages:
            msgs_copy = [dict(m) for m in messages]
            if msgs_copy[-1].get("role") == "user" and "/no_think" not in msgs_copy[-1].get("content", ""):
                msgs_copy[-1]["content"] = msgs_copy[-1]["content"].rstrip() + "\n/no_think"
            payload["messages"] = msgs_copy
    return payload


def _extract_ollama_error(resp: requests.Response) -> str:
    detail = ""
    try:
        body = resp.json()
        if isinstance(body, dict):
            detail = str(body.get("error") or "").strip()
    except Exception:
        detail = resp.text.strip()[:300]
    return detail or resp.reason or f"HTTP {resp.status_code}"


def _ollama_chat_request(ollama_url: str, payload: dict, timeout: int) -> dict:
    """
    Sendet einen Chat-Request an Ollama.
    Bei GPU-/CUDA-/PTX-Treiberfehlern (z. B. veralteter NVIDIA-Treiber unter Windows)
    erfolgt automatisch ein sauberer Fallback auf CPU-Modus (num_gpu=0).
    """
    global _FORCE_OLLAMA_CPU

    resp = requests.post(ollama_url, json=payload, timeout=timeout)
    if resp.status_code >= 400:
        detail = _extract_ollama_error(resp)
        low = detail.lower()
        opts = payload.get("options") if isinstance(payload.get("options"), dict) else {}

        # Automatischer CPU-Fallback bei CUDA/PTX/GPU-Treiber-Absturz
        if opts.get("num_gpu") != 0 and any(m in low for m in _GPU_ERROR_MARKERS):
            _FORCE_OLLAMA_CPU = True
            print(
                "  [Hinweis] Ollama GPU/CUDA-Treiberfehler erkannt -> wechsle automatisch auf CPU-Modus (num_gpu=0)...",
                file=sys.stderr,
            )
            cpu_payload = dict(payload)
            cpu_opts = dict(opts)
            cpu_opts["num_gpu"] = 0
            cpu_payload["options"] = cpu_opts
            resp = requests.post(ollama_url, json=cpu_payload, timeout=max(timeout, 300))
            if resp.status_code < 400:
                return resp.json()
            detail = _extract_ollama_error(resp)
            low = detail.lower()

        model_name = str(payload.get("model") or DEFAULT_MODEL)
        if any(k in low for k in ("more system memory", "out of memory", "unable to allocate", "not enough memory")):
            raise RuntimeError(
                f"Ollama-Fehler (HTTP {resp.status_code}): {detail} | "
                f"Tipp: Zu wenig freier RAM fuer '{model_name}'. "
                "Nutze ein kleineres Modell ohne Thinking-Overhead: ollama pull gemma3:4b && berichtsheft --model gemma3:4b"
            )
        raise RuntimeError(f"Ollama-Fehler (HTTP {resp.status_code}): {detail}")
    return resp.json()


SYSTEM_PROMPT = """Du bist ein Assistent fuer einen IT-Auszubildenden (Fachbereich Technik) und schreibst die fertigen Stichpunkte fuer den IHK-Wochenbericht ("Betriebliche Taetigkeiten").

Deine Aufgabe:
Formuliere rohe, kurze Ticket-Notizen aus einer Zeiterfassung in saubere, natuerlich klingende Berichtsheft-Eintraege um.

Strenge Regeln:
1. Kopiere die Ticket-Notizen NICHT 1:1. Formuliere jeden Eintrag zu einer vollstaendigen, klaren Taetigkeitsbeschreibung um (keine Fragezeichen, keine abgehackten Stichworte wie "Termin morgen +", keine kaputten Fragmente).
2. Verwende AUSSCHLIESSLICH Inhalte aus den uebergebenen Notizen. Erfinde KEINE komplett neuen Aufgaben.
3. GEWICHTUNG: Beachte Zeit- und Tages-Tags wie "[180 min | 2 Tage | Einrichtung]" vor den Notizen. Mehrtaegige und grosse Aufgaben (>= 60 min) muessen eigene Stichpunkte erhalten; sehr kurze Tickets (< 20 min) thematisch buendeln. Uebernimm die eckigen Klammer-Tags NIEMALS in die Ausgabe.
4. DATENSCHUTZ: Entferne ausnahmslos JEDEN konkreten Firmen-, Kunden-, Vereins-, Orts-, Stadt-, Projekt- oder Personennamen (z. B. "Serverwartung Musterfirma 2026" -> "Wöchentliche Serverwartung durchgeführt", "Mini-PC in Beispielstadt" -> "Austausch eines Mini-PCs", "Anfrage von Max Mustermann" -> "Support-Anfragen bearbeitet"). Allgemeine Formulierungen wie "bei Kunden" sind erlaubt. Entferne ausserdem ALLE Server-, PC- oder Asset-Codes (wie prod02, pc990001, wks1234, dc01), Ticketnummern und Uhrzeiten.
5. Interne Arbeitszeit niemals erwaehnen.
6. NATUERLICHER STIL: Vermeide KI-Baukastensprache! Verwende dieselbe Verb-Endung (z. B. "durchgeführt", "behoben", "eingerichtet") hoechstens 2-3 Mal pro Bericht. Mische natuerlich zwischen kurzem Nominalstil ("Grundeinrichtung eines Computers") und knappen Taetigkeitsbeschreibungen ("Outlook-Synchronisationsprobleme behoben").
7. DYNAMISCHE ANZAHL & LAENGE: Jeder Stichpunkt beginnt mit "- ", steht auf genau einer Zeile und hat maximal 72 Zeichen. Bei wenigen echten Themen 4-6 praezise Punkte (nichts kuenstlich aufblaehen), bei vielen Tickets 8-10 gut gebuendelte Hauptthemen.
8. Gib NUR die fertige Liste aus, ohne Einleitung und ohne Schlusssatz. Verwende echte deutsche Umlaute (ä, ö, ü, ß)."""

FEW_SHOT_USER = """Formuliere diese rohen Wochen-Notizen als fertige IHK-Berichtsheft-Stichpunkte (maximal 10 Zeilen):

- [180 min | 2 Tage | Einrichtung] Neuer PC Grundeinrichtung
- [120 min | Einrichtung] Drucker einrichten + Share Ordner
- [90 min | Projekt] Sharepoint aufsetzen
- [75 min | Support] VPN + Netzlaufwerk Problem
- [60 min | Wartung] Backups pruefen
- [45 min | Support] Outlook synct nicht mehr bei Anwenderin
- [30 min | Einrichtung] Shared Mailbox anlegen
- [25 min | Wartung] Win11 Kompatibilitaet pruefen PC
- [20 min | Support] Teams Planner geht nicht
- [15 min | Support] Laptop startet nicht"""

FEW_SHOT_ASSISTANT = """- Grundeinrichtung eines Computers
- Einrichtung von Drucker und geteiltem Ordner
- SharePoint-Einrichtung bei Kunden
- Konfigurationsprobleme mit geteiltem Ordner und VPN behoben
- Überprüfung, ob alle Backups bei Kunden noch aktuell sind
- Outlook-Synchronisationsprobleme behoben
- Einrichten eines geteilten Postfachs
- PC auf Zukunftsfähigkeit überprüft (z. B. Windows 11-Support)
- Probleme mit der Teams-Planner-Funktion behoben
- Laptop-Startprobleme behoben"""


def aggregate_weighted_tasks(
    entries: Sequence[tuple[str, int] | tuple[str, int, str, str]],
) -> list[str]:
    """
    Aggregiert identische (case-insensitiv) Aufgaben einer Woche, summiert ihre Minuten,
    zaehlt unterschiedliche Arbeitstage und uebernimmt optionale neutrale Leistungskategorien.
    Sortiert absteigend nach Gesamtminuten (Hauptaufgaben zuerst).
    """
    totals: dict[str, int] = defaultdict(int)
    display: dict[str, str] = {}
    days_seen: dict[str, set[str]] = defaultdict(set)
    categories: dict[str, Counter[str]] = defaultdict(Counter)

    for item in entries:
        if len(item) == 2:
            task, mins = item
            date_iso, category = "", ""
        else:
            task, mins, date_iso, category = item[0], item[1], item[2], item[3]

        clean = " ".join(task.split()).strip()
        if not clean:
            continue
        key = clean.lower()
        totals[key] += max(0, int(mins))
        if date_iso:
            days_seen[key].add(date_iso)
        if category:
            categories[key][category] += 1
        if key not in display or len(clean) > len(display[key]):
            display[key] = clean

    ranked = sorted(
        totals.items(),
        key=lambda kv: (-kv[1], -len(days_seen[kv[0]]), display[kv[0]].lower()),
    )
    out: list[str] = []
    for key, total_mins in ranked:
        label = display[key]
        meta_parts: list[str] = []
        if total_mins > 0:
            meta_parts.append(f"{total_mins} min")
        if len(days_seen[key]) >= 2:
            meta_parts.append(f"{len(days_seen[key])} Tage")
        if categories[key]:
            top_cat = categories[key].most_common(1)[0][0]
            meta_parts.append(top_cat)

        if meta_parts:
            out.append(f"[{' | '.join(meta_parts)}] {label}")
        else:
            out.append(label)
    return out


def build_user_prompt(
    raw_tasks: Sequence[str],
    max_bullets: int = 10,
    previous_week_bullets: Sequence[str] = (),
) -> str:
    numbered = "\n".join(f"- {t}" for t in raw_tasks if t.strip())
    prev_block = ""
    if previous_week_bullets:
        prev_lines = "\n".join(previous_week_bullets)
        prev_block = (
            "\n\nZur Abwechslung (Eintraege der Vorwoche — wiederkehrende Routineaufgaben "
            "bitte sprachlich leicht variieren statt wortgleich kopieren):\n"
            f"{prev_lines}"
        )
    return (
        f"Formuliere diese Wochen-Notizen als fertige IHK-Berichtsheft-Stichpunkte "
        f"(maximal {max_bullets} Zeilen):\n\n"
        f"{numbered}{prev_block}"
    )


_COT_LEAK_RE = re.compile(
    r"^(?:"
    r"okay,\s+let\s+me|let\s+me\s+(?:tackle|check|think|look|analyze|review)|"
    r"wait[,:\s]|the\s+user\s+(?:wants|wrote|explicitly|asks)|"
    r"according\s+to\s+(?:the\s+)?(?:allowed|rules)|"
    r"this\s+is\s+a\s+meta-comment|"
    r"therefore,\s+we\s+need\s+to|"
    r"step\s+\d+[:.)]\s"
    r")",
    re.IGNORECASE,
)


def _is_meta_cot_line(line: str) -> bool:
    """Erkennt durchgerutschten englischen Chain-of-Thought-Text kleiner Thinking-Modelle."""
    stripped = line.lstrip("\"'`-*• ").strip()
    if _COT_LEAK_RE.search(stripped):
        return True
    low = stripped.lower()
    if len(stripped) > 150 and any(
        tok in low for tok in ("the user wants", "allowed list", "meta-comment", "let me check", "the rule says")
    ):
        return True
    return False


def _clean_llm_output(
    text: str,
    max_bullets: int = 10,
    strip_subject_prefix: bool = False,
    keep_meta_tag: bool = False,
) -> list[str]:
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL | re.IGNORECASE)
    # Falls ein Denkblock wegen Token-Limit nie mit </think> geschlossen wurde:
    text = re.sub(r"<think>.*$", "", text, flags=re.DOTALL | re.IGNORECASE)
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
        if _is_meta_cot_line(line):
            continue
        if strip_subject_prefix:
            line = re.sub(
                r"^(?:IT[- ]?Fachunterricht|Fachunterricht|Berufsschule|BWL|Programmieren|Netzwerktechnik)\s*:\s*",
                "",
                line,
                flags=re.IGNORECASE,
            ).strip()
        if not keep_meta_tag:
            line = re.sub(r"^\[\d+\s*min(?:\s*\|[^\]]+)?\]\s*", "", line, flags=re.IGNORECASE)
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


def anonymize_tasks_with_ollama(
    weighted_tasks: Sequence[str],
    model: str = DEFAULT_MODEL,
    max_tasks: int = 25,
    ollama_url: str = OLLAMA_URL,
    timeout: int = 240,
) -> list[str]:
    """
    Schneller 1-Pass-Datenschutz-Filter (Standard vor agy):
    Behaelt ALLE technischen Details, Minuten- und Kategorie-Tags bei, entfernt aber
    zuverlaessig jeden verbliebenen Firmen-, Kunden-, Personen-, Orts- oder Projektnamen
    sowie Geraetecodes — ohne vorzeitig Themen wegzukuerzen.
    """
    if not weighted_tasks:
        return []

    subset = list(weighted_tasks[:max_tasks])
    tasks_text = "\n".join(f"- {t}" for t in subset)
    prompt = f"""Du bist ein strenger lokaler Datenschutz-Filter fuer IT-Zeiterfassungsnotizen.
Deine EINZIGE Aufgabe: Entferne oder neutralisiere jeden konkreten Eigennamen aus den folgenden Zeilen, behalte aber ALLE technischen Details sowie die fuehrenden Klammer-Tags wie "[120 min | 2 Tage | Support]" exakt bei!

Regeln:
1. Entferne/neutralisiere ausnahmslos JEDEN konkreten:
   - Firmen-, Kunden-, Vereins-, Marken- oder Projektnamen (z. B. "Musterfirma GmbH", "Beispiel AG") -> weglassen oder "bei Kunden"
   - Personennamen (Vor-/Nachnamen wie "Max Mustermann", "Frau Beispiel") -> "Anwender" / "Anwenderin" oder weglassen
   - Orts-, Stadt- oder Standortnamen (z. B. "in Beispielstadt", "Standort Nord") -> weglassen
   - Interne Server-/PC-/Asset-Codes (z. B. "prod02", "pc990001", "[Gruppe 2]") -> weglassen oder "Server"/"Workstation"
2. ERLAUBT bleiben alle bekannten IT-Technik-, Software- und Hardwarebegriffe ({ALLOWED_IT_TERMS_HINT}).
3. Behalte das technische Detail jeder Aufgabe bei — kuerze die Liste NICHT radikal zusammen (nur exakt identische Duplikate nach dem Entfernen von Namen duerfen zusammengefasst werden).
4. Korrigiere offensichtliche Tippfehler/verwaiste Praepositionen ("von bearbeitet" -> "bearbeitet"), damit jede Zeile klar verstaendlich bleibt.
5. Behalte die fuehrenden Zeit-/Kategorie-Tags in eckigen Klammern (z. B. "[90 min | Wartung]") am Anfang jeder Zeile bei.
6. Gib NUR die bereinigte "- ..."-Liste aus, keine Erklaerungen, echte deutsche Umlaute.

Eingabe:
{tasks_text}"""

    payload = _ollama_chat_payload(
        model=model,
        temperature=0.1,
        num_predict=1024,
        messages=[{"role": "user", "content": prompt}],
    )
    data = _ollama_chat_request(ollama_url, payload, timeout=timeout)
    content = data.get("message", {}).get("content", "")
    cleaned = _clean_llm_output(content, max_bullets=max_tasks, keep_meta_tag=True)
    if not cleaned:
        raise RuntimeError("Lokaler Ollama-Datenschutzfilter lieferte keine gueltigen Zeilen.")
    return cleaned


def format_tasks_with_ollama(
    raw_tasks: Sequence[str],
    model: str = DEFAULT_MODEL,
    max_bullets: int = 10,
    previous_week_bullets: Sequence[str] = (),
    style_examples: Sequence[list[str]] = (),
    ollama_url: str = OLLAMA_URL,
    timeout: int = 240,
) -> list[str]:
    """Komplette Offline-Formulierung via Ollama (genutzt im --no-agy Modus oder als Fallback)."""
    if not raw_tasks:
        return []

    messages: list[dict[str, str]] = [
        {"role": "system", "content": SYSTEM_PROMPT},
        {"role": "user", "content": FEW_SHOT_USER},
        {"role": "assistant", "content": FEW_SHOT_ASSISTANT},
    ]
    if style_examples:
        extra_style = "\n\n".join("\n".join(wk) for wk in style_examples[-2:] if wk)
        if extra_style:
            messages[0]["content"] += (
                "\n\nWeitere echte Stil-Beispiele dieses Auszubildenden:\n" + extra_style
            )
    messages.append(
        {
            "role": "user",
            "content": build_user_prompt(
                raw_tasks,
                max_bullets=max_bullets,
                previous_week_bullets=previous_week_bullets,
            ),
        }
    )

    payload = _ollama_chat_payload(
        model=model,
        temperature=0.25,
        top_p=0.9,
        num_predict=768,
        messages=messages,
    )

    data = _ollama_chat_request(ollama_url, payload, timeout=timeout)
    content = data.get("message", {}).get("content", "")
    return _clean_llm_output(content, max_bullets=max_bullets)


def anonymize_bullets_with_ollama(
    bullets: Sequence[str],
    model: str = DEFAULT_MODEL,
    ollama_url: str = OLLAMA_URL,
    timeout: int = 180,
) -> list[str]:
    """
    Dedizierter zweiter lokaler Datenschutz-Durchlauf (NER / Anonymisierung) fuer den
    Offline-Modus auf den ~8-10 Entwurfszeilen.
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

ERLAUBT bleiben alle gaengigen IT-Technik-, Software- und Hardwarebegriffe ({ALLOWED_IT_TERMS_HINT}).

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
    data = _ollama_chat_request(ollama_url, payload, timeout=timeout)
    content = data.get("message", {}).get("content", "")
    cleaned = _clean_llm_output(content, max_bullets=len(bullets))
    return cleaned or list(bullets)


def _format_school_context(
    school_files: Sequence[dict],
    max_total_chars: int = MAX_SCHOOL_CONTEXT_CHARS_OFFLINE,
    include_filenames: bool = False,
    include_paths: bool = False,
) -> str:
    """
    Formatiert Berufsschul-Notizen mit fairem Budget pro Fach.
    Fuer agy koennen Dateinamen und Google-Drive-Pfade direkt mitgegeben werden.
    """
    if not school_files:
        return "(Keine Berufsschul-Dateien fuer diese Woche gefunden)"

    by_subject: dict[str, list[dict]] = defaultdict(list)
    for sf in school_files:
        by_subject[str(sf.get("subject") or "Berufsschule")].append(sf)

    per_subject_budget = max(1200, max_total_chars // max(1, len(by_subject)))
    blocks: list[str] = []
    total_len = 0

    for subject, items in by_subject.items():
        per_item_budget = max(600, per_subject_budget // len(items))
        subject_parts = [f"=== Fach: {subject} ==="]
        for sf in items:
            date_str = str(sf.get("matched_date") or "")
            fname = str(sf.get("filename") or "")
            fpath = str(sf.get("file_path") or "")
            body = str(sf.get("excerpt") or "").strip()

            header_bits = [f"[{date_str}]"]
            if include_filenames and fname:
                header_bits.append(f"Datei: {fname}")
            if include_paths and fpath and not body:
                header_bits.append(f"Pfad (kein Text extrahiert, darf direkt gelesen werden): {fpath}")
            header = " | ".join(header_bits)

            if body:
                subject_parts.append(f"{header}\n{body[:per_item_budget]}")
            else:
                stem = Path(fname).stem if fname else "Unterrichtsnotiz"
                subject_parts.append(f"{header} | Thema: {stem}")

        block = "\n\n".join(subject_parts)
        if total_len + len(block) > max_total_chars:
            remaining = max_total_chars - total_len
            if remaining > 120:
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
    timeout: int = 240,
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
        "- Beruecksichtige alle aufgefuehrten Faecher ausgewogen, aber schreibe KEIN Fach-Praefix "
        "vor die Stichpunkte (kein 'IT-Fachunterricht:', kein 'Programmieren:', kein 'BWL:'), "
        "sondern formuliere direkt das konkrete Thema bzw. was im Unterricht gemacht wurde.\n"
        "- Keine Lehrernamen, keine Dateinamen, keine Einleitung, nur die Stichpunkte.\n"
        "- Echte deutsche Umlaute (ä, ö, ü, ß).\n\n"
        f"{_format_school_context(school_files, max_total_chars=MAX_SCHOOL_CONTEXT_CHARS_OFFLINE)}"
    )
    payload = _ollama_chat_payload(
        model=model,
        temperature=0.2,
        num_predict=600,
        num_ctx=6144,
        messages=[{"role": "user", "content": prompt}],
    )
    data = _ollama_chat_request(ollama_url, payload, timeout=timeout)
    content = data.get("message", {}).get("content", "")
    return _clean_llm_output(content, max_bullets=max_bullets, strip_subject_prefix=True)


def _extract_json_block(text: str) -> dict:
    """
    Extrahiert robust ein JSON-Objekt aus der agy-Antwort (auch bei Code-Fences,
    ANSI-Codes oder zusaetzlichen geschweiften Klammern im Text).
    """
    cleaned = re.sub(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])", "", text).strip()

    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.DOTALL | re.IGNORECASE)
    for candidate in reversed(fenced):
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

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
    anonymized_tasks: Sequence[str],
    school_files: Sequence[dict],
    agy_model: str = DEFAULT_AGY_MODEL,
    agy_effort: str = DEFAULT_AGY_EFFORT,
    max_betrieblich: int = 10,
    max_schule: int = 7,
    previous_week_bullets: Sequence[str] = (),
    style_examples: Sequence[list[str]] = (),
    timeout: int = 100,
) -> tuple[list[str], list[str]]:
    """
    Stufe 2 (Gruppierung, Priorisierung & sprachlicher Feinschliff ueber Antigravity CLI):
    Bekommt alle lokal anonymisierten Einzelaufgaben inkl. Minuten-/Tages-/Kategorie-Tags
    sowie die Berufsschul-Unterlagen (inkl. Google-Drive-Pfaden bei Bedarf) und liefert
    druckreife, natuerlich klingende IHK-Stichpunkte als JSON zurueck.
    """
    tasks_text = "\n".join(anonymized_tasks)
    school_text = _format_school_context(
        school_files,
        max_total_chars=MAX_SCHOOL_CONTEXT_CHARS_AGY,
        include_filenames=True,
        include_paths=True,
    )

    has_unreadable_school = any(
        not str(sf.get("excerpt") or "").strip() and str(sf.get("file_path") or "").strip()
        for sf in school_files
    )
    if has_unreadable_school:
        tool_rule = (
            "Lies nur dann die unten genannten Berufsschul-Dateien aus dem Ausbildungs-Ordner, "
            "wenn fuer eine Datei ausdruecklich kein Textauszug vorhanden ist. Fuer alle anderen "
            "Daten nutze KEINE Tools und aendere NIEMALS Dateien."
        )
    else:
        tool_rule = (
            "Nutze KEINE Tools und lies KEINE Dateien — alle benoetigten Texte stehen vollstaendig unten."
        )

    style_section = FEW_SHOT_ASSISTANT
    if style_examples:
        extra = "\n\n".join("\n".join(wk) for wk in style_examples[-2:] if wk)
        if extra:
            style_section = f"{FEW_SHOT_ASSISTANT}\n\nWeitere fertige Wochen dieses Auszubildenden:\n{extra}"

    prev_section = ""
    if previous_week_bullets:
        prev_lines = "\n".join(previous_week_bullets)
        prev_section = (
            "\n--- VORWOCHE (nur zur sprachlichen Abwechslung bei Routineaufgaben) ---\n"
            f"{prev_lines}\n"
        )

    prompt = f"""Du erstellst die finalen, natuerlich klingenden Stichpunkte fuer den IHK-Wochenbericht eines IT-Auszubildenden (Fachbereich Technik).
{tool_rule}

Stil-Referenz (genau dieser knappe, authentische IHK-Stil):
{style_section}

AUFGABE 1 - "betrieblich" (dynamisch 4 bis maximal {max_betrieblich} Zeilen):
- Du erhaeltst alle lokal anonymisierten Einzelaufgaben der Woche inkl. Zeit-/Tages-/Kategorie-Tags (z. B. "[180 min | 2 Tage | Einrichtung]").
- PRIORISIERUNG: Mehrtaegige und lange Aufgaben (>= 60 min) als eigene, praezise Punkte herausarbeiten; sehr kurze Tickets (< 20 min) thematisch buendeln. Uebernimm die eckigen Klammer-Tags NIEMALS in die Ausgabe!
- DYNAMISCHE ANZAHL: Bei wenigen echten Aufgaben 4-6 konkrete Punkte (nichts kuenstlich strecken); bei vielen Tickets 8-{max_betrieblich} sauber gebuendelte Hauptthemen.
- NATUERLICHER STIL (kein KI-Baukasten): Verwende dieselbe Verb-Endung (z. B. "durchgeführt", "behoben", "eingerichtet") hoechstens 2-3 Mal im gesamten Bericht. Mische natuerlich zwischen kurzem Nominalstil ("Grundeinrichtung eines Computers") und knappen Taetigkeitsbeschreibungen ("Outlook-Synchronisationsprobleme behoben").
- Wenn unten eine VORWOCHE angegeben ist, variiere wiederkehrende Routineaufgaben (wie Backups/Wartung) sprachlich leicht.
- Du darfst Formulierungen leicht abrunden und um natuerlichen IT-Kontext ergaenzen, damit jede Zeile fuer sich allein stimmig klingt — erfinde aber keine fremden Aufgaben dazu.
- Entferne ausnahmslos JEDEN evtl. noch verbliebenen konkreten Firmen-, Kunden-, Vereins-, Orts-, Stadt-, Projekt- oder Personennamen sowie Geraete-/Servercodes.
- WICHTIG LAENGE: Jede Zeile maximal 72 Zeichen (damit im PDF-Formular garantiert nichts umbricht), echte deutsche Umlaute (ä, ö, ü, ß).

AUFGABE 2 - "berufsschule" (maximal {max_schule} Zeilen):
- Wenn unten Berufsschul-Notizen stehen, fasse die behandelten Themen aller aufgefuehrten Faecher ausgewogen in knappen, sachlichen Stichpunkten zusammen (was konkret gemacht/gelernt wurde, ohne Lehrernamen, ohne Dateinamen, max. 72 Zeichen pro Zeile).
- Schreibe KEIN Fach-Praefix vor die Punkte (kein "IT-Fachunterricht:", kein "BWL:", kein "Programmieren:", kein "Netzwerktechnik:") — formuliere einfach direkt, was gemacht wurde (z. B. "Grundlagen der Subnetting-Berechnung geübt").
- Wenn keine Berufsschul-Dateien angegeben sind, gib fuer "berufsschule" eine leere Liste [] zurueck.

ANTWORTFORMAT:
Gib AUSSCHLIESSLICH valides JSON ohne jeden Zusatztext zurueck:
{{"betrieblich": ["Punkt 1", "Punkt 2"], "berufsschule": ["Thema 1", "Thema 2"]}}

--- ANONYMISIERTE EINZELAUFGABEN DIESER WOCHE ---
{tasks_text}
{prev_section}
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
        encoding="utf-8",
        errors="replace",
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
        strip_subject_prefix=True,
    )

    if not betr_lines:
        raise ValueError("agy lieferte eine leere Liste fuer 'betrieblich'.")

    return betr_lines, sch_lines
