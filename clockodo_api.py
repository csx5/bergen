#!/usr/bin/env python3
"""
Rein lesender Clockodo-API-Client (ausschliesslich HTTP GET).

Sicherheitsgarantien:
- Nur ein einziger HTTP-GET-Aufruf gegen eine feste Allowlist von Read-Only-Endpunkten.
- Kein POST, PUT, PATCH oder DELETE irgendwo in diesem Modul.
- allow_redirects=False und verify=True verhindern API-Key-Abfluss bei Redirects.
- Zugangsdaten liegen ausserhalb des Projektordners unter ~/.config/berichtsheft/clockodo.env (0600, atomar geschrieben).
- Filtert strikt auf die eigene users_id (keine Kollegen-Eintraege).
- Kundennamen, Projekte und Abteilungen werden lokal im RAM als Sperrliste genutzt,
  niemals gespeichert und niemals an eine KI weitergegeben.
"""

from __future__ import annotations

import datetime as dt
import getpass
import os
import re
import secrets
import stat
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, Optional
from zoneinfo import ZoneInfo

import requests

from clockodo_ocr import DayReport, TimeEntry, _clean_orphaned_prepositions, _sanitize_task_text


def _default_config_dir() -> Path:
    """Gibt das benutzerspezifische Konfigurationsverzeichnis zurueck (Linux/macOS & Windows)."""
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        if appdata:
            return Path(appdata) / "berichtsheft"
    return Path.home() / ".config" / "berichtsheft"


CONFIG_DIR = _default_config_dir()
CONFIG_FILE = CONFIG_DIR / "clockodo.env"

CLOCKODO_BASE_URL = "https://my.clockodo.com"
ALLOWED_READ_ONLY_ENDPOINTS = frozenset(
    {
        "/api/v4/users/me",
        "/api/v2/users",
        "/api/v2/entries",
        "/api/v3/customers",
    }
)
LOCAL_TZ = ZoneInfo("Europe/Berlin")

PLACEHOLDER_EMAILS = frozenset({"deine.clockodo@email.de", "deine.firmen@email.de"})
PLACEHOLDER_KEYS = frozenset({"dein_api_key_hier"})

# Kurze IT-Kuerzel (2-3 Zeichen) und allgemeine deutsche/IT-Woerter, die nicht aus Tickettexten
# geloescht werden duerfen, selbst wenn sie in einem Firmennamen vorkommen.
SHORT_IT_SAFE_WORDS = frozenset(
    {
        "vpn", "nas", "lan", "wan", "dns", "sql", "cpu", "gpu", "ram", "ssd", "hdd",
        "pdf", "usb", "app", "apps", "web", "mac", "win", "rdp", "gpo", "ssh", "ssl", "tls",
        "tcp", "udp", "ntp", "smb", "ftp", "iso", "api", "url", "cli", "gui", "erp",
        "crm", "dms", "pxe", "ups", "usv", "sim", "pin", "tan", "doc", "xls", "ppt",
        "csv", "xml", "log", "key", "bat", "cmd", "exe", "msi", "apk", "ios", "dev",
        "pro", "net", "com", "org", "neu", "alt", "tag", "uhr", "bwl", "ihk", "it",
        "ad", "ip", "ips", "pc", "pcs", "nb", "ws", "dc", "hv", "ap", "sw", "fw",
        "vm", "vms", "id", "ids", "box", "hub", "pos", "esx", "srv", "sys", "bak",
        "dr", "st", "ev", "ag", "kg", "ug", "co", "ek", "mb", "gb", "tb",
        "aus", "ein", "vor", "weg", "gut", "rot", "bau", "hof", "ort", "art", "top",
        "eco", "bio", "max", "min", "mini", "home", "its", "ads",
    }
)

GENERIC_SAFE_WORDS = frozenset(
    {
        "gmbh", "gbr", "ug", "ag", "kg", "ohg", "mbh", "co", "ev", "inc", "ltd", "ek",
        "und", "der", "die", "das", "den", "dem", "des", "fuer", "für", "mit", "von",
        "vom", "bei", "beim", "aus", "zum", "zur", "auf", "am", "im", "in", "an",
        "it", "support", "wartung", "service", "technik", "system", "systeme", "server",
        "netzwerk", "software", "hardware", "computer", "rechner", "laptop", "office",
        "cloud", "mail", "outlook", "backup", "lizenz", "lizenzen", "update", "updates",
        "einrichtung", "projekt", "projekte", "intern", "interne", "arbeitszeit",
        "kunden", "kunde", "verwaltung", "empfang", "lager", "buero", "büro", "praxis",
        "schule", "kita", "kitas", "haus", "team", "gruppe", "partner", "management",
        "consulting", "solutions", "digital", "online", "data", "daten", "security",
        "sicherheit", "schutz", "monitoring", "ausbildung", "techniker", "monatliche",
        "woechentliche", "wöchentliche", "neue", "neuer", "neues", "allgemein",
        "sonstige", "arbeit", "werk", "werke", "bau", "handel", "vertrieb", "logistik",
        "produktion", "fertigung", "dienst", "dienste", "zentrum", "institut", "verein",
        "stiftung", "gemeinde", "stadt", "drucker", "druck", "scanner", "router",
        "switch", "firewall", "kabel", "monitor", "monitore", "bildschirm", "windows",
        "linux", "teams", "sharepoint", "onedrive", "exchange", "wlan", "telefon",
        "passwort", "postfach", "postfaecher", "postfächer", "ordner", "laufwerk",
        "arbeitsplatz", "geraet", "gerät", "geraete", "geräte", "benutzer", "konto",
        "konten", "zugriff", "programm", "anwendung", "datei", "dateien", "speicher",
        "festplatte", "tastatur", "maus", "docking", "netzteil", "akku", "batterie",
        "treiber", "etiketten", "portal", "zugang", "werkzeuge", "werkzeug", "info",
    }
) | SHORT_IT_SAFE_WORDS


@dataclass(frozen=True)
class ClockodoCredentials:
    email: str
    api_key: str


def _strip_matching_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _parse_env_file(path: Path) -> dict[str, str]:
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = _strip_matching_quotes(v)
    return values


def load_credentials(config_path: Path = CONFIG_FILE) -> Optional[ClockodoCredentials]:
    """Laedt Clockodo-E-Mail und API-Key aus ~/.config/berichtsheft/clockodo.env."""
    env = _parse_env_file(config_path)
    email = env.get("CLOCKODO_EMAIL", "").strip()
    api_key = env.get("CLOCKODO_API_KEY", "").strip()

    if not email or not api_key:
        return None
    if email.lower() in PLACEHOLDER_EMAILS or api_key in PLACEHOLDER_KEYS:
        return None
    return ClockodoCredentials(email=email, api_key=api_key)


def _write_private_file(path: Path, content: str) -> None:
    """Schreibt eine Datei atomar mit Rechten 0600 ueber eine exklusive Temp-Datei."""
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, stat.S_IRWXU)

    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{secrets.token_hex(6)}.tmp"
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, stat.S_IRUSR | stat.S_IWUSR)
        os.replace(str(tmp_path), str(path))
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def ensure_config_template(config_path: Path = CONFIG_FILE) -> Path:
    """Legt Ordner (0700) und eine leere Vorlage (0600) an, falls noch nicht vorhanden."""
    config_path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(config_path.parent, stat.S_IRWXU)
    if not config_path.exists():
        content = (
            "# Clockodo Zugangsdaten (nur fuer lokalen Read-Only GET-Abruf)\n"
            "CLOCKODO_EMAIL=\n"
            "CLOCKODO_API_KEY=\n"
        )
        _write_private_file(config_path, content)
    else:
        os.chmod(config_path, stat.S_IRUSR | stat.S_IWUSR)
    return config_path


def save_credentials(email: str, api_key: str, config_path: Path = CONFIG_FILE) -> Path:
    """Speichert Zugangsdaten lokal atomar mit strikten Rechten (0700 Ordner, 0600 Datei)."""
    clean_email = email.strip()
    clean_key = api_key.strip()
    if any(c in clean_email or c in clean_key for c in ("\n", "\r")):
        raise ValueError("Ungueltige Zugangsdaten: Zeilenumbrueche sind nicht erlaubt.")
    content = (
        "# Clockodo Zugangsdaten (nur fuer lokalen Read-Only GET-Abruf)\n"
        f"CLOCKODO_EMAIL={clean_email}\n"
        f"CLOCKODO_API_KEY={clean_key}\n"
    )
    _write_private_file(config_path, content)
    return config_path


def _api_get(
    endpoint: str,
    creds: ClockodoCredentials,
    params: Optional[dict[str, str | int]] = None,
    timeout: int = 20,
    max_retries: int = 2,
) -> dict:
    """
    Zentrale und EINZIGE HTTP-Funktion in diesem Modul.
    Erlaubt ausschliesslich HTTP GET (ohne Redirects) auf freigegebene Read-Only-Endpunkte.
    """
    if endpoint not in ALLOWED_READ_ONLY_ENDPOINTS:
        raise ValueError(f"Blockiert: Endpunkt {endpoint!r} ist nicht in der Read-Only-Allowlist.")

    headers = {
        "X-ClockodoApiUser": creds.email,
        "X-ClockodoApiKey": creds.api_key,
        "X-Clockodo-External-Application": f"BerichtsheftLocal;{creds.email}",
        "Accept": "application/json",
    }

    url = f"{CLOCKODO_BASE_URL}{endpoint}"
    last_exc: Optional[Exception] = None

    for attempt in range(max_retries + 1):
        try:
            resp = requests.get(
                url,
                headers=headers,
                params=params or {},
                timeout=timeout,
                allow_redirects=False,
                verify=True,
            )
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            if attempt < max_retries:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise RuntimeError(f"Clockodo-API nicht erreichbar ({type(exc).__name__}).") from exc

        if 300 <= resp.status_code < 400:
            raise RuntimeError(
                f"Clockodo-API lieferte unerwarteten Redirect (HTTP {resp.status_code}) — aus Sicherheitsgruenden blockiert."
            )
        if resp.status_code == 401:
            raise RuntimeError(
                "Clockodo-Anmeldung fehlgeschlagen (HTTP 401). Bitte E-Mail und API-Key in "
                f"{CONFIG_FILE} pruefen."
            )
        if resp.status_code == 403:
            raise RuntimeError("Clockodo hat den Zugriff verweigert (HTTP 403). API-Zugriff im Account aktiv?")
        if resp.status_code in {429, 502, 503, 504} and attempt < max_retries:
            retry_after = resp.headers.get("Retry-After", "")
            wait_s = min(5.0, float(retry_after)) if retry_after.isdigit() else 1.5 * (attempt + 1)
            time.sleep(wait_s)
            continue

        resp.raise_for_status()
        try:
            data = resp.json()
        except ValueError as exc:
            raise RuntimeError(f"Clockodo-API lieferte kein gueltiges JSON fuer {endpoint}.") from exc
        if not isinstance(data, dict):
            raise RuntimeError(f"Clockodo-API lieferte unerwartetes Antwortformat ({type(data).__name__}).")
        return data

    raise RuntimeError(f"Clockodo-API-Abruf fehlgeschlagen: {last_exc}")


def _safe_int(val) -> Optional[int]:
    if val is None or isinstance(val, bool):
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def get_own_user_id(creds: ClockodoCredentials) -> int:
    """Ermittelt die eigene Clockodo-Benutzer-ID (rein lesend)."""
    try:
        data = _api_get("/api/v4/users/me", creds)
        for container_key in ("data", "user"):
            obj = data.get(container_key)
            if isinstance(obj, dict):
                uid = _safe_int(obj.get("id"))
                if uid is not None:
                    return uid
        uid = _safe_int(data.get("id"))
        if uid is not None:
            return uid
    except requests.HTTPError:
        pass

    data = _api_get("/api/v2/users", creds)
    users = data.get("users", [])
    target_email = creds.email.lower()
    for user in users:
        if str(user.get("email", "")).lower() == target_email:
            uid = _safe_int(user.get("id"))
            if uid is not None:
                return uid

    raise RuntimeError("Eigene Clockodo-Benutzer-ID konnte nicht ermittelt werden.")


def _parse_utc_to_local(ts_str: str) -> Optional[dt.datetime]:
    if not ts_str:
        return None
    try:
        cleaned = ts_str.replace("Z", "+00:00")
        parsed = dt.datetime.fromisoformat(cleaned)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(LOCAL_TZ)
    except ValueError:
        return None


# Erlaubte neutrale Leistungskategorien (rein generisch, niemals rohe Abteilungs-/Kundennamen)
NEUTRAL_CATEGORY_KEYWORDS: tuple[tuple[str, str], ...] = (
    ("wartung", "Wartung"),
    ("support", "Support"),
    ("einrichtung", "Einrichtung"),
    ("installation", "Einrichtung"),
    ("projekt", "Projekt"),
    ("netzwerk", "Netzwerk"),
    ("beratung", "Beratung"),
    ("schulung", "Schulung"),
    ("dokumentation", "Dokumentation"),
)


def _extract_neutral_category(service_name: str) -> str:
    """Mappt services_name auf ein harmloses Standard-Kategorie-Tag (nie rohen Text uebernehmen)."""
    low = str(service_name or "").lower()
    for needle, label in NEUTRAL_CATEGORY_KEYWORDS:
        if needle in low:
            return label
    return ""


def _is_internal_entry(entry: dict) -> bool:
    """Erkennt interne Arbeitszeit anhand von Service-Name oder Beschreibung."""
    service_name = str(entry.get("services_name") or "").lower()
    text = str(entry.get("text") or "").lower()
    for haystack in (service_name, text):
        if "interne arbeitszeit" in haystack or "nicht am kunden" in haystack:
            return True
    return False


def _umlaut_variants(term: str) -> set[str]:
    """Erzeugt einfache Umlaut-/ASCII-Varianten (z. B. Mueller <-> Müller) fuer den Scrubber."""
    variants = {term}
    # Umlaut -> ASCII
    to_ascii = (
        term.replace("Ä", "Ae").replace("Ö", "Oe").replace("Ü", "Ue")
        .replace("ä", "ae").replace("ö", "oe").replace("ü", "ue").replace("ß", "ss")
    )
    variants.add(to_ascii)
    # Einfache Rueckrichtung fuer typische deutsche Namen (ae/oe/ue -> ä/ö/ü)
    for src, dst in (("ae", "ä"), ("oe", "ö"), ("ue", "ü"), ("Ae", "Ä"), ("Oe", "Ö"), ("Ue", "Ü")):
        if src in term:
            variants.add(term.replace(src, dst))
    return {v for v in variants if len(v) >= 3}


def build_customer_blocklist(
    raw_names: Iterable[str],
    global_names: Optional[Iterable[str]] = None,
) -> list[str]:
    """
    Erzeugt eine lokale Sperrliste (nur im RAM) aus Firmen-/Kundennamen:
    - Fuer Kunden der aktuellen Woche (`raw_names`): volle Phrasen + eindeutige Teilwoerter
      (inkl. Bindestrich-Teile, 3-Buchstaben-Kuerzel exkl. IT-Woerter, Umlaut-Varianten).
    - Fuer die globale Firmen-Kundenliste (`global_names`, hunderte unbeteiligte Kunden):
      nur volle Phrasen (>= 5 Zeichen) bzw. lange eindeutige Eigennamen (>= 6 Zeichen),
      damit kurze/generische Woerter aus fremden Firmen keine normalen Ticketwoerter zerschneiden.
    """
    terms: set[str] = set()

    def _add_from(names: Iterable[str], min_token_len: int, min_seg_len: int) -> None:
        for raw in names:
            name = str(raw or "").strip()
            if not name:
                continue
            coarse_segments = [seg.strip() for seg in re.split(r"[|/\(\)]+", name) if seg.strip()]
            for seg in coarse_segments:
                tokens = re.findall(r"[A-Za-zÄÖÜäöüß0-9&]{2,}", seg)
                significant = [
                    w for w in tokens
                    if len(w) >= min_token_len and w.lower() not in GENERIC_SAFE_WORDS and not w.isdigit()
                ]
                if significant:
                    if len(seg) >= min_seg_len:
                        terms.update(_umlaut_variants(seg))
                    for w in significant:
                        terms.update(_umlaut_variants(w))

    _add_from(raw_names, min_token_len=3, min_seg_len=3)
    if global_names is not None:
        _add_from(global_names, min_token_len=6, min_seg_len=5)

    return sorted(terms, key=len, reverse=True)


def scrub_customer_terms(text: str, blocklist: Iterable[str]) -> str:
    """
    Entfernt alle Kundennamen aus der lokalen Sperrliste deterministisch aus einem Text
    (inkl. Praepositionen davor und optionalem Genitiv-s). Kurze Begriffe (<= 4 Zeichen)
    matchen nicht innerhalb von Bindestrich-Komposita wie 'Mini-PCs' oder 'Home-Office'.
    """
    cleaned = text
    prep_pattern = r"(?:bei|beim|fuer|für|von|vom|an|am|in|im|mit|zu|zum|zur|ueber|über|durch)"
    for term in blocklist:
        escaped = re.escape(term)
        left_b = r"(?<![\w-])" if len(term) <= 4 else r"(?<!\w)"
        right_b = r"(?![\w-])" if len(term) <= 4 else r"(?!\w)"
        cleaned = re.sub(
            rf"(?<!\w){prep_pattern}\s+(?:der\s+|dem\s+|den\s+|firma\s+)?{escaped}(?:'?s)?{right_b}",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )
        cleaned = re.sub(
            rf"{left_b}{escaped}(?:'?s)?{right_b}",
            "",
            cleaned,
            flags=re.IGNORECASE,
        )

    cleaned = _clean_orphaned_prepositions(cleaned)
    cleaned = re.sub(r"\s*[-–—:/]+\s*$", "", cleaned)
    cleaned = re.sub(r"^\s*[-–—:/]+\s*", "", cleaned)
    return re.sub(r"\s{2,}", " ", cleaned).strip(" ,;:-–—")


def _fetch_all_customer_names(creds: ClockodoCredentials) -> list[str]:
    """
    Optionaler rein lesender Abruf aller Kundennamen (GET /api/v3/customers),
    ausschliesslich fuer die lokale Sperrliste im RAM (wird nie gespeichert oder gesendet).
    """
    names: list[str] = []
    page = 1
    max_pages = 15
    try:
        while True:
            data = _api_get("/api/v3/customers", creds, params={"page": page})
            items = data.get("data") or data.get("customers") or []
            for c in items:
                n = str(c.get("name") or "").strip()
                if n:
                    names.append(n)
            paging = data.get("paging") or {}
            count_pages = _safe_int(paging.get("count_pages")) or 1
            if page >= count_pages or not items:
                break
            if page >= max_pages:
                print(
                    f"Warnung: Globale Kundenliste nach {max_pages} Seiten gekappt ({len(names)} Kunden geladen).",
                    file=sys.stderr,
                )
                break
            page += 1
    except Exception as exc:
        print(
            f"Warnung: Globale Clockodo-Kundenliste (/api/v3/customers) nicht vollstaendig ladbar ({exc}). "
            "Nutze Kundennamen aus den Wocheneintraegen als Fallback.",
            file=sys.stderr,
        )
    return names


def _merged_interval_seconds(intervals: list[tuple[dt.datetime, dt.datetime]]) -> int:
    """
    Verschmilzt ueberlappende [Start, Ende]-Intervalle in UTC, damit weder Ueberlappungen
    noch Sommer-/Winterzeitumstellungen (DST) zu falschen Dauern fuehren.
    """
    if not intervals:
        return 0
    utc_intervals = [
        (
            s.astimezone(dt.timezone.utc) if s.tzinfo else s.replace(tzinfo=dt.timezone.utc),
            e.astimezone(dt.timezone.utc) if e.tzinfo else e.replace(tzinfo=dt.timezone.utc),
        )
        for s, e in intervals
        if e > s
    ]
    if not utc_intervals:
        return 0
    utc_intervals.sort(key=lambda pair: pair[0])
    merged_start, merged_end = utc_intervals[0]
    total_sec = 0
    for s, e in utc_intervals[1:]:
        if s <= merged_end:
            if e > merged_end:
                merged_end = e
        else:
            total_sec += int((merged_end - merged_start).total_seconds())
            merged_start, merged_end = s, e
    total_sec += int((merged_end - merged_start).total_seconds())
    return total_sec


def fetch_week_reports(
    week_monday: dt.date,
    creds: ClockodoCredentials,
    sanitize: bool = True,
    return_blocklist: bool = False,
    my_user_id: Optional[int] = None,
    all_customer_names: Optional[list[str]] = None,
) -> list[DayReport] | tuple[list[DayReport], list[str]]:
    """
    Laedt alle eigenen Clockodo-Eintraege der Kalenderwoche (Montag..Sonntag)
    rein lesend per GET und gibt datenschutzgefilterte DayReport-Objekte zurueck.
    """
    if my_user_id is None:
        my_user_id = get_own_user_id(creds)

    start_local = dt.datetime.combine(week_monday, dt.time(0, 0, 0), tzinfo=LOCAL_TZ)
    end_local = dt.datetime.combine(week_monday + dt.timedelta(days=7), dt.time(0, 0, 0), tzinfo=LOCAL_TZ)
    time_since_utc = start_local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    time_until_utc = end_local.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    raw_entries: list[dict] = []
    page = 1
    max_pages = 20
    while True:
        payload = _api_get(
            "/api/v2/entries",
            creds,
            params={
                "time_since": time_since_utc,
                "time_until": time_until_utc,
                "filter[users_id]": my_user_id,
                "enhanced_list": 1,
                "page": page,
            },
        )
        batch = payload.get("entries") or []
        raw_entries.extend(batch)

        paging = payload.get("paging") or {}
        count_pages = _safe_int(paging.get("count_pages")) or 1
        if page >= count_pages or not batch:
            break
        if page >= max_pages:
            print(
                f"Warnung: Clockodo-Eintraege nach {max_pages} Seiten gekappt ({len(raw_entries)} Eintraege).",
                file=sys.stderr,
            )
            break
        page += 1

    # Lokale Kunden-Sperrliste im RAM aufbauen (Wochenkunden aggressiv, globale Kunden konservativ)
    week_customer_names: list[str] = []
    global_customer_names: list[str] = []
    if sanitize:
        for entry in raw_entries:
            for field in ("customers_name", "projects_name", "subprojects_name"):
                val = str(entry.get(field) or "").strip()
                if val:
                    week_customer_names.append(val)
        if all_customer_names is not None:
            global_customer_names = list(all_customer_names)
        else:
            global_customer_names = _fetch_all_customer_names(creds)
    customer_blocklist = (
        build_customer_blocklist(week_customer_names, global_names=global_customer_names)
        if sanitize
        else []
    )

    # Nach lokalem Datum gruppieren (strikter Filter auf eigene users_id & Zielwoche)
    week_sunday = week_monday + dt.timedelta(days=6)
    by_day: dict[str, dict] = {}
    for entry in raw_entries:
        entry_uid = _safe_int(entry.get("users_id"))
        if entry_uid != my_user_id:
            continue

        dur_sec = _safe_int(entry.get("duration"))
        if dur_sec is None or dur_sec <= 0:
            # Noch laufende Stoppuhr oder 0-Sekunden-Eintrag ignorieren
            continue

        start_dt = _parse_utc_to_local(str(entry.get("time_since") or ""))
        end_dt = _parse_utc_to_local(str(entry.get("time_until") or ""))
        if start_dt is None:
            continue
        if not (week_monday <= start_dt.date() <= week_sunday):
            continue

        day_iso = start_dt.date().isoformat()
        bucket = by_day.setdefault(
            day_iso,
            {
                "entries": [],
                "intervals": [],
                "fallback_seconds": 0,
                "ticket_seconds": 0,
                "skipped_internal": 0,
            },
        )
        if end_dt is not None and end_dt.astimezone(dt.timezone.utc) > start_dt.astimezone(dt.timezone.utc):
            bucket["intervals"].append(
                (start_dt.astimezone(dt.timezone.utc), end_dt.astimezone(dt.timezone.utc))
            )
        else:
            bucket["fallback_seconds"] += dur_sec

        # Interne Arbeitszeit zaehlt fuer die Tageszeit, wird aber NICHT als Text uebernommen
        if _is_internal_entry(entry):
            bucket["skipped_internal"] += 1
            continue

        # Ausschliesslich das Beschreibungsfeld 'text' nutzen (nie customers_name / services_name)
        raw_text = str(entry.get("text") or "").strip()
        if not raw_text:
            continue

        task = raw_text
        if sanitize:
            task = _sanitize_task_text(task)
            task = scrub_customer_terms(task, customer_blocklist)
        if not task:
            continue

        mins = max(1, round(dur_sec / 60))
        time_range = ""
        if end_dt is not None:
            time_range = f"{start_dt.strftime('%H:%M')} - {end_dt.strftime('%H:%M')}"

        bucket["ticket_seconds"] += dur_sec
        bucket["entries"].append(
            TimeEntry(
                task=task,
                minutes=mins,
                duration_str=f"{mins // 60}:{mins % 60:02d} h",
                time_range=time_range,
                category=_extract_neutral_category(str(entry.get("services_name") or "")),
            )
        )

    reports: list[DayReport] = []
    for day_iso in sorted(by_day.keys()):
        b = by_day[day_iso]
        total_sec = _merged_interval_seconds(b["intervals"]) + b["fallback_seconds"]
        reports.append(
            DayReport(
                source_file="clockodo-api",
                date=day_iso,
                entries=b["entries"],
                ticket_minutes=round(b["ticket_seconds"] / 60),
                day_total_minutes=round(total_sec / 60),
                skipped_internal=b["skipped_internal"],
            )
        )
    if return_blocklist:
        return reports, customer_blocklist
    return reports


def interactive_setup(config_path: Path = CONFIG_FILE) -> None:
    """Interaktives Setup fuer ~/.config/berichtsheft/clockodo.env (ohne Shell-History)."""
    print(f"Clockodo API Setup (rein lesend, speichert unter {config_path} mit Rechten 600)\n")
    existing = _parse_env_file(config_path)
    default_email = existing.get("CLOCKODO_EMAIL", "")
    prompt_email = f"Clockodo E-Mail [{default_email}]: " if default_email else "Clockodo E-Mail: "
    email = input(prompt_email).strip() or default_email
    if not email:
        raise SystemExit("Abgebrochen: Keine E-Mail angegeben.")

    api_key = getpass.getpass("Clockodo API-Key (Eingabe bleibt unsichtbar): ").strip()
    if not api_key:
        raise SystemExit("Abgebrochen: Kein API-Key angegeben.")

    save_credentials(email, api_key, config_path=config_path)
    print(f"Gespeichert unter {config_path} (chmod 600).")

    print("Pruefe Read-Only-Verbindung (GET /api/v4/users/me)...")
    creds = ClockodoCredentials(email=email, api_key=api_key)
    user_id = get_own_user_id(creds)
    print(f"Verbindung erfolgreich! Deine Clockodo User-ID: {user_id} (rein lesend verifiziert).")
