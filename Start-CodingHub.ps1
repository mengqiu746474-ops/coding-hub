param(
    [Alias("Host")]
    [string]$ListenHost = "127.0.0.1",
    [int]$Port = 8767,
    [string]$Token = ""
)

$ErrorActionPreference = "Stop"
$hubRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$script = Join-Path $hubRoot "plugins\coding-hub\scripts\coding_hub.py"

if (-not (Test-Path -LiteralPath $script -PathType Leaf)) {
    throw "找不到控制台入口：$script"
}

$arguments = @($script, "console", "--execute", "--host", $ListenHost, "--port", "$Port")
if ($Token) {
    $env:CODING_HUB_TOKEN = $Token
}

python @arguments
exit $LASTEXITCODE
