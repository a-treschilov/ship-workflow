"""Capture Git metadata through an isolated private index and worktree."""

from contextlib import ExitStack
import os
from pathlib import Path, PurePosixPath
import re
import socket
import stat
import subprocess
import sys
from typing import Any, NamedTuple


class GitCaptureAccess(NamedTuple):
    capture_bytes: Any
    capture_lstat: Any
    capture_open: Any
    directory_status: Any
    git_config_path: Any
    git_wildmatch: Any
    guarded_file: Any
    guarded_git_executable: Any
    isolated_git_env: Any
    isolated_index_exclusions: Any
    nul_paths: Any
    open_directory: Any
    require: Any
    resolve_guarded: Any
    spelling_key: Any
    tree_entries: Any
    unquote_git_path: Any


class CaptureGit:
    """Run Git against a private index, refs and ignore files with no live repository pointers."""

    def __init__(self, scratch, names, tables, *, access):
        self.access = access
        self.names = names
        self.tables = tables
        self.gitdir = scratch / "git"
        self.common = self.gitdir
        self.worktree = scratch / "worktree"
        self.worktree.mkdir()
        (self.gitdir / "objects").mkdir(parents=True)
        (self.gitdir / "refs").mkdir()
        (self.gitdir / "HEAD").write_bytes(b"ref: refs/heads/unused\n")
        self.env = self.access.isolated_git_env()
        self.parsed = {}
        self.condition_kinds = {}
        self.git = self.access.guarded_git_executable(self.worktree, self.guard)

    def guard(self, path):
        return self.access.resolve_guarded(path, self.tables)

    def guarded_file(self, path):
        return self.access.guarded_file(path, self.guard)

    def run(self, *args, **kwargs):
        return subprocess.run([self.git, "--git-dir", str(self.gitdir), "--work-tree", str(self.worktree), *args],
                              cwd=self.worktree, env=self.env, capture_output=True, **kwargs)

    def config(self, path):
        config = self.guarded_file(path)
        if config is None:
            return path, []
        if config in self.parsed:
            return config, self.parsed[config]
        result = self.run("config", "--file", "-", "--no-includes", "--null", "--list",
                          input=self.access.capture_bytes(config))
        self.access.require(result.returncode == 0, "Cannot read Git config for restricted capture")
        entries = [entry.partition(b"\n") for entry in result.stdout.split(b"\0") if entry]
        self.parsed[config] = [(key, value if separator else b"true") for key, separator, value in entries]
        return config, self.parsed[config]

    def config_path(self, value, parent):
        if value.startswith(b"%(prefix)/"):
            quoted = value.replace(b"\\", b"\\\\").replace(b'"', b'\\"').replace(b"\n", b"\\n")
            result = self.run("config", "--file", "-", "--path", "--get", "ship.path",
                              input=b'[ship]\npath = "' + quoted + b'"\n')
            self.access.require(result.returncode == 0, "Cannot expand Git config path")
            return parent / os.fsdecode(result.stdout.removesuffix(b"\n"))
        return self.access.git_config_path(value, parent)

    def system_config(self):
        disabled = os.environ.get("GIT_CONFIG_NOSYSTEM", "").lower()
        if disabled in {"1", "true", "yes", "on"}:
            return None
        if "GIT_CONFIG_SYSTEM" in os.environ:
            return self.names.root / os.environ["GIT_CONFIG_SYSTEM"]
        # An isolated `git var` suppresses disclosure of its default path. Discover the
        # build constant without allowing Git to open the live config to report it.
        reported = self.run("--exec-path")
        self.access.require(reported.returncode == 0, "Cannot find the Git installation")
        installed = Path(os.fsdecode(reported.stdout.removesuffix(b"\n")))
        binary = installed.parent.parent / "bin/git"
        if self.guarded_file(binary) is None:
            binary = Path(self.git)
        executable = self.guarded_file(binary)
        self.access.require(executable is not None, "Cannot read the Git executable")
        candidates = set(re.findall(rb"(?:^|\0)((?:/|etc/)[^\0\r\n\t]{0,512}/?gitconfig)(?=\0)",
                                    self.access.capture_bytes(executable)))
        # An Xcode Git launcher can delegate to a platform Git that uses /etc.
        if not candidates and sys.platform == "darwin" and binary == Path("/usr/bin/git"):
            candidates = {b"/etc/gitconfig"}
        self.access.require(len(candidates) == 1, "Cannot find the system Git config safely; set GIT_CONFIG_SYSTEM")
        path = candidates.pop()
        return self.config_path(path if path.startswith(b"/") else b"%(prefix)/" + path, self.names.root)

    def supports_condition(self, name):
        if name not in self.condition_kinds:
            probe = self.gitdir / "include-probe"
            probe.write_bytes(b"[ship]\nmatched = yes\n")
            # The only possible included file is generated inside the private Git directory.
            config = b'[includeIf "' + name + b':**"]\npath = ' + os.fsencode(probe) + b"\n"
            result = self.run("config", "--file", "-", "--includes", "--get", "ship.matched", input=config)
            self.condition_kinds[name] = result.returncode == 0 and result.stdout == b"yes\n"
        return self.condition_kinds[name]

    def effective_config(self, sources, git_dirs, branch):
        remote_prefix = b"hasconfig:remote.*.url:"

        def condition(raw, source, remotes):
            key, _, value = raw.partition(b":")
            if key in (b"gitdir", b"gitdir/i", b"worktree", b"worktree/i"):
                if key.startswith(b"worktree") and not self.supports_condition(key):
                    return False
                paths = git_dirs if key.startswith(b"gitdir") else (self.names.root,)
                return any(match_path(key, value, source, actual) for actual in paths)
            if key == b"onbranch":
                return branch is not None and self.access.git_wildmatch(value + (b"**" if value.endswith(b"/") else b""), branch)
            if key == b"hostname":
                return self.supports_condition(key) and self.access.git_wildmatch(value, socket.gethostname(), pathname=False)
            if raw.startswith(remote_prefix):
                return any(self.access.git_wildmatch(raw[len(remote_prefix):], url) for url in remotes)
            return False

        def match_path(key, value, source, actual):
            if value.startswith(b"./"):
                base = str(source.parent) + "/"
                text = str(actual)
                left, right = os.fsencode(text), os.fsencode(base)
                if key.endswith(b"/i"):
                    left, right = left.lower(), right.lower()
                if not left.startswith(right):
                    return False
                text, pattern = text[len(base):], os.fsdecode(value[2:])
            else:
                text = str(actual)
                pattern = os.fsdecode(value)
                if pattern.startswith("~"):
                    user, separator, suffix = pattern.partition("/")
                    home = os.path.expanduser(user)
                    if not home.startswith("~"):
                        pattern = str(self.guard(Path(home).absolute())) + separator + suffix
                elif pattern.startswith("%(prefix)/"):
                    expanded = str(self.config_path(value, actual))
                    pattern = expanded + ("/" if pattern.endswith("/") else "")
                if not pattern.startswith("/"):
                    pattern = "**/" + pattern
            return self.access.git_wildmatch(pattern + ("**" if pattern.endswith("/") else ""), text,
                                 fold=key.endswith(b"/i"))

        def entries(paths, remotes, parents=(), found_by_url=False):
            for path in paths:
                source, rows = self.config(path)
                self.access.require(source not in parents and len(parents) <= 10, "Cyclic or deeply nested Git config includes")
                for key, value in rows:
                    match = key.removeprefix(b"includeif.").removesuffix(b".path")
                    by_url = key.startswith(b"includeif." + remote_prefix)
                    if key == b"include.path" or (key.startswith(b"includeif.") and key.endswith(b".path") and
                                                  condition(match, source, remotes)):
                        included = self.config_path(value, path.parent)
                        yield from entries([included], remotes, (*parents, source), found_by_url or by_url)
                    elif key.startswith(b"remote.") and key.endswith(b".url"):
                        self.access.require(not found_by_url, "Remote URLs are forbidden inside hasconfig includes")
                        yield key, value
                    elif not key.startswith(b"includeif."):
                        yield key, value

        remotes = [value for key, value in entries(sources, ()) if key.startswith(b"remote.") and key.endswith(b".url")]
        return dict(entries(sources, remotes))

    def tracked(self, index, git_dir, common, algorithm):
        excludes = {f":(top,exclude,literal){name}" for name in self.names.read_excludes}
        options, sparse_flag = [], []
        collapsed = {}
        if index is not None:
            oid_length = 32 if algorithm == b"sha256" else 20
            data = self.access.capture_bytes(index)
            shared, sparse, collapsed = self.access.isolated_index_exclusions(data, oid_length, self.names, excludes)
            (self.gitdir / "index").write_bytes(data)
            if shared:
                name = f"sharedindex.{shared}"
                shared_index = self.guarded_file(git_dir / name)
                self.access.require(shared_index is not None, "Missing shared Git index")
                data = self.access.capture_bytes(shared_index)
                nested, shared_sparse, _ = self.access.isolated_index_exclusions(data, oid_length, self.names, excludes)
                self.access.require(nested is None and not shared_sparse, "Invalid shared Git index")
                (self.gitdir / name).write_bytes(data)
            if sparse:
                (self.gitdir / "info").mkdir()
                (self.gitdir / "info/sparse-checkout").write_text("/*\n!/*/\n")
                options = ["-c", "core.sparseCheckout=true", "-c", "core.sparseCheckoutCone=true",
                           "-c", "index.sparse=true"]
                sparse_flag = ["--sparse"]
        result = self.run(*options, "ls-files", "-z", "--cached", *sparse_flag, "--", *sorted(excludes))
        self.access.require(result.returncode == 0 and not result.stderr, "Cannot read isolated Git index for capture")
        (self.gitdir / "index").unlink(missing_ok=True)
        paths = self.access.nul_paths(result.stdout)
        self.access.require(not any(self.names.excluded(path, include_ancestors=True) for path in paths),
                "Isolated Git index lookup returned a path intersecting read_excludes")
        return paths | (self.expand_sparse(common, collapsed, oid_length) if collapsed else set())

    def expand_sparse(self, common, collapsed, oid_length):
        stores, seen = [common / "objects"], set()
        object_dirs = []
        for candidate in stores:
            directory = self.guard(candidate)
            if directory in seen:
                continue
            seen.add(directory)
            object_dirs.append(directory)
            alternates = self.guarded_file(directory / "info/alternates")
            if alternates is not None:
                for entry in self.access.capture_bytes(alternates).splitlines():
                    if entry:
                        stores.append(directory / os.fsdecode(self.access.unquote_git_path(entry)))
        target = self.common / "objects"
        pack_dir = target / "pack"
        pack_dir.mkdir(exist_ok=True)
        paths = set()
        with ExitStack() as stack:
            packs = {}
            for directory in object_dirs:
                parent = self.guard(directory / "pack")
                if not self.access.directory_status(parent, True):
                    continue
                with self.access.open_directory(parent) as fd:
                    entries = os.listdir(fd)
                for name in entries:
                    if name in packs or not re.fullmatch(r"pack-[0-9a-f]+\.(?:pack|idx)", name):
                        continue
                    source = self.guarded_file(parent / name)
                    self.access.require(source is not None, "Git pack changed during capture")
                    handle = stack.enter_context(self.access.capture_open(source))
                    packs[name] = handle.fileno()
                    link = pack_dir / name
                    link.symlink_to(f"/dev/fd/{handle.fileno()}")
                    stack.callback(link.unlink)
            pending = [(path, oid, frozenset()) for path, oid in collapsed.items()]
            while pending:
                prefix, oid, ancestors = pending.pop()
                self.access.require(oid not in ancestors, "Sparse Git tree contains an object cycle")
                loose = f"{oid[:2]}/{oid[2:]}"
                for directory in object_dirs:
                    source = self.guarded_file(directory / loose)
                    if source is None:
                        continue
                    (target / loose).parent.mkdir(exist_ok=True)
                    with self.access.capture_open(source) as handle:
                        (target / loose).write_bytes(handle.read())
                    break
                for fd in packs.values():
                    os.lseek(fd, 0, os.SEEK_SET)
                result = self.run("cat-file", "tree", oid, pass_fds=tuple(packs.values()))
                self.access.require(result.returncode == 0, "Cannot read allowed Git tree from sparse index")
                for mode, name, child in self.access.tree_entries(result.stdout, oid_length):
                    path = f"{prefix}/{name}"
                    tree = mode == b"40000"
                    if self.names.excluded(path, include_ancestors=not tree):
                        continue
                    if tree:
                        pending.append((path, child, ancestors | {oid}))
                    else:
                        paths.add(path)
        return paths

    def reftable(self, git_dir, common):
        if git_dir != common:
            self.common = self.gitdir.parent / "common"
            (self.common / "objects").mkdir(parents=True)
            (self.common / "refs").mkdir()
            (self.gitdir / "commondir").write_text("../common\n")
        for source, target in ((common, self.common), (git_dir, self.gitdir)):
            if (target / "reftable").exists():
                continue
            (target / "HEAD").write_bytes(b"ref: refs/heads/.invalid\n")
            tables = target / "reftable"
            tables.mkdir()
            listing = self.guarded_file(source / "reftable/tables.list")
            if listing is None:
                continue
            data = self.access.capture_bytes(listing)
            for line in data.splitlines():
                self.access.require(re.fullmatch(rb"[A-Za-z0-9._-]+\.ref", line), "Invalid Git reftable filename")
                name = os.fsdecode(line)
                table = self.guarded_file(source / "reftable" / name)
                self.access.require(table is not None, "Missing Git reftable")
                (tables / name).write_bytes(self.access.capture_bytes(table))
            (tables / "tables.list").write_bytes(data)

    def head(self, git_dir, common):
        path, filename = git_dir / "HEAD", "HEAD"
        seen = set()
        while True:
            self.access.require(filename not in seen and len(seen) < 10, "Invalid Git HEAD reference chain")
            seen.add(filename)
            entry = self.guarded_file(path)
            if entry is None:
                self.access.require(filename != "HEAD", "Missing Git HEAD")
                packed = self.guarded_file(common / "packed-refs")
                if packed is not None:
                    (self.gitdir / "packed-refs").write_bytes(self.access.capture_bytes(packed))
                break
            data = self.access.capture_bytes(entry)
            destination = self.gitdir / filename
            destination.parent.mkdir(parents=True, exist_ok=True)
            destination.write_bytes(data)
            if not data.startswith(b"ref:"):
                break
            filename = os.fsdecode(data[4:].strip())
            self.access.require(filename.startswith("refs/") and self.run("check-ref-format", filename).returncode == 0,
                    "Invalid Git HEAD symbolic reference")
            per_worktree = filename.startswith(("refs/bisect/", "refs/worktree/", "refs/rewritten/"))
            path = (git_dir if per_worktree else common) / filename
        result = self.run("rev-parse", "--verify", "HEAD")
        return result.stdout.decode().strip() if result.returncode == 0 else None

    def untracked(self, tracked, common, excludesfile):
        others = set()

        def walk(fd, directory, prefix=""):
            with os.scandir(fd) as entries:
                for entry in entries:
                    name = prefix + entry.name
                    if (self.access.spelling_key(entry.name) == ".git" and entry.name == self.names.entry(directory, ".git")
                            or self.names.excluded(name)):
                        continue
                    if entry.is_dir(follow_symlinks=False):
                        child = os.open(entry.name, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
                        try:
                            walk(child, directory / entry.name, name + "/")
                        finally:
                            os.close(child)
                    elif name not in tracked and not self.names.excluded(name, include_ancestors=True):
                        others.add(name)

        with self.access.open_directory(self.names.root) as fd:
            walk(fd, self.names.root)
        if not others:
            return others
        for directory in {p for name in others for p in PurePosixPath(name).parents}:
            ignore = directory / ".gitignore"
            target = self.worktree / ignore
            target.parent.mkdir(parents=True, exist_ok=True)
            # Git does not follow symlinks for in-tree ignore files.
            source = self.names.root / ignore
            self.access.require(not self.names.excluded(ignore.as_posix()), "Git ignore rules intersect read_excludes")
            try:
                info = self.access.capture_lstat(source)
            except FileNotFoundError:
                continue
            if stat.S_ISREG(info.st_mode):
                with self.access.capture_open(source, info) as handle:
                    target.write_bytes(handle.read())
        args = []
        if excludesfile is not None:
            (self.gitdir / "user-excludes").write_bytes(self.access.capture_bytes(excludesfile))
            args = ["-c", f"core.excludesFile={self.gitdir / 'user-excludes'}"]
        info = self.guarded_file(common / "info/exclude")
        if info is not None:
            (self.common / "info").mkdir(exist_ok=True)
            (self.common / "info/exclude").write_bytes(self.access.capture_bytes(info))
        result = self.run(*args, "check-ignore", "--no-index", "-z", "--stdin",
                          input=b"\0".join(map(os.fsencode, others)) + b"\0")
        self.access.require(result.returncode in (0, 1) and not result.stderr, "Cannot check isolated Git ignore rules")
        return others - self.access.nul_paths(result.stdout)
