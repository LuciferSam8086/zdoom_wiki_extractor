from __future__ import annotations

import argparse
import contextlib
import hashlib
import html
import json
import os
import re
import secrets
import sys
import threading
import time
import unicodedata
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote

import pypandoc
from lxml import etree
from rich.console import Console
from rich.progress import (
    BarColumn,
    Progress,
    ProgressColumn,
    TaskProgressColumn,
    TextColumn,
    TimeElapsedColumn,
    TimeRemainingColumn,
)
from rich.text import Text

WIKI_URL = "https://zdoom.org/wiki/"
ILLEGAL_CHARS = set('\\/:*?"<>|')
DEVICE_STEMS = {"con", "prn", "aux", "nul"} | {
    f"com{i}" for i in range(1, 10)
} | {f"lpt{i}" for i in range(1, 10)}
FENCED_MODELS = {"javascript", "css"}
TOKEN_PREFIX = "zzwikitemplate"
CATEGORY_PREFIX = "category:"
MANIFEST_FILENAME = ".extract-manifest.json"
MANIFEST_VERSION = 1
CONVERSION_VERSION = 2


def to_base36(value: int) -> str:
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    if value == 0:
        return "0"
    chars = []
    while value:
        value, rem = divmod(value, 36)
        chars.append(digits[rem])
    return "".join(reversed(chars))


SHA1_BASE36_LEN = 31


def sha1_base36(text: str) -> str:
    digest = hashlib.sha1(text.encode("utf-8")).digest()
    return to_base36(int.from_bytes(digest, "big")).zfill(SHA1_BASE36_LEN)


@dataclass
class Revision:
    id: int
    timestamp: str
    model: str
    sha1: str
    text: str


@dataclass
class Page:
    title: str
    ns: int
    id: int
    redirect: str | None
    revision: Revision


@dataclass
class PageResult:
    title: str
    categories: list[str]
    fallback_links: int
    empty: bool
    non_wikitext: bool
    pandoc_error: str | None
    cache_hit: bool = False
    written: bool = False
    input_fingerprint: str = ""
    output_sha256: str = ""


class _ConversionsColumn(ProgressColumn):
    def render(self, task) -> Text:
        fields = task.fields
        return Text(
            f"converted {fields.get('converted', 0)}"
            f" | cache hits {fields.get('cache_hits', 0)}"
            f" | written {fields.get('written', 0)}"
            f" | unchanged {fields.get('unchanged', 0)}"
            f" | failed {fields.get('failed', 0)}"
        )


class _RateColumn(ProgressColumn):
    def render(self, task) -> Text:
        speed = task.speed
        if not speed:
            return Text("- pages/s")
        return Text(f"{speed:.1f} pages/s")


class ConversionProgress:
    def __init__(
        self,
        total: int,
        enabled: bool = True,
        stream=None,
        clock=time.monotonic,
    ) -> None:
        self._total = total
        self._enabled = enabled
        self._stream = sys.stderr if stream is None else stream
        self._clock = clock
        self._completed = 0
        self._cache_hits = 0
        self._written = 0
        self._failed = 0
        self._closed = False
        self._disabled = False
        self._interactive = False
        self._progress = None
        self._task_id = None
        self._started_at = clock()
        self._last_checkpoint = self._started_at
        if not enabled:
            return
        try:
            console = None
            isatty = getattr(self._stream, "isatty", None)
            interactive = bool(isatty()) if isatty is not None else False
            if interactive:
                console = Console(file=self._stream)
                interactive = bool(console.is_terminal)
            if interactive:
                self._start_interactive(console)
            else:
                self._write_checkpoint(
                    self._started_at, complete=False, interrupted=False
                )
        except Exception:
            self._disabled = True
            self._stop_interactive()

    def _counter_fields(self) -> dict[str, int]:
        return {
            "converted": self._completed - self._cache_hits,
            "cache_hits": self._cache_hits,
            "written": self._written,
            "unchanged": self._completed - self._written,
            "failed": self._failed,
        }

    def _start_interactive(self, console: Console) -> None:
        self._progress = Progress(
            BarColumn(bar_width=20),
            TextColumn("{task.completed}/{task.total} pages"),
            TaskProgressColumn(),
            TimeElapsedColumn(),
            _RateColumn(),
            TimeRemainingColumn(),
            _ConversionsColumn(),
            console=console,
            auto_refresh=True,
            transient=False,
            get_time=self._clock,
            redirect_stdout=False,
            redirect_stderr=False,
        )
        self._task_id = self._progress.add_task(
            "", total=self._total, **self._counter_fields()
        )
        self._interactive = True
        self._progress.start()

    def _stop_interactive(self) -> None:
        progress = self._progress
        if progress is None:
            return
        live = getattr(progress, "live", None)
        thread = getattr(live, "_refresh_thread", None)
        try:
            progress.stop()
        except Exception:
            pass
        finally:
            if thread is not None and thread is not threading.current_thread():
                try:
                    thread.join(timeout=1.0)
                except Exception:
                    pass

    def advance(self, result: PageResult) -> None:
        if not self._enabled or self._closed or self._disabled:
            return
        self._completed += 1
        if result.cache_hit:
            self._cache_hits += 1
        if result.written:
            self._written += 1
        if result.pandoc_error is not None:
            self._failed += 1
        try:
            if self._interactive:
                self._progress.update(
                    self._task_id, advance=1, **self._counter_fields()
                )
            else:
                now = self._clock()
                if now - self._last_checkpoint >= 2.0:
                    self._last_checkpoint = now
                    self._write_checkpoint(now, complete=False, interrupted=False)
        except Exception:
            self._disabled = True
            self._stop_interactive()

    def close(self, complete: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        if not self._enabled or self._disabled:
            return
        try:
            if self._interactive:
                self._stop_interactive()
                self._stream.write("\n")
                self._stream.flush()
            else:
                now = self._clock()
                self._write_checkpoint(
                    now, complete=complete, interrupted=not complete
                )
                self._stream.flush()
        except Exception:
            self._disabled = True
            self._stop_interactive()

    def _write_checkpoint(
        self, now: float, complete: bool, interrupted: bool
    ) -> None:
        try:
            line = self._format_line(now, complete, interrupted)
            self._stream.write(line + "\n")
            self._stream.flush()
        except Exception:
            self._disabled = True

    def _format_line(self, now: float, complete: bool, interrupted: bool) -> str:
        elapsed = max(0.0, now - self._started_at)
        rate = self._rate(elapsed)
        rate_text = "-" if rate is None else f"{rate:.1f}"
        line = (
            f"Progress: {self._completed}/{self._total} pages"
            f" ({self._percent(complete)}%)"
            f" | elapsed {self._format_duration(elapsed)}"
            f" | {rate_text} pages/s"
            f" | eta {self._eta(rate)}"
            f" | converted {self._completed - self._cache_hits}"
            f" | cache hits {self._cache_hits}"
            f" | written {self._written}"
            f" | unchanged {self._completed - self._written}"
            f" | failed {self._failed}"
        )
        if interrupted:
            line += " | interrupted"
        return line

    def _percent(self, complete: bool) -> int:
        if self._total == 0:
            return 100 if complete else 0
        return 100 * self._completed // self._total

    def _rate(self, elapsed: float) -> float | None:
        if elapsed <= 0 or self._completed == 0:
            return None
        return self._completed / elapsed

    def _eta(self, rate: float | None) -> str:
        if rate is None:
            return "-"
        remaining = self._total - self._completed
        if remaining <= 0:
            return "0:00:00"
        return self._format_duration(remaining / rate)

    @staticmethod
    def _format_duration(seconds: float) -> str:
        total = max(0, int(seconds))
        hours, remainder = divmod(total, 3600)
        minutes, secs = divmod(remainder, 60)
        return f"{hours}:{minutes:02d}:{secs:02d}"


def parse_revision(elem) -> Revision:
    rid = ts = model = sha1 = text = ""
    for child in elem:
        tag = etree.QName(child).localname
        if tag == "id":
            rid = (child.text or "").strip()
        elif tag == "timestamp":
            ts = (child.text or "").strip()
        elif tag == "model":
            model = (child.text or "").strip()
        elif tag == "sha1":
            sha1 = (child.text or "").strip()
        elif tag == "text":
            text = child.text or ""
    return Revision(int(rid or 0), ts, model or "wikitext", sha1, text)


def parse_page(elem) -> Page:
    title = ""
    ns = 0
    pid = 0
    redirect = None
    best: Revision | None = None
    for child in elem:
        tag = etree.QName(child).localname
        if tag == "title":
            title = (child.text or "").strip()
        elif tag == "ns":
            ns = int((child.text or "0").strip() or 0)
        elif tag == "id":
            pid = int((child.text or "0").strip() or 0)
        elif tag == "redirect":
            redirect = child.get("title")
        elif tag == "revision":
            rev = parse_revision(child)
            if best is None or (rev.timestamp, rev.id) > (best.timestamp, best.id):
                best = rev
    if best is None:
        best = Revision(0, "", "wikitext", "", "")
    return Page(title, ns, pid, redirect, best)


def read_dump(path: Path) -> tuple[list[Page], list[tuple[str, bool]]]:
    pages: list[Page] = []
    mismatches: list[tuple[str, bool]] = []
    context = etree.iterparse(str(path), events=("end",), tag="{*}page")
    for _, elem in context:
        page = parse_page(elem)
        if page.revision.sha1:
            computed = sha1_base36(page.revision.text)
            if computed != page.revision.sha1:
                crlf = (
                    sha1_base36(page.revision.text.replace("\n", "\r\n"))
                    == page.revision.sha1
                )
                mismatches.append((page.title, crlf))
        pages.append(page)
        elem.clear()
        while elem.getprevious() is not None:
            del elem.getparent()[0]
    return pages, mismatches


def sanitize_stem(title: str) -> str:
    chars = []
    for ch in title:
        if ch in ILLEGAL_CHARS or unicodedata.category(ch) == "Cc":
            chars.append("_")
        else:
            chars.append(ch)
    stem = "".join(chars)
    if stem.casefold() in DEVICE_STEMS:
        stem += "_"
    return stem


def assign_filenames(
    pages: list[Page],
) -> tuple[dict[int, str], list[list[Page]]]:
    groups: dict[str, list[Page]] = {}
    for page in pages:
        key = sanitize_stem(page.title).casefold()
        groups.setdefault(key, []).append(page)
    names: dict[int, str] = {}
    collisions: list[list[Page]] = []
    for group in groups.values():
        group.sort(key=lambda p: p.id)
        for index, page in enumerate(group):
            stem = sanitize_stem(page.title)
            names[page.id] = stem + ".md" if index == 0 else f"{stem}_{page.id}.md"
        if len(group) > 1:
            collisions.append(group)
    return names, collisions


def normalize_title(part: str) -> str:
    return part.replace("_", " ").strip()


def wiki_url_for(title: str) -> str:
    return WIKI_URL + quote(title.replace(" ", "_"), safe=":._-~/")


def file_url(src: str) -> str:
    return wiki_url_for("File:" + src)


@dataclass
class Context:
    names: dict[int, str]
    exact: dict[str, str]
    ci: dict[str, list[str]]
    out: Path
    front_matter: bool

    def resolve(self, base: str) -> tuple[str, str] | None:
        filename = self.exact.get(base)
        if filename is not None:
            return filename, base
        candidates = self.ci.get(base.casefold(), [])
        if len(candidates) == 1:
            title = candidates[0]
            return self.exact[title], title
        return None


def build_indexes(
    pages: list[Page], names: dict[int, str]
) -> tuple[dict[str, str], dict[str, list[str]]]:
    exact: dict[str, str] = {}
    ci: dict[str, list[str]] = {}
    for page in pages:
        key = normalize_title(page.title)
        exact[key] = names[page.id]
        ci.setdefault(key.casefold(), []).append(key)
    return exact, ci


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def fingerprint(value) -> str:
    return sha256_hex(canonical_json(value).encode("utf-8"))


def page_fingerprint(page: Page) -> str:
    revision = page.revision
    return fingerprint(
        {
            "title": page.title,
            "namespace": page.ns,
            "page_id": page.id,
            "redirect": page.redirect,
            "revision_id": revision.id,
            "revision_timestamp": revision.timestamp,
            "content_model": revision.model,
            "text_sha256": sha256_hex(revision.text.encode("utf-8")),
        }
    )


def index_fingerprint(exact: dict[str, str], ci: dict[str, list[str]]) -> str:
    return fingerprint(
        {
            "exact": [[key, exact[key]] for key in sorted(exact)],
            "ci": [[key, sorted(ci[key])] for key in sorted(ci)],
        }
    )



LITERAL_ZONE_RE = re.compile(
    r"<(pre|nowiki|syntaxhighlight|gallery)\b[^>]*>.*?</\1\s*>", re.S | re.I
)
ATTR_PAIR_RE = re.compile(
    r"[\w-]+[ \t]*=[ \t]*(?:\"[^\"]*\"|'[^']*'|\S+)"
)


def scan_braced(text: str, start: int) -> int | None:
    stack: list[int] = []
    i = start
    n = len(text)
    while i < n:
        if text.startswith("{{{", i):
            stack.append(3)
            i += 3
        elif text.startswith("{{", i):
            stack.append(2)
            i += 2
        elif text.startswith("}}}", i) and stack and stack[-1] == 3:
            stack.pop()
            i += 3
            if not stack:
                return i
        elif text.startswith("}}", i) and stack and stack[-1] == 2:
            stack.pop()
            i += 2
            if not stack:
                return i
        else:
            i += 1
    return None


def fix_table_attribute_lines(masked: str, prefix: str) -> str:
    token_word = re.compile(rf"\b{re.escape(prefix)}\d+\b")

    def fix(line: str) -> str:
        if not (line.startswith("{|") or line.startswith("|-")):
            return line
        head, rest = line[:2], line[2:]
        rest = token_word.sub("", rest)
        if rest.count('"') % 2:
            rest += '"'
        pairs = ATTR_PAIR_RE.findall(rest)
        return head + (" " + " ".join(pairs) if pairs else "")

    return "\n".join(fix(line) for line in masked.split("\n"))


def extract_templates(text: str) -> tuple[str, dict[str, str]]:
    prefix = TOKEN_PREFIX
    while prefix in text:
        prefix += "x"
    zones = [match.span() for match in LITERAL_ZONE_RE.finditer(text)]
    tokens: dict[str, str] = {}
    out: list[str] = []
    i = 0
    count = 0
    n = len(text)
    zone = 0
    while i < n:
        while zone < len(zones) and zones[zone][1] <= i:
            zone += 1
        if zone < len(zones) and zones[zone][0] <= i:
            out.append(text[i : zones[zone][1]])
            i = zones[zone][1]
            continue
        limit = zones[zone][0] if zone < len(zones) else n
        j = text.find("{{", i, limit)
        if j == -1:
            out.append(text[i:limit])
            i = limit
            continue
        out.append(text[i:j])
        end = scan_braced(text, j)
        if end is None:
            out.append(text[j])
            i = j + 1
            continue
        token = f"{prefix}{count:08d}"
        count += 1
        tokens[token] = text[j:end]
        out.append(token)
        i = end
    masked = "".join(out)
    return fix_table_attribute_lines(masked, prefix), tokens


def restore_templates(text: str, tokens: dict[str, str]) -> str:
    for token, original in tokens.items():
        text = text.replace(token, original)
    return text


def code_fence(text: str, lang: str) -> str:
    runs = [len(run) for run in re.findall(r"`+", text)]
    fence = "`" * max(3, max(runs, default=0) + 1)
    return f"{fence}{lang}\n{text}\n{fence}"


ATTR_RE = re.compile(r'([\w-]+)="([^"]*)"')
FENCE_OPEN_RE = re.compile(r"( {0,3})(`{3,})")
FENCE_CLOSE_RE = re.compile(r" {0,3}`{3,}\s*$")
INLINE_CODE_RE = re.compile(r"(`+)(.*?)\1", re.S)
FIGURE_RE = re.compile(
    r"<figure>\s*<img\s+([^>]*?)>\s*(?:<figcaption>(.*?)</figcaption>)?\s*</figure>",
    re.S,
)
IMG_RE = re.compile(r"<img\s+([^>]*?)\s*/?>", re.S)
MD_IMAGE_RE = re.compile(r"!\[([^\]]*)\]\(")
ANCHOR_RE = re.compile(r"<a\s+([^>]*)>(.*?)</a>", re.S)
BLANKS_RE = re.compile(r"\n(?:[ \t]*\n){2,}")


def parse_attrs(source: str) -> dict[str, str]:
    return dict(ATTR_RE.findall(source))


def escape_link_text(text: str) -> str:
    text = text.replace("\\[", "[").replace("\\]", "]")
    return text.replace("[", "\\[").replace("]", "\\]")


def inline_to_md(source: str | None) -> str:
    if not source:
        return ""
    source = re.sub(r"<br\s*/?>", " ", source, flags=re.I)
    source = re.sub(r"<em>(.*?)</em>", r"*\1*", source, flags=re.S | re.I)
    source = re.sub(r"<strong>(.*?)</strong>", r"**\1**", source, flags=re.S | re.I)
    source = re.sub(r"<code>(.*?)</code>", r"`\1`", source, flags=re.S | re.I)
    source = re.sub(r"<[^>]+>", "", source)
    source = html.unescape(source)
    return source.strip()


def split_code_fences(text: str) -> list[tuple[bool, str]]:
    segments: list[tuple[bool, str]] = []
    buf: list[str] = []
    fence_len = 0
    in_fence = False

    def flush(code: bool) -> None:
        if buf:
            segments.append((code, "\n".join(buf)))
            buf.clear()

    for line in text.split("\n"):
        if in_fence:
            buf.append(line)
            stripped = line.strip()
            if FENCE_CLOSE_RE.match(line) and len(stripped) >= fence_len:
                flush(True)
                in_fence = False
        else:
            match = FENCE_OPEN_RE.match(line)
            if match:
                flush(False)
                in_fence = True
                fence_len = len(match.group(2))
                buf.append(line)
            else:
                buf.append(line)
    flush(in_fence)
    return segments


def mask_inline_code(segment: str) -> list[tuple[bool, str]]:
    parts: list[tuple[bool, str]] = []
    pos = 0
    for match in INLINE_CODE_RE.finditer(segment):
        parts.append((False, segment[pos : match.start()]))
        parts.append((True, match.group(0)))
        pos = match.end()
    parts.append((False, segment[pos:]))
    return parts


@dataclass
class LinkStats:
    categories: list[str] = field(default_factory=list)
    fallback: int = 0


def rewrite_figures(part: str, ctx: Context) -> str:
    def replace(match: re.Match) -> str:
        attrs = parse_attrs(match.group(1))
        src = html.unescape(attrs.get("src", ""))
        if not src or "://" in src:
            return match.group(0)
        caption = inline_to_md(match.group(2))
        caption = caption or html.unescape(attrs.get("title", ""))
        caption = caption or html.unescape(attrs.get("alt", ""))
        caption = caption or src
        return f"[{escape_link_text(caption)}]({file_url(src)})"

    return FIGURE_RE.sub(replace, part)


def rewrite_raw_images(part: str, ctx: Context) -> str:
    def replace(match: re.Match) -> str:
        attrs = parse_attrs(match.group(1))
        src = html.unescape(attrs.get("src", ""))
        if not src or "://" in src:
            return match.group(0)
        caption = html.unescape(attrs.get("title", ""))
        caption = caption or html.unescape(attrs.get("alt", ""))
        caption = caption or src
        return f"[{escape_link_text(caption)}]({file_url(src)})"

    return IMG_RE.sub(replace, part)


def parse_image_tail(segment: str, pos: int) -> tuple[int, str] | None:
    depth = 0
    i = pos
    n = len(segment)
    while i < n:
        ch = segment[i]
        if ch == '"' and depth == 0 and segment[i - 1] == " ":
            close = segment.find('"', i + 1)
            if close == -1:
                return None
            j = close + 1
            while j < n and segment[j] in " \t":
                j += 1
            if j < n and segment[j] == ")":
                return j + 1, segment[pos:i].rstrip()
            return None
        if ch == "(":
            depth += 1
        elif ch == ")":
            if depth == 0:
                return i + 1, segment[pos:i].rstrip()
            depth -= 1
        i += 1
    return None


def rewrite_md_images(part: str, ctx: Context) -> str:
    out: list[str] = []
    pos = 0
    while True:
        match = MD_IMAGE_RE.search(part, pos)
        if match is None:
            out.append(part[pos:])
            break
        parsed = parse_image_tail(part, match.end())
        if parsed is None:
            out.append(part[pos : match.end()])
            pos = match.end()
            continue
        end, src = parsed
        if not src or "://" in src:
            out.append(part[pos : match.start()])
            out.append(match.group(0))
            pos = end
            continue
        out.append(part[pos : match.start()])
        caption = match.group(1).strip() or src
        out.append(f"[{escape_link_text(caption)}]({file_url(src)})")
        pos = end
    return "".join(out)


def rewrite_anchors(
    part: str, ctx: Context, stats: LinkStats, front_matter: bool
) -> str:
    def replace(match: re.Match) -> str:
        attrs = parse_attrs(match.group(1))
        if "wikilink" not in attrs.get("class", "").split():
            return match.group(0)
        href = attrs.get("href")
        if not href:
            return match.group(0)
        base_raw, _, fragment = html.unescape(href).partition("#")
        base = normalize_title(base_raw)
        if base.lower().startswith(CATEGORY_PREFIX) and front_matter:
            name = base[len(CATEGORY_PREFIX) :].strip()
            if name:
                stats.categories.append(name)
            return ""
        if base.startswith(":"):
            base = base[1:].strip()
        label = inline_to_md(match.group(2))
        hit = ctx.resolve(base)
        if hit is None:
            stats.fallback += 1
            url = wiki_url_for(base)
            if fragment:
                url += "#" + fragment
            if not label:
                label = base
        else:
            filename, canonical = hit
            target = f"{filename}#{fragment}" if fragment else filename
            url = f"<{target}>"
            if not label:
                label = canonical
        return f"[{escape_link_text(label)}]({url})"

    return ANCHOR_RE.sub(replace, part)


def rewrite_body(
    markdown: str, ctx: Context
) -> tuple[str, list[str], int]:
    stats = LinkStats()
    out: list[str] = []
    for is_fence, segment in split_code_fences(markdown):
        if is_fence:
            out.append(segment)
            continue
        for is_code, part in mask_inline_code(segment):
            if is_code:
                out.append(part)
                continue
            part = rewrite_figures(part, ctx)
            part = rewrite_raw_images(part, ctx)
            part = rewrite_md_images(part, ctx)
            part = rewrite_anchors(part, ctx, stats, ctx.front_matter)
            out.append(BLANKS_RE.sub("\n\n", part))
    return "".join(out), stats.categories, stats.fallback


def render_front_matter(page: Page, categories: list[str]) -> str:
    lines = ["---"]
    for key, value in (
        ("title", json.dumps(page.title, ensure_ascii=False)),
        ("namespace", str(page.ns)),
        ("page_id", str(page.id)),
        ("revision_id", str(page.revision.id)),
        ("revision_timestamp", json.dumps(page.revision.timestamp)),
        ("content_model", json.dumps(page.revision.model)),
    ):
        lines.append(f"{key}: {value}")
    lines.append(f"categories: {json.dumps(categories, ensure_ascii=False)}")
    if page.redirect is not None:
        lines.append(f"redirect: {json.dumps(page.redirect, ensure_ascii=False)}")
    lines.append(f"wiki_url: {json.dumps(wiki_url_for(page.title), ensure_ascii=False)}")
    lines.append("---")
    return "\n".join(lines)


def assemble(page: Page, categories: list[str], body: str, front_matter: bool) -> str:
    parts: list[str] = []
    if front_matter:
        parts.append(render_front_matter(page, categories))
    parts.append(f"# {page.title}")
    if body:
        parts.append(body)
    return "\n\n".join(parts) + "\n"


def write_if_changed(path: Path, content: str) -> bool:
    data = content.encode("utf-8")
    try:
        if path.read_bytes() == data:
            return False
    except FileNotFoundError:
        pass
    path.write_bytes(data)
    return True


def convert_page(page: Page, ctx: Context) -> PageResult:
    revision = page.revision
    categories: list[str] = []
    fallback = 0
    error: str | None = None
    if revision.model in FENCED_MODELS:
        body = code_fence(revision.text, revision.model)
    else:
        try:
            masked, tokens = extract_templates(revision.text)
            markdown = pypandoc.convert_text(
                masked,
                "gfm",
                format="mediawiki",
                extra_args=["--wrap=none"],
                verify_format=False,
            )
        except Exception as exc:
            error = f"{type(exc).__name__}: {exc}"
            body = code_fence(revision.text, "")
        else:
            markdown, categories, fallback = rewrite_body(markdown, ctx)
            body = restore_templates(markdown, tokens).strip()
    content = assemble(page, categories, body, ctx.front_matter)
    written = write_if_changed(ctx.out / ctx.names[page.id], content)
    return PageResult(
        page.title,
        categories,
        fallback,
        revision.text == "",
        revision.model != "wikitext",
        error,
        written=written,
        input_fingerprint=page_fingerprint(page),
        output_sha256=sha256_hex(content.encode("utf-8")),
    )


def cached_result(page: Page, ctx: Context, entry: dict) -> PageResult | None:
    name = ctx.names[page.id]
    if entry["input_fingerprint"] != page_fingerprint(page):
        return None
    if entry["filename"] != name:
        return None
    path = ctx.out / name
    try:
        if not path.is_file() or sha256_hex(path.read_bytes()) != entry["sha256"]:
            return None
    except FileNotFoundError:
        return None
    return PageResult(
        page.title,
        list(entry["categories"]),
        entry["fallback_links"],
        entry["empty"],
        entry["non_wikitext"],
        None,
        cache_hit=True,
        input_fingerprint=entry["input_fingerprint"],
        output_sha256=entry["sha256"],
    )


def process_page(page: Page, ctx: Context, cache: dict[str, dict] | None) -> PageResult:
    if cache is not None:
        entry = cache.get(str(page.id))
        if entry is not None:
            result = cached_result(page, ctx, entry)
            if result is not None:
                return result
    return convert_page(page, ctx)


def valid_manifest_entry(entry) -> bool:
    if not isinstance(entry, dict):
        return False
    categories = entry.get("categories")
    return (
        all(
            isinstance(entry.get(key), str)
            for key in ("input_fingerprint", "filename", "sha256")
        )
        and isinstance(categories, list)
        and all(isinstance(category, str) for category in categories)
        and isinstance(entry.get("fallback_links"), int)
        and isinstance(entry.get("empty"), bool)
        and isinstance(entry.get("non_wikitext"), bool)
    )


def load_manifest(path: Path, expected: dict) -> dict[str, dict] | None:
    try:
        raw = json.loads(path.read_bytes())
    except (FileNotFoundError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    if any(raw.get(key) != value for key, value in expected.items()):
        return None
    pages = raw.get("pages")
    if not isinstance(pages, dict):
        return None
    if not all(valid_manifest_entry(entry) for entry in pages.values()):
        return None
    return pages


def manifest_pages(
    pages: list[Page], names: dict[int, str], results: list[PageResult]
) -> dict[str, dict]:
    entries: dict[str, dict] = {}
    for page, result in zip(pages, results):
        if result.pandoc_error is None:
            entries[str(page.id)] = {
                "input_fingerprint": result.input_fingerprint,
                "filename": names[page.id],
                "sha256": result.output_sha256,
                "categories": result.categories,
                "fallback_links": result.fallback_links,
                "empty": result.empty,
                "non_wikitext": result.non_wikitext,
            }
    return entries


def write_manifest(path: Path, manifest: dict) -> None:
    text = json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    temp = path.with_name(f"{path.name}.{secrets.token_hex(6)}.tmp")
    fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o666)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(text.encode("utf-8"))
        os.replace(temp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            temp.unlink()
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Extract a MediaWiki XML dump to GitHub-flavored Markdown pages."
    )
    parser.add_argument(
        "--backup",
        type=Path,
        default=Path("backup/zdoom-wiki.xml"),
        help="path to the MediaWiki XML dump",
    )
    parser.add_argument(
        "--out",
        type=Path,
        default=Path("pages"),
        help="output directory for the Markdown files",
    )
    parser.add_argument(
        "--jobs",
        type=int,
        default=os.cpu_count() or 1,
        help="number of parallel pandoc conversions",
    )
    parser.add_argument(
        "--no-front-matter",
        action="store_true",
        help="do not write YAML front matter",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="convert every page without reading or updating the cache manifest",
    )
    parser.add_argument(
        "--no-progress",
        action="store_true",
        help="do not show the conversion progress bar or checkpoints",
    )
    args = parser.parse_args(argv)
    if args.jobs < 1:
        parser.error("--jobs must be at least 1")
    started = time.monotonic()
    version = pypandoc.get_pandoc_version()
    if int(version.split(".")[0]) < 2:
        print(f"pandoc 2.0 or newer is required, found {version}", file=sys.stderr)
        return 1
    pages, mismatches = read_dump(args.backup)
    print(f"Read {len(pages)} pages from {args.backup}", flush=True)
    names, collisions = assign_filenames(pages)
    exact, ci = build_indexes(pages, names)
    args.out.mkdir(parents=True, exist_ok=True)
    ctx = Context(names, exact, ci, args.out, not args.no_front_matter)
    header = {
        "schema_version": MANIFEST_VERSION,
        "conversion_version": CONVERSION_VERSION,
        "pandoc_version": version,
        "front_matter": ctx.front_matter,
        "index_fingerprint": index_fingerprint(exact, ci),
    }
    manifest_path = args.out / MANIFEST_FILENAME
    cache = None if args.no_cache else load_manifest(manifest_path, header)
    progress = ConversionProgress(
        len(pages), enabled=not args.no_progress, stream=sys.stderr
    )
    try:
        with ThreadPoolExecutor(max_workers=args.jobs) as pool:
            results: list[PageResult | None] = [None] * len(pages)
            futures = {}
            try:
                for index, page in enumerate(pages):
                    futures[pool.submit(process_page, page, ctx, cache)] = index
                for future in as_completed(futures):
                    index = futures[future]
                    result = future.result()
                    results[index] = result
                    progress.advance(result)
            except BaseException:
                progress.close(complete=False)
                raise
        progress.close()
    except BaseException:
        progress.close(complete=False)
        raise
    if not args.no_cache:
        entries = manifest_pages(pages, names, results)
        write_manifest(manifest_path, {**header, "pages": entries})
    elapsed = time.monotonic() - started
    models: dict[str, int] = {}
    for result, page in zip(results, pages):
        if result.non_wikitext:
            models[page.revision.model] = models.get(page.revision.model, 0) + 1
    hits = sum(1 for r in results if r.cache_hit)
    written = sum(1 for r in results if r.written)
    print(f"Pages converted: {len(results) - hits} (cache hits: {hits})")
    print(f"Files written: {written} (unchanged: {len(results) - written})")
    print(f"Redirects: {sum(1 for p in pages if p.redirect is not None)}")
    print(f"Empty pages: {sum(1 for r in results if r.empty)}")
    detail = ", ".join(f"{count} {model}" for model, count in sorted(models.items()))
    print(f"Non-wikitext pages: {sum(1 for r in results if r.non_wikitext)} ({detail})")
    failures = [r for r in results if r.pandoc_error is not None]
    print(f"Pandoc failures: {len(failures)}")
    for result in failures:
        print(f"  {result.title}: {result.pandoc_error}")
    print(f"Name collisions: {len(collisions)}")
    for group in collisions:
        listing = ", ".join(f"{p.title} (id {p.id} -> {names[p.id]})" for p in group)
        print(f"  {listing}")
    explained = sum(1 for _, crlf in mismatches if crlf)
    print(
        f"SHA-1 mismatches: {len(mismatches)} ({explained} explained by carriage returns)"
    )
    for title, crlf in mismatches:
        if not crlf:
            print(f"  unexplained: {title}")
    print(f"Links fallen back to wiki URL: {sum(r.fallback_links for r in results)}")
    print(f"Elapsed: {elapsed:.1f}s")
    return 1 if failures else 0


if __name__ == "__main__":

    raise SystemExit(main())
