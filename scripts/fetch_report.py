#!/usr/bin/env python3
"""Fetch research report from the Telegram gateway worker and render report.md.

Usage:
  python fetch_report.py <research_id>
  python fetch_report.py [<research_id>] --input-json PATH
  python fetch_report.py ... --stdout   # print rendered report to stdout
  python fetch_report.py ... --check    # validate + JSON summary, write nothing
Environment:
  RESEARCH_API_BASE   worker base URL (required in network mode, no default)
"""
import html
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
MAX_DISCUSSIONS_LIMIT = 200
MAX_DISCUSSION_OFFSET_LIMIT = 10000
MAX_DISCUSSION_CHARS = 20000
MAX_NOTES_CHARS = 20000
MAX_BODY_CHARS = 20000
MAX_BODY_CHARS_LIMIT = 100000
MAX_CONTENT_LENGTH_LIMIT = 100000
MAX_PERSONA_LENGTH_LIMIT = 100000
MAX_PHASE_LENGTH_LIMIT = 100000
MAX_SEARCH_LENGTH_LIMIT = 100000
MAX_SEARCH_WORD_COUNT_LIMIT = 100000
MAX_CONTENT_WORD_COUNT_LIMIT = 100000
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


def _safe_url_text(value: str):
    """Return a collapsed http(s) URL with a host, or None if it is unsafe."""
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
    return text


def safe_url(value: str):
    """Return an escaped http(s) URL with a host, or None if it is unsafe."""
    text = _safe_url_text(value)
    if text is None:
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


def _validate_report_data(data):
    """Validate an API payload and return (research, dict-only discussions)."""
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
    return research, [d for d in discussions if isinstance(d, dict)]


_SLUG_STRIP_RE = re.compile(r"[^\w\- ]+")


def _slug_base(text: str) -> str:
    """Return a GitHub-style heading slug base from sanitized plain text."""
    cleaned = _SLUG_STRIP_RE.sub("", _collapse_whitespace(text).lower())
    return cleaned.replace(" ", "-")


def _unique_slug(base: str, seen) -> str:
    """Return base, or base-1/base-2/... when it has already been used."""
    slug = base
    if slug in seen:
        n = 1
        while f"{base}-{n}" in seen:
            n += 1
        slug = f"{base}-{n}"
    seen.add(slug)
    return slug


def _assign_heading_slugs(plain_headings, toc: bool):
    """Assign unique slugs in document order, accounting for the TOC heading."""
    seen = set()
    slugs = []
    nav_slug = None
    for i, plain in enumerate(plain_headings):
        if toc and i == 1:
            nav_slug = _unique_slug(_slug_base("目录"), seen)
        slugs.append(_unique_slug(_slug_base(plain), seen))
    if toc and nav_slug is None:
        nav_slug = _unique_slug(_slug_base("目录"), seen)
    return slugs, nav_slug


def _discussion_heading_parts(d: dict):
    """Return (markdown, plain, phase-markdown, phase-plain) heading fields."""
    persona = d.get("persona")
    if isinstance(persona, str) and persona in PERSONA_NAMES:
        p_plain = PERSONA_NAMES[persona]
        p_md = p_plain
    else:
        raw = persona if persona is not None else "?"
        p_plain = _collapse_whitespace(raw)
        p_md = one_line(raw)
    phase = d.get("phase")
    if isinstance(phase, str) and phase in PHASE_LABELS:
        ph_plain = PHASE_LABELS[phase]
        ph_md = ph_plain
    else:
        raw = phase if phase is not None else "?"
        ph_plain = _collapse_whitespace(raw)
        ph_md = one_line(raw)
    return p_md, p_plain, ph_md, ph_plain


def validate_max_discussions(value) -> int:
    """Validate a discussion render limit of 0..200 inclusive."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError("max_discussions must be an integer between 0 and 200")
    if value < 0 or value > MAX_DISCUSSIONS_LIMIT:
        raise ValueError("max_discussions must be between 0 and 200")
    return value


def validate_discussion_offset(value) -> int:
    """Validate a discussion offset of 0..10000 inclusive; None means 0."""
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "discussion_offset must be an integer between 0 and 10000"
        )
    if value < 0 or value > MAX_DISCUSSION_OFFSET_LIMIT:
        raise ValueError("discussion_offset must be between 0 and 10000")
    return value


def validate_max_body_chars(value) -> int:
    """Validate a body character limit of 0..100000 inclusive."""
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_body_chars must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_BODY_CHARS_LIMIT:
        raise ValueError("max_body_chars must be between 0 and 100000")
    return value


def validate_min_content_length(value):
    """Validate an optional minimum content length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "min_content_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_CONTENT_LENGTH_LIMIT:
        raise ValueError("min_content_length must be between 0 and 100000")
    return value


def validate_max_content_length(value):
    """Validate an optional maximum content length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_content_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_CONTENT_LENGTH_LIMIT:
        raise ValueError("max_content_length must be between 0 and 100000")
    return value


def validate_content_length_bounds(min_content_length, max_content_length):
    """Reject a minimum content length greater than a maximum one."""
    if (
        min_content_length is not None
        and max_content_length is not None
        and min_content_length > max_content_length
    ):
        raise ValueError(
            "min_content_length must not exceed max_content_length"
        )


def validate_min_persona_length(value):
    """Validate an optional minimum persona length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "min_persona_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_PERSONA_LENGTH_LIMIT:
        raise ValueError("min_persona_length must be between 0 and 100000")
    return value


def validate_max_persona_length(value):
    """Validate an optional maximum persona length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_persona_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_PERSONA_LENGTH_LIMIT:
        raise ValueError("max_persona_length must be between 0 and 100000")
    return value


def validate_persona_length_bounds(min_persona_length, max_persona_length):
    """Reject a minimum persona length greater than a maximum one."""
    if (
        min_persona_length is not None
        and max_persona_length is not None
        and min_persona_length > max_persona_length
    ):
        raise ValueError(
            "min_persona_length must not exceed max_persona_length"
        )


def validate_min_phase_length(value):
    """Validate an optional minimum phase length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "min_phase_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_PHASE_LENGTH_LIMIT:
        raise ValueError("min_phase_length must be between 0 and 100000")
    return value


def validate_max_phase_length(value):
    """Validate an optional maximum phase length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_phase_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_PHASE_LENGTH_LIMIT:
        raise ValueError("max_phase_length must be between 0 and 100000")
    return value


def validate_phase_length_bounds(min_phase_length, max_phase_length):
    """Reject a minimum phase length greater than a maximum one."""
    if (
        min_phase_length is not None
        and max_phase_length is not None
        and min_phase_length > max_phase_length
    ):
        raise ValueError(
            "min_phase_length must not exceed max_phase_length"
        )


def validate_min_search_length(value):
    """Validate an optional minimum search length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "min_search_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_SEARCH_LENGTH_LIMIT:
        raise ValueError("min_search_length must be between 0 and 100000")
    return value


def validate_max_search_length(value):
    """Validate an optional maximum search length of 0..100000 inclusive."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_search_length must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_SEARCH_LENGTH_LIMIT:
        raise ValueError("max_search_length must be between 0 and 100000")
    return value


def validate_search_length_bounds(min_search_length, max_search_length):
    """Reject a minimum search length greater than a maximum one."""
    if (
        min_search_length is not None
        and max_search_length is not None
        and min_search_length > max_search_length
    ):
        raise ValueError(
            "min_search_length must not exceed max_search_length"
        )


def validate_min_search_word_count(value):
    """Validate an optional minimum search word count of 0..100000."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "min_search_word_count must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_SEARCH_WORD_COUNT_LIMIT:
        raise ValueError(
            "min_search_word_count must be between 0 and 100000"
        )
    return value


def validate_max_search_word_count(value):
    """Validate an optional maximum search word count of 0..100000."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_search_word_count must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_SEARCH_WORD_COUNT_LIMIT:
        raise ValueError(
            "max_search_word_count must be between 0 and 100000"
        )
    return value


def validate_search_word_count_bounds(
    min_search_word_count, max_search_word_count
):
    """Reject a minimum search word count greater than a maximum one."""
    if (
        min_search_word_count is not None
        and max_search_word_count is not None
        and min_search_word_count > max_search_word_count
    ):
        raise ValueError(
            "min_search_word_count must not exceed max_search_word_count"
        )


def validate_min_content_word_count(value):
    """Validate an optional minimum content word count of 0..100000."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "min_content_word_count must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_CONTENT_WORD_COUNT_LIMIT:
        raise ValueError(
            "min_content_word_count must be between 0 and 100000"
        )
    return value


def validate_max_content_word_count(value):
    """Validate an optional maximum content word count of 0..100000."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(
            "max_content_word_count must be an integer between 0 and 100000"
        )
    if value < 0 or value > MAX_CONTENT_WORD_COUNT_LIMIT:
        raise ValueError(
            "max_content_word_count must be between 0 and 100000"
        )
    return value


def validate_content_word_count_bounds(
    min_content_word_count, max_content_word_count
):
    """Reject a minimum content word count greater than a maximum one."""
    if (
        min_content_word_count is not None
        and max_content_word_count is not None
        and min_content_word_count > max_content_word_count
    ):
        raise ValueError(
            "min_content_word_count must not exceed max_content_word_count"
        )


def validate_exact_length_filter_values(value, name: str):
    """Validate an optional exact-length filter list of integers 0..100000."""
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(
            f"{name} must be a non-empty list of integers between 0 and 100000"
        )
    values = list(value)
    if not values:
        raise ValueError(
            f"{name} must be a non-empty list of integers between 0 and 100000"
        )
    for item in values:
        if isinstance(item, bool) or not isinstance(item, int):
            raise ValueError(
                f"{name} must be a list of integers between 0 and 100000"
            )
        if item < 0 or item > MAX_CONTENT_LENGTH_LIMIT:
            raise ValueError(
                f"{name} must be a list of integers between 0 and 100000"
            )
    return values


def validate_filter_values(value, name: str):
    """Validate an optional exact-match filter list of non-empty strings."""
    if value is None:
        return None
    if isinstance(value, str) or not isinstance(value, (list, tuple)):
        raise ValueError(f"{name} must be a non-empty list of non-empty strings")
    values = list(value)
    if not values:
        raise ValueError(f"{name} must be a non-empty list of non-empty strings")
    for item in values:
        if not isinstance(item, str) or not item:
            raise ValueError(f"{name} values must be non-empty strings")
    return values


SORT_DISCUSSIONS_VALUES = (
    "original",
    "persona",
    "phase",
    "content",
    "content-length",
    "persona-length",
    "phase-length",
)


def validate_sort_discussions(value):
    """Validate an optional discussion sort key."""
    if value is None:
        return None
    if value not in SORT_DISCUSSIONS_VALUES:
        raise ValueError(
            "sort_discussions must be original, persona, phase, content, content-length, persona-length, or phase-length"
        )
    return value


def validate_dedupe_discussions(value):
    """Validate the optional exact-duplicate discussion filter flag."""
    if not isinstance(value, bool):
        raise ValueError("dedupe_discussions must be a boolean")
    return value


def validate_reverse_discussions(value):
    """Validate the optional discussion reversal flag."""
    if not isinstance(value, bool):
        raise ValueError("reverse_discussions must be a boolean")
    return value


def validate_case_sensitive_search(value):
    """Validate the optional case-sensitive discussion search flag."""
    if not isinstance(value, bool):
        raise ValueError("case_sensitive_search must be a boolean")
    return value


def _reverse_discussions(discussions, reverse_discussions):
    """Reverse discussion order when requested (after sort, before cap)."""
    if not reverse_discussions:
        return discussions
    return list(reversed(discussions))


def _dedupe_discussions(discussions, dedupe_discussions):
    """Drop exact duplicate raw (persona, phase, content) triples.

    Only entries where all three fields are strings participate; entries
    with a missing or non-string field are always kept. The first exact
    occurrence is kept and comparison is case-sensitive.
    """
    if not dedupe_discussions:
        return discussions
    seen = set()
    deduped = []
    for d in discussions:
        persona = d.get("persona")
        phase = d.get("phase")
        content = d.get("content")
        if (
            isinstance(persona, str)
            and isinstance(phase, str)
            and isinstance(content, str)
        ):
            key = (persona, phase, content)
            if key in seen:
                continue
            seen.add(key)
        deduped.append(d)
    return deduped


def _sort_discussions(discussions, sort_discussions):
    """Stable-sort by raw persona/phase/content or their lengths; non-strings last.

    "original" (and None) keeps the existing order. "persona", "phase", and
    "content" sort by ascending raw string value (case-sensitive).
    "content-length", "persona-length", and "phase-length" sort by ascending
    length of the raw content, persona, or phase string respectively. Sorting
    is stable, so equal keys and non-string entries keep their relative order.
    """
    if sort_discussions in (None, "original"):
        return discussions
    key = sort_discussions
    field = {
        "content-length": "content",
        "persona-length": "persona",
        "phase-length": "phase",
    }.get(key, key)
    length_sort = key in (
        "content-length",
        "persona-length",
        "phase-length",
    )

    def sort_key(d):
        raw = d.get(field)
        if isinstance(raw, str):
            if length_sort:
                return (0, len(raw))
            return (0, raw)
        return (1, 0 if length_sort else "")

    return sorted(discussions, key=sort_key)


def _filter_discussions(
    discussions,
    persona=None,
    phase=None,
    exclude_persona=None,
    exclude_phase=None,
    content=None,
    exclude_content=None,
    search=None,
    exclude_search=None,
    search_starts_with=None,
    exclude_search_starts_with=None,
    search_ends_with=None,
    exclude_search_ends_with=None,
    search_contains=None,
    exclude_search_contains=None,
    min_content_length=None,
    max_content_length=None,
    min_persona_length=None,
    max_persona_length=None,
    min_phase_length=None,
    max_phase_length=None,
    min_search_length=None,
    max_search_length=None,
    min_search_word_count=None,
    max_search_word_count=None,
    min_content_word_count=None,
    max_content_word_count=None,
    persona_length=None,
    phase_length=None,
    content_length=None,
    exclude_persona_length=None,
    exclude_phase_length=None,
    exclude_content_length=None,
    search_length=None,
    exclude_search_length=None,
    search_word_count=None,
    exclude_search_word_count=None,
    content_word_count=None,
    exclude_content_word_count=None,
    persona_contains=None,
    phase_contains=None,
    exclude_persona_contains=None,
    exclude_phase_contains=None,
    content_contains=None,
    content_starts_with=None,
    content_ends_with=None,
    exclude_content_contains=None,
    exclude_content_starts_with=None,
    exclude_content_ends_with=None,
    persona_starts_with=None,
    phase_starts_with=None,
    persona_ends_with=None,
    phase_ends_with=None,
    exclude_persona_starts_with=None,
    exclude_phase_starts_with=None,
    exclude_persona_ends_with=None,
    exclude_phase_ends_with=None,
    case_sensitive_search=False,
):
    """Return discussions matching exact raw persona/phase/content values.

    Include values in one dimension are OR-ed and dimensions are AND-ed;
    excludes are applied after includes, with multiple values in one
    dimension OR-ed and dimensions AND-ed. Non-string raw values never
    match an include filter and are never excluded by an exclude filter.
    Content exact-match values are case-sensitive and match only the raw
    content string; missing or non-string content never matches and is
    never excluded.
    Content/persona/phase-length bounds are inclusive and exclude missing or
    non-string values when either bound is set. Contains values are
    case-sensitive literal substrings OR-ed within a dimension and AND-ed
    across dimensions; missing or non-string fields never match when set.
    Exclude-contains values are case-sensitive literal substrings OR-ed within
    a dimension and across dimensions (drop if either dimension matches);
    missing or non-string fields never match. Content-contains and
    exclude-content-contains apply the same case-sensitive substring matching
    to the content field only, OR-ed across values; missing or non-string
    content never matches and is never excluded. Exclude-content-starts-with
    and exclude-content-ends-with apply the same case-sensitive prefix/suffix
    checking to the content field only, OR-ed across values; missing or
    non-string content never matches and is never excluded. Content-starts-with
    and content-ends-with apply the same case-sensitive prefix/suffix matching to
    the content field only, OR-ed across values and AND-ed with each other;
    missing or non-string content never matches. Starts-with values are
    case-sensitive literal prefixes OR-ed within a dimension and AND-ed
    across dimensions; missing or non-string fields never match when set.
    Exclude-starts-with values are case-sensitive literal prefixes OR-ed
    within a dimension and across dimensions (drop if either dimension
    matches); missing or non-string fields never match.
    Ends-with values are case-sensitive literal suffixes OR-ed within a
    dimension and AND-ed across dimensions; missing or non-string fields
    never match when set. Exclude-ends-with values are case-sensitive
    literal suffixes OR-ed within a dimension and across dimensions (drop if
    either dimension matches); missing or non-string fields never match.
    Exclude-length values are OR-ed within a dimension and AND-ed across
    dimensions (drop if any enabled dimension matches); missing or non-string
    fields are never excluded and an empty string has length 0.
    Search-length bounds match when any string raw persona, phase, or content
    field has a length satisfying both set bounds for that same field; missing
    or non-string fields never satisfy them. Search-length values match when
    any string raw persona, phase, or content field has a length equal to any
    listed value; exclude-search-length drops when any such field matches.
    Missing or non-string fields never match and are never excluded.
    Search-word-count values match when any string raw persona, phase, or
    content field has a whitespace-split word count (str.split()) equal to any
    listed value; exclude-search-word-count drops when any such field matches.
    Missing or non-string fields never match and are never excluded.
    Content-word-count values match when the raw content string has a
    whitespace-split word count (str.split()) equal to any listed value;
    exclude-content-word-count drops when the content word count matches.
    Missing or non-string content never matches and is never excluded.
    Search-word-count bounds match when any string raw persona, phase, or
    content field has a whitespace-split word count (str.split()) satisfying
    both set bounds for that same field; missing or non-string fields never
    satisfy them.
    Content-word-count bounds match when the raw content string has a
    whitespace-split word count (str.split()) satisfying both set bounds;
    missing or non-string content never matches.
    """
    if (
        persona is None
        and phase is None
        and exclude_persona is None
        and exclude_phase is None
        and content is None
        and exclude_content is None
        and search is None
        and exclude_search is None
        and search_starts_with is None
        and exclude_search_starts_with is None
        and search_ends_with is None
        and exclude_search_ends_with is None
        and search_contains is None
        and exclude_search_contains is None
        and min_content_length is None
        and max_content_length is None
        and min_persona_length is None
        and max_persona_length is None
        and min_phase_length is None
        and max_phase_length is None
        and min_search_length is None
        and max_search_length is None
        and min_search_word_count is None
        and max_search_word_count is None
        and min_content_word_count is None
        and max_content_word_count is None
        and persona_length is None
        and phase_length is None
        and content_length is None
        and persona_contains is None
        and phase_contains is None
        and exclude_persona_contains is None
        and exclude_phase_contains is None
        and content_contains is None
        and content_starts_with is None
        and content_ends_with is None
        and exclude_content_contains is None
        and exclude_content_starts_with is None
        and exclude_content_ends_with is None
        and persona_starts_with is None
        and phase_starts_with is None
        and persona_ends_with is None
        and phase_ends_with is None
        and exclude_persona_starts_with is None
        and exclude_phase_starts_with is None
        and exclude_persona_ends_with is None
        and exclude_phase_ends_with is None
        and exclude_persona_length is None
        and exclude_phase_length is None
        and exclude_content_length is None
        and search_length is None
        and exclude_search_length is None
        and search_word_count is None
        and exclude_search_word_count is None
        and content_word_count is None
        and exclude_content_word_count is None
    ):
        return discussions
    persona_values = set(persona) if persona is not None else None
    phase_values = set(phase) if phase is not None else None
    exclude_persona_values = (
        set(exclude_persona) if exclude_persona is not None else None
    )
    exclude_phase_values = (
        set(exclude_phase) if exclude_phase is not None else None
    )
    content_values = set(content) if content is not None else None
    exclude_content_values = (
        set(exclude_content) if exclude_content is not None else None
    )
    persona_length_values = (
        set(persona_length) if persona_length is not None else None
    )
    phase_length_values = (
        set(phase_length) if phase_length is not None else None
    )
    content_length_values = (
        set(content_length) if content_length is not None else None
    )
    exclude_persona_length_values = (
        set(exclude_persona_length)
        if exclude_persona_length is not None
        else None
    )
    exclude_phase_length_values = (
        set(exclude_phase_length)
        if exclude_phase_length is not None
        else None
    )
    exclude_content_length_values = (
        set(exclude_content_length)
        if exclude_content_length is not None
        else None
    )
    search_length_values = (
        set(search_length) if search_length is not None else None
    )
    exclude_search_length_values = (
        set(exclude_search_length)
        if exclude_search_length is not None
        else None
    )
    search_word_count_values = (
        set(search_word_count) if search_word_count is not None else None
    )
    exclude_search_word_count_values = (
        set(exclude_search_word_count)
        if exclude_search_word_count is not None
        else None
    )
    content_word_count_values = (
        set(content_word_count) if content_word_count is not None else None
    )
    exclude_content_word_count_values = (
        set(exclude_content_word_count)
        if exclude_content_word_count is not None
        else None
    )
    search_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in search
        ]
        if search is not None
        else None
    )
    exclude_search_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in exclude_search
        ]
        if exclude_search is not None
        else None
    )
    search_starts_with_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in search_starts_with
        ]
        if search_starts_with is not None
        else None
    )
    exclude_search_starts_with_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in exclude_search_starts_with
        ]
        if exclude_search_starts_with is not None
        else None
    )
    search_ends_with_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in search_ends_with
        ]
        if search_ends_with is not None
        else None
    )
    exclude_search_ends_with_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in exclude_search_ends_with
        ]
        if exclude_search_ends_with is not None
        else None
    )
    search_contains_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in search_contains
        ]
        if search_contains is not None
        else None
    )
    exclude_search_contains_terms = (
        [
            term if case_sensitive_search else term.casefold()
            for term in exclude_search_contains
        ]
        if exclude_search_contains is not None
        else None
    )
    filtered = []
    for d in discussions:
        if persona_values is not None:
            raw_persona = d.get("persona")
            if (
                not isinstance(raw_persona, str)
                or raw_persona not in persona_values
            ):
                continue
        if phase_values is not None:
            raw_phase = d.get("phase")
            if (
                not isinstance(raw_phase, str)
                or raw_phase not in phase_values
            ):
                continue
        if content_values is not None:
            raw_content = d.get("content")
            if (
                not isinstance(raw_content, str)
                or raw_content not in content_values
            ):
                continue
        if persona_contains is not None:
            raw_persona = d.get("persona")
            if not isinstance(raw_persona, str) or not any(
                term in raw_persona for term in persona_contains
            ):
                continue
        if phase_contains is not None:
            raw_phase = d.get("phase")
            if not isinstance(raw_phase, str) or not any(
                term in raw_phase for term in phase_contains
            ):
                continue
        if content_contains is not None:
            raw_content = d.get("content")
            if not isinstance(raw_content, str) or not any(
                term in raw_content for term in content_contains
            ):
                continue
        if content_starts_with is not None:
            raw_content = d.get("content")
            if not isinstance(raw_content, str) or not any(
                raw_content.startswith(term) for term in content_starts_with
            ):
                continue
        if content_ends_with is not None:
            raw_content = d.get("content")
            if not isinstance(raw_content, str) or not any(
                raw_content.endswith(term) for term in content_ends_with
            ):
                continue
        if persona_starts_with is not None:
            raw_persona = d.get("persona")
            if not isinstance(raw_persona, str) or not any(
                raw_persona.startswith(term) for term in persona_starts_with
            ):
                continue
        if phase_starts_with is not None:
            raw_phase = d.get("phase")
            if not isinstance(raw_phase, str) or not any(
                raw_phase.startswith(term) for term in phase_starts_with
            ):
                continue
        if persona_ends_with is not None:
            raw_persona = d.get("persona")
            if not isinstance(raw_persona, str) or not any(
                raw_persona.endswith(term) for term in persona_ends_with
            ):
                continue
        if phase_ends_with is not None:
            raw_phase = d.get("phase")
            if not isinstance(raw_phase, str) or not any(
                raw_phase.endswith(term) for term in phase_ends_with
            ):
                continue
        if exclude_persona_contains is not None:
            raw_persona = d.get("persona")
            if isinstance(raw_persona, str) and any(
                term in raw_persona for term in exclude_persona_contains
            ):
                continue
        if exclude_phase_contains is not None:
            raw_phase = d.get("phase")
            if isinstance(raw_phase, str) and any(
                term in raw_phase for term in exclude_phase_contains
            ):
                continue
        if exclude_content_contains is not None:
            raw_content = d.get("content")
            if isinstance(raw_content, str) and any(
                term in raw_content for term in exclude_content_contains
            ):
                continue
        if exclude_content_starts_with is not None:
            raw_content = d.get("content")
            if isinstance(raw_content, str) and any(
                raw_content.startswith(term)
                for term in exclude_content_starts_with
            ):
                continue
        if exclude_content_ends_with is not None:
            raw_content = d.get("content")
            if isinstance(raw_content, str) and any(
                raw_content.endswith(term)
                for term in exclude_content_ends_with
            ):
                continue
        if exclude_persona_starts_with is not None:
            raw_persona = d.get("persona")
            if isinstance(raw_persona, str) and any(
                raw_persona.startswith(term)
                for term in exclude_persona_starts_with
            ):
                continue
        if exclude_phase_starts_with is not None:
            raw_phase = d.get("phase")
            if isinstance(raw_phase, str) and any(
                raw_phase.startswith(term)
                for term in exclude_phase_starts_with
            ):
                continue
        if exclude_persona_ends_with is not None:
            raw_persona = d.get("persona")
            if isinstance(raw_persona, str) and any(
                raw_persona.endswith(term)
                for term in exclude_persona_ends_with
            ):
                continue
        if exclude_phase_ends_with is not None:
            raw_phase = d.get("phase")
            if isinstance(raw_phase, str) and any(
                raw_phase.endswith(term)
                for term in exclude_phase_ends_with
            ):
                continue
        if exclude_persona_values is not None:
            raw_persona = d.get("persona")
            if (
                isinstance(raw_persona, str)
                and raw_persona in exclude_persona_values
            ):
                continue
        if exclude_phase_values is not None:
            raw_phase = d.get("phase")
            if (
                isinstance(raw_phase, str)
                and raw_phase in exclude_phase_values
            ):
                continue
        if exclude_content_values is not None:
            raw_content = d.get("content")
            if (
                isinstance(raw_content, str)
                and raw_content in exclude_content_values
            ):
                continue
        if search_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if not all(
                any(term in haystack for haystack in haystacks)
                for term in search_terms
            ):
                continue
        if exclude_search_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if any(
                term in haystack
                for term in exclude_search_terms
                for haystack in haystacks
            ):
                continue
        if search_starts_with_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if not any(
                haystack.startswith(term)
                for term in search_starts_with_terms
                for haystack in haystacks
            ):
                continue
        if exclude_search_starts_with_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if any(
                haystack.startswith(term)
                for term in exclude_search_starts_with_terms
                for haystack in haystacks
            ):
                continue
        if search_ends_with_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if not any(
                haystack.endswith(term)
                for term in search_ends_with_terms
                for haystack in haystacks
            ):
                continue
        if exclude_search_ends_with_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if any(
                haystack.endswith(term)
                for term in exclude_search_ends_with_terms
                for haystack in haystacks
            ):
                continue
        if search_contains_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if not any(
                term in haystack
                for term in search_contains_terms
                for haystack in haystacks
            ):
                continue
        if exclude_search_contains_terms is not None:
            haystacks = [
                d.get(field) if case_sensitive_search else d.get(field).casefold()
                for field in ("persona", "phase", "content")
                if isinstance(d.get(field), str)
            ]
            if any(
                term in haystack
                for term in exclude_search_contains_terms
                for haystack in haystacks
            ):
                continue
        if min_content_length is not None or max_content_length is not None:
            raw_content = d.get("content")
            if not isinstance(raw_content, str):
                continue
            content_length = len(raw_content)
            if (
                min_content_length is not None
                and content_length < min_content_length
            ):
                continue
            if (
                max_content_length is not None
                and content_length > max_content_length
            ):
                continue
        if min_persona_length is not None or max_persona_length is not None:
            raw_persona = d.get("persona")
            if not isinstance(raw_persona, str):
                continue
            persona_length = len(raw_persona)
            if (
                min_persona_length is not None
                and persona_length < min_persona_length
            ):
                continue
            if (
                max_persona_length is not None
                and persona_length > max_persona_length
            ):
                continue
        if min_phase_length is not None or max_phase_length is not None:
            raw_phase = d.get("phase")
            if not isinstance(raw_phase, str):
                continue
            phase_length = len(raw_phase)
            if (
                min_phase_length is not None
                and phase_length < min_phase_length
            ):
                continue
            if (
                max_phase_length is not None
                and phase_length > max_phase_length
            ):
                continue
        if content_length_values is not None:
            raw_content = d.get("content")
            if (
                not isinstance(raw_content, str)
                or len(raw_content) not in content_length_values
            ):
                continue
        if persona_length_values is not None:
            raw_persona = d.get("persona")
            if (
                not isinstance(raw_persona, str)
                or len(raw_persona) not in persona_length_values
            ):
                continue
        if phase_length_values is not None:
            raw_phase = d.get("phase")
            if (
                not isinstance(raw_phase, str)
                or len(raw_phase) not in phase_length_values
            ):
                continue
        if exclude_persona_length_values is not None:
            raw_persona = d.get("persona")
            if (
                isinstance(raw_persona, str)
                and len(raw_persona) in exclude_persona_length_values
            ):
                continue
        if exclude_phase_length_values is not None:
            raw_phase = d.get("phase")
            if (
                isinstance(raw_phase, str)
                and len(raw_phase) in exclude_phase_length_values
            ):
                continue
        if exclude_content_length_values is not None:
            raw_content = d.get("content")
            if (
                isinstance(raw_content, str)
                and len(raw_content) in exclude_content_length_values
            ):
                continue
        if min_search_length is not None or max_search_length is not None:
            matched_search_bounds = False
            for raw in (
                d.get("persona"),
                d.get("phase"),
                d.get("content"),
            ):
                if not isinstance(raw, str):
                    continue
                raw_length = len(raw)
                if (
                    (
                        min_search_length is None
                        or raw_length >= min_search_length
                    )
                    and (
                        max_search_length is None
                        or raw_length <= max_search_length
                    )
                ):
                    matched_search_bounds = True
                    break
            if not matched_search_bounds:
                continue
        if (
            search_length_values is not None
            or exclude_search_length_values is not None
        ):
            raw_lengths = [
                len(raw)
                for raw in (
                    d.get("persona"),
                    d.get("phase"),
                    d.get("content"),
                )
                if isinstance(raw, str)
            ]
            if search_length_values is not None and not any(
                length in search_length_values for length in raw_lengths
            ):
                continue
            if exclude_search_length_values is not None and any(
                length in exclude_search_length_values
                for length in raw_lengths
            ):
                continue
        if (
            search_word_count_values is not None
            or exclude_search_word_count_values is not None
        ):
            raw_word_counts = [
                len(raw.split())
                for raw in (
                    d.get("persona"),
                    d.get("phase"),
                    d.get("content"),
                )
                if isinstance(raw, str)
            ]
            if search_word_count_values is not None and not any(
                count in search_word_count_values
                for count in raw_word_counts
            ):
                continue
            if exclude_search_word_count_values is not None and any(
                count in exclude_search_word_count_values
                for count in raw_word_counts
            ):
                continue
        if (
            content_word_count_values is not None
            or exclude_content_word_count_values is not None
        ):
            raw_content = d.get("content")
            raw_content_word_count = (
                len(raw_content.split())
                if isinstance(raw_content, str)
                else None
            )
            if content_word_count_values is not None and (
                raw_content_word_count is None
                or raw_content_word_count not in content_word_count_values
            ):
                continue
            if (
                exclude_content_word_count_values is not None
                and raw_content_word_count is not None
                and raw_content_word_count
                in exclude_content_word_count_values
            ):
                continue
        if (
            min_content_word_count is not None
            or max_content_word_count is not None
        ):
            raw_content = d.get("content")
            if not isinstance(raw_content, str):
                continue
            raw_content_word_count = len(raw_content.split())
            if (
                min_content_word_count is not None
                and raw_content_word_count < min_content_word_count
            ):
                continue
            if (
                max_content_word_count is not None
                and raw_content_word_count > max_content_word_count
            ):
                continue
        if (
            min_search_word_count is not None
            or max_search_word_count is not None
        ):
            matched_search_word_bounds = False
            for raw in (
                d.get("persona"),
                d.get("phase"),
                d.get("content"),
            ):
                if not isinstance(raw, str):
                    continue
                raw_word_count = len(raw.split())
                if (
                    (
                        min_search_word_count is None
                        or raw_word_count >= min_search_word_count
                    )
                    and (
                        max_search_word_count is None
                        or raw_word_count <= max_search_word_count
                    )
                ):
                    matched_search_word_bounds = True
                    break
            if not matched_search_word_bounds:
                continue
        filtered.append(d)
    return filtered


def render_report(
    data: dict,
    toc: bool = False,
    max_discussions: int = MAX_DISCUSSIONS,
    max_body_chars: int = MAX_BODY_CHARS,
    persona=None,
    phase=None,
    exclude_persona=None,
    exclude_phase=None,
    content=None,
    exclude_content=None,
    sort_discussions=None,
    search=None,
    exclude_search=None,
    search_starts_with=None,
    exclude_search_starts_with=None,
    search_ends_with=None,
    exclude_search_ends_with=None,
    search_contains=None,
    exclude_search_contains=None,
    dedupe_discussions: bool = False,
    reverse_discussions: bool = False,
    discussion_offset=None,
    min_content_length=None,
    max_content_length=None,
    min_persona_length=None,
    max_persona_length=None,
    min_phase_length=None,
    max_phase_length=None,
    min_search_length=None,
    max_search_length=None,
    min_search_word_count=None,
    max_search_word_count=None,
    min_content_word_count=None,
    max_content_word_count=None,
    persona_length=None,
    phase_length=None,
    content_length=None,
    exclude_persona_length=None,
    exclude_phase_length=None,
    exclude_content_length=None,
    search_length=None,
    exclude_search_length=None,
    search_word_count=None,
    exclude_search_word_count=None,
    content_word_count=None,
    exclude_content_word_count=None,
    persona_contains=None,
    phase_contains=None,
    exclude_persona_contains=None,
    exclude_phase_contains=None,
    content_contains=None,
    content_starts_with=None,
    content_ends_with=None,
    exclude_content_contains=None,
    exclude_content_starts_with=None,
    exclude_content_ends_with=None,
    exclude_persona_starts_with=None,
    exclude_phase_starts_with=None,
    persona_starts_with=None,
    phase_starts_with=None,
    persona_ends_with=None,
    phase_ends_with=None,
    exclude_persona_ends_with=None,
    exclude_phase_ends_with=None,
    case_sensitive_search: bool = False,
) -> str:
    """Validate an API payload and render it as report.md text."""
    max_discussions = validate_max_discussions(max_discussions)
    max_body_chars = validate_max_body_chars(max_body_chars)
    persona = validate_filter_values(persona, "persona")
    phase = validate_filter_values(phase, "phase")
    content = validate_filter_values(content, "content")
    exclude_content = validate_filter_values(
        exclude_content, "exclude_content"
    )
    persona_contains = validate_filter_values(
        persona_contains, "persona_contains"
    )
    phase_contains = validate_filter_values(
        phase_contains, "phase_contains"
    )
    exclude_persona_contains = validate_filter_values(
        exclude_persona_contains, "exclude_persona_contains"
    )
    exclude_phase_contains = validate_filter_values(
        exclude_phase_contains, "exclude_phase_contains"
    )
    content_contains = validate_filter_values(
        content_contains, "content_contains"
    )
    content_starts_with = validate_filter_values(
        content_starts_with, "content_starts_with"
    )
    content_ends_with = validate_filter_values(
        content_ends_with, "content_ends_with"
    )
    exclude_content_contains = validate_filter_values(
        exclude_content_contains, "exclude_content_contains"
    )
    exclude_content_starts_with = validate_filter_values(
        exclude_content_starts_with, "exclude_content_starts_with"
    )
    exclude_content_ends_with = validate_filter_values(
        exclude_content_ends_with, "exclude_content_ends_with"
    )
    exclude_persona_starts_with = validate_filter_values(
        exclude_persona_starts_with, "exclude_persona_starts_with"
    )
    exclude_phase_starts_with = validate_filter_values(
        exclude_phase_starts_with, "exclude_phase_starts_with"
    )
    exclude_persona_ends_with = validate_filter_values(
        exclude_persona_ends_with, "exclude_persona_ends_with"
    )
    exclude_phase_ends_with = validate_filter_values(
        exclude_phase_ends_with, "exclude_phase_ends_with"
    )
    persona_starts_with = validate_filter_values(
        persona_starts_with, "persona_starts_with"
    )
    phase_starts_with = validate_filter_values(
        phase_starts_with, "phase_starts_with"
    )
    persona_ends_with = validate_filter_values(
        persona_ends_with, "persona_ends_with"
    )
    phase_ends_with = validate_filter_values(
        phase_ends_with, "phase_ends_with"
    )
    exclude_persona = validate_filter_values(
        exclude_persona, "exclude_persona"
    )
    exclude_phase = validate_filter_values(exclude_phase, "exclude_phase")
    sort_discussions = validate_sort_discussions(sort_discussions)
    search = validate_filter_values(search, "search")
    exclude_search = validate_filter_values(
        exclude_search, "exclude_search"
    )
    search_starts_with = validate_filter_values(
        search_starts_with, "search_starts_with"
    )
    exclude_search_starts_with = validate_filter_values(
        exclude_search_starts_with, "exclude_search_starts_with"
    )
    search_ends_with = validate_filter_values(
        search_ends_with, "search_ends_with"
    )
    exclude_search_ends_with = validate_filter_values(
        exclude_search_ends_with, "exclude_search_ends_with"
    )
    search_contains = validate_filter_values(
        search_contains, "search_contains"
    )
    exclude_search_contains = validate_filter_values(
        exclude_search_contains, "exclude_search_contains"
    )
    dedupe_discussions = validate_dedupe_discussions(dedupe_discussions)
    reverse_discussions = validate_reverse_discussions(reverse_discussions)
    case_sensitive_search = validate_case_sensitive_search(
        case_sensitive_search
    )
    offset_provided = discussion_offset is not None
    discussion_offset = validate_discussion_offset(discussion_offset)
    min_content_length = validate_min_content_length(min_content_length)
    max_content_length = validate_max_content_length(max_content_length)
    validate_content_length_bounds(min_content_length, max_content_length)
    min_persona_length = validate_min_persona_length(min_persona_length)
    max_persona_length = validate_max_persona_length(max_persona_length)
    validate_persona_length_bounds(min_persona_length, max_persona_length)
    min_phase_length = validate_min_phase_length(min_phase_length)
    max_phase_length = validate_max_phase_length(max_phase_length)
    validate_phase_length_bounds(min_phase_length, max_phase_length)
    min_search_length = validate_min_search_length(min_search_length)
    max_search_length = validate_max_search_length(max_search_length)
    validate_search_length_bounds(min_search_length, max_search_length)
    min_search_word_count = validate_min_search_word_count(
        min_search_word_count
    )
    max_search_word_count = validate_max_search_word_count(
        max_search_word_count
    )
    validate_search_word_count_bounds(
        min_search_word_count, max_search_word_count
    )
    min_content_word_count = validate_min_content_word_count(
        min_content_word_count
    )
    max_content_word_count = validate_max_content_word_count(
        max_content_word_count
    )
    validate_content_word_count_bounds(
        min_content_word_count, max_content_word_count
    )
    persona_length = validate_exact_length_filter_values(
        persona_length, "persona_length"
    )
    phase_length = validate_exact_length_filter_values(
        phase_length, "phase_length"
    )
    content_length = validate_exact_length_filter_values(
        content_length, "content_length"
    )
    exclude_persona_length = validate_exact_length_filter_values(
        exclude_persona_length, "exclude_persona_length"
    )
    exclude_phase_length = validate_exact_length_filter_values(
        exclude_phase_length, "exclude_phase_length"
    )
    exclude_content_length = validate_exact_length_filter_values(
        exclude_content_length, "exclude_content_length"
    )
    search_length = validate_exact_length_filter_values(
        search_length, "search_length"
    )
    exclude_search_length = validate_exact_length_filter_values(
        exclude_search_length, "exclude_search_length"
    )
    search_word_count = validate_exact_length_filter_values(
        search_word_count, "search_word_count"
    )
    exclude_search_word_count = validate_exact_length_filter_values(
        exclude_search_word_count, "exclude_search_word_count"
    )
    content_word_count = validate_exact_length_filter_values(
        content_word_count, "content_word_count"
    )
    exclude_content_word_count = validate_exact_length_filter_values(
        exclude_content_word_count, "exclude_content_word_count"
    )
    r, discussions = _validate_report_data(data)
    discussions = _sort_discussions(
        _dedupe_discussions(
            _filter_discussions(
                discussions,
                persona,
                phase,
                exclude_persona,
                exclude_phase,
                content,
                exclude_content,
                search,
                exclude_search,
                search_starts_with,
                exclude_search_starts_with,
                search_ends_with,
                exclude_search_ends_with,
                search_contains,
                exclude_search_contains,
                min_content_length,
                max_content_length,
                min_persona_length,
                max_persona_length,
                min_phase_length,
                max_phase_length,
                min_search_length,
                max_search_length,
                min_search_word_count,
                max_search_word_count,
                min_content_word_count,
                max_content_word_count,
                persona_length,
                phase_length,
                content_length,
                exclude_persona_length,
                exclude_phase_length,
                exclude_content_length,
                search_length,
                exclude_search_length,
                search_word_count,
                exclude_search_word_count,
                content_word_count,
                exclude_content_word_count,
                persona_contains,
                phase_contains,
                exclude_persona_contains,
                exclude_phase_contains,
                content_contains,
                content_starts_with,
                content_ends_with,
                exclude_content_contains,
                exclude_content_starts_with,
                exclude_content_ends_with,
                persona_starts_with,
                phase_starts_with,
                persona_ends_with,
                phase_ends_with,
                exclude_persona_starts_with,
                exclude_phase_starts_with,
                exclude_persona_ends_with,
                exclude_phase_ends_with,
                case_sensitive_search,
            ),
            dedupe_discussions,
        ),
        sort_discussions,
    )
    discussions = _reverse_discussions(discussions, reverse_discussions)
    title_md = f"研究项目：{one_line(r.get('project_name'))}"
    title_plain = f"研究项目：{_collapse_whitespace(r.get('project_name'))}"

    notes_present = bool(r.get("notes"))
    notes = (
        clip_body_text(r["notes"], max_body_chars) if notes_present else None
    )

    rendered_discussions = []
    if discussions:
        for d in discussions[discussion_offset:][:max_discussions]:
            p_md, p_plain, ph_md, ph_plain = _discussion_heading_parts(d)
            content = clip_body_text(d.get("content", ""), max_body_chars)
            rendered_discussions.append(
                (f"{p_md} · {ph_md}", f"{p_plain} · {ph_plain}", content)
            )

    headings = [(1, title_md, title_plain)]
    if notes_present:
        headings.append((2, "研究目标", "研究目标"))
    if discussions:
        headings.append((2, "三角色辩论记录", "三角色辩论记录"))
        for md_heading, plain_heading, _ in rendered_discussions:
            headings.append((3, md_heading, plain_heading))

    slugs = []
    if toc:
        slugs, _ = _assign_heading_slugs([h[2] for h in headings], True)

    lines = [
        f"# {title_md}",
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
    if toc:
        lines += ["", "## 目录", ""]
        for (level, md_heading, _), slug in zip(headings, slugs):
            indent = "  " * (level - 1)
            lines.append(f"{indent}- [{md_heading}](#{slug})")
    if notes_present:
        lines += ["", "## 研究目标", esc_md(notes)]

    if discussions:
        lines += ["", "## 三角色辩论记录", ""]
        for md_heading, _, content in rendered_discussions:
            lines += [
                f"### {md_heading}",
                "",
                esc_md(content) or "（无内容）",
                "",
            ]
        remaining = len(discussions) - len(rendered_discussions)
        if remaining > 0:
            lines += [f"（另有 {remaining} 条记录未渲染）", ""]

    return "\n".join(lines)


def _render_text_line(text: str) -> str:
    """Normalize untrusted text to one literal plain-text line."""
    return _collapse_whitespace(text)


def render_report_text(
    data: dict,
    toc: bool = False,
    max_discussions: int = MAX_DISCUSSIONS,
    max_body_chars: int = MAX_BODY_CHARS,
    persona=None,
    phase=None,
    exclude_persona=None,
    exclude_phase=None,
    content=None,
    exclude_content=None,
    sort_discussions=None,
    search=None,
    exclude_search=None,
    search_starts_with=None,
    exclude_search_starts_with=None,
    search_ends_with=None,
    exclude_search_ends_with=None,
    search_contains=None,
    exclude_search_contains=None,
    dedupe_discussions: bool = False,
    reverse_discussions: bool = False,
    discussion_offset=None,
    min_content_length=None,
    max_content_length=None,
    min_persona_length=None,
    max_persona_length=None,
    min_phase_length=None,
    max_phase_length=None,
    min_search_length=None,
    max_search_length=None,
    min_search_word_count=None,
    max_search_word_count=None,
    min_content_word_count=None,
    max_content_word_count=None,
    persona_length=None,
    phase_length=None,
    content_length=None,
    exclude_persona_length=None,
    exclude_phase_length=None,
    exclude_content_length=None,
    search_length=None,
    exclude_search_length=None,
    search_word_count=None,
    exclude_search_word_count=None,
    content_word_count=None,
    exclude_content_word_count=None,
    persona_contains=None,
    phase_contains=None,
    exclude_persona_contains=None,
    exclude_phase_contains=None,
    content_contains=None,
    content_starts_with=None,
    content_ends_with=None,
    exclude_content_contains=None,
    exclude_content_starts_with=None,
    exclude_content_ends_with=None,
    exclude_persona_starts_with=None,
    exclude_phase_starts_with=None,
    persona_starts_with=None,
    phase_starts_with=None,
    persona_ends_with=None,
    phase_ends_with=None,
    exclude_persona_ends_with=None,
    exclude_phase_ends_with=None,
    case_sensitive_search: bool = False,
) -> str:
    """Validate an API payload and render it as plain text."""
    max_discussions = validate_max_discussions(max_discussions)
    max_body_chars = validate_max_body_chars(max_body_chars)
    persona = validate_filter_values(persona, "persona")
    phase = validate_filter_values(phase, "phase")
    content = validate_filter_values(content, "content")
    exclude_content = validate_filter_values(
        exclude_content, "exclude_content"
    )
    persona_contains = validate_filter_values(
        persona_contains, "persona_contains"
    )
    phase_contains = validate_filter_values(
        phase_contains, "phase_contains"
    )
    exclude_persona_contains = validate_filter_values(
        exclude_persona_contains, "exclude_persona_contains"
    )
    exclude_phase_contains = validate_filter_values(
        exclude_phase_contains, "exclude_phase_contains"
    )
    content_contains = validate_filter_values(
        content_contains, "content_contains"
    )
    content_starts_with = validate_filter_values(
        content_starts_with, "content_starts_with"
    )
    content_ends_with = validate_filter_values(
        content_ends_with, "content_ends_with"
    )
    exclude_content_contains = validate_filter_values(
        exclude_content_contains, "exclude_content_contains"
    )
    exclude_content_starts_with = validate_filter_values(
        exclude_content_starts_with, "exclude_content_starts_with"
    )
    exclude_content_ends_with = validate_filter_values(
        exclude_content_ends_with, "exclude_content_ends_with"
    )
    exclude_persona_starts_with = validate_filter_values(
        exclude_persona_starts_with, "exclude_persona_starts_with"
    )
    exclude_phase_starts_with = validate_filter_values(
        exclude_phase_starts_with, "exclude_phase_starts_with"
    )
    exclude_persona_ends_with = validate_filter_values(
        exclude_persona_ends_with, "exclude_persona_ends_with"
    )
    exclude_phase_ends_with = validate_filter_values(
        exclude_phase_ends_with, "exclude_phase_ends_with"
    )
    persona_starts_with = validate_filter_values(
        persona_starts_with, "persona_starts_with"
    )
    phase_starts_with = validate_filter_values(
        phase_starts_with, "phase_starts_with"
    )
    persona_ends_with = validate_filter_values(
        persona_ends_with, "persona_ends_with"
    )
    phase_ends_with = validate_filter_values(
        phase_ends_with, "phase_ends_with"
    )
    exclude_persona = validate_filter_values(
        exclude_persona, "exclude_persona"
    )
    exclude_phase = validate_filter_values(exclude_phase, "exclude_phase")
    sort_discussions = validate_sort_discussions(sort_discussions)
    search = validate_filter_values(search, "search")
    exclude_search = validate_filter_values(
        exclude_search, "exclude_search"
    )
    search_starts_with = validate_filter_values(
        search_starts_with, "search_starts_with"
    )
    exclude_search_starts_with = validate_filter_values(
        exclude_search_starts_with, "exclude_search_starts_with"
    )
    search_ends_with = validate_filter_values(
        search_ends_with, "search_ends_with"
    )
    exclude_search_ends_with = validate_filter_values(
        exclude_search_ends_with, "exclude_search_ends_with"
    )
    search_contains = validate_filter_values(
        search_contains, "search_contains"
    )
    exclude_search_contains = validate_filter_values(
        exclude_search_contains, "exclude_search_contains"
    )
    dedupe_discussions = validate_dedupe_discussions(dedupe_discussions)
    reverse_discussions = validate_reverse_discussions(reverse_discussions)
    case_sensitive_search = validate_case_sensitive_search(
        case_sensitive_search
    )
    offset_provided = discussion_offset is not None
    discussion_offset = validate_discussion_offset(discussion_offset)
    min_content_length = validate_min_content_length(min_content_length)
    max_content_length = validate_max_content_length(max_content_length)
    validate_content_length_bounds(min_content_length, max_content_length)
    min_persona_length = validate_min_persona_length(min_persona_length)
    max_persona_length = validate_max_persona_length(max_persona_length)
    validate_persona_length_bounds(min_persona_length, max_persona_length)
    min_phase_length = validate_min_phase_length(min_phase_length)
    max_phase_length = validate_max_phase_length(max_phase_length)
    validate_phase_length_bounds(min_phase_length, max_phase_length)
    min_search_length = validate_min_search_length(min_search_length)
    max_search_length = validate_max_search_length(max_search_length)
    validate_search_length_bounds(min_search_length, max_search_length)
    min_search_word_count = validate_min_search_word_count(
        min_search_word_count
    )
    max_search_word_count = validate_max_search_word_count(
        max_search_word_count
    )
    validate_search_word_count_bounds(
        min_search_word_count, max_search_word_count
    )
    min_content_word_count = validate_min_content_word_count(
        min_content_word_count
    )
    max_content_word_count = validate_max_content_word_count(
        max_content_word_count
    )
    validate_content_word_count_bounds(
        min_content_word_count, max_content_word_count
    )
    persona_length = validate_exact_length_filter_values(
        persona_length, "persona_length"
    )
    phase_length = validate_exact_length_filter_values(
        phase_length, "phase_length"
    )
    content_length = validate_exact_length_filter_values(
        content_length, "content_length"
    )
    exclude_persona_length = validate_exact_length_filter_values(
        exclude_persona_length, "exclude_persona_length"
    )
    exclude_phase_length = validate_exact_length_filter_values(
        exclude_phase_length, "exclude_phase_length"
    )
    exclude_content_length = validate_exact_length_filter_values(
        exclude_content_length, "exclude_content_length"
    )
    search_length = validate_exact_length_filter_values(
        search_length, "search_length"
    )
    exclude_search_length = validate_exact_length_filter_values(
        exclude_search_length, "exclude_search_length"
    )
    search_word_count = validate_exact_length_filter_values(
        search_word_count, "search_word_count"
    )
    exclude_search_word_count = validate_exact_length_filter_values(
        exclude_search_word_count, "exclude_search_word_count"
    )
    content_word_count = validate_exact_length_filter_values(
        content_word_count, "content_word_count"
    )
    exclude_content_word_count = validate_exact_length_filter_values(
        exclude_content_word_count, "exclude_content_word_count"
    )
    r, discussions = _validate_report_data(data)
    discussions = _sort_discussions(
        _dedupe_discussions(
            _filter_discussions(
                discussions,
                persona,
                phase,
                exclude_persona,
                exclude_phase,
                content,
                exclude_content,
                search,
                exclude_search,
                search_starts_with,
                exclude_search_starts_with,
                search_ends_with,
                exclude_search_ends_with,
                search_contains,
                exclude_search_contains,
                min_content_length,
                max_content_length,
                min_persona_length,
                max_persona_length,
                min_phase_length,
                max_phase_length,
                min_search_length,
                max_search_length,
                min_search_word_count,
                max_search_word_count,
                min_content_word_count,
                max_content_word_count,
                persona_length,
                phase_length,
                content_length,
                exclude_persona_length,
                exclude_phase_length,
                exclude_content_length,
                search_length,
                exclude_search_length,
                search_word_count,
                exclude_search_word_count,
                content_word_count,
                exclude_content_word_count,
                persona_contains,
                phase_contains,
                exclude_persona_contains,
                exclude_phase_contains,
                content_contains,
                content_starts_with,
                content_ends_with,
                exclude_content_contains,
                exclude_content_starts_with,
                exclude_content_ends_with,
                persona_starts_with,
                phase_starts_with,
                persona_ends_with,
                phase_ends_with,
                exclude_persona_starts_with,
                exclude_phase_starts_with,
                exclude_persona_ends_with,
                exclude_phase_ends_with,
                case_sensitive_search,
            ),
            dedupe_discussions,
        ),
        sort_discussions,
    )
    discussions = _reverse_discussions(discussions, reverse_discussions)
    title_plain = f"研究项目：{_render_text_line(r.get('project_name'))}"

    notes_present = bool(r.get("notes"))
    notes = (
        clip_body_text(r["notes"], max_body_chars) if notes_present else None
    )

    rendered_discussions = []
    if discussions:
        for d in discussions[discussion_offset:][:max_discussions]:
            _, p_plain, _, ph_plain = _discussion_heading_parts(d)
            content = clip_body_text(d.get("content", ""), max_body_chars)
            rendered_discussions.append(
                (f"{p_plain} · {ph_plain}", content)
            )

    headings = [(1, title_plain)]
    if notes_present:
        headings.append((2, "研究目标"))
    if discussions:
        headings.append((2, "三角色辩论记录"))
        for plain_heading, _ in rendered_discussions:
            headings.append((3, plain_heading))

    lines = [
        title_plain,
        "",
        f"- 提交人：{_render_text_line(r.get('user_name') or '匿名')}",
        f"- 提交时间：{_render_text_line(str(r.get('created_at') or '')[:16])}",
        f"- 状态：{_render_text_line(r.get('status') or 'pending')}",
    ]
    project_url = _safe_url_text(r.get("project_url"))
    if project_url:
        lines.append(f"- 链接：{project_url}")
    if r.get("source"):
        lines.append(f"- 来源：{_render_text_line(r['source'])}")
    if toc:
        lines += ["", "目录", ""]
        for level, plain_heading in headings:
            indent = "  " * (level - 1)
            lines.append(f"{indent}- {plain_heading}")
    if notes_present:
        lines += ["", "研究目标", notes]

    if discussions:
        lines += ["", "三角色辩论记录", ""]
        for plain_heading, content in rendered_discussions:
            lines += [
                plain_heading,
                "",
                content or "（无内容）",
                "",
            ]
        remaining = len(discussions) - len(rendered_discussions)
        if remaining > 0:
            lines += [f"（另有 {remaining} 条记录未渲染）", ""]

    return "\n".join(lines)


def _esc_html(text: str) -> str:
    return html.escape(str(text if text is not None else ""), quote=True)


def _html_line(text: str) -> str:
    """Normalize untrusted text to one escaped HTML line."""
    return _esc_html(_collapse_whitespace(text))


def _render_html_paragraphs(text: str) -> str:
    """Render plain body text as escaped paragraphs with single-line breaks."""
    paragraphs = re.split(r"\n[ \t]*\n+", text)
    rendered = []
    for paragraph in paragraphs:
        if not paragraph:
            continue
        escaped = _esc_html(paragraph).replace("\n", "<br>\n")
        rendered.append(f"<p>{escaped}</p>")
    return "\n".join(rendered)


def render_report_html(
    data: dict,
    toc: bool = False,
    max_discussions: int = MAX_DISCUSSIONS,
    max_body_chars: int = MAX_BODY_CHARS,
    persona=None,
    phase=None,
    exclude_persona=None,
    exclude_phase=None,
    content=None,
    exclude_content=None,
    sort_discussions=None,
    search=None,
    exclude_search=None,
    search_starts_with=None,
    exclude_search_starts_with=None,
    search_ends_with=None,
    exclude_search_ends_with=None,
    search_contains=None,
    exclude_search_contains=None,
    dedupe_discussions: bool = False,
    reverse_discussions: bool = False,
    discussion_offset=None,
    min_content_length=None,
    max_content_length=None,
    min_persona_length=None,
    max_persona_length=None,
    min_phase_length=None,
    max_phase_length=None,
    min_search_length=None,
    max_search_length=None,
    min_search_word_count=None,
    max_search_word_count=None,
    min_content_word_count=None,
    max_content_word_count=None,
    persona_length=None,
    phase_length=None,
    content_length=None,
    exclude_persona_length=None,
    exclude_phase_length=None,
    exclude_content_length=None,
    search_length=None,
    exclude_search_length=None,
    search_word_count=None,
    exclude_search_word_count=None,
    content_word_count=None,
    exclude_content_word_count=None,
    persona_contains=None,
    phase_contains=None,
    exclude_persona_contains=None,
    exclude_phase_contains=None,
    content_contains=None,
    content_starts_with=None,
    content_ends_with=None,
    exclude_content_contains=None,
    exclude_content_starts_with=None,
    exclude_content_ends_with=None,
    exclude_persona_starts_with=None,
    exclude_phase_starts_with=None,
    persona_starts_with=None,
    phase_starts_with=None,
    persona_ends_with=None,
    phase_ends_with=None,
    exclude_persona_ends_with=None,
    exclude_phase_ends_with=None,
    case_sensitive_search: bool = False,
) -> str:
    """Validate an API payload and render it as a standalone HTML5 document."""
    max_discussions = validate_max_discussions(max_discussions)
    max_body_chars = validate_max_body_chars(max_body_chars)
    persona = validate_filter_values(persona, "persona")
    phase = validate_filter_values(phase, "phase")
    content = validate_filter_values(content, "content")
    exclude_content = validate_filter_values(
        exclude_content, "exclude_content"
    )
    persona_contains = validate_filter_values(
        persona_contains, "persona_contains"
    )
    phase_contains = validate_filter_values(
        phase_contains, "phase_contains"
    )
    exclude_persona_contains = validate_filter_values(
        exclude_persona_contains, "exclude_persona_contains"
    )
    exclude_phase_contains = validate_filter_values(
        exclude_phase_contains, "exclude_phase_contains"
    )
    content_contains = validate_filter_values(
        content_contains, "content_contains"
    )
    content_starts_with = validate_filter_values(
        content_starts_with, "content_starts_with"
    )
    content_ends_with = validate_filter_values(
        content_ends_with, "content_ends_with"
    )
    exclude_content_contains = validate_filter_values(
        exclude_content_contains, "exclude_content_contains"
    )
    exclude_content_starts_with = validate_filter_values(
        exclude_content_starts_with, "exclude_content_starts_with"
    )
    exclude_content_ends_with = validate_filter_values(
        exclude_content_ends_with, "exclude_content_ends_with"
    )
    exclude_persona_starts_with = validate_filter_values(
        exclude_persona_starts_with, "exclude_persona_starts_with"
    )
    exclude_phase_starts_with = validate_filter_values(
        exclude_phase_starts_with, "exclude_phase_starts_with"
    )
    exclude_persona_ends_with = validate_filter_values(
        exclude_persona_ends_with, "exclude_persona_ends_with"
    )
    exclude_phase_ends_with = validate_filter_values(
        exclude_phase_ends_with, "exclude_phase_ends_with"
    )
    persona_starts_with = validate_filter_values(
        persona_starts_with, "persona_starts_with"
    )
    phase_starts_with = validate_filter_values(
        phase_starts_with, "phase_starts_with"
    )
    persona_ends_with = validate_filter_values(
        persona_ends_with, "persona_ends_with"
    )
    phase_ends_with = validate_filter_values(
        phase_ends_with, "phase_ends_with"
    )
    exclude_persona = validate_filter_values(
        exclude_persona, "exclude_persona"
    )
    exclude_phase = validate_filter_values(exclude_phase, "exclude_phase")
    sort_discussions = validate_sort_discussions(sort_discussions)
    search = validate_filter_values(search, "search")
    exclude_search = validate_filter_values(
        exclude_search, "exclude_search"
    )
    search_starts_with = validate_filter_values(
        search_starts_with, "search_starts_with"
    )
    exclude_search_starts_with = validate_filter_values(
        exclude_search_starts_with, "exclude_search_starts_with"
    )
    search_ends_with = validate_filter_values(
        search_ends_with, "search_ends_with"
    )
    exclude_search_ends_with = validate_filter_values(
        exclude_search_ends_with, "exclude_search_ends_with"
    )
    search_contains = validate_filter_values(
        search_contains, "search_contains"
    )
    exclude_search_contains = validate_filter_values(
        exclude_search_contains, "exclude_search_contains"
    )
    dedupe_discussions = validate_dedupe_discussions(dedupe_discussions)
    reverse_discussions = validate_reverse_discussions(reverse_discussions)
    case_sensitive_search = validate_case_sensitive_search(
        case_sensitive_search
    )
    offset_provided = discussion_offset is not None
    discussion_offset = validate_discussion_offset(discussion_offset)
    min_content_length = validate_min_content_length(min_content_length)
    max_content_length = validate_max_content_length(max_content_length)
    validate_content_length_bounds(min_content_length, max_content_length)
    min_persona_length = validate_min_persona_length(min_persona_length)
    max_persona_length = validate_max_persona_length(max_persona_length)
    validate_persona_length_bounds(min_persona_length, max_persona_length)
    min_phase_length = validate_min_phase_length(min_phase_length)
    max_phase_length = validate_max_phase_length(max_phase_length)
    validate_phase_length_bounds(min_phase_length, max_phase_length)
    min_search_length = validate_min_search_length(min_search_length)
    max_search_length = validate_max_search_length(max_search_length)
    validate_search_length_bounds(min_search_length, max_search_length)
    min_search_word_count = validate_min_search_word_count(
        min_search_word_count
    )
    max_search_word_count = validate_max_search_word_count(
        max_search_word_count
    )
    validate_search_word_count_bounds(
        min_search_word_count, max_search_word_count
    )
    min_content_word_count = validate_min_content_word_count(
        min_content_word_count
    )
    max_content_word_count = validate_max_content_word_count(
        max_content_word_count
    )
    validate_content_word_count_bounds(
        min_content_word_count, max_content_word_count
    )
    persona_length = validate_exact_length_filter_values(
        persona_length, "persona_length"
    )
    phase_length = validate_exact_length_filter_values(
        phase_length, "phase_length"
    )
    content_length = validate_exact_length_filter_values(
        content_length, "content_length"
    )
    exclude_persona_length = validate_exact_length_filter_values(
        exclude_persona_length, "exclude_persona_length"
    )
    exclude_phase_length = validate_exact_length_filter_values(
        exclude_phase_length, "exclude_phase_length"
    )
    exclude_content_length = validate_exact_length_filter_values(
        exclude_content_length, "exclude_content_length"
    )
    search_length = validate_exact_length_filter_values(
        search_length, "search_length"
    )
    exclude_search_length = validate_exact_length_filter_values(
        exclude_search_length, "exclude_search_length"
    )
    search_word_count = validate_exact_length_filter_values(
        search_word_count, "search_word_count"
    )
    exclude_search_word_count = validate_exact_length_filter_values(
        exclude_search_word_count, "exclude_search_word_count"
    )
    content_word_count = validate_exact_length_filter_values(
        content_word_count, "content_word_count"
    )
    exclude_content_word_count = validate_exact_length_filter_values(
        exclude_content_word_count, "exclude_content_word_count"
    )
    r, discussions = _validate_report_data(data)
    discussions = _sort_discussions(
        _dedupe_discussions(
            _filter_discussions(
                discussions,
                persona,
                phase,
                exclude_persona,
                exclude_phase,
                content,
                exclude_content,
                search,
                exclude_search,
                search_starts_with,
                exclude_search_starts_with,
                search_ends_with,
                exclude_search_ends_with,
                search_contains,
                exclude_search_contains,
                min_content_length,
                max_content_length,
                min_persona_length,
                max_persona_length,
                min_phase_length,
                max_phase_length,
                min_search_length,
                max_search_length,
                min_search_word_count,
                max_search_word_count,
                min_content_word_count,
                max_content_word_count,
                persona_length,
                phase_length,
                content_length,
                exclude_persona_length,
                exclude_phase_length,
                exclude_content_length,
                search_length,
                exclude_search_length,
                search_word_count,
                exclude_search_word_count,
                content_word_count,
                exclude_content_word_count,
                persona_contains,
                phase_contains,
                exclude_persona_contains,
                exclude_phase_contains,
                content_contains,
                content_starts_with,
                content_ends_with,
                exclude_content_contains,
                exclude_content_starts_with,
                exclude_content_ends_with,
                persona_starts_with,
                phase_starts_with,
                persona_ends_with,
                phase_ends_with,
                exclude_persona_starts_with,
                exclude_phase_starts_with,
                exclude_persona_ends_with,
                exclude_phase_ends_with,
                case_sensitive_search,
            ),
            dedupe_discussions,
        ),
        sort_discussions,
    )
    discussions = _reverse_discussions(discussions, reverse_discussions)
    project = _html_line(r.get("project_name"))
    title = f"研究项目：{project}"
    title_plain = f"研究项目：{_collapse_whitespace(r.get('project_name'))}"

    notes_present = bool(r.get("notes"))
    notes = (
        clip_body_text(r["notes"], max_body_chars) if notes_present else None
    )

    rendered_discussions = []
    if discussions:
        for d in discussions[discussion_offset:][:max_discussions]:
            _, p_plain, _, ph_plain = _discussion_heading_parts(d)
            content = clip_body_text(d.get("content", ""), max_body_chars)
            html_heading = f"{_esc_html(p_plain)} · {_esc_html(ph_plain)}"
            plain_heading = f"{p_plain} · {ph_plain}"
            rendered_discussions.append(
                (html_heading, plain_heading, content)
            )

    headings = [(1, title, title_plain)]
    if notes_present:
        headings.append((2, "研究目标", "研究目标"))
    if discussions:
        headings.append((2, "三角色辩论记录", "三角色辩论记录"))
        for html_heading, plain_heading, _ in rendered_discussions:
            headings.append((3, html_heading, plain_heading))

    if toc:
        slugs, nav_slug = _assign_heading_slugs(
            [h[2] for h in headings], True
        )
    else:
        slugs, nav_slug = [], None

    def heading_html(index):
        level, inner, _ = headings[index]
        if toc:
            return (
                f'<h{level} id="{_esc_html(slugs[index])}">'
                f"{inner}</h{level}>"
            )
        return f"<h{level}>{inner}</h{level}>"

    body = [
        heading_html(0),
        '<ul class="meta">',
        f"  <li>提交人：{_html_line(r.get('user_name') or '匿名')}</li>",
        f"  <li>提交时间：{_html_line(str(r.get('created_at') or '')[:16])}</li>",
        f"  <li>状态：{_html_line(r.get('status') or 'pending')}</li>",
    ]
    url_text = _safe_url_text(r.get("project_url"))
    if url_text:
        href = _esc_html(url_text)
        body.append(f'  <li>链接：<a href="{href}">{href}</a></li>')
    if r.get("source"):
        body.append(f"  <li>来源：{_html_line(r['source'])}</li>")
    body.append("</ul>")
    if toc:
        body.append('<nav class="toc" aria-label="目录">')
        body.append(f'<h2 id="{_esc_html(nav_slug)}">目录</h2>')
        body.append("<ul>")
        for idx, (_, inner, _) in enumerate(headings):
            body.append(
                f'  <li><a href="#{_esc_html(slugs[idx])}">{inner}</a></li>'
            )
        body.append("</ul>")
        body.append("</nav>")

    hi = 1
    if notes_present:
        body += [heading_html(hi), _render_html_paragraphs(notes)]
        hi += 1

    if discussions:
        body.append(heading_html(hi))
        hi += 1
        for html_heading, _, content in rendered_discussions:
            rendered_content = _render_html_paragraphs(content)
            if not rendered_content:
                rendered_content = "<p>（无内容）</p>"
            body += [
                '<section class="discussion">',
                heading_html(hi),
                rendered_content,
                "</section>",
            ]
            hi += 1
        remaining = len(discussions) - len(rendered_discussions)
        if remaining > 0:
            body.append(f"<p>（另有 {remaining} 条记录未渲染）</p>")

    return "\n".join(
        [
            "<!DOCTYPE html>",
            '<html lang="zh-CN">',
            "<head>",
            '<meta charset="utf-8">',
            f"<title>{title}</title>",
            "<style>",
            "body { font-family: sans-serif; line-height: 1.6; margin: 2rem auto; max-width: 900px; padding: 0 1rem; }",
            "h1, h2, h3 { line-height: 1.3; }",
            ".meta { list-style: none; padding: 0; }",
            ".discussion { border-top: 1px solid #ddd; padding-top: 1rem; margin-top: 1rem; }",
            "</style>",
            "</head>",
            "<body>",
            *body,
            "</body>",
            "</html>",
            "",
        ]
    )


def render_report_json(
    data: dict,
    max_discussions: int = MAX_DISCUSSIONS,
    max_body_chars: int = MAX_BODY_CHARS,
    persona=None,
    phase=None,
    exclude_persona=None,
    exclude_phase=None,
    content=None,
    exclude_content=None,
    sort_discussions=None,
    search=None,
    exclude_search=None,
    search_starts_with=None,
    exclude_search_starts_with=None,
    search_ends_with=None,
    exclude_search_ends_with=None,
    search_contains=None,
    exclude_search_contains=None,
    dedupe_discussions: bool = False,
    reverse_discussions: bool = False,
    discussion_offset=None,
    min_content_length=None,
    max_content_length=None,
    min_persona_length=None,
    max_persona_length=None,
    min_phase_length=None,
    max_phase_length=None,
    min_search_length=None,
    max_search_length=None,
    min_search_word_count=None,
    max_search_word_count=None,
    min_content_word_count=None,
    max_content_word_count=None,
    persona_length=None,
    phase_length=None,
    content_length=None,
    exclude_persona_length=None,
    exclude_phase_length=None,
    exclude_content_length=None,
    search_length=None,
    exclude_search_length=None,
    search_word_count=None,
    exclude_search_word_count=None,
    content_word_count=None,
    exclude_content_word_count=None,
    persona_contains=None,
    phase_contains=None,
    exclude_persona_contains=None,
    exclude_phase_contains=None,
    content_contains=None,
    content_starts_with=None,
    content_ends_with=None,
    exclude_content_contains=None,
    exclude_content_starts_with=None,
    exclude_content_ends_with=None,
    exclude_persona_starts_with=None,
    exclude_phase_starts_with=None,
    persona_starts_with=None,
    phase_starts_with=None,
    persona_ends_with=None,
    phase_ends_with=None,
    exclude_persona_ends_with=None,
    exclude_phase_ends_with=None,
    case_sensitive_search: bool = False,
) -> str:
    """Validate an API payload and render it as a JSON document."""
    max_discussions = validate_max_discussions(max_discussions)
    max_body_chars = validate_max_body_chars(max_body_chars)
    persona = validate_filter_values(persona, "persona")
    phase = validate_filter_values(phase, "phase")
    content = validate_filter_values(content, "content")
    exclude_content = validate_filter_values(
        exclude_content, "exclude_content"
    )
    persona_contains = validate_filter_values(
        persona_contains, "persona_contains"
    )
    phase_contains = validate_filter_values(
        phase_contains, "phase_contains"
    )
    exclude_persona_contains = validate_filter_values(
        exclude_persona_contains, "exclude_persona_contains"
    )
    exclude_phase_contains = validate_filter_values(
        exclude_phase_contains, "exclude_phase_contains"
    )
    content_contains = validate_filter_values(
        content_contains, "content_contains"
    )
    content_starts_with = validate_filter_values(
        content_starts_with, "content_starts_with"
    )
    content_ends_with = validate_filter_values(
        content_ends_with, "content_ends_with"
    )
    exclude_content_contains = validate_filter_values(
        exclude_content_contains, "exclude_content_contains"
    )
    exclude_content_starts_with = validate_filter_values(
        exclude_content_starts_with, "exclude_content_starts_with"
    )
    exclude_content_ends_with = validate_filter_values(
        exclude_content_ends_with, "exclude_content_ends_with"
    )
    exclude_persona_starts_with = validate_filter_values(
        exclude_persona_starts_with, "exclude_persona_starts_with"
    )
    exclude_phase_starts_with = validate_filter_values(
        exclude_phase_starts_with, "exclude_phase_starts_with"
    )
    exclude_persona_ends_with = validate_filter_values(
        exclude_persona_ends_with, "exclude_persona_ends_with"
    )
    exclude_phase_ends_with = validate_filter_values(
        exclude_phase_ends_with, "exclude_phase_ends_with"
    )
    persona_starts_with = validate_filter_values(
        persona_starts_with, "persona_starts_with"
    )
    phase_starts_with = validate_filter_values(
        phase_starts_with, "phase_starts_with"
    )
    persona_ends_with = validate_filter_values(
        persona_ends_with, "persona_ends_with"
    )
    phase_ends_with = validate_filter_values(
        phase_ends_with, "phase_ends_with"
    )
    exclude_persona = validate_filter_values(
        exclude_persona, "exclude_persona"
    )
    exclude_phase = validate_filter_values(exclude_phase, "exclude_phase")
    sort_discussions = validate_sort_discussions(sort_discussions)
    search = validate_filter_values(search, "search")
    exclude_search = validate_filter_values(
        exclude_search, "exclude_search"
    )
    search_starts_with = validate_filter_values(
        search_starts_with, "search_starts_with"
    )
    exclude_search_starts_with = validate_filter_values(
        exclude_search_starts_with, "exclude_search_starts_with"
    )
    search_ends_with = validate_filter_values(
        search_ends_with, "search_ends_with"
    )
    exclude_search_ends_with = validate_filter_values(
        exclude_search_ends_with, "exclude_search_ends_with"
    )
    search_contains = validate_filter_values(
        search_contains, "search_contains"
    )
    exclude_search_contains = validate_filter_values(
        exclude_search_contains, "exclude_search_contains"
    )
    dedupe_discussions = validate_dedupe_discussions(dedupe_discussions)
    reverse_discussions = validate_reverse_discussions(reverse_discussions)
    case_sensitive_search = validate_case_sensitive_search(
        case_sensitive_search
    )
    offset_provided = discussion_offset is not None
    discussion_offset = validate_discussion_offset(discussion_offset)
    min_content_provided = min_content_length is not None
    max_content_provided = max_content_length is not None
    min_persona_provided = min_persona_length is not None
    max_persona_provided = max_persona_length is not None
    min_phase_provided = min_phase_length is not None
    max_phase_provided = max_phase_length is not None
    min_search_provided = min_search_length is not None
    max_search_provided = max_search_length is not None
    min_search_word_count_provided = min_search_word_count is not None
    max_search_word_count_provided = max_search_word_count is not None
    min_content_word_count_provided = min_content_word_count is not None
    max_content_word_count_provided = max_content_word_count is not None
    persona_length_provided = persona_length is not None
    phase_length_provided = phase_length is not None
    content_length_provided = content_length is not None
    exclude_persona_length_provided = exclude_persona_length is not None
    exclude_phase_length_provided = exclude_phase_length is not None
    exclude_content_length_provided = exclude_content_length is not None
    search_length_provided = search_length is not None
    exclude_search_length_provided = exclude_search_length is not None
    search_word_count_provided = search_word_count is not None
    exclude_search_word_count_provided = (
        exclude_search_word_count is not None
    )
    content_word_count_provided = content_word_count is not None
    exclude_content_word_count_provided = (
        exclude_content_word_count is not None
    )
    min_content_length = validate_min_content_length(min_content_length)
    max_content_length = validate_max_content_length(max_content_length)
    validate_content_length_bounds(min_content_length, max_content_length)
    min_persona_length = validate_min_persona_length(min_persona_length)
    max_persona_length = validate_max_persona_length(max_persona_length)
    validate_persona_length_bounds(min_persona_length, max_persona_length)
    min_phase_length = validate_min_phase_length(min_phase_length)
    max_phase_length = validate_max_phase_length(max_phase_length)
    validate_phase_length_bounds(min_phase_length, max_phase_length)
    min_search_length = validate_min_search_length(min_search_length)
    max_search_length = validate_max_search_length(max_search_length)
    validate_search_length_bounds(min_search_length, max_search_length)
    min_search_word_count = validate_min_search_word_count(
        min_search_word_count
    )
    max_search_word_count = validate_max_search_word_count(
        max_search_word_count
    )
    validate_search_word_count_bounds(
        min_search_word_count, max_search_word_count
    )
    min_content_word_count = validate_min_content_word_count(
        min_content_word_count
    )
    max_content_word_count = validate_max_content_word_count(
        max_content_word_count
    )
    validate_content_word_count_bounds(
        min_content_word_count, max_content_word_count
    )
    persona_length = validate_exact_length_filter_values(
        persona_length, "persona_length"
    )
    phase_length = validate_exact_length_filter_values(
        phase_length, "phase_length"
    )
    content_length = validate_exact_length_filter_values(
        content_length, "content_length"
    )
    exclude_persona_length = validate_exact_length_filter_values(
        exclude_persona_length, "exclude_persona_length"
    )
    exclude_phase_length = validate_exact_length_filter_values(
        exclude_phase_length, "exclude_phase_length"
    )
    exclude_content_length = validate_exact_length_filter_values(
        exclude_content_length, "exclude_content_length"
    )
    search_length = validate_exact_length_filter_values(
        search_length, "search_length"
    )
    exclude_search_length = validate_exact_length_filter_values(
        exclude_search_length, "exclude_search_length"
    )
    search_word_count = validate_exact_length_filter_values(
        search_word_count, "search_word_count"
    )
    exclude_search_word_count = validate_exact_length_filter_values(
        exclude_search_word_count, "exclude_search_word_count"
    )
    content_word_count = validate_exact_length_filter_values(
        content_word_count, "content_word_count"
    )
    exclude_content_word_count = validate_exact_length_filter_values(
        exclude_content_word_count, "exclude_content_word_count"
    )
    r, discussions = _validate_report_data(data)
    discussions = _sort_discussions(
        _dedupe_discussions(
            _filter_discussions(
                discussions,
                persona,
                phase,
                exclude_persona,
                exclude_phase,
                content,
                exclude_content,
                search,
                exclude_search,
                search_starts_with,
                exclude_search_starts_with,
                search_ends_with,
                exclude_search_ends_with,
                search_contains,
                exclude_search_contains,
                min_content_length,
                max_content_length,
                min_persona_length,
                max_persona_length,
                min_phase_length,
                max_phase_length,
                min_search_length,
                max_search_length,
                min_search_word_count,
                max_search_word_count,
                min_content_word_count,
                max_content_word_count,
                persona_length,
                phase_length,
                content_length,
                exclude_persona_length,
                exclude_phase_length,
                exclude_content_length,
                search_length,
                exclude_search_length,
                search_word_count,
                exclude_search_word_count,
                content_word_count,
                exclude_content_word_count,
                persona_contains,
                phase_contains,
                exclude_persona_contains,
                exclude_phase_contains,
                content_contains,
                content_starts_with,
                content_ends_with,
                exclude_content_contains,
                exclude_content_starts_with,
                exclude_content_ends_with,
                persona_starts_with,
                phase_starts_with,
                persona_ends_with,
                phase_ends_with,
                exclude_persona_starts_with,
                exclude_phase_starts_with,
                exclude_persona_ends_with,
                exclude_phase_ends_with,
                case_sensitive_search,
            ),
            dedupe_discussions,
        ),
        sort_discussions,
    )
    discussions = _reverse_discussions(discussions, reverse_discussions)

    notes_present = bool(r.get("notes"))
    notes = (
        clip_body_text(r["notes"], max_body_chars) if notes_present else None
    )

    rendered_discussions = []
    for d in discussions[discussion_offset:][:max_discussions]:
        _, p_plain, _, ph_plain = _discussion_heading_parts(d)
        rendered_discussions.append(
            {
                "persona": p_plain,
                "phase": ph_plain,
                "content": clip_body_text(
                    d.get("content", ""), max_body_chars
                ),
            }
        )

    source = r.get("source")
    report = {
        "project_name": _collapse_whitespace(r.get("project_name")),
        "user_name": _collapse_whitespace(r.get("user_name") or "匿名"),
        "created_at": _collapse_whitespace(str(r.get("created_at") or "")[:16]),
        "status": _collapse_whitespace(r.get("status") or "pending"),
        "project_url": _safe_url_text(r.get("project_url")),
        "source": _collapse_whitespace(source) if source else None,
        "notes": notes,
        "discussions": rendered_discussions,
        "discussions_total": len(discussions),
        "discussions_rendered": len(rendered_discussions),
    }
    if persona is not None:
        report["persona_filter"] = persona
    if phase is not None:
        report["phase_filter"] = phase
    if content is not None:
        report["content"] = content
    if exclude_content is not None:
        report["exclude_content"] = exclude_content
    if persona_contains is not None:
        report["persona_contains"] = persona_contains
    if phase_contains is not None:
        report["phase_contains"] = phase_contains
    if exclude_persona_contains is not None:
        report["exclude_persona_contains"] = exclude_persona_contains
    if exclude_phase_contains is not None:
        report["exclude_phase_contains"] = exclude_phase_contains
    if content_contains is not None:
        report["content_contains"] = content_contains
    if content_starts_with is not None:
        report["content_starts_with"] = content_starts_with
    if content_ends_with is not None:
        report["content_ends_with"] = content_ends_with
    if exclude_content_contains is not None:
        report["exclude_content_contains"] = exclude_content_contains
    if exclude_content_starts_with is not None:
        report["exclude_content_starts_with"] = exclude_content_starts_with
    if exclude_content_ends_with is not None:
        report["exclude_content_ends_with"] = exclude_content_ends_with
    if exclude_persona_starts_with is not None:
        report["exclude_persona_starts_with"] = exclude_persona_starts_with
    if exclude_phase_starts_with is not None:
        report["exclude_phase_starts_with"] = exclude_phase_starts_with
    if exclude_persona_ends_with is not None:
        report["exclude_persona_ends_with"] = exclude_persona_ends_with
    if exclude_phase_ends_with is not None:
        report["exclude_phase_ends_with"] = exclude_phase_ends_with
    if persona_starts_with is not None:
        report["persona_starts_with"] = persona_starts_with
    if phase_starts_with is not None:
        report["phase_starts_with"] = phase_starts_with
    if persona_ends_with is not None:
        report["persona_ends_with"] = persona_ends_with
    if phase_ends_with is not None:
        report["phase_ends_with"] = phase_ends_with
    if exclude_persona is not None:
        report["exclude_persona_filter"] = exclude_persona
    if exclude_phase is not None:
        report["exclude_phase_filter"] = exclude_phase
    if sort_discussions is not None:
        report["sort_discussions"] = sort_discussions
    if search is not None:
        report["search_filter"] = search
    if exclude_search is not None:
        report["exclude_search_filter"] = exclude_search
    if search_starts_with is not None:
        report["search_starts_with"] = search_starts_with
    if exclude_search_starts_with is not None:
        report["exclude_search_starts_with"] = exclude_search_starts_with
    if search_ends_with is not None:
        report["search_ends_with"] = search_ends_with
    if exclude_search_ends_with is not None:
        report["exclude_search_ends_with"] = exclude_search_ends_with
    if search_contains is not None:
        report["search_contains"] = search_contains
    if exclude_search_contains is not None:
        report["exclude_search_contains"] = exclude_search_contains
    if dedupe_discussions:
        report["dedupe_discussions"] = True
    if reverse_discussions:
        report["reverse_discussions"] = True
    if case_sensitive_search:
        report["case_sensitive_search"] = True
    if offset_provided:
        report["discussion_offset"] = discussion_offset
    if min_content_provided:
        report["min_content_length"] = min_content_length
    if max_content_provided:
        report["max_content_length"] = max_content_length
    if min_persona_provided:
        report["min_persona_length"] = min_persona_length
    if max_persona_provided:
        report["max_persona_length"] = max_persona_length
    if min_phase_provided:
        report["min_phase_length"] = min_phase_length
    if max_phase_provided:
        report["max_phase_length"] = max_phase_length
    if min_search_provided:
        report["min_search_length"] = min_search_length
    if max_search_provided:
        report["max_search_length"] = max_search_length
    if min_search_word_count_provided:
        report["min_search_word_count"] = min_search_word_count
    if max_search_word_count_provided:
        report["max_search_word_count"] = max_search_word_count
    if min_content_word_count_provided:
        report["min_content_word_count"] = min_content_word_count
    if max_content_word_count_provided:
        report["max_content_word_count"] = max_content_word_count
    if persona_length_provided:
        report["persona_length"] = persona_length
    if phase_length_provided:
        report["phase_length"] = phase_length
    if content_length_provided:
        report["content_length"] = content_length
    if exclude_persona_length_provided:
        report["exclude_persona_length"] = exclude_persona_length
    if exclude_phase_length_provided:
        report["exclude_phase_length"] = exclude_phase_length
    if exclude_content_length_provided:
        report["exclude_content_length"] = exclude_content_length
    if search_length_provided:
        report["search_length"] = search_length
    if exclude_search_length_provided:
        report["exclude_search_length"] = exclude_search_length
    if search_word_count_provided:
        report["search_word_count"] = search_word_count
    if exclude_search_word_count_provided:
        report["exclude_search_word_count"] = exclude_search_word_count
    if content_word_count_provided:
        report["content_word_count"] = content_word_count
    if exclude_content_word_count_provided:
        report["exclude_content_word_count"] = exclude_content_word_count
    return json.dumps(report, ensure_ascii=False, indent=2)


def summarize_report(
    data: dict,
    report: str,
    fmt=None,
    max_discussions: int = MAX_DISCUSSIONS,
    max_body_chars: int = MAX_BODY_CHARS,
    persona=None,
    phase=None,
    exclude_persona=None,
    exclude_phase=None,
    content=None,
    exclude_content=None,
    sort_discussions=None,
    search=None,
    exclude_search=None,
    search_starts_with=None,
    exclude_search_starts_with=None,
    search_ends_with=None,
    exclude_search_ends_with=None,
    search_contains=None,
    exclude_search_contains=None,
    dedupe_discussions: bool = False,
    reverse_discussions: bool = False,
    discussion_offset=None,
    min_content_length=None,
    max_content_length=None,
    min_persona_length=None,
    max_persona_length=None,
    min_phase_length=None,
    max_phase_length=None,
    min_search_length=None,
    max_search_length=None,
    min_search_word_count=None,
    max_search_word_count=None,
    min_content_word_count=None,
    max_content_word_count=None,
    persona_length=None,
    phase_length=None,
    content_length=None,
    exclude_persona_length=None,
    exclude_phase_length=None,
    exclude_content_length=None,
    search_length=None,
    exclude_search_length=None,
    search_word_count=None,
    exclude_search_word_count=None,
    content_word_count=None,
    exclude_content_word_count=None,
    persona_contains=None,
    phase_contains=None,
    exclude_persona_contains=None,
    exclude_phase_contains=None,
    content_contains=None,
    content_starts_with=None,
    content_ends_with=None,
    exclude_content_contains=None,
    exclude_content_starts_with=None,
    exclude_content_ends_with=None,
    exclude_persona_starts_with=None,
    exclude_phase_starts_with=None,
    persona_starts_with=None,
    phase_starts_with=None,
    persona_ends_with=None,
    phase_ends_with=None,
    exclude_persona_ends_with=None,
    exclude_phase_ends_with=None,
    case_sensitive_search: bool = False,
) -> dict:
    """Machine-readable summary of a successfully rendered report.

    Counts mirror render_report: non-object discussion entries are
    ignored, persona/phase filters are applied, and at most
    max_discussions entries are rendered.
    """
    max_discussions = validate_max_discussions(max_discussions)
    validate_max_body_chars(max_body_chars)
    persona = validate_filter_values(persona, "persona")
    phase = validate_filter_values(phase, "phase")
    content = validate_filter_values(content, "content")
    exclude_content = validate_filter_values(
        exclude_content, "exclude_content"
    )
    persona_contains = validate_filter_values(
        persona_contains, "persona_contains"
    )
    phase_contains = validate_filter_values(
        phase_contains, "phase_contains"
    )
    exclude_persona_contains = validate_filter_values(
        exclude_persona_contains, "exclude_persona_contains"
    )
    exclude_phase_contains = validate_filter_values(
        exclude_phase_contains, "exclude_phase_contains"
    )
    content_contains = validate_filter_values(
        content_contains, "content_contains"
    )
    content_starts_with = validate_filter_values(
        content_starts_with, "content_starts_with"
    )
    content_ends_with = validate_filter_values(
        content_ends_with, "content_ends_with"
    )
    exclude_content_contains = validate_filter_values(
        exclude_content_contains, "exclude_content_contains"
    )
    exclude_content_starts_with = validate_filter_values(
        exclude_content_starts_with, "exclude_content_starts_with"
    )
    exclude_content_ends_with = validate_filter_values(
        exclude_content_ends_with, "exclude_content_ends_with"
    )
    exclude_persona_starts_with = validate_filter_values(
        exclude_persona_starts_with, "exclude_persona_starts_with"
    )
    exclude_phase_starts_with = validate_filter_values(
        exclude_phase_starts_with, "exclude_phase_starts_with"
    )
    exclude_persona_ends_with = validate_filter_values(
        exclude_persona_ends_with, "exclude_persona_ends_with"
    )
    exclude_phase_ends_with = validate_filter_values(
        exclude_phase_ends_with, "exclude_phase_ends_with"
    )
    persona_starts_with = validate_filter_values(
        persona_starts_with, "persona_starts_with"
    )
    phase_starts_with = validate_filter_values(
        phase_starts_with, "phase_starts_with"
    )
    persona_ends_with = validate_filter_values(
        persona_ends_with, "persona_ends_with"
    )
    phase_ends_with = validate_filter_values(
        phase_ends_with, "phase_ends_with"
    )
    exclude_persona = validate_filter_values(
        exclude_persona, "exclude_persona"
    )
    exclude_phase = validate_filter_values(exclude_phase, "exclude_phase")
    sort_discussions = validate_sort_discussions(sort_discussions)
    search = validate_filter_values(search, "search")
    exclude_search = validate_filter_values(
        exclude_search, "exclude_search"
    )
    search_starts_with = validate_filter_values(
        search_starts_with, "search_starts_with"
    )
    exclude_search_starts_with = validate_filter_values(
        exclude_search_starts_with, "exclude_search_starts_with"
    )
    search_ends_with = validate_filter_values(
        search_ends_with, "search_ends_with"
    )
    exclude_search_ends_with = validate_filter_values(
        exclude_search_ends_with, "exclude_search_ends_with"
    )
    search_contains = validate_filter_values(
        search_contains, "search_contains"
    )
    exclude_search_contains = validate_filter_values(
        exclude_search_contains, "exclude_search_contains"
    )
    dedupe_discussions = validate_dedupe_discussions(dedupe_discussions)
    reverse_discussions = validate_reverse_discussions(reverse_discussions)
    case_sensitive_search = validate_case_sensitive_search(
        case_sensitive_search
    )
    offset_provided = discussion_offset is not None
    discussion_offset = validate_discussion_offset(discussion_offset)
    min_content_provided = min_content_length is not None
    max_content_provided = max_content_length is not None
    min_persona_provided = min_persona_length is not None
    max_persona_provided = max_persona_length is not None
    min_phase_provided = min_phase_length is not None
    max_phase_provided = max_phase_length is not None
    min_search_provided = min_search_length is not None
    max_search_provided = max_search_length is not None
    min_search_word_count_provided = min_search_word_count is not None
    max_search_word_count_provided = max_search_word_count is not None
    min_content_word_count_provided = min_content_word_count is not None
    max_content_word_count_provided = max_content_word_count is not None
    persona_length_provided = persona_length is not None
    phase_length_provided = phase_length is not None
    content_length_provided = content_length is not None
    exclude_persona_length_provided = exclude_persona_length is not None
    exclude_phase_length_provided = exclude_phase_length is not None
    exclude_content_length_provided = exclude_content_length is not None
    search_length_provided = search_length is not None
    exclude_search_length_provided = exclude_search_length is not None
    search_word_count_provided = search_word_count is not None
    exclude_search_word_count_provided = (
        exclude_search_word_count is not None
    )
    content_word_count_provided = content_word_count is not None
    exclude_content_word_count_provided = (
        exclude_content_word_count is not None
    )
    min_content_length = validate_min_content_length(min_content_length)
    max_content_length = validate_max_content_length(max_content_length)
    validate_content_length_bounds(min_content_length, max_content_length)
    min_persona_length = validate_min_persona_length(min_persona_length)
    max_persona_length = validate_max_persona_length(max_persona_length)
    validate_persona_length_bounds(min_persona_length, max_persona_length)
    min_phase_length = validate_min_phase_length(min_phase_length)
    max_phase_length = validate_max_phase_length(max_phase_length)
    validate_phase_length_bounds(min_phase_length, max_phase_length)
    min_search_length = validate_min_search_length(min_search_length)
    max_search_length = validate_max_search_length(max_search_length)
    validate_search_length_bounds(min_search_length, max_search_length)
    min_search_word_count = validate_min_search_word_count(
        min_search_word_count
    )
    max_search_word_count = validate_max_search_word_count(
        max_search_word_count
    )
    validate_search_word_count_bounds(
        min_search_word_count, max_search_word_count
    )
    min_content_word_count = validate_min_content_word_count(
        min_content_word_count
    )
    max_content_word_count = validate_max_content_word_count(
        max_content_word_count
    )
    validate_content_word_count_bounds(
        min_content_word_count, max_content_word_count
    )
    persona_length = validate_exact_length_filter_values(
        persona_length, "persona_length"
    )
    phase_length = validate_exact_length_filter_values(
        phase_length, "phase_length"
    )
    content_length = validate_exact_length_filter_values(
        content_length, "content_length"
    )
    exclude_persona_length = validate_exact_length_filter_values(
        exclude_persona_length, "exclude_persona_length"
    )
    exclude_phase_length = validate_exact_length_filter_values(
        exclude_phase_length, "exclude_phase_length"
    )
    exclude_content_length = validate_exact_length_filter_values(
        exclude_content_length, "exclude_content_length"
    )
    search_length = validate_exact_length_filter_values(
        search_length, "search_length"
    )
    exclude_search_length = validate_exact_length_filter_values(
        exclude_search_length, "exclude_search_length"
    )
    search_word_count = validate_exact_length_filter_values(
        search_word_count, "search_word_count"
    )
    exclude_search_word_count = validate_exact_length_filter_values(
        exclude_search_word_count, "exclude_search_word_count"
    )
    content_word_count = validate_exact_length_filter_values(
        content_word_count, "content_word_count"
    )
    exclude_content_word_count = validate_exact_length_filter_values(
        exclude_content_word_count, "exclude_content_word_count"
    )
    discussions = data.get("discussions", []) if isinstance(data, dict) else []
    dict_discussions = (
        [d for d in discussions if isinstance(d, dict)]
        if isinstance(discussions, list)
        else []
    )
    filtered = _sort_discussions(
        _dedupe_discussions(
            _filter_discussions(
                dict_discussions,
                persona,
                phase,
                exclude_persona,
                exclude_phase,
                content,
                exclude_content,
                search,
                exclude_search,
                search_starts_with,
                exclude_search_starts_with,
                search_ends_with,
                exclude_search_ends_with,
                search_contains,
                exclude_search_contains,
                min_content_length,
                max_content_length,
                min_persona_length,
                max_persona_length,
                min_phase_length,
                max_phase_length,
                min_search_length,
                max_search_length,
                min_search_word_count,
                max_search_word_count,
                min_content_word_count,
                max_content_word_count,
                persona_length,
                phase_length,
                content_length,
                exclude_persona_length,
                exclude_phase_length,
                exclude_content_length,
                search_length,
                exclude_search_length,
                search_word_count,
                exclude_search_word_count,
                content_word_count,
                exclude_content_word_count,
                persona_contains,
                phase_contains,
                exclude_persona_contains,
                exclude_phase_contains,
                content_contains,
                content_starts_with,
                content_ends_with,
                exclude_content_contains,
                exclude_content_starts_with,
                exclude_content_ends_with,
                persona_starts_with,
                phase_starts_with,
                persona_ends_with,
                phase_ends_with,
                exclude_persona_starts_with,
                exclude_phase_starts_with,
                exclude_persona_ends_with,
                exclude_phase_ends_with,
                case_sensitive_search,
            ),
            dedupe_discussions,
        ),
        sort_discussions,
    )
    filtered = _reverse_discussions(filtered, reverse_discussions)
    total = len(filtered)
    rendered = len(filtered[discussion_offset:][:max_discussions])
    summary = {
        "ok": True,
        "lines": report.count("\n") + 1 if report else 0,
        "chars": len(report),
        "discussions_total": total,
        "discussions_rendered": rendered,
    }
    if fmt is not None:
        summary["format"] = fmt
    if persona is not None:
        summary["persona_filter"] = persona
    if phase is not None:
        summary["phase_filter"] = phase
    if content is not None:
        summary["content"] = content
    if exclude_content is not None:
        summary["exclude_content"] = exclude_content
    if persona_contains is not None:
        summary["persona_contains"] = persona_contains
    if phase_contains is not None:
        summary["phase_contains"] = phase_contains
    if exclude_persona_contains is not None:
        summary["exclude_persona_contains"] = exclude_persona_contains
    if exclude_phase_contains is not None:
        summary["exclude_phase_contains"] = exclude_phase_contains
    if content_contains is not None:
        summary["content_contains"] = content_contains
    if content_starts_with is not None:
        summary["content_starts_with"] = content_starts_with
    if content_ends_with is not None:
        summary["content_ends_with"] = content_ends_with
    if exclude_content_contains is not None:
        summary["exclude_content_contains"] = exclude_content_contains
    if exclude_content_starts_with is not None:
        summary["exclude_content_starts_with"] = exclude_content_starts_with
    if exclude_content_ends_with is not None:
        summary["exclude_content_ends_with"] = exclude_content_ends_with
    if exclude_persona_starts_with is not None:
        summary["exclude_persona_starts_with"] = exclude_persona_starts_with
    if exclude_phase_starts_with is not None:
        summary["exclude_phase_starts_with"] = exclude_phase_starts_with
    if exclude_persona_ends_with is not None:
        summary["exclude_persona_ends_with"] = exclude_persona_ends_with
    if exclude_phase_ends_with is not None:
        summary["exclude_phase_ends_with"] = exclude_phase_ends_with
    if persona_starts_with is not None:
        summary["persona_starts_with"] = persona_starts_with
    if phase_starts_with is not None:
        summary["phase_starts_with"] = phase_starts_with
    if persona_ends_with is not None:
        summary["persona_ends_with"] = persona_ends_with
    if phase_ends_with is not None:
        summary["phase_ends_with"] = phase_ends_with
    if exclude_persona is not None:
        summary["exclude_persona_filter"] = exclude_persona
    if exclude_phase is not None:
        summary["exclude_phase_filter"] = exclude_phase
    if sort_discussions is not None:
        summary["sort_discussions"] = sort_discussions
    if search is not None:
        summary["search_filter"] = search
    if exclude_search is not None:
        summary["exclude_search_filter"] = exclude_search
    if search_starts_with is not None:
        summary["search_starts_with"] = search_starts_with
    if exclude_search_starts_with is not None:
        summary["exclude_search_starts_with"] = exclude_search_starts_with
    if search_ends_with is not None:
        summary["search_ends_with"] = search_ends_with
    if exclude_search_ends_with is not None:
        summary["exclude_search_ends_with"] = exclude_search_ends_with
    if search_contains is not None:
        summary["search_contains"] = search_contains
    if exclude_search_contains is not None:
        summary["exclude_search_contains"] = exclude_search_contains
    if dedupe_discussions:
        summary["dedupe_discussions"] = True
    if reverse_discussions:
        summary["reverse_discussions"] = True
    if case_sensitive_search:
        summary["case_sensitive_search"] = True
    if offset_provided:
        summary["discussion_offset"] = discussion_offset
    if min_content_provided:
        summary["min_content_length"] = min_content_length
    if max_content_provided:
        summary["max_content_length"] = max_content_length
    if min_persona_provided:
        summary["min_persona_length"] = min_persona_length
    if max_persona_provided:
        summary["max_persona_length"] = max_persona_length
    if min_phase_provided:
        summary["min_phase_length"] = min_phase_length
    if max_phase_provided:
        summary["max_phase_length"] = max_phase_length
    if min_search_provided:
        summary["min_search_length"] = min_search_length
    if max_search_provided:
        summary["max_search_length"] = max_search_length
    if min_search_word_count_provided:
        summary["min_search_word_count"] = min_search_word_count
    if max_search_word_count_provided:
        summary["max_search_word_count"] = max_search_word_count
    if min_content_word_count_provided:
        summary["min_content_word_count"] = min_content_word_count
    if max_content_word_count_provided:
        summary["max_content_word_count"] = max_content_word_count
    if persona_length_provided:
        summary["persona_length"] = persona_length
    if phase_length_provided:
        summary["phase_length"] = phase_length
    if content_length_provided:
        summary["content_length"] = content_length
    if exclude_persona_length_provided:
        summary["exclude_persona_length"] = exclude_persona_length
    if exclude_phase_length_provided:
        summary["exclude_phase_length"] = exclude_phase_length
    if exclude_content_length_provided:
        summary["exclude_content_length"] = exclude_content_length
    if search_length_provided:
        summary["search_length"] = search_length
    if exclude_search_length_provided:
        summary["exclude_search_length"] = exclude_search_length
    if search_word_count_provided:
        summary["search_word_count"] = search_word_count
    if exclude_search_word_count_provided:
        summary["exclude_search_word_count"] = exclude_search_word_count
    if content_word_count_provided:
        summary["content_word_count"] = content_word_count
    if exclude_content_word_count_provided:
        summary["exclude_content_word_count"] = exclude_content_word_count
    return summary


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

Render a research report to report.md, report.html, report.txt, or report.json
(or --output PATH / --stdout).

positional arguments:
  research_id          required in network mode; optional in offline mode

options:
  --input-json PATH    render local JSON from PATH instead of fetching
                       (use - to read from stdin); no network access
  --format FORMAT      output format: md (default), html, txt, or json
                       (also accepts --format=md, --format=html,
                       --format=txt, or --format=json)
  --max-discussions N  maximum number of discussions to render
                       (0-200, default 50; 0 renders no discussions but
                       keeps the total and remaining-count semantics;
                       also accepts --max-discussions=N)
  --max-body-chars N   maximum characters per notes/discussion body
                       (0-100000, default 20000; 0 keeps only the
                       truncation marker for non-empty text; also
                       accepts --max-body-chars=N)
  --persona VALUE      only render discussions whose raw persona exactly
                       equals VALUE (repeatable; multiple values are OR-ed;
                       case-sensitive; unknown values are allowed; also
                       accepts --persona=VALUE)
  --phase VALUE        only render discussions whose raw phase exactly
                       equals VALUE (repeatable; multiple values are OR-ed;
                       case-sensitive; unknown values are allowed; also
                       accepts --phase=VALUE); combines with --persona
                       using AND and is applied before --max-discussions
  --content TEXT       only render discussions whose raw content exactly
                       equals TEXT (repeatable; multiple values are OR-ed;
                       case-sensitive; matches the raw content string only;
                       missing or non-string content never matches; also
                       accepts --content=TEXT); combines with all other
                       filters using AND and is applied before dedupe,
                       sorting, reversal, offset and --max-discussions
  --persona-contains TEXT
                       only render discussions whose raw persona contains
                       TEXT as a case-sensitive literal substring
                       (repeatable; multiple values are OR-ed; missing or
                       non-string persona never matches; also accepts
                       --persona-contains=TEXT); combines with
                       --phase-contains using AND and with the other filters
                       before dedupe, sorting, reversal, offset and
                       --max-discussions
  --phase-contains TEXT
                       only render discussions whose raw phase contains TEXT
                       as a case-sensitive literal substring (repeatable;
                       multiple values are OR-ed; missing or non-string
                       phase never matches; also accepts
                       --phase-contains=TEXT); combines with
                       --persona-contains using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --content-contains TEXT
                       only render discussions whose raw content contains
                       TEXT as a case-sensitive literal substring
                       (repeatable; multiple values are OR-ed; missing or
                       non-string content never matches; also accepts
                       --content-contains=TEXT); combines with the other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions
  --content-starts-with TEXT
                       only render discussions whose raw content starts with
                       TEXT as a case-sensitive literal prefix (repeatable;
                       multiple values are OR-ed; missing or non-string
                       content never matches; also accepts
                       --content-starts-with=TEXT); combines with
                       --content-ends-with using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --content-ends-with TEXT
                       only render discussions whose raw content ends with
                       TEXT as a case-sensitive literal suffix (repeatable;
                       multiple values are OR-ed; missing or non-string
                       content never matches; also accepts
                       --content-ends-with=TEXT); combines with
                       --content-starts-with using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --persona-starts-with TEXT
                       only render discussions whose raw persona starts with
                       TEXT as a case-sensitive literal prefix (repeatable;
                       multiple values are OR-ed; missing or non-string
                       persona never matches; also accepts
                       --persona-starts-with=TEXT); combines with
                       --phase-starts-with using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --phase-starts-with TEXT
                       only render discussions whose raw phase starts with
                       TEXT as a case-sensitive literal prefix (repeatable;
                       multiple values are OR-ed; missing or non-string
                       phase never matches; also accepts
                       --phase-starts-with=TEXT); combines with
                       --persona-starts-with using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --persona-ends-with TEXT
                       only render discussions whose raw persona ends with
                       TEXT as a case-sensitive literal suffix (repeatable;
                       multiple values are OR-ed; missing or non-string
                       persona never matches; also accepts
                       --persona-ends-with=TEXT); combines with
                       --phase-ends-with using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --phase-ends-with TEXT
                       only render discussions whose raw phase ends with
                       TEXT as a case-sensitive literal suffix (repeatable;
                       multiple values are OR-ed; missing or non-string
                       phase never matches; also accepts
                       --phase-ends-with=TEXT); combines with
                       --persona-ends-with using AND and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-persona-contains TEXT
                       exclude discussions whose raw persona contains TEXT
                       as a case-sensitive literal substring (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string persona never matches; also accepts
                       --exclude-persona-contains=TEXT); combines with
                       --exclude-phase-contains using OR and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-phase-contains TEXT
                       exclude discussions whose raw phase contains TEXT as
                       a case-sensitive literal substring (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string phase never matches; also accepts
                       --exclude-phase-contains=TEXT); combines with
                       --exclude-persona-contains using OR and with the other
                       filters before dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-content-contains TEXT
                       exclude discussions whose raw content contains TEXT
                       as a case-sensitive literal substring (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string content never matches and is never
                       excluded; also accepts
                       --exclude-content-contains=TEXT); combines with the
                       other filters before dedupe, sorting, reversal, offset
                       and --max-discussions
  --exclude-content-starts-with TEXT
                       exclude discussions whose raw content starts with TEXT
                       as a case-sensitive literal prefix (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string content never matches and is never
                       excluded; also accepts
                       --exclude-content-starts-with=TEXT); combines with
                       --exclude-content-ends-with and the other exclude
                       filters using OR and with the other filters before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-content-ends-with TEXT
                       exclude discussions whose raw content ends with TEXT
                       as a case-sensitive literal suffix (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string content never matches and is never
                       excluded; also accepts
                       --exclude-content-ends-with=TEXT); combines with
                       --exclude-content-starts-with and the other exclude
                       filters using OR and with the other filters before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-persona-starts-with TEXT
                       exclude discussions whose raw persona starts with TEXT
                       as a case-sensitive literal prefix (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string persona never matches; also accepts
                       --exclude-persona-starts-with=TEXT); combines with
                       --exclude-phase-starts-with and the other exclude
                       filters using OR and with the other filters before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-phase-starts-with TEXT
                       exclude discussions whose raw phase starts with TEXT
                       as a case-sensitive literal prefix (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string phase never matches; also accepts
                       --exclude-phase-starts-with=TEXT); combines with
                       --exclude-persona-starts-with and the other exclude
                       filters using OR and with the other filters before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-persona-ends-with TEXT
                       exclude discussions whose raw persona ends with TEXT
                       as a case-sensitive literal suffix (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string persona never matches; also accepts
                       --exclude-persona-ends-with=TEXT); combines with
                       --exclude-phase-ends-with and the other exclude
                       filters using OR and with the other filters before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-phase-ends-with TEXT
                       exclude discussions whose raw phase ends with TEXT
                       as a case-sensitive literal suffix (repeatable;
                       multiple values are OR-ed, any match excludes; missing
                       or non-string phase never matches; also accepts
                       --exclude-phase-ends-with=TEXT); combines with
                       --exclude-persona-ends-with and the other exclude
                       filters using OR and with the other filters before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --exclude-persona VALUE
                       exclude discussions whose raw persona exactly equals
                       VALUE (repeatable; multiple values are OR-ed;
                       case-sensitive; unknown values are allowed; non-string
                       values are not excluded; also accepts
                       --exclude-persona=VALUE); applied after include
                       filters and before --max-discussions
  --exclude-phase VALUE
                       exclude discussions whose raw phase exactly equals
                       VALUE (repeatable; multiple values are OR-ed;
                       case-sensitive; unknown values are allowed; non-string
                       values are not excluded; also accepts
                       --exclude-phase=VALUE); applied after include
                       filters and before --max-discussions
  --exclude-content TEXT
                       exclude discussions whose raw content exactly equals
                       TEXT (repeatable; multiple values are OR-ed;
                       case-sensitive; matches the raw content string only;
                       missing or non-string content never matches and is
                       never excluded; also accepts --exclude-content=TEXT);
                       combines with all other filters and is applied before
                       dedupe, sorting, reversal, offset and
                       --max-discussions
  --sort-discussions VALUE
                       order discussions by raw persona, raw phase, raw
                       content, content length, persona length, or phase
                       length (original, persona, phase, content,
                       content-length, persona-length, or phase-length;
                       stable, non-string values last; applied after
                       filters and before --max-discussions; also accepts
                       --sort-discussions=VALUE)
  --search TEXT        only render discussions where TEXT occurs
                       (case-insensitive substring) in the raw persona,
                       phase, or content (repeatable; multiple terms are
                       AND-ed, each term may match a different field;
                       non-string fields never match; also accepts
                       --search=TEXT); applied with the other filters
                       before --max-discussions
  --exclude-search TEXT
                       exclude discussions where TEXT occurs
                       (case-insensitive substring) in the raw persona,
                       phase, or content (repeatable; multiple terms are
                       OR-ed, any match excludes; non-string fields never
                       match; also accepts --exclude-search=TEXT); applied
                       after --search and with the other filters before
                       --max-discussions
  --search-starts-with TEXT
                       only render discussions where at least one string
                       raw persona, phase, or content field starts with at
                       least one TEXT (case-insensitive prefix; repeatable;
                       multiple terms are OR-ed; non-string fields never
                       match; also accepts --search-starts-with=TEXT);
                       applied with the other filters before --max-discussions
  --exclude-search-starts-with TEXT
                       exclude discussions where any string raw persona,
                       phase, or content field starts with any TEXT
                       (case-insensitive prefix; repeatable; multiple terms
                       are OR-ed, any match excludes; non-string fields never
                       match; also accepts
                       --exclude-search-starts-with=TEXT); applied after
                       --search-starts-with and with the other filters before
                       --max-discussions
  --search-ends-with TEXT
                       only render discussions where at least one string
                       raw persona, phase, or content field ends with at
                       least one TEXT (case-insensitive suffix; repeatable;
                       multiple terms are OR-ed; non-string fields never
                       match; also accepts --search-ends-with=TEXT);
                       applied with the other filters before --max-discussions
  --exclude-search-ends-with TEXT
                       exclude discussions where any string raw persona,
                       phase, or content field ends with any TEXT
                       (case-insensitive suffix; repeatable; multiple terms
                       are OR-ed, any match excludes; non-string fields never
                       match; also accepts
                       --exclude-search-ends-with=TEXT); applied after
                       --search-ends-with and with the other filters before
                       --max-discussions
  --search-contains TEXT
                       only render discussions where at least one string
                       raw persona, phase, or content field contains at
                       least one TEXT (case-insensitive substring;
                       repeatable; multiple terms are OR-ed; non-string
                       fields never match; also accepts
                       --search-contains=TEXT); applied with the other
                       filters before --max-discussions
  --exclude-search-contains TEXT
                       exclude discussions where any string raw persona,
                       phase, or content field contains any TEXT
                       (case-insensitive substring; repeatable; multiple
                       terms are OR-ed, any match excludes; non-string fields
                       never match; also accepts
                       --exclude-search-contains=TEXT); applied after
                       --search-contains and with the other filters before
                       --max-discussions
  --case-sensitive-search
                       make --search, --exclude-search,
                       --search-starts-with, --exclude-search-starts-with,
                       --search-ends-with, --exclude-search-ends-with,
                       --search-contains and --exclude-search-contains
                       match literal case-sensitive substrings, prefixes or
                       suffixes of raw persona, phase, or content instead of
                       casefold-insensitively; boolean flag, no value; applied
                       with all filters before dedupe, sorting, reversal,
                       offset and --max-discussions
  --dedupe-discussions drop exact duplicate discussions by raw
                       (persona, phase, content) strings, keeping the
                       first occurrence (case-sensitive; entries with a
                       missing or non-string field are never deduped);
                       applied after filters and before --sort-discussions
                       and --max-discussions
  --reverse-discussions
                       reverse discussion order after filters, dedupe
                       and --sort-discussions, before --max-discussions
                       truncation (boolean flag, no value)
  --discussion-offset N
                       skip the first N filtered discussions after filters,
                       dedupe, sorting and reversal, before --max-discussions
                       truncation (0-10000, default 0; also accepts
                       --discussion-offset=N)
  --min-content-length N
                       only render discussions whose raw content string
                       length is at least N (0-100000 inclusive, combined
                       with --max-content-length; missing or non-string
                       content never matches when set; raw length without
                       whitespace folding or --max-body-chars truncation;
                       applied with filters before dedupe, sorting, offset
                       and --max-discussions; also accepts
                       --min-content-length=N)
  --max-content-length N
                       only render discussions whose raw content string
                       length is at most N (0-100000 inclusive, combined
                       with --min-content-length; missing or non-string
                       content never matches when set; raw length without
                       whitespace folding or --max-body-chars truncation;
                       applied with filters before dedupe, sorting, offset
                       and --max-discussions; also accepts
                       --max-content-length=N)
  --min-persona-length N
                       only render discussions whose raw persona string
                       length is at least N (0-100000 inclusive, combined
                       with --max-persona-length; missing or non-string
                       persona never matches when set; raw length without
                       whitespace folding or --max-body-chars truncation;
                       applied with filters before dedupe, sorting, offset
                       and --max-discussions; also accepts
                       --min-persona-length=N)
  --max-persona-length N
                       only render discussions whose raw persona string
                       length is at most N (0-100000 inclusive, combined
                       with --min-persona-length; missing or non-string
                       persona never matches when set; raw length without
                       whitespace folding or --max-body-chars truncation;
                       applied with filters before dedupe, sorting, offset
                       and --max-discussions; also accepts
                       --max-persona-length=N)
  --min-phase-length N
                       only render discussions whose raw phase string
                       length is at least N (0-100000 inclusive, combined
                       with --max-phase-length; missing or non-string
                       phase never matches when set; raw length without
                       whitespace folding or --max-body-chars truncation;
                       applied with filters before dedupe, sorting, offset
                       and --max-discussions; also accepts
                       --min-phase-length=N)
  --max-phase-length N
                       only render discussions whose raw phase string
                       length is at most N (0-100000 inclusive, combined
                       with --min-phase-length; missing or non-string
                       phase never matches when set; raw length without
                       whitespace folding or --max-body-chars truncation;
                       applied with filters before dedupe, sorting, offset
                       and --max-discussions; also accepts
                       --max-phase-length=N)
  --persona-length N   only render discussions whose raw persona string
                       length exactly equals N (0-100000 inclusive;
                       repeatable, multiple values are OR-ed; missing or
                       non-string persona never matches; empty string has
                       length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, offset and
                       --max-discussions; also accepts --persona-length=N)
  --phase-length N     only render discussions whose raw phase string
                       length exactly equals N (0-100000 inclusive;
                       repeatable, multiple values are OR-ed; missing or
                       non-string phase never matches; empty string has
                       length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, offset and
                       --max-discussions; also accepts --phase-length=N)
  --content-length N   only render discussions whose raw content string
                       length exactly equals N (0-100000 inclusive;
                       repeatable, multiple values are OR-ed; missing or
                       non-string content never matches; empty string has
                       length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, offset and
                       --max-discussions; also accepts --content-length=N)
  --exclude-persona-length N
                       exclude discussions whose raw persona string length
                       exactly equals N (0-100000 inclusive; repeatable,
                       multiple values are OR-ed, any match excludes; missing
                       or non-string persona is never excluded; empty string
                       has length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, offset and
                       --max-discussions; also accepts
                       --exclude-persona-length=N)
  --exclude-phase-length N
                       exclude discussions whose raw phase string length
                       exactly equals N (0-100000 inclusive; repeatable,
                       multiple values are OR-ed, any match excludes; missing
                       or non-string phase is never excluded; empty string
                       has length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, offset and
                       --max-discussions; also accepts
                       --exclude-phase-length=N)
  --exclude-content-length N
                       exclude discussions whose raw content string length
                       exactly equals N (0-100000 inclusive; repeatable,
                       multiple values are OR-ed, any match excludes; missing
                       or non-string content is never excluded; empty string
                       has length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, offset and
                       --max-discussions; also accepts
                       --exclude-content-length=N)
  --search-length N    only render discussions where any string raw
                       persona, phase, or content field length exactly
                       equals N (0-100000 inclusive; repeatable, multiple
                       values are OR-ed; missing or non-string fields never
                       match; empty string has length 0; raw length without
                       whitespace folding or --max-body-chars truncation;
                       combines with all other filters using AND before
                       dedupe, sorting, reversal, offset and
                       --max-discussions; also accepts --search-length=N)
  --exclude-search-length N
                       exclude discussions where any string raw persona,
                       phase, or content field length exactly equals N
                       (0-100000 inclusive; repeatable, multiple values are
                       OR-ed, any match excludes; missing or non-string
                       fields are never excluded; empty string has length 0;
                       raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --exclude-search-length=N)
  --search-word-count N
                       only render discussions where any string raw
                       persona, phase, or content field has a
                       whitespace-split word count (Python str.split()
                       semantics) exactly equal to N (0-100000 inclusive;
                       repeatable, multiple values are OR-ed; missing or
                       non-string fields never match; empty or
                       whitespace-only string has word count 0; combines
                       with all other filters using AND before dedupe,
                       sorting, reversal, offset and --max-discussions;
                       also accepts --search-word-count=N)
  --exclude-search-word-count N
                       exclude discussions where any string raw persona,
                       phase, or content field has a whitespace-split word
                       count (Python str.split() semantics) exactly equal
                       to N (0-100000 inclusive; repeatable, multiple values
                       are OR-ed, any match excludes; missing or non-string
                       fields are never excluded; empty or whitespace-only
                       string has word count 0; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --exclude-search-word-count=N)
  --content-word-count N
                       only render discussions whose raw content is a
                       string with a whitespace-split word count (Python
                       str.split() semantics) exactly equal to N
                       (0-100000 inclusive; repeatable, multiple values are
                       OR-ed; missing or non-string content never matches;
                       empty or whitespace-only string has word count 0;
                       combines with all other filters using AND before
                       dedupe, sorting, reversal, offset and
                       --max-discussions; also accepts
                       --content-word-count=N)
  --exclude-content-word-count N
                       exclude discussions whose raw content is a string
                       with a whitespace-split word count (Python
                       str.split() semantics) exactly equal to N
                       (0-100000 inclusive; repeatable, multiple values are
                       OR-ed, any match excludes; missing or non-string
                       content is never excluded; empty or whitespace-only
                       string has word count 0; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --exclude-content-word-count=N)
  --min-search-length N
                       only render discussions where any string raw
                       persona, phase, or content field length is at least
                       N (0-100000 inclusive, combined with
                       --max-search-length on the same field; missing or
                       non-string fields never match; empty string has
                       length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --min-search-length=N)
  --max-search-length N
                       only render discussions where any string raw
                       persona, phase, or content field length is at most
                       N (0-100000 inclusive, combined with
                       --min-search-length on the same field; missing or
                       non-string fields never match; empty string has
                       length 0; raw length without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --max-search-length=N)
  --min-search-word-count N
                       only render discussions where any string raw
                       persona, phase, or content field has a
                       whitespace-split word count (Python str.split()
                       semantics) of at least N (0-100000 inclusive,
                       combined with --max-search-word-count on the same
                       field; missing or non-string fields never match;
                       empty or whitespace-only string has word count 0;
                       raw word count without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --min-search-word-count=N)
  --max-search-word-count N
                       only render discussions where any string raw
                       persona, phase, or content field has a
                       whitespace-split word count (Python str.split()
                       semantics) of at most N (0-100000 inclusive,
                       combined with --min-search-word-count on the same
                       field; missing or non-string fields never match;
                       empty or whitespace-only string has word count 0;
                       raw word count without whitespace folding or
                       --max-body-chars truncation; combines with all other
                       filters using AND before dedupe, sorting, reversal,
                       offset and --max-discussions; also accepts
                       --max-search-word-count=N)
  --min-content-word-count N
                       only render discussions whose raw content is a
                       string with a whitespace-split word count (Python
                       str.split() semantics) of at least N (0-100000
                       inclusive, combined with --max-content-word-count;
                       missing or non-string content never matches; empty
                       or whitespace-only string has word count 0; raw word
                       count without whitespace folding or --max-body-chars
                       truncation; combines with all other filters using
                       AND before dedupe, sorting, reversal, offset and
                       --max-discussions; also accepts
                       --min-content-word-count=N)
  --max-content-word-count N
                       only render discussions whose raw content is a
                       string with a whitespace-split word count (Python
                       str.split() semantics) of at most N (0-100000
                       inclusive, combined with --min-content-word-count;
                       missing or non-string content never matches; empty
                       or whitespace-only string has word count 0; raw word
                       count without whitespace folding or --max-body-chars
                       truncation; combines with all other filters using
                       AND before dedupe, sorting, reversal, offset and
                       --max-discussions; also accepts
                       --max-content-word-count=N)
  --stdout             write the rendered output to stdout instead of
                       creating report.md, report.html, report.txt, or
                       report.json
  --output PATH        write the rendered output to PATH instead of
                       report.md, report.html, report.txt, or report.json
                       (parent directory must already exist; cannot be
                       combined with --stdout)
  --check              validate and render in memory, print a one-line
                       JSON summary to stdout, and write no file
                       (cannot be combined with --stdout or --output)
  --toc                include a table of contents near the top:
                       GitHub-style links in Markdown, id attributes on
                       headings in HTML, and plain lines in txt (not
                       supported with --format json)
  -h, --help           show this help message and exit
"""


def _parse_args(args):
    input_json = None
    positionals = []
    show_help = False
    to_stdout = False
    output = None
    check = False
    fmt = None
    toc = False
    max_discussions = None
    max_body_chars = None
    persona_filter = []
    phase_filter = []
    content_filter = []
    exclude_content_filter = []
    persona_contains_filter = []
    phase_contains_filter = []
    content_contains_filter = []
    content_starts_with_filter = []
    content_ends_with_filter = []
    exclude_content_contains_filter = []
    exclude_content_starts_with_filter = []
    exclude_content_ends_with_filter = []
    persona_starts_with_filter = []
    phase_starts_with_filter = []
    persona_ends_with_filter = []
    phase_ends_with_filter = []
    exclude_persona_contains_filter = []
    exclude_phase_contains_filter = []
    exclude_persona_starts_with_filter = []
    exclude_phase_starts_with_filter = []
    exclude_persona_ends_with_filter = []
    exclude_phase_ends_with_filter = []
    exclude_persona_filter = []
    exclude_phase_filter = []
    sort_discussions = None
    search_filter = []
    exclude_search_filter = []
    search_starts_with_filter = []
    exclude_search_starts_with_filter = []
    search_ends_with_filter = []
    exclude_search_ends_with_filter = []
    search_contains_filter = []
    exclude_search_contains_filter = []
    dedupe_discussions = False
    reverse_discussions = False
    case_sensitive_search = False
    discussion_offset = None
    min_content_length = None
    max_content_length = None
    min_persona_length = None
    max_persona_length = None
    min_phase_length = None
    max_phase_length = None
    min_search_length = None
    max_search_length = None
    min_search_word_count = None
    max_search_word_count = None
    min_content_word_count = None
    max_content_word_count = None
    persona_length_filter = []
    phase_length_filter = []
    content_length_filter = []
    exclude_persona_length_filter = []
    exclude_phase_length_filter = []
    exclude_content_length_filter = []
    search_length_filter = []
    exclude_search_length_filter = []
    search_word_count_filter = []
    exclude_search_word_count_filter = []
    content_word_count_filter = []
    exclude_content_word_count_filter = []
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
        elif arg == "--toc":
            if toc:
                raise ValueError("--toc specified more than once")
            toc = True
            i += 1
        elif arg.startswith("--toc="):
            raise ValueError("--toc does not take a value")
        elif arg == "--stdout":
            if to_stdout:
                raise ValueError("--stdout specified more than once")
            to_stdout = True
            i += 1
        elif arg == "--format":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--format requires a value")
            if fmt is not None:
                raise ValueError("--format specified more than once")
            fmt = args[i + 1]
            i += 2
        elif arg.startswith("--format="):
            if fmt is not None:
                raise ValueError("--format specified more than once")
            fmt = arg.split("=", 1)[1]
            if not fmt:
                raise ValueError("--format requires a value")
            i += 1
        elif arg == "--max-discussions":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-discussions requires a value")
            if max_discussions is not None:
                raise ValueError("--max-discussions specified more than once")
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-discussions must be an integer between 0 and 200"
                )
            try:
                max_discussions = validate_max_discussions(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-discussions must be an integer between 0 and 200"
                ) from exc
            i += 2
        elif arg.startswith("--max-discussions="):
            if max_discussions is not None:
                raise ValueError("--max-discussions specified more than once")
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-discussions requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-discussions must be an integer between 0 and 200"
                )
            try:
                max_discussions = validate_max_discussions(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-discussions must be an integer between 0 and 200"
                ) from exc
            i += 1
        elif arg == "--max-body-chars":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-body-chars requires a value")
            if max_body_chars is not None:
                raise ValueError("--max-body-chars specified more than once")
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-body-chars must be an integer between 0 and 100000"
                )
            try:
                max_body_chars = validate_max_body_chars(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-body-chars must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-body-chars="):
            if max_body_chars is not None:
                raise ValueError("--max-body-chars specified more than once")
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-body-chars requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-body-chars must be an integer between 0 and 100000"
                )
            try:
                max_body_chars = validate_max_body_chars(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-body-chars must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--persona":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--persona requires a value")
            persona_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--persona="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--persona requires a value")
            persona_filter.append(value)
            i += 1
        elif arg == "--phase":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--phase requires a value")
            phase_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--phase="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--phase requires a value")
            phase_filter.append(value)
            i += 1
        elif arg == "--content":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--content requires a value")
            content_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--content="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--content requires a value")
            content_filter.append(value)
            i += 1
        elif arg == "--exclude-content":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-content requires a value")
            exclude_content_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-content="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-content requires a value")
            exclude_content_filter.append(value)
            i += 1
        elif arg == "--persona-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--persona-contains requires a value")
            persona_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--persona-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--persona-contains requires a value")
            persona_contains_filter.append(value)
            i += 1
        elif arg == "--phase-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--phase-contains requires a value")
            phase_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--phase-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--phase-contains requires a value")
            phase_contains_filter.append(value)
            i += 1
        elif arg == "--content-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--content-contains requires a value")
            content_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--content-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--content-contains requires a value")
            content_contains_filter.append(value)
            i += 1
        elif arg == "--content-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--content-starts-with requires a value")
            content_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--content-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--content-starts-with requires a value")
            content_starts_with_filter.append(value)
            i += 1
        elif arg == "--content-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--content-ends-with requires a value")
            content_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--content-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--content-ends-with requires a value")
            content_ends_with_filter.append(value)
            i += 1
        elif arg == "--persona-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--persona-starts-with requires a value")
            persona_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--persona-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--persona-starts-with requires a value")
            persona_starts_with_filter.append(value)
            i += 1
        elif arg == "--phase-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--phase-starts-with requires a value")
            phase_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--phase-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--phase-starts-with requires a value")
            phase_starts_with_filter.append(value)
            i += 1
        elif arg == "--persona-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--persona-ends-with requires a value")
            persona_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--persona-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--persona-ends-with requires a value")
            persona_ends_with_filter.append(value)
            i += 1
        elif arg == "--phase-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--phase-ends-with requires a value")
            phase_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--phase-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--phase-ends-with requires a value")
            phase_ends_with_filter.append(value)
            i += 1
        elif arg == "--exclude-persona-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-persona-contains requires a value")
            exclude_persona_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-persona-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-persona-contains requires a value")
            exclude_persona_contains_filter.append(value)
            i += 1
        elif arg == "--exclude-phase-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-phase-contains requires a value")
            exclude_phase_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-phase-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-phase-contains requires a value")
            exclude_phase_contains_filter.append(value)
            i += 1
        elif arg == "--exclude-content-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-content-contains requires a value")
            exclude_content_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-content-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-content-contains requires a value")
            exclude_content_contains_filter.append(value)
            i += 1
        elif arg == "--exclude-content-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-content-starts-with requires a value"
                )
            exclude_content_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-content-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-content-starts-with requires a value"
                )
            exclude_content_starts_with_filter.append(value)
            i += 1
        elif arg == "--exclude-content-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-content-ends-with requires a value"
                )
            exclude_content_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-content-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-content-ends-with requires a value"
                )
            exclude_content_ends_with_filter.append(value)
            i += 1
        elif arg == "--exclude-persona-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-persona-starts-with requires a value"
                )
            exclude_persona_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-persona-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-persona-starts-with requires a value"
                )
            exclude_persona_starts_with_filter.append(value)
            i += 1
        elif arg == "--exclude-phase-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-phase-starts-with requires a value"
                )
            exclude_phase_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-phase-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-phase-starts-with requires a value"
                )
            exclude_phase_starts_with_filter.append(value)
            i += 1
        elif arg == "--exclude-persona-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-persona-ends-with requires a value"
                )
            exclude_persona_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-persona-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-persona-ends-with requires a value"
                )
            exclude_persona_ends_with_filter.append(value)
            i += 1
        elif arg == "--exclude-phase-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-phase-ends-with requires a value"
                )
            exclude_phase_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-phase-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-phase-ends-with requires a value"
                )
            exclude_phase_ends_with_filter.append(value)
            i += 1
        elif arg == "--exclude-persona":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-persona requires a value")
            exclude_persona_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-persona="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-persona requires a value")
            exclude_persona_filter.append(value)
            i += 1
        elif arg == "--exclude-phase":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-phase requires a value")
            exclude_phase_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-phase="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-phase requires a value")
            exclude_phase_filter.append(value)
            i += 1
        elif arg == "--sort-discussions":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--sort-discussions requires a value")
            if sort_discussions is not None:
                raise ValueError("--sort-discussions specified more than once")
            if args[i + 1] not in SORT_DISCUSSIONS_VALUES:
                raise ValueError(
                    "--sort-discussions must be original, persona, phase, content, content-length, persona-length, or phase-length"
                )
            sort_discussions = args[i + 1]
            i += 2
        elif arg.startswith("--sort-discussions="):
            if sort_discussions is not None:
                raise ValueError("--sort-discussions specified more than once")
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--sort-discussions requires a value")
            if value not in SORT_DISCUSSIONS_VALUES:
                raise ValueError(
                    "--sort-discussions must be original, persona, phase, content, content-length, persona-length, or phase-length"
                )
            sort_discussions = value
            i += 1
        elif arg == "--search":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--search requires a value")
            search_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--search="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--search requires a value")
            search_filter.append(value)
            i += 1
        elif arg == "--exclude-search":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--exclude-search requires a value")
            exclude_search_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-search="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--exclude-search requires a value")
            exclude_search_filter.append(value)
            i += 1
        elif arg == "--search-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--search-starts-with requires a value")
            search_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--search-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--search-starts-with requires a value")
            search_starts_with_filter.append(value)
            i += 1
        elif arg == "--exclude-search-starts-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-search-starts-with requires a value"
                )
            exclude_search_starts_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-search-starts-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-search-starts-with requires a value"
                )
            exclude_search_starts_with_filter.append(value)
            i += 1
        elif arg == "--search-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--search-ends-with requires a value")
            search_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--search-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--search-ends-with requires a value")
            search_ends_with_filter.append(value)
            i += 1
        elif arg == "--exclude-search-ends-with":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-search-ends-with requires a value"
                )
            exclude_search_ends_with_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-search-ends-with="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-search-ends-with requires a value"
                )
            exclude_search_ends_with_filter.append(value)
            i += 1
        elif arg == "--search-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--search-contains requires a value")
            search_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--search-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError("--search-contains requires a value")
            search_contains_filter.append(value)
            i += 1
        elif arg == "--exclude-search-contains":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError(
                    "--exclude-search-contains requires a value"
                )
            exclude_search_contains_filter.append(args[i + 1])
            i += 2
        elif arg.startswith("--exclude-search-contains="):
            value = arg.split("=", 1)[1]
            if not value:
                raise ValueError(
                    "--exclude-search-contains requires a value"
                )
            exclude_search_contains_filter.append(value)
            i += 1
        elif arg == "--dedupe-discussions":
            if dedupe_discussions:
                raise ValueError(
                    "--dedupe-discussions specified more than once"
                )
            dedupe_discussions = True
            i += 1
        elif arg.startswith("--dedupe-discussions="):
            raise ValueError("--dedupe-discussions does not take a value")
        elif arg == "--reverse-discussions":
            if reverse_discussions:
                raise ValueError(
                    "--reverse-discussions specified more than once"
                )
            reverse_discussions = True
            i += 1
        elif arg.startswith("--reverse-discussions="):
            raise ValueError("--reverse-discussions does not take a value")
        elif arg == "--case-sensitive-search":
            if case_sensitive_search:
                raise ValueError(
                    "--case-sensitive-search specified more than once"
                )
            case_sensitive_search = True
            i += 1
        elif arg.startswith("--case-sensitive-search="):
            raise ValueError("--case-sensitive-search does not take a value")
        elif arg == "--discussion-offset":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--discussion-offset requires a value")
            if discussion_offset is not None:
                raise ValueError(
                    "--discussion-offset specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--discussion-offset must be an integer between 0 and 10000"
                )
            try:
                discussion_offset = validate_discussion_offset(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--discussion-offset must be an integer between 0 and 10000"
                ) from exc
            i += 2
        elif arg.startswith("--discussion-offset="):
            if discussion_offset is not None:
                raise ValueError(
                    "--discussion-offset specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--discussion-offset requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--discussion-offset must be an integer between 0 and 10000"
                )
            try:
                discussion_offset = validate_discussion_offset(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--discussion-offset must be an integer between 0 and 10000"
                ) from exc
            i += 1
        elif arg == "--min-content-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--min-content-length requires a value")
            if min_content_length is not None:
                raise ValueError(
                    "--min-content-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-content-length must be an integer between 0 and 100000"
                )
            try:
                min_content_length = validate_min_content_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-content-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--min-content-length="):
            if min_content_length is not None:
                raise ValueError(
                    "--min-content-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--min-content-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-content-length must be an integer between 0 and 100000"
                )
            try:
                min_content_length = validate_min_content_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-content-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--max-content-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-content-length requires a value")
            if max_content_length is not None:
                raise ValueError(
                    "--max-content-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-content-length must be an integer between 0 and 100000"
                )
            try:
                max_content_length = validate_max_content_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-content-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-content-length="):
            if max_content_length is not None:
                raise ValueError(
                    "--max-content-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-content-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-content-length must be an integer between 0 and 100000"
                )
            try:
                max_content_length = validate_max_content_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-content-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--min-persona-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--min-persona-length requires a value")
            if min_persona_length is not None:
                raise ValueError(
                    "--min-persona-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-persona-length must be an integer between 0 and 100000"
                )
            try:
                min_persona_length = validate_min_persona_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-persona-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--min-persona-length="):
            if min_persona_length is not None:
                raise ValueError(
                    "--min-persona-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--min-persona-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-persona-length must be an integer between 0 and 100000"
                )
            try:
                min_persona_length = validate_min_persona_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-persona-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--max-persona-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-persona-length requires a value")
            if max_persona_length is not None:
                raise ValueError(
                    "--max-persona-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-persona-length must be an integer between 0 and 100000"
                )
            try:
                max_persona_length = validate_max_persona_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-persona-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-persona-length="):
            if max_persona_length is not None:
                raise ValueError(
                    "--max-persona-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-persona-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-persona-length must be an integer between 0 and 100000"
                )
            try:
                max_persona_length = validate_max_persona_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-persona-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--min-phase-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--min-phase-length requires a value")
            if min_phase_length is not None:
                raise ValueError(
                    "--min-phase-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-phase-length must be an integer between 0 and 100000"
                )
            try:
                min_phase_length = validate_min_phase_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-phase-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--min-phase-length="):
            if min_phase_length is not None:
                raise ValueError(
                    "--min-phase-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--min-phase-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-phase-length must be an integer between 0 and 100000"
                )
            try:
                min_phase_length = validate_min_phase_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-phase-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--max-phase-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-phase-length requires a value")
            if max_phase_length is not None:
                raise ValueError(
                    "--max-phase-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-phase-length must be an integer between 0 and 100000"
                )
            try:
                max_phase_length = validate_max_phase_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-phase-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-phase-length="):
            if max_phase_length is not None:
                raise ValueError(
                    "--max-phase-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-phase-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-phase-length must be an integer between 0 and 100000"
                )
            try:
                max_phase_length = validate_max_phase_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-phase-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--min-search-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--min-search-length requires a value")
            if min_search_length is not None:
                raise ValueError(
                    "--min-search-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-search-length must be an integer between 0 and 100000"
                )
            try:
                min_search_length = validate_min_search_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-search-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--min-search-length="):
            if min_search_length is not None:
                raise ValueError(
                    "--min-search-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--min-search-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-search-length must be an integer between 0 and 100000"
                )
            try:
                min_search_length = validate_min_search_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--min-search-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--max-search-length":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-search-length requires a value")
            if max_search_length is not None:
                raise ValueError(
                    "--max-search-length specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-search-length must be an integer between 0 and 100000"
                )
            try:
                max_search_length = validate_max_search_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-search-length must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-search-length="):
            if max_search_length is not None:
                raise ValueError(
                    "--max-search-length specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-search-length requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-search-length must be an integer between 0 and 100000"
                )
            try:
                max_search_length = validate_max_search_length(int(raw))
            except ValueError as exc:
                raise ValueError(
                    "--max-search-length must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--min-search-word-count":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--min-search-word-count requires a value")
            if min_search_word_count is not None:
                raise ValueError(
                    "--min-search-word-count specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-search-word-count must be an integer between 0 and 100000"
                )
            try:
                min_search_word_count = validate_min_search_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--min-search-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--min-search-word-count="):
            if min_search_word_count is not None:
                raise ValueError(
                    "--min-search-word-count specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--min-search-word-count requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-search-word-count must be an integer between 0 and 100000"
                )
            try:
                min_search_word_count = validate_min_search_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--min-search-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--max-search-word-count":
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError("--max-search-word-count requires a value")
            if max_search_word_count is not None:
                raise ValueError(
                    "--max-search-word-count specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-search-word-count must be an integer between 0 and 100000"
                )
            try:
                max_search_word_count = validate_max_search_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--max-search-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-search-word-count="):
            if max_search_word_count is not None:
                raise ValueError(
                    "--max-search-word-count specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-search-word-count requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-search-word-count must be an integer between 0 and 100000"
                )
            try:
                max_search_word_count = validate_max_search_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--max-search-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--min-content-word-count":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--min-content-word-count requires a value")
            if min_content_word_count is not None:
                raise ValueError(
                    "--min-content-word-count specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-content-word-count must be an integer between 0 and 100000"
                )
            try:
                min_content_word_count = validate_min_content_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--min-content-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--min-content-word-count="):
            if min_content_word_count is not None:
                raise ValueError(
                    "--min-content-word-count specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--min-content-word-count requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--min-content-word-count must be an integer between 0 and 100000"
                )
            try:
                min_content_word_count = validate_min_content_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--min-content-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg == "--max-content-word-count":
            if (
                i + 1 >= len(args)
                or not args[i + 1]
                or args[i + 1].startswith("--")
            ):
                raise ValueError("--max-content-word-count requires a value")
            if max_content_word_count is not None:
                raise ValueError(
                    "--max-content-word-count specified more than once"
                )
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-content-word-count must be an integer between 0 and 100000"
                )
            try:
                max_content_word_count = validate_max_content_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--max-content-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 2
        elif arg.startswith("--max-content-word-count="):
            if max_content_word_count is not None:
                raise ValueError(
                    "--max-content-word-count specified more than once"
                )
            raw = arg.split("=", 1)[1]
            if not raw:
                raise ValueError("--max-content-word-count requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    "--max-content-word-count must be an integer between 0 and 100000"
                )
            try:
                max_content_word_count = validate_max_content_word_count(
                    int(raw)
                )
            except ValueError as exc:
                raise ValueError(
                    "--max-content-word-count must be an integer between 0 and 100000"
                ) from exc
            i += 1
        elif arg in (
            "--persona-length",
            "--phase-length",
            "--content-length",
            "--exclude-persona-length",
            "--exclude-phase-length",
            "--exclude-content-length",
            "--search-length",
            "--exclude-search-length",
            "--search-word-count",
            "--exclude-search-word-count",
            "--content-word-count",
            "--exclude-content-word-count",
        ):
            flag = arg
            if i + 1 >= len(args) or not args[i + 1] or args[i + 1].startswith("--"):
                raise ValueError(f"{flag} requires a value")
            raw = args[i + 1]
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    f"{flag} must be an integer between 0 and 100000"
                )
            value = int(raw)
            if value < 0 or value > 100000:
                raise ValueError(
                    f"{flag} must be an integer between 0 and 100000"
                )
            if flag == "--persona-length":
                persona_length_filter.append(value)
            elif flag == "--phase-length":
                phase_length_filter.append(value)
            elif flag == "--content-length":
                content_length_filter.append(value)
            elif flag == "--exclude-persona-length":
                exclude_persona_length_filter.append(value)
            elif flag == "--exclude-phase-length":
                exclude_phase_length_filter.append(value)
            elif flag == "--exclude-content-length":
                exclude_content_length_filter.append(value)
            elif flag == "--search-length":
                search_length_filter.append(value)
            elif flag == "--exclude-search-length":
                exclude_search_length_filter.append(value)
            elif flag == "--search-word-count":
                search_word_count_filter.append(value)
            elif flag == "--exclude-search-word-count":
                exclude_search_word_count_filter.append(value)
            elif flag == "--content-word-count":
                content_word_count_filter.append(value)
            else:
                exclude_content_word_count_filter.append(value)
            i += 2
        elif (
            arg.startswith("--persona-length=")
            or arg.startswith("--phase-length=")
            or arg.startswith("--content-length=")
            or arg.startswith("--exclude-persona-length=")
            or arg.startswith("--exclude-phase-length=")
            or arg.startswith("--exclude-content-length=")
            or arg.startswith("--search-length=")
            or arg.startswith("--exclude-search-length=")
            or arg.startswith("--search-word-count=")
            or arg.startswith("--exclude-search-word-count=")
            or arg.startswith("--content-word-count=")
            or arg.startswith("--exclude-content-word-count=")
        ):
            flag, raw = arg.split("=", 1)
            if not raw:
                raise ValueError(f"{flag} requires a value")
            if not re.fullmatch(r"-?[0-9]+", raw):
                raise ValueError(
                    f"{flag} must be an integer between 0 and 100000"
                )
            value = int(raw)
            if value < 0 or value > 100000:
                raise ValueError(
                    f"{flag} must be an integer between 0 and 100000"
                )
            if flag == "--persona-length":
                persona_length_filter.append(value)
            elif flag == "--phase-length":
                phase_length_filter.append(value)
            elif flag == "--content-length":
                content_length_filter.append(value)
            elif flag == "--exclude-persona-length":
                exclude_persona_length_filter.append(value)
            elif flag == "--exclude-phase-length":
                exclude_phase_length_filter.append(value)
            elif flag == "--exclude-content-length":
                exclude_content_length_filter.append(value)
            elif flag == "--search-length":
                search_length_filter.append(value)
            elif flag == "--exclude-search-length":
                exclude_search_length_filter.append(value)
            elif flag == "--search-word-count":
                search_word_count_filter.append(value)
            elif flag == "--exclude-search-word-count":
                exclude_search_word_count_filter.append(value)
            elif flag == "--content-word-count":
                content_word_count_filter.append(value)
            else:
                exclude_content_word_count_filter.append(value)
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
    if fmt is not None and fmt not in ("md", "html", "txt", "json"):
        raise ValueError("--format must be md, html, txt, or json")
    if fmt == "json" and toc:
        raise ValueError("--toc cannot be combined with --format json")
    if (
        min_content_length is not None
        and max_content_length is not None
        and min_content_length > max_content_length
    ):
        raise ValueError(
            "--min-content-length must not exceed --max-content-length"
        )
    if (
        min_persona_length is not None
        and max_persona_length is not None
        and min_persona_length > max_persona_length
    ):
        raise ValueError(
            "--min-persona-length must not exceed --max-persona-length"
        )
    if (
        min_phase_length is not None
        and max_phase_length is not None
        and min_phase_length > max_phase_length
    ):
        raise ValueError(
            "--min-phase-length must not exceed --max-phase-length"
        )
    if (
        min_search_length is not None
        and max_search_length is not None
        and min_search_length > max_search_length
    ):
        raise ValueError(
            "--min-search-length must not exceed --max-search-length"
        )
    if (
        min_search_word_count is not None
        and max_search_word_count is not None
        and min_search_word_count > max_search_word_count
    ):
        raise ValueError(
            "--min-search-word-count must not exceed --max-search-word-count"
        )
    if (
        min_content_word_count is not None
        and max_content_word_count is not None
        and min_content_word_count > max_content_word_count
    ):
        raise ValueError(
            "--min-content-word-count must not exceed --max-content-word-count"
        )
    return (
        input_json,
        positionals,
        show_help,
        to_stdout,
        output,
        check,
        fmt,
        toc,
        max_discussions,
        max_body_chars,
        persona_filter or None,
        phase_filter or None,
        exclude_persona_filter or None,
        exclude_phase_filter or None,
        content_filter or None,
        exclude_content_filter or None,
        sort_discussions,
        search_filter or None,
        exclude_search_filter or None,
        search_starts_with_filter or None,
        exclude_search_starts_with_filter or None,
        search_ends_with_filter or None,
        exclude_search_ends_with_filter or None,
        search_contains_filter or None,
        exclude_search_contains_filter or None,
        dedupe_discussions,
        reverse_discussions,
        case_sensitive_search,
        discussion_offset,
        min_content_length,
        max_content_length,
        min_persona_length,
        max_persona_length,
        min_phase_length,
        max_phase_length,
        min_search_length,
        max_search_length,
        min_search_word_count,
        max_search_word_count,
        min_content_word_count,
        max_content_word_count,
        persona_length_filter or None,
        phase_length_filter or None,
        content_length_filter or None,
        exclude_persona_length_filter or None,
        exclude_phase_length_filter or None,
        exclude_content_length_filter or None,
        search_length_filter or None,
        exclude_search_length_filter or None,
        search_word_count_filter or None,
        exclude_search_word_count_filter or None,
        content_word_count_filter or None,
        exclude_content_word_count_filter or None,
        persona_contains_filter or None,
        phase_contains_filter or None,
        persona_starts_with_filter or None,
        phase_starts_with_filter or None,
        persona_ends_with_filter or None,
        phase_ends_with_filter or None,
        exclude_persona_contains_filter or None,
        exclude_phase_contains_filter or None,
        content_contains_filter or None,
        content_starts_with_filter or None,
        content_ends_with_filter or None,
        exclude_content_contains_filter or None,
        exclude_content_starts_with_filter or None,
        exclude_content_ends_with_filter or None,
        exclude_persona_starts_with_filter or None,
        exclude_phase_starts_with_filter or None,
        exclude_persona_ends_with_filter or None,
        exclude_phase_ends_with_filter or None,
    )


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    try:
        (
            input_json,
            positionals,
            show_help,
            to_stdout,
            output,
            check,
            requested_format,
            toc,
            requested_max_discussions,
            requested_max_body_chars,
            requested_persona,
            requested_phase,
            requested_exclude_persona,
            requested_exclude_phase,
            requested_content,
            requested_exclude_content,
            requested_sort_discussions,
            requested_search,
            requested_exclude_search,
            requested_search_starts_with,
            requested_exclude_search_starts_with,
            requested_search_ends_with,
            requested_exclude_search_ends_with,
            requested_search_contains,
            requested_exclude_search_contains,
            requested_dedupe_discussions,
            requested_reverse_discussions,
            requested_case_sensitive_search,
            requested_discussion_offset,
            requested_min_content_length,
            requested_max_content_length,
            requested_min_persona_length,
            requested_max_persona_length,
            requested_min_phase_length,
            requested_max_phase_length,
            requested_min_search_length,
            requested_max_search_length,
            requested_min_search_word_count,
            requested_max_search_word_count,
            requested_min_content_word_count,
            requested_max_content_word_count,
            requested_persona_length,
            requested_phase_length,
            requested_content_length,
            requested_exclude_persona_length,
            requested_exclude_phase_length,
            requested_exclude_content_length,
            requested_search_length,
            requested_exclude_search_length,
            requested_search_word_count,
            requested_exclude_search_word_count,
            requested_content_word_count,
            requested_exclude_content_word_count,
            requested_persona_contains,
            requested_phase_contains,
            requested_persona_starts_with,
            requested_phase_starts_with,
            requested_persona_ends_with,
            requested_phase_ends_with,
            requested_exclude_persona_contains,
            requested_exclude_phase_contains,
            requested_content_contains,
            requested_content_starts_with,
            requested_content_ends_with,
            requested_exclude_content_contains,
            requested_exclude_content_starts_with,
            requested_exclude_content_ends_with,
            requested_exclude_persona_starts_with,
            requested_exclude_phase_starts_with,
            requested_exclude_persona_ends_with,
            requested_exclude_phase_ends_with,
        ) = _parse_args(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        print(USAGE, file=sys.stderr, end="")
        return 1
    if show_help:
        print(USAGE, end="")
        return 0
    fmt = requested_format or "md"
    max_discussions = (
        MAX_DISCUSSIONS
        if requested_max_discussions is None
        else requested_max_discussions
    )
    max_body_chars = (
        MAX_BODY_CHARS
        if requested_max_body_chars is None
        else requested_max_body_chars
    )
    default_output = {
        "html": "report.html",
        "txt": "report.txt",
        "json": "report.json",
    }.get(fmt, "report.md")
    target_output = output or default_output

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
        if fmt == "html":
            report = render_report_html(
                data,
                toc=toc,
                max_discussions=max_discussions,
                max_body_chars=max_body_chars,
                persona=requested_persona,
                phase=requested_phase,
                exclude_persona=requested_exclude_persona,
                exclude_phase=requested_exclude_phase,
                content=requested_content,
                exclude_content=requested_exclude_content,
                sort_discussions=requested_sort_discussions,
                search=requested_search,
                exclude_search=requested_exclude_search,
                search_starts_with=requested_search_starts_with,
                exclude_search_starts_with=(
                    requested_exclude_search_starts_with
                ),
                search_ends_with=requested_search_ends_with,
                exclude_search_ends_with=(
                    requested_exclude_search_ends_with
                ),
                search_contains=requested_search_contains,
                exclude_search_contains=(
                    requested_exclude_search_contains
                ),
                dedupe_discussions=requested_dedupe_discussions,
                reverse_discussions=requested_reverse_discussions,
                case_sensitive_search=requested_case_sensitive_search,
                discussion_offset=requested_discussion_offset,
                min_content_length=requested_min_content_length,
                max_content_length=requested_max_content_length,
                min_persona_length=requested_min_persona_length,
                max_persona_length=requested_max_persona_length,
                min_phase_length=requested_min_phase_length,
                max_phase_length=requested_max_phase_length,
                min_search_length=requested_min_search_length,
                max_search_length=requested_max_search_length,
                min_search_word_count=requested_min_search_word_count,
                max_search_word_count=requested_max_search_word_count,
                min_content_word_count=requested_min_content_word_count,
                max_content_word_count=requested_max_content_word_count,
                persona_length=requested_persona_length,
                phase_length=requested_phase_length,
                content_length=requested_content_length,
                exclude_persona_length=requested_exclude_persona_length,
                exclude_phase_length=requested_exclude_phase_length,
                exclude_content_length=requested_exclude_content_length,
                search_length=requested_search_length,
                exclude_search_length=requested_exclude_search_length,
                search_word_count=requested_search_word_count,
                exclude_search_word_count=(
                    requested_exclude_search_word_count
                ),
                content_word_count=requested_content_word_count,
                exclude_content_word_count=(
                    requested_exclude_content_word_count
                ),
                persona_contains=requested_persona_contains,
                phase_contains=requested_phase_contains,
                persona_starts_with=requested_persona_starts_with,
                phase_starts_with=requested_phase_starts_with,
                persona_ends_with=requested_persona_ends_with,
                phase_ends_with=requested_phase_ends_with,
                exclude_persona_contains=requested_exclude_persona_contains,
                exclude_phase_contains=requested_exclude_phase_contains,
                content_contains=requested_content_contains,
                content_starts_with=requested_content_starts_with,
                content_ends_with=requested_content_ends_with,
                exclude_content_contains=(
                    requested_exclude_content_contains
                ),
                exclude_content_starts_with=(
                    requested_exclude_content_starts_with
                ),
                exclude_content_ends_with=(
                    requested_exclude_content_ends_with
                ),
                exclude_persona_starts_with=(
                    requested_exclude_persona_starts_with
                ),
                exclude_phase_starts_with=(
                    requested_exclude_phase_starts_with
                ),
                exclude_persona_ends_with=(
                    requested_exclude_persona_ends_with
                ),
                exclude_phase_ends_with=(
                    requested_exclude_phase_ends_with
                ),
            )
        elif fmt == "txt":
            report = render_report_text(
                data,
                toc=toc,
                max_discussions=max_discussions,
                max_body_chars=max_body_chars,
                persona=requested_persona,
                phase=requested_phase,
                exclude_persona=requested_exclude_persona,
                exclude_phase=requested_exclude_phase,
                content=requested_content,
                exclude_content=requested_exclude_content,
                sort_discussions=requested_sort_discussions,
                search=requested_search,
                exclude_search=requested_exclude_search,
                search_starts_with=requested_search_starts_with,
                exclude_search_starts_with=(
                    requested_exclude_search_starts_with
                ),
                search_ends_with=requested_search_ends_with,
                exclude_search_ends_with=(
                    requested_exclude_search_ends_with
                ),
                search_contains=requested_search_contains,
                exclude_search_contains=(
                    requested_exclude_search_contains
                ),
                dedupe_discussions=requested_dedupe_discussions,
                reverse_discussions=requested_reverse_discussions,
                case_sensitive_search=requested_case_sensitive_search,
                discussion_offset=requested_discussion_offset,
                min_content_length=requested_min_content_length,
                max_content_length=requested_max_content_length,
                min_persona_length=requested_min_persona_length,
                max_persona_length=requested_max_persona_length,
                min_phase_length=requested_min_phase_length,
                max_phase_length=requested_max_phase_length,
                min_search_length=requested_min_search_length,
                max_search_length=requested_max_search_length,
                min_search_word_count=requested_min_search_word_count,
                max_search_word_count=requested_max_search_word_count,
                min_content_word_count=requested_min_content_word_count,
                max_content_word_count=requested_max_content_word_count,
                persona_length=requested_persona_length,
                phase_length=requested_phase_length,
                content_length=requested_content_length,
                exclude_persona_length=requested_exclude_persona_length,
                exclude_phase_length=requested_exclude_phase_length,
                exclude_content_length=requested_exclude_content_length,
                search_length=requested_search_length,
                exclude_search_length=requested_exclude_search_length,
                search_word_count=requested_search_word_count,
                exclude_search_word_count=(
                    requested_exclude_search_word_count
                ),
                content_word_count=requested_content_word_count,
                exclude_content_word_count=(
                    requested_exclude_content_word_count
                ),
                persona_contains=requested_persona_contains,
                phase_contains=requested_phase_contains,
                persona_starts_with=requested_persona_starts_with,
                phase_starts_with=requested_phase_starts_with,
                persona_ends_with=requested_persona_ends_with,
                phase_ends_with=requested_phase_ends_with,
                exclude_persona_contains=requested_exclude_persona_contains,
                exclude_phase_contains=requested_exclude_phase_contains,
                content_contains=requested_content_contains,
                content_starts_with=requested_content_starts_with,
                content_ends_with=requested_content_ends_with,
                exclude_content_contains=(
                    requested_exclude_content_contains
                ),
                exclude_content_starts_with=(
                    requested_exclude_content_starts_with
                ),
                exclude_content_ends_with=(
                    requested_exclude_content_ends_with
                ),
                exclude_persona_starts_with=(
                    requested_exclude_persona_starts_with
                ),
                exclude_phase_starts_with=(
                    requested_exclude_phase_starts_with
                ),
                exclude_persona_ends_with=(
                    requested_exclude_persona_ends_with
                ),
                exclude_phase_ends_with=(
                    requested_exclude_phase_ends_with
                ),
            )
        elif fmt == "json":
            report = render_report_json(
                data,
                max_discussions=max_discussions,
                max_body_chars=max_body_chars,
                persona=requested_persona,
                phase=requested_phase,
                exclude_persona=requested_exclude_persona,
                exclude_phase=requested_exclude_phase,
                content=requested_content,
                exclude_content=requested_exclude_content,
                sort_discussions=requested_sort_discussions,
                search=requested_search,
                exclude_search=requested_exclude_search,
                search_starts_with=requested_search_starts_with,
                exclude_search_starts_with=(
                    requested_exclude_search_starts_with
                ),
                search_ends_with=requested_search_ends_with,
                exclude_search_ends_with=(
                    requested_exclude_search_ends_with
                ),
                search_contains=requested_search_contains,
                exclude_search_contains=(
                    requested_exclude_search_contains
                ),
                dedupe_discussions=requested_dedupe_discussions,
                reverse_discussions=requested_reverse_discussions,
                case_sensitive_search=requested_case_sensitive_search,
                discussion_offset=requested_discussion_offset,
                min_content_length=requested_min_content_length,
                max_content_length=requested_max_content_length,
                min_persona_length=requested_min_persona_length,
                max_persona_length=requested_max_persona_length,
                min_phase_length=requested_min_phase_length,
                max_phase_length=requested_max_phase_length,
                min_search_length=requested_min_search_length,
                max_search_length=requested_max_search_length,
                min_search_word_count=requested_min_search_word_count,
                max_search_word_count=requested_max_search_word_count,
                min_content_word_count=requested_min_content_word_count,
                max_content_word_count=requested_max_content_word_count,
                persona_length=requested_persona_length,
                phase_length=requested_phase_length,
                content_length=requested_content_length,
                exclude_persona_length=requested_exclude_persona_length,
                exclude_phase_length=requested_exclude_phase_length,
                exclude_content_length=requested_exclude_content_length,
                search_length=requested_search_length,
                exclude_search_length=requested_exclude_search_length,
                search_word_count=requested_search_word_count,
                exclude_search_word_count=(
                    requested_exclude_search_word_count
                ),
                content_word_count=requested_content_word_count,
                exclude_content_word_count=(
                    requested_exclude_content_word_count
                ),
                persona_contains=requested_persona_contains,
                phase_contains=requested_phase_contains,
                persona_starts_with=requested_persona_starts_with,
                phase_starts_with=requested_phase_starts_with,
                persona_ends_with=requested_persona_ends_with,
                phase_ends_with=requested_phase_ends_with,
                exclude_persona_contains=requested_exclude_persona_contains,
                exclude_phase_contains=requested_exclude_phase_contains,
                content_contains=requested_content_contains,
                content_starts_with=requested_content_starts_with,
                content_ends_with=requested_content_ends_with,
                exclude_content_contains=(
                    requested_exclude_content_contains
                ),
                exclude_content_starts_with=(
                    requested_exclude_content_starts_with
                ),
                exclude_content_ends_with=(
                    requested_exclude_content_ends_with
                ),
                exclude_persona_starts_with=(
                    requested_exclude_persona_starts_with
                ),
                exclude_phase_starts_with=(
                    requested_exclude_phase_starts_with
                ),
                exclude_persona_ends_with=(
                    requested_exclude_persona_ends_with
                ),
                exclude_phase_ends_with=(
                    requested_exclude_phase_ends_with
                ),
            )
        else:
            report = render_report(
                data,
                toc=toc,
                max_discussions=max_discussions,
                max_body_chars=max_body_chars,
                persona=requested_persona,
                phase=requested_phase,
                exclude_persona=requested_exclude_persona,
                exclude_phase=requested_exclude_phase,
                content=requested_content,
                exclude_content=requested_exclude_content,
                sort_discussions=requested_sort_discussions,
                search=requested_search,
                exclude_search=requested_exclude_search,
                search_starts_with=requested_search_starts_with,
                exclude_search_starts_with=(
                    requested_exclude_search_starts_with
                ),
                search_ends_with=requested_search_ends_with,
                exclude_search_ends_with=(
                    requested_exclude_search_ends_with
                ),
                search_contains=requested_search_contains,
                exclude_search_contains=(
                    requested_exclude_search_contains
                ),
                dedupe_discussions=requested_dedupe_discussions,
                reverse_discussions=requested_reverse_discussions,
                case_sensitive_search=requested_case_sensitive_search,
                discussion_offset=requested_discussion_offset,
                min_content_length=requested_min_content_length,
                max_content_length=requested_max_content_length,
                min_persona_length=requested_min_persona_length,
                max_persona_length=requested_max_persona_length,
                min_phase_length=requested_min_phase_length,
                max_phase_length=requested_max_phase_length,
                min_search_length=requested_min_search_length,
                max_search_length=requested_max_search_length,
                min_search_word_count=requested_min_search_word_count,
                max_search_word_count=requested_max_search_word_count,
                min_content_word_count=requested_min_content_word_count,
                max_content_word_count=requested_max_content_word_count,
                persona_length=requested_persona_length,
                phase_length=requested_phase_length,
                content_length=requested_content_length,
                exclude_persona_length=requested_exclude_persona_length,
                exclude_phase_length=requested_exclude_phase_length,
                exclude_content_length=requested_exclude_content_length,
                search_length=requested_search_length,
                exclude_search_length=requested_exclude_search_length,
                search_word_count=requested_search_word_count,
                exclude_search_word_count=(
                    requested_exclude_search_word_count
                ),
                content_word_count=requested_content_word_count,
                exclude_content_word_count=(
                    requested_exclude_content_word_count
                ),
                persona_contains=requested_persona_contains,
                phase_contains=requested_phase_contains,
                persona_starts_with=requested_persona_starts_with,
                phase_starts_with=requested_phase_starts_with,
                persona_ends_with=requested_persona_ends_with,
                phase_ends_with=requested_phase_ends_with,
                exclude_persona_contains=requested_exclude_persona_contains,
                exclude_phase_contains=requested_exclude_phase_contains,
                content_contains=requested_content_contains,
                content_starts_with=requested_content_starts_with,
                content_ends_with=requested_content_ends_with,
                exclude_content_contains=(
                    requested_exclude_content_contains
                ),
                exclude_content_starts_with=(
                    requested_exclude_content_starts_with
                ),
                exclude_content_ends_with=(
                    requested_exclude_content_ends_with
                ),
                exclude_persona_starts_with=(
                    requested_exclude_persona_starts_with
                ),
                exclude_phase_starts_with=(
                    requested_exclude_phase_starts_with
                ),
                exclude_persona_ends_with=(
                    requested_exclude_persona_ends_with
                ),
                exclude_phase_ends_with=(
                    requested_exclude_phase_ends_with
                ),
            )
        if check:
            summary = summarize_report(
                data,
                report,
                fmt if requested_format is not None else None,
                max_discussions=max_discussions,
                max_body_chars=max_body_chars,
                persona=requested_persona,
                phase=requested_phase,
                exclude_persona=requested_exclude_persona,
                exclude_phase=requested_exclude_phase,
                content=requested_content,
                exclude_content=requested_exclude_content,
                sort_discussions=requested_sort_discussions,
                search=requested_search,
                exclude_search=requested_exclude_search,
                search_starts_with=requested_search_starts_with,
                exclude_search_starts_with=(
                    requested_exclude_search_starts_with
                ),
                search_ends_with=requested_search_ends_with,
                exclude_search_ends_with=(
                    requested_exclude_search_ends_with
                ),
                search_contains=requested_search_contains,
                exclude_search_contains=(
                    requested_exclude_search_contains
                ),
                dedupe_discussions=requested_dedupe_discussions,
                reverse_discussions=requested_reverse_discussions,
                case_sensitive_search=requested_case_sensitive_search,
                discussion_offset=requested_discussion_offset,
                min_content_length=requested_min_content_length,
                max_content_length=requested_max_content_length,
                min_persona_length=requested_min_persona_length,
                max_persona_length=requested_max_persona_length,
                min_phase_length=requested_min_phase_length,
                max_phase_length=requested_max_phase_length,
                min_search_length=requested_min_search_length,
                max_search_length=requested_max_search_length,
                min_search_word_count=requested_min_search_word_count,
                max_search_word_count=requested_max_search_word_count,
                min_content_word_count=requested_min_content_word_count,
                max_content_word_count=requested_max_content_word_count,
                persona_length=requested_persona_length,
                phase_length=requested_phase_length,
                content_length=requested_content_length,
                exclude_persona_length=requested_exclude_persona_length,
                exclude_phase_length=requested_exclude_phase_length,
                exclude_content_length=requested_exclude_content_length,
                search_length=requested_search_length,
                exclude_search_length=requested_exclude_search_length,
                search_word_count=requested_search_word_count,
                exclude_search_word_count=(
                    requested_exclude_search_word_count
                ),
                content_word_count=requested_content_word_count,
                exclude_content_word_count=(
                    requested_exclude_content_word_count
                ),
                persona_contains=requested_persona_contains,
                phase_contains=requested_phase_contains,
                persona_starts_with=requested_persona_starts_with,
                phase_starts_with=requested_phase_starts_with,
                persona_ends_with=requested_persona_ends_with,
                phase_ends_with=requested_phase_ends_with,
                exclude_persona_contains=requested_exclude_persona_contains,
                exclude_phase_contains=requested_exclude_phase_contains,
                content_contains=requested_content_contains,
                content_starts_with=requested_content_starts_with,
                content_ends_with=requested_content_ends_with,
                exclude_content_contains=(
                    requested_exclude_content_contains
                ),
                exclude_content_starts_with=(
                    requested_exclude_content_starts_with
                ),
                exclude_content_ends_with=(
                    requested_exclude_content_ends_with
                ),
                exclude_persona_starts_with=(
                    requested_exclude_persona_starts_with
                ),
                exclude_phase_starts_with=(
                    requested_exclude_phase_starts_with
                ),
                exclude_persona_ends_with=(
                    requested_exclude_persona_ends_with
                ),
                exclude_phase_ends_with=(
                    requested_exclude_phase_ends_with
                ),
            )
            print(json.dumps(summary, sort_keys=True))
        elif to_stdout:
            sys.stdout.write(report.rstrip("\n") + "\n")
        else:
            write_report(report, target_output)
    except (ValueError, ReportError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1

    if not to_stdout and not check:
        print(
            f"{target_output} written ({report.count(chr(10)) + 1} lines)"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
