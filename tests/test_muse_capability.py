from __future__ import annotations

import importlib.util
import sys
import unittest
from pathlib import Path


SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "skills"
    / "task-model-routing"
    / "scripts"
    / "muse-capability.py"
)
SPEC = importlib.util.spec_from_file_location("muse_capability_test_target", SCRIPT)
capability = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = capability
SPEC.loader.exec_module(capability)


class MuseCapabilityTests(unittest.TestCase):
    def assert_route(self, prompt, matched, media_types=None):
        result = capability.classify_muse_media(prompt)
        self.assertEqual(result["matched"], matched, result)
        self.assertEqual(result["mediaTypes"], media_types or [], result)

    def test_new_video_generation_chinese(self):
        self.assert_route("帮我生成一个3秒蓝底白圆的MP4视频", True, ["video"])

    def test_new_video_generation_english(self):
        self.assert_route("Create a short video of a red circle", True, ["video"])

    def test_new_image_generation(self):
        self.assert_route("生成一张产品海报", True, ["image"])

    def test_new_audio_generation(self):
        self.assert_route("制作一段轻快音频", True, ["audio"])

    def test_video_coding_is_not_media_generation(self):
        self.assert_route("写一个视频剪辑Python脚本", False)

    def test_video_script_is_text(self):
        self.assert_route("生成视频脚本和字幕", False)

    def test_video_analysis_is_not_generation(self):
        self.assert_route("分析这个视频的画面", False)

    def test_excluded_audio_is_not_an_additional_output(self):
        self.assert_route("Generate a video with no audio", True, ["video"])
        self.assert_route("生成视频，不要音频", True, ["video"])

    def test_program_that_generates_video_is_coding(self):
        self.assert_route("写一个程序来生成视频", False)

    def test_video_tutorial_is_not_generation(self):
        self.assert_route("怎么做视频", False)

    def test_empty_and_non_string_are_safe(self):
        self.assert_route("", False)
        self.assert_route(None, False)


if __name__ == "__main__":
    unittest.main()
