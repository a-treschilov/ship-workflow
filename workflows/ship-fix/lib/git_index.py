"""Parse Git index and configuration data for guarded source capture."""

import codecs
import os
import re
import struct


def nul_paths(output):
    return {os.fsdecode(path) for path in output.split(b"\0") if path}


def isolated_git_env():
    env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    env.update(GIT_CONFIG_NOSYSTEM="1", GIT_CONFIG_GLOBAL=os.devnull, GIT_OPTIONAL_LOCKS="0")
    return env


def exclude_index_entry(path):
    # A literal pathspec also matches descendants. Force an exact glob for a file
    # that shadows an excluded descendant, leaving other stages below it visible.
    tail = path[-1:]
    if tail in (b"\\", b"[", b"]", b"-", b"!", b"^"):
        tail = b"\\" + tail
    prefix = re.sub(rb"([*?\[\]\\])", rb"\\\1", path[:-1])
    return ":(top,exclude,glob)" + os.fsdecode(prefix + b"[" + tail + b"]")


def isolated_index_exclusions(data, oid_length, names, pathspecs, *, require):
    """Match index spellings to exclusion prefixes before Git can emit any tracked names.

    Git's literal pathspecs compare bytes and its icase pathspecs only fold ASCII.
    Inspect the private index snapshot with the same spelling policy as the walk.
    Keep only matched boundary prefixes and the split-index pointer, never a path list.
    """
    end = len(data) - oid_length
    require(end >= 12 and data[:4] == b"DIRC", "Invalid Git index header")
    version, count = struct.unpack_from(">II", data, 4)
    require(version in (2, 3, 4), "Unsupported Git index version")
    cursor, previous = 12, b""
    sparse, collapsed = False, {}
    depths = sorted({name.count("/") + 1 for name in names.read_excludes})
    for _ in range(count):
        start = cursor
        flags_at = start + 40 + oid_length
        require(flags_at + 2 <= end, "Truncated Git index entry")
        flags = struct.unpack_from(">H", data, flags_at)[0]
        cursor = flags_at + (4 if flags & 0x4000 else 2)
        strip = 0
        if version == 4:
            while True:
                require(cursor < end and strip <= len(previous), "Invalid Git index path compression")
                byte = data[cursor]
                cursor += 1
                strip = strip * 128 + (byte & 0x7F)
                if not byte & 0x80:
                    break
                strip += 1
            require(strip <= len(previous), "Invalid Git index path prefix")
        stop = data.find(b"\0", cursor, end)
        require(stop >= 0, "Unterminated Git index entry")
        previous = (
            previous[: len(previous) - strip] + data[cursor:stop] if version == 4 else data[cursor:stop]
        )
        require(min(len(previous), 0xFFF) == (flags & 0xFFF), "Invalid Git index path length")
        cursor = stop + 1 if version == 4 else start + ((stop + 8 - start) & ~7)
        if previous:  # Split-index replacements may inherit a name from the shared index.
            is_sparse = previous.endswith(b"/")
            sparse |= is_sparse
            raw = previous.removesuffix(b"/")
            require(not {b"", b".", b"..", b".git"}.intersection(raw.split(b"/")), "Unsafe Git index path")
            for depth in depths:
                components = raw.split(b"/", depth)
                boundary = os.fsdecode(b"/".join(components[:depth]))
                prefix = names.excluded_prefix(boundary)
                if prefix is not None:
                    pathspecs.add(f":(top,exclude,literal){prefix}")
                    break
            else:
                if is_sparse:
                    name = os.fsdecode(raw)
                    pathspecs.add(f":(top,exclude,literal){name}")
                    collapsed[name] = data[flags_at - oid_length : flags_at].hex()
                elif depths and len(components) <= depth and names.excluded(boundary, include_ancestors=True):
                    pathspecs.add(exclude_index_entry(raw))
    shared = None
    while cursor < end:
        require(cursor + 8 <= end, "Truncated Git index extension")
        kind, size = struct.unpack_from(">4sI", data, cursor)
        cursor += 8
        require(cursor + size <= end, "Truncated Git index extension payload")
        if kind == b"link":
            require(shared is None and size >= oid_length, "Invalid split Git index extension")
            shared = data[cursor : cursor + oid_length]
        cursor += size
    require(cursor == end, "Invalid Git index padding")
    return shared.hex() if shared and any(shared) else None, sparse, collapsed


def git_config_path(value, parent, *, require):
    value = os.fsdecode(value)
    require(not value.startswith("%(prefix)"), "Unsupported Git config path interpolation")
    expanded = os.path.expanduser(value)
    require(not expanded.startswith("~"), "Cannot resolve Git config path")
    return parent / expanded


def git_wildmatch(pattern, value, *, fold=False, pathname=True):
    """Match Git condition globs, keeping ordinary wildcards inside a component."""
    pattern, value = os.fsencode(pattern), os.fsencode(value)
    if fold:
        pattern, value = pattern.lower(), value.lower()
    tokens = re.finditer(rb"\\.|\[(?:\[:[a-z]+:\]|[^\]])+\]|\*+|\?|.", pattern, re.DOTALL)
    regex, skip = [], 0
    for match in tokens:
        if match.start() < skip:
            continue
        token = match[0]
        if token == b"?" or token.startswith(b"*"):
            if token == b"?":
                regex.append(b"[^/]" if pathname else b".")
            elif not pathname:
                regex.append(b".*")
            elif (
                len(token) > 1
                and (match.start() == 0 or pattern[match.start() - 1] == 47)
                and (match.end() == len(pattern) or pattern[match.end()] == 47)
            ):
                if match.end() == len(pattern):
                    regex.append(b".*")
                else:
                    regex.append(b"(?:[^/]*/)*")
                    skip = match.end() + 1
            else:
                regex.append(b"[^/]*")
        elif token.startswith(b"[") and len(token) > 1:
            classes = {
                b"alnum": b"A-Za-z0-9",
                b"alpha": b"A-Za-z",
                b"blank": b" \t",
                b"digit": b"0-9",
                b"lower": b"a-z",
                b"space": b" \t\r\n\f\v",
                b"upper": b"A-Z",
                b"xdigit": b"A-Fa-f0-9",
                b"cntrl": b"\x00-\x1f\x7f",
                b"graph": b"!-~",
                b"print": b" -~",
                b"punct": rb"!-/: -@\[-`{-~".replace(b" ", b""),
            }
            body = token[1:-1]
            negated = body.startswith((b"!", b"^"))
            body = body[1:] if negated else body
            body = re.sub(rb"\[:([a-z]+):\]", lambda m: classes.get(m[1], rb"\b\B"), body)
            if negated:
                body = b"^" + body
            regex.append((b"(?!/)" if pathname else b"") + b"[" + body + b"]")
        else:
            regex.append(re.escape(token[-1:]))
    try:
        return re.fullmatch(b"".join(regex), value, re.DOTALL) is not None
    except re.error:
        return False


def unquote_git_path(path, *, require):
    if path.startswith(b'"'):
        require(path.endswith(b'"'), "Invalid quoted Git object directory")
        return codecs.escape_decode(path[1:-1])[0]
    return path


def tree_entries(data, oid_length, *, require):
    position = 0
    while position < len(data):
        space = data.find(b" ", position)
        end = data.find(b"\0", position)
        require(position < space < end and end + oid_length < len(data), "Invalid Git tree entry")
        mode, name = data[position:space], data[space + 1 : end]
        require(b"/" not in name and name not in {b"", b".", b"..", b".git"}, "Unsafe Git tree entry")
        require(mode in {b"40000", b"100644", b"100755", b"120000", b"160000"}, "Unsupported Git tree mode")
        position = end + 1 + oid_length
        yield mode, os.fsdecode(name), data[end + 1 : position].hex()
