#!/usr/bin/env bash
set -euo pipefail

REPO="csx5/bergen"
DEFAULT_MODEL="qwen3:8b"

INSTALL_DIR=""
BIN_DIR="${HOME}/.local/bin"
MODEL="$DEFAULT_MODEL"
SKIP_OLLAMA=0
SKIP_OCR=0
WITH_RCLONE=0
CHECK_ONLY=0
ASSUME_YES=0
UNINSTALL=0

OS=""
ARCH=""
PKG_MGR=""
IN_LOCAL_REPO=0
LOCAL_REPO_DIR=""

log_info() {
  printf '[INFO] %s\n' "$*"
}

log_ok() {
  printf '[OK]   %s\n' "$*"
}

log_warn() {
  printf '[WARN] %s\n' "$*" >&2
}

log_err() {
  printf '[FEHLER] %s\n' "$*" >&2
}

usage() {
  cat <<'EOF'
Berichtsheft-Generator (bergen) - Installations- und Setup-Skript (Linux / macOS)

Verwendung:
  ./install.sh [Optionen]
  curl -fsSL https://raw.githubusercontent.com/csx5/bergen/main/install.sh | bash -s -- [Optionen]

Optionen:
  --dir <pfad>      Installationsverzeichnis (Standard: aktuelles Repo oder ~/.local/share/berichtsheft)
  --model <name>    Lokales Ollama-Modell zum Herunterladen (Standard: qwen3:8b)
  --skip-ollama     Ollama-Installation und Modell-Download ueberspringen
  --skip-ocr        Tesseract-OCR (inkl. Sprachpakete deu/eng) ueberspringen
  --with-rclone     Zusaetzlich rclone (fuer Google Drive unter Linux) installieren
  --check-only      Nur System, Paketmanager und Abhaengigkeiten pruefen (keine Aenderungen)
  --yes, -y         Alle Rueckfragen automatisch mit Ja bestaetigen
  --uninstall       Globalen Launcher ~/.local/bin/berichtsheft entfernen (Konfiguration & PDFs bleiben erhalten)
  --help, -h        Diese Hilfe anzeigen
EOF
}

parse_args() {
  while [[ $# -gt 0 ]]; do
    case "$1" in
      --dir)
        [[ $# -lt 2 ]] && { log_err "--dir benoetigt einen Pfad."; exit 1; }
        INSTALL_DIR="$2"
        shift 2
        ;;
      --model)
        [[ $# -lt 2 ]] && { log_err "--model benoetigt einen Modellnamen."; exit 1; }
        MODEL="$2"
        shift 2
        ;;
      --skip-ollama)
        SKIP_OLLAMA=1
        shift
        ;;
      --skip-ocr)
        SKIP_OCR=1
        shift
        ;;
      --with-rclone)
        WITH_RCLONE=1
        shift
        ;;
      --check-only)
        CHECK_ONLY=1
        shift
        ;;
      --yes|-y)
        ASSUME_YES=1
        shift
        ;;
      --uninstall)
        UNINSTALL=1
        shift
        ;;
      --help|-h)
        usage
        exit 0
        ;;
      *)
        log_err "Unbekannte Option: $1"
        usage >&2
        exit 1
        ;;
    esac
  done
}

confirm_action() {
  local prompt="$1"
  if [[ "$ASSUME_YES" -eq 1 ]]; then
    return 0
  fi
  if [[ -r /dev/tty && -w /dev/tty ]]; then
    local answer=""
    printf '%s [J/n]: ' "$prompt" >/dev/tty
    read -r answer </dev/tty || answer=""
    case "$answer" in
      ""|j|J|ja|JA|y|Y|yes|YES) return 0 ;;
      *) return 1 ;;
    esac
  fi
  return 0
}

run_priv() {
  if [[ "$(id -u)" -eq 0 ]]; then
    "$@"
  elif command -v sudo >/dev/null 2>&1; then
    sudo "$@"
  else
    log_err "Fuer '$*' werden Root-Rechte benoetigt (sudo nicht gefunden)."
    return 1
  fi
}

detect_platform() {
  local raw_os raw_arch
  raw_os="$(uname -s)"
  raw_arch="$(uname -m)"

  case "$raw_os" in
    Linux)  OS="linux" ;;
    Darwin) OS="darwin" ;;
    *)
      log_err "Nicht unterstuetztes Betriebssystem: $raw_os (unter Windows bitte install.ps1 nutzen)."
      exit 1
      ;;
  esac

  case "$raw_arch" in
    x86_64|amd64)  ARCH="amd64" ;;
    aarch64|arm64) ARCH="arm64" ;;
    *)
      log_err "Nicht unterstuetzte CPU-Architektur: $raw_arch"
      exit 1
      ;;
  esac

  if command -v pacman >/dev/null 2>&1; then
    PKG_MGR="pacman"
  elif command -v apt-get >/dev/null 2>&1; then
    PKG_MGR="apt"
  elif command -v dnf >/dev/null 2>&1; then
    PKG_MGR="dnf"
  elif command -v zypper >/dev/null 2>&1; then
    PKG_MGR="zypper"
  elif command -v brew >/dev/null 2>&1; then
    PKG_MGR="brew"
  else
    PKG_MGR=""
  fi

  if [[ -f "./pyproject.toml" && -f "./berichtsheft.py" ]]; then
    IN_LOCAL_REPO=1
    LOCAL_REPO_DIR="$PWD"
  elif [[ -n "${BASH_SOURCE[0]:-}" && -f "${BASH_SOURCE[0]}" ]]; then
    local script_dir
    script_dir="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
    if [[ -f "${script_dir}/pyproject.toml" && -f "${script_dir}/berichtsheft.py" ]]; then
      IN_LOCAL_REPO=1
      LOCAL_REPO_DIR="$script_dir"
    fi
  fi

  if [[ -z "$INSTALL_DIR" ]]; then
    if [[ "$IN_LOCAL_REPO" -eq 1 ]]; then
      INSTALL_DIR="$LOCAL_REPO_DIR"
    else
      INSTALL_DIR="${HOME}/.local/share/berichtsheft"
    fi
  fi
}

install_pkg() {
  local pkg_desc="$1"
  shift
  log_info "Installiere ${pkg_desc} (${PKG_MGR})..."
  case "$PKG_MGR" in
    pacman)
      run_priv pacman -Sy --needed --noconfirm "$@"
      ;;
    apt)
      run_priv apt-get update -qq
      run_priv apt-get install -y "$@"
      ;;
    dnf)
      run_priv dnf install -y "$@"
      ;;
    zypper)
      run_priv zypper --non-interactive install "$@"
      ;;
    brew)
      brew install "$@"
      ;;
    *)
      log_warn "Kein unterstuetzter Paketmanager gefunden. Bitte ${pkg_desc} manuell installieren."
      return 1
      ;;
  esac
}

ensure_cmd_via_pkg() {
  local cmd="$1"
  local pkg_name="$2"
  if command -v "$cmd" >/dev/null 2>&1; then
    log_ok "$cmd gefunden ($(command -v "$cmd"))"
    return 0
  fi
  if [[ -n "$PKG_MGR" ]] && confirm_action "$cmd fehlt. Jetzt ueber $PKG_MGR installieren?"; then
    install_pkg "$cmd" "$pkg_name"
  else
    log_err "$cmd wird benoetigt, ist aber nicht installiert."
    exit 1
  fi
}

ensure_uv() {
  export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
  if command -v uv >/dev/null 2>&1; then
    log_ok "uv gefunden ($(uv --version))"
    return 0
  fi

  if ! confirm_action "uv (Python-Paketmanager) fehlt. Jetzt automatisch installieren?"; then
    log_err "uv wird fuer die Python-Umgebung benoetigt."
    exit 1
  fi

  if [[ "$PKG_MGR" == "pacman" ]]; then
    install_pkg "uv" uv || true
  elif [[ "$PKG_MGR" == "brew" ]]; then
    install_pkg "uv" uv || true
  fi

  if ! command -v uv >/dev/null 2>&1; then
    ensure_cmd_via_pkg curl curl
    log_info "Installiere uv ueber offizielles Installationsskript..."
    curl -LsSf https://astral.sh/uv/install.sh | sh
    export PATH="${HOME}/.local/bin:${HOME}/.cargo/bin:${PATH}"
  fi

  if ! command -v uv >/dev/null 2>&1; then
    log_err "uv konnte nach der Installation nicht im PATH gefunden werden."
    exit 1
  fi
  log_ok "uv installiert ($(uv --version))"
}

ensure_tesseract() {
  if [[ "$SKIP_OCR" -eq 1 ]]; then
    log_info "Tesseract-OCR uebersprungen (--skip-ocr)."
    return 0
  fi

  local has_tess=0
  local has_deu=0
  if command -v tesseract >/dev/null 2>&1; then
    has_tess=1
    if tesseract --list-langs 2>/dev/null | grep -qx "deu"; then
      has_deu=1
    fi
  fi

  if [[ "$has_tess" -eq 1 && "$has_deu" -eq 1 ]]; then
    log_ok "Tesseract-OCR inkl. deutschem Sprachpaket (deu) vorhanden"
    return 0
  fi

  if [[ -z "$PKG_MGR" ]]; then
    log_warn "Tesseract-OCR oder 'deu'-Sprachdaten fehlen, aber kein Paketmanager erkannt. Screenshot-OCR ggf. nicht verfuegbar."
    return 0
  fi

  if ! confirm_action "Tesseract-OCR (inkl. Deutsch/Englisch fuer Screenshot-Fallback) installieren?"; then
    log_warn "Tesseract-OCR uebersprungen (Clockodo-API funktioniert weiterhin ohne OCR)."
    return 0
  fi

  case "$PKG_MGR" in
    pacman) install_pkg "Tesseract-OCR (deu+eng)" tesseract tesseract-data-deu tesseract-data-eng ;;
    apt)    install_pkg "Tesseract-OCR (deu+eng)" tesseract-ocr tesseract-ocr-deu tesseract-ocr-eng ;;
    dnf)    install_pkg "Tesseract-OCR (deu+eng)" tesseract tesseract-langpack-deu tesseract-langpack-eng ;;
    zypper) install_pkg "Tesseract-OCR (deu+eng)" tesseract-ocr tesseract-ocr-traineddata-german tesseract-ocr-traineddata-english ;;
    brew)   install_pkg "Tesseract-OCR (inkl. Sprachpakete)" tesseract tesseract-lang ;;
  esac
  log_ok "Tesseract-OCR eingerichtet"
}

ensure_rclone() {
  if command -v rclone >/dev/null 2>&1; then
    log_ok "rclone gefunden ($(rclone version 2>/dev/null | head -n 1 || echo ok))"
    return 0
  fi
  if [[ "$WITH_RCLONE" -eq 1 && -n "$PKG_MGR" ]]; then
    install_pkg "rclone" rclone
    log_ok "rclone installiert"
  else
    log_info "rclone ist optional nicht installiert (nur noetig, falls Google Drive ueber rclone eingebunden wird)."
  fi
}

ollama_is_reachable() {
  local host="${OLLAMA_HOST:-http://127.0.0.1:11434}"
  [[ "$host" != http://* && "$host" != https://* ]] && host="http://${host}"
  host="${host%/}"
  curl -fsS --max-time 2 "${host}/api/tags" >/dev/null 2>&1
}

ensure_ollama() {
  if [[ "$SKIP_OLLAMA" -eq 1 ]]; then
    log_info "Ollama-Setup uebersprungen (--skip-ollama)."
    return 0
  fi

  if ! command -v ollama >/dev/null 2>&1; then
    if ! confirm_action "Ollama (lokaler Datenschutz-Filter) fehlt. Jetzt installieren?"; then
      log_warn "Ollama uebersprungen. Ohne Ollama laeuft nur --no-llm."
      return 0
    fi

    if [[ "$PKG_MGR" == "pacman" ]]; then
      install_pkg "Ollama" ollama
      if command -v lspci >/dev/null 2>&1 && lspci 2>/dev/null | grep -qi "Intel.*Arc\|Intel.*Meteor Lake\|Intel.*Graphics"; then
        log_info "Hinweis (Arch + Intel GPU): Fuer iGPU-Beschleunigung kann zusaetzlich 'ollama-vulkan' mit OLLAMA_VULKAN=1 & OLLAMA_IGPU_ENABLE=1 genutzt werden."
      fi
    elif [[ "$PKG_MGR" == "brew" ]]; then
      install_pkg "Ollama" ollama
    else
      ensure_cmd_via_pkg curl curl
      log_info "Installiere Ollama ueber https://ollama.com/install.sh ..."
      curl -fsSL https://ollama.com/install.sh | sh
    fi
  else
    log_ok "Ollama gefunden ($(ollama --version 2>/dev/null || echo ok))"
  fi

  if ! command -v ollama >/dev/null 2>&1; then
    log_warn "Ollama ist weiterhin nicht im PATH. Modell-Download wird uebersprungen."
    return 0
  fi

  # Pruefen ob Ollama-Dienst laeuft, sonst starten
  if ! ollama_is_reachable; then
    if [[ "$OS" == "linux" ]] && command -v systemctl >/dev/null 2>&1 && systemctl list-unit-files 2>/dev/null | grep -q "^ollama\.service"; then
      log_info "Starte ollama.service via systemd..."
      run_priv systemctl enable --now ollama.service || true
    else
      log_info "Starte lokalen Ollama-Server im Hintergrund..."
      nohup ollama serve >/tmp/ollama-berichtsheft.log 2>&1 &
    fi
    local waited=0
    while ! ollama_is_reachable && [[ "$waited" -lt 15 ]]; do
      sleep 1
      waited=$((waited + 1))
    done
  fi

  if ollama_is_reachable; then
    if ollama list 2>/dev/null | awk '{print $1}' | grep -qx "${MODEL}"; then
      log_ok "Ollama-Modell '${MODEL}' ist bereits vorhanden"
    else
      log_info "Lade lokales Ollama-Modell '${MODEL}' herunter (einmalig)..."
      ollama pull "$MODEL"
      log_ok "Ollama-Modell '${MODEL}' bereit"
    fi
  else
    log_warn "Ollama-Dienst antwortet nicht auf 127.0.0.1:11434. Bitte spaeter manuell 'ollama pull ${MODEL}' ausfuehren."
  fi
}

prepare_repo() {
  if [[ "$IN_LOCAL_REPO" -eq 1 && "$INSTALL_DIR" == "$LOCAL_REPO_DIR" ]]; then
    log_ok "Nutze lokales Repository: $INSTALL_DIR"
    return 0
  fi

  ensure_cmd_via_pkg git git
  if [[ -d "${INSTALL_DIR}/.git" ]]; then
    log_info "Aktualisiere bestehendes Repository in ${INSTALL_DIR}..."
    git -C "$INSTALL_DIR" pull --ff-only || log_warn "git pull uebersprungen (lokale Aenderungen oder offline)."
  else
    mkdir -p "$(dirname "$INSTALL_DIR")"
    log_info "Klone https://github.com/${REPO}.git nach ${INSTALL_DIR}..."
    git clone "https://github.com/${REPO}.git" "$INSTALL_DIR"
  fi
  log_ok "Repository bereit: $INSTALL_DIR"
}

setup_python_env() {
  log_info "Synchronisiere Python-Umgebung (.venv mit Python 3.11-3.14) ueber uv sync..."
  (
    cd "$INSTALL_DIR"
    if ! uv sync --python ">=3.11,<3.15"; then
      log_warn "uv sync fehlgeschlagen - erstelle .venv mit Python 3.13 sauber neu..."
      rm -rf .venv
      uv sync --python 3.13
    fi
  )
  if [[ ! -x "${INSTALL_DIR}/.venv/bin/python" ]]; then
    log_err "Virtuelle Umgebung konnte unter ${INSTALL_DIR}/.venv nicht erstellt werden."
    exit 1
  fi
  log_ok "Python-Abhaengigkeiten installiert (${INSTALL_DIR}/.venv)"
}

install_launcher() {
  mkdir -p "$BIN_DIR"
  local launcher="${BIN_DIR}/berichtsheft"
  cat >"$launcher" <<EOF
#!/usr/bin/env bash
exec "${INSTALL_DIR}/.venv/bin/python" "${INSTALL_DIR}/berichtsheft.py" "\$@"
EOF
  chmod 0755 "$launcher"
  log_ok "Globaler Befehl eingerichtet: $launcher"

  if ! printf ':%s:' "$PATH" | grep -q ":${BIN_DIR}:"; then
    log_warn "${BIN_DIR} ist noch nicht in deinem PATH."
    log_info "Fuege folgende Zeile in deine ~/.bashrc oder ~/.zshrc ein:"
    printf '  export PATH="%s:$PATH"\n' "$BIN_DIR"
  fi
}

run_self_test() {
  if [[ -f "${INSTALL_DIR}/tests/test_clockodo_safety.py" ]]; then
    log_info "Fuehre Sicherheits- und Funktionstests aus..."
    "${INSTALL_DIR}/.venv/bin/python" "${INSTALL_DIR}/tests/test_clockodo_safety.py"
    log_ok "Alle Tests bestanden"
  fi
}

run_check_only() {
  log_info "System: ${OS}/${ARCH} | Paketmanager: ${PKG_MGR:-keiner} | Zielverzeichnis: ${INSTALL_DIR}"
  command -v git >/dev/null 2>&1 && log_ok "git gefunden" || log_warn "git fehlt"
  command -v uv >/dev/null 2>&1 && log_ok "uv gefunden ($(uv --version))" || log_warn "uv fehlt"
  command -v python3 >/dev/null 2>&1 && log_ok "python3 gefunden ($(python3 --version))" || log_info "python3 nicht im PATH (uv installiert Python >= 3.11 automatisch)"
  if command -v ollama >/dev/null 2>&1; then
    log_ok "ollama gefunden"
    if ollama_is_reachable && ollama list 2>/dev/null | awk '{print $1}' | grep -qx "${MODEL}"; then
      log_ok "Ollama-Modell '${MODEL}' vorhanden"
    else
      log_warn "Ollama-Modell '${MODEL}' fehlt oder Ollama-Dienst laeuft nicht"
    fi
  else
    log_warn "ollama fehlt"
  fi
  if command -v tesseract >/dev/null 2>&1; then
    log_ok "tesseract gefunden"
  else
    log_warn "tesseract fehlt (optional fuer Screenshot-OCR)"
  fi
  command -v agy >/dev/null 2>&1 && log_ok "agy gefunden (Cloud-Feinschliff verfuegbar)" || log_info "agy optional nicht installiert (--no-agy Modus jederzeit nutzbar)"
  if [[ -f "${INSTALL_DIR}/templates/berichtsheft_vorlage.pdf" ]]; then
    log_ok "IHK-PDF-Vorlage vorhanden"
  else
    log_warn "IHK-PDF-Vorlage fehlt noch unter ${INSTALL_DIR}/templates/berichtsheft_vorlage.pdf"
  fi
}

run_uninstall() {
  local launcher="${BIN_DIR}/berichtsheft"
  if [[ -f "$launcher" ]]; then
    rm -f "$launcher"
    log_ok "Launcher entfernt: $launcher"
  else
    log_info "Kein Launcher unter $launcher gefunden."
  fi
  log_info "Projektordner (${INSTALL_DIR}), Zugangsdaten (~/.config/berichtsheft/clockodo.env) und PDFs blieben unveraendert."
}

main() {
  parse_args "$@"
  detect_platform

  if [[ "$UNINSTALL" -eq 1 ]]; then
    run_uninstall
    exit 0
  fi

  if [[ "$CHECK_ONLY" -eq 1 ]]; then
    run_check_only
    exit 0
  fi

  log_info "Starte Installation von Berichtsheft-Generator (${OS}/${ARCH})..."
  prepare_repo
  ensure_uv
  setup_python_env
  ensure_tesseract
  ensure_rclone
  ensure_ollama
  install_launcher
  run_self_test

  printf '\n'
  log_ok "Installation erfolgreich abgeschlossen."
  printf '\nNaechste Schritte:\n'
  if [[ ! -f "${INSTALL_DIR}/templates/berichtsheft_vorlage.pdf" ]]; then
    printf '  1. Ausfuellbare IHK-PDF-Vorlage ablegen unter:\n     %s/templates/berichtsheft_vorlage.pdf\n' "$INSTALL_DIR"
  else
    printf '  1. IHK-PDF-Vorlage ist bereits vorhanden.\n'
  fi
  printf '  2. Clockodo-API einmalig einrichten (rein lesend):\n     berichtsheft --setup-clockodo\n'
  printf '  3. Berichtsheft fuer aktuelle Woche erstellen:\n     berichtsheft\n'
  if ! command -v agy >/dev/null 2>&1; then
    printf '     (Hinweis: Ohne agy einfach mit --no-agy 100 %% lokal nutzen.)\n'
  fi
}

main "$@"
