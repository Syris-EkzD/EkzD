"""Restricted, read-only native Git evidence for committed verification.

Only the selected local repository's object database and direct local refs are read.
The first batch reader is closed before a fresh final storage observation.
"""
from __future__ import annotations

import hashlib
import os
import re
import stat
import subprocess
from pathlib import Path


class EvidenceError(RuntimeError):
    def __init__(self, code: str, message: str, status: str = "UNAVAILABLE") -> None:
        super().__init__(message)
        self.code, self.status = code, status


_INERT = {
    "core.filemode", "core.logallrefupdates", "core.ignorecase", "core.precomposeunicode",
    "core.symlinks", "core.autocrlf", "core.eol", "core.safecrlf", "core.sparsecheckout",
    "core.sparsecheckoutcone", "core.commitgraph", "core.multipackindex",
    "core.usereplacerefs", "index.sparse", "user.name", "user.email",
}
_BRANCH = {"remote", "merge", "rebase", "pushremote"}
_REMOTE = {"url", "pushurl", "fetch", "push", "tagopt"}
_OVERRIDES = ("protocol.allow=never", "core.commitGraph=false", "core.multiPackIndex=false",
              "core.useReplaceRefs=false")


def _regular(path: Path, *, directory: bool = False, optional: bool = False) -> bool:
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if optional:
            return False
        raise EvidenceError("REPOSITORY_UNSUPPORTED", "Required repository storage is missing.")
    except OSError as exc:
        raise EvidenceError("REPOSITORY_UNSUPPORTED", "Repository storage is unreadable.") from exc
    if (stat.S_ISDIR(mode) if directory else stat.S_ISREG(mode)) is False:
        raise EvidenceError("REPOSITORY_UNSUPPORTED", "Repository administration uses an unsupported file type.")
    return True


def _tree_files(root: Path) -> None:
    """Reject administration symlinks and special files before native interpretation."""
    _regular(root, directory=True)
    def failed(exc: OSError) -> None:
        raise EvidenceError("REPOSITORY_UNSUPPORTED", "Repository storage traversal failed.") from exc
    try:
        for base, dirs, files in os.walk(root, followlinks=False, onerror=failed):
            for name in dirs + files:
                path = Path(base, name)
                try:
                    mode = path.lstat().st_mode
                except OSError as exc:
                    raise EvidenceError("REPOSITORY_UNSUPPORTED", "Repository storage traversal failed.") from exc
                if not (stat.S_ISDIR(mode) or stat.S_ISREG(mode)):
                    raise EvidenceError("REPOSITORY_UNSUPPORTED", "Repository storage has a redirect or special file.")
    except OSError as exc:
        raise EvidenceError("REPOSITORY_UNSUPPORTED", "Repository storage traversal failed.") from exc


def _ancestors(path: Path) -> tuple[Path, ...]:
    """Validate each lexical component without following an administrative redirect."""
    chain = (path, *path.parents)
    for component in chain:
        _regular(component, directory=True)
    return chain


class NativeGit:
    def __init__(self, repo: Path) -> None:
        self.requested_root = repo.absolute()
        _ancestors(self.requested_root)
        try:
            self.root = repo.resolve(strict=True)
        except OSError as exc:
            raise EvidenceError("REPOSITORY_UNSUPPORTED", "Explicit repository location is unavailable.") from exc
        _ancestors(self.root)
        dotgit = self.root / ".git"
        if dotgit.exists() or dotgit.is_symlink():
            _regular(dotgit, directory=True)
            self.admin = dotgit
            self.bare = False
        else:
            self.admin = self.root
            self.bare = True
        self.objects = self.admin / "objects"
        _regular(self.admin, directory=True)
        _regular(self.objects, directory=True)
        _regular(self.admin / "refs", directory=True)
        _regular(self.admin / "config")
        self.git = Path("/usr/bin/git")
        _regular(self.git)
        self.env = {
            "PATH": "/usr/bin:/bin", "HOME": "/nonexistent", "LC_ALL": "C", "LANG": "C",
            "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_SYSTEM": "/dev/null",
            "GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_COUNT": "0",
            "GIT_NO_REPLACE_OBJECTS": "1", "GIT_NO_LAZY_FETCH": "1",
            "GIT_OPTIONAL_LOCKS": "0", "GIT_ALLOW_PROTOCOL": "",
            "GIT_PROTOCOL_FROM_USER": "0", "GIT_TERMINAL_PROMPT": "0",
            "GIT_PAGER": "cat", "GIT_ASKPASS": "/bin/false",
        }
        self.prefix = [str(self.git), "--no-pager", f"--git-dir={self.admin}"]
        for value in _OVERRIDES:
            self.prefix += ["-c", value]
        version = self._plain("--version").decode("ascii", "strict").strip()
        match = re.fullmatch(r"git version (\d+)\.(\d+)\.(\d+)(?:\.[0-9]+)?", version)
        if not match or tuple(map(int, match.groups())) < (2, 56, 1):
            raise EvidenceError("GIT_CAPABILITY_UNAVAILABLE", "Committed verification requires Git 2.56.1 or newer.")
        self.version = version.removeprefix("git version ")
        self.profile = self.preflight()
        self.initial_config = (self.admin / "config").read_bytes()

    def _plain(self, *args: str, input: bytes | None = None) -> bytes:
        result = subprocess.run([str(self.git), *args], cwd="/", env=self.env,
                                input=input, capture_output=True, check=False)
        if result.returncode:
            raise EvidenceError("GIT_CAPABILITY_UNAVAILABLE", "Required native Git operation failed.")
        return result.stdout

    def run(self, *args: str, allow: tuple[int, ...] = (0,)) -> tuple[int, bytes]:
        result = subprocess.run([*self.prefix, *args], cwd="/", env=self.env,
                                capture_output=True, check=False)
        if result.returncode not in allow:
            raise EvidenceError("REPOSITORY_UNSUPPORTED", "Native Git could not inspect repository evidence.")
        return result.returncode, result.stdout

    def preflight(self) -> tuple:
        paths = set(_ancestors(self.requested_root)) | set(_ancestors(self.root))
        for path in (self.admin, self.objects, self.admin / "refs", self.admin / "info",
                     self.objects / "info", self.objects / "pack"):
            _regular(path, directory=True)
            paths.update(_ancestors(path))
        for path in (self.admin / "HEAD", self.admin / "config", self.git):
            _regular(path)
            paths.update(_ancestors(path.parent))
        if not self.bare:
            _regular(self.root / ".git", directory=True)
        for name in ("commondir", "shallow", "objects/info/alternates", "objects/info/http-alternates",
                     "info/grafts", "config.worktree"):
            if _regular(self.admin / name, optional=True):
                raise EvidenceError("REPOSITORY_UNSUPPORTED", "Unsupported repository storage declaration.")
        _tree_files(self.objects)
        _tree_files(self.admin / "refs")
        for path in (self.objects / "pack").glob("*.promisor"):
            if path.exists() or path.is_symlink():
                raise EvidenceError("REPOSITORY_UNSUPPORTED", "Promisor pack is unsupported.")
        if any((self.admin / "refs/replace").rglob("*")):
            raise EvidenceError("REPOSITORY_UNSUPPORTED", "Replacement refs are unsupported.")
        packed = self.admin / "packed-refs"
        if _regular(packed, optional=True):
            if any(b" refs/replace/" in line for line in packed.read_bytes().splitlines()):
                raise EvidenceError("REPOSITORY_UNSUPPORTED", "Replacement refs are unsupported.")
        config = (self.admin / "config").read_bytes()
        raw = self._plain("config", "--file", str(self.admin / "config"),
                          "--no-includes", "--null", "--list")
        values: dict[str, str] = {}
        try:
            for record in raw.rstrip(b"\0").split(b"\0"):
                key, value = record.split(b"\n", 1)
                key_s, value_s = key.decode("ascii"), value.decode("utf-8")
                if key_s in values:
                    raise ValueError("duplicate")
                values[key_s] = value_s
        except (ValueError, UnicodeError) as exc:
            raise EvidenceError("REPOSITORY_CONFIG_UNSUPPORTED", "Repository configuration is malformed.") from exc
        for key in values:
            if key in _INERT or key in {"core.repositoryformatversion", "core.bare", "extensions.objectformat", "extensions.refstorage"}:
                continue
            parts = key.split(".")
            if len(parts) >= 3 and ((parts[0] == "branch" and parts[-1] in _BRANCH) or
                                    (parts[0] == "remote" and parts[-1] in _REMOTE)):
                continue
            raise EvidenceError("REPOSITORY_CONFIG_UNSUPPORTED", "Repository configuration is outside the supported profile.")
        if values.get("core.bare") != str(self.bare).lower():
            raise EvidenceError("REPOSITORY_CONFIG_UNSUPPORTED", "Repository bare setting contradicts its layout.")
        fmt = values.get("extensions.objectformat", "sha1")
        if fmt not in {"sha1", "sha256"} or values.get("extensions.refstorage", "files") != "files":
            raise EvidenceError("REPOSITORY_CONFIG_UNSUPPORTED", "Unsupported repository storage format.")
        if values.get("core.repositoryformatversion") != ("1" if fmt == "sha256" else "0"):
            raise EvidenceError("REPOSITORY_CONFIG_UNSUPPORTED", "Repository format version is inconsistent.")
        self.format = fmt
        self.oid_len = 40 if fmt == "sha1" else 64
        identity = tuple((p.lstat().st_dev, p.lstat().st_ino) for p in (self.root, self.admin, self.objects, self.git))
        ancestry_identity = tuple((str(p), p.lstat().st_dev, p.lstat().st_ino) for p in sorted(paths))
        executable_hash = hashlib.sha256(self.git.read_bytes()).digest()
        observed_version = self._plain("--version").decode("ascii", "strict").strip()
        return identity + (ancestry_identity, hashlib.sha256(config).digest(), executable_hash, fmt, observed_version)

    def exact_oid(self, oid: str) -> bool:
        return bool(re.fullmatch(r"[0-9a-f]{%d}" % self.oid_len, oid)) and set(oid) != {"0"}

    def direct_ref(self, ref: str) -> str:
        code, _ = self.run("show-ref", "--exists", ref, allow=(0, 2))
        if code == 2:
            raise EvidenceError("REF_MISSING", "Requested local ref is missing.")
        code, _ = self.run("symbolic-ref", "-q", "--no-recurse", ref, allow=(0, 1))
        if code == 0:
            raise EvidenceError("REF_UNSUPPORTED", "Requested local ref is symbolic.")
        _, out = self.run("show-ref", "--verify", "--hash", ref)
        try:
            oid = out.decode("ascii").strip()
        except UnicodeError as exc:
            raise EvidenceError("REF_LOOKUP_FAILED", "Requested ref target is malformed.") from exc
        if not self.exact_oid(oid):
            raise EvidenceError("REF_LOOKUP_FAILED", "Requested ref target is malformed.")
        return oid


class ObjectReader:
    def __init__(self, native: NativeGit) -> None:
        self.native = native
        self.proc = subprocess.Popen([*native.prefix, "cat-file", "--batch"], cwd="/", env=native.env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     bufsize=0)
        self.required: dict[str, str] = {}

    def read(self, oid: str, expected: str, *, identity: bool = False, retain: bool = True) -> bytes:
        if not self.native.exact_oid(oid):
            raise EvidenceError("INVALID_IDENTITY", "Required object identity is malformed.",
                                "FAIL" if identity else "UNAVAILABLE")
        assert self.proc.stdin and self.proc.stdout
        try:
            self.proc.stdin.write(oid.encode("ascii") + b"\n")
            header = self.proc.stdout.readline()
            if header == oid.encode("ascii") + b" missing\n":
                raise EvidenceError("OBJECT_MISSING", "Required Git object is missing.")
            match = re.fullmatch(rb"([0-9a-f]+) (commit|tree|blob|tag) ([0-9]+)\n", header)
            if not match or match.group(1).decode() != oid:
                raise EvidenceError("OBJECT_READ_INCOMPLETE", "Native object response is malformed.")
            kind = match.group(2).decode()
            if kind != expected:
                raise EvidenceError("OBJECT_TYPE_MISMATCH", "Required object has an incompatible type.",
                                    "FAIL" if identity else "UNAVAILABLE")
            size = int(match.group(3))
            digest = hashlib.new(self.native.format)
            digest.update(f"{kind} {size}\0".encode("ascii"))
            chunks = []
            remaining = size
            while remaining:
                chunk = self.proc.stdout.read(min(remaining, 1024 * 1024))
                if not chunk:
                    break
                digest.update(chunk)
                if retain:
                    chunks.append(chunk)
                remaining -= len(chunk)
            if remaining or self.proc.stdout.read(1) != b"\n":
                raise EvidenceError("OBJECT_READ_INCOMPLETE", "Native object response is truncated.")
            if digest.hexdigest() != oid:
                raise EvidenceError("OBJECT_CORRUPT", "Required Git object failed its native hash.")
            self.required[oid] = kind
            return b"".join(chunks)
        except (BrokenPipeError, OSError) as exc:
            raise EvidenceError("OBJECT_READ_INCOMPLETE", "Native object reader failed.") from exc

    def close(self) -> None:
        if self.proc.stdin and not self.proc.stdin.closed:
            self.proc.stdin.close()
        try:
            status = self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired as exc:
            self.proc.kill()
            self.proc.wait()
            raise EvidenceError("OBJECT_READ_INCOMPLETE", "Native object reader did not finish.") from exc
        if self.proc.stdout:
            self.proc.stdout.close()
        if self.proc.stderr:
            self.proc.stderr.close()
        if status:
            raise EvidenceError("OBJECT_READ_INCOMPLETE", "Native object reader reported failure.")

    def abort(self) -> None:
        if self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        for stream in (self.proc.stdin, self.proc.stdout, self.proc.stderr):
            if stream:
                stream.close()
