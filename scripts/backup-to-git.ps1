param(
  [string]$Message = ""
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot
Set-Location -LiteralPath $RepoRoot

if (-not (Test-Path (Join-Path $RepoRoot ".git"))) {
  git init -b prism-workbench | Out-Null
}

$Branch = (git rev-parse --abbrev-ref HEAD 2>$null).Trim()
if (-not $Branch -or $Branch -eq "HEAD") { $Branch = "prism-workbench" }

if (-not $Message) {
  $ts = Get-Date -Format "yyyy-MM-dd HH:mm:ss"
  $Message = "chore(backup): sync workbench & component updates ($ts)"
}

git add -A
$status = git status --porcelain
if ($status) {
  git commit -m $Message
  Write-Output "COMMITTED: $Message"
} else {
  Write-Output "NO_CHANGES_TO_COMMIT"
}

$remote = git remote get-url origin 2>$null
if ($remote) {
  git push -u origin $Branch
  Write-Output "PUSHED_TO: $remote (branch=$Branch)"
} else {
  Write-Output "LOCAL_COMMIT_ONLY: No 'origin' remote configured yet."
  Write-Output "Run: git remote add origin https://github.com/mengqiu746474-ops/<your-repo>.git; git push -u origin main"
}
