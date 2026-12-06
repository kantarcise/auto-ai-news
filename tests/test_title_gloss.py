import copy
import json
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import MagicMock, Mock

from scripts.briefing_schema import load_briefing, validate_briefing
from scripts.title_gloss import (
    GLOSS_MODEL,
    MAX_DAILY_GLOSSES,
    MAX_GLOSS_CHARS,
    REQUEST_TIMEOUT_SECONDS,
    enrich_briefing_title_glosses,
    format_title_gloss,
    needs_english_gloss,
    render_title_with_gloss,
    request_title_gloss,
    validate_title_gloss,
)

SAMPLE_BRIEFING_PATH = Path(__file__).parent / "fixtures" / "sample_briefing.json"


class TitleGlossDetectionTest(unittest.TestCase):
    def test_detects_korean_japanese_chinese_and_cyrillic_titles(self):
        non_english = [
            "JuiceFS P2P 워밍업 - GPU 노드들이 캐시를 서로 나눠 채우게 하기",
            "실시간 대화부터 긴 녹음 처리까지 지원하는 Kanana-2-audio-encoder 개발기",
            "OpenAI GPT-5.2とClaude 4の比較",
            "LLMにおけるRAGの評価手法",
            "大模型推理加速实战：vLLM 0.8 性能基准测试",
            "Новый релиз модели Llama 4 для локального запуска",
            "日本語タイトル",
        ]
        for title in non_english:
            with self.subTest(title=title):
                self.assertTrue(needs_english_gloss(title))

    def test_skips_english_diacritics_emojis_and_sparse_symbols(self):
        english_or_non_alpha = [
            "Beyond the semantic model: composable metrics for AI agents",
            "Introducing MedGemma 2: Our most capable open model",
            "🚀 GPT-5 is here! 🎉",
            "Café & naïve résumé: AI in 2026",
            "Introducing α-Evolve: scaling RL",
            "μs latency optimization in CUDA kernels",
            "🚀🔥✨",
            "12345 67890",
            "",
            "   ",
        ]
        for title in english_or_non_alpha:
            with self.subTest(title=title):
                self.assertFalse(needs_english_gloss(title))
        self.assertFalse(needs_english_gloss(None))  # type: ignore[arg-type]


class TitleGlossValidationTest(unittest.TestCase):
    def test_accepts_valid_glosses_preserving_numbers_and_versions(self):
        cases = [
            (
                "JuiceFS P2P 워밍업 - GPU 노드들이 캐시를 서로 나눠 채우게 하기",
                "JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes",
            ),
            (
                "실시간 대화부터 긴 녹음 처리까지 지원하는 Kanana-2-audio-encoder 개발기",
                "Building Kanana-2-audio-encoder for Real-Time Dialogue and Long Recordings",
            ),
            (
                "大模型推理加速实战：vLLM 0.8.2 性能基准测试",
                "Practical LLM Inference Acceleration: vLLM 0.8.2 Performance Benchmark",
            ),
            (
                "4.7배 빠른 10노드 GPU 워밍업",
                "10-node GPU warmup that is 4.7x faster",
            ),
            (
                "1,000개 GPU 클러스터 운영기",
                "Operating a 1000-GPU Cluster",
            ),
            (
                "AI 모델 성능 비교",
                "Comparing AI Model Performance\n",
            ),
        ]
        for original, candidate in cases:
            with self.subTest(original=original):
                self.assertEqual(
                    validate_title_gloss(original, candidate), candidate.strip()
                )

    def test_rejects_dropped_or_mutated_numbers_and_versions(self):
        cases = [
            (
                "Qwen2.5-72B 성능 분석",
                "Qwen2.6-72B Performance Analysis",
            ),
            (
                "Qwen2.5-72B 성능 분석",
                "Qwen2.5 Performance Analysis",
            ),
            (
                "vLLM 0.8.2 性能基准测试",
                "vLLM 0.8 Performance Benchmark",
            ),
            (
                "실시간 대화부터 긴 녹음 처리까지 지원하는 Kanana-2-audio-encoder 개발기",
                "Building Kanana audio encoder for real-time dialogue",
            ),
            (
                "모델 2.5 대 2.5 비교",
                "Comparing Model 2.5",
            ),
            (
                "모델 2 출시",
                "Model 2 launches with 90% accuracy",
            ),
        ]
        for original, candidate in cases:
            with self.subTest(candidate=candidate):
                self.assertIsNone(validate_title_gloss(original, candidate))

    def test_rejects_non_printable_overlong_non_latin_or_untranslated_glosses(self):
        original = "大模型推理加速实战"
        exact_200 = "A" * MAX_GLOSS_CHARS
        self.assertEqual(validate_title_gloss(original, exact_200), exact_200)
        invalid_candidates = [
            "A" * (MAX_GLOSS_CHARS + 1),
            "Line 1\nLine 2",
            "Hello\x00World",
            "Hello\ud800World",
            "12345",
            "大模型推理加速实战",
            "JuiceFS P2P 워밍업 - GPU 노드들이 캐시를 서로 나눠 채우게 하기",
            "   ",
            "",
            None,
        ]
        for candidate in invalid_candidates:
            with self.subTest(candidate=repr(candidate)):
                self.assertIsNone(validate_title_gloss(original, candidate))
        self.assertIsNone(validate_title_gloss(None, "Valid English Title"))  # type: ignore[arg-type]


class TitleGlossRequestTest(unittest.TestCase):
    def test_requests_gemma_with_expected_parameters(self):
        opener = MagicMock()
        read = opener.open.return_value.__enter__.return_value.read
        choice = {
            "finish_reason": "stop",
            "message": {
                "content": "JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes",
                "reasoning_content": "unused",
            },
        }
        body = {"success": True, "result": {"choices": [choice]}}
        read.return_value = json.dumps(body).encode("utf-8")

        result = request_title_gloss(
            opener,
            "a" * 32,
            "secret-token",
            "JuiceFS P2P 워밍업 - GPU 노드들이 캐시를 서로 나눠 채우게 하기",
        )
        self.assertEqual(result, "JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes")

        request = opener.open.call_args.args[0]
        self.assertEqual(
            opener.open.call_args.kwargs["timeout"], REQUEST_TIMEOUT_SECONDS
        )
        self.assertIn(GLOSS_MODEL, request.full_url)
        payload = json.loads(request.data)
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(payload["temperature"], 0)

        choice["finish_reason"] = "length"
        read.return_value = json.dumps(body).encode("utf-8")
        self.assertIsNone(request_title_gloss(opener, "a" * 32, "secret-token", "제목"))

    def test_rejects_oversized_or_unsuccessful_responses(self):
        opener = MagicMock()
        read = opener.open.return_value.__enter__.return_value.read

        read.return_value = b"x" * 16_001
        with self.assertRaises(ValueError):
            request_title_gloss(opener, "a" * 32, "secret-token", "제목")

        read.return_value = json.dumps({"success": False}).encode("utf-8")
        with self.assertRaises(ValueError):
            request_title_gloss(opener, "a" * 32, "secret-token", "제목")


class TitleGlossRenderingTest(unittest.TestCase):
    def test_renders_original_title_intact_with_escaped_gloss(self):
        rendered = render_title_with_gloss(
            "JuiceFS P2P 워밍업",
            url="https://d2.naver.com/helloworld/9583491",
            gloss="JuiceFS P2P Warmup <GPU> *cache*",
        )
        self.assertEqual(
            rendered,
            "[JuiceFS P2P 워밍업](https://d2.naver.com/helloworld/9583491) "
            "_(English: JuiceFS P2P Warmup &lt;GPU&gt; \\*cache\\*)_",
        )

    def test_omits_gloss_when_missing_or_blank(self):
        self.assertEqual(format_title_gloss(None), "")
        self.assertEqual(format_title_gloss("   "), "")
        self.assertEqual(
            render_title_with_gloss("Plain *Title*", gloss=None),
            "Plain \\*Title\\*",
        )


class TitleGlossBriefingEnrichmentTest(unittest.TestCase):
    def test_enriches_sample_briefing_fixture(self):
        original = load_briefing(SAMPLE_BRIEFING_PATH)
        snapshot_before = copy.deepcopy(original)

        translations = {
            "JuiceFS P2P 워밍업 - GPU 노드들이 캐시를 서로 나눠 채우게 하기": (
                "JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes"
            ),
            "실시간 대화부터 긴 녹음 처리까지 지원하는 Kanana-2-audio-encoder 개발기": (
                "Building Kanana-2-audio-encoder for Real-Time Dialogue and Long Recordings"
            ),
        }
        translate = Mock(side_effect=lambda title: translations[title])

        enriched, status = enrich_briefing_title_glosses(original, translate)
        self.assertEqual(original, snapshot_before)
        validate_briefing(enriched)
        self.assertEqual(
            status,
            {
                "eligible": 2,
                "attempts": 2,
                "glossed": 2,
                "skipped": 0,
                "capped": 0,
            },
        )
        self.assertEqual(translate.call_count, 2)
        glossed_by_id = {
            story["id"]: story["title_gloss"]
            for story in enriched["stories"]
            if story["title_gloss"] is not None
        }
        self.assertEqual(
            glossed_by_id,
            {
                3755: "JuiceFS P2P Warmup: Sharing Cache Across GPU Nodes",
                3775: "Building Kanana-2-audio-encoder for Real-Time Dialogue and Long Recordings",
            },
        )

    def test_caps_daily_glosses_and_silently_skips_provider_failures(self):
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        non_english_titles = [
            "모델 1 성능 분석",
            "모델 2 성능 분석",
            "モデル 3 の評価手法",
            "大模型 4 推理加速",
            "Модель 5 релиз",
            "모델 6 성능 분석",
            "모델 7 성능 분석",
        ]
        for idx, title in enumerate(non_english_titles):
            briefing["stories"][idx]["title"] = title
            briefing["stories"][idx]["title_gloss"] = None
        for story in briefing["stories"][len(non_english_titles) :]:
            story["title"] = f"English story {story['rank']}"
            story["title_gloss"] = None

        translate = Mock(
            side_effect=[
                "Model 1 Performance Analysis",
                urllib.error.HTTPError(
                    "https://api.cloudflare.com", 429, "", None, None
                ),
                "Model 99 Evaluation Method",  # mismatched number -> skipped
                TimeoutError("timed out"),
                "Model 5 Release",
            ]
        )

        enriched, status = enrich_briefing_title_glosses(briefing, translate)
        validate_briefing(enriched)
        self.assertEqual(translate.call_count, MAX_DAILY_GLOSSES)
        self.assertEqual(
            status,
            {
                "eligible": 7,
                "attempts": MAX_DAILY_GLOSSES,
                "glossed": 2,
                "skipped": 3,
                "capped": 2,
            },
        )
        self.assertEqual(
            enriched["stories"][0]["title_gloss"], "Model 1 Performance Analysis"
        )
        self.assertIsNone(enriched["stories"][1]["title_gloss"])
        self.assertIsNone(enriched["stories"][2]["title_gloss"])
        self.assertIsNone(enriched["stories"][3]["title_gloss"])
        self.assertEqual(enriched["stories"][4]["title_gloss"], "Model 5 Release")
        self.assertIsNone(enriched["stories"][5]["title_gloss"])
        self.assertIsNone(enriched["stories"][6]["title_gloss"])

    def test_preserves_existing_title_gloss_without_calling_provider(self):
        briefing = load_briefing(SAMPLE_BRIEFING_PATH)
        briefing["stories"][6]["title_gloss"] = "Existing JuiceFS P2P Gloss"
        translate = Mock(
            return_value="Building Kanana-2-audio-encoder for Real-Time Dialogue"
        )
        enriched, status = enrich_briefing_title_glosses(briefing, translate)
        self.assertEqual(translate.call_count, 1)
        self.assertEqual(status["glossed"], 1)
        self.assertEqual(
            enriched["stories"][6]["title_gloss"], "Existing JuiceFS P2P Gloss"
        )


if __name__ == "__main__":
    unittest.main()
