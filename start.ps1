# Запуск агента и веб-интерфейса одной командой (сервер отдаёт и API, и страницу).
#   .\start.ps1                  # http://127.0.0.1:8765, откроет браузер
#   .\start.ps1 -Port 9000 -NoBrowser
# При первом запуске создаёт .venv, ставит зависимости и копирует .env.example -> .env.
# Весь вывод (и ошибки) пишется в runs\start.log; при ошибке окно не закрывается.
param(
    [int]$Port = 8765,
    [switch]$NoBrowser
)
$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot
$venvPy = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
# Python and pip write UTF-8, PowerShell reads native output as UTF-8: no mojibake in the console or the log
$env:PYTHONIOENCODING = "utf-8"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
New-Item -ItemType Directory -Force -Path (Join-Path $PSScriptRoot "runs") | Out-Null
$log = Join-Path $PSScriptRoot "runs\start.log"

function Write-Log([string]$text, [string]$color = "") {
    $line = "{0:yyyy-MM-dd HH:mm:ss}  {1}" -f (Get-Date), $text
    Add-Content -Path $log -Value $line -Encoding utf8
    if ($color) { Write-Host $text -ForegroundColor $color } else { Write-Host $text }
}

# native commands: show their output and append it to the log; stderr lines do not abort the script
function Invoke-Logged([string]$exe, [string[]]$arguments) {
    $old = $ErrorActionPreference
    $ErrorActionPreference = "Continue"
    try {
        & $exe @arguments 2>&1 | ForEach-Object {
            $s = "$_"
            Write-Host $s
            Add-Content -Path $log -Value $s -Encoding utf8
        }
        return $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $old
    }
}

function Find-Python {
    foreach ($cand in @(@("py", "-3"), @("python"), @("python3"))) {
        $exe = $cand[0]
        if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { continue }
        $rest = @($cand | Select-Object -Skip 1)
        $ver = & $exe @rest -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
        if ($LASTEXITCODE -eq 0 -and $ver -and [version]$ver -ge [version]"3.12") { return ,$cand }
    }
    throw "Нужен Python 3.12 или новее: https://www.python.org/downloads/"
}

$exitCode = 0
try {
    Write-Log "=== запуск start.ps1 (порт $Port) ==="
    if (-not (Test-Path $venvPy)) {
        $py = Find-Python
        Write-Log "Создаю виртуальное окружение .venv ..."
        $rc = Invoke-Logged $py[0] (@($py | Select-Object -Skip 1) + @("-m", "venv", ".venv"))
        if ($rc -ne 0) { throw "Не удалось создать .venv (код $rc)" }
    }

    # зависимости ставятся заново, только если requirements.txt изменился
    $stamp = Join-Path $PSScriptRoot ".venv\.requirements.stamp"
    $reqHash = (Get-FileHash requirements.txt -Algorithm SHA256).Hash
    if (-not (Test-Path $stamp) -or (Get-Content $stamp -Raw).Trim() -ne $reqHash) {
        Write-Log "Устанавливаю зависимости ..."
        $rc = Invoke-Logged $venvPy @("-m", "pip", "install", "--disable-pip-version-check", "-q", "-r", "requirements.txt")
        if ($rc -ne 0) { throw "pip install завершился с ошибкой (код $rc)" }
        Set-Content -Path $stamp -Value $reqHash -Encoding ascii
    }

    if (-not (Test-Path ".env")) {
        Copy-Item ".env.example" ".env"
        Write-Log "Создан .env из .env.example: впишите LLM_API_KEY и LLM_MODEL (чат и бенчмарки без ключа не заработают)." Yellow
    }

    $sandbox = $env:HARNESS_SANDBOX
    if (-not $sandbox) {
        $m = Select-String -Path ".env" -Pattern '^\s*HARNESS_SANDBOX\s*=\s*(\S+)' -ErrorAction SilentlyContinue | Select-Object -First 1
        if ($m) { $sandbox = $m.Matches[0].Groups[1].Value } else { $sandbox = "docker" }
    }
    if ($sandbox -eq "docker") {
        Write-Log "Проверяю Docker-песочницу (первый раз образ собирается ~1-2 минуты) ..."
        $rc = Invoke-Logged $venvPy @("-m", "harness.sandbox", "--build", "--cleanup")
        if ($rc -ne 0) {
            throw "Docker-песочница недоступна. Запустите Docker Desktop и повторите, или работайте без изоляции: добавьте в .env строку HARNESS_SANDBOX=none"
        }
    } else {
        Write-Log "ВНИМАНИЕ: HARNESS_SANDBOX=$sandbox — команды агента будут выполняться прямо на этом компьютере." Yellow
    }

    $probe = New-Object System.Net.Sockets.TcpClient
    try { $busy = $probe.ConnectAsync("127.0.0.1", $Port).Wait(500) } catch { $busy = $false } finally { $probe.Close() }
    if ($busy) {
        throw "Порт $Port занят: вероятно, интерфейс уже запущен — откройте http://127.0.0.1:$Port/ или запустите с другим портом: .\start.ps1 -Port 9000"
    }

    $uiArgs = @("-u", "-m", "harness.ui", "--port", "$Port")
    if (-not $NoBrowser) { $uiArgs += "--open" }
    Write-Log "Интерфейс: http://127.0.0.1:$Port/  (остановить: Ctrl+C)" Green
    $exitCode = Invoke-Logged $venvPy $uiArgs
    if ($exitCode -ne 0) { throw "Сервер завершился с кодом $exitCode" }
} catch {
    $exitCode = 1
    Write-Log "ОШИБКА: $($_.Exception.Message)" Red
    Write-Host "Подробности в $log"
    Read-Host "Нажмите Enter, чтобы закрыть окно" | Out-Null
}
exit $exitCode
