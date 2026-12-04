"""Capture and replay SCons' engine back-end (static library archives and links).

The engine build is three stages:

    compile ~3000 translation units -> ~70 internal static libraries -> godot*.exe

Only the compiles are in `compile_commands.json`. The archive (`lib` / `llvm-lib`) and
link (`link` / `lld-link`) commands live only in SCons' action graph. Since
`bff.engine_objects_module()` makes FBuild write every object to SCons' exact path,
those commands can be replayed verbatim once FBuild is done.

They are recovered from `scons <args> verbose=yes -n`: `-n` walks the full action graph
without running it and `verbose=yes` prints each expanded command. SCons also prints
the response-file form it would run (`tool @tmpfile`), but that file is SCons' own and
won't exist, so the expanded line is used with a response file written here instead.

The capture is a full SConstruct evaluation with dependency scanning (one to two
minutes for an editor build) whose result only changes with the configuration, so it
is cached under a fingerprint of everything that can move a library boundary or a link
flag. On replay, a command is skipped when it is unchanged and its output is newer
than all of its inputs.

Standard library only.
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
from pathlib import Path

from . import bff

# Back-end tools, classified by argv[0]'s basename (any .exe stripped). Windows has
# dedicated linker and librarian executables. POSIX links through the compiler driver,
# so a driver line only counts as a link when it has -o and no -c. Names may carry a
# cross prefix (aarch64-linux-gnu-gcc) or a version suffix (g++-13).
_LINKERS = ("lld-link", "link")
_LIBRARIANS = ("llvm-lib", "lib")
_POSIX_DRIVERS = ("cc", "c++", "gcc", "g++", "clang", "clang++")
_POSIX_LIBRARIANS = ("ar", "llvm-ar", "ranlib", "llvm-ranlib")

# Bump when the fingerprint inputs or the cache format change, so older caches miss.
_CACHE_SCHEMA = 1

# Build-shaping files: an uncommitted edit to any of these can change the back-end.
_BUILD_FILE_NAMES = frozenset({"SConstruct", "SCsub", "detect.py", "methods.py", "platform_methods.py", "config.py"})

# Object suffixes a back-end command can name as an input, and all input suffixes.
OBJECT_SUFFIXES = (".obj", ".o", ".res")
_INPUT_SUFFIXES = OBJECT_SUFFIXES + (".lib", ".a")

# A list of command lines (argv lists), and a process environment (None: inherit).
Commands = list[list[str]]
Env = dict[str, str] | None


# ---------------------------------------------------------------------------
# Fingerprint
# ---------------------------------------------------------------------------


def _hash_file(h, path: Path) -> None:
    try:
        h.update(path.read_bytes())
    except OSError:
        h.update(b"\x00<absent>\x00")


def _git_head(repo: Path) -> str:
    try:
        proc = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True, check=False)
    except OSError:
        return "<no-git>"
    return proc.stdout.strip() if proc.returncode == 0 else "<no-head>"


def _dirty_build_files_digest(repo: Path) -> str:
    """Digest of build-shaping files that are modified or untracked in `repo`.

    HEAD (fingerprinted separately) pins the committed state, so only uncommitted
    deltas matter here. The output must not be stripped: that eats the leading space of
    the first porcelain line and shifts its path by one character.
    """
    try:
        proc = subprocess.run(
            ["git", "--no-optional-locks", "status", "--porcelain", "--untracked-files=all"],
            cwd=str(repo),
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return hashlib.sha256().hexdigest()
    if proc.returncode != 0:
        return hashlib.sha256().hexdigest()
    paths: list[str] = []
    for line in proc.stdout.splitlines():
        if len(line) < 4:
            continue
        # Porcelain v1: 'XY <path>' or 'XY <old> -> <new>'.
        path = line[3:]
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        path = path.strip().strip('"')
        if os.path.basename(path) in _BUILD_FILE_NAMES:
            paths.append(path)
    h = hashlib.sha256()
    for path in sorted(set(paths)):
        h.update(path.encode("utf-8"))
        h.update(b"\x00")
        _hash_file(h, repo / path)
        h.update(b"\x00")
    return h.hexdigest()


def arg_value(scons_args: list[str], key: str) -> str | None:
    """The value of the last `key=value` in `scons_args`, as SCons would read it."""
    value = None
    for a in scons_args:
        if a.startswith(key + "="):
            value = a[len(key) + 1 :]
    return value


def backend_fingerprint(root: Path, scons_args: list[str]) -> str:
    """Conservative fingerprint of everything that can change the archive/link commands.

    A miss costs one recapture; a stale hit would replay a wrong link line, so this
    over-includes on purpose: the SCons arguments, HEAD plus uncommitted build-file
    edits (for the engine and every `custom_modules=` path), the module set,
    `custom.py`, and any `profile=` / `build_profile=` file.
    """
    root = Path(root)
    h = hashlib.sha256()
    h.update(f"schema={_CACHE_SCHEMA}\x00".encode())
    for a in scons_args:
        h.update(a.encode("utf-8"))
        h.update(b"\x00")
    repos = [root]
    for p in (arg_value(scons_args, "custom_modules") or "").split(","):
        if p:
            repos.append(Path(p) if os.path.isabs(p) else root / p)
    for repo in repos:
        h.update(str(repo).encode("utf-8"))
        h.update(b"\x00")
        if repo.is_dir():
            h.update(_git_head(repo).encode())
            h.update(b"\x00")
            h.update(_dirty_build_files_digest(repo).encode())
            h.update(b"\x00")
    _hash_file(h, root / "modules" / "modules_enabled.gen.h")
    h.update(b"\x00")
    _hash_file(h, root / "custom.py")
    h.update(b"\x00")
    for key in ("profile", "build_profile"):
        val = arg_value(scons_args, key)
        if not val:
            continue
        for cand in (root / val, root / (val + ".py"), Path(val)):
            if cand.is_file():
                _hash_file(h, cand)
                h.update(b"\x00")
                break
    return h.hexdigest()


def load_backend_cache(cache_file: Path, fingerprint: str) -> tuple[Commands, Commands] | None:
    """Cached `(archives, links)`, or None when absent, corrupt or stale."""
    try:
        data = json.loads(Path(cache_file).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("schema") != _CACHE_SCHEMA:
        return None
    if data.get("fingerprint") != fingerprint:
        return None
    archives, links = data.get("archives"), data.get("links")
    if not isinstance(archives, list) or not isinstance(links, list) or not links:
        return None
    return archives, links


def store_backend_cache(cache_file: Path, fingerprint: str, archives: Commands, links: Commands) -> None:
    """Write atomically so an interrupted write can't leave a half-written cache."""
    cache_file = Path(cache_file)
    cache_file.parent.mkdir(parents=True, exist_ok=True)
    payload = {"schema": _CACHE_SCHEMA, "fingerprint": fingerprint, "archives": archives, "links": links}
    tmp = cache_file.with_name(cache_file.name + ".tmp")
    tmp.write_text(json.dumps(payload), encoding="utf-8", newline="\n")
    tmp.replace(cache_file)


def invalidate_backend_cache(cache_file: Path) -> None:
    try:
        Path(cache_file).unlink()
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Capture
# ---------------------------------------------------------------------------


def _tool_matches(base: str, names: tuple[str, ...]) -> bool:
    head, sep, tail = base.rpartition("-")
    if sep and tail.isdigit():
        base = head
    return any(base == n or base.endswith("-" + n) for n in names)


def tool_kind(argv: list[str]) -> str | None:
    """'link', 'lib' or None for a command line, from its executable's basename."""
    if not argv:
        return None
    base = os.path.basename(argv[0]).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if _tool_matches(base, _LINKERS):
        return "link"
    if _tool_matches(base, _LIBRARIANS) or _tool_matches(base, _POSIX_LIBRARIANS):
        return "lib"
    if _tool_matches(base, _POSIX_DRIVERS) and "-c" not in argv and "-o" in argv:
        return "link"
    return None


def parse_backend(output: str) -> tuple[Commands, Commands]:
    """Split a `verbose=yes -n` transcript into `(archives, links)` argv lists.

    Order is preserved (archives come before the links that consume them). The
    response-file forms (`tool @tmpfile`) are skipped in favor of the expanded lines.
    """
    archives: Commands = []
    links: Commands = []
    for line in output.splitlines():
        s = line.strip()
        if not s:
            continue
        try:
            argv = bff.tokenize(s)
        except ValueError:
            continue  # Unbalanced quotes: not a command line.
        kind = tool_kind(argv)
        if kind is None or any(a.startswith("@") for a in argv[1:]):
            continue
        (links if kind == "link" else archives).append(argv)
    return archives, links


def _tail(*chunks: str, lines: int = 40) -> str:
    out: list[str] = []
    for c in chunks:
        if c:
            out.extend(ln for ln in c.splitlines() if ln.strip())
    return "\n".join(out[-lines:])


def capture_backend(root: Path, scons_cmd: list[str], env: Env) -> tuple[Commands | None, Commands | None, str]:
    """Return `(archives, links, message)` from a SCons verbose dry run.

    `(None, None, message)` on failure. Empty `links` with an "up to date" message
    means SCons itself considers every binary current, so there is nothing to replay.
    """
    cmd = list(scons_cmd) + ["verbose=yes", "-n"]
    print("Capturing the SCons archive and link commands (dry run, no output until done)...", flush=True)
    try:
        proc = subprocess.run(
            cmd, cwd=str(root), env=env, capture_output=True, text=True, errors="replace", check=False
        )
    except OSError as err:
        return None, None, f"could not run SCons: {err}"
    if proc.returncode != 0:
        return None, None, f"SCons dry run failed (exit code {proc.returncode}):\n{_tail(proc.stdout, proc.stderr)}"
    archives, links = parse_backend(proc.stdout)
    if not links:
        # An engine build always links something, so no link line is a parse failure,
        # unless SCons reports everything up to date.
        if "is up to date" in proc.stdout:
            return archives, links, "SCons reports the engine binaries are up to date"
        return None, None, "no link command found in the SCons dry run (unrecognized linker?)"
    return archives, links, ""


def _norm_token(tok: str) -> str:
    return os.path.normpath(tok).replace("\\", "/").lower()


# Leading characters of tokens that are flags or response files, never object inputs.
# MSVC-style flags start with '/', which is also how POSIX absolute paths start.
_NOT_INPUT = "-/@" if os.name == "nt" else "-@"


def _object_tokens(argv: list[str]) -> list[str]:
    return [t for t in argv[1:] if t and t[0] not in _NOT_INPUT and t.lower().endswith(OBJECT_SUFFIXES)]


def check_objects(archives: Commands, links: Commands, objects: list[str]) -> str:
    """Empty when the back-end consumes exactly the compiled objects, else a reason.

    Catches a capture that is partial (SCons considered some libraries up to date and
    omitted them) and a cached capture that no longer matches the compile database
    (a source file was added or removed since).
    """
    want = {_norm_token(o) for o in objects}
    archived = {_norm_token(t) for argv in archives for t in _object_tokens(argv)}
    named = archived | {_norm_token(t) for argv in links for t in _object_tokens(argv)}
    missing = sorted(want - named)
    if missing:
        return f"{len(missing)} compiled object(s) are not archived or linked (e.g. {missing[0]})"
    extra = sorted(archived - want)
    if extra:
        return f"{len(extra)} archived object(s) are no longer compiled (e.g. {extra[0]})"
    return ""


def missing_inputs(root: Path, archives: Commands, links: Commands) -> list[str]:
    """Object inputs the back-end names that don't exist on disk.

    Called after the FBuild compile, so these are objects SCons builds outside the
    compile database (Windows resource objects).
    """
    cand = {t.replace("\\", "/") for argv in list(archives) + list(links) for t in _object_tokens(argv)}
    return sorted(p for p in cand if not (Path(root) / p).exists())


def command_output(argv: list[str]) -> str | None:
    """The output of an archive or link command (`/OUT:` or `-o`), if recognizable."""
    for i, tok in enumerate(argv[1:], start=1):
        if tok.upper().startswith(("/OUT:", "-OUT:")):
            return tok[5:]
        if tok == "-o" and i + 1 < len(argv):
            return argv[i + 1]
    return None


def link_outputs(links: Commands) -> list[str]:
    return [out for argv in links if (out := command_output(argv))]


# ---------------------------------------------------------------------------
# Replay
# ---------------------------------------------------------------------------


def _rsp_quote(args: list[str]) -> str:
    """Render arguments as a response file: one per line, quoted when they contain spaces.

    Backslashes are literal in MSVC-style response files, so Windows paths pass through.
    """
    return "\n".join(f'"{a}"' if (" " in a or "\t" in a) else a for a in args) + "\n"


def _rsp_exempt(tool: str) -> bool:
    # ranlib reads '@file' as an archive name instead of expanding it.
    base = os.path.basename(tool).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    return "ranlib" in base


def _up_to_date(argv: list[str], cwd: Path, rsp: Path, rsp_text: str) -> bool:
    """True when the command is unchanged since its last run and its output is newer
    than every object and library it names that exists in the tree.

    Inputs SCons resolves through a search path (system libraries) aren't checked.
    """
    out = command_output(argv)
    if out is None or not (cwd / out).exists():
        return False
    if not rsp.exists() or rsp.read_text(encoding="utf-8") != rsp_text:
        return False
    inputs = [cwd / t for t in argv[1:] if t and t[0] not in _NOT_INPUT and t.lower().endswith(_INPUT_SUFFIXES)]
    stamps = [p.stat().st_mtime for p in inputs if p.exists()]
    return bool(stamps) and max(stamps) <= (cwd / out).stat().st_mtime


def replay(
    commands: Commands,
    cwd: Path,
    env: Env,
    rsp_dir: Path,
    label: str,
    search_path: str | None = None,
) -> tuple[int, list[str] | None, int]:
    """Run each command through its own response file (`tool @rsp`).

    The final engine link names thousands of objects, far past the command line length
    limit. Commands whose output is already up to date are skipped. Returns
    `(0, None, skipped)` on success, else the first failing exit code and command.
    """
    cwd = Path(cwd)
    rsp_dir = Path(rsp_dir)
    rsp_dir.mkdir(parents=True, exist_ok=True)
    skipped = 0
    for i, argv in enumerate(commands):
        tool = bff.resolve_compiler_path(argv[0], search_path)
        if _rsp_exempt(argv[0]):
            cmd = [tool, *argv[1:]]
        else:
            rsp = rsp_dir / f"{label}-{i}.rsp"
            rsp_text = _rsp_quote(argv[1:])
            if _up_to_date(argv, cwd, rsp, rsp_text):
                skipped += 1
                continue
            rsp.write_text(rsp_text, encoding="utf-8")
            cmd = [tool, f"@{rsp}"]
        try:
            rc = subprocess.run(cmd, cwd=str(cwd), env=env, check=False).returncode
        except OSError as err:
            return 1, [str(err), *argv], skipped
        if rc != 0:
            return rc, argv, skipped
    return 0, None, skipped


def replay_backend(
    archives: Commands,
    links: Commands,
    cwd: Path,
    env: Env,
    rsp_dir: Path,
    search_path: str | None = None,
) -> tuple[int, list[str] | None, int]:
    """Archive the internal static libraries, then link the binaries that consume them."""
    rc, failed, skipped = replay(archives, cwd, env, rsp_dir, "archive", search_path)
    if rc != 0:
        return rc, failed, skipped
    rc, failed, skipped_links = replay(links, cwd, env, rsp_dir, "link", search_path)
    return rc, failed, skipped + skipped_links
