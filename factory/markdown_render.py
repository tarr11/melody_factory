"""Zero-XSS server-side GitHub-Flavored Markdown renderer for the read-only Factory web UI.

Escapes every raw character before emitting safe structural/inline HTML tags:
  - Leading spec metadata lines (`item:`, `melody_class:`, `allowed_languages:`) -> `.md-meta-pill` badges
  - Fenced code blocks (3+ backticks or tildes, e.g. ```score, ```rust, ````markdown)
  - ATX headings (`#`..`######`)
  - GFM pipe tables (`| A | B |` + alignment row, handling escaped `\|` and inline code)
  - Blockquotes (`> ...`) including GitHub-style `[!NOTE]` / `[!IMPORTANT]` / `[!WARNING]` callouts
  - Unordered & ordered lists (including indented sub-lists)
  - Inline `` `code` ``, `**bold**`, `*italic*`, word-bounded `_italic_` (never mangling `snake_case`), and safe links
"""

from __future__ import annotations

import html
import re
from urllib.parse import urlparse

_META_LINE_RE = re.compile(r"^([a-z][a-z0-9_-]{1,31}):\s+(.+?)\s*$")
_FENCE_OPEN_RE = re.compile(r"^\s*(`{3,}|~{3,})\s*([A-Za-z0-9_+.-]*)\s*$")
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*#*\s*$")
_HR_RE = re.compile(r"^\s*(?:-\s*-\s*-[-\s]*|\*\s*\*\s*\*[\*\s]*|_\s*_\s*_[_\s]*)$")
_TABLE_SEP_RE = re.compile(r"^\s*\|?(?:\s*:?-{2,}:?\s*\|)+\s*:?-{2,}:?\s*\|?\s*$")
_ALERT_RE = re.compile(r"^\[!(NOTE|TIP|IMPORTANT|WARNING|CAUTION)\]\s*(.*)$", re.IGNORECASE)
_UL_RE = re.compile(r"^(\s*)[-*+]\s+(.+)$")
_OL_RE = re.compile(r"^(\s*)(\d+)\.\s+(.+)$")
_INLINE_CODE_RE = re.compile(r"(``+)(.+?)\1|`([^`\n]+)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")
_SAFE_REL_HREF_RE = re.compile(r"^[A-Za-z0-9_./#:-]+$")


def _esc(text: str) -> str:
    return html.escape(text, quote=True)


def _is_safe_href(raw_href: str) -> bool:
    href = raw_href.strip()
    if not href or href.startswith("//") or "\\" in href:
        return False
    low = href.lower()
    if low.startswith(("javascript:", "data:", "vbscript:")):
        return False
    if href.startswith(("https://", "http://", "/", "#")):
        return True
    parsed = urlparse(href)
    if parsed.scheme:
        return False
    return bool(_SAFE_REL_HREF_RE.fullmatch(href))


def render_inline_markdown(text: str) -> str:
    """Escape HTML and render inline `` `code` ``, links, `**bold**`, `*italic*`, and word-bounded `_italic_`."""
    if not text:
        return ""
    code_slots: list[str] = []

    def _stash_code(m: re.Match[str]) -> str:
        raw_code = m.group(2) if m.group(2) is not None else m.group(3)
        idx = len(code_slots)
        code_slots.append(f'<code class="md-inline-code">{_esc(raw_code)}</code>')
        return f"\x00MDCODE{idx}\x00"

    working = _INLINE_CODE_RE.sub(_stash_code, text)

    link_slots: list[str] = []

    def _stash_link(m: re.Match[str]) -> str:
        label, raw_url = m.group(1), m.group(2)
        if not _is_safe_href(raw_url):
            return m.group(0)
        idx = len(link_slots)
        rendered_lbl = _format_emphasis(_esc(label))
        link_slots.append(f'<a class="item-link" href="{_esc(raw_url)}">{rendered_lbl}</a>')
        return f"\x00MDLINK{idx}\x00"

    working = _LINK_RE.sub(_stash_link, working)
    escaped = _esc(working)
    formatted = _format_emphasis(escaped)

    for idx, link_html in enumerate(link_slots):
        formatted = formatted.replace(f"\x00MDLINK{idx}\x00", link_html)
    for idx, code_html in enumerate(code_slots):
        formatted = formatted.replace(f"\x00MDCODE{idx}\x00", code_html)
    return formatted


def _format_emphasis(escaped_text: str) -> str:
    out = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", escaped_text)
    out = re.sub(r"(?<!\*)\*([^*\n]+?)\*(?!\*)", r"<em>\1</em>", out)
    out = re.sub(r"(?<![A-Za-z0-9_])_([^_\n]+?)_(?![A-Za-z0-9_])", r"<em>\1</em>", out)
    return out


def _split_pipe_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith(r"\|"):
        s = s[:-1]
    # Split on unescaped `|` while preserving `|` inside inline backticks
    cells: list[str] = []
    cur: list[str] = []
    in_tick = False
    i = 0
    while i < len(s):
        ch = s[i]
        if ch == "`":
            in_tick = not in_tick
            cur.append(ch)
        elif ch == "\\" and i + 1 < len(s) and s[i + 1] == "|" and not in_tick:
            cur.append("|")
            i += 1
        elif ch == "|" and not in_tick:
            cells.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
        i += 1
    cells.append("".join(cur).strip())
    return cells


def _is_table_start(lines: list[str], idx: int) -> bool:
    if idx + 1 >= len(lines):
        return False
    head = lines[idx].strip()
    sep = lines[idx + 1].strip()
    return ("|" in head) and bool(_TABLE_SEP_RE.fullmatch(sep))


def _render_table(lines: list[str], start: int) -> tuple[str, int]:
    headers = _split_pipe_row(lines[start])
    align_cells = _split_pipe_row(lines[start + 1])
    aligns: list[str] = []
    for ac in align_cells:
        c = ac.strip()
        if c.startswith(":") and c.endswith(":"):
            aligns.append("center")
        elif c.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    i = start + 2
    body_rows: list[list[str]] = []
    while i < len(lines):
        ln = lines[i].strip()
        if not ln or "|" not in ln or _FENCE_OPEN_RE.match(ln) or _HEADING_RE.match(ln):
            break
        body_rows.append(_split_pipe_row(lines[i]))
        i += 1

    ncols = max(len(headers), *(len(r) for r in body_rows)) if body_rows else len(headers)
    th_html = "".join(
        f'<th style="text-align:{aligns[c] if c < len(aligns) else "left"};">'
        f"{render_inline_markdown(headers[c] if c < len(headers) else '')}</th>"
        for c in range(ncols)
    )
    trs: list[str] = []
    for row in body_rows:
        tds = "".join(
            f'<td style="text-align:{aligns[c] if c < len(aligns) else "left"};">'
            f"{render_inline_markdown(row[c] if c < len(row) else '')}</td>"
            for c in range(ncols)
        )
        trs.append(f"<tr>{tds}</tr>")
    return f'<div class="md-table-wrap"><table><thead><tr>{th_html}</tr></thead><tbody>{"".join(trs)}</tbody></table></div>', i


def _match_list_item(line: str) -> tuple[int, str, str] | None:
    m_ul = _UL_RE.match(line)
    if m_ul:
        return (len(m_ul.group(1).expandtabs(2)), "ul", m_ul.group(2))
    m_ol = _OL_RE.match(line)
    if m_ol:
        return (len(m_ol.group(1).expandtabs(2)), "ol", m_ol.group(3))
    return None


def _render_list(lines: list[str], start: int, base_indent: int, tag: str) -> tuple[str, int]:
    items_html: list[str] = []
    i = start
    while i < len(lines):
        raw = lines[i]
        if not raw.strip():
            # Blank line ends list unless next non-blank line continues at >= base_indent
            if i + 1 < len(lines) and _match_list_item(lines[i + 1]) is not None:
                nxt_ind, nxt_tag, _ = _match_list_item(lines[i + 1])  # type: ignore[misc]
                if nxt_ind == base_indent and nxt_tag == tag:
                    i += 1
                    continue
            break
        if _FENCE_OPEN_RE.match(raw) or _HEADING_RE.match(raw) or _HR_RE.match(raw) or _is_table_start(lines, i):
            break
        m = _match_list_item(raw)
        if m is None:
            break
        ind, ltag, content = m
        if ind < base_indent or (ind == base_indent and ltag != tag):
            break
        if ind > base_indent:
            sub_html, i = _render_list(lines, i, ind, ltag)
            if items_html:
                items_html[-1] = items_html[-1][:-5] + sub_html + "</li>"
            else:
                items_html.append(f"<li>{sub_html}</li>")
            continue

        parts = [content.strip()]
        i += 1
        nested_blocks: list[str] = []
        while i < len(lines):
            peek = lines[i]
            if not peek.strip():
                break
            if _FENCE_OPEN_RE.match(peek) or _HEADING_RE.match(peek) or _HR_RE.match(peek) or _is_table_start(lines, i):
                break
            pm = _match_list_item(peek)
            if pm is not None:
                p_ind, p_tag, _ = pm
                if p_ind > base_indent:
                    sub_html, i = _render_list(lines, i, p_ind, p_tag)
                    nested_blocks.append(sub_html)
                    continue
                break
            lead_spaces = len(peek.expandtabs(2)) - len(peek.expandtabs(2).lstrip(" "))
            if lead_spaces > base_indent:
                parts.append(peek.strip())
                i += 1
            else:
                break
        items_html.append(f"<li>{render_inline_markdown(' '.join(parts))}{''.join(nested_blocks)}</li>")
    return f"<{tag}>{''.join(items_html)}</{tag}>", i


def render_markdown(raw_text: str | None, *, parse_leading_meta: bool = True) -> str:
    """Render Markdown `raw_text` into a sanitized `<div class="md-body">...</div>` block."""
    if not raw_text or not raw_text.strip():
        return ""
    lines = raw_text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[str] = []
    i = 0
    n = len(lines)

    while i < n and not lines[i].strip():
        i += 1

    if parse_leading_meta and i < n:
        meta_pairs: list[tuple[str, str]] = []
        j = i
        while j < n and lines[j].strip():
            mm = _META_LINE_RE.match(lines[j])
            if not mm:
                break
            meta_pairs.append((mm.group(1), mm.group(2)))
            j += 1
        if meta_pairs and (j == n or not lines[j].strip() or lines[j].lstrip().startswith("#")):
            pills = "".join(
                f'<span class="md-meta-pill"><span class="md-meta-key">{_esc(k)}:</span>'
                f'<span class="md-meta-val">{_esc(v)}</span></span>'
                for k, v in meta_pairs
            )
            blocks.append(f'<div class="md-meta-bar">{pills}</div>')
            i = j

    while i < n:
        ln = lines[i]
        stripped = ln.strip()
        if not stripped:
            i += 1
            continue

        m_fence = _FENCE_OPEN_RE.match(ln)
        if m_fence:
            fence_chars = m_fence.group(1)
            fence_ch = fence_chars[0]
            fence_len = len(fence_chars)
            lang = m_fence.group(2).strip()
            i += 1
            code_lines: list[str] = []
            close_re = re.compile(rf"^\s*{re.escape(fence_ch)}{{{fence_len},}}\s*$")
            while i < n and not close_re.match(lines[i]):
                code_lines.append(lines[i])
                i += 1
            if i < n:
                i += 1
            code_escaped = _esc("\n".join(code_lines))
            if lang:
                blocks.append(
                    f'<div class="md-code-wrap"><div class="md-code-lang">{_esc(lang)}</div>'
                    f'<pre class="md-code"><code>{code_escaped}</code></pre></div>'
                )
            else:
                blocks.append(f'<div class="md-code-wrap"><pre class="md-code"><code>{code_escaped}</code></pre></div>')
            continue

        m_head = _HEADING_RE.match(stripped)
        if m_head:
            lvl = min(6, len(m_head.group(1)))
            blocks.append(f"<h{lvl}>{render_inline_markdown(m_head.group(2))}</h{lvl}>")
            i += 1
            continue

        if _HR_RE.match(stripped):
            blocks.append('<hr class="md-hr">')
            i += 1
            continue

        if _is_table_start(lines, i):
            tbl_html, i = _render_table(lines, i)
            blocks.append(tbl_html)
            continue

        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_raw = lines[i].strip()[1:]
                if q_raw.startswith(" "):
                    q_raw = q_raw[1:]
                q_lines.append(q_raw)
                i += 1
            alert_cls = ""
            alert_hdr = ""
            if q_lines:
                ma = _ALERT_RE.match(q_lines[0].strip())
                if ma:
                    kind = ma.group(1).upper()
                    rest = ma.group(2).strip()
                    alert_cls = f" md-alert-{kind.lower()}"
                    alert_hdr = f'<div class="md-alert-title">{_esc(kind)}</div>'
                    q_lines = ([rest] if rest else []) + q_lines[1:]
            inner = render_markdown("\n".join(q_lines), parse_leading_meta=False)
            blocks.append(f'<blockquote class="md-quote{alert_cls}">{alert_hdr}{inner}</blockquote>')
            continue

        lm = _match_list_item(ln)
        if lm is not None:
            ind, ltag, _ = lm
            lst_html, i = _render_list(lines, i, ind, ltag)
            blocks.append(lst_html)
            continue

        para_lines: list[str] = [stripped]
        i += 1
        while i < n:
            nxt = lines[i]
            nxt_s = nxt.strip()
            if (
                not nxt_s
                or _FENCE_OPEN_RE.match(nxt)
                or _HEADING_RE.match(nxt_s)
                or _HR_RE.match(nxt_s)
                or nxt_s.startswith(">")
                or _match_list_item(nxt) is not None
                or _is_table_start(lines, i)
            ):
                break
            para_lines.append(nxt_s)
            i += 1
        blocks.append(f"<p>{render_inline_markdown(' '.join(para_lines))}</p>")

    return f'<div class="md-body">{"".join(blocks)}</div>'
