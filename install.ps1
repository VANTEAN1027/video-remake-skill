$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"

try {
    [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12
} catch {
}

$Repo = if ($env:VIDEO_REMAKE_REPO) { $env:VIDEO_REMAKE_REPO } else { "VANTEAN1027/video-remake-skill" }
$Branch = if ($env:VIDEO_REMAKE_BRANCH) { $env:VIDEO_REMAKE_BRANCH } else { "main" }
$SkipDeps = ($env:VIDEO_REMAKE_SKIP_DEPS -eq "1")
$SkipAsr = ($env:VIDEO_REMAKE_SKIP_ASR -eq "1")

Write-Host "=== video-remake Skill Installer / Updater (Windows) ===" -ForegroundColor Cyan
Write-Host "Source: https://github.com/$Repo (branch: $Branch)"

$TmpRoot = Join-Path ([System.IO.Path]::GetTempPath()) ("video_remake_install_" + [Guid]::NewGuid().ToString("N"))
New-Item -ItemType Directory -Path $TmpRoot -Force | Out-Null

try {
    $ZipPath = Join-Path $TmpRoot "repo.zip"
    $ExtractDir = Join-Path $TmpRoot "src"
    $ZipUrl = "https://github.com/$Repo/archive/refs/heads/$Branch.zip"

    Write-Host "[1/3] Downloading latest skill package from GitHub..."
    Invoke-WebRequest -Uri $ZipUrl -OutFile $ZipPath -UseBasicParsing
    Expand-Archive -Path $ZipPath -DestinationPath $ExtractDir -Force

    $RepoRoot = Get-ChildItem -Path $ExtractDir -Directory | Select-Object -First 1
    if (-not $RepoRoot) {
        throw "Downloaded archive has no top-level directory."
    }

    $SkillSrc = Join-Path $RepoRoot.FullName "skills\video-remake"
    if (-not (Test-Path (Join-Path $SkillSrc "SKILL.md"))) {
        throw "skills\video-remake\SKILL.md not found in downloaded archive."
    }

    $VersionFile = Join-Path $RepoRoot.FullName "VERSION"
    $Version = if (Test-Path $VersionFile) { (Get-Content -Path $VersionFile -Raw).Trim() } else { "latest" }

    function Sync-SkillDir {
        param(
            [Parameter(Mandatory = $true)][string]$SourceDir,
            [Parameter(Mandatory = $true)][string]$TargetDir
        )
        $ParentDir = Split-Path -Path $TargetDir -Parent
        if (-not (Test-Path $ParentDir)) {
            New-Item -ItemType Directory -Path $ParentDir -Force | Out-Null
        }
        if (Test-Path $TargetDir) {
            $Item = Get-Item -LiteralPath $TargetDir -Force
            if ($Item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
                cmd /c rmdir "$TargetDir" | Out-Null
            } else {
                Remove-Item -LiteralPath $TargetDir -Recurse -Force
            }
        }
        New-Item -ItemType Directory -Path $TargetDir -Force | Out-Null
        Copy-Item -Path (Join-Path $SourceDir "*") -Destination $TargetDir -Recurse -Force
    }

    Write-Host "[2/3] Installing video-remake v$Version..."
    $InstalledPaths = @()

    $CodexHome = if ($env:CODEX_HOME -and $env:CODEX_HOME.Trim()) {
        $env:CODEX_HOME.Trim()
    } else {
        Join-Path $env:USERPROFILE ".codex"
    }
    $CodexSkillDir = Join-Path $CodexHome "skills\video-remake"
    Sync-SkillDir -SourceDir $SkillSrc -TargetDir $CodexSkillDir
    $InstalledPaths += "Codex:       $CodexSkillDir"

    $AgyConfigDir = Join-Path $env:USERPROFILE ".gemini\config"
    if (Test-Path $AgyConfigDir) {
        $AgySkillDir = Join-Path $AgyConfigDir "skills\video-remake"
        Sync-SkillDir -SourceDir $SkillSrc -TargetDir $AgySkillDir
        $InstalledPaths += "Antigravity: $AgySkillDir"
    }

    if ($SkipDeps) {
        Write-Host "[3/3] Skipping Python dependency check (VIDEO_REMAKE_SKIP_DEPS=1)."
    } else {
        Write-Host "[3/3] Checking Python runtime and local video/ASR tools (av, Pillow, imageio-ffmpeg, faster-whisper)..."
        $PyCmd = $null
        $PyPrefix = @()
        foreach ($Cand in @(
            @{ Exe = "python"; Args = @() },
            @{ Exe = "py";     Args = @("-3") }
        )) {
            $Found = Get-Command $Cand.Exe -ErrorAction SilentlyContinue
            if ($Found) {
                try {
                    $CheckArgs = $Cand.Args + @("-c", "import sys; assert sys.version_info >= (3, 9); print(sys.executable)")
                    $Out = & $Cand.Exe @CheckArgs 2>$null
                    if ($LASTEXITCODE -eq 0 -and $Out) {
                        $PyCmd = $Cand.Exe
                        $PyPrefix = $Cand.Args
                        break
                    }
                } catch {
                }
            }
        }

        if (-not $PyCmd) {
            Write-Host "[WARN] Python 3.9+ not found on PATH." -ForegroundColor Yellow
            Write-Host "       Skill files are installed, but probe_video.py / build_pack.py need Python 3.9+."
            Write-Host "       Install Python with: winget install -e --id Python.Python.3.12"
            Write-Host "       Then re-run this installer to auto-install av, Pillow, imageio-ffmpeg, and faster-whisper."
        } else {
            $CoreCheck = $PyPrefix + @("-c", "import av, PIL, imageio_ffmpeg")
            & $PyCmd @CoreCheck 2>$null
            if ($LASTEXITCODE -eq 0) {
                Write-Host "[OK] Core video tools ready (av, Pillow, imageio-ffmpeg)." -ForegroundColor Green
            } else {
                Write-Host "     Installing av, pillow, imageio-ffmpeg via pip..."
                $PipArgs = $PyPrefix + @("-m", "pip", "install", "--upgrade", "av", "pillow", "imageio-ffmpeg")
                & $PyCmd @PipArgs
                if ($LASTEXITCODE -ne 0) {
                    Write-Host "     Retrying core tools with --user..."
                    $PipUserArgs = $PyPrefix + @("-m", "pip", "install", "--user", "--upgrade", "av", "pillow", "imageio-ffmpeg")
                    & $PyCmd @PipUserArgs
                }
                & $PyCmd @CoreCheck 2>$null
                if ($LASTEXITCODE -eq 0) {
                    Write-Host "[OK] Core video tools installed successfully." -ForegroundColor Green
                } else {
                    Write-Host "[WARN] Some core Python dependencies failed to install automatically." -ForegroundColor Yellow
                    Write-Host "       Please run manually: python -m pip install av pillow imageio-ffmpeg"
                }
            }

            if (-not $SkipAsr) {
                $AsrCheck = $PyPrefix + @("-c", "import faster_whisper")
                & $PyCmd @AsrCheck 2>$null
                if ($LASTEXITCODE -eq 0) {
                    Write-Host "[OK] Local voiceover ASR ready (faster-whisper)." -ForegroundColor Green
                } else {
                    Write-Host "     Installing local voiceover ASR (faster-whisper) via pip..."
                    $PipAsr = $PyPrefix + @("-m", "pip", "install", "--upgrade", "faster-whisper")
                    & $PyCmd @PipAsr
                    if ($LASTEXITCODE -ne 0) {
                        Write-Host "     Retrying faster-whisper with --user..."
                        $PipAsrUser = $PyPrefix + @("-m", "pip", "install", "--user", "--upgrade", "faster-whisper")
                        & $PyCmd @PipAsrUser
                    }
                    & $PyCmd @AsrCheck 2>$null
                    if ($LASTEXITCODE -eq 0) {
                        Write-Host "[OK] Local voiceover ASR installed successfully (faster-whisper)." -ForegroundColor Green
                    } else {
                        Write-Host "[WARN] faster-whisper failed to install automatically (core skill still works)." -ForegroundColor Yellow
                        Write-Host "       Please run manually: python -m pip install faster-whisper"
                    }
                }
            }
        }
    }

    Write-Host ""
    Write-Host "=== Install / Update Complete (video-remake v$Version) ===" -ForegroundColor Green
    foreach ($Line in $InstalledPaths) {
        Write-Host "  $Line"
    }
    Write-Host ""
    Write-Host "Next step: Open a NEW Codex conversation and invoke `$video-remake (or /video-remake in Antigravity)." -ForegroundColor Cyan
} finally {
    if (Test-Path $TmpRoot) {
        Remove-Item -LiteralPath $TmpRoot -Recurse -Force -ErrorAction SilentlyContinue
    }
}
