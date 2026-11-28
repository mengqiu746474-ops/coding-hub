$ErrorActionPreference = 'Stop'

$root = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $root 'Start-ProjectTask.ps1'
$tempBase = [System.IO.Path]::GetFullPath([System.IO.Path]::GetTempPath()).TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
$tempRoot = Join-Path $tempBase ('project-task launcher test ' + [guid]::NewGuid().ToString('N'))
$project = Join-Path $tempRoot 'project with spaces'
$safeToCleanup = $false

New-Item -ItemType Directory -Path $project -Force | Out-Null
$resolvedTempBase = (Resolve-Path -LiteralPath $tempBase).ProviderPath.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
$resolvedTempRoot = (Resolve-Path -LiteralPath $tempRoot).ProviderPath.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
$tempChildPrefix = $resolvedTempBase + [System.IO.Path]::DirectorySeparatorChar
if (-not [System.IO.Path]::IsPathRooted($resolvedTempRoot) -or
    -not $resolvedTempRoot.StartsWith($tempChildPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
    throw 'Refusing to use a test directory outside TEMP.'
}
$safeToCleanup = $true

try {
    $quotedPrompt = '-Fix the "quoted" value and keep C:\work\file.txt intact.'
    $preview = & $launcher -ProjectPath $project -Prompt $quotedPrompt -Preview
    if ($preview.ProjectPath -ne (Resolve-Path -LiteralPath $project).ProviderPath) {
        throw 'Preview did not return the resolved project directory.'
    }
    if ($preview.Arguments.Count -ne 4 -or
        $preview.Arguments[0] -ne '-C' -or
        $preview.Arguments[1] -ne $preview.ProjectPath -or
        $preview.Arguments[2] -cne '--' -or
        $preview.Arguments[3] -cne $quotedPrompt) {
        throw 'Project path or quoted prompt was not preserved as individual arguments.'
    }

    $defaultPreview = & $launcher -ProjectPath $project -Preview
    if (($defaultPreview.Arguments -join '|') -ne ('-C|' + $defaultPreview.ProjectPath)) {
        throw 'Omitted model or reasoning effort unexpectedly added override arguments.'
    }

    $explicitPreview = & $launcher -ProjectPath $project -Prompt '-task' -Model 'custom/model' -ReasoningEffort high -Preview
    $expected = @('-C', $explicitPreview.ProjectPath, '-m', 'custom/model', '-c', 'model_reasoning_effort="high"', '--', '-task')
    if ($explicitPreview.Arguments.Count -ne $expected.Count) {
        throw 'Explicit options produced an unexpected argument count.'
    }
    for ($i = 0; $i -lt $expected.Count; $i++) {
        if ($explicitPreview.Arguments[$i] -cne $expected[$i]) {
            throw "Explicit option argument mismatch at index $i."
        }
    }

    $file = Join-Path $project 'not-a-directory.txt'
    Set-Content -LiteralPath $file -Value 'fixture'
    $rejectedFilePath = $false
    try {
        & $launcher -ProjectPath $file -Preview | Out-Null
    }
    catch {
        $rejectedFilePath = $true
    }
    if (-not $rejectedFilePath) {
        throw 'A file path was accepted as a project directory.'
    }

    $rejectedEmptyModel = $false
    try {
        & $launcher -ProjectPath $project -Model '' -Preview | Out-Null
    }
    catch {
        $rejectedEmptyModel = $true
    }
    if (-not $rejectedEmptyModel) {
        throw 'An explicitly empty model was accepted.'
    }

    'Launcher tests passed.'
}
finally {
    if ($safeToCleanup) {
        $resolvedForCleanup = (Resolve-Path -LiteralPath $tempRoot).ProviderPath.TrimEnd([System.IO.Path]::DirectorySeparatorChar, [System.IO.Path]::AltDirectorySeparatorChar)
        if (-not [System.IO.Path]::IsPathRooted($resolvedForCleanup) -or
            -not $resolvedForCleanup.StartsWith($tempChildPrefix, [System.StringComparison]::OrdinalIgnoreCase)) {
            throw 'Refusing recursive cleanup outside TEMP.'
        }
        Remove-Item -LiteralPath $resolvedForCleanup -Recurse -Force
    }
}
