param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath,

    [string]$Prompt,

    [ValidateSet('low', 'medium', 'high', 'xhigh', 'max')]
    [string]$ReasoningEffort = 'medium'
)

$ErrorActionPreference = 'Stop'

$resolved = Resolve-Path -LiteralPath $ProjectPath -ErrorAction Stop
if ($resolved.Count -ne 1 -or -not (Test-Path -LiteralPath $resolved.ProviderPath -PathType Container)) {
    throw "项目路径必须是一个实际存在的目录：$ProjectPath"
}

$codex = Get-Command codex -ErrorAction Stop
$arguments = @(
    '-C', $resolved.ProviderPath,
    '-m', 'gpt-6-luna',
    '-c', "model_reasoning_effort=`"$ReasoningEffort`""
)

if (-not [string]::IsNullOrWhiteSpace($Prompt)) {
    $arguments += $Prompt
}

& $codex.Source @arguments
exit $LASTEXITCODE
