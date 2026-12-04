#!/usr/bin/env python3
"""
Umfassende Sicherheits-, Datenschutz- und Funktionstests fuer alle Module des Berichtsheft-Generators.
Verwendet ausschliesslich rein fiktive Testdaten (keine echten Kundendaten).
"""

from __future__ import annotations

import ast
import datetime as dt
import io
import os
import stat
import sys
import tempfile
import zipfile
from pathlib import Path
from unittest.mock import MagicMock, patch
from zoneinfo import ZoneInfo

import pymupdf

PROJECT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_DIR))

import berichtsheft  # noqa: E402
import clockodo_api  # noqa: E402
import clockodo_ocr  # noqa: E402
import llm_writer  # noqa: E402
import pdf_filler  # noqa: E402
import school_loader  # noqa: E402


def test_01_ast_read_only_and_no_redirects() -> None:
    src = (PROJECT_DIR / "clockodo_api.py").read_text(encoding="utf-8")
    tree = ast.parse(src)

    # Keine anderen HTTP-/Subprocess-Module in clockodo_api.py erlaubt
    forbidden_imports = {"urllib", "http", "httpx", "aiohttp", "subprocess", "socket"}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_imports, f"Verbotener Import: {alias.name}"
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_imports, f"Verbotener Import: {node.module}"

    forbidden_methods = {"post", "put", "patch", "delete", "request", "Session"}
    http_calls = []
    saw_allow_redirects_false = False
    saw_verify_true = False
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id == "requests":
                http_calls.append(node.func.attr)
                assert node.func.attr not in forbidden_methods, f"Verbotene HTTP-Methode: {node.func.attr}"
                for kw in node.keywords:
                    if kw.arg == "allow_redirects" and isinstance(kw.value, ast.Constant) and kw.value.value is False:
                        saw_allow_redirects_false = True
                    if kw.arg == "verify" and isinstance(kw.value, ast.Constant) and kw.value.value is True:
                        saw_verify_true = True

    assert http_calls == ["get"], f"Erwartet nur ['get'], gefunden: {http_calls}"
    assert saw_allow_redirects_false, "allow_redirects=False fehlt in requests.get()"
    assert saw_verify_true, "verify=True fehlt in requests.get()"
    print("[PASS] 01. AST-Audit: nur ein requests.get(allow_redirects=False, verify=True), keine fremden HTTP-Module")


def test_02_allowlist_and_redirect_blocking() -> None:
    creds = clockodo_api.ClockodoCredentials("azubi@example.com", "dummy_key")
    for bad in ("/api/v2/entries/123", "/api/v2/clock", "/api/v2/users/42", "/api/v2/customers"):
        try:
            clockodo_api._api_get(bad, creds)
            raise AssertionError(f"Endpunkt haette blockiert werden muessen: {bad}")
        except ValueError as exc:
            assert "Blockiert" in str(exc)

    # Redirect (302) muss hart geblockt werden
    fake_resp = MagicMock()
    fake_resp.status_code = 302
    with patch("clockodo_api.requests.get", return_value=fake_resp):
        try:
            clockodo_api._api_get("/api/v4/users/me", creds)
            raise AssertionError("HTTP 302 Redirect haette blockiert werden muessen")
        except RuntimeError as exc:
            assert "Redirect" in str(exc)

    # Ungueltiges JSON muss sauber abgefangen werden
    bad_json_resp = MagicMock()
    bad_json_resp.status_code = 200
    bad_json_resp.raise_for_status.return_value = None
    bad_json_resp.json.side_effect = ValueError("No JSON")
    with patch("clockodo_api.requests.get", return_value=bad_json_resp):
        try:
            clockodo_api._api_get("/api/v4/users/me", creds)
            raise AssertionError("Ungueltiges JSON haette RuntimeError werfen muessen")
        except RuntimeError as exc:
            assert "JSON" in str(exc)

    print("[PASS] 02. Allowlist, Redirect-Blockade (302) und JSON-Validierung funktionieren")


def test_03_config_atomic_permissions_and_injection_guard() -> None:
    with tempfile.TemporaryDirectory() as td:
        cfg = Path(td) / "sub" / "clockodo.env"
        clockodo_api.ensure_config_template(cfg)
        assert clockodo_api.load_credentials(cfg) is None
        assert cfg.is_file() and cfg.parent.is_dir()
        if os.name != "nt":
            assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o600
            assert stat.S_IMODE(os.stat(cfg.parent).st_mode) == 0o700

        # Zeilenumbruch-Injection muss abgelehnt werden
        try:
            clockodo_api.save_credentials("azubi@example.com\nEVIL=1", "key", cfg)
            raise AssertionError("Zeilenumbruch in Credentials haette ValueError werfen muessen")
        except ValueError:
            pass

        clockodo_api.save_credentials("azubi@example.com", "secret_key_123", cfg)
        if os.name != "nt":
            assert stat.S_IMODE(os.stat(cfg).st_mode) == 0o600
        loaded = clockodo_api.load_credentials(cfg)
        assert loaded == clockodo_api.ClockodoCredentials("azubi@example.com", "secret_key_123")
    print("[PASS] 03. Atomares Schreiben (0700/0600 unter POSIX), Injection-Schutz & Config-Laden bestanden")


def test_04_fetch_week_reports_privacy_pagination_and_users() -> None:
    creds = clockodo_api.ClockodoCredentials("azubi@example.com", "dummy_key")
    fake_pages = {
        1: {
            "paging": {"current_page": 1, "count_pages": 2},
            "entries": [
                {
                    "users_id": 42,
                    "customers_name": "Alpha Beispiel GmbH",
                    "projects_name": "Nordprojekt",
                    "services_name": "Support (Techniker in Ausbildung)",
                    "text": "#12345 Outlook Synchronisierungsprobleme Frau Anna Muster an pc990001",
                    "time_since": "2026-09-15T06:00:00Z",
                    "time_until": "2026-09-15T07:00:00Z",
                    "duration": 3600,
                },
                {
                    "users_id": 42,
                    "customers_name": "Eigene Firma GbR",
                    "services_name": "interne Arbeitszeit (nicht am Kunden)",
                    "text": "",
                    "time_since": "2026-09-15T07:00:00Z",
                    "time_until": "2026-09-15T14:00:00Z",
                    "duration": 25200,
                },
                {
                    "users_id": 99,
                    "customers_name": "Kollegenkunde AG",
                    "services_name": "Support",
                    "text": "#99999 Kollegen-Aufgabe darf nie erscheinen",
                    "time_since": "2026-09-15T08:00:00Z",
                    "time_until": "2026-09-15T10:00:00Z",
                    "duration": 7200,
                },
                {
                    "users_id": 42,
                    "customers_name": "Beta GmbH",
                    "services_name": "Support",
                    "text": "#11111 Laufende Stoppuhr",
                    "time_since": "2026-09-15T14:00:00Z",
                    "time_until": None,
                    "duration": None,
                },
                {
                    "users_id": 42,
                    "customers_name": "Vorwoche GmbH",
                    "services_name": "Support",
                    "text": "#12345 Vorwoche",
                    "time_since": "2026-09-13T21:30:00Z",
                    "time_until": "2026-09-13T21:59:00Z",
                    "duration": 1740,
                },
            ],
        },
        2: {
            "paging": {"current_page": 2, "count_pages": 2},
            "entries": [
                {
                    "users_id": "42",  # String-ID muss auch sicher erkannt werden
                    "customers_name": "Gamma GmbH",
                    "services_name": "Wartung",
                    "text": "#12346 NAS001 nicht erreichbar",
                    "time_since": "2026-09-16T07:00:00Z",
                    "time_until": "2026-09-16T08:00:00Z",
                    "duration": 3600,
                },
            ],
        },
    }

    def fake_api_get(endpoint, _creds, params=None, timeout=20, max_retries=2):
        if endpoint == "/api/v4/users/me":
            return {"data": {"id": 42}}
        if endpoint == "/api/v3/customers":
            return {"data": [{"name": "Alpha Beispiel GmbH"}], "paging": {"count_pages": 1}}
        if endpoint == "/api/v2/entries":
            assert params["filter[users_id]"] == 42
            return fake_pages[params["page"]]
        raise AssertionError(f"Unerwarteter Endpunkt: {endpoint}")

    with patch.object(clockodo_api, "_api_get", side_effect=fake_api_get):
        reports = clockodo_api.fetch_week_reports(dt.date(2026, 9, 14), creds)

    assert len(reports) == 2
    d1, d2 = reports
    assert d1.date == "2026-09-15"
    assert d1.day_total_minutes == 480
    assert d1.ticket_minutes == 60
    assert d1.skipped_internal == 1
    assert len(d1.entries) == 1
    assert "Anna" not in d1.entries[0].task and "Muster" not in d1.entries[0].task
    assert "pc990001" not in d1.entries[0].task
    assert d2.date == "2026-09-16" and d2.entries[0].task == "NAS-System nicht erreichbar"
    print("[PASS] 04. User-Filter, Pagination, interne Stunden, Stoppuhr & Wochengrenzen bestanden")


def test_05_advanced_scrubber_short_names_umlauts_genitive_pii() -> None:
    blocklist = clockodo_api.build_customer_blocklist(
        [
            "ABC GmbH",
            "Dr. Ott Praxis",
            "Schulze-Meier Technik GmbH",
            "Müller Druckservice GmbH",
            "Nordlicht Systemhaus",
        ]
    )
    # 3-Buchstaben-Kunde + Genitiv + Bindestrich-Teilname + Umlaut-Variante
    s1 = clockodo_api.scrub_customer_terms("Wartung bei ABC und Otts Drucker eingerichtet", blocklist)
    assert "abc" not in s1.lower() and "ott" not in s1.lower(), f"Leak s1: {s1}"
    assert "Drucker" in s1, f"IT-Wort Drucker wurde faelschlich geloescht: {s1}"

    s2 = clockodo_api.scrub_customer_terms("Anfragen von Meier bearbeitet bei Mueller", blocklist)
    assert "meier" not in s2.lower() and "mueller" not in s2.lower(), f"Leak s2: {s2}"
    assert "von bearbeitet" not in s2.lower(), f"Verwaiste Praeposition in s2: {s2}"

    # Multi-Wort-Anreden, E-Mail, Telefon, UNC-Pfad, interne IP, Asset-Code
    s3 = clockodo_ocr._sanitize_task_text(
        "#12345 Hilfe fuer Herr Dr. Max Beispiel (max@beispiel.de, 0123/456789) "
        r"an \\srv-kunde\daten 192.168.10.20 (prod02) [Gruppe 2]"
    )
    for leaked in ("Max", "Beispiel", "beispiel.de", "0123", "srv-kunde", "192.168", "prod02", "Gruppe 2", "#12345"):
        assert leaked not in s3, f"PII-Leak ({leaked}) in s3: {s3}"
    # Globaler 3-Buchstaben-Kunde ("PCS GmbH") darf "Mini-PCs" NICHT zerstoeren!
    bl_global = clockodo_api.build_customer_blocklist(["Alpha GmbH"], global_names=["PCS GmbH", "Bauer Nord"])
    s4 = clockodo_api.scrub_customer_terms("Austausch eines Mini-PCs bei Alpha GmbH", bl_global)
    assert "Mini-PCs" in s4 and "Alpha" not in s4, f"Mini-PCs beschaedigt in s4: {s4}"
    print("[PASS] 05. Erweiterter Scrubber (3-Buchstaben, Bindestrich, Umlaut, Genitiv, E-Mail, UNC, Mini-PCs) bestanden")


def test_06_dst_safe_utc_interval_merging() -> None:
    berlin = ZoneInfo("Europe/Berlin")
    # Herbst-Zeitumstellung 2026-10-25: 01:30 CEST (UTC 23:30) bis 03:30 CET (UTC 02:30) = 3 echte Stunden (10800s)
    t_start = dt.datetime(2026, 10, 25, 1, 30, tzinfo=berlin, fold=0)
    t_end = dt.datetime(2026, 10, 25, 3, 30, tzinfo=berlin, fold=1)
    assert clockodo_api._merged_interval_seconds([(t_start, t_end)]) == 10800

    # Ueberlappendes 5-Minuten-Intervall darf nicht doppelt zaehlen
    a0 = dt.datetime(2026, 9, 23, 12, 30, tzinfo=dt.timezone.utc)
    a1 = dt.datetime(2026, 9, 23, 14, 0, tzinfo=dt.timezone.utc)
    b0 = dt.datetime(2026, 9, 23, 13, 0, tzinfo=dt.timezone.utc)
    b1 = dt.datetime(2026, 9, 23, 13, 5, tzinfo=dt.timezone.utc)
    assert clockodo_api._merged_interval_seconds([(a0, a1), (b0, b1)]) == 5400
    print("[PASS] 06. UTC-Intervall-Verschmelzung inkl. DST-Zeitumstellung exakt korrekt")


def test_07_school_date_parser_and_pptx_sorting() -> None:
    # Negativtests fuer Kapitelnummern und IPs
    for bad in ("Aufgabe 2.10 Netzwerke", "Lernfeld 5.10", "10.5.3 Routing", "192.168.10.1"):
        assert school_loader._extract_date_from_filename(bad, default_year=2026) is None, f"Fehlmatch bei {bad}"

    # Positivtests inkl. Kapitelnummer vor echtem Datum & Vorjahres-Plausibilitaet
    assert school_loader._extract_date_from_filename("Kapitel 1.2 - 14.09.26", 2026) == dt.date(2026, 9, 14)
    assert school_loader._extract_date_from_filename("Aufgaben 28.09", 2026, fallback_mtime_date=dt.date(2026, 9, 28)) == dt.date(2026, 9, 28)
    # Vorjahresdatei darf nicht als 2026 gematcht werden
    old = school_loader._extract_date_from_filename("Notizen 14.09", 2026, fallback_mtime_date=dt.date(2025, 9, 14))
    assert old == dt.date(2025, 9, 14), f"Vorjahr falsch erkannt: {old}"

    # PPTX numerische Sortierung (slide1, slide2, ..., slide10, slide11)
    with tempfile.TemporaryDirectory() as td:
        pptx_path = Path(td) / "test.pptx"
        with zipfile.ZipFile(pptx_path, "w") as zf:
            for idx in (1, 10, 2, 11, 3):
                zf.writestr(
                    f"ppt/slides/slide{idx}.xml",
                    f'<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                    f'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                    f"<a:t>FOLIE_{idx}</a:t></p:sld>",
                )
        txt = school_loader._read_pptx_text(pptx_path)
        assert txt.splitlines() == ["FOLIE_1", "FOLIE_2", "FOLIE_3", "FOLIE_10", "FOLIE_11"]
    print("[PASS] 07. Schul-Datumsparser (ohne Fehlmatches) & numerische PPTX-Sortierung bestanden")


def test_08_holiday_and_betriebswoche_diagnosis() -> None:
    msg_hol, warn_hol = school_loader.diagnose_missing_school(dt.date(2026, 10, 5), {})
    assert not warn_hol and "Herbstferien" in msg_hol

    msg_ost, warn_ost = school_loader.diagnose_missing_school(dt.date(2026, 3, 30), {})
    assert not warn_ost and "Osterferien" in msg_ost

    # Montag frei, aber 40h an 5 Tagen (z. B. Sa gearbeitet): darf NICHT behaupten "Am Montag gearbeitet"
    msg_full, warn_full = school_loader.diagnose_missing_school(
        dt.date(2026, 9, 21),
        {"2026-09-22": 600, "2026-09-23": 600, "2026-09-24": 600, "2026-09-25": 600},
    )
    assert not warn_full and "Am Montag" not in msg_full

    msg_miss, warn_miss = school_loader.diagnose_missing_school(
        dt.date(2026, 9, 14),
        {"2026-09-15": 480, "2026-09-16": 480, "2026-09-17": 480, "2026-09-18": 480},
    )
    assert warn_miss and "ACHTUNG" in msg_miss
    print("[PASS] 08. RLP-Ferien (inkl. Osterferien 2026), Betriebswoche & Warnung bestanden")


def test_09_json_extraction_and_weighted_aggregation() -> None:
    # Verschachtelte / zusaetzliche Klammern + ANSI + Code-Fence
    raw = "\x1b[32mHinweis {irrelevant}\x1b[0m\n```json\n{\"betrieblich\": [\"Punkt A\"], \"berufsschule\": [\"Thema 1\"]}\n```"
    parsed = llm_writer._extract_json_block(raw)
    assert parsed["betrieblich"] == ["Punkt A"] and parsed["berufsschule"] == ["Thema 1"]

    # Gewichtung aggregiert gleiche Aufgaben und sortiert absteigend nach Minuten
    weighted = llm_writer.aggregate_weighted_tasks(
        [("Outlook-Support", 15), ("Server-Migration", 180), ("outlook-support", 45)]
    )
    assert weighted[0] == "[180 min] Server-Migration"
    assert weighted[1] == "[60 min] Outlook-Support"
    # Qwen3 Payload deaktiviert Thinking-Overhead, begrenzt num_ctx & <think>-Bloecke werden sicher entfernt
    q3_payload = llm_writer._ollama_chat_payload("qwen3:8b", [{"role": "user", "content": "hi"}], 0.2, 512)
    assert q3_payload.get("think") is False
    assert q3_payload["options"].get("num_ctx") == 4096
    g3_payload = llm_writer._ollama_chat_payload("gemma3:4b", [{"role": "user", "content": "hi"}], 0.2, 512)
    assert "think" not in g3_payload

    # Ollama HTTP 500 OOM-Meldung wird lesbar inkl. Modell-Tipp durchgereicht
    fake_oom = MagicMock()
    fake_oom.status_code = 500
    fake_oom.json.return_value = {"error": "model requires more system memory (5.9 GiB) than is available (4.1 GiB)"}
    with patch("llm_writer.requests.post", return_value=fake_oom):
        try:
            llm_writer._ollama_chat_request("http://127.0.0.1:11434/api/chat", q3_payload, timeout=10)
            raise AssertionError("OOM-Fehler haette RuntimeError werfen muessen")
        except RuntimeError as exc:
            assert "gemma3:4b" in str(exc) and "more system memory" in str(exc)

    # Ollama CUDA/PTX-Treiberfehler wechselt automatisch auf CPU-Modus (num_gpu=0)
    fake_cuda = MagicMock()
    fake_cuda.status_code = 500
    fake_cuda.json.return_value = {
        "error": "llama-server process has terminated: exit status 0xc0000409: CUDA error: the provided PTX was compiled with an unsupported toolchain."
    }
    fake_cpu_ok = MagicMock()
    fake_cpu_ok.status_code = 200
    fake_cpu_ok.json.return_value = {"message": {"content": "- Wartung durchgefuehrt"}}
    old_cpu_flag = llm_writer._FORCE_OLLAMA_CPU
    try:
        llm_writer._FORCE_OLLAMA_CPU = False
        with patch("llm_writer.requests.post", side_effect=[fake_cuda, fake_cpu_ok]) as mock_post:
            res = llm_writer._ollama_chat_request("http://127.0.0.1:11434/api/chat", q3_payload, timeout=10)
            assert res["message"]["content"] == "- Wartung durchgefuehrt"
            assert mock_post.call_count == 2
            retry_payload = mock_post.call_args_list[1].kwargs["json"]
            assert retry_payload["options"]["num_gpu"] == 0
            assert llm_writer._FORCE_OLLAMA_CPU is True
    finally:
        llm_writer._FORCE_OLLAMA_CPU = old_cpu_flag
    assert llm_writer._clean_llm_output("<think>Geheimer Gedanke</think>\n- Einrichtung abgeschlossen") == [
        "- Einrichtung abgeschlossen"
    ]
    assert llm_writer._clean_llm_output(
        "- Okay, let me tackle this step by step...\n"
        "- Wait, is Synology in the allowed list?\n"
        "- Synology NAS eingerichtet\n"
        "<think>Abgeschnittener Gedanke ohne Schlusstag"
    ) == ["- Synology NAS eingerichtet"]
    assert llm_writer._clean_llm_output(
        "- IT-Fachunterricht: Subnetting geübt\n- Programmieren: Schleifen in Python",
        strip_subject_prefix=True,
    ) == ["- Subnetting geübt", "- Schleifen in Python"]
    print("[PASS] 09. Robustes JSON-Parsing, Dauer-Gewichtung & Qwen3 No-Think-Handling bestanden")


def test_10_week_resolver_batch_parser_and_40h_norm() -> None:
    assert berichtsheft._resolve_api_week_monday(38, 2026, None) == dt.date(2026, 9, 14)
    assert berichtsheft._resolve_api_week_monday(None, None, "16.09.26") == dt.date(2026, 9, 14)

    # KW 53 in einem 52-Wochen-Jahr (2025) muss sauberen ValueError werfen
    try:
        berichtsheft._resolve_api_week_monday(53, 2025, None)
        raise AssertionError("KW 53 im Jahr 2025 haette ValueError werfen muessen")
    except ValueError:
        pass

    assert berichtsheft.parse_kw_specs(["39-41,45", "41"]) == [39, 40, 41, 45]
    assert berichtsheft.compute_normalized_betrieb_hours(0.0, 0.0) == 40.0
    assert berichtsheft.compute_normalized_betrieb_hours(8.0, 0.0) == 32.0
    assert berichtsheft.compute_normalized_betrieb_hours(8.0, 0.5) == 31.5
    print("[PASS] 10. Wochenaufloesung (inkl. KW 53 Guard), Batch-Parser & 40-Stunden-Norm bestanden")


def _create_synthetic_template_pdf(path: Path) -> Path:
    """Erstellt eine leere AcroForm-Testvorlage, damit Tests auch ohne echte IHK-PDF laufen."""
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    fields = [
        ("Ausbildungswoche vom", pymupdf.Rect(70, 180, 230, 210)),
        ("bis zum", pymupdf.Rect(240, 180, 400, 210)),
        ("Ausbildungsjahr", pymupdf.Rect(70, 135, 230, 165)),
        ("Betriebliche Tätigkeiten", pymupdf.Rect(68, 283, 469, 416)),
        ("Stunden", pymupdf.Rect(469, 283, 526, 416)),
        ("Unterweisungen, betrieblicher Unterricht, sonstige Schulungen", pymupdf.Rect(68, 430, 469, 562)),
        ("Stunden_1", pymupdf.Rect(469, 430, 526, 562)),
        ("Themen des Berufsschulunterrichts", pymupdf.Rect(68, 575, 469, 708)),
        ("Stunden_2", pymupdf.Rect(469, 575, 526, 708)),
        ("Datum Unterschrift Auszubildender", pymupdf.Rect(70, 717, 310, 747)),
    ]
    for name, rect in fields:
        w = pymupdf.Widget()
        w.field_type = pymupdf.PDF_WIDGET_TYPE_TEXT
        w.field_name = name
        w.rect = rect
        w.text_fontsize = 10
        page.add_widget(w)
    doc.save(str(path))
    doc.close()
    return path


def test_11_fail_closed_privacy_and_overwrite_protection() -> None:
    # Ohne TTY muss _confirm_before_agy fail-closed False zurueckgeben
    with patch.object(sys.stdin, "isatty", return_value=False):
        ok, _ = berichtsheft._confirm_before_agy(["- Test"], [], "gemini-4-hydrogen-low")
        assert ok is False, "_confirm_before_agy muss ohne TTY fail-closed False liefern"

    # PDF-Roundtrip, WinAnsi-Normalisierung, Ueberlauf-Warnung & Ueberschreibschutz
    with tempfile.TemporaryDirectory() as td:
        tpl_pdf = _create_synthetic_template_pdf(Path(td) / "vorlage.pdf")
        out_pdf = Path(td) / "Berichtsheft_kw99.pdf"
        saved_path, warns = pdf_filler.fill_berichtsheft_pdf(
            output_path=out_pdf,
            betrieblich_bullets=["- Outlook–Synchronisation „getestet“ -> ok", "- Grundeinrichtung eines Computers"],
            betrieblich_hours="32",
            week_from="2026-09-14",
            week_to="2026-09-18",
            berufsschule_text="- Programmieren: Grundlagen",
            berufsschule_hours="8",
            azubi_date="18.09.2026",
            template_path=tpl_pdf,
        )
        assert saved_path.is_file() and not warns

        with pymupdf.open(str(out_pdf)) as doc:
            vals = {w.field_name: w.field_value for w in doc[0].widgets()}
        assert vals["Ausbildungswoche vom"] == "14.09.26"
        assert vals["bis zum"] == "18.09.26"
        assert "Outlook-Synchronisation" in vals["Betriebliche Tätigkeiten"]
        assert "32" in vals["Stunden"] and "8" in vals["Stunden_2"]

        # Bestehendes, datiertes PDF muss im Batch ohne --force geschuetzt sein
        info = pdf_filler.inspect_existing_pdf(out_pdf)
        assert info["exists"] is True and info["signed"] is True
        allowed, reason = berichtsheft._check_overwrite_allowed(out_pdf, force=False, batch_mode=True)
        assert allowed is False and "unterschrieben" in reason

        # Ueberlauf-Check erkennt > 12 visuelle Zeilen in Box 1
        overflow_warns = pdf_filler.check_box_overflows(
            {"Betriebliche Tätigkeiten": "\n".join(f"- Zeile {i} mit etwas Text" for i in range(15))}
        )
        assert len(overflow_warns) == 1

        # Vorwochen-PDF-Leser extrahiert betriebliche Stichpunkte sauber
        prev_bullets = pdf_filler.read_betrieb_bullets_from_pdf(out_pdf)
        assert len(prev_bullets) == 2
        assert prev_bullets[1] == "- Grundeinrichtung eines Computers"
    print("[PASS] 11. Fail-Closed Non-TTY, PDF-Roundtrip, WinAnsi, Ueberlauf-, Vorwochen- & Ueberschreibschutz bestanden")


def test_12_quality_upgrades_categories_meta_scrub_docx_and_style_history() -> None:
    # 1) Neutrale Leistungs-Kategorien (Allowlist): bekannte Kategorien erkennen, fremde/Kundennamen ignorieren
    assert clockodo_api._extract_neutral_category("Support (Techniker in Ausbildung)") == "Support"
    assert clockodo_api._extract_neutral_category("Serverwartung & Patchmanagement") == "Wartung"
    assert clockodo_api._extract_neutral_category("Einrichtung Arbeitsplatz") == "Einrichtung"
    assert clockodo_api._extract_neutral_category("Musterfirma Sonderleistung XYZ") == ""

    # 2) 4-Tupel-Aggregation mit Mehrtaegigkeit & Kategorie
    weighted = llm_writer.aggregate_weighted_tasks(
        [
            ("Neuer PC Grundeinrichtung", 90, "2026-09-14", "Einrichtung"),
            ("Neuer PC Grundeinrichtung", 90, "2026-09-15", "Einrichtung"),
            ("Backups pruefen", 45, "2026-09-16", "Wartung"),
        ]
    )
    assert weighted[0] == "[180 min | 2 Tage | Einrichtung] Neuer PC Grundeinrichtung"
    assert weighted[1] == "[45 min | Wartung] Backups pruefen"

    # 3) _safety_scrub_bullets(preserve_meta_tag=True) behaelt [min | Tage | Kat] und loescht Kundennamen
    bl = clockodo_api.build_customer_blocklist(["Alpha GmbH"])
    scrubbed = berichtsheft._safety_scrub_bullets(
        ["- [120 min | 2 Tage | Support] Austausch Mini-PCs bei Alpha GmbH"],
        bl,
        preserve_meta_tag=True,
    )
    assert scrubbed == ["- [120 min | 2 Tage | Support] Austausch Mini-PCs"], f"Unerwartet: {scrubbed}"

    # 4) _clean_llm_output(keep_meta_tag=True vs False)
    assert llm_writer._clean_llm_output(
        "- [60 min | Wartung] Serverwartung", keep_meta_tag=True
    ) == ["- [60 min | Wartung] Serverwartung"]
    assert llm_writer._clean_llm_output(
        "- [60 min | Wartung] Serverwartung", keep_meta_tag=False
    ) == ["- Serverwartung"]

    # 5) DOCX-Priorisierung: Ueberschriften und fette Begriffe erscheinen vor Fliesstext
    with tempfile.TemporaryDirectory() as td:
        docx_path = Path(td) / "unterricht.docx"
        xml = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main"><w:body>'
            '<w:p><w:r><w:t>Langer nebensaechlicher Fliesstext am Anfang.</w:t></w:r></w:p>'
            '<w:p><w:pPr><w:pStyle w:val="Heading1"/></w:pPr><w:r><w:t>Thema Subnetting</w:t></w:r></w:p>'
            '<w:p><w:r><w:rPr><w:b/></w:rPr><w:t>CIDR-Notation geuebt</w:t></w:r></w:p>'
            "</w:body></w:document>"
        )
        with zipfile.ZipFile(docx_path, "w") as zf:
            zf.writestr("word/document.xml", xml)
        extracted = school_loader._read_docx_text(docx_path)
        assert "[Kernpunkte / Ueberschriften]" in extracted
        assert extracted.index("Thema Subnetting") < extracted.index("Langer nebensaechlicher Fliesstext")
        assert extracted.index("CIDR-Notation geuebt") < extracted.index("Langer nebensaechlicher Fliesstext")

        # 6) Persoenliche Stil-Historie (0600 unter POSIX, exclude_kw, Deduplizierung)
        hist = Path(td) / "style_history.jsonl"
        assert berichtsheft.save_style_history(38, ["- Grundeinrichtung eines Computers"], history_path=hist)
        assert hist.is_file()
        if os.name != "nt":
            assert stat.S_IMODE(os.stat(hist).st_mode) == 0o600
        assert berichtsheft.save_style_history(39, ["- Outlook-Synchronisationsprobleme behoben"], history_path=hist)
        # Update derselben KW ueberschreibt alten Eintrag statt Duplikat
        assert berichtsheft.save_style_history(39, ["- Fehler bei Outlook-Synchronisation behoben"], history_path=hist)
        ex_for_40 = berichtsheft.load_style_examples(exclude_kw=40, max_weeks=2, history_path=hist)
        assert ex_for_40 == [
            ["- Grundeinrichtung eines Computers"],
            ["- Fehler bei Outlook-Synchronisation behoben"],
        ]
        ex_for_39 = berichtsheft.load_style_examples(exclude_kw=39, max_weeks=2, history_path=hist)
        assert ex_for_39 == [["- Grundeinrichtung eines Computers"]]
    print("[PASS] 12. Kategorien, 4-Tupel-Gewichtung, Meta-Tag-Scrub, DOCX-Prioritaet & Stil-Historie (0600) bestanden")


def test_13_cross_platform_windows_support() -> None:
    # 1) Windows-Konfigurationspfad nutzt APPDATA, Linux nutzt ~/.config
    with patch.object(clockodo_api.sys, "platform", "win32"), patch.dict(
        os.environ, {"APPDATA": "/fake/appdata"}, clear=False
    ):
        assert clockodo_api._default_config_dir() == Path("/fake/appdata") / "berichtsheft"
    with patch.object(clockodo_api.sys, "platform", "linux"):
        assert clockodo_api._default_config_dir() == Path.home() / ".config" / "berichtsheft"

    # 2) Standard-Editor: notepad.exe unter Windows, nano unter Linux
    with patch.object(berichtsheft.sys, "platform", "win32"), patch.dict(os.environ, {"EDITOR": ""}, clear=False):
        assert berichtsheft._default_editor_cmd() == ["notepad.exe"]
    with patch.object(berichtsheft.sys, "platform", "linux"), patch.dict(os.environ, {"EDITOR": ""}, clear=False):
        assert berichtsheft._default_editor_cmd() == ["nano"]

    # 3) OLLAMA_HOST Normalisierung (mit und ohne Schema)
    with patch.dict(os.environ, {"OLLAMA_HOST": "127.0.0.1:11434"}, clear=False):
        assert llm_writer._resolve_ollama_url() == "http://127.0.0.1:11434/api/chat"
    with patch.dict(os.environ, {"OLLAMA_HOST": "http://localhost:11434/"}, clear=False):
        assert llm_writer._resolve_ollama_url() == "http://localhost:11434/api/chat"

    # 4) Umgebungsvariablen-Overrides fuer Schul- und Ausgabeordner
    with tempfile.TemporaryDirectory() as td:
        with patch.dict(os.environ, {"BERICHTSHEFT_SCHOOL_DIR": td}, clear=False):
            assert school_loader.detect_default_school_dir() == Path(td)
        with patch.dict(os.environ, {"BERICHTSHEFT_OUTPUT_DIR": td}, clear=False):
            assert berichtsheft.default_output_dir() == Path(td)

    # 5) Installer-Dateien vorhanden & rein ASCII-kompatibel fuer Windows PowerShell 5.1
    ps1_text = (PROJECT_DIR / "install.ps1").read_text(encoding="utf-8")
    sh_text = (PROJECT_DIR / "install.sh").read_text(encoding="utf-8")
    assert ps1_text.isascii(), "install.ps1 sollte fuer PowerShell 5.1 rein ASCII bleiben"
    pyproject_text = (PROJECT_DIR / "pyproject.toml").read_text(encoding="utf-8")
    assert "tzdata" in pyproject_text
    assert "<3.15" in pyproject_text, "requires-python muss <3.15 begrenzen (onnxruntime hat noch keine cp315-Wheels)"
    assert "berichtsheft" in sh_text and "berichtsheft.cmd" in ps1_text
    print("[PASS] 13. Plattformuebergreifende Windows-Integration (APPDATA, Editor, Env, tzdata, Installer) bestanden")


if __name__ == "__main__":
    test_01_ast_read_only_and_no_redirects()
    test_02_allowlist_and_redirect_blocking()
    test_03_config_atomic_permissions_and_injection_guard()
    test_04_fetch_week_reports_privacy_pagination_and_users()
    test_05_advanced_scrubber_short_names_umlauts_genitive_pii()
    test_06_dst_safe_utc_interval_merging()
    test_07_school_date_parser_and_pptx_sorting()
    test_08_holiday_and_betriebswoche_diagnosis()
    test_09_json_extraction_and_weighted_aggregation()
    test_10_week_resolver_batch_parser_and_40h_norm()
    test_11_fail_closed_privacy_and_overwrite_protection()
    test_12_quality_upgrades_categories_meta_scrub_docx_and_style_history()
    test_13_cross_platform_windows_support()
    print("\nALLE 13 UMFASSENDEN SICHERHEITS- UND FUNKTIONSTESTS BESTANDEN.")
