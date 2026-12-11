param([string]$ListenAddress = '127.0.0.1', [int]$Port = 8000)
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath $PSScriptRoot
if (Test-Path -LiteralPath '.env') {
    foreach ($line in Get-Content -LiteralPath '.env' -Encoding utf8) {
        if ($line -match '^\s*(ADMIN_PASSWORD|PUBLIC_URL|SECURE_COOKIE|DATA_DIR|DATABASE_URL|REMOTE_SYNC_INTERVAL|ACCOUNT_KEEPALIVE_INTERVAL)=(.*)$') {
            [Environment]::SetEnvironmentVariable($Matches[1], $Matches[2].Trim().Trim('"').Trim("'"), 'Process')
        }
    }
}
if (-not (Test-Path -LiteralPath '.venv/Scripts/python.exe')) {
    python -m venv .venv
    if ($LASTEXITCODE -ne 0) { throw '创建虚拟环境失败，需要 Python 3.11+' }
    & .venv/Scripts/python.exe -m pip install -r requirements.lock
    if ($LASTEXITCODE -ne 0) { throw '安装依赖失败' }
    & .venv/Scripts/python.exe -m pip install --no-deps -e .
    if ($LASTEXITCODE -ne 0) { throw '安装项目失败' }
}
& .venv/Scripts/python.exe -m app --host $ListenAddress --port $Port
exit $LASTEXITCODE
