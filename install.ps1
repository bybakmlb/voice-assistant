# -*- coding: utf-8 -*-
# Установщик голосового чата с ИИ-агентом OpenCode.
# Запускается из install.cmd (IExpress) или напрямую:
#   powershell -NoProfile -ExecutionPolicy Bypass -File install.ps1
param(
    [switch]$NoPause
)

$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12 } catch {}
try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false) } catch {}
try { $Host.UI.RawUI.WindowTitle = 'Установка голосового чата с ИИ' } catch {}

$Silent = ($env:VOICE_CHAT_SETUP_SILENT -eq '1')

$PayloadDir  = Split-Path -Parent $MyInvocation.MyCommand.Path
$InstallDir  = Join-Path $env:LOCALAPPDATA 'Programs\VoiceChatOpenCode'
$OpenCodeDir = Join-Path $env:LOCALAPPDATA 'Programs\opencode'
$ConfigDir   = Join-Path $env:USERPROFILE '.config\opencode'
$AgentsDir   = Join-Path $ConfigDir 'agents'

$PythonUrl   = 'https://www.python.org/ftp/python/3.12.10/python-3.12.10-amd64.exe'
$OpenCodeUrl = 'https://opencode.ai/update/api/latest/cli/opencode/opencode-windows-x64.zip'

function Write-Line([string]$Text, [string]$Color = 'Gray') { Write-Host $Text -ForegroundColor $Color }
function Write-Step([string]$Text) { Write-Host ''; Write-Host "==> $Text" -ForegroundColor Cyan }
function Write-Ok([string]$Text)   { Write-Host "    [OK] $Text" -ForegroundColor Green }
function Write-Warn([string]$Text) { Write-Host "    [!] $Text" -ForegroundColor Yellow }

function Get-WebFile {
    param([string]$Url, [string]$OutFile, [string]$Title)
    if (Test-Path -LiteralPath $OutFile) { Remove-Item -LiteralPath $OutFile -Force -ErrorAction SilentlyContinue }
    Write-Line "    Скачиваю $Title ..."
    $curl = Get-Command curl.exe -ErrorAction SilentlyContinue
    if ($curl) {
        & $curl.Source -L --fail --retry 3 --connect-timeout 30 -sS -o $OutFile $Url
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $OutFile)) {
            throw "Не удалось скачать $Title (код $LASTEXITCODE). Проверьте подключение к интернету и повторите установку."
        }
    } else {
        Invoke-WebRequest -Uri $Url -OutFile $OutFile -UseBasicParsing
    }
}

function Test-PythonExe {
    param([string]$Exe)
    if (-not $Exe -or -not (Test-Path -LiteralPath $Exe)) { return $false }
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $out = & $Exe -c "import sys, struct; print('%d.%d %d' % (sys.version_info[0], sys.version_info[1], struct.calcsize('P') * 8))" 2>$null
        if ($LASTEXITCODE -ne 0 -or -not $out) { return $false }
        $parts = ("$($out | Select-Object -First 1)".Trim()) -split '\s+'
        if ($parts.Count -lt 2) { return $false }
        $ver = [version]$parts[0]
        return ($ver.Major -eq 3 -and $ver.Minor -ge 10 -and $ver.Minor -le 13 -and $parts[1] -eq '64')
    } catch {
        return $false
    } finally {
        $ErrorActionPreference = $old
    }
}

function Find-Python {
    $candidates = New-Object System.Collections.ArrayList
    $old = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $py = Get-Command py.exe -ErrorAction SilentlyContinue
        if ($py) {
            $exe = & $py.Source -3 -c "import sys; print(sys.executable)" 2>$null
            if ($LASTEXITCODE -eq 0 -and $exe) {
                [void]$candidates.Add("$($exe | Select-Object -First 1)".Trim())
            }
        }
        foreach ($name in @('python.exe', 'python')) {
            $cmd = Get-Command $name -ErrorAction SilentlyContinue
            if ($cmd -and $cmd.Source) { [void]$candidates.Add($cmd.Source) }
        }
    } catch {
    } finally {
        $ErrorActionPreference = $old
    }
    foreach ($c in $candidates) {
        if (Test-PythonExe $c) { return $c }
    }
    $pyRoot = Join-Path $env:LOCALAPPDATA 'Programs\Python'
    if (Test-Path -LiteralPath $pyRoot) {
        $found = Get-ChildItem -LiteralPath $pyRoot -Filter 'python.exe' -Recurse -Depth 2 -ErrorAction SilentlyContinue |
            Sort-Object FullName -Descending
        foreach ($f in $found) {
            if (Test-PythonExe $f.FullName) { return $f.FullName }
        }
    }
    return $null
}

function Set-JsonPath {
    param($Obj, [string[]]$Path, [int]$Index, $Value)
    $key = $Path[$Index]
    $isLast = ($Index -eq ($Path.Count - 1))
    $prop = $Obj.PSObject.Properties[$key]
    if ($isLast) {
        if ($null -ne $prop -and $null -ne $prop.Value) { return $false }
        if ($null -eq $prop) {
            $Obj | Add-Member -NotePropertyName $key -NotePropertyValue $Value
        } else {
            $prop.Value = $Value
        }
        return $true
    }
    if ($null -eq $prop) {
        $child = New-Object psobject
        $Obj | Add-Member -NotePropertyName $key -NotePropertyValue $child
        return (Set-JsonPath -Obj $child -Path $Path -Index ($Index + 1) -Value $Value)
    }
    $val = $prop.Value
    if ($null -eq $val) {
        $child = New-Object psobject
        $prop.Value = $child
        return (Set-JsonPath -Obj $child -Path $Path -Index ($Index + 1) -Value $Value)
    }
    if ($val -is [System.Management.Automation.PSCustomObject]) {
        return (Set-JsonPath -Obj $val -Path $Path -Index ($Index + 1) -Value $Value)
    }
    return $false
}

function Add-UserPath {
    param([string]$Dir)
    $userPath = [Environment]::GetEnvironmentVariable('Path', 'User')
    if ($null -eq $userPath) { $userPath = '' }
    $parts = @($userPath -split ';' | ForEach-Object { $_.Trim() } | Where-Object { $_ })
    $norm = $Dir.TrimEnd('\')
    foreach ($p in $parts) {
        if ($p.TrimEnd('\') -ieq $norm) { return }
    }
    if ($parts.Count -gt 0) { $newPath = ($parts -join ';') + ';' + $Dir } else { $newPath = $Dir }
    [Environment]::SetEnvironmentVariable('Path', $newPath, 'User')
}

try {
    Write-Host '=============================================================' -ForegroundColor Cyan
    Write-Host '  Установка голосового чата с ИИ-агентом OpenCode' -ForegroundColor Cyan
    Write-Host '=============================================================' -ForegroundColor Cyan
    Write-Host "  Папка установки: $InstallDir"
    Write-Host '  Нужен интернет. Обычно установка занимает 3–10 минут.'

    foreach ($need in @('voice_app.py', 'voice_core.py', 'pc_commands.py', 'app_finder.py', 'hotkey_watch.py', 'fuzzy_names.py', 'voice_chat.py', 'requirements.txt', 'run_voice_chat.bat', 'voice.md', 'install.ps1')) {
        $p = Join-Path $PayloadDir $need
        if (-not (Test-Path -LiteralPath $p)) { throw "Повреждён установщик: не найден файл $need" }
    }

    # ------------------------------------------------------------------
    # 1. Python
    # ------------------------------------------------------------------
    Write-Step 'Проверка Python'
    $python = Find-Python
    if ($python) {
        Write-Ok "Найден Python: $python"
    } else {
        Write-Line '    Python 3.10+ не найден — устанавливаю Python 3.12.10 (для текущего пользователя)...'
        $pyInstaller = Join-Path $env:TEMP 'python-3.12.10-amd64.exe'
        Get-WebFile -Url $PythonUrl -OutFile $pyInstaller -Title 'Python 3.12.10 (~27 МБ)'
        Write-Line '    Запускаю установщик Python (это может занять минуту)...'
        $pyArgs = @(
            '/quiet', 'InstallAllUsers=0', 'PrependPath=1', 'Include_launcher=1',
            'Include_pip=1', 'Include_test=0', 'Shortcuts=0'
        )
        $proc = Start-Process -FilePath $pyInstaller -ArgumentList $pyArgs -Wait -PassThru
        Remove-Item -LiteralPath $pyInstaller -Force -ErrorAction SilentlyContinue
        if ($proc.ExitCode -ne 0 -and $proc.ExitCode -ne 3010) {
            throw "Установщик Python завершился с кодом $($proc.ExitCode)."
        }
        $python = Find-Python
        if (-not $python) {
            $guess = Join-Path $env:LOCALAPPDATA 'Programs\Python\Python312\python.exe'
            if (Test-PythonExe $guess) { $python = $guess }
        }
        if (-not $python) { throw 'Python установлен, но не найден. Запустите установщик ещё раз.' }
        Write-Ok "Python установлен: $python"
    }

    # ------------------------------------------------------------------
    # 2. Файлы программы и зависимости
    # ------------------------------------------------------------------
    Write-Step 'Копирование программы'
    New-Item -ItemType Directory -Force -Path $InstallDir | Out-Null
    foreach ($name in @('voice_app.py', 'voice_core.py', 'pc_commands.py', 'app_finder.py', 'hotkey_watch.py', 'fuzzy_names.py', 'voice_chat.py', 'requirements.txt', 'run_voice_chat.bat', 'run_app.bat', 'README.md')) {
        $src = Join-Path $PayloadDir $name
        if (Test-Path -LiteralPath $src) {
            Copy-Item -LiteralPath $src -Destination (Join-Path $InstallDir $name) -Force
        }
    }
    $instrSrc = Join-Path $PayloadDir 'INSTRUKCIYA.txt'
    $instrDst = Join-Path $InstallDir 'ИНСТРУКЦИЯ.txt'
    if (Test-Path -LiteralPath $instrSrc) {
        Copy-Item -LiteralPath $instrSrc -Destination $instrDst -Force
    }
    Write-Ok "Файлы скопированы в $InstallDir"

    Write-Step 'Установка библиотек Python (самый долгий шаг)'
    $venvDir = Join-Path $InstallDir '.venv'
    $venvPython = Join-Path $venvDir 'Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $venvPython)) {
        Write-Line '    Создаю виртуальное окружение...'
        & $python -m venv $venvDir
        if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPython)) {
            throw 'Не удалось создать виртуальное окружение Python.'
        }
    }
    Write-Line '    Ставлю зависимости: faster-whisper, sounddevice, vosk, comtypes, numpy...'
    & $venvPython -m pip install --disable-pip-version-check -r (Join-Path $InstallDir 'requirements.txt')
    if ($LASTEXITCODE -ne 0) {
        throw 'Не удалось установить зависимости Python (pip). Проверьте интернет и повторите установку.'
    }
    Write-Ok 'Библиотеки установлены'

    Write-Step 'Скачивание моделей распознавания речи (~550 МБ, один раз)'
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        Push-Location $InstallDir
        & $venvPython -c "import voice_core as c; c.ensure_vosk_model(print); from faster_whisper import WhisperModel; print('Whisper small...'); WhisperModel('small', device='cpu', compute_type='int8'); print('готово')"
        if ($LASTEXITCODE -eq 0) { Write-Ok 'Модели скачаны' }
        else { Write-Warn 'Модели не скачались — программа докачает их при первом запуске.' }
    } catch {
        Write-Warn 'Модели не скачались — программа докачает их при первом запуске.'
    } finally {
        Pop-Location
        $ErrorActionPreference = $oldEap
    }

    # ------------------------------------------------------------------
    # 3. Агент OpenCode и настройка Ollama
    # ------------------------------------------------------------------
    Write-Step 'Настройка агента OpenCode «voice»'
    New-Item -ItemType Directory -Force -Path $AgentsDir | Out-Null
    $agentDst = Join-Path $AgentsDir 'voice.md'
    $agentSrc = Join-Path $PayloadDir 'voice.md'
    if (Test-Path -LiteralPath $agentDst) {
        try {
            $oldText = [IO.File]::ReadAllText($agentDst, [Text.Encoding]::UTF8)
            $newText = [IO.File]::ReadAllText($agentSrc, [Text.Encoding]::UTF8)
            if ($oldText -ne $newText) {
                Copy-Item -LiteralPath $agentDst -Destination ($agentDst + '.bak') -Force
            }
        } catch {}
    }
    Copy-Item -LiteralPath $agentSrc -Destination $agentDst -Force
    Write-Ok "Агент установлен: $agentDst"

    $configFile = Join-Path $ConfigDir 'opencode.json'
    if (-not (Test-Path -LiteralPath $configFile)) {
        $ollamaJson = @'
{
  "$schema": "https://opencode.ai/config.json",
  "providers": {
    "ollama": {
      "body": {
        "options": {
          "num_ctx": 16384
        }
      }
    }
  }
}
'@
        [IO.File]::WriteAllText($configFile, ($ollamaJson -replace "`r?`n", "`r`n") + "`r`n", (New-Object System.Text.UTF8Encoding($false)))
        Write-Ok "Создан $configFile (настройка Ollama для режима --offline)"
    } else {
        $parsed = $null
        $raw = ''
        try {
            $raw = [IO.File]::ReadAllText($configFile, [Text.Encoding]::UTF8)
            if ($raw.Trim()) { $parsed = $raw | ConvertFrom-Json }
        } catch { $parsed = $null }
        if ($null -eq $parsed -and $raw.Trim()) {
            Write-Warn "Не удалось разобрать $configFile — настройка Ollama пропущена (не критично)."
        } else {
            if ($null -eq $parsed) { $parsed = New-Object psobject }
            $changed = Set-JsonPath -Obj $parsed -Path @('providers', 'ollama', 'body', 'options', 'num_ctx') -Index 0 -Value 16384
            if ($changed) {
                Copy-Item -LiteralPath $configFile -Destination ($configFile + '.bak') -Force
                $jsonText = ($parsed | ConvertTo-Json -Depth 30) + "`r`n"
                [IO.File]::WriteAllText($configFile, $jsonText, (New-Object System.Text.UTF8Encoding($false)))
                Write-Ok "В $configFile добавлена настройка Ollama (num_ctx)"
            } else {
                Write-Ok "Настройка $configFile в порядке"
            }
        }
    }

    # ------------------------------------------------------------------
    # 4. OpenCode CLI (standalone, не требует Node.js)
    # ------------------------------------------------------------------
    Write-Step 'OpenCode CLI'
    $opencodeExe = $null
    foreach ($p in @(
        (Join-Path $OpenCodeDir 'opencode.exe'),
        (Join-Path $env:APPDATA 'npm\node_modules\@opencode\cli\bin\opencode.exe')
    )) {
        if (Test-Path -LiteralPath $p) { $opencodeExe = $p; break }
    }
    if (-not $opencodeExe) {
        $cmd = Get-Command opencode.exe -ErrorAction SilentlyContinue
        if ($cmd -and $cmd.Source -and (Test-Path -LiteralPath $cmd.Source)) { $opencodeExe = $cmd.Source }
    }
    if ($opencodeExe) {
        Write-Ok "OpenCode уже установлен: $opencodeExe"
    } else {
        $tmp = Join-Path $env:TEMP ('voicechat_opencode_' + [Guid]::NewGuid().ToString('N'))
        New-Item -ItemType Directory -Force -Path $tmp | Out-Null
        try {
            $zip = Join-Path $tmp 'opencode-windows-x64.zip'
            Get-WebFile -Url $OpenCodeUrl -OutFile $zip -Title 'OpenCode CLI (~130 МБ, один раз)'
            $extractDir = Join-Path $tmp 'files'
            New-Item -ItemType Directory -Force -Path $extractDir | Out-Null
            Write-Line '    Распаковываю OpenCode...'
            $tar = Get-Command tar.exe -ErrorAction SilentlyContinue
            if ($tar) {
                & $tar.Source -xf $zip -C $extractDir
                if ($LASTEXITCODE -ne 0) { throw 'Не удалось распаковать архив OpenCode.' }
            } else {
                Expand-Archive -LiteralPath $zip -DestinationPath $extractDir -Force
            }
            $exe = Get-ChildItem -LiteralPath $extractDir -Filter 'opencode.exe' -Recurse -ErrorAction SilentlyContinue |
                Select-Object -First 1
            if (-not $exe) { throw 'В архиве OpenCode не найден opencode.exe.' }
            New-Item -ItemType Directory -Force -Path $OpenCodeDir | Out-Null
            $opencodeExe = Join-Path $OpenCodeDir 'opencode.exe'
            Copy-Item -LiteralPath $exe.FullName -Destination $opencodeExe -Force
        } finally {
            Remove-Item -LiteralPath $tmp -Recurse -Force -ErrorAction SilentlyContinue
        }
        Write-Ok "OpenCode установлен: $opencodeExe"
    }
    if ($opencodeExe -and ((Split-Path -Parent $opencodeExe).TrimEnd('\') -ieq $OpenCodeDir.TrimEnd('\'))) {
        Add-UserPath $OpenCodeDir
        $inPath = $false
        foreach ($p in ($env:Path -split ';')) {
            if ($p.Trim().TrimEnd('\') -ieq $OpenCodeDir.TrimEnd('\')) { $inPath = $true; break }
        }
        if (-not $inPath) { $env:Path = "$OpenCodeDir;$env:Path" }
    }
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $ocVersion = (& $opencodeExe --version 2>$null | Select-Object -First 1)
    } catch {
        $ocVersion = $null
    } finally {
        $ErrorActionPreference = $oldEap
    }
    if ($ocVersion) { Write-Ok "Версия OpenCode: $ocVersion" }

    # ------------------------------------------------------------------
    # 5. Вход в аккаунт OpenCode
    # ------------------------------------------------------------------
    Write-Step 'Аккаунт OpenCode'
    $authOut = ''
    $oldEap = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $authOut = (& $opencodeExe auth list --standalone 2>$null | Out-String)
    } catch {
        $authOut = ''
    } finally {
        $ErrorActionPreference = $oldEap
    }
    $needLogin = $true
    if ($authOut -notmatch 'No authenticated' -and $authOut.Trim().Length -gt 0) {
        $needLogin = $false
    }
    if (-not $needLogin) {
        Write-Ok 'Аккаунт OpenCode уже подключён'
    } elseif ($Silent) {
        Write-Warn 'Вход в OpenCode пропущен (тихий режим).'
    } else {
        Write-Line '    Для бесплатных моделей ИИ нужен аккаунт OpenCode (регистрация бесплатная).'
        $ans = Read-Host '    Войти в аккаунт OpenCode сейчас? Откроется браузер [Д/н]'
        if ($ans -eq '' -or $ans -match '^[ДдYy]') {
            & $opencodeExe auth login
            if ($LASTEXITCODE -ne 0) {
                Write-Warn 'Вход не завершён. Позже выполните в командной строке: opencode auth login'
            } else {
                Write-Ok 'Вход выполнен'
            }
        } else {
            Write-Warn 'Позже войти в аккаунт можно командой: opencode auth login'
        }
    }

    # ------------------------------------------------------------------
    # 6. Ярлыки
    # ------------------------------------------------------------------
    Write-Step 'Ярлыки'
    $ws = New-Object -ComObject WScript.Shell
    $pythonw = Join-Path $venvDir 'Scripts\pythonw.exe'
    $desktop = [Environment]::GetFolderPath('Desktop')
    $startPrograms = Join-Path $env:APPDATA 'Microsoft\Windows\Start Menu\Programs'
    $lnkPaths = @()
    foreach ($dir in @($desktop, $startPrograms)) {
        if (-not $dir -or -not (Test-Path -LiteralPath $dir)) { continue }
        $old = Join-Path $dir 'Голосовой чат с ИИ.lnk'   # ярлык старой консольной версии
        if (Test-Path -LiteralPath $old) { Remove-Item -LiteralPath $old -Force -ErrorAction SilentlyContinue }
        $lnkPaths += (Join-Path $dir 'Голосовой ассистент.lnk')
    }
    foreach ($lnkPath in $lnkPaths) {
        $lnk = $ws.CreateShortcut($lnkPath)
        $lnk.TargetPath = $pythonw
        $lnk.Arguments = '"' + (Join-Path $InstallDir 'voice_app.py') + '"'
        $lnk.WorkingDirectory = $InstallDir
        $lnk.Description = 'Голосовой ассистент: ИИ OpenCode и голосовые команды'
        $lnk.IconLocation = "$env:SystemRoot\System32\SndVol.exe,0"
        $lnk.WindowStyle = 1
        $lnk.Save()
    }
    Write-Ok 'Ярлык «Голосовой ассистент» создан на рабочем столе и в меню Пуск'

    Write-Host ''
    Write-Host '=============================================================' -ForegroundColor Green
    Write-Host '  Установка завершена!' -ForegroundColor Green
    Write-Host '=============================================================' -ForegroundColor Green
    Write-Host "  Программа:  $InstallDir"
    Write-Host '  Запуск:     ярлык «Голосовой ассистент» на рабочем столе'
    if (Test-Path -LiteralPath $instrDst) { Write-Host "  Инструкция: $instrDst" }
    Write-Host ''
    Write-Host ''

    if (-not $Silent -and -not $NoPause) {
        $openAns = Read-Host '  Открыть инструкцию сейчас? [Д/н]'
        if (($openAns -eq '') -or ($openAns -match '^[ДдYy]')) {
            if (Test-Path -LiteralPath $instrDst) {
                Start-Process -FilePath 'notepad.exe' -ArgumentList "`"$instrDst`""
            }
        }
        $runAns = Read-Host '  Запустить голосового ассистента? [Д/н]'
        if (($runAns -eq '') -or ($runAns -match '^[ДдYy]')) {
            Start-Process -FilePath $pythonw -ArgumentList ('"' + (Join-Path $InstallDir 'voice_app.py') + '"') -WorkingDirectory $InstallDir
        }
    }
    exit 0
} catch {
    Write-Host ''
    Write-Host ('ОШИБКА УСТАНОВКИ: ' + $_.Exception.Message) -ForegroundColor Red
    Write-Host 'Исправьте причину и запустите установщик ещё раз.' -ForegroundColor Red
    exit 1
}
