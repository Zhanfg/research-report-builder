import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

import fetch_report  # noqa: E402


class FakeResponse:
    def __init__(self, chunks):
        self._chunks = list(chunks)
        self.read_calls = []

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, size=-1):
        self.read_calls.append(size)
        if self._chunks:
            return self._chunks.pop(0)
        return b""


class FakeOpener:
    def __init__(self, response):
        self.response = response
        self.calls = []

    def __call__(self, req, timeout=None):
        self.calls.append((req, timeout))
        return self.response


@contextmanager
def working_directory(path):
    previous = os.getcwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def offline_payload():
    return {
        "ok": True,
        "research": {
            "project_name": "Offline",
            "user_name": "Tester",
            "created_at": "2026-02-03T04:05:06Z",
            "status": "done",
            "notes": "local goal",
        },
        "discussions": [
            {"persona": "xulan", "phase": "blind", "content": "local memo"}
        ],
    }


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


class BoundedFetchTests(unittest.TestCase):
    def test_fetch_json_reads_in_chunks_with_injected_opener(self):
        payload = json.dumps({"ok": True, "research": {}}).encode("utf-8")
        resp = FakeResponse([payload[:5], payload[5:], b""])
        opener = FakeOpener(resp)
        with mock.patch.object(
            fetch_report, "MAX_RESPONSE_BYTES", 128
        ), mock.patch.object(fetch_report, "READ_CHUNK_SIZE", 4):
            data = fetch_report.fetch_json(
                "https://example.com/news/api/research/1", opener=opener
            )
        self.assertEqual(data, {"ok": True, "research": {}})
        self.assertEqual(resp.read_calls, [4, 4, 4])
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(
            opener.calls[0][0].full_url, "https://example.com/news/api/research/1"
        )
        self.assertEqual(opener.calls[0][1], 30)

    def test_fetch_json_rejects_response_above_limit(self):
        resp = FakeResponse([b"1234", b"5678", b"9"])
        opener = FakeOpener(resp)
        with mock.patch.object(
            fetch_report, "MAX_RESPONSE_BYTES", 8
        ), mock.patch.object(fetch_report, "READ_CHUNK_SIZE", 4):
            with self.assertRaises(fetch_report.ReportError) as ctx:
                fetch_report.fetch_json("https://example.com/x", opener=opener)
        self.assertIn("exceeds", str(ctx.exception))

    def test_fetch_json_accepts_response_exactly_at_limit(self):
        payload = b"12345678"
        resp = FakeResponse([payload])
        opener = FakeOpener(resp)
        with mock.patch.object(fetch_report, "MAX_RESPONSE_BYTES", 8):
            data = fetch_report.fetch_json("https://example.com/x", opener=opener)
        self.assertEqual(data, 12345678)

    def test_default_response_limit_is_eight_mebibytes(self):
        self.assertEqual(fetch_report.MAX_RESPONSE_BYTES, 8 * 1024 * 1024)


class SingleLineFieldTests(unittest.TestCase):
    def test_one_line_collapses_whitespace_and_control_characters(self):
        self.assertEqual(fetch_report.one_line("a\n\t b\x00\x1f c"), "a b c")
        self.assertEqual(fetch_report.one_line("*a*\n#b"), r"\*a\* \#b")
        self.assertEqual(fetch_report.one_line(None), "")

    def test_single_line_fields_cannot_inject_markdown_lines(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {
                    "project_name": "P\n# Injected",
                    "user_name": "Bob\r\n- fake",
                    "created_at": "2026\n01",
                    "status": "done\n## fake",
                    "source": "web\t|x|\n> q",
                },
                "discussions": [],
            }
        )
        self.assertIn(r"# 研究项目：P \# Injected", report)
        self.assertIn("- 提交人：Bob - fake", report)
        self.assertIn("- 提交时间：2026 01", report)
        self.assertIn(r"- 状态：done \#\# fake", report)
        self.assertIn(r"- 来源：web \|x\| \> q", report)
        self.assertNotIn("\n# Injected", report)
        self.assertNotIn("\n- fake", report)
        self.assertNotIn("\n## fake", report)
        self.assertNotIn("\n> q", report)


class ProjectUrlTests(unittest.TestCase):
    def test_unsafe_urls_omit_link_line(self):
        for url in [
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "https:///no-host",
            "//example.com/x",
            "ftp://example.com/x",
        ]:
            with self.subTest(url=url):
                report = fetch_report.render_report(
                    {
                        "ok": True,
                        "research": {"project_name": "P", "project_url": url},
                    }
                )
                self.assertNotIn("- 链接：", report)

    def test_http_and_https_urls_render_escaped(self):
        for url in ["http://example.com/a", "https://example.com/a_b?x=1"]:
            with self.subTest(url=url):
                report = fetch_report.render_report(
                    {
                        "ok": True,
                        "research": {"project_name": "P", "project_url": url},
                    }
                )
                self.assertIn(f"- 链接：{fetch_report.esc_md(url)}", report)


class DiscussionLimitTests(unittest.TestCase):
    def test_limits_discussions_and_reports_remaining_count(self):
        discussions = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": discussions,
            }
        )
        self.assertEqual(report.count("### "), 50)
        self.assertIn("（另有 5 条记录未渲染）", report)
        self.assertNotIn("m50", report)

    def test_exactly_max_discussions_has_no_remaining_marker(self):
        discussions = [
            {"persona": "xulan", "phase": "blind", "content": "m"}
            for _ in range(50)
        ]
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": discussions,
            }
        )
        self.assertEqual(report.count("### "), 50)
        self.assertNotIn("未渲染", report)


class BodySanitizationTests(unittest.TestCase):
    def test_discussion_content_truncated_with_marker(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": [
                    {
                        "persona": "xulan",
                        "phase": "blind",
                        "content": "a" * 20001,
                    }
                ],
            }
        )
        self.assertIn("a" * 20000 + "…（已截断）", report)
        self.assertNotIn("a" * 20001, report)

    def test_notes_truncated_with_marker(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P", "notes": "b" * 20001},
            }
        )
        self.assertIn("b" * 20000 + "…（已截断）", report)
        self.assertNotIn("b" * 20001, report)

    def test_exact_limit_not_marked_as_truncated(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {"project_name": "P", "notes": "c" * 20000},
                "discussions": [
                    {
                        "persona": "xulan",
                        "phase": "blind",
                        "content": "d" * 20000,
                    }
                ],
            }
        )
        self.assertNotIn("已截断", report)

    def test_control_chars_stripped_but_newlines_and_tabs_preserved(self):
        report = fetch_report.render_report(
            {
                "ok": True,
                "research": {
                    "project_name": "P",
                    "notes": "line1\n\tline2\x00\x07\x1b",
                },
                "discussions": [
                    {
                        "persona": "xulan",
                        "phase": "blind",
                        "content": "a\x00\n\tb\x08\x7f",
                    }
                ],
            }
        )
        self.assertIn("line1\n\tline2", report)
        self.assertIn("a\n\tb", report)
        for ch in ["\x00", "\x07", "\x1b", "\x08", "\x7f"]:
            self.assertNotIn(ch, report)


class OfflineInputTests(unittest.TestCase):
    def _run(self, argv, cwd, stdin=None, fetch_return=None):
        stdout = io.StringIO()
        stderr = io.StringIO()
        with working_directory(cwd), mock.patch.object(
            fetch_report, "fetch_json"
        ) as fetch, redirect_stdout(stdout), redirect_stderr(stderr):
            if fetch_return is not None:
                fetch.return_value = fetch_return
            if stdin is not None:
                with mock.patch.object(sys, "stdin", stdin):
                    rc = fetch_report.main(argv)
            else:
                rc = fetch_report.main(argv)
        return rc, stdout.getvalue(), stderr.getvalue(), fetch

    def test_valid_file_renders_without_network_or_base_env(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, stdout, stderr, fetch = self._run(
                    ["--input-json", str(path)], td
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            output = (Path(td) / "report.md").read_text(encoding="utf-8")
            self.assertEqual(output, fetch_report.render_report(data))
            self.assertIn("report.md written", stdout)
            self.assertEqual(stderr, "")

    def test_stdin_renders(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, _, stderr, fetch = self._run(
                    ["--input-json", "-"],
                    td,
                    stdin=io.StringIO(json.dumps(data)),
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            output = (Path(td) / "report.md").read_text(encoding="utf-8")
            self.assertEqual(output, fetch_report.render_report(data))

    def test_oversize_file_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "big.json"
            path.write_text('{"ok": true}', encoding="utf-8")
            with mock.patch.object(fetch_report, "MAX_INPUT_BYTES", 8):
                rc, _, stderr, fetch = self._run(
                    ["--input-json", str(path)], td
                )
            self.assertEqual(rc, 1)
            fetch.assert_not_called()
            self.assertIn("input exceeds 8 byte limit", stderr)
            self.assertNotIn("Traceback", stderr)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_oversize_stdin_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.object(fetch_report, "MAX_INPUT_BYTES", 8):
                rc, _, stderr, _ = self._run(
                    ["--input-json", "-"],
                    td,
                    stdin=io.StringIO('{"ok": true}'),
                )
            self.assertEqual(rc, 1)
            self.assertIn("input exceeds 8 byte limit", stderr)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_invalid_json_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "bad.json"
            path.write_text("{not json", encoding="utf-8")
            rc, _, stderr, fetch = self._run(["--input-json", str(path)], td)
            self.assertEqual(rc, 1)
            fetch.assert_not_called()
            self.assertIn("input is not valid JSON", stderr)
            self.assertNotIn("Traceback", stderr)
            self.assertEqual(len(stderr.strip().splitlines()), 1)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_non_object_json_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "array.json"
            path.write_text("[]", encoding="utf-8")
            rc, _, stderr, _ = self._run(["--input-json", str(path)], td)
            self.assertEqual(rc, 1)
            self.assertIn("not a JSON object", stderr)
            self.assertNotIn("Traceback", stderr)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_missing_structure_is_rejected_without_output(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "incomplete.json"
            path.write_text('{"ok": true}', encoding="utf-8")
            rc, _, stderr, _ = self._run(["--input-json", str(path)], td)
            self.assertEqual(rc, 1)
            self.assertIn("missing research object", stderr)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_missing_file_is_rejected_without_traceback(self):
        with tempfile.TemporaryDirectory() as td:
            missing = Path(td) / "does-not-exist.json"
            rc, _, stderr, fetch = self._run(
                ["--input-json", str(missing)], td
            )
            self.assertEqual(rc, 1)
            fetch.assert_not_called()
            self.assertIn("cannot read input", stderr)
            self.assertNotIn("Traceback", stderr)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_offline_mode_does_not_require_base_and_never_opens_network(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True), mock.patch.object(
                fetch_report.urllib.request, "urlopen"
            ) as urlopen:
                rc, _, stderr, fetch = self._run(
                    ["--input-json", str(path)], td
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            urlopen.assert_not_called()
            self.assertNotIn("RESEARCH_API_BASE", stderr)

    def test_offline_mode_accepts_optional_positional_research_id(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, _, stderr, fetch = self._run(
                    ["123", "--input-json", str(path)], td
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            self.assertTrue((Path(td) / "report.md").exists())

    def test_existing_positional_network_mode_still_works(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(
                os.environ, {"RESEARCH_API_BASE": "https://example.com"}
            ):
                rc, _, stderr, fetch = self._run(
                    ["123"], td, fetch_return=data
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_called_once_with(
                "https://example.com/news/api/research/123"
            )
            self.assertTrue((Path(td) / "report.md").exists())

    def test_stdout_from_stdin_prints_report_without_creating_file(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, stdout, stderr, fetch = self._run(
                    ["--input-json", "-", "--stdout"],
                    td,
                    stdin=io.StringIO(json.dumps(data)),
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            self.assertEqual(stderr, "")
            self.assertEqual(
                stdout, fetch_report.render_report(data).rstrip("\n") + "\n"
            )
            self.assertTrue(stdout.endswith("\n"))
            self.assertFalse(stdout.endswith("\n\n"))
            self.assertFalse((Path(td) / "report.md").exists())

    def test_stdout_error_prints_nothing_to_stdout(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, stdout, stderr, fetch = self._run(
                    ["--input-json", "-", "--stdout"],
                    td,
                    stdin=io.StringIO("{not json"),
                )
            self.assertEqual(rc, 1)
            fetch.assert_not_called()
            self.assertEqual(stdout, "")
            self.assertIn("input is not valid JSON", stderr)
            self.assertNotIn("Traceback", stderr)
            self.assertFalse((Path(td) / "report.md").exists())

    def test_stdout_network_mode_prints_report_without_creating_file(self):
        data = offline_payload()
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(
                os.environ, {"RESEARCH_API_BASE": "https://example.com"}
            ):
                rc, stdout, stderr, fetch = self._run(
                    ["123", "--stdout"], td, fetch_return=data
                )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_called_once_with(
                "https://example.com/news/api/research/123"
            )
            self.assertEqual(
                stdout, fetch_report.render_report(data).rstrip("\n") + "\n"
            )
            self.assertFalse((Path(td) / "report.md").exists())

    def test_failed_render_keeps_existing_output_untouched(self):
        with tempfile.TemporaryDirectory() as td:
            output = Path(td) / "report.md"
            output.write_text("OLD", encoding="utf-8")
            path = Path(td) / "bad.json"
            path.write_text('{"ok": true}', encoding="utf-8")
            rc, _, stderr, _ = self._run(["--input-json", str(path)], td)
            self.assertEqual(rc, 1)
            self.assertIn("missing research object", stderr)
            self.assertEqual(output.read_text(encoding="utf-8"), "OLD")

class OutputPathTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _input(self, td):
        data = offline_payload()
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return data, path

    def test_custom_output_path_offline(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            out = Path(td) / "custom.md"
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--output", str(out)], td)
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(out.read_text(encoding="utf-8"),
                             fetch_report.render_report(data))
            self.assertFalse((Path(td) / "report.md").exists())
            self.assertIn(f"{out} written", stdout)

    def test_output_equals_form_and_network_mode(self):
        with tempfile.TemporaryDirectory() as td:
            data = offline_payload()
            out = Path(td) / "net.md"
            with mock.patch.dict(os.environ,
                                 {"RESEARCH_API_BASE": "https://example.com"}):
                rc, _, stderr, fetch = self._run(
                    ["123", f"--output={out}"], td, fetch_return=data)
            self.assertEqual(rc, 0, stderr)
            fetch.assert_called_once()
            self.assertTrue(out.exists())

    def test_output_rejected_forms(self):
        cases = [
            ["--output"],
            ["--output="],
            ["--output", "--stdout"],
            ["--output", "a.md", "--output=b.md"],
            ["--output", "a.md", "--stdout"],
            ["--stdout", "--output", "a.md"],
        ]
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td)
                    self.assertEqual(rc, 1)
                    self.assertIn("error:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())
                    self.assertFalse((Path(td) / "a.md").exists())

    def test_output_missing_parent_and_directory_fail_cleanly(self):
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td)
            for out in [Path(td) / "nope" / "x.md", Path(td)]:
                with self.subTest(out=str(out)):
                    rc, _, stderr, _ = self._run(
                        ["--input-json", str(path), "--output", str(out)], td)
                    self.assertEqual(rc, 1)
                    self.assertIn("error:", stderr)
                    self.assertNotIn("Traceback", stderr)
            self.assertFalse((Path(td) / "nope").exists())
            leftovers = [p.name for p in Path(td).iterdir()
                         if p.name.startswith(".report.")]
            self.assertEqual(leftovers, [])

class CheckModeTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _input(self, td, data=None):
        data = offline_payload() if data is None else data
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return data, path

    def test_check_offline_prints_json_summary_and_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            existing = Path(td) / "report.md"
            existing.write_text("OLD", encoding="utf-8")
            rc, stdout, stderr, fetch = self._run(
                ["--input-json", str(path), "--check"], td)
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            summary = json.loads(stdout)
            report = fetch_report.render_report(data)
            self.assertEqual(summary, {
                "ok": True,
                "lines": report.count("\n") + 1,
                "chars": len(report),
                "discussions_total": 1,
                "discussions_rendered": 1,
            })
            self.assertEqual(existing.read_text(encoding="utf-8"), "OLD")

    def test_check_counts_mirror_render_caps_and_non_objects(self):
        data = offline_payload()
        data["discussions"] = (
            [{"persona": "xulan", "phase": "blind", "content": "x"}] * 55
            + ["junk", 42, None]
        )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data))
        self.assertEqual(summary["discussions_total"], 55)
        self.assertEqual(summary["discussions_rendered"], 50)

    def test_check_network_mode(self):
        with tempfile.TemporaryDirectory() as td:
            with mock.patch.dict(os.environ,
                                 {"RESEARCH_API_BASE": "https://example.com"}):
                rc, stdout, stderr, fetch = self._run(
                    ["123", "--check"], td, fetch_return=offline_payload())
            self.assertEqual(rc, 0, stderr)
            fetch.assert_called_once()
            self.assertTrue(json.loads(stdout)["ok"])
            self.assertFalse((Path(td) / "report.md").exists())

    def test_check_rejected_combinations(self):
        cases = [
            ["--check", "--check"],
            ["--check", "--stdout"],
            ["--stdout", "--check"],
            ["--check", "--output", "a.md"],
            ["--output=a.md", "--check"],
        ]
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td)
                    self.assertEqual(rc, 1)
                    self.assertIn("error:", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())
                    self.assertFalse((Path(td) / "a.md").exists())

    def test_check_invalid_payload_writes_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td, {"ok": True})
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td)
            self.assertEqual(rc, 1)
            self.assertEqual(stdout, "")
            self.assertIn("missing research object", stderr)
            self.assertFalse((Path(td) / "report.md").exists())


class HtmlRenderTests(unittest.TestCase):
    def test_standalone_document_mirrors_report_sections(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "Alpha",
                "user_name": "Bob",
                "created_at": "2026-01-02T03:04:05Z",
                "status": "done",
                "project_url": "https://example.com/a?x=1&y=2",
                "source": "web",
                "notes": "goal",
            },
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "memo"},
                {"persona": "chengli", "phase": "collision", "content": ""},
            ],
        }
        out = fetch_report.render_report_html(data)
        self.assertTrue(out.startswith("<!DOCTYPE html>\n"))
        self.assertIn('<html lang="zh-CN">', out)
        self.assertIn('<meta charset="utf-8">', out)
        self.assertIn("<title>研究项目：Alpha</title>", out)
        self.assertIn("<h1>研究项目：Alpha</h1>", out)
        self.assertIn("提交人：Bob", out)
        self.assertIn("提交时间：2026-01-02T03:04", out)
        self.assertIn("状态：done", out)
        self.assertIn(
            '<a href="https://example.com/a?x=1&amp;y=2">'
            "https://example.com/a?x=1&amp;y=2</a>",
            out,
        )
        self.assertIn("来源：web", out)
        self.assertIn("<h2>研究目标</h2>", out)
        self.assertIn("<p>goal</p>", out)
        self.assertIn("<h2>三角色辩论记录</h2>", out)
        self.assertIn(
            "<h3>许岚（探索者 EXPLORER） · 独立 memo</h3>", out
        )
        self.assertIn("<h3>程砺（哨兵 SENTINEL） · 交换后更新</h3>", out)
        self.assertIn("<p>（无内容）</p>", out)

    def test_escapes_script_and_quotes_in_title_body_and_persona(self):
        data = {
            "ok": True,
            "research": {
                "project_name": 'P"><script>title()</script>',
                "notes": '<script>body("x")</script>',
                "source": '"><script>src()</script>',
                "project_url": 'https://example.com/"onmouseover="x',
            },
            "discussions": [
                {
                    "persona": '"><script>persona()</script>',
                    "phase": 'a"b<script>phase()</script>',
                    "content": '<img src=x onerror="alert(1)">',
                }
            ],
        }
        out = fetch_report.render_report_html(data)
        self.assertNotIn("<script", out)
        self.assertNotIn("<img", out)
        self.assertIn("&lt;script&gt;", out)
        self.assertIn("&quot;", out)
        self.assertIn("&lt;img", out)
        self.assertIn("onmouseover=&quot;x", out)

    def test_safe_url_renders_link_and_unsafe_url_is_omitted(self):
        safe = fetch_report.render_report_html(
            {
                "ok": True,
                "research": {
                    "project_name": "P",
                    "project_url": "https://example.com/p",
                },
            }
        )
        self.assertIn('<a href="https://example.com/p">', safe)
        for url in [
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "https:///no-host",
            "//example.com/x",
            "ftp://example.com/x",
        ]:
            with self.subTest(url=url):
                out = fetch_report.render_report_html(
                    {
                        "ok": True,
                        "research": {"project_name": "P", "project_url": url},
                    }
                )
                self.assertNotIn("href=", out)
                self.assertNotIn("链接：", out)

    def test_discussion_cap_and_remaining_note(self):
        discussions = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": discussions + ["junk"],
        }
        out = fetch_report.render_report_html(data)
        self.assertEqual(out.count('<section class="discussion">'), 50)
        self.assertIn("（另有 5 条记录未渲染）", out)
        self.assertNotIn("m50", out)

    def test_truncation_marker_preserved(self):
        data = {
            "ok": True,
            "research": {"project_name": "P", "notes": "b" * 20001},
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "a" * 20001,
                }
            ],
        }
        out = fetch_report.render_report_html(data)
        self.assertIn("b" * 20000 + "…（已截断）", out)
        self.assertIn("a" * 20000 + "…（已截断）", out)
        self.assertNotIn("a" * 20001, out)

    def test_paragraphs_and_single_line_breaks(self):
        out = fetch_report.render_report_html(
            {
                "ok": True,
                "research": {
                    "project_name": "P",
                    "notes": "line1\nline2\n\npara2",
                },
                "discussions": [
                    {
                        "persona": "xulan",
                        "phase": "blind",
                        "content": "c1\nc2\n\nc3",
                    }
                ],
            }
        )
        self.assertIn("<p>line1<br>\nline2</p>", out)
        self.assertIn("<p>para2</p>", out)
        self.assertIn("<p>c1<br>\nc2</p>", out)
        self.assertIn("<p>c3</p>", out)

    def test_invalid_payload_errors_match_render_report(self):
        cases = [
            [],
            {"ok": False, "error": "boom"},
            {"ok": True},
            {"ok": True, "research": []},
            {"ok": True, "research": {}, "discussions": {}},
        ]
        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(fetch_report.ReportError) as md_ctx:
                    fetch_report.render_report(data)
                with self.assertRaises(fetch_report.ReportError) as html_ctx:
                    fetch_report.render_report_html(data)
                self.assertEqual(str(html_ctx.exception), str(md_ctx.exception))


class TextRenderTests(unittest.TestCase):
    def test_plain_text_content_without_markdown_or_html_artifacts(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "**Alpha** <b>tag</b>",
                "user_name": "Bob & Alice",
                "created_at": "2026-01-02T03:04:05Z",
                "status": "done",
                "project_url": "https://example.com/a_b?x=1&y=2",
                "source": "web [src](x)",
                "notes": "goal *with* <i>markup</i> & symbols",
            },
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "memo **bold** [link](x) <script>x</script> &",
                },
            ],
        }
        out = fetch_report.render_report_text(data)
        self.assertIn("研究项目：**Alpha** <b>tag</b>", out)
        self.assertIn("- 提交人：Bob & Alice", out)
        self.assertIn("- 提交时间：2026-01-02T03:04", out)
        self.assertIn("- 状态：done", out)
        self.assertIn("- 链接：https://example.com/a_b?x=1&y=2", out)
        self.assertIn("- 来源：web [src](x)", out)
        self.assertIn("研究目标", out)
        self.assertIn("goal *with* <i>markup</i> & symbols", out)
        self.assertIn("三角色辩论记录", out)
        self.assertIn("许岚（探索者 EXPLORER） · 独立 memo", out)
        self.assertIn(
            "memo **bold** [link](x) <script>x</script> &", out
        )
        self.assertNotIn("# ", out)
        self.assertNotIn("<p>", out)
        self.assertNotIn("&lt;", out)
        self.assertNotIn("&amp;", out)
        self.assertNotIn("\\*", out)
        self.assertNotIn("\\[", out)
        self.assertNotIn("\\<", out)

    def test_safe_url_is_literal_and_unsafe_url_is_omitted(self):
        safe = fetch_report.render_report_text(
            {
                "ok": True,
                "research": {
                    "project_name": "P",
                    "project_url": "https://example.com/a_b?x=1&y=2",
                },
            }
        )
        self.assertIn("- 链接：https://example.com/a_b?x=1&y=2", safe)
        self.assertNotIn("\\_", safe)
        for url in [
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "https:///no-host",
            "//example.com/x",
            "ftp://example.com/x",
        ]:
            with self.subTest(url=url):
                out = fetch_report.render_report_text(
                    {
                        "ok": True,
                        "research": {"project_name": "P", "project_url": url},
                    }
                )
                self.assertNotIn("链接：", out)
                self.assertNotIn(url, out)

    def test_discussion_cap_and_remaining_note(self):
        discussions = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": discussions + ["junk"],
        }
        out = fetch_report.render_report_text(data)
        self.assertEqual(
            out.count("许岚（探索者 EXPLORER） · 独立 memo"), 50
        )
        self.assertIn("（另有 5 条记录未渲染）", out)
        self.assertNotIn("m50", out)

    def test_truncation_marker_preserved(self):
        data = {
            "ok": True,
            "research": {"project_name": "P", "notes": "b" * 20001},
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "a" * 20001,
                }
            ],
        }
        out = fetch_report.render_report_text(data)
        self.assertIn("b" * 20000 + "…（已截断）", out)
        self.assertIn("a" * 20000 + "…（已截断）", out)
        self.assertNotIn("a" * 20001, out)

    def test_control_chars_stripped_and_one_line_fields_collapsed(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "P\n# Injected\x00\x1b",
                "notes": "goal",
            },
            "discussions": [
                {
                    "persona": "evil\n# injected",
                    "phase": "x|y\n- fake",
                    "content": "c\x00d\nnext",
                }
            ],
        }
        out = fetch_report.render_report_text(data)
        self.assertIn("研究项目：P # Injected", out)
        self.assertIn("evil # injected · x|y - fake", out)
        self.assertIn("cd\nnext", out)
        for ch in ["\x00", "\x1b"]:
            self.assertNotIn(ch, out)
        self.assertNotIn("\n# Injected", out)
        self.assertNotIn("\n# injected", out)
        self.assertNotIn("\n- fake", out)
        self.assertNotIn("<script>", out)

    def test_empty_content_falls_back_to_placeholder(self):
        out = fetch_report.render_report_text(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": [
                    {"persona": "xulan", "phase": "blind", "content": ""}
                ],
            }
        )
        self.assertIn("（无内容）", out)

    def test_invalid_payload_errors_match_render_report(self):
        cases = [
            [],
            {"ok": False, "error": "boom"},
            {"ok": True},
            {"ok": True, "research": []},
            {"ok": True, "research": {}, "discussions": {}},
        ]
        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(fetch_report.ReportError) as md_ctx:
                    fetch_report.render_report(data)
                with self.assertRaises(fetch_report.ReportError) as txt_ctx:
                    fetch_report.render_report_text(data)
                self.assertEqual(str(txt_ctx.exception), str(md_ctx.exception))


class FormatCliTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _input(self, td, data=None):
        data = offline_payload() if data is None else data
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return data, path

    def test_default_html_output_filename_in_temp_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, stdout, stderr, fetch = self._run(
                    ["--input-json", str(path), "--format", "html"], td
                )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(stderr, "")
            fetch.assert_not_called()
            out = Path(td) / "report.html"
            self.assertTrue(out.exists())
            self.assertFalse((Path(td) / "report.md").exists())
            self.assertEqual(
                out.read_text(encoding="utf-8"),
                fetch_report.render_report_html(data),
            )
            self.assertIn("report.html written", stdout)

    def test_format_equals_html(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=html"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertIn("report.html written", stdout)
            self.assertEqual(
                (Path(td) / "report.html").read_text(encoding="utf-8"),
                fetch_report.render_report_html(data),
            )

    def test_stdout_html(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format", "html", "--stdout"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_html(data).rstrip("\n") + "\n",
            )
            self.assertFalse((Path(td) / "report.html").exists())
            self.assertFalse((Path(td) / "report.md").exists())

    def test_invalid_duplicate_and_missing_format_errors(self):
        cases = [
            ["--format"],
            ["--format="],
            ["--format", "--stdout"],
            ["--format", "pdf"],
            ["--format=pdf"],
            ["--format", "md", "--format=html"],
            ["--format=md", "--format", "html"],
        ]
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse((Path(td) / "report.html").exists())
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_check_with_explicit_format_html(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check", "--format", "html"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            report = fetch_report.render_report_html(data)
            self.assertEqual(
                summary,
                {
                    "ok": True,
                    "format": "html",
                    "lines": report.count("\n") + 1,
                    "chars": len(report),
                    "discussions_total": 1,
                    "discussions_rendered": 1,
                },
            )
            self.assertFalse((Path(td) / "report.html").exists())

    def test_check_without_format_has_no_format_field(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("format", summary)
            self.assertEqual(
                summary,
                fetch_report.summarize_report(
                    data, fetch_report.render_report(data)
                ),
            )

    def test_default_txt_output_filename_in_temp_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, stdout, stderr, fetch = self._run(
                    ["--input-json", str(path), "--format", "txt"], td
                )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(stderr, "")
            fetch.assert_not_called()
            out = Path(td) / "report.txt"
            self.assertTrue(out.exists())
            self.assertFalse((Path(td) / "report.md").exists())
            self.assertFalse((Path(td) / "report.html").exists())
            self.assertEqual(
                out.read_text(encoding="utf-8"),
                fetch_report.render_report_text(data),
            )
            self.assertIn("report.txt written", stdout)

    def test_format_equals_txt_stdout(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=txt", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_text(data).rstrip("\n") + "\n",
            )
            self.assertFalse((Path(td) / "report.txt").exists())
            self.assertFalse((Path(td) / "report.md").exists())
            self.assertFalse((Path(td) / "report.html").exists())

    def test_check_with_explicit_format_txt(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check", "--format", "txt"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            report = fetch_report.render_report_text(data)
            self.assertEqual(
                summary,
                {
                    "ok": True,
                    "format": "txt",
                    "lines": report.count("\n") + 1,
                    "chars": len(report),
                    "discussions_total": 1,
                    "discussions_rendered": 1,
                },
            )
            self.assertFalse((Path(td) / "report.txt").exists())

    def test_md_default_unchanged_spot_check(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path)], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                (Path(td) / "report.md").read_text(encoding="utf-8"),
                fetch_report.render_report(data),
            )
            self.assertIn("report.md written", stdout)
            self.assertFalse((Path(td) / "report.html").exists())


class TocTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _input(self, td, data=None):
        data = offline_payload() if data is None else data
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return data, path

    def test_markdown_toc_links_and_discussion_cap(self):
        data = offline_payload()
        report = fetch_report.render_report(data, toc=True)
        base = "许岚探索者-explorer--独立-memo"
        self.assertIn("## 目录", report)
        self.assertIn("- [研究项目：Offline](#研究项目offline)", report)
        self.assertIn("  - [研究目标](#研究目标)", report)
        self.assertIn("  - [三角色辩论记录](#三角色辩论记录)", report)
        self.assertIn(
            f"    - [许岚（探索者 EXPLORER） · 独立 memo](#{base})",
            report,
        )

        data["discussions"] = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        capped = fetch_report.render_report(data, toc=True)
        self.assertEqual(capped.count("    - [许岚"), 50)
        self.assertIn(f"(#{base}-49)", capped)
        self.assertNotIn(f"(#{base}-50)", capped)
        self.assertIn("（另有 5 条记录未渲染）", capped)

    def test_html_toc_links_and_heading_ids(self):
        data = offline_payload()
        out = fetch_report.render_report_html(data, toc=True)
        base = "许岚探索者-explorer--独立-memo"
        self.assertIn('<nav class="toc" aria-label="目录">', out)
        self.assertIn('<h2 id="目录">目录</h2>', out)
        self.assertIn(
            '<h1 id="研究项目offline">研究项目：Offline</h1>', out
        )
        self.assertIn('<h2 id="研究目标">研究目标</h2>', out)
        self.assertIn('<h2 id="三角色辩论记录">三角色辩论记录</h2>', out)
        self.assertIn(
            f'<h3 id="{base}">许岚（探索者 EXPLORER） · 独立 memo</h3>',
            out,
        )
        self.assertIn(
            '<a href="#研究项目offline">研究项目：Offline</a>', out
        )
        self.assertIn('<a href="#研究目标">研究目标</a>', out)
        self.assertIn(
            f'<a href="#{base}">许岚（探索者 EXPLORER） · 独立 memo</a>',
            out,
        )

        data["discussions"] = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        capped = fetch_report.render_report_html(data, toc=True)
        self.assertEqual(capped.count(f'<a href="#{base}'), 50)
        self.assertIn(f'<a href="#{base}-49">', capped)
        self.assertNotIn(f'<a href="#{base}-50">', capped)

    def test_txt_toc_lists_plain_titles_without_links(self):
        data = offline_payload()
        report = fetch_report.render_report_text(data, toc=True)
        self.assertIn("目录", report)
        self.assertIn("- 研究项目：Offline", report)
        self.assertIn("  - 研究目标", report)
        self.assertIn("  - 三角色辩论记录", report)
        self.assertIn(
            "    - 许岚（探索者 EXPLORER） · 独立 memo", report
        )
        self.assertNotIn("](#", report)
        self.assertNotIn("(#", report)
        self.assertNotIn("href=", report)

        data["discussions"] = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        capped = fetch_report.render_report_text(data, toc=True)
        self.assertEqual(capped.count("    - 许岚"), 50)
        self.assertIn("（另有 5 条记录未渲染）", capped)

    def test_default_output_without_toc_is_unchanged(self):
        data = offline_payload()
        md = fetch_report.render_report(data)
        html = fetch_report.render_report_html(data)
        self.assertEqual(md, fetch_report.render_report(data, toc=False))
        self.assertEqual(
            html, fetch_report.render_report_html(data, toc=False)
        )
        self.assertNotIn("## 目录", md)
        self.assertNotIn('id="', html)
        self.assertNotIn("<nav", html)

    def test_cli_toc_composes_with_output_modes(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, fetch = self._run(
                ["--input-json", str(path), "--toc", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            fetch.assert_not_called()
            self.assertEqual(
                stdout,
                fetch_report.render_report(data, toc=True).rstrip("\n")
                + "\n",
            )

            out = Path(td) / "with-toc.html"
            rc, _, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--toc",
                    "--format",
                    "html",
                    "--output",
                    str(out),
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                out.read_text(encoding="utf-8"),
                fetch_report.render_report_html(data, toc=True),
            )

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--toc", "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            report = fetch_report.render_report(data, toc=True)
            summary = json.loads(stdout)
            self.assertEqual(summary["lines"], report.count("\n") + 1)
            self.assertEqual(summary["chars"], len(report))

    def test_toc_flag_rejected_forms(self):
        cases = [
            ["--toc", "--toc"],
            ["--toc=x"],
            ["--toc="],
            ["--toc", "--toc=true"],
        ]
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    self.assertTrue(
                        stderr.splitlines()[0].startswith("error: ")
                    )
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_markdown_toc_escaping_and_single_line_titles(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "P\n# Injected\x00\x1b",
                "notes": "goal",
            },
            "discussions": [
                {
                    "persona": 'evil\n# injected"><script>',
                    "phase": "x|y\n- fake",
                    "content": "hi",
                }
            ],
        }
        report = fetch_report.render_report(data, toc=True)
        self.assertIn("## 目录", report)
        self.assertIn(
            "[研究项目：P \\# Injected](#研究项目p--injected)", report
        )
        self.assertIn(
            '    - [evil \\# injected"\\>\\<script\\> · '
            "x\\|y - fake](#evil--injectedscript--xy---fake)",
            report,
        )
        for ch in ["\x00", "\x1b"]:
            self.assertNotIn(ch, report)
        self.assertNotIn("\n# Injected", report)
        self.assertNotIn("\n# injected", report)
        self.assertNotIn("\n- fake", report)
        self.assertNotIn("<script>", report)
        self.assertNotIn("\n>", report)

    def test_html_toc_escaping_and_injection_titles(self):
        data = {
            "ok": True,
            "research": {
                "project_name": 'P"><script>alert(1)</script>\x00',
                "notes": "goal",
            },
            "discussions": [
                {
                    "persona": '"><img src=x onerror="x">',
                    "phase": "# <b>",
                    "content": "hi",
                }
            ],
        }
        out = fetch_report.render_report_html(data, toc=True)
        self.assertIn(
            '<h1 id="研究项目pscriptalert1script">', out
        )
        self.assertIn(
            '<a href="#研究项目pscriptalert1script">'
            "研究项目：P&quot;&gt;&lt;script&gt;alert(1)&lt;/script&gt;"
            "</a>",
            out,
        )
        self.assertNotIn("<script", out)
        self.assertNotIn("<img", out)
        self.assertNotIn("\x00", out)
        self.assertIn("&lt;img", out)
        self.assertIn("&quot;", out)

    def test_duplicate_heading_slugs_get_suffixes(self):
        discussions = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(3)
        ]
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": discussions,
        }
        base = "许岚探索者-explorer--独立-memo"
        md = fetch_report.render_report(data, toc=True)
        for suffix in ["", "-1", "-2"]:
            self.assertIn(f"(#{base}{suffix})", md)
        html = fetch_report.render_report_html(data, toc=True)
        for suffix in ["", "-1", "-2"]:
            self.assertIn(f'<h3 id="{base}{suffix}">', html)
            self.assertIn(f'<a href="#{base}{suffix}">', html)


class JsonRenderTests(unittest.TestCase):
    def test_structure_and_fields(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "  Alpha\n Beta  ",
                "user_name": " Bob\tSmith ",
                "created_at": "2026-01-02T03:04:05Z",
                "status": "done",
                "project_url": "https://example.com/a_b?x=1&y=2",
                "source": " web\n source ",
                "notes": "goal",
            },
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "memo"},
                {"persona": "chengli", "phase": "collision", "content": ""},
            ],
        }
        out = fetch_report.render_report_json(data)
        self.assertTrue(out.startswith("{\n"))
        self.assertNotIn("\n\n", out)
        parsed = json.loads(out)
        self.assertEqual(
            parsed,
            {
                "project_name": "Alpha Beta",
                "user_name": "Bob Smith",
                "created_at": "2026-01-02T03:04",
                "status": "done",
                "project_url": "https://example.com/a_b?x=1&y=2",
                "source": "web source",
                "notes": "goal",
                "discussions": [
                    {
                        "persona": "许岚（探索者 EXPLORER）",
                        "phase": "独立 memo",
                        "content": "memo",
                    },
                    {
                        "persona": "程砺（哨兵 SENTINEL）",
                        "phase": "交换后更新",
                        "content": "",
                    },
                ],
                "discussions_total": 2,
                "discussions_rendered": 2,
            },
        )
        self.assertEqual(out, json.dumps(parsed, ensure_ascii=False, indent=2))
        self.assertIn("许岚", out)

    def test_defaults_and_unsafe_url_null(self):
        for url in [
            "javascript:alert(1)",
            "data:text/html,hi",
            "file:///etc/passwd",
            "https:///no-host",
            "//example.com/x",
            "ftp://example.com/x",
        ]:
            with self.subTest(url=url):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        {
                            "ok": True,
                            "research": {"project_url": url},
                        }
                    )
                )
                self.assertIsNone(parsed["project_url"])
                self.assertEqual(parsed["project_name"], "")
                self.assertEqual(parsed["user_name"], "匿名")
                self.assertEqual(parsed["created_at"], "")
                self.assertEqual(parsed["status"], "pending")
                self.assertIsNone(parsed["source"])
                self.assertIsNone(parsed["notes"])
                self.assertEqual(parsed["discussions"], [])
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(parsed["discussions_rendered"], 0)

    def test_clipping_and_truncation_markers(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                {
                    "ok": True,
                    "research": {"project_name": "P", "notes": "b" * 20001},
                    "discussions": [
                        {
                            "persona": "xulan",
                            "phase": "blind",
                            "content": "a" * 20001,
                        }
                    ],
                }
            )
        )
        self.assertEqual(parsed["notes"], "b" * 20000 + "…（已截断）")
        self.assertEqual(
            parsed["discussions"][0]["content"],
            "a" * 20000 + "…（已截断）",
        )

    def test_exact_limit_not_marked_as_truncated(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                {
                    "ok": True,
                    "research": {"project_name": "P", "notes": "c" * 20000},
                    "discussions": [
                        {
                            "persona": "xulan",
                            "phase": "blind",
                            "content": "d" * 20000,
                        }
                    ],
                }
            )
        )
        self.assertNotIn("已截断", parsed["notes"])
        self.assertNotIn("已截断", parsed["discussions"][0]["content"])

    def test_discussions_cap_and_counts_ignore_non_dicts(self):
        discussions = [
            {"persona": "xulan", "phase": "blind", "content": f"m{i}"}
            for i in range(55)
        ]
        parsed = json.loads(
            fetch_report.render_report_json(
                {
                    "ok": True,
                    "research": {"project_name": "P"},
                    "discussions": ["junk", None, 42, *discussions],
                }
            )
        )
        self.assertEqual(len(parsed["discussions"]), 50)
        self.assertEqual(parsed["discussions_total"], 55)
        self.assertEqual(parsed["discussions_rendered"], 50)
        self.assertEqual(parsed["discussions"][-1]["content"], "m49")
        self.assertNotIn("m50", fetch_report.render_report_json(
            {
                "ok": True,
                "research": {"project_name": "P"},
                "discussions": discussions,
            }
        ))

    def test_non_dict_discussions_all_ignored(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                {
                    "ok": True,
                    "research": {"project_name": "P"},
                    "discussions": ["nope", 42, None],
                }
            )
        )
        self.assertEqual(parsed["discussions"], [])
        self.assertEqual(parsed["discussions_total"], 0)
        self.assertEqual(parsed["discussions_rendered"], 0)

    def test_unknown_persona_phase_passthrough_collapsed(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                {
                    "ok": True,
                    "research": {"project_name": "P"},
                    "discussions": [
                        {
                            "persona": " evil\n# injected\x00 ",
                            "phase": "x|y\t- fake\x1b",
                            "content": "hi",
                        },
                        {"content": "no labels"},
                    ],
                }
            )
        )
        self.assertEqual(
            parsed["discussions"][0]["persona"], "evil # injected"
        )
        self.assertEqual(parsed["discussions"][0]["phase"], "x|y - fake")
        self.assertEqual(parsed["discussions"][1]["persona"], "?")
        self.assertEqual(parsed["discussions"][1]["phase"], "?")

    def test_no_markdown_html_escaping_but_control_chars_stripped(self):
        data = {
            "ok": True,
            "research": {
                "project_name": "**P** <b>\x00\x1b",
                "user_name": "A & B",
                "source": "<src>",
                "notes": "line1\n\tline2\x00\x07",
            },
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "a\x00\n\tb\x08\x7f",
                }
            ],
        }
        out = fetch_report.render_report_json(data)
        parsed = json.loads(out)
        self.assertEqual(parsed["project_name"], "**P** <b>")
        self.assertEqual(parsed["user_name"], "A & B")
        self.assertEqual(parsed["source"], "<src>")
        self.assertEqual(parsed["notes"], "line1\n\tline2")
        self.assertEqual(parsed["discussions"][0]["content"], "a\n\tb")
        self.assertNotIn("\\*", out)
        self.assertNotIn("\x00", out)
        self.assertNotIn("\x1b", out)
        self.assertNotIn("\x07", out)
        self.assertNotIn("\x08", out)
        self.assertNotIn("\x7f", out)

    def test_invalid_payload_errors_match_render_report(self):
        cases = [
            [],
            {"ok": False, "error": "boom"},
            {"ok": True},
            {"ok": True, "research": []},
            {"ok": True, "research": {}, "discussions": {}},
        ]
        for data in cases:
            with self.subTest(data=data):
                with self.assertRaises(fetch_report.ReportError) as md_ctx:
                    fetch_report.render_report(data)
                with self.assertRaises(fetch_report.ReportError) as json_ctx:
                    fetch_report.render_report_json(data)
                self.assertEqual(str(json_ctx.exception), str(md_ctx.exception))


class JsonCliTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _input(self, td, data=None):
        data = offline_payload() if data is None else data
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return data, path

    def test_default_json_output_filename_in_temp_cwd(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            with mock.patch.dict(os.environ, {}, clear=True):
                rc, stdout, stderr, fetch = self._run(
                    ["--input-json", str(path), "--format", "json"], td
                )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(stderr, "")
            fetch.assert_not_called()
            out = Path(td) / "report.json"
            self.assertTrue(out.exists())
            self.assertFalse((Path(td) / "report.md").exists())
            self.assertEqual(
                out.read_text(encoding="utf-8"),
                fetch_report.render_report_json(data),
            )
            self.assertIn("report.json written", stdout)

    def test_format_equals_json_stdout_and_output(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )
            self.assertFalse((Path(td) / "report.json").exists())
            self.assertFalse((Path(td) / "report.md").exists())
            expected = fetch_report.render_report_json(data)
            self.assertEqual(json.loads(stdout), json.loads(expected))

            out = Path(td) / "custom.json"
            rc, _, stderr, _ = self._run(
                ["--input-json", str(path), "--format", "json",
                 "--output", str(out)], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(out.read_text(encoding="utf-8"), expected)

    def test_toc_with_format_json_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            _, path = self._input(td)
            for args in [
                ["--input-json", str(path), "--format", "json", "--toc"],
                ["--input-json", str(path), "--toc", "--format=json"],
            ]:
                with self.subTest(args=args):
                    rc, stdout, stderr, _ = self._run(args, td)
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse((Path(td) / "report.json").exists())
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_check_with_explicit_format_json(self):
        with tempfile.TemporaryDirectory() as td:
            data, path = self._input(td)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check", "--format", "json"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            report = fetch_report.render_report_json(data)
            self.assertEqual(
                summary,
                {
                    "ok": True,
                    "format": "json",
                    "lines": report.count("\n") + 1,
                    "chars": len(report),
                    "discussions_total": 1,
                    "discussions_rendered": 1,
                },
            )
            self.assertFalse((Path(td) / "report.json").exists())
            self.assertFalse((Path(td) / "report.md").exists())

    def test_usage_and_readme_document_json(self):
        self.assertIn("--format=json", fetch_report.USAGE)
        self.assertIn("report.json", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--format json", readme)
        self.assertIn("report.json", readme)


class MaxDiscussionsTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self, count):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": f"m{i}",
                }
                for i in range(count)
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_default_and_explicit_50_are_byte_identical_for_all_formats(self):
        data = self._data(55)
        self.assertEqual(
            fetch_report.render_report(data),
            fetch_report.render_report(data, max_discussions=50),
        )
        self.assertEqual(
            fetch_report.render_report_text(data),
            fetch_report.render_report_text(data, max_discussions=50),
        )
        self.assertEqual(
            fetch_report.render_report_html(data),
            fetch_report.render_report_html(data, max_discussions=50),
        )
        self.assertEqual(
            fetch_report.render_report_json(data),
            fetch_report.render_report_json(data, max_discussions=50),
        )
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, _, stderr, _ = self._run(
                ["--input-json", str(path), "--max-discussions", "50"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                (Path(td) / "report.md").read_text(encoding="utf-8"),
                fetch_report.render_report(data),
            )

    def test_limit_two_renders_two_discussions_in_all_four_formats(self):
        data = self._data(5)
        md = fetch_report.render_report(data, max_discussions=2)
        self.assertEqual(md.count("### "), 2)
        self.assertIn("m0", md)
        self.assertIn("m1", md)
        self.assertNotIn("m2", md)
        self.assertIn("（另有 3 条记录未渲染）", md)

        txt = fetch_report.render_report_text(data, max_discussions=2)
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 独立 memo"), 2
        )
        self.assertIn("m0", txt)
        self.assertIn("m1", txt)
        self.assertNotIn("m2", txt)
        self.assertIn("（另有 3 条记录未渲染）", txt)

        html = fetch_report.render_report_html(data, max_discussions=2)
        self.assertEqual(html.count('<section class="discussion">'), 2)
        self.assertIn("m0", html)
        self.assertIn("m1", html)
        self.assertNotIn("m2", html)
        self.assertIn("（另有 3 条记录未渲染）", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_discussions=2)
        )
        self.assertEqual(len(parsed["discussions"]), 2)
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(
            [d["content"] for d in parsed["discussions"]], ["m0", "m1"]
        )

    def test_cli_max_discussions_spaced_and_equals_all_formats(self):
        data = self._data(5)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            expected = {
                "md": fetch_report.render_report(data, max_discussions=2),
                "txt": fetch_report.render_report_text(
                    data, max_discussions=2
                ),
                "html": fetch_report.render_report_html(
                    data, max_discussions=2
                ),
                "json": fetch_report.render_report_json(
                    data, max_discussions=2
                ),
            }
            for fmt, exp in expected.items():
                for flag in (
                    ["--max-discussions", "2"],
                    ["--max-discussions=2"],
                ):
                    with self.subTest(fmt=fmt, flag=flag):
                        args = [
                            "--input-json",
                            str(path),
                            "--format",
                            fmt,
                            "--stdout",
                            *flag,
                        ]
                        rc, stdout, stderr, _ = self._run(args, td)
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(stdout, exp.rstrip("\n") + "\n")

    def test_limit_zero_renders_no_discussions_but_keeps_counts(self):
        data = self._data(3)
        md = fetch_report.render_report(data, max_discussions=0)
        self.assertNotIn("### ", md)
        self.assertIn("## 三角色辩论记录", md)
        self.assertIn("（另有 3 条记录未渲染）", md)
        self.assertNotIn("m0", md)

        txt = fetch_report.render_report_text(data, max_discussions=0)
        self.assertNotIn("许岚（探索者 EXPLORER） · 独立 memo", txt)
        self.assertIn("三角色辩论记录", txt)
        self.assertIn("（另有 3 条记录未渲染）", txt)

        html = fetch_report.render_report_html(data, max_discussions=0)
        self.assertNotIn('<section class="discussion">', html)
        self.assertIn("三角色辩论记录", html)
        self.assertIn("（另有 3 条记录未渲染）", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_discussions=0)
        )
        self.assertEqual(parsed["discussions"], [])
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 0)

        empty = self._data(0)
        self.assertNotIn(
            "未渲染", fetch_report.render_report(empty, max_discussions=0)
        )

    def test_limit_200_renders_all_and_acts_as_hard_cap(self):
        data = self._data(60)
        md = fetch_report.render_report(data, max_discussions=200)
        self.assertEqual(md.count("### "), 60)
        self.assertNotIn("未渲染", md)
        txt = fetch_report.render_report_text(data, max_discussions=200)
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 独立 memo"), 60
        )
        self.assertNotIn("未渲染", txt)
        html = fetch_report.render_report_html(data, max_discussions=200)
        self.assertEqual(html.count('<section class="discussion">'), 60)
        self.assertNotIn("未渲染", html)
        parsed = json.loads(
            fetch_report.render_report_json(data, max_discussions=200)
        )
        self.assertEqual(len(parsed["discussions"]), 60)
        self.assertEqual(parsed["discussions_total"], 60)
        self.assertEqual(parsed["discussions_rendered"], 60)

        larger = self._data(205)
        capped = fetch_report.render_report(larger, max_discussions=200)
        self.assertEqual(capped.count("### "), 200)
        self.assertIn("（另有 5 条记录未渲染）", capped)
        parsed_larger = json.loads(
            fetch_report.render_report_json(larger, max_discussions=200)
        )
        self.assertEqual(len(parsed_larger["discussions"]), 200)
        self.assertEqual(parsed_larger["discussions_total"], 205)
        self.assertEqual(parsed_larger["discussions_rendered"], 200)

    def test_invalid_cli_values_fail_with_error_and_usage(self):
        data = self._data(2)
        cases = [
            ["--max-discussions", "-1"],
            ["--max-discussions=-1"],
            ["--max-discussions", "201"],
            ["--max-discussions=201"],
            ["--max-discussions", "abc"],
            ["--max-discussions=abc"],
            ["--max-discussions="],
            ["--max-discussions", ""],
            ["--max-discussions", "1.5"],
            ["--max-discussions", "+1"],
            ["--max-discussions", " 2"],
            ["--max-discussions", "2", "--max-discussions=3"],
            ["--max-discussions=2", "--max-discussions", "3"],
            ["--max-discussions"],
            ["--max-discussions", "--toc"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    if "-1" in " ".join(extra):
                        self.assertNotIn("unknown option", stderr)
                        self.assertIn("between 0 and 200", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_limits(self):
        data = self._data(2)
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for bad in (-1, 201, "2", 2.0, True, None):
                with self.subTest(fn=fn.__name__, bad=bad):
                    with self.assertRaises(ValueError):
                        fn(data, max_discussions=bad)
        report = fetch_report.render_report(data)
        for bad in (-1, 201, "2", 2.0, True, None):
            with self.subTest(fn="summarize_report", bad=bad):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(
                        data, report, max_discussions=bad
                    )

    def test_check_summary_counts_follow_new_limit(self):
        data = self._data(5)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--max-discussions",
                    "2",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            report = fetch_report.render_report(data, max_discussions=2)
            self.assertEqual(summary["discussions_total"], 5)
            self.assertEqual(summary["discussions_rendered"], 2)
            self.assertEqual(summary["lines"], report.count("\n") + 1)
            self.assertEqual(summary["chars"], len(report))
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--max-discussions=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            report = fetch_report.render_report_json(data, max_discussions=0)
            self.assertEqual(summary["format"], "json")
            self.assertEqual(summary["discussions_total"], 5)
            self.assertEqual(summary["discussions_rendered"], 0)
            self.assertEqual(summary["chars"], len(report))
            self.assertFalse((Path(td) / "report.json").exists())

        report = fetch_report.render_report(data, max_discussions=2)
        summary = fetch_report.summarize_report(
            data, report, max_discussions=2
        )
        self.assertEqual(summary["discussions_total"], 5)
        self.assertEqual(summary["discussions_rendered"], 2)

    def test_toc_composes_with_max_discussions_and_json_still_rejected(self):
        data = self._data(5)
        md = fetch_report.render_report(
            data, toc=True, max_discussions=2
        )
        self.assertEqual(md.count("    - [许岚"), 2)
        self.assertNotIn("#许岚探索者-explorer--独立-memo-2)", md)
        self.assertIn("（另有 3 条记录未渲染）", md)

        txt = fetch_report.render_report_text(
            data, toc=True, max_discussions=2
        )
        self.assertEqual(txt.count("    - 许岚"), 2)
        self.assertIn("（另有 3 条记录未渲染）", txt)

        html = fetch_report.render_report_html(
            data, toc=True, max_discussions=2
        )
        self.assertEqual(
            html.count('<a href="#许岚探索者-explorer--独立-memo'), 2
        )
        self.assertNotIn(
            '<a href="#许岚探索者-explorer--独立-memo-2">', html
        )
        self.assertIn("（另有 3 条记录未渲染）", html)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--toc",
                    "--max-discussions",
                    "2",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(stdout, md.rstrip("\n") + "\n")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--toc",
                    "--format",
                    "json",
                    "--max-discussions",
                    "2",
                ],
                td,
            )
            self.assertEqual(rc, 1)
            self.assertEqual(stdout, "")
            self.assertIn("--toc cannot be combined with --format json", stderr)

    def test_usage_and_readme_document_max_discussions(self):
        self.assertIn("--max-discussions N", fetch_report.USAGE)
        self.assertIn("--max-discussions=N", fetch_report.USAGE)
        self.assertIn("0-200", fetch_report.USAGE)
        self.assertIn("default 50", fetch_report.USAGE)
        self.assertIn("0 renders no discussions", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--max-discussions", readme)
        self.assertIn("--max-discussions=N", readme)
        self.assertIn("0..200", readme)
        self.assertIn("默认 `50`", readme)


class MaxBodyCharsTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self, notes="n" * 30, content="c" * 30, count=1):
        return {
            "ok": True,
            "research": {"project_name": "P", "notes": notes},
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": content,
                }
                for _ in range(count)
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_default_matches_explicit_20000_all_formats(self):
        data = self._data(notes="n" * 20001, content="c" * 20001)
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(
                    fn(data), fn(data, max_body_chars=20000)
                )
        self.assertIn("n" * 20000 + "…（已截断）", fetch_report.render_report(data))
        self.assertIn("c" * 20000 + "…（已截断）", fetch_report.render_report(data))

    def test_small_limit_truncates_md_and_json(self):
        data = self._data(notes="abcdef", content="uvwxyz")
        md = fetch_report.render_report(data, max_body_chars=3)
        self.assertIn("abc…（已截断）", md)
        self.assertIn("uvw…（已截断）", md)
        self.assertNotIn("abcdef", md)
        self.assertNotIn("uvwxyz", md)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_body_chars=3)
        )
        self.assertEqual(parsed["notes"], "abc…（已截断）")
        self.assertEqual(
            [d["content"] for d in parsed["discussions"]],
            ["uvw…（已截断）"],
        )

    def test_zero_limit_keeps_only_marker_for_nonempty_and_empty_for_empty(self):
        data = self._data(notes="abc", content="def")
        md = fetch_report.render_report(data, max_body_chars=0)
        self.assertIn("…（已截断）", md)
        self.assertNotIn("abc", md)
        self.assertNotIn("def", md)
        self.assertEqual(
            fetch_report.clip_body_text("abc", 0), "…（已截断）"
        )
        self.assertEqual(fetch_report.clip_body_text("", 0), "")
        empty = self._data(notes="ok", content="")
        txt = fetch_report.render_report_text(empty, max_body_chars=0)
        self.assertIn("（无内容）", txt)
        parsed = json.loads(
            fetch_report.render_report_json(empty, max_body_chars=0)
        )
        self.assertEqual(parsed["discussions"][0]["content"], "")

    def test_equals_form_and_all_formats_via_cli(self):
        data = self._data(notes="abcdef", content="uvwxyz")
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            expected = {
                "md": fetch_report.render_report(data, max_body_chars=3),
                "txt": fetch_report.render_report_text(data, max_body_chars=3),
                "html": fetch_report.render_report_html(data, max_body_chars=3),
                "json": fetch_report.render_report_json(data, max_body_chars=3),
            }
            for fmt, exp in expected.items():
                for flag in (
                    ["--max-body-chars", "3"],
                    ["--max-body-chars=3"],
                ):
                    with self.subTest(fmt=fmt, flag=flag):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *flag,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(stdout, exp.rstrip("\n") + "\n")

    def test_invalid_cli_values_fail_with_error_and_usage(self):
        data = self._data()
        cases = [
            ["--max-body-chars", "-1"],
            ["--max-body-chars=-1"],
            ["--max-body-chars", "100001"],
            ["--max-body-chars=100001"],
            ["--max-body-chars", "abc"],
            ["--max-body-chars=abc"],
            ["--max-body-chars="],
            ["--max-body-chars", ""],
            ["--max-body-chars", "1.5"],
            ["--max-body-chars", "+1"],
            ["--max-body-chars", " 2"],
            ["--max-body-chars", "2", "--max-body-chars=3"],
            ["--max-body-chars=2", "--max-body-chars", "3"],
            ["--max-body-chars"],
            ["--max-body-chars", "--toc"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    if "-1" in " ".join(extra):
                        self.assertNotIn("unknown option", stderr)
                        self.assertIn("between 0 and 100000", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_limits(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for bad in (-1, 100001, "2", 2.0, True, None):
                with self.subTest(fn=fn.__name__, bad=bad):
                    with self.assertRaises(ValueError):
                        fn(data, max_body_chars=bad)
        report = fetch_report.render_report(data)
        for bad in (-1, 100001, "2", 2.0, True, None):
            with self.subTest(fn="summarize_report", bad=bad):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(
                        data, report, max_body_chars=bad
                    )

    def test_combines_with_max_discussions_toc_output_and_check(self):
        data = self._data(notes="n" * 10, content="c" * 10, count=5)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--max-discussions",
                    "2",
                    "--max-body-chars=3",
                    "--toc",
                    "--check",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            report = fetch_report.render_report(
                data, toc=True, max_discussions=2, max_body_chars=3
            )
            self.assertEqual(summary["discussions_total"], 5)
            self.assertEqual(summary["discussions_rendered"], 2)
            self.assertEqual(summary["lines"], report.count("\n") + 1)
            self.assertEqual(summary["chars"], len(report))
            self.assertFalse((Path(td) / "report.md").exists())

            out = Path(td) / "custom.md"
            rc, _, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--max-discussions=2",
                    "--max-body-chars",
                    "3",
                    "--output",
                    str(out),
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            content = out.read_text(encoding="utf-8")
            self.assertIn("nnn…（已截断）", content)
            self.assertIn("ccc…（已截断）", content)
            self.assertEqual(content.count("### "), 2)
            self.assertIn("（另有 3 条记录未渲染）", content)

    def test_usage_and_readme_document_max_body_chars(self):
        self.assertIn("--max-body-chars N", fetch_report.USAGE)
        self.assertIn("--max-body-chars=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        self.assertIn("default 20000", fetch_report.USAGE)
        self.assertIn("notes", fetch_report.USAGE)
        self.assertIn("discussion", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--max-body-chars", readme)
        self.assertIn("--max-body-chars=N", readme)
        self.assertIn("0..100000", readme)
        self.assertIn("默认 `20000`", readme)
        self.assertIn("notes", readme)
        self.assertIn("discussion content", readme)


class PersonaPhaseFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "x-b"},
                {"persona": "xulan", "phase": "collision", "content": "x-c"},
                {"persona": "chengli", "phase": "blind", "content": "c-b"},
                {"persona": "wenzheng", "phase": "resolution", "content": "w-r"},
                {"persona": "unknown", "phase": "custom", "content": "u-custom"},
                {"persona": 123, "phase": "blind", "content": "num-p"},
                {"persona": "xulan", "phase": None, "content": "none-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_single_value_filter_all_formats(self):
        data = self._data()
        md = fetch_report.render_report(data, persona=["xulan"])
        self.assertEqual(md.count("### "), 3)
        for content in ("x-b", "x-c", "none-ph"):
            self.assertIn(content, md)
        for content in ("c-b", "w-r", "u-custom", "num-p"):
            self.assertNotIn(content, md)

        txt = fetch_report.render_report_text(data, persona=["xulan"])
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 独立 memo"), 1
        )
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 交换后更新"), 1
        )
        self.assertIn("none-ph", txt)
        self.assertNotIn("c-b", txt)

        html = fetch_report.render_report_html(data, persona=["xulan"])
        self.assertEqual(html.count('<section class="discussion">'), 3)
        self.assertIn("x-b", html)
        self.assertIn("none-ph", html)
        self.assertNotIn("c-b", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, persona=["xulan"])
        )
        self.assertEqual(parsed["persona_filter"], ["xulan"])
        self.assertNotIn("phase_filter", parsed)
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 3)
        self.assertEqual(
            self._contents(parsed), ["x-b", "x-c", "none-ph"]
        )

    def test_multi_value_or_two_dimension_and_unknown_and_case_sensitive(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, persona=["xulan", "wenzheng"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(
            self._contents(parsed), ["x-b", "x-c", "w-r", "none-ph"]
        )

        parsed = json.loads(
            fetch_report.render_report_json(
                data, phase=["blind", "resolution"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(
            self._contents(parsed), ["x-b", "c-b", "w-r", "num-p"]
        )

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona=["xulan"],
                phase=["blind", "resolution"],
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(self._contents(parsed), ["x-b"])

        parsed = json.loads(
            fetch_report.render_report_json(data, persona=["unknown"])
        )
        self.assertEqual(self._contents(parsed), ["u-custom"])

        for persona in ("XULAN", "许岚（探索者 EXPLORER）"):
            with self.subTest(persona=persona):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        data, persona=[persona]
                    )
                )
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(parsed["discussions"], [])

    def test_non_string_persona_and_phase_never_match(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, persona=["123"])
        )
        self.assertEqual(parsed["discussions_total"], 0)

        parsed = json.loads(
            fetch_report.render_report_json(data, phase=["blind"])
        )
        self.assertEqual(
            self._contents(parsed), ["x-b", "c-b", "num-p"]
        )
        self.assertNotIn("none-ph", self._contents(parsed))

        parsed = json.loads(
            fetch_report.render_report_json(
                data, persona=["xulan"], phase=["blind"]
            )
        )
        self.assertEqual(self._contents(parsed), ["x-b"])

    def test_filter_applied_before_truncation_and_remaining_counts(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": (
                [
                    {
                        "persona": "xulan",
                        "phase": "blind",
                        "content": f"m{i}",
                    }
                    for i in range(5)
                ]
                + [
                    {
                        "persona": "chengli",
                        "phase": "collision",
                        "content": f"n{i}",
                    }
                    for i in range(5)
                ]
            ),
        }
        md = fetch_report.render_report(
            data, max_discussions=2, persona=["xulan"]
        )
        self.assertEqual(md.count("### "), 2)
        self.assertIn("m0", md)
        self.assertIn("m1", md)
        self.assertNotIn("m2", md)
        self.assertNotIn("n0", md)
        self.assertIn("（另有 3 条记录未渲染）", md)

        txt = fetch_report.render_report_text(
            data, max_discussions=2, persona=["xulan"]
        )
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 独立 memo"), 2
        )
        self.assertIn("（另有 3 条记录未渲染）", txt)
        self.assertNotIn("n0", txt)

        html = fetch_report.render_report_html(
            data, max_discussions=2, persona=["xulan"]
        )
        self.assertEqual(html.count('<section class="discussion">'), 2)
        self.assertIn("（另有 3 条记录未渲染）", html)
        self.assertNotIn("n0", html)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, max_discussions=2, persona=["xulan"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(self._contents(parsed), ["m0", "m1"])

        parsed = json.loads(
            fetch_report.render_report_json(
                data, max_discussions=0, persona=["xulan"]
            )
        )
        self.assertEqual(parsed["discussions"], [])
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 0)

    def test_json_and_check_echo_filters_and_filtered_counts(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--persona",
                    "xulan",
                    "--max-discussions",
                    "1",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_filter"], ["xulan"])
            self.assertNotIn("phase_filter", summary)
            self.assertEqual(summary["discussions_total"], 3)
            self.assertEqual(summary["discussions_rendered"], 1)
            report = fetch_report.render_report(
                data, max_discussions=1, persona=["xulan"]
            )
            self.assertEqual(summary["lines"], report.count("\n") + 1)
            self.assertEqual(summary["chars"], len(report))
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--persona=xulan",
                    "--phase=blind",
                    "--phase=resolution",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_filter"], ["xulan"])
            self.assertEqual(summary["phase_filter"], ["blind", "resolution"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertEqual(summary["discussions_rendered"], 1)

    def test_cli_spaced_and_equals_repeatable_and_composes_with_toc(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            persona = ["xulan", "wenzheng"]
            phase = ["blind", "resolution"]
            expected = {
                "md": fetch_report.render_report(
                    data, persona=persona, phase=phase
                ),
                "txt": fetch_report.render_report_text(
                    data, persona=persona, phase=phase
                ),
                "html": fetch_report.render_report_html(
                    data, persona=persona, phase=phase
                ),
                "json": fetch_report.render_report_json(
                    data, persona=persona, phase=phase
                ),
            }
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--format",
                            fmt,
                            "--stdout",
                            "--persona",
                            "xulan",
                            "--persona=wenzheng",
                            "--phase",
                            "blind",
                            "--phase=resolution",
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--toc",
                    "--stdout",
                    "--persona",
                    "xulan",
                    "--phase=blind",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report(
                    data, toc=True, persona=["xulan"], phase=["blind"]
                ).rstrip("\n")
                + "\n",
            )
            self.assertIn("[许岚（探索者 EXPLORER） · 独立 memo]", stdout)
            self.assertNotIn("[程砺（哨兵 SENTINEL） · 独立 memo]", stdout)

    def test_empty_values_fail_with_error_and_usage(self):
        data = self._data()
        cases = [
            ["--persona"],
            ["--persona", ""],
            ["--persona="],
            ["--persona", "--toc"],
            ["--phase"],
            ["--phase", ""],
            ["--phase="],
            ["--phase", "--toc"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("requires a value", lines[0])
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_filters(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("persona", "phase"):
                for bad in ("xulan", [], [""], [1], [None], 5, {"xulan"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in ("persona", "phase"):
            for bad in ("xulan", [], [""], [1], [None], 5, {"xulan"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

    def test_unset_filters_are_byte_identical(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(
                    fn(data), fn(data, persona=None, phase=None)
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("persona_filter", parsed)
        self.assertNotIn("phase_filter", parsed)
        report = fetch_report.render_report(data)
        summary = fetch_report.summarize_report(data, report)
        self.assertNotIn("persona_filter", summary)
        self.assertNotIn("phase_filter", summary)
        self.assertEqual(summary["discussions_total"], 7)
        self.assertEqual(summary["discussions_rendered"], 7)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                json.loads(stdout),
                fetch_report.summarize_report(data, report),
            )

    def test_usage_and_readme_document_filters(self):
        self.assertIn("--persona VALUE", fetch_report.USAGE)
        self.assertIn("--persona=VALUE", fetch_report.USAGE)
        self.assertIn("--phase VALUE", fetch_report.USAGE)
        self.assertIn("--phase=VALUE", fetch_report.USAGE)
        self.assertIn("repeatable", fetch_report.USAGE)
        self.assertIn("case-sensitive", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--persona VALUE", readme)
        self.assertIn("--persona=VALUE", readme)
        self.assertIn("--phase VALUE", readme)
        self.assertIn("--phase=VALUE", readme)
        self.assertIn("persona_filter", readme)
        self.assertIn("phase_filter", readme)


class ExcludeFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "x-b"},
                {"persona": "xulan", "phase": "collision", "content": "x-c"},
                {"persona": "chengli", "phase": "blind", "content": "c-b"},
                {"persona": "wenzheng", "phase": "resolution", "content": "w-r"},
                {"persona": "unknown", "phase": "custom", "content": "u-custom"},
                {"persona": 123, "phase": "blind", "content": "num-p"},
                {"persona": "xulan", "phase": None, "content": "none-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_single_value_exclude_all_formats(self):
        data = self._data()
        expected = ["x-b", "x-c", "w-r", "u-custom", "num-p", "none-ph"]
        md = fetch_report.render_report(
            data, exclude_persona=["chengli"]
        )
        self.assertEqual(md.count("### "), 6)
        self.assertNotIn("c-b", md)
        for content in expected:
            self.assertIn(content, md)

        txt = fetch_report.render_report_text(
            data, exclude_phase=["blind"]
        )
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 独立 memo"), 0
        )
        for content in ("x-c", "w-r", "u-custom", "none-ph"):
            self.assertIn(content, txt)
        for content in ("x-b", "c-b", "num-p"):
            self.assertNotIn(content, txt)

        html = fetch_report.render_report_html(
            data, exclude_persona=["xulan"]
        )
        self.assertEqual(html.count('<section class="discussion">'), 4)
        self.assertNotIn("x-b", html)
        self.assertNotIn("x-c", html)
        self.assertNotIn("none-ph", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, exclude_phase=["blind"])
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(
            self._contents(parsed), ["x-c", "w-r", "u-custom", "none-ph"]
        )

    def test_multi_value_or_and_both_dimensions(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_persona=["xulan", "wenzheng"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["c-b", "u-custom", "num-p"]
        )

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_phase=["blind", "custom"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["x-c", "w-r", "none-ph"]
        )

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_persona=["xulan"],
                exclude_phase=["resolution"],
            )
        )
        self.assertEqual(
            self._contents(parsed), ["c-b", "u-custom", "num-p"]
        )

    def test_include_then_exclude_set_difference(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona=["xulan"],
                phase=["blind", "collision"],
                exclude_phase=["collision"],
            )
        )
        self.assertEqual(self._contents(parsed), ["x-b"])
        self.assertEqual(parsed["persona_filter"], ["xulan"])
        self.assertEqual(parsed["phase_filter"], ["blind", "collision"])
        self.assertEqual(parsed["exclude_phase_filter"], ["collision"])

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona=["xulan", "chengli"],
                exclude_persona=["xulan"],
            )
        )
        self.assertEqual(self._contents(parsed), ["c-b"])

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona=["xulan"],
                exclude_persona=["unknown"],
            )
        )
        self.assertEqual(self._contents(parsed), ["x-b", "x-c", "none-ph"])

    def test_exclude_before_truncation_and_remaining_counts(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": (
                [
                    {
                        "persona": "xulan",
                        "phase": "blind",
                        "content": f"m{i}",
                    }
                    for i in range(5)
                ]
                + [
                    {
                        "persona": "chengli",
                        "phase": "collision",
                        "content": f"n{i}",
                    }
                    for i in range(5)
                ]
            ),
        }
        md = fetch_report.render_report(
            data, max_discussions=2, exclude_persona=["chengli"]
        )
        self.assertEqual(md.count("### "), 2)
        self.assertIn("m0", md)
        self.assertIn("m1", md)
        self.assertNotIn("m2", md)
        self.assertNotIn("n0", md)
        self.assertIn("（另有 3 条记录未渲染）", md)

        txt = fetch_report.render_report_text(
            data, max_discussions=2, exclude_persona=["chengli"]
        )
        self.assertEqual(
            txt.count("许岚（探索者 EXPLORER） · 独立 memo"), 2
        )
        self.assertIn("（另有 3 条记录未渲染）", txt)
        self.assertNotIn("n0", txt)

        html = fetch_report.render_report_html(
            data, max_discussions=2, exclude_persona=["chengli"]
        )
        self.assertEqual(html.count('<section class="discussion">'), 2)
        self.assertIn("（另有 3 条记录未渲染）", html)
        self.assertNotIn("n0", html)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, max_discussions=2, exclude_persona=["chengli"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(self._contents(parsed), ["m0", "m1"])

        parsed = json.loads(
            fetch_report.render_report_json(
                data, max_discussions=0, exclude_phase=["blind"]
            )
        )
        self.assertEqual(parsed["discussions"], [])
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 0)

    def test_json_and_check_echo_excludes_and_count_final_set(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_persona=["xulan"]
            )
        )
        self.assertEqual(parsed["exclude_persona_filter"], ["xulan"])
        self.assertNotIn("exclude_phase_filter", parsed)
        self.assertNotIn("persona_filter", parsed)
        self.assertEqual(parsed["discussions_total"], 4)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--exclude-persona",
                    "xulan",
                    "--exclude-phase=blind",
                    "--max-discussions",
                    "1",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(
                summary["exclude_persona_filter"], ["xulan"]
            )
            self.assertEqual(summary["exclude_phase_filter"], ["blind"])
            self.assertNotIn("persona_filter", summary)
            self.assertNotIn("phase_filter", summary)
            self.assertEqual(summary["discussions_total"], 2)
            self.assertEqual(summary["discussions_rendered"], 1)
            report = fetch_report.render_report(
                data,
                max_discussions=1,
                exclude_persona=["xulan"],
                exclude_phase=["blind"],
            )
            self.assertEqual(summary["lines"], report.count("\n") + 1)
            self.assertEqual(summary["chars"], len(report))
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--exclude-phase",
                    "blind",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["format"], "json")
            self.assertEqual(summary["exclude_phase_filter"], ["blind"])
            self.assertEqual(summary["discussions_total"], 4)

    def test_non_string_values_are_not_excluded(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_persona=["123"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 7)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_phase=["blind", "None"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["x-c", "w-r", "u-custom", "none-ph"]
        )
        self.assertNotIn("num-p", self._contents(parsed))

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona=["xulan"],
                exclude_persona=["xulan"],
            )
        )
        self.assertEqual(parsed["discussions_total"], 0)

    def test_case_sensitive_and_unknown_values(self):
        data = self._data()
        for exclude in (["XULAN"], ["unknown"], ["许岚（探索者 EXPLORER）"]):
            with self.subTest(exclude=exclude):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        data, exclude_persona=exclude
                    )
                )
                if exclude == ["unknown"]:
                    self.assertEqual(parsed["discussions_total"], 6)
                else:
                    self.assertEqual(parsed["discussions_total"], 7)

    def test_cli_spaced_and_equals_repeatable_and_composes_with_toc(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt in ("md", "txt", "html", "json"):
                with self.subTest(fmt=fmt):
                    kwargs = {
                        "exclude_persona": ["xulan", "wenzheng"],
                        "exclude_phase": ["blind"],
                    }
                    fn = {
                        "md": fetch_report.render_report,
                        "txt": fetch_report.render_report_text,
                        "html": fetch_report.render_report_html,
                        "json": fetch_report.render_report_json,
                    }[fmt]
                    exp = fn(data, **kwargs)
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--format",
                            fmt,
                            "--stdout",
                            "--exclude-persona",
                            "xulan",
                            "--exclude-persona=wenzheng",
                            "--exclude-phase",
                            "blind",
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--toc",
                    "--stdout",
                    "--exclude-persona=xulan",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report(
                    data, toc=True, exclude_persona=["xulan"]
                ).rstrip("\n")
                + "\n",
            )
            self.assertNotIn("[许岚（探索者 EXPLORER） · 独立 memo]", stdout)
            self.assertIn("[程砺（哨兵 SENTINEL） · 独立 memo]", stdout)

    def test_empty_and_missing_values_fail_with_error_and_usage(self):
        data = self._data()
        cases = [
            ["--exclude-persona"],
            ["--exclude-persona", ""],
            ["--exclude-persona="],
            ["--exclude-persona", "--toc"],
            ["--exclude-phase"],
            ["--exclude-phase", ""],
            ["--exclude-phase="],
            ["--exclude-phase", "--toc"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("requires a value", lines[0])
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_excludes(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("exclude_persona", "exclude_phase"):
                for bad in ("xulan", [], [""], [1], [None], 5, {"xulan"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in ("exclude_persona", "exclude_phase"):
            for bad in ("xulan", [], [""], [1], [None], 5, {"xulan"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

    def test_unset_excludes_are_byte_identical(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(fn=fn.__name__):
                self.assertEqual(
                    fn(data),
                    fn(
                        data,
                        exclude_persona=None,
                        exclude_phase=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("exclude_persona_filter", parsed)
        self.assertNotIn("exclude_phase_filter", parsed)
        report = fetch_report.render_report(data)
        summary = fetch_report.summarize_report(data, report)
        self.assertNotIn("exclude_persona_filter", summary)
        self.assertNotIn("exclude_phase_filter", summary)
        self.assertEqual(summary["discussions_total"], 7)
        self.assertEqual(summary["discussions_rendered"], 7)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                json.loads(stdout),
                fetch_report.summarize_report(data, report),
            )

    def test_usage_and_readme_document_excludes(self):
        self.assertIn("--exclude-persona VALUE", fetch_report.USAGE)
        self.assertIn("--exclude-persona=VALUE", fetch_report.USAGE)
        self.assertIn("--exclude-phase VALUE", fetch_report.USAGE)
        self.assertIn("--exclude-phase=VALUE", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--exclude-persona VALUE", readme)
        self.assertIn("--exclude-persona=VALUE", readme)
        self.assertIn("--exclude-phase VALUE", readme)
        self.assertIn("--exclude-phase=VALUE", readme)
        self.assertIn("exclude_persona_filter", readme)
        self.assertIn("exclude_phase_filter", readme)


class SortDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "resolution", "content": "x-r"},
                {"persona": "chengli", "phase": "blind", "content": "c-b1"},
                {"persona": 123, "phase": "blind", "content": "num-p"},
                {"persona": "chengli", "phase": "collision", "content": "c-c"},
                {"persona": "xulan", "phase": None, "content": "x-none"},
                {"phase": "blind", "content": "no-p"},
            ],
        }

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_sort_by_persona_stable_non_string_last(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                self._data(), sort_discussions="persona"
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["c-b1", "c-c", "x-r", "x-none", "num-p", "no-p"],
        )
        self.assertEqual(parsed["sort_discussions"], "persona")

    def test_sort_by_phase_stable_non_string_last(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                self._data(), sort_discussions="phase"
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["c-b1", "num-p", "no-p", "c-c", "x-r", "x-none"],
        )

    def test_original_and_unset_byte_identical(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                render(data, sort_discussions="original"), render(data)
            )
        # JSON echoes an explicitly requested sort, even "original".
        parsed = json.loads(
            fetch_report.render_report_json(
                data, sort_discussions="original"
            )
        )
        self.assertEqual(parsed["sort_discussions"], "original")
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("sort_discussions", parsed)

    def test_sort_after_filter_before_truncation_all_formats(self):
        data = self._data()
        # Sorted by persona, truncation keeps chengli entries that were
        # not first in the original order.
        parsed = json.loads(
            fetch_report.render_report_json(
                data, sort_discussions="persona", max_discussions=2
            )
        )
        self.assertEqual(self._contents(parsed), ["c-b1", "c-c"])
        self.assertEqual(parsed["discussions_total"], 6)
        self.assertEqual(parsed["discussions_rendered"], 2)
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(
                data, sort_discussions="persona", max_discussions=2
            )
            self.assertIn("c-b1", out)
            self.assertIn("c-c", out)
            self.assertNotIn("x-r", out)
        # Filter first, then sort the remaining set.
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_persona=["chengli"],
                sort_discussions="phase",
            )
        )
        self.assertEqual(
            self._contents(parsed), ["num-p", "no-p", "x-r", "x-none"]
        )

    def test_cli_sort_check_echo_and_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--sort-discussions=persona",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["sort_discussions"], "persona")
            self.assertEqual(self._contents(parsed)[0], "c-b1")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--sort-discussions",
                    "phase",
                    "--check",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["sort_discussions"], "phase")
            self.assertEqual(summary["discussions_total"], 6)

            for bad in (
                ["--sort-discussions", "bogus"],
                ["--sort-discussions=Persona"],
                ["--sort-discussions"],
                ["--sort-discussions="],
                [
                    "--sort-discussions",
                    "persona",
                    "--sort-discussions",
                    "phase",
                ],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td
                )
                self.assertEqual(rc, 1, bad)
                self.assertIn("error:", stderr)
                self.assertIn("usage:", stderr)

    def test_function_layer_rejects_invalid_sort(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.assertRaises(ValueError):
                render(data, sort_discussions="bogus")
            with self.assertRaises(ValueError):
                render(data, sort_discussions=123)
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", sort_discussions="bogus"
            )

    def test_usage_and_readme_document_sort(self):
        self.assertIn("--sort-discussions VALUE", fetch_report.USAGE)
        self.assertIn("--sort-discussions=VALUE", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--sort-discussions VALUE", readme)
        self.assertIn("--sort-discussions=VALUE", readme)
        self.assertIn("sort_discussions", readme)


class SearchDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "XuLan", "phase": "blind", "content": "Alpha memo"},
            {"persona": "chengli", "phase": "collision", "content": "beta alpha"},
            {"persona": 123, "phase": None, "content": 456},
            {"persona": "chengli", "phase": "blind", "content": "gamma"},
        ]}

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_search_case_insensitive_across_fields_and_terms(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(data, search=["ALPHA"]))
        self.assertEqual(self._contents(parsed), ["Alpha memo", "beta alpha"])
        self.assertEqual(parsed["search_filter"], ["ALPHA"])
        self.assertEqual(parsed["discussions_total"], 2)
        # Each term may match a different field; terms are AND-ed.
        parsed = json.loads(fetch_report.render_report_json(data, search=["xulan", "BLIND"]))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        parsed = json.loads(fetch_report.render_report_json(data, search=["alpha", "gamma"]))
        self.assertEqual(self._contents(parsed), [])
        self.assertEqual(parsed["discussions_total"], 0)

    def test_search_unset_byte_identical_and_all_formats(self):
        data = self._data()
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html):
            self.assertNotIn("search_filter", render(data))
            out = render(data, search=["gamma"])
            self.assertIn("gamma", out); self.assertNotIn("Alpha memo", out)
        self.assertNotIn("search_filter", json.loads(fetch_report.render_report_json(data)))

    def test_search_before_truncation_and_with_filters_sort(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["alpha"], max_discussions=1))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        self.assertEqual((parsed["discussions_total"], parsed["discussions_rendered"]), (2, 1))
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["chengli"], exclude_phase=["blind"], sort_discussions="phase"))
        self.assertEqual(self._contents(parsed), ["beta alpha"])

    def test_cli_search_check_echo_and_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--search=ALPHA",
                 "--search", "memo", "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["search_filter"], ["ALPHA", "memo"])
            self.assertEqual(self._contents(parsed), ["Alpha memo"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--search", "alpha", "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_filter"], ["alpha"])
            self.assertEqual(summary["discussions_total"], 2)
            for bad in (["--search"], ["--search="], ["--search", "--stdout"]):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td)
                self.assertEqual(rc, 1, bad); self.assertIn("error:", stderr)

    def test_function_layer_rejects_invalid_search(self):
        data = self._data()
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html, fetch_report.render_report_json):
            for bad in ("alpha", [], [""], [123]):
                with self.assertRaises(ValueError):
                    render(data, search=bad)
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(data, "x", search="alpha")

    def test_usage_and_readme_document_search(self):
        self.assertIn("--search TEXT", fetch_report.USAGE)
        self.assertIn("--search=TEXT", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--search TEXT", readme)
        self.assertIn("--search=TEXT", readme)
        self.assertIn("search_filter", readme)


class ContainsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "x-b"},
                {"persona": "XuLan", "phase": "Blind", "content": "X-B"},
                {"persona": "chengli", "phase": "collision", "content": "c-c"},
                {"persona": "wenzheng", "phase": "resolution", "content": "w-r"},
                {"persona": 123, "phase": None, "content": "bad"},
                {"phase": "blind", "content": "missing-p"},
                {"persona": "xulan", "content": "missing-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_substring_match_all_formats_and_case_sensitive(self):
        data = self._data()
        md = fetch_report.render_report(data, persona_contains=["xul"])
        self.assertEqual(md.count("### "), 2)
        self.assertIn("x-b", md)
        self.assertIn("missing-ph", md)
        self.assertNotIn("X-B", md)
        self.assertNotIn("c-c", md)

        txt = fetch_report.render_report_text(data, persona_contains=["xul"])
        self.assertIn("x-b", txt)
        self.assertIn("missing-ph", txt)
        self.assertNotIn("X-B", txt)

        html = fetch_report.render_report_html(
            data, persona_contains=["xul"]
        )
        self.assertEqual(html.count('<section class="discussion">'), 2)
        self.assertIn("x-b", html)
        self.assertNotIn("X-B", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, persona_contains=["xul"])
        )
        self.assertEqual(self._contents(parsed), ["x-b", "missing-ph"])
        self.assertEqual(parsed["persona_contains"], ["xul"])
        self.assertNotIn("phase_contains", parsed)

        for kwargs in (
            {"persona_contains": ["XULAN"]},
            {"persona_contains": ["xulAN"]},
            {"phase_contains": ["BLIND"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, phase_contains=["blind", "BLIND"]
            )
        )
        self.assertEqual(self._contents(parsed), ["x-b", "missing-p"])
        parsed = json.loads(
            fetch_report.render_report_json(data, persona_contains=["XuL"])
        )
        self.assertEqual(self._contents(parsed), ["X-B"])
        parsed = json.loads(
            fetch_report.render_report_json(data, phase_contains=["Blind"])
        )
        self.assertEqual(self._contents(parsed), ["X-B"])

    def test_or_within_flag_and_and_across_flags(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, persona_contains=["xul", "wenz"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["x-b", "w-r", "missing-ph"]
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["persona_contains"], ["xul", "wenz"])

        parsed = json.loads(
            fetch_report.render_report_json(
                data, phase_contains=["blind", "solution"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["x-b", "w-r", "missing-p"]
        )
        self.assertEqual(parsed["phase_contains"], ["blind", "solution"])

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona_contains=["xul", "wenz"],
                phase_contains=["blind", "solution"],
            )
        )
        self.assertEqual(self._contents(parsed), ["x-b", "w-r"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["persona_contains"], ["xul", "wenz"])
        self.assertEqual(parsed["phase_contains"], ["blind", "solution"])

    def test_non_string_and_missing_fields_never_match(self):
        data = self._data()
        for kwargs in (
            {"persona_contains": ["123"]},
            {"phase_contains": ["None"]},
            {"persona_contains": ["xul"], "phase_contains": ["solution"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(parsed["discussions"], [])

        parsed = json.loads(
            fetch_report.render_report_json(
                data, phase_contains=["blind"]
            )
        )
        self.assertEqual(self._contents(parsed), ["x-b", "missing-p"])
        self.assertNotIn("missing-ph", self._contents(parsed))

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "persona_contains": ["xul"],
            "phase_contains": ["blind"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["persona_contains"], ["xul"])
        self.assertEqual(parsed["phase_contains"], ["blind"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["persona_contains"], ["xul"])
        self.assertEqual(summary["phase_contains"], ["blind"])

    def test_cli_equals_form_all_formats_and_check_echo(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "persona_contains": ["xul", "wenz"],
                "phase_contains": ["blind", "solution"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--persona-contains=xul",
                "--persona-contains",
                "wenz",
                "--phase-contains=blind",
                "--phase-contains",
                "solution",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check",
                 "--persona-contains=xul", "--phase-contains=blind"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_contains"], ["xul"])
            self.assertEqual(summary["phase_contains"], ["blind"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout",
                 "--persona-contains=xul"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["persona_contains"], ["xul"])
            self.assertNotIn("phase_contains", parsed)

    def test_empty_and_missing_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in ("--persona-contains", "--phase-contains"):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_contains_and_default_identical(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("persona_contains", "phase_contains"):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
            with self.subTest(fn=fn.__name__, default=True):
                self.assertEqual(
                    fn(data),
                    fn(
                        data,
                        persona_contains=None,
                        phase_contains=None,
                    ),
                )
        report = fetch_report.render_report(data)
        for name in ("persona_contains", "phase_contains"):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("persona_contains", parsed)
        self.assertNotIn("phase_contains", parsed)
        summary = fetch_report.summarize_report(data, report)
        self.assertNotIn("persona_contains", summary)
        self.assertNotIn("phase_contains", summary)
        self.assertEqual(summary["discussions_total"], 7)
        self.assertEqual(summary["discussions_rendered"], 7)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)

    def test_usage_and_readme_document_contains(self):
        for text in (fetch_report.USAGE,):
            self.assertIn("--persona-contains TEXT", text)
            self.assertIn("--persona-contains=TEXT", text)
            self.assertIn("--phase-contains TEXT", text)
            self.assertIn("--phase-contains=TEXT", text)
            self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--persona-contains TEXT", readme)
        self.assertIn("--persona-contains=TEXT", readme)
        self.assertIn("--phase-contains TEXT", readme)
        self.assertIn("--phase-contains=TEXT", readme)
        self.assertIn("persona_contains", readme)
        self.assertIn("phase_contains", readme)


class ExcludeContainsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "keep-xb"},
                {"persona": "XuLan", "phase": "blind", "content": "keep-Xb"},
                {"persona": "xulan", "phase": "collision", "content": "drop-xc"},
                {"persona": "chengli", "phase": "blind", "content": "drop-cb"},
                {"persona": "wenzheng", "phase": "resolution", "content": "keep-wr"},
                {"persona": 123, "phase": None, "content": "keep-bad"},
                {"phase": "blind", "content": "keep-missing-p"},
                {"persona": "xulan", "content": "keep-missing-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_basic_exclusion_both_dimensions_and_or_combine(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_contains=["xul"]))
        self.assertEqual(
            self._contents(parsed),
            ["keep-Xb", "drop-cb", "keep-wr", "keep-bad", "keep-missing-p"],
        )
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["exclude_persona_contains"], ["xul"])
        self.assertNotIn("exclude_phase_contains", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_contains=["blind"]))
        self.assertEqual(
            self._contents(parsed),
            ["drop-xc", "keep-wr", "keep-bad", "keep-missing-ph"],
        )
        self.assertEqual(parsed["exclude_phase_contains"], ["blind"])
        self.assertNotIn("exclude_persona_contains", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            exclude_persona_contains=["xul"],
            exclude_phase_contains=["blind"],
        ))
        self.assertEqual(self._contents(parsed), ["keep-wr", "keep-bad"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["exclude_persona_contains"], ["xul"])
        self.assertEqual(parsed["exclude_phase_contains"], ["blind"])

    def test_repeatable_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_contains=["xul", "wenz"]))
        self.assertEqual(
            self._contents(parsed),
            ["keep-Xb", "drop-cb", "keep-bad", "keep-missing-p"],
        )
        self.assertEqual(parsed["exclude_persona_contains"], ["xul", "wenz"])

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_contains=["blind", "resolution"]))
        self.assertEqual(
            self._contents(parsed),
            ["drop-xc", "keep-bad", "keep-missing-ph"],
        )
        self.assertEqual(
            parsed["exclude_phase_contains"], ["blind", "resolution"]
        )

        parsed = json.loads(fetch_report.render_report_json(
            data,
            exclude_persona_contains=["wenz"],
            exclude_phase_contains=["blind", "collision"],
        ))
        self.assertEqual(
            self._contents(parsed), ["keep-bad", "keep-missing-ph"]
        )

    def test_case_sensitive_original_field_only(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_contains=["XuL"]))
        dropped = set(self._contents(parsed))
        self.assertNotIn("keep-Xb", dropped)
        self.assertIn("keep-xb", dropped)
        self.assertIn("drop-xc", dropped)
        self.assertEqual(parsed["discussions_total"], 7)

        for kwargs in (
            {"exclude_persona_contains": ["XUL"]},
            {"exclude_persona_contains": ["drop"]},
            {"exclude_phase_contains": ["BLIND"]},
            {"exclude_phase_contains": ["keep"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(fetch_report.render_report_json(
                    data, **kwargs))
                self.assertEqual(parsed["discussions_total"], 8)

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_contains=["Blind"]))
        self.assertEqual(parsed["discussions_total"], 8)

    def test_non_string_and_missing_fields_kept(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_contains=["123"]))
        self.assertEqual(parsed["discussions_total"], 8)
        self.assertIn("keep-bad", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_contains=["None"]))
        self.assertEqual(parsed["discussions_total"], 8)
        self.assertIn("keep-bad", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_contains=["xul"]))
        self.assertIn("keep-bad", self._contents(parsed))
        self.assertIn("keep-missing-p", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_contains=["blind"]))
        self.assertIn("keep-bad", self._contents(parsed))
        self.assertIn("keep-missing-ph", self._contents(parsed))

    def test_combined_with_include_contains_and_search(self):
        data = self._data()
        kwargs = {
            "persona_contains": ["xul", "XuL"],
            "exclude_phase_contains": ["collision"],
            "search": ["keep"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(
            self._contents(parsed), ["keep-xb", "keep-Xb", "keep-missing-ph"]
        )
        self.assertEqual(parsed["exclude_phase_contains"], ["collision"])
        self.assertNotIn("exclude_persona_contains", parsed)

        kwargs["exclude_persona_contains"] = ["xul"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["keep-Xb"])
        self.assertEqual(parsed["discussions_total"], 1)

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "exclude_persona_contains": ["cheng"],
            "exclude_phase_contains": ["collision"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["exclude_persona_contains"], ["cheng"])
        self.assertEqual(parsed["exclude_phase_contains"], ["collision"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertNotIn("zzz", report)
        self.assertNotIn("yy", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["exclude_persona_contains"], ["cheng"])
        self.assertEqual(summary["exclude_phase_contains"], ["collision"])

    def test_cli_equals_form_all_formats_json_and_check_echo(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "exclude_persona_contains": ["xul", "wenz"],
                "exclude_phase_contains": ["collision"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--exclude-persona-contains=xul",
                "--exclude-persona-contains",
                "wenz",
                "--exclude-phase-contains=collision",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["exclude_persona_contains"], ["xul", "wenz"]
            )
            self.assertEqual(parsed["exclude_phase_contains"], ["collision"])

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check",
                 "--exclude-persona-contains=xul",
                 "--exclude-phase-contains", "blind"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_persona_contains"], ["xul"])
            self.assertEqual(summary["exclude_phase_contains"], ["blind"])
            self.assertEqual(summary["discussions_total"], 2)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("exclude_persona_contains", summary)
            self.assertNotIn("exclude_phase_contains", summary)

    def test_echo_only_when_set_and_unset_unchanged(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_contains=["xul"]))
        self.assertEqual(parsed["exclude_persona_contains"], ["xul"])
        self.assertNotIn("exclude_phase_contains", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_contains=["blind"]))
        self.assertEqual(parsed["exclude_phase_contains"], ["blind"])
        self.assertNotIn("exclude_persona_contains", parsed)

        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        exclude_persona_contains=None,
                        exclude_phase_contains=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("exclude_persona_contains", parsed)
        self.assertNotIn("exclude_phase_contains", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("exclude_persona_contains", summary)
        self.assertNotIn("exclude_phase_contains", summary)
        self.assertEqual(summary["discussions_total"], 8)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_missing_and_invalid_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in (
                "--exclude-persona-contains",
                "--exclude-phase-contains",
            ):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in (
                "exclude_persona_contains",
                "exclude_phase_contains",
            ):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in ("exclude_persona_contains", "exclude_phase_contains"):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

    def test_usage_and_readme_document_exclude_contains(self):
        for text in (fetch_report.USAGE,):
            self.assertIn("--exclude-persona-contains TEXT", text)
            self.assertIn("--exclude-persona-contains=TEXT", text)
            self.assertIn("--exclude-phase-contains TEXT", text)
            self.assertIn("--exclude-phase-contains=TEXT", text)
            self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--exclude-persona-contains TEXT", readme)
        self.assertIn("--exclude-persona-contains=TEXT", readme)
        self.assertIn("--exclude-phase-contains TEXT", readme)
        self.assertIn("--exclude-phase-contains=TEXT", readme)
        self.assertIn("exclude_persona_contains", readme)
        self.assertIn("exclude_phase_contains", readme)


class ExcludeStartsWithFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "x-b"},
                {"persona": "XuLan", "phase": "Blind", "content": "X-B"},
                {"persona": "chengli", "phase": "collision", "content": "c-c"},
                {"persona": "wenzheng", "phase": "resolution", "content": "w-r"},
                {"persona": 123, "phase": None, "content": "bad"},
                {"phase": "blind", "content": "missing-p"},
                {"persona": "xulan", "content": "missing-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_basic_exclusion_both_dimensions_and_or_combine(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_starts_with=["xul"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "w-r", "bad", "missing-p"],
        )
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(
            parsed["exclude_persona_starts_with"], ["xul"]
        )
        self.assertNotIn("exclude_phase_starts_with", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_starts_with=["bli"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "w-r", "bad", "missing-ph"],
        )
        self.assertEqual(parsed["exclude_phase_starts_with"], ["bli"])
        self.assertNotIn("exclude_persona_starts_with", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            exclude_persona_starts_with=["xul"],
            exclude_phase_starts_with=["bli"],
        ))
        self.assertEqual(
            self._contents(parsed), ["X-B", "c-c", "w-r", "bad"]
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(
            parsed["exclude_persona_starts_with"], ["xul"]
        )
        self.assertEqual(parsed["exclude_phase_starts_with"], ["bli"])

    def test_repeatable_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_starts_with=["xul", "wenz"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "bad", "missing-p"],
        )
        self.assertEqual(
            parsed["exclude_persona_starts_with"], ["xul", "wenz"]
        )

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_starts_with=["bli", "res"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "bad", "missing-ph"],
        )
        self.assertEqual(
            parsed["exclude_phase_starts_with"], ["bli", "res"]
        )

        parsed = json.loads(fetch_report.render_report_json(
            data,
            exclude_persona_starts_with=["wenz"],
            exclude_phase_starts_with=["bli", "col"],
        ))
        self.assertEqual(
            self._contents(parsed), ["X-B", "bad", "missing-ph"]
        )

    def test_case_sensitive_original_field_only(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_starts_with=["XuL"]))
        kept = set(self._contents(parsed))
        self.assertIn("x-b", kept)
        self.assertNotIn("X-B", kept)
        self.assertIn("c-c", kept)
        self.assertEqual(parsed["discussions_total"], 6)

        for kwargs in (
            {"exclude_persona_starts_with": ["XUL"]},
            {"exclude_persona_starts_with": ["xulAN"]},
            {"exclude_phase_starts_with": ["BLI"]},
            {"exclude_phase_starts_with": ["blindX"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(fetch_report.render_report_json(
                    data, **kwargs))
                self.assertEqual(parsed["discussions_total"], 7)

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_starts_with=["Bli"]))
        self.assertEqual(parsed["discussions_total"], 6)
        self.assertNotIn("X-B", self._contents(parsed))

    def test_non_string_and_missing_fields_kept(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_starts_with=["1"]))
        self.assertEqual(parsed["discussions_total"], 7)
        self.assertIn("bad", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_starts_with=["N"]))
        self.assertEqual(parsed["discussions_total"], 7)
        self.assertIn("bad", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_starts_with=["xul"]))
        self.assertIn("bad", self._contents(parsed))
        self.assertIn("missing-p", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_starts_with=["bli"]))
        self.assertIn("bad", self._contents(parsed))
        self.assertIn("missing-ph", self._contents(parsed))

    def test_combined_with_persona_starts_with_and_search(self):
        data = self._data()
        kwargs = {
            "persona_starts_with": ["xul", "wenz"],
            "search": ["-"],
            "exclude_phase_starts_with": ["res"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["x-b", "missing-ph"])
        self.assertEqual(parsed["exclude_phase_starts_with"], ["res"])
        self.assertNotIn("exclude_persona_starts_with", parsed)

        kwargs["exclude_persona_starts_with"] = ["xul"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), [])
        self.assertEqual(parsed["discussions_total"], 0)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_starts_with=["xul", "wenz"],
            exclude_persona_starts_with=["xul", "wen"],
        ))
        self.assertEqual(parsed["discussions_total"], 0)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_starts_with=["xul", "wenz"],
            exclude_persona_starts_with=["wen"],
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "missing-ph"]
        )
        self.assertEqual(parsed["discussions_total"], 2)

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "exclude_persona_starts_with": ["cheng"],
            "exclude_phase_starts_with": ["col"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            parsed["exclude_persona_starts_with"], ["cheng"]
        )
        self.assertEqual(parsed["exclude_phase_starts_with"], ["col"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertNotIn("zzz", report)
        self.assertNotIn("yy", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(
            summary["exclude_persona_starts_with"], ["cheng"]
        )
        self.assertEqual(summary["exclude_phase_starts_with"], ["col"])

    def test_cli_equals_form_all_formats_json_and_check_echo(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "exclude_persona_starts_with": ["xul", "wenz"],
                "exclude_phase_starts_with": ["col"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--exclude-persona-starts-with=xul",
                "--exclude-persona-starts-with",
                "wenz",
                "--exclude-phase-starts-with=col",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["exclude_persona_starts_with"], ["xul", "wenz"]
            )
            self.assertEqual(
                parsed["exclude_phase_starts_with"], ["col"]
            )

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json", str(path), "--check",
                    "--exclude-persona-starts-with=xul",
                    "--exclude-phase-starts-with", "bli",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(
                summary["exclude_persona_starts_with"], ["xul"]
            )
            self.assertEqual(
                summary["exclude_phase_starts_with"], ["bli"]
            )
            self.assertEqual(summary["discussions_total"], 4)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("exclude_persona_starts_with", summary)
            self.assertNotIn("exclude_phase_starts_with", summary)

    def test_echo_only_when_set_and_unset_unchanged(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_starts_with=["xul"]))
        self.assertEqual(
            parsed["exclude_persona_starts_with"], ["xul"]
        )
        self.assertNotIn("exclude_phase_starts_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_starts_with=["bli"]))
        self.assertEqual(parsed["exclude_phase_starts_with"], ["bli"])
        self.assertNotIn("exclude_persona_starts_with", parsed)

        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        exclude_persona_starts_with=None,
                        exclude_phase_starts_with=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("exclude_persona_starts_with", parsed)
        self.assertNotIn("exclude_phase_starts_with", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("exclude_persona_starts_with", summary)
        self.assertNotIn("exclude_phase_starts_with", summary)
        self.assertEqual(summary["discussions_total"], 7)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_missing_and_invalid_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in (
                "--exclude-persona-starts-with",
                "--exclude-phase-starts-with",
            ):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in (
                "exclude_persona_starts_with",
                "exclude_phase_starts_with",
            ):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in (
            "exclude_persona_starts_with",
            "exclude_phase_starts_with",
        ):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

    def test_usage_and_readme_document_exclude_starts_with(self):
        for text in (fetch_report.USAGE,):
            self.assertIn("--exclude-persona-starts-with TEXT", text)
            self.assertIn("--exclude-persona-starts-with=TEXT", text)
            self.assertIn("--exclude-phase-starts-with TEXT", text)
            self.assertIn("--exclude-phase-starts-with=TEXT", text)
            self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--exclude-persona-starts-with TEXT", readme)
        self.assertIn("--exclude-persona-starts-with=TEXT", readme)
        self.assertIn("--exclude-phase-starts-with TEXT", readme)
        self.assertIn("--exclude-phase-starts-with=TEXT", readme)
        self.assertIn("exclude_persona_starts_with", readme)
        self.assertIn("exclude_phase_starts_with", readme)


class ExcludeSearchDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "XuLan", "phase": "blind", "content": "Alpha memo"},
            {"persona": "chengli", "phase": "collision", "content": "beta alpha"},
            {"persona": 123, "phase": None, "content": 456},
            {"persona": "chengli", "phase": "blind", "content": "gamma"},
        ]}

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_basic_exclude_and_case_insensitive_cross_field(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["ALPHA"]))
        self.assertEqual(self._contents(parsed), ["456", "gamma"])
        self.assertEqual(parsed["exclude_search_filter"], ["ALPHA"])
        self.assertEqual(parsed["discussions_total"], 2)
        # Term can match persona/phase/content fields.
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["XULAN"]))
        self.assertEqual(self._contents(parsed), ["beta alpha", "456", "gamma"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["blind"]))
        self.assertEqual(self._contents(parsed), ["beta alpha", "456"])

    def test_multiple_terms_are_any_of(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["alpha", "gamma"]))
        self.assertEqual(self._contents(parsed), ["456"])
        self.assertEqual(parsed["discussions_total"], 1)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["alpha", "gamma", "nomatch"]))
        self.assertEqual(self._contents(parsed), ["456"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["alpha", "nomatch"]))
        self.assertEqual(self._contents(parsed), ["456", "gamma"])

    def test_non_string_fields_never_match(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(self._contents(parsed),
                         ["Alpha memo", "beta alpha", "456", "gamma"])
        # A string field on the same entry still matches normally.
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["chengli"]))
        self.assertEqual(self._contents(parsed),
                         ["Alpha memo", "456"])

    def test_combined_with_search_exclusion_wins(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["alpha"], exclude_search=["beta"]))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["alpha"], exclude_search=["alpha"]))
        self.assertEqual(self._contents(parsed), [])
        self.assertEqual(parsed["discussions_total"], 0)
        self.assertEqual(parsed["search_filter"], ["alpha"])
        self.assertEqual(parsed["exclude_search_filter"], ["alpha"])

    def test_combined_with_persona_filter_and_truncation_counts(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, persona=["chengli"], exclude_search=["gamma"]))
        self.assertEqual(self._contents(parsed), ["beta alpha"])
        self.assertEqual(parsed["discussions_total"], 1)

        data = {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "chengli", "phase": "blind", "content": "keep"},
            {"persona": "chengli", "phase": "blind", "content": "drop1"},
            {"persona": "chengli", "phase": "blind", "content": "keep2"},
            {"persona": "chengli", "phase": "blind", "content": "drop2"},
        ]}
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["drop"], max_discussions=1))
        self.assertEqual(self._contents(parsed), ["keep"])
        self.assertEqual(
            (parsed["discussions_total"], parsed["discussions_rendered"]),
            (2, 1))
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html):
            out = render(data, exclude_search=["drop"], max_discussions=1)
            self.assertIn("另有 1 条记录未渲染", out)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(
                data, exclude_search=["drop"], max_discussions=1),
            exclude_search=["drop"], max_discussions=1)
        self.assertEqual(
            (summary["discussions_total"], summary["discussions_rendered"]),
            (2, 1))
        self.assertEqual(summary["exclude_search_filter"], ["drop"])

    def test_cli_json_and_check_echo_present_and_absent(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--exclude-search=ALPHA", "--exclude-search", "beta",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_search_filter"],
                             ["ALPHA", "beta"])
            self.assertEqual(self._contents(parsed), ["456", "gamma"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("exclude_search_filter", json.loads(stdout))
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--exclude-search", "alpha",
                 "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_search_filter"], ["alpha"])
            self.assertEqual(summary["discussions_total"], 2)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td)
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("exclude_search_filter", json.loads(stdout))

    def test_cli_invalid_missing_value_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            for bad in (["--exclude-search"], ["--exclude-search="],
                        ["--exclude-search", "--stdout"]):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td)
                self.assertEqual(rc, 1, bad)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.splitlines()[0].startswith("error: "))
                self.assertIn("usage:", stderr)

    def test_function_layer_rejects_invalid_exclude_search(self):
        data = self._data()
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html, fetch_report.render_report_json):
            for bad in ("alpha", [], [""], [123]):
                with self.assertRaises(ValueError):
                    render(data, exclude_search=bad)
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(data, "x", exclude_search="alpha")

    def test_unset_byte_identical_all_formats(self):
        data = self._data()
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html, fetch_report.render_report_json):
            self.assertEqual(render(data), render(data, exclude_search=None))
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("exclude_search_filter", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data))
        self.assertNotIn("exclude_search_filter", summary)

    def test_usage_and_readme_document_exclude_search(self):
        self.assertIn("--exclude-search TEXT", fetch_report.USAGE)
        self.assertIn("--exclude-search=TEXT", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--exclude-search TEXT", readme)
        self.assertIn("--exclude-search=TEXT", readme)
        self.assertIn("exclude_search_filter", readme)


class SearchStartsWithDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "AlphaOne", "phase": "blind", "content": "memo"},
            {"persona": "x", "phase": "BetaPhase", "content": "note"},
            {"persona": "x", "phase": "p", "content": "GammaContent"},
            {"persona": "midAlpha", "phase": "p", "content": "beta"},
            {"persona": 123, "phase": None, "content": 456},
            {"persona": "cheng", "phase": "collision", "content": "keep"},
        ]}

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_prefix_hit_per_field_and_mid_string_miss(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["alpha"]))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["beta"]))
        self.assertEqual(self._contents(parsed), ["note", "beta"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["gamma"]))
        self.assertEqual(self._contents(parsed), ["GammaContent"])
        # "Alpha" occurs mid-string in persona "midAlpha" but not as prefix.
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["Alpha"]))
        self.assertEqual(self._contents(parsed), ["memo"])

    def test_multiple_terms_are_or(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["alpha", "gamma"]))
        self.assertEqual(self._contents(parsed), ["memo", "GammaContent"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["alpha", "nomatch"]))
        self.assertEqual(self._contents(parsed), ["memo"])

    def test_exclude_drops_and_multiple_terms_or(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["alpha"]))
        self.assertEqual(self._contents(parsed),
                         ["note", "GammaContent", "beta", "456", "keep"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["alpha", "beta"]))
        self.assertEqual(self._contents(parsed),
                         ["GammaContent", "456", "keep"])
        self.assertEqual(parsed["exclude_search_starts_with"],
                         ["alpha", "beta"])

    def test_combined_include_exclude_and_other_filters(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_starts_with=["alpha", "beta"],
            exclude_search_starts_with=["beta"],
        ))
        self.assertEqual(self._contents(parsed), ["memo"])
        self.assertEqual(parsed["search_starts_with"], ["alpha", "beta"])
        self.assertEqual(parsed["exclude_search_starts_with"], ["beta"])
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_starts_with=["alpha"],
            search=["memo"],
            persona=["AlphaOne"],
        ))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_starts_with=["alpha", "gamma"],
            max_discussions=1,
        ))
        self.assertEqual(self._contents(parsed), ["memo"])
        self.assertEqual(
            (parsed["discussions_total"], parsed["discussions_rendered"]),
            (2, 1))

    def test_casefold_default_and_case_sensitive(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["alpha"]))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), [])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["Alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["alpha"]))
        self.assertNotIn("memo", self._contents(parsed))
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["alpha"],
            case_sensitive_search=True))
        self.assertIn("memo", self._contents(parsed))
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["Alpha"],
            case_sensitive_search=True))
        self.assertNotIn("memo", self._contents(parsed))

    def test_missing_and_non_string_fields_never_match_or_exclude(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 6)
        # A string field on the same entry still matches normally.
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["cheng"]))
        self.assertEqual(self._contents(parsed), ["keep"])

    def test_cli_equals_form_echo_check_and_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--search-starts-with=ALPHA", "--search-starts-with", "gamma",
                 "--exclude-search-starts-with=gamma",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["search_starts_with"],
                             ["ALPHA", "gamma"])
            self.assertEqual(parsed["exclude_search_starts_with"], ["gamma"])
            self.assertEqual(self._contents(parsed), ["memo"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--exclude-search-starts-with", "beta",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_search_starts_with"], ["beta"])
            self.assertEqual(self._contents(parsed),
                             ["memo", "GammaContent", "456", "keep"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--search-starts-with", "alpha",
                 "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_starts_with"], ["alpha"])
            self.assertEqual(summary["discussions_total"], 1)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--exclude-search-starts-with",
                 "beta", "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_search_starts_with"], ["beta"])
            self.assertEqual(summary["discussions_total"], 4)
            for bad in (["--search-starts-with"], ["--search-starts-with="],
                        ["--search-starts-with", "--stdout"],
                        ["--exclude-search-starts-with"],
                        ["--exclude-search-starts-with="],
                        ["--exclude-search-starts-with", "--stdout"]):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td)
                self.assertEqual(rc, 1, bad)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.splitlines()[0].startswith("error: "))
                self.assertIn("usage:", stderr)

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html,
                       fetch_report.render_report_json):
            for name in ("search_starts_with",
                         "exclude_search_starts_with"):
                for bad in ("alpha", [], [""], [123]):
                    with self.assertRaises(ValueError):
                        render(data, **{name: bad})
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", search_starts_with="alpha")
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", exclude_search_starts_with="alpha")

    def test_formats_check_and_json_echo_only_when_set(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html):
            self.assertNotIn("search_starts_with", render(data))
            self.assertNotIn("exclude_search_starts_with", render(data))
            out = render(data, search_starts_with=["gamma"])
            self.assertIn("GammaContent", out)
            self.assertNotIn("AlphaOne", out)
            out = render(data, exclude_search_starts_with=["alpha"])
            self.assertNotIn("AlphaOne", out)
            self.assertIn("GammaContent", out)
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("search_starts_with", parsed)
        self.assertNotIn("exclude_search_starts_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, search_starts_with=["alpha"]))
        self.assertEqual(parsed["search_starts_with"], ["alpha"])
        self.assertNotIn("exclude_search_starts_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_starts_with=["beta"]))
        self.assertEqual(parsed["exclude_search_starts_with"], ["beta"])
        self.assertNotIn("search_starts_with", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data))
        self.assertNotIn("search_starts_with", summary)
        self.assertNotIn("exclude_search_starts_with", summary)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(
                data, search_starts_with=["alpha"]),
            search_starts_with=["alpha"])
        self.assertEqual(summary["search_starts_with"], ["alpha"])
        self.assertNotIn("exclude_search_starts_with", summary)

    def test_unset_byte_identical(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html,
                       fetch_report.render_report_json):
            self.assertEqual(
                render(data),
                render(data, search_starts_with=None,
                       exclude_search_starts_with=None))

    def test_usage_and_readme_document_flags(self):
        self.assertIn("--search-starts-with TEXT", fetch_report.USAGE)
        self.assertIn("--search-starts-with=TEXT", fetch_report.USAGE)
        self.assertIn("--exclude-search-starts-with TEXT",
                      fetch_report.USAGE)
        self.assertIn("--exclude-search-starts-with=TEXT",
                      fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--search-starts-with TEXT", readme)
        self.assertIn("--search-starts-with=TEXT", readme)
        self.assertIn("--exclude-search-starts-with TEXT", readme)
        self.assertIn("--exclude-search-starts-with=TEXT", readme)
        self.assertIn("search_starts_with", readme)
        self.assertIn("exclude_search_starts_with", readme)


class SearchEndsWithDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "OneAlpha", "phase": "blind", "content": "memo"},
            {"persona": "x", "phase": "PhaseBeta", "content": "note"},
            {"persona": "x", "phase": "p", "content": "ContentGamma"},
            {"persona": "AlphaMidKeeper", "phase": "p", "content": "betaX"},
            {"persona": 123, "phase": None, "content": 456},
            {"persona": "cheng", "phase": "suffix", "content": "keep"},
        ]}

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_suffix_hit_per_field_and_mid_string_miss(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["alpha"]))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["beta"]))
        self.assertEqual(self._contents(parsed), ["note"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["gamma"]))
        self.assertEqual(self._contents(parsed), ["ContentGamma"])
        # "Alpha" occurs mid-string in persona "AlphaMidKeeper" but not at end.
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["Alpha"]))
        self.assertEqual(self._contents(parsed), ["memo"])

    def test_multiple_terms_are_or(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["alpha", "gamma"]))
        self.assertEqual(self._contents(parsed), ["memo", "ContentGamma"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["alpha", "nomatch"]))
        self.assertEqual(self._contents(parsed), ["memo"])

    def test_exclude_drops_and_multiple_terms_or(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["alpha"]))
        self.assertEqual(self._contents(parsed),
                         ["note", "ContentGamma", "betaX", "456", "keep"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["alpha", "suffix"]))
        self.assertEqual(self._contents(parsed),
                         ["note", "ContentGamma", "betaX", "456"])
        self.assertEqual(parsed["exclude_search_ends_with"],
                         ["alpha", "suffix"])

    def test_combined_include_exclude_starts_with_and_other_filters(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_ends_with=["alpha", "beta"],
            exclude_search_ends_with=["beta"],
        ))
        self.assertEqual(self._contents(parsed), ["memo"])
        self.assertEqual(parsed["search_ends_with"], ["alpha", "beta"])
        self.assertEqual(parsed["exclude_search_ends_with"], ["beta"])
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_ends_with=["beta"],
            search_starts_with=["phase"],
            search=["note"],
            persona=["x"],
        ))
        self.assertEqual(self._contents(parsed), ["note"])
        self.assertEqual(parsed["search_starts_with"], ["phase"])
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_ends_with=["alpha", "gamma"],
            max_discussions=1,
        ))
        self.assertEqual(self._contents(parsed), ["memo"])
        self.assertEqual(
            (parsed["discussions_total"], parsed["discussions_rendered"]),
            (2, 1))

    def test_casefold_default_and_case_sensitive(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["alpha"]))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), [])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["Alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["alpha"]))
        self.assertNotIn("memo", self._contents(parsed))
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["alpha"],
            case_sensitive_search=True))
        self.assertIn("memo", self._contents(parsed))
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["Alpha"],
            case_sensitive_search=True))
        self.assertNotIn("memo", self._contents(parsed))

    def test_missing_and_non_string_fields_never_match_or_exclude(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 6)
        # A string field on the same entry still matches normally.
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["cheng"]))
        self.assertEqual(self._contents(parsed), ["keep"])

    def test_cli_equals_form_echo_check_and_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--search-ends-with=ALPHA", "--search-ends-with", "gamma",
                 "--exclude-search-ends-with=gamma",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["search_ends_with"],
                             ["ALPHA", "gamma"])
            self.assertEqual(parsed["exclude_search_ends_with"], ["gamma"])
            self.assertEqual(self._contents(parsed), ["memo"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--exclude-search-ends-with", "beta",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_search_ends_with"], ["beta"])
            self.assertEqual(self._contents(parsed),
                             ["memo", "ContentGamma", "betaX", "456", "keep"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--search-ends-with", "alpha",
                 "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_ends_with"], ["alpha"])
            self.assertEqual(summary["discussions_total"], 1)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--exclude-search-ends-with",
                 "beta", "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_search_ends_with"], ["beta"])
            self.assertEqual(summary["discussions_total"], 5)
            for bad in (["--search-ends-with"], ["--search-ends-with="],
                        ["--search-ends-with", "--stdout"],
                        ["--exclude-search-ends-with"],
                        ["--exclude-search-ends-with="],
                        ["--exclude-search-ends-with", "--stdout"]):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td)
                self.assertEqual(rc, 1, bad)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.splitlines()[0].startswith("error: "))
                self.assertIn("usage:", stderr)

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html,
                       fetch_report.render_report_json):
            for name in ("search_ends_with",
                         "exclude_search_ends_with"):
                for bad in ("alpha", [], [""], [123]):
                    with self.assertRaises(ValueError):
                        render(data, **{name: bad})
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", search_ends_with="alpha")
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", exclude_search_ends_with="alpha")

    def test_formats_check_and_json_echo_only_when_set(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html):
            self.assertNotIn("search_ends_with", render(data))
            self.assertNotIn("exclude_search_ends_with", render(data))
            out = render(data, search_ends_with=["gamma"])
            self.assertIn("ContentGamma", out)
            self.assertNotIn("OneAlpha", out)
            out = render(data, exclude_search_ends_with=["alpha"])
            self.assertNotIn("OneAlpha", out)
            self.assertIn("ContentGamma", out)
            self.assertNotIn("search_ends_with", out)
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("search_ends_with", parsed)
        self.assertNotIn("exclude_search_ends_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, search_ends_with=["alpha"]))
        self.assertEqual(parsed["search_ends_with"], ["alpha"])
        self.assertNotIn("exclude_search_ends_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_ends_with=["beta"]))
        self.assertEqual(parsed["exclude_search_ends_with"], ["beta"])
        self.assertNotIn("search_ends_with", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data))
        self.assertNotIn("search_ends_with", summary)
        self.assertNotIn("exclude_search_ends_with", summary)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(
                data, search_ends_with=["alpha"]),
            search_ends_with=["alpha"])
        self.assertEqual(summary["search_ends_with"], ["alpha"])
        self.assertNotIn("exclude_search_ends_with", summary)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--search-ends-with", "alpha",
                 "--format=json", "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_ends_with"], ["alpha"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertEqual(summary["discussions_rendered"], 1)

    def test_unset_byte_identical(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html,
                       fetch_report.render_report_json):
            self.assertEqual(
                render(data),
                render(data, search_ends_with=None,
                       exclude_search_ends_with=None))

    def test_usage_and_readme_document_flags(self):
        self.assertIn("--search-ends-with TEXT", fetch_report.USAGE)
        self.assertIn("--search-ends-with=TEXT", fetch_report.USAGE)
        self.assertIn("--exclude-search-ends-with TEXT",
                      fetch_report.USAGE)
        self.assertIn("--exclude-search-ends-with=TEXT",
                      fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--search-ends-with TEXT", readme)
        self.assertIn("--search-ends-with=TEXT", readme)
        self.assertIn("--exclude-search-ends-with TEXT", readme)
        self.assertIn("--exclude-search-ends-with=TEXT", readme)
        self.assertIn("search_ends_with", readme)
        self.assertIn("exclude_search_ends_with", readme)


class SearchContainsDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "OneAlpha", "phase": "blind", "content": "memo"},
            {"persona": "x", "phase": "PhaseBeta", "content": "note"},
            {"persona": "x", "phase": "p", "content": "ContentGamma"},
            {"persona": "AlphaMidKeeper", "phase": "p", "content": "betaX"},
            {"persona": 123, "phase": None, "content": 456},
            {"persona": "cheng", "phase": "suffix", "content": "keep"},
            {"persona": "MissingFields", "phase": "p"},
        ]}

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_substring_hit_per_field_and_missing_non_string(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["mma"]))
        self.assertEqual(self._contents(parsed), ["ContentGamma"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["lpha"]))
        self.assertEqual(self._contents(parsed), ["memo", "betaX"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["keeper"]))
        self.assertEqual(self._contents(parsed), ["betaX"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["blind"]))
        self.assertEqual(self._contents(parsed), ["memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["123", "456", "none"]))
        self.assertEqual(parsed["discussions_total"], 7)
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["missing"]))
        self.assertEqual(self._contents(parsed), [""])
        self.assertEqual(parsed["discussions"][0]["persona"],
                         "MissingFields")
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["cheng"]))
        self.assertEqual(self._contents(parsed), ["keep"])

    def test_multiple_terms_are_or(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["keeper", "gamma"]))
        self.assertEqual(self._contents(parsed),
                         ["ContentGamma", "betaX"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["keeper", "nomatch"]))
        self.assertEqual(self._contents(parsed), ["betaX"])

    def test_exclude_drops_and_multiple_terms_or(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["pha"]))
        self.assertEqual(self._contents(parsed),
                         ["ContentGamma", "456", "keep", ""])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["pha", "suffix"]))
        self.assertEqual(self._contents(parsed),
                         ["ContentGamma", "456", ""])
        self.assertEqual(parsed["exclude_search_contains"],
                         ["pha", "suffix"])

    def test_combined_include_exclude_and_other_filters(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_contains=["pha", "gamma"],
            exclude_search_contains=["beta"],
        ))
        self.assertEqual(self._contents(parsed), ["memo", "ContentGamma"])
        self.assertEqual(parsed["search_contains"], ["pha", "gamma"])
        self.assertEqual(parsed["exclude_search_contains"], ["beta"])
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_contains=["pha", "gamma"],
            exclude_search_contains=["beta"],
            search=["gamma"],
            persona=["x"],
        ))
        self.assertEqual(self._contents(parsed), ["ContentGamma"])
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_contains=["pha", "gamma"],
            sort_discussions="content",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=2,
        ))
        self.assertEqual(self._contents(parsed), ["memo", "betaX"])
        self.assertEqual(
            (parsed["discussions_total"], parsed["discussions_rendered"]),
            (4, 2))
        parsed = json.loads(fetch_report.render_report_json(
            data,
            search_contains=["pha", "gamma"],
            max_discussions=1,
        ))
        self.assertEqual(self._contents(parsed), ["memo"])
        self.assertEqual(
            (parsed["discussions_total"], parsed["discussions_rendered"]),
            (4, 1))

    def test_casefold_default_and_case_sensitive(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["alpha"]))
        self.assertEqual(self._contents(parsed), ["memo", "betaX"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), [])
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["Alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["memo", "betaX"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["alpha"]))
        self.assertEqual(self._contents(parsed),
                         ["note", "ContentGamma", "456", "keep", ""])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["alpha"],
            case_sensitive_search=True))
        self.assertIn("memo", self._contents(parsed))
        self.assertIn("betaX", self._contents(parsed))
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["Alpha"],
            case_sensitive_search=True))
        self.assertNotIn("memo", self._contents(parsed))
        self.assertNotIn("betaX", self._contents(parsed))

    def test_cli_equals_form_echo_check_and_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--search-contains=KEEPER", "--search-contains", "gamma",
                 "--exclude-search-contains=gamma",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["search_contains"],
                             ["KEEPER", "gamma"])
            self.assertEqual(parsed["exclude_search_contains"], ["gamma"])
            self.assertEqual(self._contents(parsed), ["betaX"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--exclude-search-contains", "beta",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_search_contains"], ["beta"])
            self.assertEqual(self._contents(parsed),
                             ["memo", "ContentGamma", "456", "keep", ""])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--search-contains", "gamma",
                 "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_contains"], ["gamma"])
            self.assertEqual(summary["discussions_total"], 1)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--exclude-search-contains",
                 "beta", "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_search_contains"], ["beta"])
            self.assertEqual(summary["discussions_total"], 5)
            for bad in (["--search-contains"], ["--search-contains="],
                        ["--search-contains", "--stdout"],
                        ["--exclude-search-contains"],
                        ["--exclude-search-contains="],
                        ["--exclude-search-contains", "--stdout"]):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td)
                self.assertEqual(rc, 1, bad)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.splitlines()[0].startswith("error: "))
                self.assertIn("usage:", stderr)

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html,
                       fetch_report.render_report_json):
            for name in ("search_contains",
                         "exclude_search_contains"):
                for bad in ("alpha", [], [""], [123]):
                    with self.assertRaises(ValueError):
                        render(data, **{name: bad})
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", search_contains="alpha")
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", exclude_search_contains="alpha")

    def test_formats_check_and_json_echo_only_when_set(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html):
            self.assertNotIn("search_contains", render(data))
            self.assertNotIn("exclude_search_contains", render(data))
            out = render(data, search_contains=["gamma"])
            self.assertIn("ContentGamma", out)
            self.assertNotIn("OneAlpha", out)
            out = render(data, exclude_search_contains=["alpha"])
            self.assertNotIn("OneAlpha", out)
            self.assertIn("ContentGamma", out)
            self.assertNotIn("search_contains", out)
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("search_contains", parsed)
        self.assertNotIn("exclude_search_contains", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, search_contains=["gamma"]))
        self.assertEqual(parsed["search_contains"], ["gamma"])
        self.assertNotIn("exclude_search_contains", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search_contains=["beta"]))
        self.assertEqual(parsed["exclude_search_contains"], ["beta"])
        self.assertNotIn("search_contains", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data))
        self.assertNotIn("search_contains", summary)
        self.assertNotIn("exclude_search_contains", summary)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(
                data, search_contains=["gamma"]),
            search_contains=["gamma"])
        self.assertEqual(summary["search_contains"], ["gamma"])
        self.assertNotIn("exclude_search_contains", summary)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--search-contains", "gamma",
                 "--format=json", "--check"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_contains"], ["gamma"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertEqual(summary["discussions_rendered"], 1)

    def test_unset_byte_identical(self):
        data = self._data()
        for render in (fetch_report.render_report,
                       fetch_report.render_report_text,
                       fetch_report.render_report_html,
                       fetch_report.render_report_json):
            self.assertEqual(
                render(data),
                render(data, search_contains=None,
                       exclude_search_contains=None))

    def test_usage_and_readme_document_flags(self):
        self.assertIn("--search-contains TEXT", fetch_report.USAGE)
        self.assertIn("--search-contains=TEXT", fetch_report.USAGE)
        self.assertIn("--exclude-search-contains TEXT",
                      fetch_report.USAGE)
        self.assertIn("--exclude-search-contains=TEXT",
                      fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--search-contains TEXT", readme)
        self.assertIn("--search-contains=TEXT", readme)
        self.assertIn("--exclude-search-contains TEXT", readme)
        self.assertIn("--exclude-search-contains=TEXT", readme)
        self.assertIn("search_contains", readme)
        self.assertIn("exclude_search_contains", readme)


class CaseSensitiveSearchTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {"ok": True, "research": {"project_name": "P"}, "discussions": [
            {"persona": "XuLan", "phase": "blind", "content": "Alpha memo"},
            {"persona": "chengli", "phase": "collision", "content": "alpha lower"},
            {"persona": 123, "phase": None, "content": 456},
            {"persona": "chengli", "phase": "blind", "content": "Beta gamma"},
        ]}

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_search_case_sensitive_hit_and_miss(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["Alpha"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        self.assertIs(parsed["case_sensitive_search"], True)
        self.assertEqual(parsed["search_filter"], ["Alpha"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["alpha"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["alpha lower"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["ALPHA"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), [])
        self.assertEqual(parsed["discussions_total"], 0)
        # Each term may match a different field; terms stay AND-ed.
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["XuLan", "memo"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["XuLan", "blind"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        # Unset still uses casefold-insensitive matching.
        parsed = json.loads(fetch_report.render_report_json(data, search=["ALPHA"]))
        self.assertEqual(self._contents(parsed), ["Alpha memo", "alpha lower"])
        self.assertEqual(parsed["discussions_total"], 2)

    def test_exclude_search_case_sensitive_hit_and_miss(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["Alpha"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed),
                         ["alpha lower", "456", "Beta gamma"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["alpha"], case_sensitive_search=True))
        self.assertEqual(self._contents(parsed),
                         ["Alpha memo", "456", "Beta gamma"])
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["ALPHA"], case_sensitive_search=True))
        self.assertEqual(parsed["discussions_total"], 4)
        # Multiple terms are OR-ed; any case-sensitive hit excludes.
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["Alpha", "gamma"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["alpha lower", "456"])
        # Unset still uses casefold-insensitive matching.
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["ALPHA"]))
        self.assertEqual(self._contents(parsed), ["456", "Beta gamma"])

    def test_non_string_fields_never_hit_case_sensitive(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["123", "456"], case_sensitive_search=True))
        self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_search=["123", "456"],
            case_sensitive_search=True))
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(self._contents(parsed),
                         ["Alpha memo", "alpha lower", "456", "Beta gamma"])

    def test_combined_filters_and_pipeline_order(self):
        data = self._data()
        # Search hits "alpha lower"; exclude does not drop uppercase "Alpha".
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["alpha"], exclude_search=["Alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["alpha lower"])
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["Alpha"], exclude_search=["alpha"],
            case_sensitive_search=True))
        self.assertEqual(self._contents(parsed), ["Alpha memo"])
        # Applied before offset, sort, reverse, and cap.
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["a"], case_sensitive_search=True,
            sort_discussions="content", reverse_discussions=True,
            discussion_offset=1, max_discussions=1))
        self.assertEqual(self._contents(parsed), ["Beta gamma"])
        self.assertEqual(
            (parsed["discussions_total"], parsed["discussions_rendered"]),
            (3, 1))
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["Alpha"], case_sensitive_search=True,
            discussion_offset=1))
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 0)

    def test_unset_byte_identical_all_formats_and_echo(self):
        data = self._data()
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html, fetch_report.render_report_json):
            self.assertEqual(render(data), render(data, case_sensitive_search=False))
            parsed = json.loads(render(data)) if render is fetch_report.render_report_json else None
            if parsed is not None:
                self.assertNotIn("case_sensitive_search", parsed)
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("case_sensitive_search", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data))
        self.assertNotIn("case_sensitive_search", summary)

    def test_json_and_check_echo_only_when_set(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, case_sensitive_search=True))
        self.assertIs(parsed["case_sensitive_search"], True)
        summary = fetch_report.summarize_report(
            data,
            fetch_report.render_report(data, case_sensitive_search=True),
            case_sensitive_search=True)
        self.assertIs(summary["case_sensitive_search"], True)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--case-sensitive-search", "--search", "Alpha",
                 "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertIs(parsed["case_sensitive_search"], True)
            self.assertEqual(self._contents(parsed), ["Alpha memo"])
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check",
                 "--case-sensitive-search"], td)
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertIs(summary["case_sensitive_search"], True)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td)
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("case_sensitive_search", json.loads(stdout))
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td)
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("case_sensitive_search", json.loads(stdout))

    def test_cli_value_and_repeat_errors(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(self._data()), encoding="utf-8")
            for bad in (
                ["--case-sensitive-search=true"],
                ["--case-sensitive-search="],
                ["--case-sensitive-search", "--case-sensitive-search"],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td)
                self.assertEqual(rc, 1, bad)
                self.assertEqual(stdout, "")
                self.assertTrue(stderr.splitlines()[0].startswith("error: "))
                self.assertIn("usage:", stderr)
                self.assertIn("--case-sensitive-search", stderr)

    def test_function_layer_rejects_invalid_flag(self):
        data = self._data()
        for render in (fetch_report.render_report, fetch_report.render_report_text,
                       fetch_report.render_report_html, fetch_report.render_report_json):
            with self.assertRaises(ValueError):
                render(data, case_sensitive_search="true")
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", case_sensitive_search="true")

    def test_usage_and_readme_document_case_sensitive_search(self):
        self.assertIn("--case-sensitive-search", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--case-sensitive-search", readme)
        self.assertIn("case_sensitive_search", readme)


class DedupeDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "dup"},
                {"persona": "chengli", "phase": "blind", "content": "dup"},
                {"persona": "xulan", "phase": "blind", "content": "dup"},
                {"persona": "xulan", "phase": "collision", "content": "c2"},
                {"persona": "xulan", "phase": "blind", "content": "DUP"},
            ],
        }

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_exact_duplicates_removed_keeping_first(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, dedupe_discussions=True)
        )
        self.assertEqual(
            [(d["persona"], d["phase"], d["content"])
             for d in parsed["discussions"]],
            [
                ("许岚（探索者 EXPLORER）", "独立 memo", "dup"),
                ("程砺（哨兵 SENTINEL）", "独立 memo", "dup"),
                ("许岚（探索者 EXPLORER）", "交换后更新", "c2"),
                ("许岚（探索者 EXPLORER）", "独立 memo", "DUP"),
            ],
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["discussions_rendered"], 4)
        self.assertTrue(parsed["dedupe_discussions"])

    def test_same_content_different_persona_and_case_differences_kept(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "same"},
                {"persona": "chengli", "phase": "blind", "content": "same"},
                {"persona": "Xulan", "phase": "blind", "content": "same"},
                {"persona": "xulan", "phase": "Blind", "content": "same"},
                {"persona": "xulan", "phase": "blind", "content": "Same"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(data, dedupe_discussions=True)
        )
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 5)

    def test_missing_or_non_string_fields_never_deduped(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"phase": "blind", "content": "no-persona"},
                {"phase": "blind", "content": "no-persona"},
                {"persona": None, "phase": "blind", "content": "null-persona"},
                {"persona": None, "phase": "blind", "content": "null-persona"},
                {"persona": 123, "phase": "blind", "content": "int-persona"},
                {"persona": 123, "phase": "blind", "content": "int-persona"},
                {"persona": "xulan", "phase": 456, "content": "int-phase"},
                {"persona": "xulan", "phase": 456, "content": "int-phase"},
                {"persona": "xulan", "phase": "blind", "content": None},
                {"persona": "xulan", "phase": "blind", "content": None},
                {"persona": "xulan", "phase": "blind", "content": 789},
                {"persona": "xulan", "phase": "blind", "content": 789},
                {"persona": "xulan", "phase": "blind"},
                {"persona": "xulan", "phase": "blind"},
                {"persona": "xulan", "phase": "blind", "content": "ok"},
                {"persona": "xulan", "phase": "blind", "content": "ok"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(data, dedupe_discussions=True)
        )
        self.assertEqual(parsed["discussions_total"], 15)
        self.assertEqual(parsed["discussions_rendered"], 15)

    def test_dedupe_before_sort_and_truncation_all_formats_and_counts(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "z", "phase": "blind", "content": "dup"},
                {"persona": "z", "phase": "blind", "content": "dup"},
                {"persona": "z", "phase": "blind", "content": "dup"},
                {"persona": "a", "phase": "blind", "content": "uniq"},
                {"persona": "b", "phase": "blind", "content": "tail"},
            ],
        }
        # Deduped set is 3 entries; cap 2 leaves one deduped-but-truncated.
        parsed = json.loads(fetch_report.render_report_json(
            data,
            sort_discussions="persona",
            max_discussions=2,
            dedupe_discussions=True,
        ))
        self.assertEqual(self._contents(parsed), ["uniq", "tail"])
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 2)

        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(
                data,
                sort_discussions="persona",
                max_discussions=2,
                dedupe_discussions=True,
            )
            self.assertIn("uniq", out)
            self.assertIn("tail", out)
            self.assertNotIn("dup", out)
            self.assertIn("另有 1 条记录未渲染", out)

        summary = fetch_report.summarize_report(
            data,
            fetch_report.render_report(
                data, dedupe_discussions=True, max_discussions=2
            ),
            dedupe_discussions=True,
            max_discussions=2,
        )
        self.assertEqual(summary["discussions_total"], 3)
        self.assertEqual(summary["discussions_rendered"], 2)
        self.assertTrue(summary["dedupe_discussions"])

    def test_duplicate_beyond_cap_does_not_consume_slot(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "x", "phase": "blind", "content": "first"},
                {"persona": "y", "phase": "blind", "content": "second"},
                {"persona": "x", "phase": "blind", "content": "first"},
            ],
        }
        parsed = json.loads(fetch_report.render_report_json(
            data, max_discussions=2, dedupe_discussions=True
        ))
        self.assertEqual(self._contents(parsed), ["first", "second"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 2)
        md = fetch_report.render_report(
            data, max_discussions=2, dedupe_discussions=True
        )
        self.assertNotIn("未渲染", md)

    def test_dedupe_combines_with_search_filter(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "Alpha memo"},
                {"persona": "xulan", "phase": "blind", "content": "Alpha memo"},
                {"persona": "chengli", "phase": "blind", "content": "alpha memo"},
                {"persona": "xulan", "phase": "blind", "content": "beta"},
            ],
        }
        parsed = json.loads(fetch_report.render_report_json(
            data, search=["alpha"], dedupe_discussions=True
        ))
        self.assertEqual(self._contents(parsed), ["Alpha memo", "alpha memo"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["search_filter"], ["alpha"])
        self.assertTrue(parsed["dedupe_discussions"])

    def test_cli_json_and_check_echo_only_when_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json",
                 "--dedupe-discussions", "--stdout"],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertTrue(parsed["dedupe_discussions"])
            self.assertEqual(parsed["discussions_total"], 4)
            self.assertEqual(parsed["discussions_rendered"], 4)

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("dedupe_discussions", json.loads(stdout))

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check",
                 "--dedupe-discussions"], td
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertTrue(summary["dedupe_discussions"])
            self.assertEqual(summary["discussions_total"], 4)

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("dedupe_discussions", json.loads(stdout))

    def test_cli_rejects_duplicate_and_value_forms(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(self._data()), encoding="utf-8")
            for bad in (
                ["--dedupe-discussions", "--dedupe-discussions"],
                ["--dedupe-discussions=true"],
                ["--dedupe-discussions="],
            ):
                with self.subTest(bad=bad):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), "--stdout"] + bad, td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    self.assertTrue(
                        stderr.splitlines()[0].startswith("error: ")
                    )
                    self.assertIn("usage:", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_unset_and_false_are_byte_identical_to_default(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            default = render(data)
            self.assertEqual(default, render(data, dedupe_discussions=False))
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("dedupe_discussions", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("dedupe_discussions", summary)

    def test_function_layer_rejects_invalid_dedupe_flag(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for bad in ("true", 1, None):
                with self.assertRaises(ValueError):
                    render(data, dedupe_discussions=bad)
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", dedupe_discussions="true"
            )

    def test_usage_and_readme_document_dedupe(self):
        self.assertIn("--dedupe-discussions", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--dedupe-discussions", readme)
        self.assertIn("dedupe_discussions", readme)


class ReverseDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "b", "phase": "blind", "content": "one"},
                {"persona": "a", "phase": "blind", "content": "two"},
                {"persona": "c", "phase": "blind", "content": "three"},
            ],
        }

    def _contents(self, **kw):
        parsed = json.loads(
            fetch_report.render_report_json(self._data(), **kw)
        )
        return parsed, [d["content"] for d in parsed["discussions"]]

    def test_reverse_alone_and_echo(self):
        parsed, contents = self._contents(reverse_discussions=True)
        self.assertEqual(contents, ["three", "two", "one"])
        self.assertTrue(parsed["reverse_discussions"])

    def test_reverse_after_sort_before_cap(self):
        # Sorted by persona: two(a), one(b), three(c); reversed then cap 2.
        _, contents = self._contents(
            sort_discussions="persona",
            reverse_discussions=True,
            max_discussions=2,
        )
        self.assertEqual(contents, ["three", "one"])

    def test_reverse_with_filter_and_check_counts(self):
        data = self._data()
        summary = fetch_report.summarize_report(
            data,
            fetch_report.render_report(data, reverse_discussions=True),
            reverse_discussions=True,
            max_discussions=2,
        )
        self.assertEqual(summary["discussions_total"], 3)
        self.assertEqual(summary["discussions_rendered"], 2)
        self.assertTrue(summary["reverse_discussions"])

    def test_absent_byte_identical_and_no_echo(self):
        data = self._data()
        self.assertEqual(
            fetch_report.render_report(data),
            fetch_report.render_report(data, reverse_discussions=False),
        )
        parsed, _ = self._contents()
        self.assertNotIn("reverse_discussions", parsed)

    def test_cli_duplicate_and_value_rejected(self):
        for argv in (
            ["--reverse-discussions", "--reverse-discussions"],
            ["--reverse-discussions=true"],
            ["--reverse-discussions="],
        ):
            with tempfile.TemporaryDirectory() as td:
                rc, stdout, stderr, _fetch = self._run(
                    ["--input-json", "-", "--stdout"] + argv,
                    td,
                    stdin=json.dumps(self._data()),
                )
            self.assertNotEqual(rc, 0, argv)
            self.assertIn("--reverse-discussions", stderr)

    def test_function_layer_rejects_invalid_reverse_flag(self):
        with self.assertRaises(ValueError):
            fetch_report.render_report(
                self._data(), reverse_discussions="true"
            )

    def test_usage_and_readme_document_reverse(self):
        self.assertIn("--reverse-discussions", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--reverse-discussions", readme)
        self.assertIn("reverse_discussions", readme)


class DiscussionOffsetTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "m0"},
                {"persona": "xulan", "phase": "blind", "content": "m1"},
                {"persona": "xulan", "phase": "blind", "content": "m2"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_offset_alone_skips_first_n_all_formats(self):
        data = self._data()
        md = fetch_report.render_report(data, discussion_offset=1)
        self.assertEqual(md.count("### "), 2)
        self.assertNotIn("m0", md)
        self.assertIn("m1", md)
        self.assertIn("m2", md)
        self.assertIn("（另有 1 条记录未渲染）", md)

        txt = fetch_report.render_report_text(data, discussion_offset=1)
        self.assertNotIn("m0", txt)
        self.assertIn("m1", txt)
        self.assertIn("m2", txt)
        self.assertIn("（另有 1 条记录未渲染）", txt)

        html = fetch_report.render_report_html(data, discussion_offset=1)
        self.assertNotIn("m0", html)
        self.assertIn("m1", html)
        self.assertIn("m2", html)
        self.assertIn("（另有 1 条记录未渲染）", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, discussion_offset=1)
        )
        self.assertEqual(
            [d["content"] for d in parsed["discussions"]], ["m1", "m2"]
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(parsed["discussion_offset"], 1)

    def test_offset_and_max_select_window_with_remaining(self):
        data = self._data()
        md = fetch_report.render_report(
            data, discussion_offset=1, max_discussions=1
        )
        self.assertNotIn("m0", md)
        self.assertIn("m1", md)
        self.assertNotIn("m2", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

        txt = fetch_report.render_report_text(
            data, discussion_offset=1, max_discussions=1
        )
        self.assertNotIn("m0", txt)
        self.assertIn("m1", txt)
        self.assertIn("（另有 2 条记录未渲染）", txt)

        html = fetch_report.render_report_html(
            data, discussion_offset=1, max_discussions=1
        )
        self.assertNotIn("m0", html)
        self.assertIn("m1", html)
        self.assertIn("（另有 2 条记录未渲染）", html)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, discussion_offset=1, max_discussions=1
            )
        )
        self.assertEqual(
            [d["content"] for d in parsed["discussions"]], ["m1"]
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)

    def test_offset_applies_after_reverse(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                reverse_discussions=True,
                discussion_offset=1,
            )
        )
        self.assertEqual(
            [d["content"] for d in parsed["discussions"]], ["m1", "m0"]
        )
        summary = fetch_report.summarize_report(
            data,
            fetch_report.render_report(
                data,
                reverse_discussions=True,
                discussion_offset=1,
            ),
            reverse_discussions=True,
            discussion_offset=1,
        )
        self.assertEqual(summary["discussions_total"], 3)
        self.assertEqual(summary["discussions_rendered"], 2)
        self.assertEqual(summary["discussion_offset"], 1)

    def test_offset_beyond_count_renders_none_and_keeps_counts(self):
        data = self._data()
        md = fetch_report.render_report(data, discussion_offset=5)
        self.assertIn("## 三角色辩论记录", md)
        self.assertNotIn("m0", md)
        self.assertNotIn("### ", md)
        self.assertIn("（另有 3 条记录未渲染）", md)

        txt = fetch_report.render_report_text(data, discussion_offset=5)
        self.assertIn("三角色辩论记录", txt)
        self.assertNotIn("m0", txt)
        self.assertIn("（另有 3 条记录未渲染）", txt)

        html = fetch_report.render_report_html(data, discussion_offset=5)
        self.assertIn("三角色辩论记录", html)
        self.assertNotIn("m0", html)
        self.assertNotIn('<section class="discussion">', html)
        self.assertIn("（另有 3 条记录未渲染）", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, discussion_offset=5)
        )
        self.assertEqual(parsed["discussions"], [])
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 0)
        self.assertEqual(parsed["discussion_offset"], 5)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--discussion-offset",
                    "5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussions_total"], 3)
            self.assertEqual(summary["discussions_rendered"], 0)
            self.assertEqual(summary["discussion_offset"], 5)

    def test_offset_zero_and_absent_byte_identical(self):
        data = self._data()
        self.assertEqual(
            fetch_report.render_report(data),
            fetch_report.render_report(data, discussion_offset=0),
        )
        self.assertEqual(
            fetch_report.render_report_text(data),
            fetch_report.render_report_text(data, discussion_offset=0),
        )
        self.assertEqual(
            fetch_report.render_report_html(data),
            fetch_report.render_report_html(data, discussion_offset=0),
        )
        self.assertEqual(
            fetch_report.render_report(data),
            fetch_report.render_report(data, discussion_offset=None),
        )
        self.assertEqual(
            fetch_report.render_report_json(data),
            fetch_report.render_report_json(data, discussion_offset=None),
        )
        parsed_absent = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("discussion_offset", parsed_absent)
        parsed_zero = json.loads(
            fetch_report.render_report_json(data, discussion_offset=0)
        )
        self.assertEqual(parsed_zero["discussion_offset"], 0)
        self.assertEqual(
            parsed_zero["discussions"], parsed_absent["discussions"]
        )
        self.assertEqual(
            parsed_zero["discussions_rendered"],
            parsed_absent["discussions_rendered"],
        )

    def test_cli_spaced_and_equals_all_formats(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            expected = {
                "md": fetch_report.render_report(data, discussion_offset=1),
                "txt": fetch_report.render_report_text(
                    data, discussion_offset=1
                ),
                "html": fetch_report.render_report_html(
                    data, discussion_offset=1
                ),
                "json": fetch_report.render_report_json(
                    data, discussion_offset=1
                ),
            }
            for fmt, exp in expected.items():
                for flag in (
                    ["--discussion-offset", "1"],
                    ["--discussion-offset=1"],
                ):
                    with self.subTest(fmt=fmt, flag=flag):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *flag,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, exp.rstrip("\n") + "\n"
                        )

    def test_json_and_check_echo_only_when_explicitly_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("discussion_offset", summary)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--discussion-offset=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussion_offset"], 0)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--discussion-offset=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["discussion_offset"], 0)

    def test_invalid_cli_values_fail_with_error_usage_and_no_output(self):
        data = self._data()
        cases = [
            ["--discussion-offset", "-1"],
            ["--discussion-offset=-1"],
            ["--discussion-offset", "10001"],
            ["--discussion-offset=10001"],
            ["--discussion-offset", "abc"],
            ["--discussion-offset=abc"],
            ["--discussion-offset="],
            ["--discussion-offset", ""],
            ["--discussion-offset", "1.5"],
            ["--discussion-offset", "+1"],
            ["--discussion-offset", " 2"],
            ["--discussion-offset", "1", "--discussion-offset=2"],
            ["--discussion-offset=1", "--discussion-offset", "2"],
            ["--discussion-offset"],
            ["--discussion-offset", "--toc"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    if "-1" in " ".join(extra) or "10001" in " ".join(extra):
                        self.assertNotIn("unknown option", stderr)
                        self.assertIn("between 0 and 10000", stderr)
                    self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_offsets(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for bad in (-1, 10001, "2", 2.0, True):
                with self.subTest(fn=fn.__name__, bad=bad):
                    with self.assertRaises(ValueError):
                        fn(data, discussion_offset=bad)
        report = fetch_report.render_report(data)
        for bad in (-1, 10001, "2", 2.0, True):
            with self.subTest(fn="summarize_report", bad=bad):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(
                        data, report, discussion_offset=bad
                    )

    def test_usage_and_readme_document_offset(self):
        self.assertIn("--discussion-offset N", fetch_report.USAGE)
        self.assertIn("--discussion-offset=N", fetch_report.USAGE)
        self.assertIn("0-10000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--discussion-offset", readme)
        self.assertIn("discussion_offset", readme)


class ContentSortDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "phase": "a", "content": "banana"},
                {"persona": "p2", "phase": "b", "content": "Apple"},
                {"persona": "p3", "phase": "c", "content": "apple"},
                {"persona": "p4", "phase": "d", "content": "apple"},
                {"persona": "p5", "phase": "e", "content": "Banana"},
                {"persona": "p6", "phase": "f"},
                {"persona": "p7", "phase": "g", "content": 123},
                {"persona": "p8", "phase": "h", "content": None},
                {"persona": "p9", "phase": "i", "content": ""},
                {"persona": "p10", "phase": "j", "content": "apple"},
            ],
        }

    def _personas(self, parsed):
        return [d["persona"] for d in parsed["discussions"]]

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_ascending_raw_case_sensitive_stability_non_string_last(self):
        expected = [
            "p9",
            "p2",
            "p5",
            "p3",
            "p4",
            "p10",
            "p1",
            "p6",
            "p7",
            "p8",
        ]
        parsed = json.loads(
            fetch_report.render_report_json(
                self._data(), sort_discussions="content"
            )
        )
        self.assertEqual(self._personas(parsed), expected)
        self.assertEqual(parsed["sort_discussions"], "content")
        direct = fetch_report._sort_discussions(
            [
                {"content": "b", "id": 1},
                {"content": "a", "id": 2},
                {"content": "A", "id": 3},
                {"content": None, "id": 4},
                {"content": "a", "id": 5},
                {"content": 7, "id": 6},
                {"id": 7},
                {"content": "B", "id": 8},
            ],
            "content",
        )
        self.assertEqual([d["id"] for d in direct], [3, 8, 2, 5, 1, 4, 6, 7])

    def test_all_formats_filter_dedupe_before_and_reverse_offset_window(self):
        data = self._data()
        expected = [
            "p9",
            "p2",
            "p5",
            "p3",
            "p4",
            "p10",
            "p1",
            "p6",
            "p7",
            "p8",
        ]
        format_data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "content": "zebra"},
                {"persona": "p2", "content": "Apple"},
                {"persona": "p3", "content": "apple"},
            ],
        }
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(format_data, sort_discussions="content")
            positions = [
                out.index(token) for token in ("Apple", "apple", "zebra")
            ]
            self.assertEqual(positions, sorted(positions))
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_persona=["p9"],
                sort_discussions="content",
            )
        )
        self.assertEqual(self._personas(parsed), expected[1:])
        dedupe_data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "phase": "a", "content": "b"},
                {"persona": "p1", "phase": "a", "content": "b"},
                {"persona": "p2", "phase": "b", "content": "a"},
            ],
        }
        deduped = json.loads(
            fetch_report.render_report_json(
                dedupe_data,
                dedupe_discussions=True,
                sort_discussions="content",
            )
        )
        self.assertEqual(self._contents(deduped), ["a", "b"])
        self.assertEqual(deduped["discussions_total"], 2)
        reversed_parsed = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content",
                reverse_discussions=True,
            )
        )
        self.assertEqual(
            self._personas(reversed_parsed), list(reversed(expected))
        )
        window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content",
                discussion_offset=2,
                max_discussions=3,
            )
        )
        self.assertEqual(self._personas(window), expected[2:5])
        self.assertEqual(window["discussions_total"], 10)
        self.assertEqual(window["discussions_rendered"], 3)
        rev_window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=2,
            )
        )
        self.assertEqual(
            self._personas(rev_window), list(reversed(expected))[1:3]
        )

    def test_cli_forms_check_echo_and_invalid_rejected(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--sort-discussions",
                    "content",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["sort_discussions"], "content")
            self.assertEqual(self._personas(parsed)[0], "p9")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--sort-discussions=content",
                    "--check",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["sort_discussions"], "content")
            self.assertEqual(summary["discussions_total"], 10)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("sort_discussions", json.loads(stdout))
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertNotIn("sort_discussions", json.loads(stdout))

            for bad in (
                ["--sort-discussions", "bogus"],
                ["--sort-discussions=Content"],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td
                )
                self.assertEqual(rc, 1, bad)
                lines = stderr.splitlines()
                self.assertTrue(lines[0].startswith("error: "))
                self.assertIn(
                    "must be original, persona, phase, content, "
                    "content-length, persona-length, or phase-length",
                    lines[0],
                )
                self.assertIn("usage:", stderr)
            for bad in (
                ["--sort-discussions"],
                ["--sort-discussions="],
                [
                    "--sort-discussions",
                    "content",
                    "--sort-discussions=content",
                ],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td
                )
                self.assertEqual(rc, 1, bad)
                self.assertIn("usage:", stderr)

    def test_function_layer_rejects_invalid_and_unset_unchanged(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for bad in ("bogus", "Content", 123):
                with self.subTest(render=render.__name__, bad=bad):
                    with self.assertRaises(ValueError):
                        render(data, sort_discussions=bad)
        with self.assertRaises(ValueError):
            fetch_report.validate_sort_discussions("bogus")
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, "x", sort_discussions="bogus"
            )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("sort_discussions", parsed)
        self.assertEqual(self._personas(parsed), [f"p{i}" for i in range(1, 11)])
        self.assertEqual(
            fetch_report.render_report_json(data),
            fetch_report.render_report_json(data, sort_discussions=None),
        )
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                render(data), render(data, sort_discussions="original")
            )

    def test_usage_and_readme_document_content_sort(self):
        self.assertIn("--sort-discussions VALUE", fetch_report.USAGE)
        self.assertIn("--sort-discussions=VALUE", fetch_report.USAGE)
        self.assertIn(
            "original, persona, phase, content,", fetch_report.USAGE
        )
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--sort-discussions VALUE", readme)
        self.assertIn("--sort-discussions=VALUE", readme)
        self.assertIn(
            "`content` 按原始 `content` 字符串升序(大小写敏感)", readme
        )
        self.assertIn("sort_discussions", readme)


class ContentLengthSortDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "phase": "a", "content": "ccc"},
                {"persona": "p2", "phase": "b", "content": "a"},
                {"persona": "p3", "phase": "c", "content": "bbb"},
                {"persona": "p4", "phase": "d", "content": "dd"},
                {"persona": "p5", "phase": "e", "content": "z"},
                {"persona": "p6", "phase": "f"},
                {"persona": "p7", "phase": "g", "content": 123},
                {"persona": "p8", "phase": "h", "content": ""},
                {"persona": "p9", "phase": "i", "content": "abcd"},
                {"persona": "p10", "phase": "j", "content": "a  b"},
            ],
        }

    def _personas(self, parsed):
        return [d["persona"] for d in parsed["discussions"]]

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_ascending_length_tie_stability_and_sinks_last(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                self._data(), sort_discussions="content-length"
            )
        )
        self.assertEqual(
            self._personas(parsed),
            [
                "p8",
                "p2",
                "p5",
                "p4",
                "p1",
                "p3",
                "p9",
                "p10",
                "p6",
                "p7",
            ],
        )
        self.assertEqual(parsed["sort_discussions"], "content-length")
        direct = fetch_report._sort_discussions(
            [
                {"content": "a  b", "id": 1},
                {"content": "abcd", "id": 2},
                {"content": None, "id": 3},
                {"content": 5, "id": 4},
                {"content": "x", "id": 5},
            ],
            "content-length",
        )
        self.assertEqual([d["id"] for d in direct], [5, 1, 2, 3, 4])

    def test_raw_length_before_body_truncation(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "long", "content": "L" * 30},
                {"persona": "short", "content": "S" * 5},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content-length",
                max_body_chars=2,
            )
        )
        self.assertEqual(self._personas(parsed), ["short", "long"])
        self.assertEqual(parsed["sort_discussions"], "content-length")

    def test_applies_all_formats_after_filter_before_reverse_offset_window(self):
        data = self._data()
        expected = [
            "p8",
            "p2",
            "p5",
            "p4",
            "p1",
            "p3",
            "p9",
            "p10",
            "p6",
            "p7",
        ]
        format_data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "content": "abcde"},
                {"persona": "p2", "content": "xy"},
                {"persona": "p3", "content": "mnop"},
            ],
        }
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(format_data, sort_discussions="content-length")
            positions = [
                out.index(token) for token in ("xy", "mnop", "abcde")
            ]
            self.assertEqual(positions, sorted(positions))
        # Filtering happens before sorting; reverse happens after sorting.
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_persona=["p8"],
                sort_discussions="content-length",
            )
        )
        self.assertEqual(self._personas(parsed), expected[1:])
        reversed_parsed = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content-length",
                reverse_discussions=True,
            )
        )
        self.assertEqual(self._personas(reversed_parsed), list(reversed(expected)))
        # Offset and max window apply after sort/reverse.
        window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content-length",
                discussion_offset=2,
                max_discussions=3,
            )
        )
        self.assertEqual(self._personas(window), expected[2:5])
        self.assertEqual(window["discussions_total"], 10)
        self.assertEqual(window["discussions_rendered"], 3)
        rev_window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="content-length",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=2,
            )
        )
        self.assertEqual(
            self._personas(rev_window), list(reversed(expected))[1:3]
        )

    def test_cli_check_echo_and_invalid_value_error(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--sort-discussions=content-length",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["sort_discussions"], "content-length")
            self.assertEqual(self._personas(parsed)[0], "p8")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--sort-discussions",
                    "content-length",
                    "--check",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["sort_discussions"], "content-length")
            self.assertEqual(summary["discussions_total"], 10)

            for bad in (
                ["--sort-discussions", "bogus"],
                ["--sort-discussions=content_length"],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td
                )
                self.assertEqual(rc, 1, bad)
                lines = stderr.splitlines()
                self.assertTrue(lines[0].startswith("error: "))
                self.assertIn("content-length", lines[0])
                self.assertIn("usage:", stderr)
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.assertRaises(ValueError):
                render(data, sort_discussions="content_length")
        with self.assertRaises(ValueError):
            fetch_report.validate_sort_discussions("bogus")

    def test_absent_sort_output_unchanged(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("sort_discussions", parsed)
        self.assertEqual(
            fetch_report.render_report_json(data),
            fetch_report.render_report_json(data, sort_discussions=None),
        )
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                render(data), render(data, sort_discussions="original")
            )
        self.assertEqual(
            self._personas(parsed),
            ["p1", "p2", "p3", "p4", "p5", "p6", "p7", "p8", "p9", "p10"],
        )

    def test_usage_and_readme_document_content_length(self):
        self.assertIn("content-length", fetch_report.USAGE)
        self.assertIn("--sort-discussions VALUE", fetch_report.USAGE)
        self.assertIn("--sort-discussions=VALUE", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("content-length", readme)
        self.assertIn("--sort-discussions VALUE", readme)
        self.assertIn("--sort-discussions=VALUE", readme)
        self.assertIn("sort_discussions", readme)


class PersonaLengthSortDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "phase": "a", "content": "one"},
                {"persona": "pp", "phase": "b", "content": "two"},
                {"persona": 123, "phase": "c", "content": "nonstring"},
                {"persona": "x", "phase": "d", "content": "three"},
                {"persona": "long", "phase": "e", "content": "four"},
                {"phase": "f", "content": "missing"},
                {"persona": "", "phase": "g", "content": "empty"},
                {"persona": "zz", "phase": "h", "content": "five"},
            ],
        }

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_ascending_length_tie_stability_and_sinks_last(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                self._data(), sort_discussions="persona-length"
            )
        )
        self.assertEqual(
            self._contents(parsed),
            [
                "empty",
                "three",
                "one",
                "two",
                "five",
                "four",
                "nonstring",
                "missing",
            ],
        )
        self.assertEqual(parsed["sort_discussions"], "persona-length")
        direct = fetch_report._sort_discussions(
            [
                {"persona": "a  b", "id": 1},
                {"persona": "abcd", "id": 2},
                {"persona": None, "id": 3},
                {"persona": 5, "id": 4},
                {"persona": "x", "id": 5},
            ],
            "persona-length",
        )
        self.assertEqual([d["id"] for d in direct], [5, 1, 2, 3, 4])

    def test_applies_all_formats_after_filter_before_reverse_offset_window(self):
        data = self._data()
        expected = [
            "empty",
            "three",
            "one",
            "two",
            "five",
            "four",
            "nonstring",
            "missing",
        ]
        format_data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "longpersona", "content": "alpha"},
                {"persona": "x", "content": "beta"},
                {"persona": "med", "content": "gamma"},
            ],
        }
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(format_data, sort_discussions="persona-length")
            positions = [
                out.index(token) for token in ("beta", "gamma", "alpha")
            ]
            self.assertEqual(positions, sorted(positions))
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_persona=["x"],
                sort_discussions="persona-length",
            )
        )
        self.assertEqual(self._contents(parsed), [c for c in expected if c != "three"])
        reversed_parsed = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="persona-length",
                reverse_discussions=True,
            )
        )
        self.assertEqual(
            self._contents(reversed_parsed), list(reversed(expected))
        )
        window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="persona-length",
                discussion_offset=2,
                max_discussions=3,
            )
        )
        self.assertEqual(self._contents(window), expected[2:5])
        self.assertEqual(window["discussions_total"], 8)
        self.assertEqual(window["discussions_rendered"], 3)
        rev_window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="persona-length",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=2,
            )
        )
        self.assertEqual(
            self._contents(rev_window), list(reversed(expected))[1:3]
        )

    def test_cli_check_echo_and_invalid_value_error(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--sort-discussions=persona-length",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["sort_discussions"], "persona-length")
            self.assertEqual(self._contents(parsed)[0], "empty")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--sort-discussions",
                    "persona-length",
                    "--check",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["sort_discussions"], "persona-length")
            self.assertEqual(summary["discussions_total"], 8)

            for bad in (
                ["--sort-discussions", "bogus"],
                ["--sort-discussions=persona_length"],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td
                )
                self.assertEqual(rc, 1, bad)
                lines = stderr.splitlines()
                self.assertTrue(lines[0].startswith("error: "))
                self.assertIn("persona-length", lines[0])
                self.assertIn("usage:", stderr)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--stdout",
                    "--sort-discussions",
                    "persona-length",
                    "--sort-discussions=persona-length",
                ],
                td,
            )
            self.assertEqual(rc, 1)
            self.assertIn("more than once", stderr.splitlines()[0])
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.assertRaises(ValueError):
                render(data, sort_discussions="persona_length")
        with self.assertRaises(ValueError):
            fetch_report.validate_sort_discussions("bogus")

    def test_absent_sort_output_unchanged(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("sort_discussions", parsed)
        self.assertEqual(
            fetch_report.render_report_json(data),
            fetch_report.render_report_json(data, sort_discussions=None),
        )
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                render(data), render(data, sort_discussions="original")
            )
        self.assertEqual(
            self._contents(parsed),
            ["one", "two", "nonstring", "three", "four", "missing", "empty", "five"],
        )

    def test_usage_and_readme_document_persona_length(self):
        self.assertIn("persona-length", fetch_report.USAGE)
        self.assertIn("--sort-discussions VALUE", fetch_report.USAGE)
        self.assertIn("--sort-discussions=VALUE", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("persona-length", readme)
        self.assertIn("--sort-discussions VALUE", readme)
        self.assertIn("--sort-discussions=VALUE", readme)
        self.assertIn("sort_discussions", readme)


class PhaseLengthSortDiscussionTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p1", "phase": "a", "content": "one"},
                {"persona": "pp", "phase": "bb", "content": "two"},
                {"persona": "pn", "phase": 123, "content": "nonstring"},
                {"persona": "px", "phase": "x", "content": "three"},
                {"persona": "pl", "phase": "four", "content": "four"},
                {"persona": "pm", "content": "missing"},
                {"persona": "pe", "phase": "", "content": "empty"},
                {"persona": "pz", "phase": "zz", "content": "five"},
            ],
        }

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_ascending_length_tie_stability_and_sinks_last(self):
        parsed = json.loads(
            fetch_report.render_report_json(
                self._data(), sort_discussions="phase-length"
            )
        )
        self.assertEqual(
            self._contents(parsed),
            [
                "empty",
                "one",
                "three",
                "two",
                "five",
                "four",
                "nonstring",
                "missing",
            ],
        )
        self.assertEqual(parsed["sort_discussions"], "phase-length")
        direct = fetch_report._sort_discussions(
            [
                {"phase": "a  b", "id": 1},
                {"phase": "abcd", "id": 2},
                {"phase": None, "id": 3},
                {"phase": 5, "id": 4},
                {"phase": "x", "id": 5},
            ],
            "phase-length",
        )
        self.assertEqual([d["id"] for d in direct], [5, 1, 2, 3, 4])

    def test_applies_all_formats_after_filter_before_reverse_offset_window(self):
        data = self._data()
        expected = [
            "empty",
            "one",
            "three",
            "two",
            "five",
            "four",
            "nonstring",
            "missing",
        ]
        format_data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"phase": "longphase", "content": "alpha"},
                {"phase": "x", "content": "beta"},
                {"phase": "med", "content": "gamma"},
            ],
        }
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(format_data, sort_discussions="phase-length")
            positions = [
                out.index(token) for token in ("beta", "gamma", "alpha")
            ]
            self.assertEqual(positions, sorted(positions))
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_phase=["x"],
                sort_discussions="phase-length",
            )
        )
        self.assertEqual(
            self._contents(parsed), [c for c in expected if c != "three"]
        )
        reversed_parsed = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="phase-length",
                reverse_discussions=True,
            )
        )
        self.assertEqual(
            self._contents(reversed_parsed), list(reversed(expected))
        )
        window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="phase-length",
                discussion_offset=2,
                max_discussions=3,
            )
        )
        self.assertEqual(self._contents(window), expected[2:5])
        self.assertEqual(window["discussions_total"], 8)
        self.assertEqual(window["discussions_rendered"], 3)
        rev_window = json.loads(
            fetch_report.render_report_json(
                data,
                sort_discussions="phase-length",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=2,
            )
        )
        self.assertEqual(
            self._contents(rev_window), list(reversed(expected))[1:3]
        )

    def test_cli_check_echo_and_invalid_value_error(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(
                json.dumps(data, ensure_ascii=False), encoding="utf-8"
            )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--sort-discussions=phase-length",
                    "--stdout",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["sort_discussions"], "phase-length")
            self.assertEqual(self._contents(parsed)[0], "empty")

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--sort-discussions",
                    "phase-length",
                    "--check",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["sort_discussions"], "phase-length")
            self.assertEqual(summary["discussions_total"], 8)

            for bad in (
                ["--sort-discussions", "bogus"],
                ["--sort-discussions=phase_length"],
            ):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--stdout"] + bad, td
                )
                self.assertEqual(rc, 1, bad)
                lines = stderr.splitlines()
                self.assertTrue(lines[0].startswith("error: "))
                for value in (
                    "original",
                    "persona",
                    "phase",
                    "content-length",
                    "persona-length",
                    "phase-length",
                ):
                    self.assertIn(value, lines[0])
                self.assertIn("usage:", stderr)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--stdout",
                    "--sort-discussions",
                    "phase-length",
                    "--sort-discussions=phase-length",
                ],
                td,
            )
            self.assertEqual(rc, 1)
            self.assertIn("more than once", stderr.splitlines()[0])
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.assertRaises(ValueError):
                render(data, sort_discussions="phase_length")
        with self.assertRaises(ValueError):
            fetch_report.validate_sort_discussions("bogus")

    def test_absent_sort_output_unchanged(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("sort_discussions", parsed)
        self.assertEqual(
            fetch_report.render_report_json(data),
            fetch_report.render_report_json(data, sort_discussions=None),
        )
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                render(data), render(data, sort_discussions="original")
            )
        self.assertEqual(
            self._contents(parsed),
            ["one", "two", "nonstring", "three", "four", "missing", "empty", "five"],
        )

    def test_usage_and_readme_document_phase_length(self):
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for doc in (fetch_report.USAGE, readme):
            for value in (
                "original",
                "persona",
                "phase",
                "content-length",
                "persona-length",
                "phase-length",
            ):
                self.assertIn(value, doc)
            self.assertIn("--sort-discussions VALUE", doc)
            self.assertIn("--sort-discussions=VALUE", doc)
        self.assertIn("sort_discussions", readme)


class ContentLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p0", "phase": "a", "content": ""},
                {"persona": "p1", "phase": "a", "content": "x"},
                {"persona": "p2", "phase": "b", "content": "abc"},
                {"persona": "p3", "phase": "b", "content": "a  b"},
                {"persona": "p4", "phase": "c", "content": "hello"},
                {"persona": "p5", "phase": "c"},
                {"persona": "p6", "phase": "c", "content": 123},
                {"persona": "p7", "phase": "c", "content": None},
                {"persona": "p8", "phase": "d", "content": "abcdefghij"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _personas(self, parsed):
        return [d["persona"] for d in parsed["discussions"]]

    def test_min_only_and_max_only_inclusive_all_formats(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, min_content_length=3)
        )
        self.assertEqual(
            self._personas(parsed), ["p2", "p3", "p4", "p8"]
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["discussions_rendered"], 4)
        self.assertEqual(parsed["min_content_length"], 3)
        self.assertNotIn("max_content_length", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_content_length=3)
        )
        self.assertEqual(
            self._personas(parsed), ["p0", "p1", "p2"]
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 3)
        self.assertEqual(parsed["max_content_length"], 3)
        self.assertNotIn("min_content_length", parsed)

        data_with_threes = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p0", "phase": "a", "content": ""},
                {"persona": "p2", "phase": "b", "content": "abc"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data_with_threes,
                min_content_length=3,
                max_content_length=3,
            )
        )
        self.assertEqual(self._personas(parsed), ["p2"])
        self.assertEqual(parsed["discussions_total"], 1)

        md = fetch_report.render_report(data, min_content_length=3)
        self.assertNotIn("### p0", md)
        self.assertNotIn("### p1", md)
        self.assertIn("abc", md)
        self.assertIn("a  b", md)
        self.assertIn("hello", md)
        self.assertIn("abcdefghij", md)

        txt = fetch_report.render_report_text(data, max_content_length=3)
        self.assertIn("abc", txt)
        self.assertNotIn("hello", txt)
        self.assertNotIn("abcdefghij", txt)

        html = fetch_report.render_report_html(
            data, min_content_length=3, max_content_length=5
        )
        self.assertIn("abc", html)
        self.assertIn("a  b", html)
        self.assertIn("hello", html)
        self.assertNotIn("abcdefghij", html)
        self.assertNotIn("p0", html)

    def test_empty_content_and_missing_or_non_string_excluded(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, min_content_length=0)
        )
        self.assertEqual(
            self._personas(parsed),
            ["p0", "p1", "p2", "p3", "p4", "p8"],
        )
        self.assertEqual(parsed["discussions_total"], 6)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_content_length=100)
        )
        self.assertEqual(
            self._personas(parsed),
            ["p0", "p1", "p2", "p3", "p4", "p8"],
        )
        self.assertEqual(parsed["discussions_total"], 6)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_content_length=0, max_content_length=0
            )
        )
        self.assertEqual(self._personas(parsed), ["p0"])
        self.assertEqual(parsed["discussions_total"], 1)

    def test_raw_length_unaffected_by_whitespace_or_body_truncation(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "spaced", "content": "a  b"},
                {"persona": "tight", "content": "abc"},
                {"persona": "long", "content": "L" * 30},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                min_content_length=4,
                max_content_length=4,
                max_body_chars=1,
            )
        )
        self.assertEqual(self._personas(parsed), ["spaced"])
        self.assertEqual(parsed["discussions"][0]["content"], "a…（已截断）")

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                min_content_length=30,
                max_body_chars=2,
            )
        )
        self.assertEqual(self._personas(parsed), ["long"])
        self.assertEqual(
            parsed["discussions"][0]["content"], "LL…（已截断）"
        )

    def test_combined_with_other_filters_dedupe_sort_reverse_offset_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pc", "phase": "y", "content": "foo"},
                {"persona": "pd", "phase": "y", "content": "food"},
                {"persona": "pe", "phase": "y", "content": "foobar"},
                {"persona": "pf", "phase": "z", "content": "food"},
                {"persona": "pg", "phase": "z", "content": "xy"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                min_content_length=3,
                max_content_length=6,
                phase=["x", "y", "z"],
                search=["fo"],
                dedupe_discussions=True,
                sort_discussions="content-length",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=2,
            )
        )
        # After dedupe: pa(3), pc(3), pd(4), pe(6), pf(4).
        # Sorted stable by length: pa, pc, pd, pf, pe.
        # Reversed: pe, pf, pd, pc, pa.
        # Offset 1 -> pf, pd, pc, pa; max 2 -> pf, pd.
        self.assertEqual(self._personas(parsed), ["pf", "pd"])
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(parsed["min_content_length"], 3)
        self.assertEqual(parsed["max_content_length"], 6)

        md = fetch_report.render_report(
            data,
            min_content_length=3,
            max_content_length=6,
            search=["fo"],
            dedupe_discussions=True,
            sort_discussions="content-length",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pf", md)
        self.assertNotIn("### pe", md)
        self.assertIn("（另有 4 条记录未渲染）", md)

        txt = fetch_report.render_report_text(
            data,
            min_content_length=4,
            exclude_search=["bar"],
        )
        self.assertNotIn("foobar", txt)
        self.assertNotIn("xy", txt)
        self.assertIn("food", txt)
        self.assertEqual(txt.count("·"), 2)

        html = fetch_report.render_report_html(
            data, max_content_length=3, exclude_persona=["pa"]
        )
        self.assertIn("pc", html)
        self.assertIn("pg", html)
        self.assertNotIn("foobar", html)
        self.assertNotIn("pd", html)
        self.assertNotIn("pa · ", html)

    def test_json_and_check_echo_only_when_explicitly_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            plain = fetch_report.render_report_json(data)
            parsed = json.loads(plain)
            self.assertNotIn("min_content_length", parsed)
            self.assertNotIn("max_content_length", parsed)
            self.assertEqual(
                plain,
                fetch_report.render_report_json(
                    data,
                    min_content_length=None,
                    max_content_length=None,
                ),
            )
            for fn in (
                fetch_report.render_report,
                fetch_report.render_report_text,
                fetch_report.render_report_html,
            ):
                self.assertEqual(fn(data), fn(data, min_content_length=None))

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("min_content_length", summary)
            self.assertNotIn("max_content_length", summary)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--min-content-length=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["min_content_length"], 0)
            self.assertNotIn("max_content_length", summary)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--max-content-length",
                    "3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["max_content_length"], 3)
            self.assertNotIn("min_content_length", parsed)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "md",
                    "--min-content-length",
                    "3",
                    "--max-content-length=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussions_total"], 3)
            self.assertEqual(summary["discussions_rendered"], 3)
            self.assertEqual(summary["min_content_length"], 3)
            self.assertEqual(summary["max_content_length"], 5)

    def test_cli_spaced_and_equals_all_formats(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data, min_content_length=3, max_content_length=5
                )
                flags = (
                    [
                        "--min-content-length",
                        "3",
                        "--max-content-length",
                        "5",
                    ],
                    [
                        "--min-content-length=3",
                        "--max-content-length=5",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(stdout, expected.rstrip("\n") + "\n")

    def test_invalid_cli_values_fail_with_error_usage_and_no_output(self):
        data = self._data()
        cases = [
            ["--min-content-length", "-1"],
            ["--min-content-length=-1"],
            ["--min-content-length", "100001"],
            ["--max-content-length=100001"],
            ["--min-content-length", "abc"],
            ["--max-content-length=abc"],
            ["--min-content-length="],
            ["--min-content-length", ""],
            ["--max-content-length="],
            ["--max-content-length", ""],
            ["--min-content-length", "1.5"],
            ["--max-content-length", "+1"],
            ["--min-content-length", " 2"],
            ["--max-content-length", "2 "],
            ["--min-content-length", "1", "--min-content-length=2"],
            ["--max-content-length=1", "--max-content-length", "2"],
            ["--min-content-length"],
            ["--max-content-length"],
            ["--min-content-length", "--toc"],
            ["--max-content-length", "--toc"],
            ["--min-content-length", "5", "--max-content-length", "4"],
            ["--min-content-length=5", "--max-content-length=4"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    if "min-content-length" in " ".join(extra) or (
                        "max-content-length" in " ".join(extra)
                    ):
                        self.assertIn("content-length", lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--min-content-length", "5", "--max-content-length", "4"],
                ["--min-content-length=5", "--max-content-length=4"],
            ):
                with self.subTest(min_gt_max=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("error: ", stderr)
                    self.assertIn("usage:", stderr)
                    self.assertFalse((Path(td) / "report.json").exists())

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        report = fetch_report.render_report(data)
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in (
                {"min_content_length": -1},
                {"max_content_length": 100001},
                {"min_content_length": "2"},
                {"max_content_length": 2.0},
                {"min_content_length": True},
                {"max_content_length": False},
                {"min_content_length": 5, "max_content_length": 4},
            ):
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in (
            {"min_content_length": -1},
            {"max_content_length": 100001},
            {"min_content_length": "2"},
            {"max_content_length": 2.0},
            {"min_content_length": True},
            {"min_content_length": 5, "max_content_length": 4},
        ):
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_content_length_filters(self):
        self.assertIn("--min-content-length N", fetch_report.USAGE)
        self.assertIn("--min-content-length=N", fetch_report.USAGE)
        self.assertIn("--max-content-length N", fetch_report.USAGE)
        self.assertIn("--max-content-length=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--min-content-length", readme)
        self.assertIn("--max-content-length", readme)
        self.assertIn("min_content_length", readme)
        self.assertIn("max_content_length", readme)


class PersonaLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "", "phase": "a", "content": "c0"},
                {"persona": "p", "phase": "a", "content": "c1"},
                {"persona": "ab", "phase": "b", "content": "c2"},
                {"persona": "abc", "phase": "b", "content": "c3"},
                {"persona": "a  b", "phase": "b", "content": "c4"},
                {"persona": "hello", "phase": "c", "content": "c5"},
                {"phase": "c", "content": "c6"},
                {"persona": 123, "phase": "c", "content": "c7"},
                {"persona": None, "phase": "c", "content": "c8"},
                {"persona": "abcdefghij", "phase": "d", "content": "c9"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_min_only_and_max_only_inclusive_all_formats(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, min_persona_length=3)
        )
        self.assertEqual(
            self._contents(parsed), ["c3", "c4", "c5", "c9"]
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["discussions_rendered"], 4)
        self.assertEqual(parsed["min_persona_length"], 3)
        self.assertNotIn("max_persona_length", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_persona_length=3)
        )
        self.assertEqual(
            self._contents(parsed), ["c0", "c1", "c2", "c3"]
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["discussions_rendered"], 4)
        self.assertEqual(parsed["max_persona_length"], 3)
        self.assertNotIn("min_persona_length", parsed)

        data_with_threes = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "", "phase": "a", "content": "c0"},
                {"persona": "abc", "phase": "b", "content": "c3"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data_with_threes,
                min_persona_length=3,
                max_persona_length=3,
            )
        )
        self.assertEqual(self._contents(parsed), ["c3"])
        self.assertEqual(parsed["discussions_total"], 1)

        md = fetch_report.render_report(data, min_persona_length=3)
        self.assertNotIn("### p\n", md)
        self.assertNotIn("### ab\n", md)
        self.assertIn("abc", md)
        self.assertIn("a b", md)
        self.assertIn("hello", md)
        self.assertIn("abcdefghij", md)

        txt = fetch_report.render_report_text(data, max_persona_length=3)
        self.assertIn("abc", txt)
        self.assertNotIn("hello", txt)
        self.assertNotIn("abcdefghij", txt)

        html = fetch_report.render_report_html(
            data, min_persona_length=3, max_persona_length=5
        )
        self.assertIn("abc", html)
        self.assertIn("a b", html)
        self.assertIn("hello", html)
        self.assertNotIn("abcdefghij", html)
        self.assertNotIn(">ab ·", html)

    def test_empty_persona_and_missing_or_non_string_excluded(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, min_persona_length=0)
        )
        self.assertEqual(
            self._contents(parsed),
            ["c0", "c1", "c2", "c3", "c4", "c5", "c9"],
        )
        self.assertEqual(parsed["discussions_total"], 7)

        parsed = json.loads(
            fetch_report.render_report_json(data, max_persona_length=100)
        )
        self.assertEqual(
            self._contents(parsed),
            ["c0", "c1", "c2", "c3", "c4", "c5", "c9"],
        )
        self.assertEqual(parsed["discussions_total"], 7)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_persona_length=0, max_persona_length=0
            )
        )
        self.assertEqual(self._contents(parsed), ["c0"])
        self.assertEqual(parsed["discussions_total"], 1)

    def test_raw_length_unaffected_by_whitespace_or_body_truncation(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "a  b", "content": "spaced"},
                {"persona": "abc", "content": "tight"},
                {"persona": "L" * 30, "content": "long"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                min_persona_length=4,
                max_persona_length=4,
                max_body_chars=1,
            )
        )
        self.assertEqual(self._contents(parsed), ["s…（已截断）"])
        self.assertEqual(parsed["discussions"][0]["content"], "s…（已截断）")

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                min_persona_length=30,
                max_body_chars=2,
            )
        )
        self.assertEqual(self._contents(parsed), ["lo…（已截断）"])
        self.assertEqual(
            parsed["discussions"][0]["content"], "lo…（已截断）"
        )

    def test_combined_with_other_filters_dedupe_sort_reverse_offset_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "one"},
                {"persona": "pa", "phase": "x", "content": "one"},
                {"persona": "pcc", "phase": "y", "content": "two"},
                {"persona": "pcc", "phase": "y", "content": "two"},
                {"persona": "pddd", "phase": "y", "content": "three"},
                {"persona": "peeee", "phase": "y", "content": "four"},
                {"persona": "pfffff", "phase": "z", "content": "five"},
                {"persona": "pg", "phase": "z", "content": "six"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                min_persona_length=3,
                max_persona_length=6,
                phase=["x", "y", "z"],
                exclude_search=["six"],
                dedupe_discussions=True,
                sort_discussions="persona-length",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=2,
            )
        )
        # After length+phase+exclude_search and dedupe: two(3), three(4),
        # four(5), five(6). Sorted stable by persona length: two, three,
        # four, five. Reversed: five, four, three, two.
        # Offset 1 -> four, three, two; max 2 -> four, three.
        self.assertEqual(self._contents(parsed), ["four", "three"])
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(parsed["min_persona_length"], 3)
        self.assertEqual(parsed["max_persona_length"], 6)

        md = fetch_report.render_report(
            data,
            min_persona_length=3,
            max_persona_length=6,
            exclude_search=["six"],
            dedupe_discussions=True,
            sort_discussions="persona-length",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("four", md)
        self.assertNotIn("three", md)
        self.assertIn("（另有 3 条记录未渲染）", md)

        txt = fetch_report.render_report_text(
            data,
            min_persona_length=4,
            exclude_search=["five"],
        )
        self.assertNotIn("five", txt)
        self.assertNotIn("six", txt)
        self.assertIn("three", txt)
        self.assertIn("four", txt)
        self.assertEqual(txt.count("·"), 2)

        html = fetch_report.render_report_html(
            data, max_persona_length=3, exclude_persona=["pa"]
        )
        self.assertIn("two", html)
        self.assertIn("six", html)
        self.assertNotIn("three", html)
        self.assertNotIn("four", html)
        self.assertNotIn(">pa ·", html)

    def test_json_and_check_echo_only_when_explicitly_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            plain = fetch_report.render_report_json(data)
            parsed = json.loads(plain)
            self.assertNotIn("min_persona_length", parsed)
            self.assertNotIn("max_persona_length", parsed)
            self.assertEqual(
                plain,
                fetch_report.render_report_json(
                    data,
                    min_persona_length=None,
                    max_persona_length=None,
                ),
            )
            for fn in (
                fetch_report.render_report,
                fetch_report.render_report_text,
                fetch_report.render_report_html,
            ):
                self.assertEqual(fn(data), fn(data, min_persona_length=None))

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("min_persona_length", summary)
            self.assertNotIn("max_persona_length", summary)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--min-persona-length=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["min_persona_length"], 0)
            self.assertNotIn("max_persona_length", summary)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--max-persona-length",
                    "3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["max_persona_length"], 3)
            self.assertNotIn("min_persona_length", parsed)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "md",
                    "--min-persona-length",
                    "3",
                    "--max-persona-length=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussions_total"], 3)
            self.assertEqual(summary["discussions_rendered"], 3)
            self.assertEqual(summary["min_persona_length"], 3)
            self.assertEqual(summary["max_persona_length"], 5)

    def test_cli_spaced_and_equals_all_formats(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data, min_persona_length=3, max_persona_length=5
                )
                flags = (
                    [
                        "--min-persona-length",
                        "3",
                        "--max-persona-length",
                        "5",
                    ],
                    [
                        "--min-persona-length=3",
                        "--max-persona-length=5",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(stdout, expected.rstrip("\n") + "\n")

    def test_invalid_cli_values_fail_with_error_usage_and_no_output(self):
        data = self._data()
        cases = [
            ["--min-persona-length", "-1"],
            ["--min-persona-length=-1"],
            ["--min-persona-length", "100001"],
            ["--max-persona-length=100001"],
            ["--min-persona-length", "abc"],
            ["--max-persona-length=abc"],
            ["--min-persona-length="],
            ["--min-persona-length", ""],
            ["--max-persona-length="],
            ["--max-persona-length", ""],
            ["--min-persona-length", "1.5"],
            ["--max-persona-length", "+1"],
            ["--min-persona-length", " 2"],
            ["--max-persona-length", "2 "],
            ["--min-persona-length", "1", "--min-persona-length=2"],
            ["--max-persona-length=1", "--max-persona-length", "2"],
            ["--min-persona-length"],
            ["--max-persona-length"],
            ["--min-persona-length", "--toc"],
            ["--max-persona-length", "--toc"],
            ["--min-persona-length", "5", "--max-persona-length", "4"],
            ["--min-persona-length=5", "--max-persona-length=4"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    if "min-persona-length" in " ".join(extra) or (
                        "max-persona-length" in " ".join(extra)
                    ):
                        self.assertIn("persona-length", lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--min-persona-length", "5", "--max-persona-length", "4"],
                ["--min-persona-length=5", "--max-persona-length=4"],
            ):
                with self.subTest(min_gt_max=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("error: ", stderr)
                    self.assertIn("usage:", stderr)
                    self.assertFalse((Path(td) / "report.json").exists())

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        report = fetch_report.render_report(data)
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in (
                {"min_persona_length": -1},
                {"max_persona_length": 100001},
                {"min_persona_length": "2"},
                {"max_persona_length": 2.0},
                {"min_persona_length": True},
                {"max_persona_length": False},
                {"min_persona_length": 5, "max_persona_length": 4},
            ):
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in (
            {"min_persona_length": -1},
            {"max_persona_length": 100001},
            {"min_persona_length": "2"},
            {"max_persona_length": 2.0},
            {"min_persona_length": True},
            {"min_persona_length": 5, "max_persona_length": 4},
        ):
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_persona_length_filters(self):
        self.assertIn("--min-persona-length N", fetch_report.USAGE)
        self.assertIn("--min-persona-length=N", fetch_report.USAGE)
        self.assertIn("--max-persona-length N", fetch_report.USAGE)
        self.assertIn("--max-persona-length=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--min-persona-length", readme)
        self.assertIn("--max-persona-length", readme)
        self.assertIn("min_persona_length", readme)
        self.assertIn("max_persona_length", readme)


class PhaseLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "p", "phase": "", "content": "c0"},
                {"persona": "p", "phase": "a", "content": "c1"},
                {"persona": "p", "phase": "ab", "content": "c2"},
                {"persona": "p", "phase": "abc", "content": "c3"},
                {"persona": "p", "phase": "a  b", "content": "c4"},
                {"persona": "p", "phase": "hello", "content": "c5"},
                {"persona": "p", "content": "c6"},
                {"persona": "p", "phase": 123, "content": "c7"},
                {"persona": "p", "phase": None, "content": "c8"},
                {"persona": "p", "phase": "abcdefghij", "content": "c9"},
            ],
        }

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_min_max_inclusive_and_echo(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(data, min_phase_length=3)
        )
        self.assertEqual(self._contents(parsed), ["c3", "c4", "c5", "c9"])
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["min_phase_length"], 3)
        self.assertNotIn("max_phase_length", parsed)
        parsed = json.loads(
            fetch_report.render_report_json(data, max_phase_length=3)
        )
        self.assertEqual(self._contents(parsed), ["c0", "c1", "c2", "c3"])
        self.assertEqual(parsed["max_phase_length"], 3)
        self.assertNotIn("min_phase_length", parsed)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_phase_length=3, max_phase_length=5
            )
        )
        self.assertEqual(self._contents(parsed), ["c3", "c4", "c5"])
        # Unset: no echo keys, all entries kept.
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertEqual(parsed["discussions_total"], 10)
        self.assertNotIn("min_phase_length", parsed)
        self.assertNotIn("max_phase_length", parsed)

    def test_all_formats_and_combination(self):
        data = self._data()
        md = fetch_report.render_report(data, min_phase_length=5)
        self.assertIn("hello", md)
        self.assertNotIn("· abc\n", md)
        txt = fetch_report.render_report_text(data, max_phase_length=2)
        self.assertIn("ab", txt)
        self.assertNotIn("hello", txt)
        html = fetch_report.render_report_html(
            data, min_phase_length=3, max_phase_length=3
        )
        self.assertIn("abc", html)
        self.assertNotIn("hello", html)
        # Combines (AND) with persona-length filter.
        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_phase_length=3, max_persona_length=1
            )
        )
        self.assertEqual(self._contents(parsed), ["c3", "c4", "c5", "c9"])

    def test_function_level_validation(self):
        data = self._data()
        report = fetch_report.render_report(data)
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in (
                {"min_phase_length": -1},
                {"max_phase_length": 100001},
                {"min_phase_length": "2"},
                {"max_phase_length": 2.0},
                {"min_phase_length": True},
                {"min_phase_length": 5, "max_phase_length": 4},
            ):
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        with self.assertRaises(ValueError):
            fetch_report.summarize_report(
                data, report, min_phase_length=5, max_phase_length=4
            )

    def test_cli_forms_check_echo_and_errors(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "input.json"
            path.write_text(json.dumps(data), encoding="utf-8")
            rc, out, err, _ = self._run(
                [
                    "--input-json", str(path), "--format", "json",
                    "--stdout", "--min-phase-length=3",
                    "--max-phase-length", "5",
                ],
                td,
            )
            self.assertEqual(rc, 0, err)
            parsed = json.loads(out)
            self.assertEqual(self._contents(parsed), ["c3", "c4", "c5"])
            self.assertEqual(parsed["min_phase_length"], 3)
            self.assertEqual(parsed["max_phase_length"], 5)
            rc, out, err, _ = self._run(
                [
                    "--input-json", str(path), "--check",
                    "--min-phase-length", "3",
                ],
                td,
            )
            self.assertEqual(rc, 0, err)
            summary = json.loads(out)
            self.assertEqual(summary["discussions_total"], 4)
            self.assertEqual(summary["min_phase_length"], 3)
            self.assertNotIn("max_phase_length", summary)
            for argv in (
                ["--min-phase-length"],
                ["--min-phase-length="],
                ["--min-phase-length", "x"],
                ["--min-phase-length", "-1"],
                ["--max-phase-length", "100001"],
                ["--min-phase-length", "2", "--min-phase-length=3"],
                ["--min-phase-length", "5", "--max-phase-length", "4"],
            ):
                with self.subTest(argv=argv):
                    rc, out, err, _ = self._run(
                        ["--input-json", str(path), "--stdout"] + argv, td
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("phase-length", err)

    def test_usage_and_readme_document_phase_length_filters(self):
        self.assertIn("--min-phase-length N", fetch_report.USAGE)
        self.assertIn("--min-phase-length=N", fetch_report.USAGE)
        self.assertIn("--max-phase-length N", fetch_report.USAGE)
        self.assertIn("--max-phase-length=N", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--min-phase-length", readme)
        self.assertIn("--max-phase-length", readme)
        self.assertIn("min_phase_length", readme)
        self.assertIn("max_phase_length", readme)



class ExactLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "p0", "phase": "a", "content": ""},
                {"id": 1, "persona": "p1", "phase": "bb", "content": "x"},
                {"id": 2, "persona": "p2", "phase": "bb", "content": "abc"},
                {"id": 3, "persona": "p3", "phase": "ccc", "content": "a  b"},
                {"id": 4, "persona": "p4", "phase": "ccc", "content": "hello"},
                {"id": 5, "persona": "pp", "phase": "b", "content": "zz"},
                {"id": 6, "persona": "ppp", "phase": "bb", "content": "abc"},
                {"id": 7, "persona": "", "phase": "bb", "content": ""},
                {"id": 8, "persona": "p1", "phase": "bb"},
                {"id": 9, "persona": "p1", "phase": "bb", "content": None},
                {"id": 10, "persona": "p1", "phase": "bb", "content": 123},
                {"id": 11, "persona": 123, "phase": "bb", "content": "abc"},
                {"id": 12, "persona": None, "phase": "bb", "content": "abc"},
                {"id": 13, "persona": "p1", "phase": 456, "content": "abc"},
                {"id": 14, "persona": "p1", "content": "abc"},
                {"id": 15, "phase": "bb", "content": "abc"},
                {"id": 16, "persona": "p1", "phase": "", "content": "abc"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_exact_hit_miss_per_dimension_including_zero(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, persona_length=[2]),
            [0, 1, 2, 3, 4, 5, 8, 9, 10, 13, 14, 16],
        )
        self.assertEqual(
            self._ids(data, phase_length=[2]),
            [1, 2, 6, 7, 8, 9, 10, 11, 12, 15],
        )
        self.assertEqual(
            self._ids(data, content_length=[3]),
            [2, 6, 11, 12, 13, 14, 15, 16],
        )
        self.assertEqual(self._ids(data, persona_length=[0]), [7])
        self.assertEqual(self._ids(data, phase_length=[0]), [16])
        self.assertEqual(self._ids(data, content_length=[0]), [0, 7])
        for kw in (
            {"persona_length": [2]},
            {"phase_length": [2]},
            {"content_length": [3]},
            {"content_length": [0]},
        ):
            with self.subTest(kw=kw):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kw)
                )
                self.assertEqual(
                    parsed["discussions_total"],
                    len(self._ids(data, **kw)),
                )
        md = fetch_report.render_report(data, content_length=[0])
        self.assertIn("### p0", md)
        self.assertNotIn("### p2", md)
        self.assertNotIn("### p1", md)
        txt = fetch_report.render_report_text(data, phase_length=[0])
        self.assertIn("abc", txt)
        self.assertEqual(txt.count("·"), 1)
        html = fetch_report.render_report_html(data, persona_length=[0])
        self.assertIn("<h3> · bb</h3>", html)
        self.assertNotIn("p2 · ", html)

    def test_repeatable_or_within_dimension_and_duplicates_allowed(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, persona_length=[0, 3]), [6, 7]
        )
        self.assertEqual(
            self._ids(data, phase_length=[0, 3]), [3, 4, 16]
        )
        self.assertEqual(
            self._ids(data, content_length=[0, 5]), [0, 4, 7]
        )
        self.assertEqual(
            self._ids(data, persona_length=[2, 2]),
            self._ids(data, persona_length=[2]),
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, persona_length=[2, 2], content_length=[3, 0]
            )
        )
        self.assertEqual(parsed["persona_length"], [2, 2])
        self.assertEqual(parsed["content_length"], [3, 0])
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--content-length",
                    "0",
                    "--content-length=3",
                    "--content-length",
                    "0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["content_length"], [0, 3, 0])
            self.assertEqual(
                summary["discussions_total"],
                len(self._ids(data, content_length=[0, 3, 0])),
            )

    def test_cross_dimension_and_and_combination_with_min_max(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                persona_length=[2],
                phase_length=[2],
                content_length=[3],
            ),
            [2],
        )
        self.assertEqual(
            self._ids(
                data,
                content_length=[3],
                min_content_length=2,
                max_content_length=4,
            ),
            [2, 6, 11, 12, 13, 14, 15, 16],
        )
        self.assertEqual(
            self._ids(
                data,
                content_length=[3],
                min_content_length=4,
            ),
            [],
        )
        self.assertEqual(
            self._ids(
                data,
                content_length=[3],
                max_content_length=2,
            ),
            [],
        )
        self.assertEqual(
            self._ids(
                data,
                persona_length=[2],
                min_persona_length=1,
                max_persona_length=2,
                phase_length=[2],
                phase=["bb"],
            ),
            [1, 2, 8, 9, 10],
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona_length=[2],
                phase_length=[2],
                content_length=[3],
                min_content_length=2,
                max_content_length=3,
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["p2"]
        )
        self.assertEqual(parsed["persona_length"], [2])
        self.assertEqual(parsed["phase_length"], [2])
        self.assertEqual(parsed["content_length"], [3])

    def test_raw_length_ignores_whitespace_and_body_truncation(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "a  b",
                    "phase": "x  y",
                    "content": "c  d",
                },
                {
                    "persona": "ab",
                    "phase": "xy",
                    "content": "cd",
                },
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                persona_length=[4],
                phase_length=[4],
                content_length=[4],
                max_body_chars=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            parsed["discussions"][0],
            {
                "persona": "a b",
                "phase": "x y",
                "content": "c…（已截断）",
            },
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_length=[2], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(
            parsed["discussions"][0]["persona"], "ab"
        )

    def test_applied_before_dedupe_sort_reverse_offset_and_cap(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pb", "phase": "y", "content": "food"},
                {"persona": "pc", "phase": "y", "content": "abc"},
                {"persona": "pd", "phase": "z", "content": "xy"},
                {"persona": "pe", "phase": "z", "content": "cat"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                content_length=[3],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pc"]
        )
        self.assertEqual(parsed["content_length"], [3])
        md = fetch_report.render_report(
            data,
            content_length=[3],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pc", md)
        self.assertNotIn("### pa", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_json_and_check_echo_only_when_set_and_unset_unchanged(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        for key in ("persona_length", "phase_length", "content_length"):
            self.assertNotIn(key, parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data,
                persona_length=None,
                phase_length=None,
                content_length=None,
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(
                    data,
                    persona_length=None,
                    phase_length=None,
                    content_length=None,
                ),
            )
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            for key in ("persona_length", "phase_length", "content_length"):
                self.assertNotIn(key, summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--persona-length=2",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_length"], [2])
            self.assertNotIn("phase_length", summary)
            self.assertNotIn("content_length", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--phase-length",
                    "2",
                    "--content-length=3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["phase_length"], [2])
            self.assertEqual(parsed["content_length"], [3])
            self.assertNotIn("persona_length", parsed)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--persona-length",
                    "0",
                    "--phase-length=0",
                    "--content-length=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussions_total"], 0)
            self.assertEqual(summary["discussions_rendered"], 0)
            self.assertEqual(summary["persona_length"], [0])
            self.assertEqual(summary["phase_length"], [0])
            self.assertEqual(summary["content_length"], [0])
            self.assertFalse((Path(td) / "report.json").exists())

    def test_cli_spaced_and_equals_all_formats(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    persona_length=[2],
                    phase_length=[2],
                    content_length=[3],
                )
                flags = (
                    [
                        "--persona-length",
                        "2",
                        "--phase-length",
                        "2",
                        "--content-length",
                        "3",
                    ],
                    [
                        "--persona-length=2",
                        "--phase-length=2",
                        "--content-length=3",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )

    def test_invalid_cli_values_fail_with_error_usage_and_no_output(self):
        data = self._data()
        maxed_cases = []
        for flag in (
            "--persona-length",
            "--phase-length",
            "--content-length",
        ):
            maxed_cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in maxed_cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn(extra[0].split("=", 1)[0], lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--persona-length", "1", "--persona-length=2"],
                ["--content-length=0", "--phase-length", "100000"],
            ):
                with self.subTest(valid_repeat=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--check",
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertTrue(json.loads(stdout)["ok"])

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        report = fetch_report.render_report(data)
        invalid = (
            {"persona_length": -1},
            {"phase_length": 100001},
            {"content_length": "2"},
            {"persona_length": 2},
            {"phase_length": []},
            {"content_length": [True]},
            {"persona_length": [2.0]},
            {"phase_length": [2, -1]},
            {"content_length": [2, 100001]},
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_exact_length_filters(self):
        for flag in (
            "--persona-length",
            "--phase-length",
            "--content-length",
        ):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--persona-length",
            "--phase-length",
            "--content-length",
            "persona_length",
            "phase_length",
            "content_length",
        ):
            self.assertIn(name, readme)


class ExcludeLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "p0", "phase": "a", "content": ""},
                {"id": 1, "persona": "p1", "phase": "bb", "content": "x"},
                {"id": 2, "persona": "p2", "phase": "bb", "content": "abc"},
                {"id": 3, "persona": "p3", "phase": "ccc", "content": "a  b"},
                {"id": 4, "persona": "p4", "phase": "ccc", "content": "hello"},
                {"id": 5, "persona": "pp", "phase": "b", "content": "zz"},
                {"id": 6, "persona": "ppp", "phase": "bb", "content": "abc"},
                {"id": 7, "persona": "", "phase": "bb", "content": ""},
                {"id": 8, "persona": "p1", "phase": "bb"},
                {"id": 9, "persona": "p1", "phase": "bb", "content": None},
                {"id": 10, "persona": "p1", "phase": "bb", "content": 123},
                {"id": 11, "persona": 123, "phase": "bb", "content": "abc"},
                {"id": 12, "persona": None, "phase": "bb", "content": "abc"},
                {"id": 13, "persona": "p1", "phase": 456, "content": "abc"},
                {"id": 14, "persona": "p1", "content": "abc"},
                {"id": 15, "phase": "bb", "content": "abc"},
                {"id": 16, "persona": "p1", "phase": "", "content": "abc"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_exclude_hit_per_dimension_and_non_matching_kept(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_persona_length=[2]),
            [6, 7, 11, 12, 15],
        )
        self.assertEqual(
            self._ids(data, exclude_phase_length=[2]),
            [0, 3, 4, 5, 13, 14, 16],
        )
        self.assertEqual(
            self._ids(data, exclude_content_length=[3]),
            [0, 1, 3, 4, 5, 7, 8, 9, 10],
        )
        for kw in (
            {"exclude_persona_length": [2]},
            {"exclude_phase_length": [2]},
            {"exclude_content_length": [3]},
        ):
            with self.subTest(kw=kw):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kw)
                )
                self.assertEqual(
                    parsed["discussions_total"],
                    len(self._ids(data, **kw)),
                )
        md = fetch_report.render_report(data, exclude_content_length=[3])
        self.assertIn("### p0 · a", md)
        self.assertIn("### p4 · ccc", md)
        self.assertNotIn("### p2", md)
        self.assertNotIn("### p6", md)
        txt = fetch_report.render_report_text(
            data, exclude_phase_length=[2]
        )
        self.assertIn("abc", txt)
        self.assertNotIn("### ", txt)
        html = fetch_report.render_report_html(
            data, exclude_persona_length=[2]
        )
        self.assertIn("<h3>ppp · bb</h3>", html)
        self.assertNotIn("<h3>p2 · ", html)

    def test_length_zero_and_missing_or_non_string_kept(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_persona_length=[0]),
            [0, 1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 15, 16],
        )
        self.assertEqual(
            self._ids(data, exclude_phase_length=[0]),
            [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
        )
        self.assertEqual(
            self._ids(data, exclude_content_length=[0]),
            [1, 2, 3, 4, 5, 6, 8, 9, 10, 11, 12, 13, 14, 15, 16],
        )
        ids = self._ids(
            data,
            exclude_persona_length=[2],
            exclude_content_length=[0],
        )
        self.assertEqual(ids, [6, 11, 12, 15])
        self.assertIn(11, self._ids(data, exclude_persona_length=[2]))
        self.assertIn(12, self._ids(data, exclude_persona_length=[2]))
        self.assertIn(15, self._ids(data, exclude_persona_length=[2]))

    def test_repeatable_or_within_dimension_and_duplicates_allowed(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_persona_length=[0, 3]),
            [0, 1, 2, 3, 4, 5, 8, 9, 10, 11, 12, 13, 14, 15, 16],
        )
        self.assertEqual(
            self._ids(data, exclude_phase_length=[0, 3]),
            [0, 1, 2, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15],
        )
        self.assertEqual(
            self._ids(data, exclude_content_length=[0, 5]),
            [1, 2, 3, 5, 6, 8, 9, 10, 11, 12, 13, 14, 15, 16],
        )
        self.assertEqual(
            self._ids(data, exclude_persona_length=[2, 2]),
            self._ids(data, exclude_persona_length=[2]),
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_persona_length=[2, 2],
                exclude_content_length=[3, 0],
            )
        )
        self.assertEqual(parsed["exclude_persona_length"], [2, 2])
        self.assertEqual(parsed["exclude_content_length"], [3, 0])
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--exclude-content-length",
                    "0",
                    "--exclude-content-length=3",
                    "--exclude-content-length",
                    "0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(
                summary["exclude_content_length"], [0, 3, 0]
            )
            self.assertEqual(
                summary["discussions_total"],
                len(
                    self._ids(
                        data, exclude_content_length=[0, 3, 0]
                    )
                ),
            )

    def test_cross_dimension_and_combination_with_other_filters(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                exclude_persona_length=[3],
                exclude_phase_length=[1],
            ),
            [1, 2, 3, 4, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16],
        )
        self.assertEqual(
            self._ids(
                data,
                persona_length=[2],
                exclude_content_length=[3],
            ),
            [0, 1, 3, 4, 5, 8, 9, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                persona_length=[2],
                exclude_content_length=[3],
                phase=["bb"],
            ),
            [1, 8, 9, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                phase_length=[2],
                exclude_persona_length=[2],
                content_length=[3],
            ),
            [6, 11, 12, 15],
        )

    def test_applied_before_dedupe_sort_reverse_offset_and_cap(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pb", "phase": "y", "content": "food"},
                {"persona": "pc", "phase": "y", "content": "abc"},
                {"persona": "pd", "phase": "z", "content": "xy"},
                {"persona": "pe", "phase": "z", "content": "cat"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_content_length=[3],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pb"]
        )
        self.assertEqual(parsed["exclude_content_length"], [3])
        md = fetch_report.render_report(
            data,
            exclude_content_length=[3],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pb", md)
        self.assertNotIn("### pa", md)
        self.assertNotIn("### pc", md)
        self.assertIn("（另有 1 条记录未渲染）", md)

    def test_formats_and_check_consistency(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    exclude_persona_length=[2],
                    exclude_phase_length=[3],
                    exclude_content_length=[3],
                )
                flags = (
                    [
                        "--exclude-persona-length",
                        "2",
                        "--exclude-phase-length",
                        "3",
                        "--exclude-content-length",
                        "3",
                    ],
                    [
                        "--exclude-persona-length=2",
                        "--exclude-phase-length=3",
                        "--exclude-content-length=3",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(
                    summary["discussions_total"],
                    len(
                        self._ids(
                            data,
                            exclude_persona_length=[2],
                            exclude_phase_length=[3],
                            exclude_content_length=[3],
                        )
                    ),
                )
                self.assertEqual(
                    summary["discussions_rendered"],
                    summary["discussions_total"],
                )

    def test_json_and_check_echo_only_when_set_and_unset_unchanged(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        for key in (
            "exclude_persona_length",
            "exclude_phase_length",
            "exclude_content_length",
        ):
            self.assertNotIn(key, parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data,
                exclude_persona_length=None,
                exclude_phase_length=None,
                exclude_content_length=None,
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(
                    data,
                    exclude_persona_length=None,
                    exclude_phase_length=None,
                    exclude_content_length=None,
                ),
            )
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            for key in (
                "exclude_persona_length",
                "exclude_phase_length",
                "exclude_content_length",
            ):
                self.assertNotIn(key, summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--exclude-persona-length=2",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_persona_length"], [2])
            self.assertNotIn("exclude_phase_length", summary)
            self.assertNotIn("exclude_content_length", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--exclude-phase-length",
                    "2",
                    "--exclude-content-length=3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_phase_length"], [2])
            self.assertEqual(parsed["exclude_content_length"], [3])
            self.assertNotIn("exclude_persona_length", parsed)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--exclude-persona-length",
                    "0",
                    "--exclude-phase-length=0",
                    "--exclude-content-length=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["exclude_persona_length"], [0])
            self.assertEqual(summary["exclude_phase_length"], [0])
            self.assertEqual(summary["exclude_content_length"], [0])
            self.assertFalse((Path(td) / "report.json").exists())

    def test_invalid_cli_values_fail_with_error_usage_and_no_output(self):
        data = self._data()
        cases = []
        for flag in (
            "--exclude-persona-length",
            "--exclude-phase-length",
            "--exclude-content-length",
        ):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn(extra[0].split("=", 1)[0], lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--exclude-persona-length", "1",
                 "--exclude-persona-length=2"],
                ["--exclude-content-length=0",
                 "--exclude-phase-length", "100000"],
            ):
                with self.subTest(valid_repeat=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--check",
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertTrue(json.loads(stdout)["ok"])

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        report = fetch_report.render_report(data)
        invalid = (
            {"exclude_persona_length": -1},
            {"exclude_phase_length": 100001},
            {"exclude_content_length": "2"},
            {"exclude_persona_length": 2},
            {"exclude_phase_length": []},
            {"exclude_content_length": [True]},
            {"exclude_persona_length": [2.0]},
            {"exclude_phase_length": [2, -1]},
            {"exclude_content_length": [2, 100001]},
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_exclude_length_filters(self):
        for flag in (
            "--exclude-persona-length",
            "--exclude-phase-length",
            "--exclude-content-length",
        ):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--exclude-persona-length",
            "--exclude-phase-length",
            "--exclude-content-length",
            "exclude_persona_length",
            "exclude_phase_length",
            "exclude_content_length",
        ):
            self.assertIn(name, readme)


class StartsWithFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "x-b"},
                {"persona": "XuLan", "phase": "Blind", "content": "X-B"},
                {"persona": "chengli", "phase": "collision", "content": "c-c"},
                {"persona": "wenzheng", "phase": "resolution", "content": "w-r"},
                {"persona": 123, "phase": None, "content": "bad"},
                {"phase": "blind", "content": "missing-p"},
                {"persona": "xulan", "content": "missing-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_basic_prefix_both_dimensions_all_formats(self):
        data = self._data()
        kwargs = {
            "persona_starts_with": ["xul"],
            "phase_starts_with": ["bli"],
        }
        md = fetch_report.render_report(data, **kwargs)
        self.assertIn("x-b", md)
        self.assertNotIn("X-B", md)
        self.assertNotIn("c-c", md)

        txt = fetch_report.render_report_text(data, **kwargs)
        self.assertIn("x-b", txt)
        self.assertNotIn("X-B", txt)

        html = fetch_report.render_report_html(data, **kwargs)
        self.assertIn("x-b", html)
        self.assertNotIn("X-B", html)

        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["x-b"])
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["persona_starts_with"], ["xul"])
        self.assertEqual(parsed["phase_starts_with"], ["bli"])

    def test_repeatable_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, persona_starts_with=["xul", "wenz"]
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "w-r", "missing-ph"]
        )
        self.assertEqual(parsed["persona_starts_with"], ["xul", "wenz"])
        self.assertNotIn("phase_starts_with", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data, phase_starts_with=["bli", "res"]
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "w-r", "missing-p"]
        )
        self.assertEqual(parsed["phase_starts_with"], ["bli", "res"])
        self.assertNotIn("persona_starts_with", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_starts_with=["xul", "wenz"],
            phase_starts_with=["bli", "res"],
        ))
        self.assertEqual(self._contents(parsed), ["x-b", "w-r"])
        self.assertEqual(parsed["discussions_total"], 2)

    def test_case_sensitive_original_field_only(self):
        data = self._data()
        for kwargs in (
            {"persona_starts_with": ["XUL"]},
            {"persona_starts_with": ["xulAN"]},
            {"phase_starts_with": ["BLI"]},
            {"phase_starts_with": ["blindX"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(parsed["discussions"], [])

        parsed = json.loads(fetch_report.render_report_json(
            data, persona_starts_with=["XuL"]
        ))
        self.assertEqual(self._contents(parsed), ["X-B"])
        parsed = json.loads(fetch_report.render_report_json(
            data, phase_starts_with=["Bli"]
        ))
        self.assertEqual(self._contents(parsed), ["X-B"])

        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_starts_with=["xul", "XuL"],
            phase_starts_with=["bl", "Bli"],
        ))
        self.assertEqual(self._contents(parsed), ["x-b", "X-B"])

    def test_non_string_and_missing_fields_never_match(self):
        data = self._data()
        for kwargs in (
            {"persona_starts_with": ["1"]},
            {"phase_starts_with": ["N"]},
            {"persona_starts_with": ["xul"], "phase_starts_with": ["r"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(self._contents(parsed), [])

        parsed = json.loads(fetch_report.render_report_json(
            data, persona_starts_with=["xul"]
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "missing-ph"]
        )
        self.assertNotIn("bad", self._contents(parsed))
        self.assertNotIn("missing-p", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, phase_starts_with=["blind"]
        ))
        self.assertEqual(self._contents(parsed), ["x-b", "missing-p"])
        self.assertNotIn("bad", self._contents(parsed))
        self.assertNotIn("missing-ph", self._contents(parsed))

    def test_combines_with_contains_and_exclude_contains(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulkeep", "phase": "blind", "content": "keep-xb"},
                {"persona": "xulan", "phase": "collision", "content": "drop-xc"},
                {"persona": "xuldrop", "phase": "blind", "content": "drop-excl"},
                {"persona": "chengli", "phase": "blind", "content": "drop-cb"},
                {"persona": "xulan", "phase": "blue", "content": "drop-phasec"},
            ],
        }
        kwargs = {
            "persona_starts_with": ["xul", "xuldrop"],
            "phase_starts_with": ["bl"],
            "persona_contains": ["xul"],
            "phase_contains": ["blind"],
            "exclude_persona_contains": ["drop"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["keep-xb"])
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(
            parsed["persona_starts_with"], ["xul", "xuldrop"]
        )
        self.assertEqual(parsed["phase_starts_with"], ["bl"])
        self.assertEqual(parsed["persona_contains"], ["xul"])
        self.assertEqual(parsed["phase_contains"], ["blind"])
        self.assertEqual(parsed["exclude_persona_contains"], ["drop"])

        kwargs["exclude_persona_contains"] = ["drop", "keep"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "persona_starts_with": ["xul"],
            "phase_starts_with": ["bli"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["persona_starts_with"], ["xul"])
        self.assertEqual(parsed["phase_starts_with"], ["bli"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["persona_starts_with"], ["xul"])
        self.assertEqual(summary["phase_starts_with"], ["bli"])

    def test_cli_equals_form_all_formats_and_check_echo_only_when_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "persona_starts_with": ["xul", "wenz"],
                "phase_starts_with": ["bli", "res"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--persona-starts-with=xul",
                "--persona-starts-with",
                "wenz",
                "--phase-starts-with=bli",
                "--phase-starts-with",
                "res",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["persona_starts_with"], ["xul", "wenz"]
            )
            self.assertEqual(parsed["phase_starts_with"], ["bli", "res"])

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json", str(path), "--check",
                    "--persona-starts-with=xul",
                    "--phase-starts-with", "bli",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_starts_with"], ["xul"])
            self.assertEqual(summary["phase_starts_with"], ["bli"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json", str(path), "--format=json", "--stdout",
                    "--persona-starts-with=xul",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["persona_starts_with"], ["xul"])
            self.assertNotIn("phase_starts_with", parsed)

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("persona_starts_with", summary)
            self.assertNotIn("phase_starts_with", summary)

    def test_empty_and_missing_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in ("--persona-starts-with", "--phase-starts-with"):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_invalid_values_and_default_unchanged(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("persona_starts_with", "phase_starts_with"):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
            with self.subTest(fn=fn.__name__, default=True):
                self.assertEqual(
                    fn(data),
                    fn(
                        data,
                        persona_starts_with=None,
                        phase_starts_with=None,
                    ),
                )
        report = fetch_report.render_report(data)
        for name in ("persona_starts_with", "phase_starts_with"):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("persona_starts_with", parsed)
        self.assertNotIn("phase_starts_with", parsed)
        summary = fetch_report.summarize_report(data, report)
        self.assertNotIn("persona_starts_with", summary)
        self.assertNotIn("phase_starts_with", summary)
        self.assertEqual(summary["discussions_total"], 7)
        self.assertEqual(summary["discussions_rendered"], 7)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)

    def test_usage_and_readme_document_starts_with(self):
        self.assertIn("--persona-starts-with TEXT", fetch_report.USAGE)
        self.assertIn("--persona-starts-with=TEXT", fetch_report.USAGE)
        self.assertIn("--phase-starts-with TEXT", fetch_report.USAGE)
        self.assertIn("--phase-starts-with=TEXT", fetch_report.USAGE)
        self.assertIn("case-sensitive", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--persona-starts-with TEXT", readme)
        self.assertIn("--persona-starts-with=TEXT", readme)
        self.assertIn("--phase-starts-with TEXT", readme)
        self.assertIn("--phase-starts-with=TEXT", readme)
        self.assertIn("persona_starts_with", readme)
        self.assertIn("phase_starts_with", readme)


class EndsWithFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return StartsWithFilterTests._data(self)

    def _input(self, td, data):
        return StartsWithFilterTests._input(self, td, data)

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_basic_suffix_both_dimensions_all_formats(self):
        data = self._data()
        kwargs = {
            "persona_ends_with": ["lan"],
            "phase_ends_with": ["ind"],
        }
        md = fetch_report.render_report(data, **kwargs)
        self.assertIn("x-b", md)
        self.assertNotIn("X-B", md)
        self.assertNotIn("c-c", md)
        txt = fetch_report.render_report_text(data, **kwargs)
        self.assertIn("x-b", txt)
        self.assertNotIn("X-B", txt)
        html = fetch_report.render_report_html(data, **kwargs)
        self.assertIn("x-b", html)
        self.assertNotIn("X-B", html)
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["x-b"])
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["persona_ends_with"], ["lan"])
        self.assertEqual(parsed["phase_ends_with"], ["ind"])

    def test_repeatable_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, persona_ends_with=["lan", "heng"]
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "w-r", "missing-ph"]
        )
        self.assertEqual(parsed["persona_ends_with"], ["lan", "heng"])
        self.assertNotIn("phase_ends_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, phase_ends_with=["ind", "ion"]
        ))
        self.assertEqual(
            self._contents(parsed),
            ["x-b", "X-B", "c-c", "w-r", "missing-p"],
        )
        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_ends_with=["lan", "heng"],
            phase_ends_with=["ind", "ion"],
        ))
        self.assertEqual(self._contents(parsed), ["x-b", "w-r"])
        self.assertEqual(parsed["discussions_total"], 2)

    def test_case_sensitive_and_suffix_not_prefix(self):
        data = self._data()
        for kwargs in (
            {"persona_ends_with": ["LAN"]},
            {"persona_ends_with": ["xul"]},
            {"phase_ends_with": ["IND"]},
            {"phase_ends_with": ["bli"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(fetch_report.render_report_json(
            data, persona_ends_with=["Lan"]
        ))
        self.assertEqual(self._contents(parsed), ["X-B"])

    def test_non_string_and_missing_fields_never_match(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, persona_ends_with=["lan"]
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "missing-ph"]
        )
        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_ends_with=["lan"],
            phase_ends_with=["ind"],
        ))
        self.assertEqual(self._contents(parsed), ["x-b"])

    def test_combination_with_starts_with_and_contains(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_starts_with=["xul"],
            persona_ends_with=["lan"],
            phase_contains=["lin"],
        ))
        self.assertEqual(self._contents(parsed), ["x-b"])

    def test_cli_forms_and_check_echo(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json", str(path), "--check",
                    "--persona-ends-with", "lan",
                    "--phase-ends-with=ind",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_ends_with"], ["lan"])
            self.assertEqual(summary["phase_ends_with"], ["ind"])
            self.assertEqual(summary["discussions_total"], 1)

    def test_empty_value_usage_error(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in ("--persona-ends-with=", "--phase-ends-with="):
                rc, stdout, stderr, _ = self._run(
                    ["--input-json", str(path), "--check", flag], td
                )
                self.assertEqual(rc, 1)
                self.assertIn("requires a value", stderr)
        with self.assertRaises(Exception):
            fetch_report.render_report_json(
                data, persona_ends_with=[""]
            )

    def test_unset_output_unchanged_and_no_echo(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("persona_ends_with", parsed)
        self.assertNotIn("phase_ends_with", parsed)

    def test_usage_and_readme_document_ends_with(self):
        self.assertIn("--persona-ends-with TEXT", fetch_report.USAGE)
        self.assertIn("--persona-ends-with=TEXT", fetch_report.USAGE)
        self.assertIn("--phase-ends-with TEXT", fetch_report.USAGE)
        self.assertIn("--phase-ends-with=TEXT", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--persona-ends-with TEXT", readme)
        self.assertIn("--persona-ends-with=TEXT", readme)
        self.assertIn("--phase-ends-with TEXT", readme)
        self.assertIn("--phase-ends-with=TEXT", readme)
        self.assertIn("persona_ends_with", readme)
        self.assertIn("phase_ends_with", readme)


class ExcludeEndsWithFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "x-b"},
                {"persona": "XuLan", "phase": "Blind", "content": "X-B"},
                {"persona": "chengli", "phase": "collision", "content": "c-c"},
                {"persona": "wenzheng", "phase": "resolution", "content": "w-r"},
                {"persona": 123, "phase": None, "content": "bad"},
                {"phase": "blind", "content": "missing-p"},
                {"persona": "xulan", "content": "missing-ph"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_basic_exclusion_both_dimensions_and_or_combine(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_ends_with=["lan"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "w-r", "bad", "missing-p"],
        )
        self.assertEqual(parsed["discussions_total"], 5)
        self.assertEqual(
            parsed["exclude_persona_ends_with"], ["lan"]
        )
        self.assertNotIn("exclude_phase_ends_with", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_ends_with=["blind"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "w-r", "bad", "missing-ph"],
        )
        self.assertEqual(parsed["exclude_phase_ends_with"], ["blind"])
        self.assertNotIn("exclude_persona_ends_with", parsed)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            exclude_persona_ends_with=["lan"],
            exclude_phase_ends_with=["blind"],
        ))
        self.assertEqual(
            self._contents(parsed), ["X-B", "c-c", "w-r", "bad"]
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(
            parsed["exclude_persona_ends_with"], ["lan"]
        )
        self.assertEqual(parsed["exclude_phase_ends_with"], ["blind"])

    def test_repeatable_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_ends_with=["lan", "eng"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "c-c", "bad", "missing-p"],
        )
        self.assertEqual(
            parsed["exclude_persona_ends_with"], ["lan", "eng"]
        )

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_ends_with=["blind", "ion"]))
        self.assertEqual(
            self._contents(parsed),
            ["X-B", "bad", "missing-ph"],
        )
        self.assertEqual(
            parsed["exclude_phase_ends_with"], ["blind", "ion"]
        )

        parsed = json.loads(fetch_report.render_report_json(
            data,
            exclude_persona_ends_with=["eng"],
            exclude_phase_ends_with=["blind", "ion"],
        ))
        self.assertEqual(
            self._contents(parsed), ["X-B", "bad", "missing-ph"]
        )

    def test_case_sensitive_and_suffix_not_prefix(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_ends_with=["Lan"]))
        kept = set(self._contents(parsed))
        self.assertIn("x-b", kept)
        self.assertNotIn("X-B", kept)
        self.assertIn("c-c", kept)
        self.assertEqual(parsed["discussions_total"], 6)

        for kwargs in (
            {"exclude_persona_ends_with": ["LAN"]},
            {"exclude_persona_ends_with": ["xul"]},
            {"exclude_phase_ends_with": ["IND"]},
            {"exclude_phase_ends_with": ["bli"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(fetch_report.render_report_json(
                    data, **kwargs))
                self.assertEqual(parsed["discussions_total"], 7)

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_ends_with=["Blind"]))
        self.assertEqual(parsed["discussions_total"], 6)
        self.assertNotIn("X-B", self._contents(parsed))

    def test_non_string_and_missing_fields_kept(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_ends_with=["1"]))
        self.assertEqual(parsed["discussions_total"], 7)
        self.assertIn("bad", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_ends_with=["N"]))
        self.assertEqual(parsed["discussions_total"], 7)
        self.assertIn("bad", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_ends_with=["lan"]))
        self.assertIn("bad", self._contents(parsed))
        self.assertIn("missing-p", self._contents(parsed))

        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_ends_with=["blind"]))
        self.assertIn("bad", self._contents(parsed))
        self.assertIn("missing-ph", self._contents(parsed))

    def test_combined_with_persona_ends_with_and_search(self):
        data = self._data()
        kwargs = {
            "persona_ends_with": ["lan", "eng"],
            "search": ["-"],
            "exclude_phase_ends_with": ["ion"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["x-b", "missing-ph"])
        self.assertEqual(parsed["exclude_phase_ends_with"], ["ion"])
        self.assertNotIn("exclude_persona_ends_with", parsed)

        kwargs["exclude_persona_ends_with"] = ["lan"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), [])
        self.assertEqual(parsed["discussions_total"], 0)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_ends_with=["lan", "eng"],
            exclude_persona_ends_with=["lan", "eng"],
        ))
        self.assertEqual(parsed["discussions_total"], 0)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            persona_ends_with=["lan", "eng"],
            exclude_persona_ends_with=["eng"],
        ))
        self.assertEqual(
            self._contents(parsed), ["x-b", "missing-ph"]
        )
        self.assertEqual(parsed["discussions_total"], 2)

        parsed = json.loads(fetch_report.render_report_json(
            data,
            phase_ends_with=["blind", "ion"],
            exclude_persona_ends_with=["lan"],
        ))
        self.assertEqual(
            self._contents(parsed), ["c-c", "w-r", "missing-p"]
        )

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "exclude_persona_ends_with": ["gli"],
            "exclude_phase_ends_with": ["sion"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            parsed["exclude_persona_ends_with"], ["gli"]
        )
        self.assertEqual(parsed["exclude_phase_ends_with"], ["sion"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertNotIn("zzz", report)
        self.assertNotIn("yy", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(
            summary["exclude_persona_ends_with"], ["gli"]
        )
        self.assertEqual(summary["exclude_phase_ends_with"], ["sion"])

    def test_cli_equals_form_all_formats_json_and_check_echo(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "exclude_persona_ends_with": ["lan", "eng"],
                "exclude_phase_ends_with": ["sion"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--exclude-persona-ends-with=lan",
                "--exclude-persona-ends-with",
                "eng",
                "--exclude-phase-ends-with=sion",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["exclude_persona_ends_with"], ["lan", "eng"]
            )
            self.assertEqual(
                parsed["exclude_phase_ends_with"], ["sion"]
            )

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json", str(path), "--check",
                    "--exclude-persona-ends-with=lan",
                    "--exclude-phase-ends-with", "blind",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(
                summary["exclude_persona_ends_with"], ["lan"]
            )
            self.assertEqual(
                summary["exclude_phase_ends_with"], ["blind"]
            )
            self.assertEqual(summary["discussions_total"], 4)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json", str(path), "--check",
                    "--persona-ends-with", "lan",
                    "--exclude-persona-ends-with=nope",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["persona_ends_with"], ["lan"])
            self.assertEqual(
                summary["exclude_persona_ends_with"], ["nope"]
            )
            self.assertEqual(summary["discussions_total"], 2)

            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("exclude_persona_ends_with", summary)
            self.assertNotIn("exclude_phase_ends_with", summary)

    def test_echo_only_when_set_and_unset_unchanged(self):
        data = self._data()
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_persona_ends_with=["lan"]))
        self.assertEqual(
            parsed["exclude_persona_ends_with"], ["lan"]
        )
        self.assertNotIn("exclude_phase_ends_with", parsed)
        parsed = json.loads(fetch_report.render_report_json(
            data, exclude_phase_ends_with=["blind"]))
        self.assertEqual(parsed["exclude_phase_ends_with"], ["blind"])
        self.assertNotIn("exclude_persona_ends_with", parsed)

        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        exclude_persona_ends_with=None,
                        exclude_phase_ends_with=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("exclude_persona_ends_with", parsed)
        self.assertNotIn("exclude_phase_ends_with", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("exclude_persona_ends_with", summary)
        self.assertNotIn("exclude_phase_ends_with", summary)
        self.assertEqual(summary["discussions_total"], 7)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_missing_and_invalid_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in (
                "--exclude-persona-ends-with",
                "--exclude-phase-ends-with",
            ):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in (
                "exclude_persona_ends_with",
                "exclude_phase_ends_with",
            ):
                for bad in ("lan", [], [""], [1], [None], 5, {"lan"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in (
            "exclude_persona_ends_with",
            "exclude_phase_ends_with",
        ):
            for bad in ("lan", [], [""], [1], [None], 5, {"lan"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

    def test_usage_and_readme_document_exclude_ends_with(self):
        for text in (fetch_report.USAGE,):
            self.assertIn("--exclude-persona-ends-with TEXT", text)
            self.assertIn("--exclude-persona-ends-with=TEXT", text)
            self.assertIn("--exclude-phase-ends-with TEXT", text)
            self.assertIn("--exclude-phase-ends-with=TEXT", text)
            self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--exclude-persona-ends-with TEXT", readme)
        self.assertIn("--exclude-persona-ends-with=TEXT", readme)
        self.assertIn("--exclude-phase-ends-with TEXT", readme)
        self.assertIn("--exclude-phase-ends-with=TEXT", readme)
        self.assertIn("exclude_persona_ends_with", readme)
        self.assertIn("exclude_phase_ends_with", readme)


class ContentContainsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "keep-alpha"},
                {
                    "persona": "XuLan",
                    "phase": "Blind",
                    "content": "keep-Alpha",
                },
                {
                    "persona": "chengli",
                    "phase": "collision",
                    "content": "drop-beta",
                },
                {
                    "persona": "wenzheng",
                    "phase": "resolution",
                    "content": "keep-gamma",
                },
                {"persona": "xulan", "phase": "blind", "content": 123},
                {"persona": "xulan", "phase": "blind"},
                {"persona": "xulan", "phase": "blind", "content": None},
                {"persona": "xulan", "phase": "blind", "content": ""},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_match_no_match_all_formats_case_sensitive_and_content_only(self):
        data = self._data()
        md = fetch_report.render_report(data, content_contains=["alpha"])
        self.assertEqual(md.count("### "), 1)
        self.assertIn("keep-alpha", md)
        self.assertNotIn("keep-Alpha", md)
        self.assertNotIn("drop-beta", md)

        txt = fetch_report.render_report_text(data, content_contains=["alpha"])
        self.assertIn("keep-alpha", txt)
        self.assertNotIn("keep-Alpha", txt)

        html = fetch_report.render_report_html(
            data, content_contains=["alpha"]
        )
        self.assertEqual(html.count('<section class="discussion">'), 1)
        self.assertIn("keep-alpha", html)
        self.assertNotIn("keep-Alpha", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, content_contains=["alpha"])
        )
        self.assertEqual(self._contents(parsed), ["keep-alpha"])
        self.assertEqual(parsed["content_contains"], ["alpha"])
        self.assertNotIn("exclude_content_contains", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(data, content_contains=["Alpha"])
        )
        self.assertEqual(self._contents(parsed), ["keep-Alpha"])

        for term in ("xulan", "blind", "missing"):
            with self.subTest(term=term):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        data, content_contains=[term]
                    )
                )
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(self._contents(parsed), [])

    def test_repeat_or_exclude_any_and_both_combined(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_contains=["alpha", "Alpha", "gamma"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["keep-alpha", "keep-Alpha", "keep-gamma"],
        )
        self.assertEqual(
            parsed["content_contains"], ["alpha", "Alpha", "gamma"]
        )

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_contains=["alpha"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            [
                "keep-Alpha",
                "drop-beta",
                "keep-gamma",
                "123",
                "",
                "",
                "",
            ],
        )
        self.assertEqual(parsed["exclude_content_contains"], ["alpha"])
        self.assertNotIn("content_contains", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_contains=["beta", "gamma"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["keep-alpha", "keep-Alpha", "123", "", "", ""],
        )

        kwargs = {
            "content_contains": ["keep"],
            "exclude_content_contains": ["beta"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(
            self._contents(parsed),
            ["keep-alpha", "keep-Alpha", "keep-gamma"],
        )
        self.assertEqual(parsed["content_contains"], ["keep"])
        self.assertEqual(parsed["exclude_content_contains"], ["beta"])

        kwargs = {
            "content_contains": ["keep"],
            "exclude_content_contains": ["alpha", "Alpha"],
            "persona_contains": ["xul"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)

        kwargs = {
            "content_contains": ["keep"],
            "exclude_content_contains": ["beta"],
            "persona_contains": ["wenz"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["keep-gamma"])

    def test_non_string_and_missing_content(self):
        data = self._data()
        for term in ("123", "None"):
            with self.subTest(term=term):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        data, content_contains=[term]
                    )
                )
                self.assertEqual(parsed["discussions_total"], 0)

        parsed = json.loads(
            fetch_report.render_report_json(data, content_contains=["keep"])
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertNotIn("123", self._contents(parsed))
        self.assertNotIn("", self._contents(parsed))

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_contains=["123", "None"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 8)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_contains=["keep"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["drop-beta", "123", "", "", ""],
        )
        self.assertEqual(parsed["discussions_total"], 5)

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "content_contains": ["a", "b", "y"],
            "exclude_content_contains": ["yy"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["content_contains"], ["a", "b", "y"])
        self.assertEqual(parsed["exclude_content_contains"], ["yy"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["content_contains"], ["a", "b", "y"])
        self.assertEqual(summary["exclude_content_contains"], ["yy"])

    def test_cli_equals_form_all_formats_and_check_echo_only_when_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "content_contains": ["keep", "gamma"],
                "exclude_content_contains": ["beta"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--content-contains=keep",
                "--content-contains",
                "gamma",
                "--exclude-content-contains=beta",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["content_contains"], ["keep", "gamma"]
            )
            self.assertEqual(
                parsed["exclude_content_contains"], ["beta"]
            )

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--content-contains=keep",
                    "--exclude-content-contains",
                    "beta",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["content_contains"], ["keep"])
            self.assertEqual(summary["exclude_content_contains"], ["beta"])
            self.assertEqual(summary["discussions_total"], 3)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--content-contains=keep",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["content_contains"], ["keep"])
            self.assertNotIn("exclude_content_contains", parsed)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--exclude-content-contains=beta",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_content_contains"], ["beta"])
            self.assertNotIn("content_contains", parsed)

    def test_unset_output_unchanged_and_no_echo(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        content_contains=None,
                        exclude_content_contains=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("content_contains", parsed)
        self.assertNotIn("exclude_content_contains", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("content_contains", summary)
        self.assertNotIn("exclude_content_contains", summary)
        self.assertEqual(summary["discussions_total"], 8)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_and_missing_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in ("--content-contains", "--exclude-content-contains"):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(flag=flag, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values_and_docs(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("content_contains", "exclude_content_contains"):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in ("content_contains", "exclude_content_contains"):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

        text = fetch_report.USAGE
        self.assertIn("--content-contains TEXT", text)
        self.assertIn("--content-contains=TEXT", text)
        self.assertIn("--exclude-content-contains TEXT", text)
        self.assertIn("--exclude-content-contains=TEXT", text)
        self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--content-contains TEXT", readme)
        self.assertIn("--content-contains=TEXT", readme)
        self.assertIn("--exclude-content-contains TEXT", readme)
        self.assertIn("--exclude-content-contains=TEXT", readme)
        self.assertIn("content_contains", readme)
        self.assertIn("exclude_content_contains", readme)


class ContentStartsWithEndsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "alpha-one",
                },
                {
                    "persona": "XuLan",
                    "phase": "Blind",
                    "content": "Alpha-two",
                },
                {
                    "persona": "chengli",
                    "phase": "collision",
                    "content": "beta-alpha",
                },
                {
                    "persona": "wenzheng",
                    "phase": "resolution",
                    "content": "gamma-one",
                },
                {"persona": "xulan", "phase": "blind", "content": 123},
                {"persona": "xulan", "phase": "blind"},
                {"persona": "xulan", "phase": "blind", "content": None},
                {"persona": "xulan", "phase": "blind", "content": ""},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_prefix_and_suffix_match_all_formats_case_sensitive(self):
        data = self._data()
        kwargs = {
            "content_starts_with": ["alpha"],
            "content_ends_with": ["one"],
        }
        md = fetch_report.render_report(data, **kwargs)
        self.assertEqual(md.count("### "), 1)
        self.assertIn("alpha-one", md)
        self.assertNotIn("Alpha-two", md)
        self.assertNotIn("beta-alpha", md)
        self.assertNotIn("gamma-one", md)

        txt = fetch_report.render_report_text(data, **kwargs)
        self.assertIn("alpha-one", txt)
        self.assertNotIn("gamma-one", txt)
        html = fetch_report.render_report_html(data, **kwargs)
        self.assertEqual(html.count('<section class="discussion">'), 1)
        self.assertIn("alpha-one", html)
        self.assertNotIn("gamma-one", html)

        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["alpha-one"])
        self.assertEqual(parsed["content_starts_with"], ["alpha"])
        self.assertEqual(parsed["content_ends_with"], ["one"])
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertNotIn("content_contains", parsed)
        self.assertNotIn("exclude_content_contains", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_starts_with=["Alpha"]
            )
        )
        self.assertEqual(self._contents(parsed), ["Alpha-two"])
        parsed = json.loads(
            fetch_report.render_report_json(data, content_ends_with=["alpha"])
        )
        self.assertEqual(self._contents(parsed), ["beta-alpha"])
        for kwargs in (
            {"content_starts_with": ["ALPHA"]},
            {"content_starts_with": ["one"]},
            {"content_ends_with": ["ONE"]},
            {"content_ends_with": ["one-x"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)

    def test_repeat_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_starts_with=["alpha", "gamma"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["alpha-one", "gamma-one"]
        )
        self.assertEqual(
            parsed["content_starts_with"], ["alpha", "gamma"]
        )
        self.assertNotIn("content_ends_with", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_ends_with=["two", "one"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["alpha-one", "Alpha-two", "gamma-one"],
        )
        self.assertNotIn("content_starts_with", parsed)

        kwargs = {
            "content_starts_with": ["alpha", "gamma"],
            "content_ends_with": ["one"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(
            self._contents(parsed), ["alpha-one", "gamma-one"]
        )
        kwargs["content_ends_with"] = ["two"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)

    def test_combines_with_existing_filters(self):
        data = self._data()
        kwargs = {
            "content_starts_with": ["alpha", "gamma"],
            "content_ends_with": ["one"],
            "persona": ["xulan"],
            "phase_contains": ["ind"],
            "search": ["one"],
            "exclude_content_contains": ["gamma"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["alpha-one"])
        self.assertEqual(parsed["discussions_total"], 1)
        kwargs["content_contains"] = ["gamma"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)

    def test_non_string_and_missing_content_never_match(self):
        data = self._data()
        for kwargs in (
            {"content_starts_with": ["23"]},
            {"content_ends_with": ["23"]},
            {"content_starts_with": ["1"]},
            {"content_ends_with": ["3"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_starts_with=["al"]
            )
        )
        self.assertEqual(self._contents(parsed), ["alpha-one"])
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_ends_with=["e"]
            )
        )
        self.assertEqual(
            self._contents(parsed), ["alpha-one", "gamma-one"]
        )

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {
                    "persona": "chengli",
                    "phase": "blind",
                    "content": "zzz",
                },
                {
                    "persona": "xulan",
                    "phase": "collision",
                    "content": "yy",
                },
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "content_starts_with": ["a", "b", "y"],
            "content_ends_with": ["a", "b", "y"],
            "exclude_content_contains": ["yy"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["content_starts_with"], ["a", "b", "y"])
        self.assertEqual(parsed["content_ends_with"], ["a", "b", "y"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertIn("a", report)
        self.assertNotIn("bb", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertIn("a", out)
            self.assertNotIn("bb", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["content_starts_with"], ["a", "b", "y"])
        self.assertEqual(summary["content_ends_with"], ["a", "b", "y"])

    def test_cli_equals_form_all_formats_and_check_echo_only_when_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "content_starts_with": ["alpha", "gamma"],
                "content_ends_with": ["one", "two"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--content-starts-with=alpha",
                "--content-starts-with",
                "gamma",
                "--content-ends-with=one",
                "--content-ends-with",
                "two",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["content_starts_with"], ["alpha", "gamma"]
            )
            self.assertEqual(
                parsed["content_ends_with"], ["one", "two"]
            )

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--content-starts-with=alpha",
                    "--content-ends-with",
                    "one",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["content_starts_with"], ["alpha"])
            self.assertEqual(summary["content_ends_with"], ["one"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--content-starts-with=alpha",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["content_starts_with"], ["alpha"])
            self.assertNotIn("content_ends_with", parsed)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--content-ends-with=alpha",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["content_ends_with"], ["alpha"])
            self.assertNotIn("content_starts_with", parsed)

    def test_unset_output_unchanged_and_no_echo(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        content_starts_with=None,
                        content_ends_with=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("content_starts_with", parsed)
        self.assertNotIn("content_ends_with", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("content_starts_with", summary)
        self.assertNotIn("content_ends_with", summary)
        self.assertEqual(summary["discussions_total"], 8)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_and_missing_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in ("--content-starts-with", "--content-ends-with"):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(flag=flag, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values_and_docs(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("content_starts_with", "content_ends_with"):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in ("content_starts_with", "content_ends_with"):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

        text = fetch_report.USAGE
        self.assertIn("--content-starts-with TEXT", text)
        self.assertIn("--content-starts-with=TEXT", text)
        self.assertIn("--content-ends-with TEXT", text)
        self.assertIn("--content-ends-with=TEXT", text)
        self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--content-starts-with TEXT", readme)
        self.assertIn("--content-starts-with=TEXT", readme)
        self.assertIn("--content-ends-with TEXT", readme)
        self.assertIn("--content-ends-with=TEXT", readme)
        self.assertIn("content_starts_with", readme)
        self.assertIn("content_ends_with", readme)


class ExcludeContentStartsWithEndsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "alpha-one",
                },
                {
                    "persona": "XuLan",
                    "phase": "Blind",
                    "content": "Alpha-two",
                },
                {
                    "persona": "chengli",
                    "phase": "collision",
                    "content": "beta-alpha",
                },
                {
                    "persona": "wenzheng",
                    "phase": "resolution",
                    "content": "gamma-one",
                },
                {"persona": "xulan", "phase": "blind", "content": 123},
                {"persona": "xulan", "phase": "blind"},
                {"persona": "xulan", "phase": "blind", "content": None},
                {"persona": "xulan", "phase": "blind", "content": ""},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_prefix_and_suffix_exclusion_all_formats_case_sensitive(self):
        data = self._data()
        kwargs = {
            "exclude_content_starts_with": ["alpha"],
            "exclude_content_ends_with": ["alpha"],
        }
        md = fetch_report.render_report(data, **kwargs)
        self.assertNotIn("alpha-one", md)
        self.assertNotIn("beta-alpha", md)
        self.assertIn("Alpha-two", md)
        self.assertIn("gamma-one", md)

        txt = fetch_report.render_report_text(data, **kwargs)
        self.assertNotIn("alpha-one", txt)
        self.assertNotIn("beta-alpha", txt)
        self.assertIn("Alpha-two", txt)
        self.assertIn("gamma-one", txt)
        html = fetch_report.render_report_html(data, **kwargs)
        self.assertEqual(html.count('<section class="discussion">'), 6)
        self.assertNotIn("alpha-one", html)
        self.assertNotIn("beta-alpha", html)
        self.assertIn("gamma-one", html)

        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(
            self._contents(parsed),
            ["Alpha-two", "gamma-one", "123", "", "", ""],
        )
        self.assertEqual(
            parsed["exclude_content_starts_with"], ["alpha"]
        )
        self.assertEqual(parsed["exclude_content_ends_with"], ["alpha"])
        self.assertEqual(parsed["discussions_total"], 6)
        self.assertNotIn("content_starts_with", parsed)
        self.assertNotIn("content_ends_with", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_starts_with=["Alpha"]
            )
        )
        self.assertNotIn("Alpha-two", self._contents(parsed))
        self.assertIn("alpha-one", self._contents(parsed))
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_ends_with=["one"]
            )
        )
        self.assertNotIn("alpha-one", self._contents(parsed))
        self.assertNotIn("gamma-one", self._contents(parsed))
        self.assertIn("beta-alpha", self._contents(parsed))
        for kwargs in (
            {"exclude_content_starts_with": ["ALPHA"]},
            {"exclude_content_starts_with": ["one"]},
            {"exclude_content_ends_with": ["ONE"]},
            {"exclude_content_ends_with": ["alpha-x"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 8)

    def test_repeat_or_within_and_across_dimensions(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_starts_with=["alpha", "beta"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["Alpha-two", "gamma-one", "123", "", "", ""],
        )
        self.assertEqual(
            parsed["exclude_content_starts_with"], ["alpha", "beta"]
        )
        self.assertNotIn("exclude_content_ends_with", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_ends_with=["two", "one"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["beta-alpha", "123", "", "", ""],
        )
        self.assertNotIn("exclude_content_starts_with", parsed)

        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_content_starts_with=["alpha", "beta"],
                exclude_content_ends_with=["two"],
            )
        )
        self.assertEqual(
            self._contents(parsed), ["gamma-one", "123", "", "", ""]
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_content_starts_with=["gamma"],
                exclude_content_ends_with=["alpha"],
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["alpha-one", "Alpha-two", "123", "", "", ""],
        )

    def test_combines_with_existing_filters(self):
        data = self._data()
        kwargs = {
            "exclude_content_starts_with": ["gamma"],
            "exclude_content_ends_with": ["alpha"],
            "persona_contains": ["xulan"],
            "search": ["-"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["alpha-one"])
        self.assertEqual(parsed["discussions_total"], 1)
        kwargs["exclude_content_contains"] = ["one"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                content_starts_with=["alpha"],
                exclude_content_starts_with=["alpha"],
            )
        )
        self.assertEqual(parsed["discussions_total"], 0)

    def test_missing_and_non_string_content_never_excluded(self):
        data = self._data()
        for kwargs in (
            {"exclude_content_starts_with": ["23"]},
            {"exclude_content_ends_with": ["23"]},
            {"exclude_content_starts_with": ["1"]},
            {"exclude_content_ends_with": ["3"]},
            {"exclude_content_starts_with": ["None"]},
            {"exclude_content_ends_with": ["None"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 8)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_starts_with=["al"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 7)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_ends_with=["e"]
            )
        )
        self.assertEqual(parsed["discussions_total"], 6)

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {
                    "persona": "chengli",
                    "phase": "blind",
                    "content": "zzz",
                },
                {
                    "persona": "xulan",
                    "phase": "collision",
                    "content": "yy",
                },
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "exclude_content_starts_with": ["z"],
            "exclude_content_ends_with": ["y"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["a"])
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["exclude_content_starts_with"], ["z"])
        self.assertEqual(parsed["exclude_content_ends_with"], ["y"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertNotIn("zzz", report)
        self.assertNotIn("yy", report)
        self.assertIn("（另有 1 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertNotIn("zzz", out)
            self.assertNotIn("yy", out)
            self.assertIn("（另有 1 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 2)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["exclude_content_starts_with"], ["z"])
        self.assertEqual(summary["exclude_content_ends_with"], ["y"])

    def test_cli_equals_form_all_formats_and_check_echo_only_when_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "exclude_content_starts_with": ["alpha", "gamma"],
                "exclude_content_ends_with": ["two", "alpha"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--exclude-content-starts-with=alpha",
                "--exclude-content-starts-with",
                "gamma",
                "--exclude-content-ends-with=two",
                "--exclude-content-ends-with",
                "alpha",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(
                parsed["exclude_content_starts_with"], ["alpha", "gamma"]
            )
            self.assertEqual(
                parsed["exclude_content_ends_with"], ["two", "alpha"]
            )

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--exclude-content-starts-with=alpha",
                    "--exclude-content-ends-with",
                    "one",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(
                summary["exclude_content_starts_with"], ["alpha"]
            )
            self.assertEqual(
                summary["exclude_content_ends_with"], ["one"]
            )
            self.assertEqual(summary["discussions_total"], 6)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--exclude-content-starts-with=alpha",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(
                parsed["exclude_content_starts_with"], ["alpha"]
            )
            self.assertNotIn("exclude_content_ends_with", parsed)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--exclude-content-ends-with=alpha",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_content_ends_with"], ["alpha"])
            self.assertNotIn("exclude_content_starts_with", parsed)

    def test_unset_output_unchanged_and_no_echo(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        exclude_content_starts_with=None,
                        exclude_content_ends_with=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("exclude_content_starts_with", parsed)
        self.assertNotIn("exclude_content_ends_with", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("exclude_content_starts_with", summary)
        self.assertNotIn("exclude_content_ends_with", summary)
        self.assertEqual(summary["discussions_total"], 8)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_and_missing_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in (
                "--exclude-content-starts-with",
                "--exclude-content-ends-with",
            ):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(flag=flag, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values_and_docs(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in (
                "exclude_content_starts_with",
                "exclude_content_ends_with",
            ):
                for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in (
            "exclude_content_starts_with",
            "exclude_content_ends_with",
        ):
            for bad in ("xul", [], [""], [1], [None], 5, {"xul"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

        text = fetch_report.USAGE
        self.assertIn("--exclude-content-starts-with TEXT", text)
        self.assertIn("--exclude-content-starts-with=TEXT", text)
        self.assertIn("--exclude-content-ends-with TEXT", text)
        self.assertIn("--exclude-content-ends-with=TEXT", text)
        self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--exclude-content-starts-with TEXT", readme)
        self.assertIn("--exclude-content-starts-with=TEXT", readme)
        self.assertIn("--exclude-content-ends-with TEXT", readme)
        self.assertIn("--exclude-content-ends-with=TEXT", readme)
        self.assertIn("exclude_content_starts_with", readme)
        self.assertIn("exclude_content_ends_with", readme)


class ContentExactFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "alpha"},
                {
                    "persona": "XuLan",
                    "phase": "Blind",
                    "content": "Alpha",
                },
                {
                    "persona": "chengli",
                    "phase": "collision",
                    "content": "beta",
                },
                {
                    "persona": "wenzheng",
                    "phase": "resolution",
                    "content": "alpha-suffix",
                },
                {
                    "persona": "xulan",
                    "phase": "blind",
                    "content": "sub-alpha",
                },
                {"persona": "xulan", "phase": "blind", "content": 123},
                {"persona": "xulan", "phase": "blind"},
                {"persona": "xulan", "phase": "blind", "content": None},
                {"persona": "xulan", "phase": "blind", "content": ""},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8"
        )
        return path

    def _contents(self, parsed):
        return [d["content"] for d in parsed["discussions"]]

    def test_exact_match_only_all_formats_case_sensitive(self):
        data = self._data()
        md = fetch_report.render_report(data, content=["alpha"])
        self.assertEqual(md.count("### "), 1)
        self.assertIn("alpha", md)
        self.assertNotIn("Alpha", md)
        self.assertNotIn("alpha-suffix", md)
        self.assertNotIn("sub-alpha", md)
        self.assertNotIn("beta", md)

        txt = fetch_report.render_report_text(data, content=["alpha"])
        self.assertEqual(txt.count("alpha"), 1)
        self.assertNotIn("Alpha", txt)
        self.assertNotIn("alpha-suffix", txt)
        self.assertNotIn("sub-alpha", txt)

        html = fetch_report.render_report_html(data, content=["alpha"])
        self.assertEqual(html.count('<section class="discussion">'), 1)
        self.assertIn(">alpha<", html)
        self.assertNotIn("Alpha", html)
        self.assertNotIn("alpha-suffix", html)

        parsed = json.loads(
            fetch_report.render_report_json(data, content=["alpha"])
        )
        self.assertEqual(self._contents(parsed), ["alpha"])
        self.assertEqual(parsed["content"], ["alpha"])
        self.assertNotIn("exclude_content", parsed)
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 1)

        parsed = json.loads(
            fetch_report.render_report_json(data, content=["Alpha"])
        )
        self.assertEqual(self._contents(parsed), ["Alpha"])
        for term in ("alph", "alpha-", "-alpha", "ALPHA"):
            with self.subTest(term=term):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        data, content=[term]
                    )
                )
                self.assertEqual(parsed["discussions_total"], 0)
                self.assertEqual(parsed["discussions"], [])

    def test_repeat_or_across_dimensions_and_existing_filters(self):
        data = self._data()
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content=["alpha", "beta"]
            )
        )
        self.assertEqual(self._contents(parsed), ["alpha", "beta"])
        self.assertEqual(parsed["content"], ["alpha", "beta"])
        self.assertNotIn("exclude_content", parsed)

        kwargs = {
            "content": ["alpha", "beta"],
            "persona": ["xulan", "chengli"],
            "phase": ["blind", "collision"],
            "content_contains": ["et"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["beta"])
        self.assertEqual(parsed["discussions_total"], 1)
        kwargs["content_contains"] = ["alfa"]
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)

        kwargs = {
            "content": ["alpha", "beta"],
            "phase": ["blind"],
            "content_contains": ["sub"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(parsed["discussions_total"], 0)

    def test_missing_and_non_string_content_never_match(self):
        data = self._data()
        for term in ("123", "None", ""):
            if term == "":
                continue
            with self.subTest(term=term):
                parsed = json.loads(
                    fetch_report.render_report_json(
                        data, content=[term]
                    )
                )
                self.assertEqual(parsed["discussions_total"], 0)
        self.assertEqual(data["discussions"][5]["content"], 123)
        parsed = json.loads(
            fetch_report.render_report_json(data, content=["beta"])
        )
        self.assertEqual(parsed["discussions_total"], 1)

    def test_applied_before_dedupe_sort_reverse_offset_and_max(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "xulan", "phase": "blind", "content": "bb"},
                {"persona": "chengli", "phase": "blind", "content": "zzz"},
                {"persona": "xulan", "phase": "collision", "content": "yy"},
                {"persona": "xulan", "phase": "blind", "content": "a"},
            ],
        }
        kwargs = {
            "content": ["a", "bb", "yy", "zzz"],
            "exclude_content": ["zzz"],
            "dedupe_discussions": True,
            "sort_discussions": "content-length",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["bb"])
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(parsed["content"], ["a", "bb", "yy", "zzz"])
        self.assertEqual(parsed["exclude_content"], ["zzz"])

        report = fetch_report.render_report(data, **kwargs)
        self.assertNotIn("zzz", report)
        self.assertNotIn("yy", report)
        self.assertIn("（另有 2 条记录未渲染）", report)
        for render in (
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            out = render(data, **kwargs)
            self.assertNotIn("zzz", out)
            self.assertNotIn("yy", out)
            self.assertIn("（另有 2 条记录未渲染）", out)

        summary = fetch_report.summarize_report(data, report, **kwargs)
        self.assertEqual(summary["discussions_total"], 3)
        self.assertEqual(summary["discussions_rendered"], 1)
        self.assertEqual(summary["content"], ["a", "bb", "yy", "zzz"])
        self.assertEqual(summary["exclude_content"], ["zzz"])

    def test_cli_equals_form_all_formats_and_check_echo_only_when_set(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            kwargs = {
                "content": ["alpha", "beta"],
                "exclude_content": ["beta"],
            }
            expected = {
                "md": fetch_report.render_report(data, **kwargs),
                "txt": fetch_report.render_report_text(data, **kwargs),
                "html": fetch_report.render_report_html(data, **kwargs),
                "json": fetch_report.render_report_json(data, **kwargs),
            }
            args = [
                "--input-json",
                str(path),
                "--stdout",
                "--content=alpha",
                "--content",
                "beta",
                "--exclude-content=beta",
            ]
            for fmt, exp in expected.items():
                with self.subTest(fmt=fmt):
                    rc, stdout, stderr, _ = self._run(
                        args + ["--format", fmt], td
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertEqual(stdout, exp.rstrip("\n") + "\n")

            parsed = json.loads(expected["json"])
            self.assertEqual(parsed["content"], ["alpha", "beta"])
            self.assertEqual(parsed["exclude_content"], ["beta"])
            self.assertEqual(self._contents(parsed), ["alpha"])

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--content",
                    "alpha",
                    "--exclude-content=beta",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["content"], ["alpha"])
            self.assertEqual(summary["exclude_content"], ["beta"])
            self.assertEqual(summary["discussions_total"], 1)
            self.assertFalse((Path(td) / "report.md").exists())

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--content=alpha",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["content"], ["alpha"])
            self.assertNotIn("exclude_content", parsed)

            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format=json",
                    "--stdout",
                    "--exclude-content=alpha",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_content"], ["alpha"])
            self.assertNotIn("content", parsed)

    def test_exclude_behavior_exact_only_missing_kept(self):
        data = self._data()
        md = fetch_report.render_report(data, exclude_content=["alpha"])
        self.assertNotIn("\nalpha\n", md)
        self.assertIn("Alpha", md)
        self.assertIn("alpha-suffix", md)
        self.assertIn("sub-alpha", md)
        self.assertIn("beta", md)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content=["alpha"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            [
                "Alpha",
                "beta",
                "alpha-suffix",
                "sub-alpha",
                "123",
                "",
                "",
                "",
            ],
        )
        self.assertEqual(parsed["exclude_content"], ["alpha"])
        self.assertNotIn("content", parsed)
        self.assertEqual(parsed["discussions_total"], 8)

        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_content=["alpha", "beta"]
            )
        )
        self.assertEqual(
            self._contents(parsed),
            ["Alpha", "alpha-suffix", "sub-alpha", "123", "", "", ""],
        )
        for kwargs in (
            {"exclude_content": ["123"]},
            {"exclude_content": ["None"]},
        ):
            with self.subTest(kwargs=kwargs):
                parsed = json.loads(
                    fetch_report.render_report_json(data, **kwargs)
                )
                self.assertEqual(parsed["discussions_total"], 9)

        kwargs = {
            "content": ["alpha", "beta"],
            "exclude_content": ["beta"],
            "persona": ["xulan"],
            "content_contains": ["alp"],
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kwargs))
        self.assertEqual(self._contents(parsed), ["alpha"])

    def test_unset_output_unchanged_and_no_echo(self):
        data = self._data()
        for render in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            with self.subTest(render=render.__name__):
                self.assertEqual(
                    render(data),
                    render(
                        data,
                        content=None,
                        exclude_content=None,
                    ),
                )
        parsed = json.loads(fetch_report.render_report_json(data))
        self.assertNotIn("content", parsed)
        self.assertNotIn("exclude_content", parsed)
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("content", summary)
        self.assertNotIn("exclude_content", summary)
        self.assertEqual(summary["discussions_total"], 9)

        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--check"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(json.loads(stdout), summary)
            rc, stdout, stderr, _ = self._run(
                ["--input-json", str(path), "--format=json", "--stdout"], td
            )
            self.assertEqual(rc, 0, stderr)
            self.assertEqual(
                stdout,
                fetch_report.render_report_json(data).rstrip("\n") + "\n",
            )

    def test_empty_and_missing_values_error_naming_flag(self):
        data = self._data()
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for flag in ("--content", "--exclude-content"):
                cases = [
                    [flag],
                    [flag, ""],
                    [flag + "="],
                    [flag, "--toc"],
                ]
                for extra in cases:
                    with self.subTest(flag=flag, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            ["--input-json", str(path), *extra], td
                        )
                        self.assertEqual(rc, 1)
                        self.assertEqual(stdout, "")
                        lines = stderr.splitlines()
                        self.assertTrue(lines[0].startswith("error: "))
                        self.assertIn(flag, lines[0])
                        self.assertIn("requires a value", lines[0])
                        self.assertIn("usage:", stderr)
                        self.assertNotIn("Traceback", stderr)
                        self.assertFalse((Path(td) / "report.md").exists())

    def test_function_layer_rejects_invalid_values_and_docs(self):
        data = self._data()
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for name in ("content", "exclude_content"):
                for bad in ("alpha", [], [""], [1], [None], 5, {"alpha"}):
                    with self.subTest(fn=fn.__name__, name=name, bad=bad):
                        with self.assertRaises(ValueError):
                            fn(data, **{name: bad})
        report = fetch_report.render_report(data)
        for name in ("content", "exclude_content"):
            for bad in ("alpha", [], [""], [1], [None], 5, {"alpha"}):
                with self.subTest(fn="summarize_report", name=name, bad=bad):
                    with self.assertRaises(ValueError):
                        fetch_report.summarize_report(
                            data, report, **{name: bad}
                        )

        text = fetch_report.USAGE
        self.assertIn("--content TEXT", text)
        self.assertIn("--content=TEXT", text)
        self.assertIn("--exclude-content TEXT", text)
        self.assertIn("--exclude-content=TEXT", text)
        self.assertIn("case-sensitive", text)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("--content TEXT", readme)
        self.assertIn("--content=TEXT", readme)
        self.assertIn("--exclude-content TEXT", readme)
        self.assertIn("--exclude-content=TEXT", readme)
        self.assertIn("`content`", readme)
        self.assertIn("`exclude_content`", readme)


class SearchLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "aa", "phase": "bbb", "content": "cccc"},
                {"id": 1, "persona": "ddddd", "phase": "ee", "content": "fff"},
                {"id": 2, "persona": "gggg", "phase": "hhhhh", "content": "i"},
                {"id": 3, "persona": "", "phase": "jj", "content": ""},
                {"id": 4, "persona": "kkk", "phase": "llll", "content": "mmmmm"},
                {"id": 5, "persona": "nn", "phase": "o", "content": "pp"},
                {"id": 6, "phase": "qqq"},
                {"id": 7, "persona": 123, "phase": None, "content": "rrrr"},
                {"id": 8, "persona": None, "phase": 123, "content": 456},
                {"id": 9, "persona": "ss", "phase": None, "content": 123},
                {
                    "id": 10,
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v  v  v",
                },
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_any_field_match_or_within_dimension_and_zero(self):
        data = self._data()
        self.assertEqual(self._ids(data, search_length=[2]), [0, 1, 3, 5, 9])
        self.assertEqual(
            self._ids(data, search_length=[3]), [0, 1, 4, 6, 10]
        )
        self.assertEqual(
            self._ids(data, search_length=[4]), [0, 2, 4, 7, 10]
        )
        self.assertEqual(self._ids(data, search_length=[5]), [1, 2, 4])
        self.assertEqual(self._ids(data, search_length=[1]), [2, 5])
        self.assertEqual(self._ids(data, search_length=[0]), [3])
        self.assertEqual(self._ids(data, search_length=[7]), [10])
        self.assertEqual(self._ids(data, search_length=[6]), [])
        self.assertEqual(
            self._ids(data, search_length=[0, 5, 7]), [1, 2, 3, 4, 10]
        )
        self.assertEqual(
            self._ids(data, search_length=[2, 5]), [0, 1, 2, 3, 4, 5, 9]
        )
        self.assertEqual(
            self._ids(data, search_length=[2, 2]),
            self._ids(data, search_length=[2]),
        )
        parsed = json.loads(
            fetch_report.render_report_json(data, search_length=[0, 5, 0])
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["search_length"], [0, 5, 0])
        md = fetch_report.render_report(data, search_length=[0])
        self.assertIn("###  · jj", md)
        self.assertNotIn("### aa", md)
        txt = fetch_report.render_report_text(data, search_length=[5])
        self.assertIn("ddddd · ee", txt)
        self.assertNotIn("aaa", txt)
        html = fetch_report.render_report_html(data, search_length=[1])
        self.assertIn("<h3>gggg · hhhhh</h3>", html)
        self.assertNotIn("aa · bbb", html)

    def test_missing_non_string_and_raw_length_scaling(self):
        data = self._data()
        self.assertEqual(self._ids(data, search_length=[0]), [3])
        self.assertNotIn(8, self._ids(data, search_length=[0]))
        for n in (0, 1, 2, 3, 4, 5, 7):
            self.assertNotIn(8, self._ids(data, search_length=[n]))
        raw = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v  v  v",
                },
                {"persona": "tt", "phase": "u u", "content": "v v v"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                raw, search_length=[4, 7], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            parsed["discussions"][0],
            {
                "persona": "t t",
                "phase": "u u",
                "content": "v…（已截断）",
            },
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                raw, search_length=[2, 5], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions"][0]["persona"], "tt")
        parsed = json.loads(
            fetch_report.render_report_json(raw, search_length=[3])
        )
        self.assertEqual(parsed["discussions_total"], 2)

    def test_combined_with_other_filters_dedupe_sort_offset_and_cap(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                search_length=[4],
                phase_contains=["l"],
            ),
            [4],
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[3],
                persona_starts_with=["k"],
            ),
            [4],
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[2],
                content_length=[2],
            ),
            [5],
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[2],
                exclude_phase=["jj"],
            ),
            [0, 1, 5, 9],
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[3],
                exclude_search_length=[5],
            ),
            [0, 6, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[2, 3],
                exclude_search_length=[3],
            ),
            [3, 5, 9],
        )
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pb", "phase": "y", "content": "food"},
                {"persona": "pc", "phase": "y", "content": "abc"},
                {"persona": "pd", "phase": "z", "content": "xy"},
                {"persona": "pe", "phase": "z", "content": "cat"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                search_length=[3],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pc"]
        )
        self.assertEqual(parsed["search_length"], [3])
        md = fetch_report.render_report(
            data,
            search_length=[3],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pc", md)
        self.assertNotIn("### pa", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_formats_check_and_unset_byte_identical(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        self.assertNotIn("search_length", parsed)
        self.assertNotIn("exclude_search_length", parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data, search_length=None, exclude_search_length=None
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(data, search_length=None, exclude_search_length=None),
            )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("search_length", summary)
        self.assertNotIn("exclude_search_length", summary)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    search_length=[2],
                    exclude_search_length=[0],
                )
                flags = (
                    [
                        "--search-length",
                        "2",
                        "--exclude-search-length",
                        "0",
                    ],
                    ["--search-length=2", "--exclude-search-length=0"],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(summary["discussions_total"], 4)
                self.assertEqual(summary["discussions_rendered"], 4)
                self.assertEqual(summary["search_length"], [2])
                self.assertEqual(summary["exclude_search_length"], [0])
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("search_length", summary)
            self.assertNotIn("exclude_search_length", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--search-length",
                    "0",
                    "--search-length=5",
                    "--search-length",
                    "0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_length"], [0, 5, 0])
            self.assertEqual(summary["discussions_total"], 4)
            self.assertNotIn("exclude_search_length", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--exclude-search-length",
                    "2",
                    "--exclude-search-length=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["exclude_search_length"], [2, 5])
            self.assertEqual(parsed["discussions_total"], 4)
            self.assertNotIn("search_length", parsed)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--search-length=3",
                    "--exclude-search-length=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_length"], [3])
            self.assertEqual(summary["exclude_search_length"], [5])
            self.assertEqual(summary["discussions_total"], 3)
            self.assertFalse((Path(td) / "report.json").exists())

    def test_invalid_cli_and_function_values(self):
        data = self._data()
        cases = []
        for flag in ("--search-length", "--exclude-search-length"):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn(extra[0].split("=", 1)[0], lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--search-length", "1", "--search-length=2"],
                ["--exclude-search-length=0", "--exclude-search-length", "100000"],
            ):
                with self.subTest(valid_repeat=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--check",
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertTrue(json.loads(stdout)["ok"])
        report = fetch_report.render_report(data)
        invalid = (
            {"search_length": -1},
            {"exclude_search_length": 100001},
            {"search_length": "2"},
            {"exclude_search_length": 2},
            {"search_length": []},
            {"exclude_search_length": [True]},
            {"search_length": [2.0]},
            {"exclude_search_length": [2, -1]},
            {"search_length": [2, 100001]},
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_search_length_filters(self):
        for flag in ("--search-length", "--exclude-search-length"):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--search-length",
            "--exclude-search-length",
            "search_length",
            "exclude_search_length",
        ):
            self.assertIn(name, readme)


class ExcludeSearchLengthFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run
    _data = SearchLengthFilterTests._data
    _input = SearchLengthFilterTests._input
    _ids = SearchLengthFilterTests._ids

    def test_exclude_across_fields_any_match_and_non_matching_kept(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_search_length=[2]),
            [2, 4, 6, 7, 8, 10],
        )
        self.assertEqual(
            self._ids(data, exclude_search_length=[3]),
            [2, 3, 5, 7, 8, 9],
        )
        self.assertEqual(
            self._ids(data, exclude_search_length=[5]),
            [0, 3, 5, 6, 7, 8, 9, 10],
        )
        self.assertEqual(
            self._ids(data, exclude_search_length=[6]),
            [0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10],
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_search_length=[2]
            )
        )
        self.assertEqual(parsed["discussions_total"], 6)
        self.assertEqual(parsed["exclude_search_length"], [2])
        md = fetch_report.render_report(data, exclude_search_length=[2])
        self.assertIn("### gggg", md)
        self.assertNotIn("### aa", md)
        txt = fetch_report.render_report_text(
            data, exclude_search_length=[3]
        )
        self.assertIn("gggg · hhhhh", txt)
        self.assertNotIn("aa · bbb", txt)
        html = fetch_report.render_report_html(
            data, exclude_search_length=[5]
        )
        self.assertIn("<h3>aa · bbb</h3>", html)
        self.assertNotIn("gggg · hhhhh", html)

    def test_length_zero_missing_and_non_string_fields_kept(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_search_length=[0]),
            [0, 1, 2, 4, 5, 6, 7, 8, 9, 10],
        )
        ids_zero = self._ids(data, exclude_search_length=[0])
        self.assertIn(8, ids_zero)
        self.assertNotIn(3, ids_zero)
        ids_two = self._ids(data, exclude_search_length=[2])
        self.assertIn(8, ids_two)
        self.assertIn(6, ids_two)
        self.assertIn(7, ids_two)
        ids_three = self._ids(data, exclude_search_length=[3])
        self.assertIn(8, ids_three)
        self.assertIn(7, ids_three)
        self.assertNotIn(6, ids_three)
        self.assertEqual(
            self._ids(
                data,
                search_length=[0, 4],
                exclude_search_length=[0],
            ),
            [0, 2, 4, 7, 10],
        )

    def test_repeatable_or_combines_with_search_length_and_other_filters(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_search_length=[2, 5]),
            [6, 7, 8, 10],
        )
        self.assertEqual(
            self._ids(data, exclude_search_length=[2, 2]),
            self._ids(data, exclude_search_length=[2]),
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[3],
                exclude_search_length=[5],
            ),
            [0, 6, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                search_length=[2, 3],
                exclude_search_length=[3],
            ),
            [3, 5, 9],
        )
        self.assertEqual(
            self._ids(
                data,
                exclude_search_length=[5],
                phase=["bbb", "kkk"],
            ),
            [0],
        )
        self.assertEqual(
            self._ids(
                data,
                exclude_search_length=[3],
                phase=["hhh", "zzz"],
            ),
            [],
        )
        self.assertEqual(
            self._ids(
                data,
                exclude_search_length=[2],
                persona_contains=["gg"],
            ),
            [2],
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_search_length=[2, 5, 2]
            )
        )
        self.assertEqual(parsed["exclude_search_length"], [2, 5, 2])
        self.assertEqual(parsed["discussions_total"], 4)

    def test_applied_before_dedupe_sort_reverse_offset_and_cap(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pb", "phase": "y", "content": "food"},
                {"persona": "pc", "phase": "y", "content": "abc"},
                {"persona": "pd", "phase": "z", "content": "xy"},
                {"persona": "pe", "phase": "z", "content": "cat"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_search_length=[4],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pd"]
        )
        self.assertEqual(parsed["exclude_search_length"], [4])
        md = fetch_report.render_report(
            data,
            exclude_search_length=[4],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pd", md)
        self.assertNotIn("### pb", md)
        self.assertNotIn("### pe", md)
        self.assertIn("（另有 3 条记录未渲染）", md)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--exclude-search-length",
                    "4",
                    "--dedupe-discussions",
                    "--sort-discussions=persona",
                    "--reverse-discussions",
                    "--discussion-offset=1",
                    "--max-discussions",
                    "1",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussions_total"], 4)
            self.assertEqual(summary["discussions_rendered"], 1)
            self.assertEqual(summary["exclude_search_length"], [4])


class SearchWordCountFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "aa", "phase": "b b", "content": "c c c"},
                {
                    "id": 1,
                    "persona": "d d d d",
                    "phase": "e e",
                    "content": "f f",
                },
                {
                    "id": 2,
                    "persona": "g g g",
                    "phase": "h h h h h",
                    "content": "i i i i",
                },
                {"id": 3, "persona": "", "phase": "", "content": ""},
                {
                    "id": 4,
                    "persona": "k k k",
                    "phase": "l l l l",
                    "content": "m m m m m",
                },
                {"id": 5, "persona": "n n", "phase": "o", "content": "p p"},
                {"id": 6, "phase": "q q q"},
                {
                    "id": 7,
                    "persona": 123,
                    "phase": None,
                    "content": "r r r r",
                },
                {"id": 8, "persona": None, "phase": 123, "content": 456},
                {"id": 9, "persona": "s s", "phase": None, "content": 123},
                {
                    "id": 10,
                    "persona": "t  t",
                    "phase": "u\nu\nv",
                    "content": "v  v  v  v",
                },
                {
                    "id": 11,
                    "persona": "   ",
                    "phase": "w",
                    "content": 789,
                },
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_any_field_match_or_within_dimension_and_zero(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, search_word_count=[0]), [3, 11]
        )
        self.assertEqual(
            self._ids(data, search_word_count=[1]), [0, 5, 11]
        )
        self.assertEqual(
            self._ids(data, search_word_count=[2]),
            [0, 1, 5, 9, 10],
        )
        self.assertEqual(
            self._ids(data, search_word_count=[3]),
            [0, 2, 4, 6, 10],
        )
        self.assertEqual(
            self._ids(data, search_word_count=[4]),
            [1, 2, 4, 7, 10],
        )
        self.assertEqual(
            self._ids(data, search_word_count=[5]), [2, 4]
        )
        self.assertEqual(self._ids(data, search_word_count=[6]), [])
        self.assertEqual(
            self._ids(data, search_word_count=[0, 5]),
            [2, 3, 4, 11],
        )
        self.assertEqual(
            self._ids(data, search_word_count=[2, 5]),
            [0, 1, 2, 4, 5, 9, 10],
        )
        self.assertEqual(
            self._ids(data, search_word_count=[2, 2]),
            self._ids(data, search_word_count=[2]),
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, search_word_count=[0, 5, 0]
            )
        )
        self.assertEqual(parsed["discussions_total"], 4)
        self.assertEqual(parsed["search_word_count"], [0, 5, 0])
        md = fetch_report.render_report(data, search_word_count=[0])
        self.assertIn("###  · ", md)
        self.assertNotIn("### aa", md)
        txt = fetch_report.render_report_text(
            data, search_word_count=[5]
        )
        self.assertIn("g g g · h h h h h", txt)
        self.assertNotIn("aa · b b", txt)
        html = fetch_report.render_report_html(
            data, search_word_count=[1]
        )
        self.assertIn("<h3>aa · b b</h3>", html)
        self.assertNotIn("g g g", html)

    def test_missing_non_string_and_whitespace_split_semantics(self):
        data = self._data()
        for n in (0, 1, 2, 3, 4, 5):
            self.assertNotIn(8, self._ids(data, search_word_count=[n]))
        self.assertNotIn(7, self._ids(data, search_word_count=[0]))
        self.assertNotIn(6, self._ids(data, search_word_count=[0]))
        self.assertNotIn(9, self._ids(data, search_word_count=[0]))
        raw = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v\tv  v",
                },
                {"persona": "tt", "phase": "u u", "content": "vv"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                raw, search_word_count=[2, 3], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(
            parsed["discussions"][0]["content"], "v…（已截断）"
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                raw, search_word_count=[1], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions"][0]["persona"], "tt")

    def test_combined_with_other_filters_dedupe_sort_offset_and_cap(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[4],
                phase_contains=["l"],
            ),
            [4],
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[3],
                persona_starts_with=["k"],
            ),
            [4],
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[2],
                content_length=[5],
            ),
            [0],
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[2],
                exclude_phase=["b b"],
            ),
            [1, 5, 9, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[4],
                exclude_search_word_count=[5],
            ),
            [1, 7, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[2, 3],
                exclude_search_word_count=[3],
            ),
            [1, 5, 9],
        )
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa aa", "phase": "x", "content": "foo bar"},
                {"persona": "pa aa", "phase": "x", "content": "foo bar"},
                {"persona": "pb bb", "phase": "y", "content": "food baz"},
                {
                    "persona": "pc cc",
                    "phase": "y",
                    "content": "abc def ghi",
                },
                {"persona": "pd dd", "phase": "z", "content": "xy ab"},
                {
                    "persona": "pe ee",
                    "phase": "z",
                    "content": "cat dog cow",
                },
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                search_word_count=[1],
                exclude_search_word_count=[3],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pb bb"]
        )
        self.assertEqual(parsed["search_word_count"], [1])
        self.assertEqual(parsed["exclude_search_word_count"], [3])
        md = fetch_report.render_report(
            data,
            search_word_count=[1],
            exclude_search_word_count=[3],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pb bb", md)
        self.assertNotIn("### pa aa", md)
        self.assertNotIn("### pc cc", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_formats_check_and_unset_byte_identical(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        self.assertNotIn("search_word_count", parsed)
        self.assertNotIn("exclude_search_word_count", parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data,
                search_word_count=None,
                exclude_search_word_count=None,
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(
                    data,
                    search_word_count=None,
                    exclude_search_word_count=None,
                ),
            )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("search_word_count", summary)
        self.assertNotIn("exclude_search_word_count", summary)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    search_word_count=[2],
                    exclude_search_word_count=[0],
                )
                flags = (
                    [
                        "--search-word-count",
                        "2",
                        "--exclude-search-word-count",
                        "0",
                    ],
                    [
                        "--search-word-count=2",
                        "--exclude-search-word-count=0",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(summary["discussions_total"], 5)
                self.assertEqual(summary["discussions_rendered"], 5)
                self.assertEqual(summary["search_word_count"], [2])
                self.assertEqual(
                    summary["exclude_search_word_count"], [0]
                )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("search_word_count", summary)
            self.assertNotIn("exclude_search_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--search-word-count",
                    "0",
                    "--search-word-count=5",
                    "--search-word-count",
                    "0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_word_count"], [0, 5, 0])
            self.assertEqual(summary["discussions_total"], 4)
            self.assertNotIn("exclude_search_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--exclude-search-word-count",
                    "2",
                    "--exclude-search-word-count=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(
                parsed["exclude_search_word_count"], [2, 5]
            )
            self.assertEqual(parsed["discussions_total"], 5)
            self.assertNotIn("search_word_count", parsed)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--search-word-count=3",
                    "--exclude-search-word-count=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["search_word_count"], [3])
            self.assertEqual(
                summary["exclude_search_word_count"], [5]
            )
            self.assertEqual(summary["discussions_total"], 3)
            self.assertFalse((Path(td) / "report.json").exists())

    def test_invalid_cli_and_function_values(self):
        data = self._data()
        cases = []
        for flag in ("--search-word-count", "--exclude-search-word-count"):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn(
                        extra[0].split("=", 1)[0], lines[0]
                    )
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--search-word-count", "1", "--search-word-count=2"],
                [
                    "--exclude-search-word-count=0",
                    "--exclude-search-word-count",
                    "100000",
                ],
            ):
                with self.subTest(valid_repeat=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--check",
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertTrue(json.loads(stdout)["ok"])
        report = fetch_report.render_report(data)
        invalid = (
            {"search_word_count": -1},
            {"exclude_search_word_count": 100001},
            {"search_word_count": "2"},
            {"exclude_search_word_count": 2},
            {"search_word_count": []},
            {"exclude_search_word_count": [True]},
            {"search_word_count": [2.0]},
            {"exclude_search_word_count": [2, -1]},
            {"search_word_count": [2, 100001]},
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_search_word_count_filters(self):
        for flag in (
            "--search-word-count",
            "--exclude-search-word-count",
        ):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("str.split()", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--search-word-count",
            "--exclude-search-word-count",
            "search_word_count",
            "exclude_search_word_count",
        ):
            self.assertIn(name, readme)


class ExcludeSearchWordCountFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run
    _data = SearchWordCountFilterTests._data
    _input = SearchWordCountFilterTests._input
    _ids = SearchWordCountFilterTests._ids

    def test_exclude_across_fields_any_match_and_non_matching_kept(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[0]),
            [0, 1, 2, 4, 5, 6, 7, 8, 9, 10],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[2]),
            [2, 3, 4, 6, 7, 8, 11],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[3]),
            [1, 3, 5, 7, 8, 9, 11],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[4]),
            [0, 3, 5, 6, 8, 9, 11],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[5]),
            [0, 1, 3, 5, 6, 7, 8, 9, 10, 11],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[6]),
            list(range(12)),
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_search_word_count=[2]
            )
        )
        self.assertEqual(parsed["discussions_total"], 7)
        self.assertEqual(parsed["exclude_search_word_count"], [2])
        md = fetch_report.render_report(
            data, exclude_search_word_count=[2]
        )
        self.assertIn("### g g g", md)
        self.assertNotIn("### aa", md)
        txt = fetch_report.render_report_text(
            data, exclude_search_word_count=[3]
        )
        self.assertIn("d d d d · e e", txt)
        self.assertNotIn("aa · b b", txt)
        html = fetch_report.render_report_html(
            data, exclude_search_word_count=[5]
        )
        self.assertIn("<h3>aa · b b</h3>", html)
        self.assertNotIn("<h3>g g g · h h h h h</h3>", html)

    def test_zero_count_missing_and_non_string_fields(self):
        data = self._data()
        ids_zero = self._ids(data, exclude_search_word_count=[0])
        self.assertIn(8, ids_zero)
        self.assertNotIn(3, ids_zero)
        self.assertNotIn(11, ids_zero)
        ids_two = self._ids(data, exclude_search_word_count=[2])
        self.assertIn(8, ids_two)
        self.assertIn(6, ids_two)
        self.assertIn(7, ids_two)
        self.assertIn(11, ids_two)
        ids_three = self._ids(data, exclude_search_word_count=[3])
        self.assertIn(8, ids_three)
        self.assertIn(7, ids_three)
        self.assertNotIn(6, ids_three)
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[0, 4],
                exclude_search_word_count=[0],
            ),
            [1, 2, 4, 7, 10],
        )

    def test_repeatable_or_combines_and_other_filters(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[2, 5]),
            [3, 6, 7, 8, 11],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[0, 5]),
            [0, 1, 5, 6, 7, 8, 9, 10],
        )
        self.assertEqual(
            self._ids(data, exclude_search_word_count=[2, 2]),
            self._ids(data, exclude_search_word_count=[2]),
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[4],
                exclude_search_word_count=[5],
            ),
            [1, 7, 10],
        )
        self.assertEqual(
            self._ids(
                data,
                search_word_count=[2, 3],
                exclude_search_word_count=[3],
            ),
            [1, 5, 9],
        )
        self.assertEqual(
            self._ids(
                data,
                exclude_search_word_count=[5],
                phase=["b b", "k k k"],
            ),
            [0],
        )
        self.assertEqual(
            self._ids(
                data,
                exclude_search_word_count=[3],
                persona_contains=["g"],
            ),
            [],
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, exclude_search_word_count=[2, 5, 2]
            )
        )
        self.assertEqual(
            parsed["exclude_search_word_count"], [2, 5, 2]
        )
        self.assertEqual(parsed["discussions_total"], 5)

    def test_applied_before_dedupe_sort_reverse_offset_and_cap(self):
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa aa", "phase": "x", "content": "foo bar"},
                {"persona": "pa aa", "phase": "x", "content": "foo bar"},
                {"persona": "pb bb", "phase": "y", "content": "food baz"},
                {
                    "persona": "pc cc",
                    "phase": "y",
                    "content": "abc def ghi",
                },
                {"persona": "pd dd", "phase": "z", "content": "xy ab"},
                {
                    "persona": "pe ee",
                    "phase": "z",
                    "content": "cat dog cow",
                },
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                exclude_search_word_count=[3],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pb bb"]
        )
        self.assertEqual(parsed["exclude_search_word_count"], [3])
        md = fetch_report.render_report(
            data,
            exclude_search_word_count=[3],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pb bb", md)
        self.assertNotIn("### pd dd", md)
        self.assertNotIn("### pe ee", md)
        self.assertIn("（另有 2 条记录未渲染）", md)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--exclude-search-word-count",
                    "3",
                    "--dedupe-discussions",
                    "--sort-discussions=persona",
                    "--reverse-discussions",
                    "--discussion-offset=1",
                    "--max-discussions",
                    "1",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["discussions_total"], 3)
            self.assertEqual(summary["discussions_rendered"], 1)
            self.assertEqual(
                summary["exclude_search_word_count"], [3]
            )


class ContentWordCountFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "p p p p", "phase": "q q q", "content": "one two"},
                {"id": 1, "persona": "p", "phase": "q", "content": "a b c"},
                {"id": 2, "persona": "p p", "phase": "q q", "content": ""},
                {"id": 3, "persona": "p", "phase": "q", "content": " \t\n "},
                {"id": 4, "persona": "p p p p p", "phase": "q q q q", "content": "x"},
                {"id": 5, "persona": "p p p p p", "phase": "q q q q", "content": "a\nb\tc  d"},
                {"id": 6, "persona": "p", "phase": "q"},
                {"id": 7, "persona": "p", "phase": "q", "content": 123},
                {"id": 8, "persona": "p", "phase": "q", "content": None},
                {"id": 9, "persona": "p", "phase": "q", "content": "a b c d e"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_exact_match_content_only_or_within_dimension_and_zero(self):
        data = self._data()
        self.assertEqual(self._ids(data, content_word_count=[0]), [2, 3])
        self.assertEqual(self._ids(data, content_word_count=[1]), [4])
        self.assertEqual(self._ids(data, content_word_count=[2]), [0])
        self.assertEqual(self._ids(data, content_word_count=[3]), [1])
        self.assertEqual(self._ids(data, content_word_count=[4]), [5])
        self.assertEqual(self._ids(data, content_word_count=[5]), [9])
        self.assertEqual(self._ids(data, content_word_count=[6]), [])
        self.assertEqual(
            self._ids(data, content_word_count=[0, 1]), [2, 3, 4]
        )
        self.assertEqual(
            self._ids(data, content_word_count=[2, 3]), [0, 1]
        )
        self.assertEqual(
            self._ids(data, content_word_count=[2, 2]),
            self._ids(data, content_word_count=[2]),
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, content_word_count=[0, 2, 0]
            )
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["content_word_count"], [0, 2, 0])
        md = fetch_report.render_report(data, content_word_count=[0])
        self.assertIn("### p p · q q", md)
        self.assertNotIn("### p p p p · q q q", md)
        txt = fetch_report.render_report_text(
            data, content_word_count=[1]
        )
        self.assertIn("p p p p p · q q q q", txt)
        self.assertNotIn("one two", txt)
        html = fetch_report.render_report_html(
            data, content_word_count=[3]
        )
        self.assertIn("<h3>p · q</h3>", html)
        self.assertNotIn("one two", html)

    def test_missing_non_string_and_whitespace_split_semantics(self):
        data = self._data()
        for n in (0, 1, 2, 3, 4, 5):
            ids = self._ids(data, content_word_count=[n])
            self.assertNotIn(6, ids)
            self.assertNotIn(7, ids)
            self.assertNotIn(8, ids)
        raw = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v\tv  v",
                },
                {"persona": "tt", "phase": "u u", "content": "vv"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                raw, content_word_count=[1, 3], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(parsed["discussions_rendered"], 2)
        self.assertEqual(
            parsed["discussions"][0]["content"], "v…（已截断）"
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                raw, content_word_count=[1], max_body_chars=1
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions"][0]["persona"], "tt")

    def test_combined_with_other_filters_dedupe_sort_offset_and_cap(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                content_word_count=[2],
                phase=["q q q"],
            ),
            [0],
        )
        self.assertEqual(
            self._ids(
                data,
                content_word_count=[3],
                content_length=[5],
            ),
            [1],
        )
        self.assertEqual(
            self._ids(
                data,
                content_word_count=[0, 1],
                exclude_content_word_count=[1],
            ),
            [2, 3],
        )
        self.assertEqual(
            self._ids(
                data,
                content_word_count=[2, 3],
                exclude_content_word_count=[3],
            ),
            [0],
        )
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa aa", "phase": "x", "content": "foo bar"},
                {"persona": "pa aa", "phase": "x", "content": "foo bar"},
                {"persona": "pb bb", "phase": "y", "content": "food baz"},
                {
                    "persona": "pc cc",
                    "phase": "y",
                    "content": "abc def ghi",
                },
                {"persona": "pd dd", "phase": "z", "content": "xy ab"},
                {
                    "persona": "pe ee",
                    "phase": "z",
                    "content": "cat dog cow",
                },
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                data,
                content_word_count=[2, 3],
                exclude_content_word_count=[3],
                dedupe_discussions=True,
                sort_discussions="persona",
                reverse_discussions=True,
                discussion_offset=1,
                max_discussions=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pb bb"]
        )
        self.assertEqual(parsed["content_word_count"], [2, 3])
        self.assertEqual(parsed["exclude_content_word_count"], [3])
        md = fetch_report.render_report(
            data,
            content_word_count=[2, 3],
            exclude_content_word_count=[3],
            dedupe_discussions=True,
            sort_discussions="persona",
            reverse_discussions=True,
            discussion_offset=1,
            max_discussions=1,
        )
        self.assertIn("### pb bb", md)
        self.assertNotIn("### pa aa", md)
        self.assertNotIn("### pc cc", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_formats_check_and_unset_byte_identical(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        self.assertNotIn("content_word_count", parsed)
        self.assertNotIn("exclude_content_word_count", parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data,
                content_word_count=None,
                exclude_content_word_count=None,
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(
                    data,
                    content_word_count=None,
                    exclude_content_word_count=None,
                ),
            )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("content_word_count", summary)
        self.assertNotIn("exclude_content_word_count", summary)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    content_word_count=[2],
                    exclude_content_word_count=[0],
                )
                flags = (
                    [
                        "--content-word-count",
                        "2",
                        "--exclude-content-word-count",
                        "0",
                    ],
                    [
                        "--content-word-count=2",
                        "--exclude-content-word-count=0",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(summary["discussions_total"], 1)
                self.assertEqual(summary["discussions_rendered"], 1)
                self.assertEqual(summary["content_word_count"], [2])
                self.assertEqual(
                    summary["exclude_content_word_count"], [0]
                )
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("content_word_count", summary)
            self.assertNotIn("exclude_content_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--content-word-count",
                    "0",
                    "--content-word-count=1",
                    "--content-word-count",
                    "0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["content_word_count"], [0, 1, 0])
            self.assertEqual(summary["discussions_total"], 3)
            self.assertNotIn("exclude_content_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--exclude-content-word-count",
                    "2",
                    "--exclude-content-word-count=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(
                parsed["exclude_content_word_count"], [2, 5]
            )
            self.assertEqual(parsed["discussions_total"], 8)
            self.assertNotIn("content_word_count", parsed)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--content-word-count=3",
                    "--exclude-content-word-count=5",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["content_word_count"], [3])
            self.assertEqual(
                summary["exclude_content_word_count"], [5]
            )
            self.assertEqual(summary["discussions_total"], 1)
            self.assertFalse((Path(td) / "report.json").exists())

    def test_exclude_only_and_zero_count_missing_non_string(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[0]),
            [0, 1, 4, 5, 6, 7, 8, 9],
        )
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[2]),
            [1, 2, 3, 4, 5, 6, 7, 8, 9],
        )
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[1]),
            [0, 1, 2, 3, 5, 6, 7, 8, 9],
        )
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[4]),
            [0, 1, 2, 3, 4, 6, 7, 8, 9],
        )
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[5]),
            list(range(9)),
        )
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[0, 1]),
            [0, 1, 5, 6, 7, 8, 9],
        )
        self.assertEqual(
            self._ids(data, exclude_content_word_count=[2, 2]),
            self._ids(data, exclude_content_word_count=[2]),
        )
        for n in (0, 1, 2, 3, 4, 5):
            ids = self._ids(data, exclude_content_word_count=[n])
            self.assertIn(6, ids)
            self.assertIn(7, ids)
            self.assertIn(8, ids)
        parity = json.loads(
            fetch_report.render_report_json(
                data, exclude_content_word_count=[2]
            )
        )
        self.assertEqual(parity["discussions_total"], 9)
        self.assertEqual(parity["exclude_content_word_count"], [2])
        md = fetch_report.render_report(
            data, exclude_content_word_count=[2]
        )
        self.assertNotIn("### p p p p · q q q", md)
        self.assertIn("### p p p p p · q q q q", md)

    def test_invalid_cli_and_function_values(self):
        data = self._data()
        cases = []
        for flag in ("--content-word-count", "--exclude-content-word-count"):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn(
                        extra[0].split("=", 1)[0], lines[0]
                    )
                    self.assertFalse((Path(td) / "report.md").exists())
            for extra in (
                ["--content-word-count", "1", "--content-word-count=2"],
                [
                    "--exclude-content-word-count=0",
                    "--exclude-content-word-count",
                    "100000",
                ],
            ):
                with self.subTest(valid_repeat=extra):
                    rc, stdout, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--check",
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 0, stderr)
                    self.assertTrue(json.loads(stdout)["ok"])
        report = fetch_report.render_report(data)
        invalid = (
            {"content_word_count": -1},
            {"exclude_content_word_count": 100001},
            {"content_word_count": "2"},
            {"exclude_content_word_count": 2},
            {"content_word_count": []},
            {"exclude_content_word_count": [True]},
            {"content_word_count": [2.0]},
            {"exclude_content_word_count": [2, -1]},
            {"content_word_count": [2, 100001]},
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_content_word_count_filters(self):
        for flag in (
            "--content-word-count",
            "--exclude-content-word-count",
        ):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("str.split()", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--content-word-count",
            "--exclude-content-word-count",
            "content_word_count",
            "exclude_content_word_count",
        ):
            self.assertIn(name, readme)


class SearchLengthBoundsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "aa", "phase": "bbb", "content": "cccc"},
                {
                    "id": 1,
                    "persona": "ddddd",
                    "phase": "ee",
                    "content": "fff",
                },
                {
                    "id": 2,
                    "persona": "gggg",
                    "phase": "hhhhh",
                    "content": "i",
                },
                {"id": 3, "persona": "", "phase": "", "content": ""},
                {
                    "id": 4,
                    "persona": "kkk",
                    "phase": "llll",
                    "content": "mmmmm",
                },
                {"id": 5, "persona": "nn", "phase": "o", "content": "pp"},
                {"id": 6, "phase": "qqq"},
                {"id": 7, "persona": 123, "phase": None, "content": "rrrr"},
                {"id": 8, "persona": None, "phase": 123, "content": 456},
                {"id": 9, "persona": "ss", "phase": None, "content": 123},
                {
                    "id": 10,
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v  v  v",
                },
                {"id": 11, "persona": "a", "phase": "bbbbb"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_any_field_match_min_only_max_only_and_zero(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, min_search_length=2),
            [0, 1, 2, 4, 5, 6, 7, 9, 10, 11],
        )
        self.assertEqual(
            self._ids(data, min_search_length=4),
            [0, 1, 2, 4, 7, 10, 11],
        )
        self.assertEqual(
            self._ids(data, max_search_length=4),
            [0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11],
        )
        self.assertEqual(
            self._ids(data, max_search_length=1), [2, 3, 5, 11]
        )
        self.assertEqual(self._ids(data, max_search_length=0), [3])
        self.assertEqual(
            self._ids(data, min_search_length=0),
            [0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11],
        )
        self.assertEqual(
            self._ids(data, min_search_length=0, max_search_length=0),
            [3],
        )
        parsed = json.loads(
            fetch_report.render_report_json(data, min_search_length=0)
        )
        self.assertEqual(parsed["min_search_length"], 0)
        self.assertNotIn("max_search_length", parsed)
        md = fetch_report.render_report(data, min_search_length=1)
        self.assertIn("### aa · bbb", md)
        self.assertNotIn("###  · ", md)
        txt = fetch_report.render_report_text(data, max_search_length=1)
        self.assertIn("gggg · hhhhh", txt)
        self.assertNotIn("aa · bbb", txt)
        html = fetch_report.render_report_html(
            data, min_search_length=2, max_search_length=4
        )
        self.assertIn("<h3>aa · bbb</h3>", html)
        self.assertNotIn("<h3>a · bbbbb</h3>", html)

    def test_both_bounds_require_same_field_to_satisfy_both(self):
        data = self._data()
        self.assertIn(11, self._ids(data, min_search_length=2))
        self.assertIn(11, self._ids(data, max_search_length=4))
        ids = self._ids(
            data, min_search_length=2, max_search_length=4
        )
        self.assertEqual(ids, [0, 1, 2, 4, 5, 6, 7, 9, 10])
        self.assertNotIn(11, ids)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_search_length=2, max_search_length=4
            )
        )
        self.assertEqual(parsed["discussions_total"], len(ids))
        self.assertEqual(parsed["min_search_length"], 2)
        self.assertEqual(parsed["max_search_length"], 4)

    def test_missing_non_string_and_raw_length_unaffected(self):
        data = self._data()
        for kw in (
            {"min_search_length": 0},
            {"max_search_length": 4},
            {"min_search_length": 2, "max_search_length": 4},
            {"min_search_length": 0, "max_search_length": 0},
        ):
            with self.subTest(kw=kw):
                self.assertNotIn(8, self._ids(data, **kw))
        self.assertIn(6, self._ids(data, min_search_length=2))
        self.assertIn(7, self._ids(data, min_search_length=4))
        self.assertIn(9, self._ids(data, min_search_length=2))
        self.assertEqual(
            self._ids(data, min_search_length=4, max_search_length=4),
            [0, 2, 4, 7, 10],
        )
        raw = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v  v  v",
                },
                {"persona": "tt", "phase": "u u", "content": "v v v"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                raw,
                min_search_length=4,
                max_search_length=4,
                max_body_chars=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            parsed["discussions"][0],
            {
                "persona": "t t",
                "phase": "u u",
                "content": "v…（已截断）",
            },
        )

    def test_combined_with_other_filters_dedupe_sort_offset_and_cap(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                min_search_length=2,
                max_search_length=5,
                phase_contains=["l"],
            ),
            [4],
        )
        self.assertEqual(
            self._ids(
                data,
                min_search_length=2,
                max_search_length=4,
                search_length=[3],
                exclude_search_length=[4],
            ),
            [1, 6],
        )
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pa", "phase": "x", "content": "foo"},
                {"persona": "pb", "phase": "y", "content": "food"},
                {"persona": "pc", "phase": "y", "content": "abc"},
                {"persona": "pd", "phase": "z", "content": "xy"},
                {"persona": "pe", "phase": "z", "content": "cat"},
            ],
        }
        kw = {
            "min_search_length": 3,
            "max_search_length": 3,
            "dedupe_discussions": True,
            "sort_discussions": "persona",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(
            fetch_report.render_report_json(data, **kw)
        )
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pc"]
        )
        self.assertEqual(parsed["min_search_length"], 3)
        self.assertEqual(parsed["max_search_length"], 3)
        md = fetch_report.render_report(data, **kw)
        self.assertIn("### pc", md)
        self.assertNotIn("### pa", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_formats_echo_check_and_unset_byte_identical(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        self.assertNotIn("min_search_length", parsed)
        self.assertNotIn("max_search_length", parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data, min_search_length=None, max_search_length=None
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(data, min_search_length=None, max_search_length=None),
            )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("min_search_length", summary)
        self.assertNotIn("max_search_length", summary)
        parsed = json.loads(
            fetch_report.render_report_json(data, max_search_length=3)
        )
        self.assertEqual(parsed["max_search_length"], 3)
        self.assertNotIn("min_search_length", parsed)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data, min_search_length=2, max_search_length=4
                )
                flags = (
                    [
                        "--min-search-length",
                        "2",
                        "--max-search-length",
                        "4",
                    ],
                    ["--min-search-length=2", "--max-search-length=4"],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(summary["discussions_total"], 9)
                self.assertEqual(summary["discussions_rendered"], 9)
                self.assertEqual(summary["min_search_length"], 2)
                self.assertEqual(summary["max_search_length"], 4)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("min_search_length", summary)
            self.assertNotIn("max_search_length", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--min-search-length=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["min_search_length"], 0)
            self.assertNotIn("max_search_length", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--max-search-length",
                    "3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["max_search_length"], 3)
            self.assertNotIn("min_search_length", parsed)
            self.assertFalse((Path(td) / "report.json").exists())

    def test_invalid_cli_and_function_values(self):
        data = self._data()
        cases = []
        for flag in ("--min-search-length", "--max-search-length"):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        cases += [
            ["--min-search-length", "1", "--min-search-length=2"],
            ["--max-search-length=1", "--max-search-length", "2"],
            ["--min-search-length", "5", "--max-search-length", "4"],
            ["--min-search-length=5", "--max-search-length=4"],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn("search-length", lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
                    self.assertFalse((Path(td) / "report.json").exists())
            for extra in (
                ["--min-search-length", "5", "--max-search-length", "4"],
                ["--min-search-length=5", "--max-search-length=4"],
            ):
                with self.subTest(min_gt_max=extra):
                    rc, _, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("error: ", stderr)
                    self.assertIn("usage:", stderr)
                    self.assertFalse((Path(td) / "report.json").exists())
        report = fetch_report.render_report(data)
        invalid = (
            {"min_search_length": -1},
            {"max_search_length": 100001},
            {"min_search_length": "2"},
            {"max_search_length": 2.0},
            {"min_search_length": True},
            {"max_search_length": False},
            {"min_search_length": 5, "max_search_length": 4},
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_search_length_bounds(self):
        for flag in ("--min-search-length", "--max-search-length"):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--min-search-length",
            "--max-search-length",
            "min_search_length",
            "max_search_length",
        ):
            self.assertIn(name, readme)


class SearchWordCountBoundsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"id": 0, "persona": "aa", "phase": "b b", "content": "c c c"},
                {
                    "id": 1,
                    "persona": "d d d d",
                    "phase": "e e",
                    "content": "f f",
                },
                {
                    "id": 2,
                    "persona": "g g g",
                    "phase": "h h h h h",
                    "content": "i i i i",
                },
                {"id": 3, "persona": "", "phase": "", "content": ""},
                {
                    "id": 4,
                    "persona": "k k k",
                    "phase": "l l l l",
                    "content": "m m m m m",
                },
                {"id": 5, "persona": "n n", "phase": "o", "content": "p p"},
                {"id": 6, "phase": "q q q"},
                {
                    "id": 7,
                    "persona": 123,
                    "phase": None,
                    "content": "r r r r",
                },
                {"id": 8, "persona": None, "phase": 123, "content": 456},
                {"id": 9, "persona": "s s", "phase": None, "content": 123},
                {
                    "id": 10,
                    "persona": "t  t",
                    "phase": "u\nu\nv",
                    "content": "v  v  v  v",
                },
                {"id": 11, "persona": "   ", "phase": "w", "content": 789},
                {
                    "id": 12,
                    "persona": "x x x",
                    "phase": "y",
                    "content": 123,
                },
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_any_field_match_min_only_max_only_and_zero(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, min_search_word_count=2),
            [0, 1, 2, 4, 5, 6, 7, 9, 10, 12],
        )
        self.assertEqual(
            self._ids(data, min_search_word_count=4),
            [1, 2, 4, 7, 10],
        )
        self.assertEqual(
            self._ids(data, max_search_word_count=2),
            [0, 1, 3, 5, 9, 10, 11, 12],
        )
        self.assertEqual(
            self._ids(data, max_search_word_count=1),
            [0, 3, 5, 11, 12],
        )
        self.assertEqual(self._ids(data, max_search_word_count=0), [3, 11])
        self.assertEqual(
            self._ids(data, min_search_word_count=0),
            [0, 1, 2, 3, 4, 5, 6, 7, 9, 10, 11, 12],
        )
        self.assertEqual(
            self._ids(data, min_search_word_count=0, max_search_word_count=0),
            [3, 11],
        )
        parsed = json.loads(
            fetch_report.render_report_json(data, min_search_word_count=0)
        )
        self.assertEqual(parsed["min_search_word_count"], 0)
        self.assertNotIn("max_search_word_count", parsed)
        md = fetch_report.render_report(data, min_search_word_count=2)
        self.assertIn("### aa · b b", md)
        self.assertNotIn("###  · ", md)
        txt = fetch_report.render_report_text(data, max_search_word_count=1)
        self.assertIn("n n · o", txt)
        self.assertNotIn("d d d d · e e", txt)
        html = fetch_report.render_report_html(
            data, min_search_word_count=2, max_search_word_count=2
        )
        self.assertIn("<h3>aa · b b</h3>", html)
        self.assertNotIn("<h3>x x x · y</h3>", html)

    def test_both_bounds_require_same_field_to_satisfy_both(self):
        data = self._data()
        self.assertIn(12, self._ids(data, min_search_word_count=2))
        self.assertIn(12, self._ids(data, max_search_word_count=2))
        ids = self._ids(
            data, min_search_word_count=2, max_search_word_count=2
        )
        self.assertEqual(ids, [0, 1, 5, 9, 10])
        self.assertNotIn(12, ids)
        self.assertEqual(
            self._ids(
                data, min_search_word_count=3, max_search_word_count=4
            ),
            [0, 1, 2, 4, 6, 7, 10, 12],
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_search_word_count=2, max_search_word_count=2
            )
        )
        self.assertEqual(parsed["discussions_total"], len(ids))
        self.assertEqual(parsed["min_search_word_count"], 2)
        self.assertEqual(parsed["max_search_word_count"], 2)

    def test_missing_non_string_and_raw_word_count_unaffected(self):
        data = self._data()
        for kw in (
            {"min_search_word_count": 0},
            {"max_search_word_count": 4},
            {"min_search_word_count": 2, "max_search_word_count": 4},
            {"min_search_word_count": 0, "max_search_word_count": 0},
        ):
            with self.subTest(kw=kw):
                self.assertNotIn(8, self._ids(data, **kw))
        self.assertIn(6, self._ids(data, min_search_word_count=3))
        self.assertIn(7, self._ids(data, min_search_word_count=4))
        self.assertIn(9, self._ids(data, min_search_word_count=2))
        self.assertEqual(
            self._ids(
                data, min_search_word_count=3, max_search_word_count=3
            ),
            [0, 2, 4, 6, 10, 12],
        )
        raw = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "persona": "t  t",
                    "phase": "u\nu",
                    "content": "v  v  v",
                },
                {"persona": "tt", "phase": "u u", "content": "v v"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                raw,
                min_search_word_count=3,
                max_search_word_count=3,
                max_body_chars=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 1)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            parsed["discussions"][0],
            {
                "persona": "t t",
                "phase": "u u",
                "content": "v…（已截断）",
            },
        )

    def test_combined_with_other_filters_dedupe_sort_offset_and_cap(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                min_search_word_count=2,
                max_search_word_count=4,
                phase_contains=["l"],
            ),
            [4],
        )
        self.assertEqual(
            self._ids(
                data,
                min_search_word_count=2,
                max_search_word_count=4,
                search_word_count=[3],
            ),
            [0, 2, 4, 6, 10, 12],
        )
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo bar"},
                {"persona": "pa", "phase": "x", "content": "foo bar"},
                {"persona": "pb", "phase": "y", "content": "foo bar baz"},
                {"persona": "pc", "phase": "y", "content": "a b c d"},
                {"persona": "pd", "phase": "z", "content": "cat"},
                {"persona": "pe", "phase": "z", "content": "cat dog bird"},
            ],
        }
        kw = {
            "min_search_word_count": 2,
            "max_search_word_count": 3,
            "dedupe_discussions": True,
            "sort_discussions": "persona",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kw))
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pb"]
        )
        self.assertEqual(parsed["min_search_word_count"], 2)
        self.assertEqual(parsed["max_search_word_count"], 3)
        md = fetch_report.render_report(data, **kw)
        self.assertIn("### pb", md)
        self.assertNotIn("### pa", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_formats_echo_check_and_unset_byte_identical(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        self.assertNotIn("min_search_word_count", parsed)
        self.assertNotIn("max_search_word_count", parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data,
                min_search_word_count=None,
                max_search_word_count=None,
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(
                    data,
                    min_search_word_count=None,
                    max_search_word_count=None,
                ),
            )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("min_search_word_count", summary)
        self.assertNotIn("max_search_word_count", summary)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, max_search_word_count=3
            )
        )
        self.assertEqual(parsed["max_search_word_count"], 3)
        self.assertNotIn("min_search_word_count", parsed)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    min_search_word_count=2,
                    max_search_word_count=4,
                )
                flags = (
                    [
                        "--min-search-word-count",
                        "2",
                        "--max-search-word-count",
                        "4",
                    ],
                    [
                        "--min-search-word-count=2",
                        "--max-search-word-count=4",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(summary["discussions_total"], 10)
                self.assertEqual(summary["discussions_rendered"], 10)
                self.assertEqual(summary["min_search_word_count"], 2)
                self.assertEqual(summary["max_search_word_count"], 4)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("min_search_word_count", summary)
            self.assertNotIn("max_search_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--min-search-word-count=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["min_search_word_count"], 0)
            self.assertNotIn("max_search_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--max-search-word-count",
                    "3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["max_search_word_count"], 3)
            self.assertNotIn("min_search_word_count", parsed)
            self.assertFalse((Path(td) / "report.json").exists())

    def test_invalid_cli_and_function_values(self):
        data = self._data()
        cases = []
        for flag in (
            "--min-search-word-count",
            "--max-search-word-count",
        ):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        cases += [
            [
                "--min-search-word-count",
                "1",
                "--min-search-word-count=2",
            ],
            [
                "--max-search-word-count=1",
                "--max-search-word-count",
                "2",
            ],
            [
                "--min-search-word-count",
                "5",
                "--max-search-word-count",
                "4",
            ],
            [
                "--min-search-word-count=5",
                "--max-search-word-count=4",
            ],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn("search-word-count", lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
                    self.assertFalse((Path(td) / "report.json").exists())
            for extra in (
                [
                    "--min-search-word-count",
                    "5",
                    "--max-search-word-count",
                    "4",
                ],
                [
                    "--min-search-word-count=5",
                    "--max-search-word-count=4",
                ],
            ):
                with self.subTest(min_gt_max=extra):
                    rc, _, stderr, _ = self._run(
                        [
                            "--input-json",
                            str(path),
                            "--format",
                            "json",
                            *extra,
                        ],
                        td,
                    )
                    self.assertEqual(rc, 1)
                    self.assertIn("error: ", stderr)
                    self.assertIn("usage:", stderr)
                    self.assertFalse((Path(td) / "report.json").exists())
        report = fetch_report.render_report(data)
        invalid = (
            {"min_search_word_count": -1},
            {"max_search_word_count": 100001},
            {"min_search_word_count": "2"},
            {"max_search_word_count": 2.0},
            {"min_search_word_count": True},
            {"max_search_word_count": False},
            {
                "min_search_word_count": 5,
                "max_search_word_count": 4,
            },
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_search_word_count_bounds(self):
        for flag in (
            "--min-search-word-count",
            "--max-search-word-count",
        ):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--min-search-word-count",
            "--max-search-word-count",
            "min_search_word_count",
            "max_search_word_count",
        ):
            self.assertIn(name, readme)


class ContentWordCountBoundsFilterTests(unittest.TestCase):
    _run = OfflineInputTests._run

    def _data(self):
        return {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {
                    "id": 0,
                    "persona": "a b c d",
                    "phase": "e f g h",
                    "content": "one",
                },
                {"id": 1, "content": "one two"},
                {"id": 2, "content": " one   two\tthree "},
                {"id": 3, "content": ""},
                {"id": 4, "content": "   \n\t "},
                {"id": 5, "content": "a b c d"},
                {"id": 6, "persona": "x y z"},
                {"id": 7, "content": 123},
                {"id": 8, "content": None},
                {"id": 9, "content": "one two three four five"},
                {"id": 10, "content": "  x  y "},
                {"id": 11, "content": ["x", "y"]},
                {"id": 12, "content": "x"},
            ],
        }

    def _input(self, td, data):
        path = Path(td) / "input.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _ids(self, data, **kw):
        return [
            d["id"]
            for d in fetch_report._filter_discussions(
                data["discussions"], **kw
            )
        ]

    def test_content_only_min_max_both_and_zero_bounds(self):
        data = self._data()
        self.assertEqual(
            self._ids(data, min_content_word_count=2),
            [1, 2, 5, 9, 10],
        )
        self.assertEqual(
            self._ids(data, max_content_word_count=2),
            [0, 1, 3, 4, 10, 12],
        )
        self.assertEqual(
            self._ids(data, max_content_word_count=0), [3, 4]
        )
        self.assertEqual(
            self._ids(data, min_content_word_count=0),
            [0, 1, 2, 3, 4, 5, 9, 10, 12],
        )
        self.assertEqual(
            self._ids(
                data, min_content_word_count=0, max_content_word_count=0
            ),
            [3, 4],
        )
        self.assertEqual(
            self._ids(
                data, min_content_word_count=2, max_content_word_count=3
            ),
            [1, 2, 10],
        )
        self.assertEqual(
            self._ids(
                data, min_content_word_count=3, max_content_word_count=4
            ),
            [2, 5],
        )
        self.assertEqual(
            self._ids(data, min_content_word_count=4), [5, 9]
        )
        parsed = json.loads(
            fetch_report.render_report_json(
                data, min_content_word_count=0
            )
        )
        self.assertEqual(parsed["min_content_word_count"], 0)
        self.assertNotIn("max_content_word_count", parsed)
        md = fetch_report.render_report(data, min_content_word_count=2)
        self.assertIn("### ? · ?", md)
        self.assertNotIn("\n\none\n\n", md)
        txt = fetch_report.render_report_text(
            data, max_content_word_count=0
        )
        self.assertIn("（无内容）", txt)
        self.assertNotIn("one", txt)
        html = fetch_report.render_report_html(
            data,
            min_content_word_count=2,
            max_content_word_count=2,
        )
        self.assertIn("one two", html)
        self.assertNotIn("one two three", html)

    def test_missing_non_string_and_whitespace_split_semantics(self):
        data = self._data()
        for kw in (
            {"min_content_word_count": 0},
            {"max_content_word_count": 5},
            {
                "min_content_word_count": 0,
                "max_content_word_count": 100000,
            },
            {
                "min_content_word_count": 0,
                "max_content_word_count": 0,
            },
        ):
            with self.subTest(kw=kw):
                ids = self._ids(data, **kw)
                for missing in (6, 7, 8, 11):
                    self.assertNotIn(missing, ids)
        self.assertEqual(
            self._ids(
                data, min_content_word_count=3, max_content_word_count=3
            ),
            [2],
        )
        raw = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pp", "phase": "q", "content": "v  v  v"},
                {"persona": "pp", "phase": "q", "content": "v v v"},
            ],
        }
        parsed = json.loads(
            fetch_report.render_report_json(
                raw,
                min_content_word_count=3,
                max_content_word_count=3,
                max_body_chars=1,
            )
        )
        self.assertEqual(parsed["discussions_total"], 2)
        self.assertEqual(
            parsed["discussions"][0]["content"], "v…（已截断）"
        )
        md = fetch_report.render_report(
            raw,
            min_content_word_count=3,
            max_content_word_count=3,
            max_body_chars=1,
        )
        self.assertEqual(md.count("### pp · q"), 2)

    def test_combined_with_other_filters_dedupe_sort_reverse_offset_cap(self):
        data = self._data()
        self.assertEqual(
            self._ids(
                data,
                min_content_word_count=1,
                max_content_word_count=1,
                content_word_count=[1],
            ),
            [0, 12],
        )
        self.assertEqual(
            self._ids(
                data,
                min_content_word_count=2,
                max_content_word_count=3,
                content_contains=["two"],
                exclude_content_word_count=[3],
            ),
            [1],
        )
        data = {
            "ok": True,
            "research": {"project_name": "P"},
            "discussions": [
                {"persona": "pa", "phase": "x", "content": "foo bar"},
                {"persona": "pa", "phase": "x", "content": "foo bar"},
                {
                    "persona": "pb",
                    "phase": "y",
                    "content": "foo bar baz",
                },
                {"persona": "pc", "phase": "y", "content": "a b c d"},
                {"persona": "pd", "phase": "z", "content": "cat"},
                {
                    "persona": "pe",
                    "phase": "z",
                    "content": "cat dog bird",
                },
                {"persona": "pf", "phase": "z"},
                {"persona": "pg", "phase": "z", "content": 123},
            ],
        }
        kw = {
            "min_content_word_count": 2,
            "max_content_word_count": 3,
            "dedupe_discussions": True,
            "sort_discussions": "persona",
            "reverse_discussions": True,
            "discussion_offset": 1,
            "max_discussions": 1,
        }
        parsed = json.loads(fetch_report.render_report_json(data, **kw))
        self.assertEqual(parsed["discussions_total"], 3)
        self.assertEqual(parsed["discussions_rendered"], 1)
        self.assertEqual(
            [d["persona"] for d in parsed["discussions"]], ["pb"]
        )
        self.assertEqual(parsed["min_content_word_count"], 2)
        self.assertEqual(parsed["max_content_word_count"], 3)
        md = fetch_report.render_report(data, **kw)
        self.assertIn("### pb · y", md)
        self.assertNotIn("### pa · x", md)
        self.assertIn("（另有 2 条记录未渲染）", md)

    def test_formats_echo_check_and_unset_byte_identical(self):
        data = self._data()
        plain = fetch_report.render_report_json(data)
        parsed = json.loads(plain)
        self.assertNotIn("min_content_word_count", parsed)
        self.assertNotIn("max_content_word_count", parsed)
        self.assertEqual(
            plain,
            fetch_report.render_report_json(
                data,
                min_content_word_count=None,
                max_content_word_count=None,
            ),
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
        ):
            self.assertEqual(
                fn(data),
                fn(
                    data,
                    min_content_word_count=None,
                    max_content_word_count=None,
                ),
            )
        summary = fetch_report.summarize_report(
            data, fetch_report.render_report(data)
        )
        self.assertNotIn("min_content_word_count", summary)
        self.assertNotIn("max_content_word_count", summary)
        parsed = json.loads(
            fetch_report.render_report_json(
                data, max_content_word_count=3
            )
        )
        self.assertEqual(parsed["max_content_word_count"], 3)
        self.assertNotIn("min_content_word_count", parsed)
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for fmt, fn in (
                ("md", fetch_report.render_report),
                ("txt", fetch_report.render_report_text),
                ("html", fetch_report.render_report_html),
                ("json", fetch_report.render_report_json),
            ):
                expected = fn(
                    data,
                    min_content_word_count=1,
                    max_content_word_count=3,
                )
                flags = (
                    [
                        "--min-content-word-count",
                        "1",
                        "--max-content-word-count",
                        "3",
                    ],
                    [
                        "--min-content-word-count=1",
                        "--max-content-word-count=3",
                    ],
                )
                for extra in flags:
                    with self.subTest(fmt=fmt, extra=extra):
                        rc, stdout, stderr, _ = self._run(
                            [
                                "--input-json",
                                str(path),
                                "--format",
                                fmt,
                                "--stdout",
                                *extra,
                            ],
                            td,
                        )
                        self.assertEqual(rc, 0, stderr)
                        self.assertEqual(
                            stdout, expected.rstrip("\n") + "\n"
                        )
                rc, stdout, stderr, _ = self._run(
                    [
                        "--input-json",
                        str(path),
                        "--check",
                        "--format",
                        fmt,
                        *flags[1],
                    ],
                    td,
                )
                self.assertEqual(rc, 0, stderr)
                summary = json.loads(stdout)
                self.assertEqual(summary["discussions_total"], 5)
                self.assertEqual(summary["discussions_rendered"], 5)
                self.assertEqual(summary["min_content_word_count"], 1)
                self.assertEqual(summary["max_content_word_count"], 3)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertNotIn("min_content_word_count", summary)
            self.assertNotIn("max_content_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--check",
                    "--format",
                    "json",
                    "--min-content-word-count=0",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            summary = json.loads(stdout)
            self.assertEqual(summary["min_content_word_count"], 0)
            self.assertNotIn("max_content_word_count", summary)
            rc, stdout, stderr, _ = self._run(
                [
                    "--input-json",
                    str(path),
                    "--format",
                    "json",
                    "--stdout",
                    "--max-content-word-count",
                    "3",
                ],
                td,
            )
            self.assertEqual(rc, 0, stderr)
            parsed = json.loads(stdout)
            self.assertEqual(parsed["max_content_word_count"], 3)
            self.assertNotIn("min_content_word_count", parsed)
            self.assertFalse((Path(td) / "report.json").exists())

    def test_invalid_duplicate_and_min_gt_max_values(self):
        data = self._data()
        cases = []
        for flag in (
            "--min-content-word-count",
            "--max-content-word-count",
        ):
            cases += [
                [flag, "-1"],
                [f"{flag}=-1"],
                [flag, "100001"],
                [f"{flag}=100001"],
                [flag, "abc"],
                [f"{flag}=abc"],
                [flag, "1.5"],
                [flag, "+1"],
                [flag, " 2"],
                [f"{flag}=2 "],
                [flag, ""],
                [f"{flag}="],
                [flag],
                [flag, "--toc"],
            ]
        cases += [
            [
                "--min-content-word-count",
                "1",
                "--min-content-word-count=2",
            ],
            [
                "--max-content-word-count=1",
                "--max-content-word-count",
                "2",
            ],
            [
                "--min-content-word-count",
                "5",
                "--max-content-word-count",
                "4",
            ],
            [
                "--min-content-word-count=5",
                "--max-content-word-count=4",
            ],
        ]
        with tempfile.TemporaryDirectory() as td:
            path = self._input(td, data)
            for extra in cases:
                with self.subTest(extra=extra):
                    rc, stdout, stderr, _ = self._run(
                        ["--input-json", str(path), *extra], td
                    )
                    self.assertEqual(rc, 1)
                    self.assertEqual(stdout, "")
                    lines = stderr.splitlines()
                    self.assertTrue(lines[0].startswith("error: "))
                    self.assertIn("usage:", stderr)
                    self.assertNotIn("Traceback", stderr)
                    self.assertIn("content-word-count", lines[0])
                    self.assertFalse((Path(td) / "report.md").exists())
                    self.assertFalse((Path(td) / "report.json").exists())
        report = fetch_report.render_report(data)
        invalid = (
            {"min_content_word_count": -1},
            {"max_content_word_count": 100001},
            {"min_content_word_count": "2"},
            {"max_content_word_count": 2.0},
            {"min_content_word_count": True},
            {"max_content_word_count": False},
            {
                "min_content_word_count": 5,
                "max_content_word_count": 4,
            },
        )
        for fn in (
            fetch_report.render_report,
            fetch_report.render_report_text,
            fetch_report.render_report_html,
            fetch_report.render_report_json,
        ):
            for kw in invalid:
                with self.subTest(fn=fn.__name__, kw=kw):
                    with self.assertRaises(ValueError):
                        fn(data, **kw)
        for kw in invalid:
            with self.subTest(fn="summarize_report", kw=kw):
                with self.assertRaises(ValueError):
                    fetch_report.summarize_report(data, report, **kw)

    def test_usage_and_readme_document_content_word_count_bounds(self):
        for flag in (
            "--min-content-word-count",
            "--max-content-word-count",
        ):
            self.assertIn(f"{flag} N", fetch_report.USAGE)
            self.assertIn(f"{flag}=N", fetch_report.USAGE)
        self.assertIn("0-100000", fetch_report.USAGE)
        readme = (ROOT / "README.md").read_text(encoding="utf-8")
        for name in (
            "--min-content-word-count",
            "--max-content-word-count",
            "min_content_word_count",
            "max_content_word_count",
        ):
            self.assertIn(name, readme)


if __name__ == "__main__":
    unittest.main()
