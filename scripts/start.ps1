[CmdletBinding()]
param(
    [string]$BindHost = "",
    [int]$Port = 0,
    [switch]$Open
)

$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $root

$python = Join-Path $root '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python)) {
    $command = Get-Command python -ErrorAction SilentlyContinue
    if ($null -eq $command) {
        throw 'Python 3.10+ was not found. Create .venv and install requirements first, or set SOULMATE_PY.'
    }
    $python = $command.Source
}

$arguments = @('-m', 'soulmate')
if ($BindHost) { $arguments += @('--host', $BindHost) }
if ($Port -gt 0) { $arguments += @('--port', [string]$Port) }
if ($Open) { $arguments += '--open' }

& $python @arguments
exit $LASTEXITCODE
