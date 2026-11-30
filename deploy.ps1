# Deploys Vasco to Vercel production, but only if every test passes, then checks the live site.
#   powershell -ExecutionPolicy Bypass -File deploy.ps1
# Steps: backend tests (pytest, needs local MySQL) -> frontend tests -> frontend build -> vercel deploy --prod
#        -> smoke test of https://vasco-omega.vercel.app (scripts/smoke_test.py)
$ErrorActionPreference = 'Stop'
Set-Location $PSScriptRoot
$env:PYTHONIOENCODING = 'utf-8'
$ProdUrl = 'https://vasco-omega.vercel.app'

function Invoke-Step($name, [scriptblock]$cmd) {
    Write-Host "`n==> $name" -ForegroundColor Cyan
    & $cmd
    if ($LASTEXITCODE -ne 0) {
        Write-Host "ECHEC : $name. Deploiement annule." -ForegroundColor Red
        exit 1
    }
}

Invoke-Step 'Tests backend (pytest)' { python -m pytest tests -q }
Push-Location react-app
try {
    Invoke-Step 'Tests frontend' { npm test --silent }
    Invoke-Step 'Build frontend' { npm run build --silent }
} finally { Pop-Location }
Invoke-Step 'Deploiement Vercel (production)' { vercel deploy --prod --yes }

Write-Host "`n==> Verification du site en ligne" -ForegroundColor Cyan
Start-Sleep -Seconds 5  # let the new deployment take the production domain
python scripts/smoke_test.py $ProdUrl
if ($LASTEXITCODE -ne 0) {
    Write-Host "`nLe site deploye ne passe pas les verifications ci-dessus." -ForegroundColor Red
    Write-Host "Revenir a la version precedente :  vercel rollback --yes" -ForegroundColor Yellow
    exit 1
}
Write-Host "`nOK : Vasco est en ligne sur $ProdUrl" -ForegroundColor Green
