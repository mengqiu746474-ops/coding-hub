"""Conservative detection of requests to generate new media with Muse."""

from __future__ import annotations

import re


MEDIA_PATTERNS = {
    "audio": re.compile(r"音频|音乐|配音|音效|\b(?:audio|music|sound)\b", re.I),
    "image": re.compile(
        r"图片|图像|海报|封面|插画|照片|壁纸|"
        r"\b(?:image|picture|poster|illustration|photo|wallpaper)\b",
        re.I,
    ),
    "video": re.compile(
        r"视频|短片|动画|\b(?:video|mp4|animation|clip)\b", re.I
    ),
}
GENERATION = re.compile(
    r"生成|制作|创作|创建|绘制|渲染|合成|出图|"
    r"(?:帮|请|给我|为我|帮我|替我).{0,8}做|"
    r"\b(?:generate|create|produce|make|render|draw|compose)\b",
    re.I,
)
TEXT_OR_CODE = re.compile(
    r"脚本|代码|程序|教程|提示词|文案|剧本|字幕|方案|"
    r"\b(?:python|code|script|prompt|tutorial|subtitle)s?\b",
    re.I,
)
ANALYSIS = re.compile(
    r"分析|审查|总结|转录|识别|解释|解读|怎么|如何|"
    r"\b(?:analy[sz]e|review|summari[sz]e|transcribe|explain|how\s+to)\b",
    re.I,
)
NEGATED_MEDIA = re.compile(
    r"(?:不要|无需|不含|没有|无|without|no|exclude)\s*$", re.I
)


def empty(reason: str) -> dict:
    return {"matched": False, "mediaTypes": [], "reason": reason}


def classify_muse_media(prompt: str) -> dict:
    if not isinstance(prompt, str) or not prompt.strip():
        return empty("空任务不选择 Muse 媒体路由")
    media_types = sorted(
        name
        for name, pattern in MEDIA_PATTERNS.items()
        if mentioned_media(prompt, pattern)
    )
    if not media_types:
        return empty("没有明确的新媒体输出类型")
    if TEXT_OR_CODE.search(prompt):
        return empty("代码、脚本或其他文本交付物保留在 Teams 路由")
    if ANALYSIS.search(prompt):
        return empty("分析、教程或既有媒体理解不等于生成新媒体")
    if not GENERATION.search(prompt):
        return empty("没有明确的新媒体生成动词")
    return {
        "matched": True,
        "mediaTypes": media_types,
        "reason": "明确要求生成新的" + "、".join(media_types) + "，选择 Muse/mxbridge",
    }


def mentioned_media(prompt: str, pattern: re.Pattern) -> bool:
    for match in pattern.finditer(prompt):
        prefix = prompt[max(0, match.start() - 12):match.start()]
        if not NEGATED_MEDIA.search(prefix):
            return True
    return False
