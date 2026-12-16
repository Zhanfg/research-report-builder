import io
import os
import sys
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_report  # noqa: E402


class EscMdTests(unittest.TestCase):
    def test_escapes_markdown_characters(self):
        self.assertEqual(fetch_report.esc_md("*_#[]`"), r"\*\_\#\[\]\`")

    def test_escapes_html_and_table_characters(self):
        self.assertEqual(fetch_report.esc_md("<script>|x|"), r"\<script\>\|x\|")

    def test_does_not_double_escape_inserted_backslashes(self):
        self.assertEqual(fetch_report.esc_md("\\"), r"\\")
        self.assertEqual(fetch_report.esc_md("\\*"), r"\\\*")

    def test_none_becomes_empty_string(self):
        self.assertEqual(fetch_report.esc_md(None), "")


class RenderReportTests(unittest.TestCase):
    def test_normal_path_and_mappings(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "Alpha",
                "user_name": "Bob",
                "created_at": "2026-01-02T03:04:05Z",
                "status": "done",
                "project_url": "https://example.com/p",
                "source": "web",
                "notes": "goal",
            },
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "memo"},
                {"persona": "chengli", "phase": "collision", "content": ""},
                {"persona": "wenzheng", "phase": "resolution", "content": None},
            ],
        }
        expected = "\n".join(
            [
                "# 研究项目：Alpha",
                "",
                "- 提交人：Bob",
                "- 提交时间：2026-01-02T03:04",
                "- 状态：done",
                "- 链接：https://example.com/p",
                "- 来源：web",
                "",
                "## 研究目标",
                "goal",
                "",
                "## 三角色辩论记录",
                "",
                "### 许岚（探索者 EXPLORER） · 独立 memo",
                "",
                "memo",
                "",
                "### 程砺（哨兵 SENTINEL） · 交换后更新",
                "",
                "（无内容）",
                "",
                "### 闻徵（认知主席 EPISTEMIC_CHAIR） · 认知裁决",
                "",
                "（无内容）",
                "",
            ]
        )
        self.assertEqual(fetch_report.render_report(data), expected)

    def test_skips_non_object_discussions(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                "not an object",
                None,
                42,
                {"persona": "xulan", "phase": "blind", "content": "kept"},
            ],
        }
        out = fetch_report.render_report(data)
        self.assertIn("### 许岚（探索者 EXPLORER） · 独立 memo", out)
        self.assertIn("kept", out)
        self.assertEqual(out.count("### "), 1)

    def test_rejects_not_ok(self):
        with self.assertRaises(fetch_report.ReportError) as ctx:
            fetch_report.render_report({"ok": False, "error": "boom"})
        self.assertIn("boom", str(ctx.exception))

    def test_rejects_missing_research(self):
        with self.assertRaises(fetch_report.ReportError):
            fetch_report.render_report({"ok": True})

    def test_rejects_non_object_research(self):
        with self.assertRaises(fetch_report.ReportError):
            fetch_report.render_report({"ok": True, "research": []})

    def test_rejects_non_list_discussions(self):
        with self.assertRaises(fetch_report.ReportError):
            fetch_report.render_report(
                {"ok": True, "research": {}, "discussions": {}}
            )

    def test_rejects_non_object_payload(self):
        with self.assertRaises(fetch_report.ReportError):
            fetch_report.render_report([])


class ResearchIdValidationTests(unittest.TestCase):
    def test_accepts_positive_digits(self):
        self.assertEqual(fetch_report.validate_research_id("1"), 1)
        self.assertEqual(fetch_report.validate_research_id("007"), 7)

    def test_main_rejects_invalid_ids_without_request(self):
        for rid in ["", "0", "-1", "+1", " 1", "1 ", "1.0", "abc", "１２３"]:
            with self.subTest(rid=rid):
                stderr = io.StringIO()
                with mock.patch.dict(
                    os.environ, {"RESEARCH_API_BASE": "https://example.com"}
                ), mock.patch.object(
                    fetch_report, "fetch_json"
                ) as fetch, redirect_stderr(
                    stderr
                ):
                    rc = fetch_report.main([rid])
                self.assertEqual(rc, 1)
                fetch.assert_not_called()
                self.assertTrue(stderr.getvalue().strip())

    def test_main_requires_exactly_one_argument(self):
        stderr = io.StringIO()
        with mock.patch.object(fetch_report, "fetch_json") as fetch, redirect_stderr(
            stderr
        ):
            rc = fetch_report.main([])
        self.assertEqual(rc, 1)
        fetch.assert_not_called()
        self.assertIn("usage", stderr.getvalue())


class BaseValidationTests(unittest.TestCase):
    def test_accepts_https_and_local_http_without_trailing_slash(self):
        self.assertEqual(
            fetch_report.validate_base("https://example.com/"),
            "https://example.com",
        )
        self.assertEqual(
            fetch_report.validate_base("http://localhost:8080/"),
            "http://localhost:8080",
        )
        self.assertEqual(
            fetch_report.validate_base("http://127.0.0.1/"),
            "http://127.0.0.1",
        )

    def test_rejects_invalid_or_missing_base(self):
        for base in [
            "",
            "example.com",
            "ftp://example.com",
            "http://example.com",
            "https://",
            "http://[bad",
        ]:
            with self.subTest(base=base):
                with self.assertRaises(ValueError):
                    fetch_report.validate_base(base)

    def test_main_requires_base_without_request(self):
        stderr = io.StringIO()
        with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
            fetch_report, "fetch_json"
        ) as fetch, redirect_stderr(stderr):
            rc = fetch_report.main(["1"])
        self.assertEqual(rc, 1)
        fetch.assert_not_called()
        self.assertIn("RESEARCH_API_BASE", stderr.getvalue())

    def test_main_rejects_insecure_base_without_request(self):
        for base in ["http://example.com", "ftp://example.com"]:
            with self.subTest(base=base):
                stderr = io.StringIO()
                with mock.patch.dict(
                    os.environ, {"RESEARCH_API_BASE": base}
                ), mock.patch.object(
                    fetch_report, "fetch_json"
                ) as fetch, redirect_stderr(
                    stderr
                ):
                    rc = fetch_report.main(["1"])
                self.assertEqual(rc, 1)
                fetch.assert_not_called()
                self.assertTrue(stderr.getvalue().strip())


class ReviewFixTests(unittest.TestCase):
    def test_base_rejects_credentials_query_and_fragment(self):
        for base in [
            "https://user:pass@example.com",
            "https://example.com?x=1",
            "https://example.com#frag",
        ]:
            with self.subTest(base=base):
                with self.assertRaises(ValueError):
                    fetch_report.validate_base(base)

    def test_unknown_persona_and_phase_are_single_line_escaped(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": [
                    {
                        "persona": "evil\n# injected",
                        "phase": "x|y",
                        "content": "hi",
                    }
                ],
            }
        )
        self.assertIn(r"### evil \# injected · x\|y", report)
        self.assertNotIn("\n# injected", report)

    def test_non_string_persona_and_phase_do_not_crash(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": [
                    {"persona": ["x"], "phase": {"a": 1}, "content": "hi"}
                ],
            }
        )
        self.assertIn("hi", report)

    def test_all_non_object_discussions_omit_section(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": ["nope", 42, None],
            }
        )
        self.assertNotIn("三角色辩论记录", report)


if __name__ == "__main__":
    unittest.main()
