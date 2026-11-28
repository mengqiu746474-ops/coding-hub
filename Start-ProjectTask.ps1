param(
    [Parameter(Mandatory = $true)]
    [string]$ProjectPath,

    [string]$Prompt,

    [ValidateNotNullOrEmpty()]
    [string]$Model,

    [ValidateSet('low', 'medium', 'high', 'xhigh', 'max')]
    [string]$ReasoningEffort,

    [switch]$Preview
)

$ErrorActionPreference = 'Stop'

$resolvedPaths = @(Resolve-Path -LiteralPath $ProjectPath -ErrorAction Stop)
if ($resolvedPaths.Count -ne 1) {
    throw "项目路径必须解析为单个目录：$ProjectPath"
}

$resolved = $resolvedPaths[0]
if ($resolved.Provider.Name -ne 'FileSystem' -or
    -not (Test-Path -LiteralPath $resolved.ProviderPath -PathType Container)) {
    throw "项目路径必须是一个实际存在的文件系统目录：$ProjectPath"
}

$arguments = @('-C', $resolved.ProviderPath)
if ($PSBoundParameters.ContainsKey('Model')) {
    $arguments += @('-m', $Model)
}
if ($PSBoundParameters.ContainsKey('ReasoningEffort')) {
    $arguments += @('-c', "model_reasoning_effort=`"$ReasoningEffort`"")
}
if ($PSBoundParameters.ContainsKey('Prompt')) {
    $arguments += @('--', $Prompt)
}

if ($Preview) {
    [pscustomobject]@{
        Executable = 'codex'
        ProjectPath = $resolved.ProviderPath
        Arguments = [string[]]$arguments
    }
    return
}

$codex = Get-Command codex -ErrorAction Stop
& $codex.Source @arguments
exit $LASTEXITCODE
