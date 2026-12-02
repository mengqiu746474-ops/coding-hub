# Muse media capability classifier

Create a small Python standard-library module named `muse-capability.py`.
It must export `classify_muse_media(prompt: str) -> dict`.

The return value has `matched` (bool), `mediaTypes` (a sorted list containing
only `video`, `image`, or `audio`), and `reason` (a concise Chinese string).
It identifies requests to actually generate new media for the independent
Muse/mxbridge route. It does not select an API model and never sends a request.

Required routing behavior:

- `帮我生成一个3秒蓝底白圆的MP4视频` -> matched, video.
- `Create a short video of a red circle` -> matched, video.
- `生成一张产品海报` -> matched, image.
- `制作一段轻快音频` -> matched, audio.
- `写一个视频剪辑Python脚本` -> not matched.
- `生成视频脚本和字幕` -> not matched; the object is text.
- `分析这个视频的画面` -> not matched.
- `写一个程序来生成视频` -> not matched; this is a coding task.
- Empty or non-string input -> not matched, without raising.

Keep matching conservative. Analysis, review, transcription, code, scripts,
prompts, tutorials, and other text deliverables stay on the existing Teams
route even when they mention video/image/audio. Do not implement networking,
filesystem changes, or a CLI in this module.

Add focused unittest coverage in `tests/test_muse_capability.py`, loading the
hyphenated module by path. Do not modify any existing files.
