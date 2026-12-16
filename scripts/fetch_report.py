#!/usr/bin/env python3
"""Fetch research report from the Telegram gateway worker and render report.md.

Usage: python fetch_report.py <research_id>
Environment:
  RESEARCH_API_BASE   worker base URL (required, no default)
"""
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

PERSONA_NAMES = {
    "xulan": "许岚（探索者 EXPLORER）",
    "chengli": "程砺（哨兵 SENTINEL）",
    "wenzheng": "闻徵（认知主席 EPISTEMIC_CHAIR）",
}
PHASE_LABELS = {
    "blind": "独立 memo",
    "collision": "交换后更新",
    "resolution": "认知裁决",
}


class ReportError(Exception):
    """A user-facing error that should be printed without a traceback."""


def esc_md(text: str) -> str:
    """Escape markdown-significant characters from untrusted source text."""
    return (
        str(text or "")
        .replace("\\", "\\\\")
        .replace("*", "\\*")
        .replace("_", "\\_")
        .replace("#", "\\#")
        .replace("[", "\\[")
        .replace("]", "\\]")
        .replace("`", "\\`")
        .replace("<", "\\<")
        .replace(">", "\\>")
        .replace("|", "\\|")
    )


def validate_research_id(value: str) -> int:
    """Return the research id as an int, rejecting anything but ASCII digits."""
    if not re.fullmatch(r"[0-9]+", value or ""):
        raise ValueError("research_id must be a positive integer")
    research_id = int(value)
    if research_id <= 0:
        raise ValueError("research_id must be a positive integer")
    return research_id


def validate_base(raw: str) -> str:
    """Validate RESEARCH_API_BASE and return it without trailing slashes."""
    base = (raw or "").strip()
    if not base:
        raise ValueError("RESEARCH_API_BASE is required")
    try:
        parts = urllib.parse.urlsplit(base)
        host = parts.hostname
    except ValueError as exc:
        raise ValueError(f"invalid RESEARCH_API_BASE: {exc}") from exc
    if not host:
        raise ValueError("RESEARCH_API_BASE must include a host")
    if parts.username or parts.password or parts.query or parts.fragment:
        raise ValueError(
            "RESEARCH_API_BASE must not contain credentials, query, or fragment"
        )
    if parts.scheme == "https":
        pass
    elif parts.scheme == "http" and host in ("localhost", "127.0.0.1"):
        pass
    else:
        raise ValueError(
            "RESEARCH_API_BASE must use https (http is only allowed for localhost/127.0.0.1)"
        )
    return base.rstrip("/")


def fetch_json(url: str) -> object:
    """Fetch and decode a JSON response, translating failures to ReportError."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "research-report-builder/1.0",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
    except urllib.error.HTTPError as exc:
        raise ReportError(f"HTTP error {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        raise ReportError(f"network error: {exc.reason}") from exc
    except OSError as exc:
        raise ReportError(f"network error: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError("response is not valid JSON") from exc


def render_report(data: dict) -> str:
    """Validate an API payload and render it as report.md text."""
    if not isinstance(data, dict):
        raise ReportError("response is not a JSON object")
    if not data.get("ok"):
        raise ReportError(f"API error: {data.get('error', 'unknown')}")
    research = data.get("research")
    if not isinstance(research, dict):
        raise ReportError("response missing research object")
    discussions = data.get("discussions", [])
    if not isinstance(discussions, list):
        raise ReportError("response discussions is not a list")

    r = research
    lines = [
        f"# 研究项目：{esc_md(r.get('project_name'))}",
        "",
        f"- 提交人：{esc_md(r.get('user_name') or '匿名')}",
        f"- 提交时间：{esc_md(str(r.get('created_at') or '')[:16])}",
        f"- 状态：{esc_md(r.get('status') or 'pending')}",
    ]
    if r.get("project_url"):
        lines.append(f"- 链接：{esc_md(r['project_url'])}")
    if r.get("source"):
        lines.append(f"- 来源：{esc_md(r['source'])}")
    if r.get("notes"):
        lines += ["", "## 研究目标", esc_md(r["notes"])]

    discussions = [d for d in discussions if isinstance(d, dict)]
    if discussions:
        lines += ["", "## 三角色辩论记录", ""]
        for d in discussions:
            persona = d.get("persona")
            p = (
                PERSONA_NAMES[persona]
                if isinstance(persona, str) and persona in PERSONA_NAMES
                else esc_md(" ".join(str(persona if persona is not None else "?").split()))
            )
            phase = d.get("phase")
            ph = (
                PHASE_LABELS[phase]
                if isinstance(phase, str) and phase in PHASE_LABELS
                else esc_md(" ".join(str(phase if phase is not None else "?").split()))
            )
            lines += [
                f"### {p} · {ph}",
                "",
                esc_md(d.get("content", "")) or "（无内容）",
                "",
            ]

    return "\n".join(lines)


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if len(args) != 1:
        print("usage: fetch_report.py <research_id>", file=sys.stderr)
        return 1

    try:
        research_id = validate_research_id(args[0])
        base = validate_base(os.environ.get("RESEARCH_API_BASE", ""))
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    try:
        data = fetch_json(f"{base}/news/api/research/{research_id}")
        report = render_report(data)
        with open("report.md", "w", encoding="utf-8") as f:
            f.write(report)
    except ReportError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    print(f"report.md written ({report.count(chr(10)) + 1} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
