#!/usr/bin/env python3
"""Fetch research report from the Telegram gateway worker and render report.md.

Usage: python fetch_report.py <research_id>
Environment:
  RESEARCH_API_BASE   worker base URL (default: https://github-circleci-telegram-gateway.ztong1182.workers.dev)
"""
import json
import os
import sys


def esc_md(text: str) -> str:
    """Escape markdown-significant characters from untrusted source text."""
    return str(text or "").replace("\\", "\\\\").replace("*", "\\*").replace("_", "\\_").replace("#", "\\#").replace("[", "\\[").replace("]", "\\]").replace("`", "\\`")


def main() -> int:
    if len(sys.argv) < 2:
        print("usage: fetch_report.py <research_id>", file=sys.stderr)
        return 1
    rid = sys.argv[1]
    base = os.environ.get("RESEARCH_API_BASE", "https://github-circleci-telegram-gateway.ztong1182.workers.dev").rstrip("/")

    import urllib.request
    req = urllib.request.Request(f"{base}/news/api/research/{rid}", headers={"User-Agent": "research-report-builder/1.0", "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if not data.get("ok"):
        print(f"API error: {data.get('error', 'unknown')}", file=sys.stderr)
        return 1

    r = data["research"]
    ds = data.get("discussions", [])
    persona_names = {"xulan": "许岚（探索者 EXPLORER）", "chengli": "程砺（哨兵 SENTINEL）", "wenzheng": "闻徵（认知主席 EPISTEMIC_CHAIR）"}
    phase_labels = {"blind": "独立 memo", "collision": "交换后更新", "resolution": "认知裁决"}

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

    if ds:
        lines += ["", "## 三角色辩论记录", ""]
        for d in ds:
            p = persona_names.get(d.get("persona"), d.get("persona", "?"))
            ph = phase_labels.get(d.get("phase"), d.get("phase", "?"))
            lines += [f"### {p} · {ph}", "", esc_md(d.get("content", "")) or "（无内容）", ""]

    with open("report.md", "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
    print(f"report.md written ({len(lines)} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
