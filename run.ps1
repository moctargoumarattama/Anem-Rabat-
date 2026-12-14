<#
.SYNOPSIS
    Lance l'application locale ANEM Rabat (FastAPI + Uvicorn) et ouvre le navigateur.
.EXAMPLE
    .\run.ps1
    .\run.ps1 -Port 8080 -NoBrowser
#>
param(
    [int]$Port = 8000,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
Set-Location -LiteralPath $PSScriptRoot

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
$dbPath = Join-Path $PSScriptRoot "data\anemrabat.db"

Write-Host "==================================================" -ForegroundColor DarkGreen
Write-Host "  ANEM Rabat — Démarrage du serveur local" -ForegroundColor Green
Write-Host "==================================================" -ForegroundColor DarkGreen

if (-not (Test-Path $venvPython)) {
    Write-Host "[1/2] Création de l'environnement virtuel .venv..." -ForegroundColor Yellow
    python -m venv .venv
    Write-Host "[2/2] Installation des dépendances..." -ForegroundColor Yellow
    & $venvPython -m pip install -r requirements.txt
}

if (-not (Test-Path $dbPath)) {
    Write-Host "[Init] Initialisation de la base SQLite et optimisation WebP..." -ForegroundColor Yellow
    & $venvPython seed.py
}

$url = "http://127.0.0.1:$Port"
Write-Host ""
Write-Host "  Site public  : $url" -ForegroundColor Cyan
Write-Host "  Back-office  : $url/admin  (dev : admin / anemrabat2026)" -ForegroundColor Cyan
Write-Host "  Arrêt        : Ctrl + C" -ForegroundColor Gray
Write-Host ""

if (-not $NoBrowser) {
    Start-Job -ScriptBlock {
        param($targetUrl)
        Start-Sleep -Seconds 2
        Start-Process $targetUrl
    } -ArgumentList $url | Out-Null
}

& $venvPython -m uvicorn main:app --host 127.0.0.1 --port $Port --reload
