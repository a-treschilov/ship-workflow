"""Path scope matching and conservative overlap detection."""

import re


def glob_regex(pattern):
    """Translate a path glob: **/ matches zero or more segments, ** matches any remainder."""
    out, index = [], 0
    while index < len(pattern):
        if pattern.startswith("**/", index):
            out.append(r"(?:[^/]+/)*")
            index += 3
        elif pattern.startswith("**", index):
            out.append(r".*")
            index += 2
        elif pattern[index] == "*":
            out.append(r"[^/]*")
            index += 1
        elif pattern[index] == "?":
            out.append(r"[^/]")
            index += 1
        else:
            out.append(re.escape(pattern[index]))
            index += 1
    return "".join(out)


def in_scope(path, patterns, names=None):
    for pattern in patterns:
        if not re.search(r"[*?]", pattern):
            literal = pattern.rstrip("/")
            if (
                path == literal
                or path.startswith(literal + "/")
                or names is not None
                and names.intersects(path, [literal])
            ):
                return True
            continue
        if re.fullmatch(glob_regex(pattern), path):
            return True
    return False


def scope_prefix(pattern, relative_path):
    """Longest literal directory prefix of a path or glob; ambiguity resolves toward a conflict."""
    parts = []
    for part in relative_path(pattern).split("/"):
        if re.search(r"[*?\[\]{}]", part):
            break
        parts.append(part)
    return parts


def scopes_overlap(left, right, relative_path):
    a, b = scope_prefix(left, relative_path), scope_prefix(right, relative_path)
    n = min(len(a), len(b))
    return a[:n] == b[:n]
