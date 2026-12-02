param(
    [string]$CodexHome,
    [string]$BackupRoot,
    [switch]$Preview
)

$ErrorActionPreference = 'Stop'
$hubRoot = $PSScriptRoot
if (-not $CodexHome) {
    $CodexHome = if ($env:CODEX_HOME) { $env:CODEX_HOME } else { Join-Path $env:USERPROFILE '.codex' }
}
$codexDirectory = [IO.Path]::GetFullPath($CodexHome)
$skillDirectory = Join-Path $codexDirectory 'skills\coding-team-auto'
$agentsFile = Join-Path $codexDirectory 'AGENTS.md'
$relativeFiles = @('SKILL.md', 'scripts\team.py', 'references\team-plan.md')
$sourceSkill = Join-Path $hubRoot 'skills\coding-team-auto'
$beginMarker = '<!-- coding-hub-auto-team:start -->'
$endMarker = '<!-- coding-hub-auto-team:end -->'
$rule = @'
<!-- coding-hub-auto-team:start -->
## 自动开发团队入口

用户要求本地软件开发、功能实现或跨文件修复，且目标、方案和修改权限已明确时，自动读取当前 Codex 数据目录下 `skills/coding-team-auto/SKILL.md`，将方案转成有依赖、文件范围和测试的团队任务并启动执行。无需用户每次额外说“分配模型”“使用团队”或手动运行脚本。只讨论、只诊断、查询状态、要求等待或暂停时不启动写入。很小的工作仍可由主代理直接完成，不为团队形式增加调用。

统一的是任务调度，各模型仍保持独立身份和能力边界；不切换宿主模型、不冒充其他模型。普通小任务优先评估非 GPT 快速角色以节约额度，复杂或高风险任务按实际质量需求路由。Muse 不作为自动团队的文本/代码提案成员；新媒体由主代理在团队计划外经统一能力入口派发。主代理负责拆分、验收和失败接管；执行器中断、文件漂移或外部结果未知时先核实。自动执行不增加部署、发布、认证或敏感资料外发权限；目标项目规则和用户当前要求优先。
<!-- coding-hub-auto-team:end -->
'@

foreach ($relativeFile in $relativeFiles) {
    if (-not (Test-Path -LiteralPath (Join-Path $sourceSkill $relativeFile) -PathType Leaf)) {
        throw "技能源文件缺失：$relativeFile"
    }
}
$existing = if (Test-Path -LiteralPath $agentsFile) { [IO.File]::ReadAllText($agentsFile) } else { '' }
$begin = $existing.IndexOf($beginMarker, [StringComparison]::Ordinal)
$end = $existing.IndexOf($endMarker, [StringComparison]::Ordinal)
if (($begin -ge 0) -ne ($end -ge 0) -or ($begin -ge 0 -and $end -lt $begin) -or
    ([regex]::Matches($existing, [regex]::Escape($beginMarker))).Count -gt 1 -or
    ([regex]::Matches($existing, [regex]::Escape($endMarker))).Count -gt 1) {
    throw '全局 AGENTS 自动团队标记不完整或重复；未执行安装，请先核实文件。'
}
if ($begin -ge 0) {
    $updated = $existing.Substring(0, $begin) + $rule + $existing.Substring($end + $endMarker.Length)
} else {
    $updated = $existing.TrimEnd() + "`n`n" + $rule + "`n"
}
if ($Preview) {
    [pscustomobject]@{ HubRoot = $hubRoot; SkillDirectory = $skillDirectory; AgentsFile = $agentsFile; Files = $relativeFiles }
    return
}

$stamp = Get-Date -Format 'yyyyMMdd-HHmmss-fff'
if (-not $BackupRoot) { $BackupRoot = Join-Path $hubRoot 'backups' }
$backupDirectory = Join-Path $BackupRoot "team-skill-$stamp"
New-Item -ItemType Directory -Path $backupDirectory -Force | Out-Null
if (Test-Path -LiteralPath $agentsFile) {
    Copy-Item -LiteralPath $agentsFile -Destination (Join-Path $backupDirectory 'AGENTS.md')
}
if (Test-Path -LiteralPath $skillDirectory) {
    Copy-Item -LiteralPath $skillDirectory -Destination (Join-Path $backupDirectory 'coding-team-auto') -Recurse
}
foreach ($relativeFile in $relativeFiles) {
    $destination = Join-Path $skillDirectory $relativeFile
    New-Item -ItemType Directory -Path (Split-Path -Parent $destination) -Force | Out-Null
    Copy-Item -LiteralPath (Join-Path $sourceSkill $relativeFile) -Destination $destination -Force
}
$utf8 = New-Object System.Text.UTF8Encoding($false)
$locationJson = @{ hubRoot = $hubRoot } | ConvertTo-Json
[IO.File]::WriteAllText((Join-Path $skillDirectory 'hub-location.json'), $locationJson + "`n", $utf8)

[IO.File]::WriteAllText($agentsFile, $updated, $utf8)
[pscustomobject]@{ Installed = $true; SkillDirectory = $skillDirectory; AgentsFile = $agentsFile; BackupDirectory = $backupDirectory; Discovery = '新任务自动发现；当前任务可直接读取技能。无需重启桌面端。' }
