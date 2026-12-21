# PowerShell entry point for CommerceMind infra operations.
# - `pull` uses the Dify-style flow: `docker compose --profile "*" pull`.
# - Other actions explicitly invoke Windows Git Bash (NOT WSL bash), avoiding WSL proxy issues.
#
# Usage (from E:\Study\CommerceMind\infra):
#   .\scripts\cm.ps1 pull
#   .\scripts\cm.ps1 pull --check
#   .\scripts\cm.ps1 preflight
#   .\scripts\cm.ps1 start all
#   .\scripts\cm.ps1 verify
#   .\scripts\cm.ps1 stop langfuse
param(
  [Parameter(Mandatory = $true, Position = 0)]
  [ValidateSet('pull', 'preflight', 'start', 'stop', 'verify')]
  [string]$Action,
  [Parameter(ValueFromRemainingArguments = $true)]
  [string[]]$Rest
)

$ErrorActionPreference = 'Stop'
$root = (Resolve-Path (Join-Path $PSScriptRoot '..')).Path
$envFile = Join-Path $root '.env'
if (-not (Test-Path -LiteralPath $envFile)) {
  Write-Host "ERROR: .env not found: $envFile" -ForegroundColor Red
  exit 1
}

$envMap = @{}
foreach ($line in Get-Content -LiteralPath $envFile -Encoding UTF8) {
  if ($line -match '^\s*([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
    $envMap[$Matches[1]] = $Matches[2].Trim()
  }
}
$project = $envMap['COMPOSE_PROJECT_NAME']
if ([string]::IsNullOrWhiteSpace($project)) { $project = 'cm_dev' }

if ($Action -eq 'pull') {
  $composeBase = @(
    'compose', '--env-file', $envFile, '-p', $project,
    '--project-directory', $root, '-f', (Join-Path $root 'compose.yaml'), '--profile', '*'
  )
  if ($null -ne $Rest -and ($Rest -contains '--check')) {
    & docker @composeBase config --images | Sort-Object -Unique
    exit 0
  }
  Write-Host "[cm] docker compose pull (same style as Dify official compose flow)" -ForegroundColor DarkGray
  $allServices = @(& docker @composeBase config --services)
  $pullServices = $allServices
  $minioImg = $envMap['MINIO_IMAGE']
  if (-not [string]::IsNullOrWhiteSpace($minioImg)) {
    & docker image inspect $minioImg *> $null
    if ($LASTEXITCODE -eq 0) {
      Write-Host "[cm] local $minioImg found; skipping minio/minio-init pull" -ForegroundColor DarkGray
      $pullServices = @($allServices | Where-Object { $_ -ne 'minio' -and $_ -ne 'minio-init' })
    }
  }
  & docker @composeBase pull @pullServices
  if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
  Write-Host "All missing images pulled. Next: .\scripts\cm.ps1 preflight" -ForegroundColor Green
  exit 0
}

# ----- Other actions: invoke Windows Git Bash explicitly (not WSL bash) -----
$drive = $root.Substring(0, 1).ToLower()
$restPath = $root.Substring(2).Replace('\', '/')
$posixRoot = '/' + $drive + $restPath

$candidates = New-Object System.Collections.Generic.List[string]
$candidates.Add('D:\git\Git\bin\bash.exe')
$candidates.Add('C:\Program Files\Git\bin\bash.exe')
$candidates.Add('C:\Program Files (x86)\Git\bin\bash.exe')
$gitCmd = Get-Command git -ErrorAction SilentlyContinue
if ($null -ne $gitCmd) {
  $gitExeDir = Split-Path $gitCmd.Source -Parent
  $gitRoot = Split-Path $gitExeDir -Parent
  if ($null -ne $gitRoot) { $candidates.Add((Join-Path $gitRoot 'bin\bash.exe')) }
}
$bash = $null
foreach ($c in $candidates) {
  if (Test-Path -LiteralPath $c) { $bash = $c; break }
}
if ($null -eq $bash) {
  Write-Host 'ERROR: Git Bash (bash.exe) was not found. Install Git for Windows or run from a Git Bash terminal.' -ForegroundColor Red
  exit 1
}

$scriptName = switch ($Action) {
  'preflight' { 'preflight.sh' }
  'start'     { 'start.sh' }
  'stop'      { 'stop.sh' }
  'verify'    { 'verify.sh' }
}
$quotedArgs = @()
if ($null -ne $Rest) {
  foreach ($a in $Rest) {
    if ($null -ne $a -and $a.Length -gt 0) {
      $quotedArgs += "'" + ($a -replace "'", "'\''") + "'"
    }
  }
}
$cmd = "cd '$posixRoot' && exec bash 'scripts/$scriptName'"
if ($quotedArgs.Count -gt 0) { $cmd = $cmd + ' ' + ($quotedArgs -join ' ') }

Write-Host "[cm] Windows Git Bash: $bash" -ForegroundColor DarkGray
Write-Host "[cm] action: $Action $($Rest -join ' ')" -ForegroundColor DarkGray
& $bash --noprofile --norc -c $cmd
exit $LASTEXITCODE
