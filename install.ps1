& {
[CmdletBinding()]
param(
    [string]$InstallDir = "",
    [string]$Model = "gemma3:4b",
    [switch]$SkipOllama,
    [switch]$SkipOcr,
    [switch]$DesktopShortcut,
    [switch]$NoStartMenu,
    [switch]$CheckOnly,
    [switch]$Yes,
    [switch]$Uninstall,
    [switch]$Help
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$Repo = "csx5/bergen"
$WingetAlreadyInstalled = -1978335189

function Write-Info([string]$Msg) { Write-Host "[INFO] $Msg" }
function Write-Ok([string]$Msg)   { Write-Host "[OK]   $Msg" -ForegroundColor Green }
function Write-Warn([string]$Msg) { Write-Host "[WARN] $Msg" -ForegroundColor Yellow }
function Write-Err([string]$Msg)  { Write-Host "[FEHLER] $Msg" -ForegroundColor Red }

function Show-Usage {
    @"
Berichtsheft-Generator (bergen) - Installations- und Setup-Skript (Windows 10/11)

Verwendung:
  .\install.ps1 [Optionen]
  irm https://raw.githubusercontent.com/csx5/bergen/main/install.ps1 | iex

Optionen:
  -InstallDir <pfad>   Installationsverzeichnis (Standard: lokales Repo oder %LOCALAPPDATA%\berichtsheft)
  -Model <name>        Lokales Ollama-Modell (Standard unter Windows: gemma3:4b, ab 24 GB RAM optional qwen3:8b)
  -SkipOllama          Ollama-Installation und Modell-Download ueberspringen
  -SkipOcr             Tesseract-OCR (fuer Screenshot-Fallback) ueberspringen
  -DesktopShortcut     Zusaetzlich eine Desktop-Verknuepfung anlegen
  -NoStartMenu         Keine Startmenue-Verknuepfungen anlegen
  -CheckOnly           Nur System und Abhaengigkeiten pruefen (keine Aenderungen)
  -Yes                 Alle Rueckfragen automatisch bestaetigen
  -Uninstall           CLI-Launcher, PATH-Eintrag und Verknuepfungen entfernen (Config & PDFs bleiben erhalten)
  -Help                Diese Hilfe anzeigen
"@
}

if ($Help) {
    Show-Usage
    return
}

function Confirm-Action([string]$Prompt) {
    if ($Yes) { return $true }
    try {
        $ans = Read-Host "$Prompt [J/n]"
        return ([string]::IsNullOrWhiteSpace($ans) -or ($ans -match '^(j|ja|y|yes)$'))
    } catch {
        return $true
    }
}

function Refresh-SessionPath {
    $machine = [System.Environment]::GetEnvironmentVariable("Path", "Machine")
    $user = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $extra = @(
        (Join-Path $env:USERPROFILE ".local\bin"),
        (Join-Path $env:LOCALAPPDATA "Programs\Ollama"),
        (Join-Path $env:ProgramFiles "Tesseract-OCR"),
        (Join-Path $env:LOCALAPPDATA "berichtsheft\bin")
    ) -join ";"
    $env:Path = "$machine;$user;$extra"
}

function Broadcast-EnvChange {
    try {
        $sig = @"
[DllImport("user32.dll", SetLastError = true, CharSet = CharSet.Auto)]
public static extern IntPtr SendMessageTimeout(
    IntPtr hWnd, uint Msg, UIntPtr wParam, string lParam,
    uint fuFlags, uint uTimeout, out UIntPtr lpdwResult);
"@
        $type = Add-Type -MemberDefinition $sig -Name "EnvBroadcast" -Namespace "BerichtsheftWin32" -PassThru -ErrorAction SilentlyContinue
        if ($type) {
            $result = [UIntPtr]::Zero
            [void]$type::SendMessageTimeout([IntPtr]0xffff, 0x001A, [UIntPtr]::Zero, "Environment", 2, 3000, [ref]$result)
        }
    } catch {}
}

function Add-UserPathEntry([string]$DirPath) {
    $current = [System.Environment]::GetEnvironmentVariable("Path", "User")
    $entries = @()
    if (-not [string]::IsNullOrWhiteSpace($current)) {
        $entries = $current.Split(";") | Where-Object { -not [string]::IsNullOrWhiteSpace($_) }
    }
    $normTarget = $DirPath.TrimEnd("\").ToLowerInvariant()
    $exists = $false
    foreach ($e in $entries) {
        if ($e.TrimEnd("\").ToLowerInvariant() -eq $normTarget) {
            $exists = $true
            break
        }
    }
    if (-not $exists) {
        $newPath = ($entries + $DirPath) -join ";"
        [System.Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Broadcast-EnvChange
        Write-Ok "Zum Benutzer-PATH hinzugefuegt: $DirPath"
    } else {
        Write-Ok "Bereits im Benutzer-PATH: $DirPath"
    }
    Refresh-SessionPath
}

function Remove-UserPathEntry([string]$DirPath) {
    $current = [System.Environment]::GetEnvironmentVariable("Path", "User")
    if ([string]::IsNullOrWhiteSpace($current)) { return }
    $normTarget = $DirPath.TrimEnd("\").ToLowerInvariant()
    $filtered = $current.Split(";") | Where-Object {
        (-not [string]::IsNullOrWhiteSpace($_)) -and ($_.TrimEnd("\").ToLowerInvariant() -ne $normTarget)
    }
    $newPath = $filtered -join ";"
    if ($newPath -ne $current) {
        [System.Environment]::SetEnvironmentVariable("Path", $newPath, "User")
        Broadcast-EnvChange
        Write-Ok "Aus Benutzer-PATH entfernt: $DirPath"
    }
}

function Install-Package([string]$ToolName, [string]$WingetId, [string]$ChocoPkg) {
    if (Get-Command winget -ErrorAction SilentlyContinue) {
        Write-Info "Installiere $ToolName ueber winget ($WingetId)..."
        & winget install --id $WingetId --exact --source winget --accept-source-agreements --accept-package-agreements
        if ($LASTEXITCODE -ne 0 -and $LASTEXITCODE -ne $WingetAlreadyInstalled) {
            throw "winget-Installation von $ToolName fehlgeschlagen (Exit-Code $LASTEXITCODE)."
        }
    } elseif (Get-Command choco -ErrorAction SilentlyContinue) {
        Write-Info "Installiere $ToolName ueber Chocolatey ($ChocoPkg)..."
        & choco install $ChocoPkg -y
        if ($LASTEXITCODE -ne 0) {
            throw "Chocolatey-Installation von $ToolName fehlgeschlagen (Exit-Code $LASTEXITCODE)."
        }
    } else {
        throw "Weder winget noch choco gefunden. Bitte $ToolName manuell installieren."
    }
    Refresh-SessionPath
}

function Test-OllamaReachable {
    $ollamaHost = $env:OLLAMA_HOST
    if ([string]::IsNullOrWhiteSpace($ollamaHost)) { $ollamaHost = "http://127.0.0.1:11434" }
    if ($ollamaHost -notmatch '^https?://') { $ollamaHost = "http://$ollamaHost" }
    $url = $ollamaHost.TrimEnd("/") + "/api/tags"
    try {
        $resp = Invoke-WebRequest -Uri $url -TimeoutSec 2 -UseBasicParsing -ErrorAction Stop
        return ($resp.StatusCode -eq 200)
    } catch {
        return $false
    }
}

function Find-TesseractExe {
    $cmd = Get-Command tesseract -ErrorAction SilentlyContinue
    if ($cmd) { return $cmd.Source }
    $candidates = @(
        (Join-Path $env:ProgramFiles "Tesseract-OCR\tesseract.exe"),
        (Join-Path ${env:ProgramFiles(x86)} "Tesseract-OCR\tesseract.exe"),
        (Join-Path $env:LOCALAPPDATA "Programs\Tesseract-OCR\tesseract.exe")
    )
    foreach ($c in $candidates) {
        if (-not [string]::IsNullOrWhiteSpace($c) -and (Test-Path $c)) { return $c }
    }
    return $null
}

function New-WindowsShortcut(
    [string]$ShortcutPath,
    [string]$TargetPath,
    [string]$Arguments,
    [string]$WorkingDirectory,
    [string]$Description
) {
    $parent = Split-Path -Parent $ShortcutPath
    if (-not (Test-Path $parent)) {
        New-Item -ItemType Directory -Path $parent -Force | Out-Null
    }
    $shell = New-Object -ComObject WScript.Shell
    $sc = $shell.CreateShortcut($ShortcutPath)
    $sc.TargetPath = $TargetPath
    if (-not [string]::IsNullOrWhiteSpace($Arguments)) { $sc.Arguments = $Arguments }
    if (-not [string]::IsNullOrWhiteSpace($WorkingDirectory)) { $sc.WorkingDirectory = $WorkingDirectory }
    if (-not [string]::IsNullOrWhiteSpace($Description)) { $sc.Description = $Description }
    $sc.Save()
}

# Lokales Repository erkennen
$LocalRepoDir = $null
if ((Test-Path ".\pyproject.toml") -and (Test-Path ".\berichtsheft.py")) {
    $LocalRepoDir = $PWD.Path
} elseif (-not [string]::IsNullOrWhiteSpace($PSScriptRoot) -and (Test-Path (Join-Path $PSScriptRoot "pyproject.toml")) -and (Test-Path (Join-Path $PSScriptRoot "berichtsheft.py"))) {
    $LocalRepoDir = $PSScriptRoot
}
$InLocalRepo = ($null -ne $LocalRepoDir)

if ([string]::IsNullOrWhiteSpace($InstallDir)) {
    if ($InLocalRepo) {
        $InstallDir = $LocalRepoDir
    } else {
        $InstallDir = Join-Path $env:LOCALAPPDATA "berichtsheft"
    }
}

$BinDir = Join-Path $env:LOCALAPPDATA "berichtsheft\bin"
$StartMenuDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Berichtsheft"
$DesktopLnk = Join-Path ([Environment]::GetFolderPath("Desktop")) "Berichtsheft-Generator.lnk"
$ConfigPath = Join-Path $env:APPDATA "berichtsheft\clockodo.env"

Refresh-SessionPath

if ($Uninstall) {
    if (-not (Confirm-Action "Launcher, PATH-Eintrag und Windows-Verknuepfungen fuer Berichtsheft entfernen? (Konfiguration und PDFs bleiben erhalten)")) {
        Write-Info "Deinstallation abgebrochen."
        return
    }
    Remove-UserPathEntry $BinDir
    foreach ($f in @((Join-Path $BinDir "berichtsheft.cmd"), (Join-Path $BinDir "berichtsheft.ps1"))) {
        if (Test-Path $f) {
            Remove-Item -Path $f -Force
            Write-Ok "Entfernt: $f"
        }
    }
    if (Test-Path $StartMenuDir) {
        Remove-Item -Path $StartMenuDir -Recurse -Force
        Write-Ok "Startmenue-Ordner entfernt: $StartMenuDir"
    }
    if (Test-Path $DesktopLnk) {
        Remove-Item -Path $DesktopLnk -Force
        Write-Ok "Desktop-Verknuepfung entfernt: $DesktopLnk"
    }
    Write-Info "Projektordner ($InstallDir) und Zugangsdaten ($ConfigPath) blieben unveraendert."
    return
}

if (-not [Environment]::Is64BitOperatingSystem) {
    throw "Nur 64-Bit-Windows wird unterstuetzt."
}

if ($CheckOnly) {
    Write-Info "System: Windows/amd64 | Zielverzeichnis: $InstallDir"
    if (Get-Command winget -ErrorAction SilentlyContinue) { Write-Ok "Paketmanager: winget" }
    elseif (Get-Command choco -ErrorAction SilentlyContinue) { Write-Ok "Paketmanager: choco" }
    else { Write-Warn "Kein Paketmanager (winget/choco) gefunden" }

    if (Get-Command git -ErrorAction SilentlyContinue) { Write-Ok "git gefunden" } else { Write-Warn "git fehlt (fuer Remote-Installation benoetigt)" }
    if (Get-Command uv -ErrorAction SilentlyContinue) { Write-Ok "uv gefunden ($(& uv --version))" } else { Write-Warn "uv fehlt" }
    if (Get-Command ollama -ErrorAction SilentlyContinue) {
        Write-Ok "ollama gefunden"
        if (Test-OllamaReachable) { Write-Ok "Ollama-Dienst antwortet" } else { Write-Warn "Ollama-Dienst laeuft aktuell nicht" }
    } else {
        Write-Warn "ollama fehlt"
    }
    $tess = Find-TesseractExe
    if ($tess) { Write-Ok "Tesseract-OCR gefunden: $tess" } else { Write-Warn "Tesseract-OCR fehlt (optional fuer Screenshot-Fallback)" }
    if (Get-Command agy -ErrorAction SilentlyContinue) { Write-Ok "agy gefunden (Cloud-Feinschliff verfuegbar)" } else { Write-Info "agy optional nicht installiert (--no-agy Modus jederzeit nutzbar)" }

    $tpl = Join-Path $InstallDir "templates\berichtsheft_vorlage.pdf"
    if (Test-Path $tpl) { Write-Ok "IHK-PDF-Vorlage vorhanden: $tpl" } else { Write-Warn "IHK-PDF-Vorlage fehlt noch unter: $tpl" }
    return
}

Write-Info "Starte Installation von Berichtsheft-Generator unter Windows..."

# 1. Repository bereitstellen
if ($InLocalRepo -and ($InstallDir -eq $LocalRepoDir)) {
    Write-Ok "Nutze lokales Repository: $InstallDir"
} else {
    if (-not (Get-Command git -ErrorAction SilentlyContinue)) {
        if (Confirm-Action "Git fehlt (zum Klonen des Repositorys benoetigt). Jetzt installieren?") {
            Install-Package "Git" "Git.Git" "git"
        } else {
            throw "Git wird benoetigt, um das Repository zu klonen."
        }
    }
    if (Test-Path (Join-Path $InstallDir ".git")) {
        Write-Info "Aktualisiere bestehendes Repository in $InstallDir ..."
        & git -C $InstallDir pull --ff-only
        if ($LASTEXITCODE -ne 0) { Write-Warn "git pull uebersprungen (lokale Aenderungen oder offline)." }
    } else {
        $parentDir = Split-Path -Parent $InstallDir
        if (-not (Test-Path $parentDir)) { New-Item -ItemType Directory -Path $parentDir -Force | Out-Null }
        Write-Info "Klone https://github.com/$Repo.git nach $InstallDir ..."
        & git clone "https://github.com/$Repo.git" $InstallDir
        if ($LASTEXITCODE -ne 0) { throw "git clone fehlgeschlagen." }
    }
    Write-Ok "Repository bereit: $InstallDir"
}

# 2. uv installieren (verwaltet Python >= 3.11 + .venv vollautomatisch)
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    if (-not (Confirm-Action "uv (Python-Paketmanager) fehlt. Jetzt automatisch installieren?")) {
        throw "uv wird fuer die Python-Abhaengigkeiten benoetigt."
    }
    $uvInstalled = $false
    if ((Get-Command winget -ErrorAction SilentlyContinue) -or (Get-Command choco -ErrorAction SilentlyContinue)) {
        try {
            Install-Package "uv" "astral-sh.uv" "uv"
            $uvInstalled = [bool](Get-Command uv -ErrorAction SilentlyContinue)
        } catch {
            Write-Warn "Paketmanager-Installation von uv fehlgeschlagen, nutze offiziellen Astral-Installer..."
        }
    }
    if (-not $uvInstalled) {
        Write-Info "Installiere uv ueber https://astral.sh/uv/install.ps1 ..."
        Invoke-RestMethod "https://astral.sh/uv/install.ps1" | Invoke-Expression
        Refresh-SessionPath
    }
}
if (-not (Get-Command uv -ErrorAction SilentlyContinue)) {
    throw "uv konnte nach der Installation nicht gefunden werden. PowerShell ggf. neu oeffnen und erneut starten."
}
Write-Ok "uv bereit ($(& uv --version))"

# 3. Python-Umgebung & Pakete (pillow, pymupdf, requests, tzdata) einrichten
Write-Info "Synchronisiere Python-Umgebung (.venv mit Python 3.11-3.14 inkl. tzdata fuer Windows) ueber uv sync..."
Push-Location $InstallDir
try {
    & uv sync --python ">=3.11,<3.15"
    if ($LASTEXITCODE -ne 0) {
        Write-Warn "uv sync fehlgeschlagen - erstelle .venv mit Python 3.13 sauber neu..."
        if (Test-Path ".venv") { Remove-Item -Path ".venv" -Recurse -Force -ErrorAction SilentlyContinue }
        & uv sync --python 3.13
        if ($LASTEXITCODE -ne 0) { throw "uv sync fehlgeschlagen (Exit-Code $LASTEXITCODE)." }
    }
} finally {
    Pop-Location
}
$VenvPython = Join-Path $InstallDir ".venv\Scripts\python.exe"
if (-not (Test-Path $VenvPython)) {
    throw "Python-Umgebung nicht gefunden: $VenvPython"
}
Write-Ok "Python-Abhaengigkeiten installiert: $VenvPython"

# 4. Tesseract-OCR (optional, standardmaessig aktiv fuer Screenshot-Fallback)
$CustomTessdata = ""
if (-not $SkipOcr) {
    $tessExe = Find-TesseractExe
    if (-not $tessExe) {
        if (Confirm-Action "Tesseract-OCR (fuer Screenshot-Fallback) fehlt. Jetzt installieren?") {
            try {
                Install-Package "Tesseract-OCR" "UB-Mannheim.TesseractOCR" "tesseract"
                $tessExe = Find-TesseractExe
            } catch {
                Write-Warn "Tesseract-OCR konnte nicht automatisch installiert werden ($($_.Exception.Message)). Clockodo-API funktioniert weiterhin ohne OCR."
            }
        }
    }
    if ($tessExe) {
        Write-Ok "Tesseract-OCR gefunden: $tessExe"
        $tessDir = Split-Path -Parent $tessExe
        $sysTessdata = Join-Path $tessDir "tessdata"
        $deuFile = Join-Path $sysTessdata "deu.traineddata"
        if (-not (Test-Path $deuFile)) {
            $localTessdata = Join-Path $InstallDir "tessdata"
            $localDeu = Join-Path $localTessdata "deu.traineddata"
            $localEng = Join-Path $localTessdata "eng.traineddata"
            try {
                New-Item -ItemType Directory -Path $localTessdata -Force | Out-Null
                if (-not (Test-Path $localDeu)) {
                    Write-Info "Lade deutsches Tesseract-Sprachpaket (deu.traineddata) lokal herunter..."
                    Invoke-WebRequest -Uri "https://github.com/tesseract-ocr/tessdata_fast/raw/main/deu.traineddata" -OutFile $localDeu -UseBasicParsing
                }
                if (-not (Test-Path $localEng)) {
                    $sysEng = Join-Path $sysTessdata "eng.traineddata"
                    if (Test-Path $sysEng) {
                        Copy-Item -Path $sysEng -Destination $localEng -Force
                    } else {
                        Invoke-WebRequest -Uri "https://github.com/tesseract-ocr/tessdata_fast/raw/main/eng.traineddata" -OutFile $localEng -UseBasicParsing
                    }
                }
                $CustomTessdata = $localTessdata
                Write-Ok "Deutsches Tesseract-Sprachpaket eingerichtet: $localTessdata"
            } catch {
                Write-Warn "deu.traineddata konnte nicht automatisch geladen werden ($($_.Exception.Message))."
            }
        } else {
            Write-Ok "Deutsches Tesseract-Sprachpaket bereits vorhanden"
        }
    }
} else {
    Write-Info "Tesseract-OCR uebersprungen (-SkipOcr)."
}

# 5. Ollama installieren + Modell laden (gemma3:4b als stabiler, schneller Windows-Standard ohne Thinking-Overhead)
if (-not $PSBoundParameters.ContainsKey("Model")) {
    try {
        $ramBytes = (Get-CimInstance -ClassName Win32_ComputerSystem -ErrorAction Stop).TotalPhysicalMemory
        $ramGb = [math]::Round($ramBytes / 1GB, 1)
        Write-Info "Erkannt: $ramGb GB RAM -> nutze schnelles, stabiles Modell '$Model' (ohne Thinking-Overhead)."
    } catch {}
}

if (-not $SkipOllama) {
    if (-not (Get-Command ollama -ErrorAction SilentlyContinue)) {
        if (Confirm-Action "Ollama (lokaler Datenschutz-Filter) fehlt. Jetzt installieren?") {
            try {
                Install-Package "Ollama" "Ollama.Ollama" "ollama"
            } catch {
                Write-Warn "Ollama-Installation fehlgeschlagen ($($_.Exception.Message)). Bitte ggf. manuell von https://ollama.com/download/windows installieren."
            }
        }
    } else {
        Write-Ok "Ollama gefunden"
    }

    if (Get-Command ollama -ErrorAction SilentlyContinue) {
        if (-not (Test-OllamaReachable)) {
            Write-Info "Starte Ollama im Hintergrund..."
            try {
                Start-Process -FilePath "ollama" -ArgumentList "serve" -WindowStyle Hidden -ErrorAction SilentlyContinue
            } catch {}
            for ($i = 0; $i -lt 15; $i++) {
                if (Test-OllamaReachable) { break }
                Start-Sleep -Seconds 1
            }
        }
        if (Test-OllamaReachable) {
            $modelsRaw = (& ollama list 2>$null) -join "`n"
            if ($modelsRaw -match ("(?m)^" + [regex]::Escape($Model) + "\b")) {
                Write-Ok "Ollama-Modell '$Model' ist bereits vorhanden"
            } else {
                Write-Info "Lade lokales Ollama-Modell '$Model' herunter (einmalig)..."
                & ollama pull $Model
                if ($LASTEXITCODE -eq 0) {
                    Write-Ok "Ollama-Modell '$Model' bereit"
                } else {
                    Write-Warn "ollama pull $Model fehlgeschlagen (Exit-Code $LASTEXITCODE)."
                }
            }
        } else {
            Write-Warn "Ollama-Dienst antwortet noch nicht auf 127.0.0.1:11434. Bitte nach dem Start von Ollama einmal 'ollama pull $Model' ausfuehren."
        }
    }
} else {
    Write-Info "Ollama-Setup uebersprungen (-SkipOllama)."
}

# 6. Windows CLI-Launcher (.cmd + .ps1) & Benutzer-PATH
New-Item -ItemType Directory -Path $BinDir -Force | Out-Null
$MainPy = Join-Path $InstallDir "berichtsheft.py"
$CmdWrapper = Join-Path $BinDir "berichtsheft.cmd"
$PsWrapper = Join-Path $BinDir "berichtsheft.ps1"

$tessEnvCmd = if ($CustomTessdata) { "set `"TESSDATA_PREFIX=$CustomTessdata`"`r`n" } else { "" }
$modelEnvCmd = if ($Model -and ($Model -ne "qwen3:8b")) { "if not defined BERICHTSHEFT_MODEL set `"BERICHTSHEFT_MODEL=$Model`"`r`n" } else { "" }
$cmdContent = "@echo off`r`nsetlocal`r`nset `"PYTHONUTF8=1`"`r`n${modelEnvCmd}${tessEnvCmd}`"$VenvPython`" `"$MainPy`" %*`r`n"
Set-Content -Path $CmdWrapper -Value $cmdContent -Encoding Ascii

$tessEnvPs = if ($CustomTessdata) { "`$env:TESSDATA_PREFIX = `"$CustomTessdata`"`r`n" } else { "" }
$modelEnvPs = if ($Model -and ($Model -ne "qwen3:8b")) { "if (-not `$env:BERICHTSHEFT_MODEL) { `$env:BERICHTSHEFT_MODEL = `"$Model`" }`r`n" } else { "" }
$psContent = "`$env:PYTHONUTF8 = `"1`"`r`n${modelEnvPs}${tessEnvPs}& `"$VenvPython`" `"$MainPy`" @args`r`nexit `$LASTEXITCODE`r`n"
Set-Content -Path $PsWrapper -Value $psContent -Encoding Ascii

Write-Ok "Windows-Launcher erstellt: $CmdWrapper"
Add-UserPathEntry $BinDir

# 7. Windows Startmenue- und optional Desktop-Verknuepfung
if (-not $NoStartMenu) {
    $cmdExe = Join-Path $env:SystemRoot "System32\cmd.exe"
    $templatesDir = Join-Path $InstallDir "templates"
    if (-not (Test-Path $templatesDir)) { New-Item -ItemType Directory -Path $templatesDir -Force | Out-Null }

    New-WindowsShortcut `
        -ShortcutPath (Join-Path $StartMenuDir "Berichtsheft-Generator.lnk") `
        -TargetPath $cmdExe `
        -Arguments "/k `"`"$CmdWrapper`"`"" `
        -WorkingDirectory $env:USERPROFILE `
        -Description "Startet den IHK-Berichtsheft-Generator"

    New-WindowsShortcut `
        -ShortcutPath (Join-Path $StartMenuDir "Berichtsheft Clockodo-Setup.lnk") `
        -TargetPath $cmdExe `
        -Arguments "/k `"`"$CmdWrapper`" --setup-clockodo`"" `
        -WorkingDirectory $env:USERPROFILE `
        -Description "Clockodo API-Zugangsdaten rein lesend einrichten"

    New-WindowsShortcut `
        -ShortcutPath (Join-Path $StartMenuDir "Berichtsheft Vorlagen-Ordner.lnk") `
        -TargetPath "explorer.exe" `
        -Arguments "`"$templatesDir`"" `
        -WorkingDirectory $templatesDir `
        -Description "Oeffnet den templates-Ordner fuer die IHK-PDF-Vorlage"

    Write-Ok "Startmenue-Verknuepfungen erstellt: $StartMenuDir"
}

if ($DesktopShortcut) {
    $cmdExe = Join-Path $env:SystemRoot "System32\cmd.exe"
    New-WindowsShortcut `
        -ShortcutPath $DesktopLnk `
        -TargetPath $cmdExe `
        -Arguments "/k `"`"$CmdWrapper`"`"" `
        -WorkingDirectory $env:USERPROFILE `
        -Description "Startet den IHK-Berichtsheft-Generator"
    Write-Ok "Desktop-Verknuepfung erstellt: $DesktopLnk"
}

# 8. Selbsttest ausfuehren
$TestScript = Join-Path $InstallDir "tests\test_clockodo_safety.py"
if (Test-Path $TestScript) {
    Write-Info "Fuehre Sicherheits- und Funktionstests aus..."
    & $VenvPython $TestScript
    if ($LASTEXITCODE -ne 0) {
        throw "Selbsttest fehlgeschlagen (Exit-Code $LASTEXITCODE)."
    }
    Write-Ok "Alle Sicherheits- und Funktionstests bestanden"
}

# 9. Hinweis zu Google Drive for Desktop & naechsten Schritten
Write-Host ""
Write-Ok "Installation unter Windows erfolgreich abgeschlossen."
Write-Host ""
Write-Host "Naechste Schritte:"
$tplPdf = Join-Path $InstallDir "templates\berichtsheft_vorlage.pdf"
if (-not (Test-Path $tplPdf)) {
    Write-Host "  1. Ausfuellbare IHK-PDF-Vorlage ablegen unter:"
    Write-Host "     $tplPdf"
} else {
    Write-Host "  1. IHK-PDF-Vorlage ist bereits vorhanden."
}
Write-Host "  2. Clockodo-API einmalig einrichten (rein lesend):"
Write-Host "     berichtsheft --setup-clockodo"
Write-Host "  3. Berichtsheft fuer aktuelle Woche erstellen (neues Terminal oder direkt hier):"
Write-Host "     berichtsheft"
Write-Host ""
Write-Info "Google Drive for Desktop (z. B. G:\Meine Ablage\Ausbildung) wird automatisch erkannt."
Write-Info "Eigener Schul-/Zielordner jederzeit ueber --schule-dir / -o oder BERICHTSHEFT_SCHOOL_DIR moeglich."
} @args
