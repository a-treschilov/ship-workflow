"""Frozen v1 Markdown link semantics for independently audited archives.

Do not alter published v1 behavior. Introduce a new renderer version instead.
"""

import posixpath
import re
import html
from urllib.parse import quote, unquote, urlsplit, urlunsplit


_DESTINATION = re.compile(r"(?:<(?P<angle>[^>\n]*)>|(?P<bare>[^\s()<>]+))")
_REFERENCE = re.compile(r"^( {0,3}\[[^\]\n]+\]:\s*)")
_NESTED_REFERENCE = re.compile(r"^\s*(?:>\s*)+\[[^\]\n]+\]:")
_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LINK_END = re.compile(r'''(?:[ \t]+(?:"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|\((?:[^)\\]|\\.)*\)))?[ \t]*\)''')
_HTML_TAG = re.compile(r'''<([A-Za-z][A-Za-z0-9:-]*)\b(?:[^>"']|"[^"]*"|'[^']*')*>''')
_HTML_ATTR = re.compile(r'''(?i)(?<![\w:-])(href|src|poster|cite|action|formaction)\s*=\s*(["'])(.*?)\2''')
_HTML_URL_START = re.compile(r"(?i)(?<![\w:-])(?:href|src|poster|cite|action|formaction)\s*=")


def rebase_target(target, old_directory, new_directory, *, source=None, destination=None):
    """Keep a relative URL pointed at the same project path after a plan move."""
    parsed = urlsplit(target)
    if parsed.scheme or parsed.netloc or not parsed.path or parsed.path.startswith("/"):
        return target
    if (re.search(r"%(?![0-9a-fA-F]{2})|%(?:2f|5c)", parsed.path, flags=re.IGNORECASE)
            or re.search(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);", parsed.path)):
        raise ValueError("Ambiguous encoded Markdown destination")
    decoded = unquote(parsed.path, encoding="utf-8", errors="strict")
    absolute = posixpath.normpath(posixpath.join(old_directory, decoded))
    if source is not None and destination is not None and absolute == posixpath.normpath(source):
        absolute = posixpath.normpath(destination)
    relative = posixpath.relpath(absolute, new_directory)
    if decoded.endswith("/") and not relative.endswith("/"):
        relative += "/"
    encoded = quote(relative, safe="/@!$&'*,;=+-._~")
    return urlunsplit(("", "", encoded, parsed.query, parsed.fragment))


def rebase(markdown, source, destination):
    """Rebase unambiguous inline and reference links, rejecting unsupported syntax."""
    if not isinstance(markdown, str) or not source.startswith("/") or not destination.startswith("/"):
        raise ValueError("Plan text and absolute paths are required")
    old_dir, new_dir = posixpath.dirname(source), posixpath.dirname(destination)
    return rewrite(markdown, lambda target: rebase_target(target, old_dir, new_dir,
                                                          source=source, destination=destination))


def retarget(markdown, index, source, destination):
    """Update an index's links to the moved plan without changing other targets."""
    transform, count = retarget_transform(index, source, destination)
    result = rewrite(markdown, transform)
    return result, count[0]


def retarget_transform(index, source, destination):
    """Return a destination transformer and a mutable match counter."""
    if not all(isinstance(item, str) and item.startswith("/") for item in (index, source, destination)):
        raise ValueError("Index and plan paths must be absolute")
    directory = posixpath.dirname(index)
    matches = [0]

    def replace(target):
        parsed = urlsplit(target)
        if parsed.scheme or parsed.netloc or not parsed.path:
            return target
        decoded = unquote(parsed.path, encoding="utf-8", errors="strict")
        resolved = posixpath.normpath(decoded if decoded.startswith("/") else posixpath.join(directory, decoded))
        if resolved != posixpath.normpath(source):
            return target
        if (re.search(r"%(?![0-9a-fA-F]{2})|%(?:2f|5c)", parsed.path, flags=re.IGNORECASE)
                or re.search(r"&(?:#[0-9]+|#x[0-9a-fA-F]+|[a-zA-Z][a-zA-Z0-9]+);", parsed.path)):
            raise ValueError("Ambiguous encoded index destination")
        path = destination if decoded.startswith("/") else posixpath.relpath(destination, directory)
        matches[0] += 1
        return urlunsplit(("", "", quote(path, safe="/@!$&'*,;=+-._~"), parsed.query, parsed.fragment))

    return replace, matches


def rewrite(markdown, transform):
    """Apply a destination transform to the supported Markdown link syntax."""
    if not isinstance(markdown, str):
        raise ValueError("Plan or index must be text")
    return "".join(rewrite_lines(markdown.splitlines(keepends=True), transform))


def rewrite_lines(lines, transform):
    """Apply the same Markdown transformation incrementally across input lines."""
    fence, comment = None, False
    for line in lines:
        match = _FENCE.match(line) if not comment else None
        if match:
            marker, tail = match.groups()
            if fence is None:
                fence = (marker[0], len(marker))
            elif marker[0] == fence[0] and len(marker) >= fence[1] and not tail.strip():
                fence = None
            yield line
            continue
        if fence is not None:
            yield line
            continue
        if _NESTED_REFERENCE.match(line):
            raise ValueError("Nested Markdown references require explicit plan migration")
        if line.startswith(("    ", "\t")):
            if "](" in line or _REFERENCE.match(line.lstrip()) or re.search(r"(?i)<(?:a|img)\b", line):
                raise ValueError("Indented Markdown links require explicit plan migration")
            yield line
            continue
        reference = _REFERENCE.match(line)
        if reference:
            start = reference.end()
            target = _DESTINATION.match(line, start)
            if not target:
                raise ValueError("Unsupported Markdown reference destination")
            raw = target.group("angle") if target.group("angle") is not None else target.group("bare")
            if "\\" in raw or (target.end() < len(line) and line[target.end()] in "()"):
                raise ValueError("Unsupported Markdown reference destination")
            result = transform(raw)
            wrapped = "<" + result + ">" if target.group("angle") is not None else result
            yield line[:start] + wrapped + line[target.end():]
            continue
        result, offset, code, brackets = [], 0, None, 0
        while offset < len(line):
            if comment:
                end = line.find("-->", offset)
                if end < 0:
                    result.append(line[offset:])
                    offset = len(line)
                else:
                    result.append(line[offset:end + 3])
                    offset, comment = end + 3, False
                continue
            if code is None and line.startswith("<!--", offset):
                comment = True
                continue
            if line[offset] == "`":
                end = offset
                while end < len(line) and line[end] == "`":
                    end += 1
                count = end - offset
                code = count if code is None else None if code == count else code
                result.append(line[offset:end])
                offset = end
                continue
            if code is None and line[offset] == "<" and (offset == 0 or line[offset - 1] != "\\"):
                tag = _HTML_TAG.match(line, offset)
                if tag:
                    name, raw = tag.group(1).lower(), tag.group(0)
                    if name in {"base", "script", "style", "object"} or re.search(r"(?i)\bsrcset\s*=|\bstyle\s*=.*url\(", raw):
                        raise ValueError("Unsupported HTML URL context")
                    attrs = list(_HTML_ATTR.finditer(raw))
                    if len(attrs) != len(list(_HTML_URL_START.finditer(raw))):
                        raise ValueError("Unquoted or ambiguous HTML URL")
                    def replace_attr(match):
                        original = html.unescape(match.group(3))
                        changed = transform(original)
                        if changed == original:
                            return match.group(0)
                        prefix = match.group(0)[:match.start(3) - match.start()]
                        return prefix + html.escape(changed, quote=True) + match.group(2)
                    result.append(_HTML_ATTR.sub(replace_attr, raw))
                    offset = tag.end()
                    continue
                if re.match(r"<[A-Za-z][A-Za-z0-9:-]*\b", line[offset:]):
                    raise ValueError("Multiline or malformed HTML tag")
            if code is None and line.startswith("](", offset) and (offset == 0 or line[offset - 1] != "\\"):
                if brackets == 0:
                    raise ValueError("Unsupported multiline or ambiguous Markdown link")
                start = offset + 2
                target = _DESTINATION.match(line, start)
                if not target:
                    raise ValueError("Unsupported Markdown link destination")
                raw = target.group("angle") if target.group("angle") is not None else target.group("bare")
                end = _LINK_END.match(line, target.end())
                if "\\" in raw or end is None:
                    raise ValueError("Unsupported Markdown link destination")
                rebased = transform(raw)
                wrapped = "<" + rebased + ">" if target.group("angle") is not None else rebased
                result.append("](" + wrapped + line[target.end():end.end()])
                brackets -= 1
                offset = end.end()
                continue
            if code is None and (offset == 0 or line[offset - 1] != "\\"):
                if line[offset] == "[":
                    brackets += 1
                elif line[offset] == "]" and brackets:
                    brackets -= 1
            result.append(line[offset])
            offset += 1
        if code is not None:
            raise ValueError("Unclosed inline code in plan")
        yield "".join(result)
    if fence is not None:
        raise ValueError("Unclosed code fence in plan")
    if comment:
        raise ValueError("Unclosed HTML comment in plan")
