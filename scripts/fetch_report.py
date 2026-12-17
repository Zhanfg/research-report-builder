#!/usr/bin/env python3
"""Fetch research report from the Telegram gateway worker and render report.md.

Usage:
  python fetch_report.py <research_id>
  python fetch_report.py [<research_id>] --input-json PATH
  python fetch_report.py ... --stdout   # print markdown instead of report.md
  python fetch_report.py ... --check    # validate + JSON summary, write nothing
Environment:
  RESEARCH_API_BASE   worker base URL (required in network mode, no default)
"""
import json
import os
import re
import sys
import tempfile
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

MAX_RESPONSE_BYTES = 8 * 1024 * 1024
MAX_INPUT_BYTES = 8 * 1024 * 1024
READ_CHUNK_SIZE = 64 * 1024
MAX_DISCUSSIONS = 50
MAX_DISCUSSION_CHARS = 20000
MAX_NOTES_CHARS = 20000
TRUNCATION_MARKER = "…（已截断）"

_WHITESPACE_CONTROL_RE = re.compile(r"[\s\x00-\x1f\x7f-\x9f]+")
_CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")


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


def _collapse_whitespace(text: str) -> str:
    """Collapse all whitespace and control characters to single spaces."""
    collapsed = _WHITESPACE_CONTROL_RE.sub(
        " ", str(text if text is not None else "")
    )
    return collapsed.strip()


def one_line(text: str) -> str:
    """Normalize untrusted text to a single escaped markdown line."""
    return esc_md(_collapse_whitespace(text))


def _strip_control_chars(text: str) -> str:
    """Remove control characters from body text, preserving newlines and tabs."""
    return _CONTROL_CHARS_RE.sub("", str(text if text is not None else ""))


def clip_body_text(text: str, limit: int) -> str:
    """Strip control characters and truncate body text with a visible marker."""
    cleaned = _strip_control_chars(text)
    if len(cleaned) > limit:
        return cleaned[:limit] + TRUNCATION_MARKER
    return cleaned


def safe_url(value: str):
    """Return an escaped http(s) URL with a host, or None if it is unsafe."""
    text = _collapse_whitespace(value)
    if not text:
        return None
    try:
        parts = urllib.parse.urlsplit(text)
        host = parts.hostname
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not host:
        return None
    return esc_md(text)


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


def _read_bounded(resp, limit: int) -> bytes:
    """Read a response in chunks, rejecting bodies above the byte limit."""
    chunks = []
    total = 0
    while True:
        chunk = resp.read(READ_CHUNK_SIZE)
        if not chunk:
            break
        total += len(chunk)
        if total > limit:
            raise ReportError(f"response exceeds {limit} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def _read_bounded_stream(stream, limit: int) -> bytes:
    """Read a stream in chunks, rejecting input above the byte limit."""
    chunks = []
    total = 0
    while True:
        chunk = stream.read(READ_CHUNK_SIZE)
        if not chunk:
            break
        if isinstance(chunk, str):
            chunk = chunk.encode("utf-8")
        total += len(chunk)
        if total > limit:
            raise ReportError(f"input exceeds {limit} byte limit")
        chunks.append(chunk)
    return b"".join(chunks)


def read_input_json(path: str) -> object:
    """Read and decode a local JSON input file, or stdin when path is '-'."""
    try:
        if path == "-":
            stream = getattr(sys.stdin, "buffer", sys.stdin)
            raw = _read_bounded_stream(stream, MAX_INPUT_BYTES)
        else:
            with open(path, "rb") as f:
                raw = _read_bounded_stream(f, MAX_INPUT_BYTES)
    except ReportError:
        raise
    except OSError as exc:
        raise ReportError(f"cannot read input: {exc}") from exc
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ReportError("input is not valid JSON") from exc


def fetch_json(url: str, opener=None) -> object:
    """Fetch and decode a JSON response, translating failures to ReportError."""
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": "research-report-builder/1.0",
            "Accept": "application/json",
        },
    )
    open_url = opener or urllib.request.urlopen
    try:
        with open_url(req, timeout=30) as resp:
            raw = _read_bounded(resp, MAX_RESPONSE_BYTES)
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
        f"# 研究项目：{one_line(r.get('project_name'))}",
        "",
        f"- 提交人：{one_line(r.get('user_name') or '匿名')}",
        f"- 提交时间：{one_line(str(r.get('created_at') or '')[:16])}",
        f"- 状态：{one_line(r.get('status') or 'pending')}",
    ]
    project_url = safe_url(r.get("project_url"))
    if project_url:
        lines.append(f"- 链接：{project_url}")
    if r.get("source"):
        lines.append(f"- 来源：{one_line(r['source'])}")
    if r.get("notes"):
        notes = clip_body_text(r["notes"], MAX_NOTES_CHARS)
        lines += ["", "## 研究目标", esc_md(notes)]

    discussions = [d for d in discussions if isinstance(d, dict)]
    if discussions:
        lines += ["", "## 三角色辩论记录", ""]
        for d in discussions[:MAX_DISCUSSIONS]:
            persona = d.get("persona")
            p = (
                PERSONA_NAMES[persona]
                if isinstance(persona, str) and persona in PERSONA_NAMES
                else one_line(persona if persona is not None else "?")
            )
            phase = d.get("phase")
            ph = (
                PHASE_LABELS[phase]
                if isinstance(phase, str) and phase in PHASE_LABELS
                else one_line(phase if phase is not None else "?")
            )
            content = clip_body_text(d.get("content", ""), MAX_DISCUSSION_CHARS)
            lines += [
                f"### {p} · {ph}",
                "",
                esc_md(content) or "（无内容）",
                "",
            ]
        remaining = len(discussions) - MAX_DISCUSSIONS
        if remaining > 0:
            lines += [f"（另有 {remaining} 条记录未渲染）", ""]

    return "\n".join(lines)


def summarize_report(data: dict, report: str) -> dict:
    """Machine-readable summary of a successfully rendered report.

    Counts mirror render_report: non-object discussion entries are
    ignored and at most MAX_DISCUSSIONS entries are rendered.
    """
    discussions = data.get("discussions", []) if isinstance(data, dict) else []
    total = sum(1 for d in discussions if isinstance(d, dict)) \
        if isinstance(discussions, list) else 0
    return {
        "ok": True,
        "lines": report.count("\n") + 1 if report else 0,
        "chars": len(report),
        "discussions_total": total,
        "discussions_rendered": min(total, MAX_DISCUSSIONS),
    }


def _output_mode(path: str) -> int:
    """Keep an existing file's mode, or the usual umask-derived default."""
    try:
        return os.stat(path).st_mode & 0o777
    except OSError:
        current_umask = os.umask(0)
        os.umask(current_umask)
        return 0o666 & ~current_umask


def write_report(report: str, path: str = "report.md") -> None:
    """Write the report atomically so failures never leave a partial file."""
    if os.path.isdir(path):
        raise ValueError(f"output path is a directory: {path}")
    directory = os.path.dirname(os.path.abspath(path))
    if not os.path.isdir(directory):
        raise ValueError(f"output directory does not exist: {directory}")
    fd, tmp_path = tempfile.mkstemp(prefix=".report.", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = None
            f.write(report)
        os.chmod(tmp_path, _output_mode(path))
        os.replace(tmp_path, path)
    except BaseException:
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


USAGE = """\
usage: fetch_report.py <research_id>
       fetch_report.py [<research_id>] --input-json PATH

Render a research report to report.md (or --output PATH / --stdout).

positional arguments:
  research_id          required in network mode; optional in offline mode

options:
  --input-json PATH    render local JSON from PATH instead of fetching
                       (use - to read from stdin); no network access
  --stdout             write the rendered markdown to stdout instead of
                       creating report.md
  --output PATH        write the rendered markdown to PATH instead of
                       report.md (parent directory must already exist;
                       cannot be combined with --stdout)
  --check              validate and render in memory, print a one-line
                       JSON summary to stdout, and write no file
                       (cannot be combined with --stdout or --output)
  -h, --help           show this help message and exit
"""


def _parse_args(args):
    input_json = None
    positionals = []
    show_help = False
    to_stdout = False
    output = None
    check = False
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in ("-h", "--help"):
            show_help = True
            i += 1
        elif arg == "--check":
            if check:
                raise ValueError("--check specified more than once")
            check = True
            i += 1
        elif arg == "--stdout":
            if to_stdout:
                raise ValueError("--stdout specified more than once")
            to_stdout = True
            i += 1
        elif arg == "--output":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--output requires a path")
            if output is not None:
                raise ValueError("--output specified more than once")
            output = args[i + 1]
            i += 2
        elif arg.startswith("--output="):
            if output is not None:
                raise ValueError("--output specified more than once")
            output = arg.split("=", 1)[1]
            if not output:
                raise ValueError("--output requires a path")
            i += 1
        elif arg == "--input-json":
            if i + 1 >= len(args):
                raise ValueError("--input-json requires a path")
            if input_json is not None:
                raise ValueError("--input-json specified more than once")
            input_json = args[i + 1]
            i += 2
        elif arg.startswith("--input-json="):
            if input_json is not None:
                raise ValueError("--input-json specified more than once")
            input_json = arg.split("=", 1)[1]
            if not input_json:
                raise ValueError("--input-json requires a path")
            i += 1
        elif arg == "--":
            positionals.extend(args[i + 1 :])
            break
        elif arg.startswith("-") and arg != "-":
            raise ValueError(f"unknown option: {arg}")
        else:
            positionals.append(arg)
            i += 1
    if to_stdout and output is not None:
        raise ValueError("--output cannot be combined with --stdout")
    if check and to_stdout:
        raise ValueError("--check cannot be combined with --stdout")
    if check and output is not None:
        raise ValueError("--check cannot be combined with --output")
    return input_json, positionals, show_help, to_stdout, output, check


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        input_json, positionals, show_help, to_stdout, output, check = _parse_args(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(USAGE, file=sys.stderr, end="")
        return 1
    if show_help:
        print(USAGE, end="")
        return 0

    if input_json is None:
        if len(positionals) != 1:
            print(USAGE, file=sys.stderr, end="")
            return 1
    elif len(positionals) > 1:
        print(USAGE, file=sys.stderr, end="")
        return 1

    try:
        if positionals:
            research_id = validate_research_id(positionals[0])
        if input_json is not None:
            data = read_input_json(input_json)
        else:
            base = validate_base(os.environ.get("RESEARCH_API_BASE", ""))
            data = fetch_json(f"{base}/news/api/research/{research_id}")
        report = render_report(data)
        if check:
            print(json.dumps(summarize_report(data, report), sort_keys=True))
        elif to_stdout:
            sys.stdout.write(report.rstrip("\n") + "\n")
        else:
            write_report(report, output or "report.md")
    except (ValueError, ReportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not to_stdout and not check:
        print(f"{output or 'report.md'} written ({report.count(chr(10)) + 1} lines)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
