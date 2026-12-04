"""FASTBuild `.bff` generation from a SCons compilation database.

Two layers:

1. A small object model for the subset of the FASTBuild language this needs
   (`Compiler`, `ObjectList`, `Alias`) plus `BffModule`, which renders one `.bff`.
2. `engine_objects_module()`, which turns `compile_commands.json` into one
   `ObjectList` per translation unit, each writing its object to the exact path
   SCons would have used. That is what lets SCons' archive and link commands be
   replayed verbatim afterwards (see `backend.py`).

Every compile flag comes from SCons unchanged, except:

* the compiler token and the input/output arguments are replaced by FASTBuild's
  `%1` (input) and `%2` (output) placeholders;
* MSVC-style `/Zi` becomes `/Z7` (and `/FS` is dropped), because FASTBuild can only
  cache and distribute objects that embed their debug info.

Standard library only.
"""

from __future__ import annotations

import glob
import json
import os
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path

# ---------------------------------------------------------------------------
# .bff string / value formatting
# ---------------------------------------------------------------------------

# Inside a quoted .bff string '^' escapes, '$name$' substitutes a variable and the
# single quote ends the string, so all three must be escaped when literal.
_BFF_ESCAPES = (
    ("^", "^^"),
    ("'", "^'"),
    ("$", "^$"),
)


def bff_str(value) -> str:
    """Quote and escape a Python value as a FASTBuild single-quoted string."""
    s = str(value)
    for raw, esc in _BFF_ESCAPES:
        s = s.replace(raw, esc)
    return f"'{s}'"


def _fwd(path) -> str:
    """Normalize a path to forward slashes, which FASTBuild accepts on every OS."""
    return os.path.normpath(str(path)).replace("\\", "/")


def bff_path(path) -> str:
    """Quote a filesystem path for a .bff, using forward slashes."""
    return bff_str(_fwd(path))


def _bff_array(values, indent: str, *, path: bool = False) -> str:
    values = list(values)
    if not values:
        return "{}"
    inner = indent + "    "
    fmt = bff_path if path else bff_str
    lines = [inner + fmt(v) + "," for v in values]
    return "{\n" + "\n".join(lines) + "\n" + indent + "}"


# ---------------------------------------------------------------------------
# Node model
# ---------------------------------------------------------------------------


@dataclass
class Compiler:
    """A `Compiler()` definition (cl.exe, clang-cl, ...)."""

    name: str
    executable: str
    family: str | None = None  # 'msvc' | 'clang-cl' | 'clang' | 'gcc'
    extra_files: list[str] = field(default_factory=list)

    def render(self) -> str:
        lines = [f"Compiler( {bff_str(self.name)} )", "{"]
        lines.append(f"    .Executable = {bff_path(self.executable)}")
        if self.family:
            lines.append(f"    .CompilerFamily = {bff_str(self.family)}")
        if self.extra_files:
            lines.append("    .ExtraFiles = " + _bff_array(self.extra_files, "    ", path=True))
        lines.append("}")
        return "\n".join(lines)


@dataclass
class ObjectList:
    """An `ObjectList()`: compile files sharing one option string."""

    name: str
    compiler: str
    compiler_options: str
    input_files: list[str] = field(default_factory=list)
    output_path: str = ""
    output_extension: str | None = None

    def render(self) -> str:
        lines = [f"ObjectList( {bff_str(self.name)} )", "{"]
        lines.append(f"    .Compiler = {bff_str(self.compiler)}")
        lines.append(f"    .CompilerOptions = {bff_str(self.compiler_options)}")
        if self.input_files:
            lines.append("    .CompilerInputFiles = " + _bff_array(self.input_files, "    ", path=True))
        lines.append(f"    .CompilerOutputPath = {bff_path(self.output_path)}")
        if self.output_extension:
            lines.append(f"    .CompilerOutputExtension = {bff_str(self.output_extension)}")
        lines.append("}")
        return "\n".join(lines)


@dataclass
class Alias:
    """An `Alias()`: a named handle for other targets."""

    name: str
    targets: list[str] = field(default_factory=list)

    def render(self) -> str:
        lines = [f"Alias( {bff_str(self.name)} )", "{"]
        lines.append("    .Targets = " + _bff_array(self.targets, "    "))
        lines.append("}")
        return "\n".join(lines)


class BffModule:
    """An ordered collection of nodes rendered as one `.bff` file.

    `base_dir` is the directory the compile commands were relative to; FBuild must be
    launched from there so relative include paths and inputs resolve as under SCons.
    """

    def __init__(self, base_dir: str | Path | None = None) -> None:
        self.base_dir: Path | None = Path(base_dir) if base_dir else None
        self._compilers: dict[str, Compiler] = {}
        self._nodes: list[ObjectList | Alias] = []

    def add_compiler(self, compiler: Compiler) -> str:
        self._compilers.setdefault(compiler.name, compiler)
        return compiler.name

    def add(self, node: ObjectList | Alias) -> None:
        self._nodes.append(node)

    def render(self) -> str:
        blocks = ["// Generated by misc/fastbuild/build.py from compile_commands.json. Do not edit."]
        if self.base_dir:
            blocks.append(f"// Run FBuild from: {_fwd(self.base_dir)}")
        blocks.append("")
        for comp in self._compilers.values():
            blocks.append(comp.render())
            blocks.append("")
        for node in self._nodes:
            blocks.append(node.render())
            blocks.append("")
        return "\n".join(blocks).rstrip() + "\n"

    def write(self, path: str | Path) -> Path:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(self.render(), encoding="utf-8", newline="\n")
        return out


# ---------------------------------------------------------------------------
# compile_commands.json parsing
# ---------------------------------------------------------------------------


@dataclass
class CompileEntry:
    """One normalized entry from a compilation database."""

    directory: str
    file: str
    output: str
    argv: list[str]

    @property
    def compiler(self) -> str:
        return self.argv[0] if self.argv else ""


def tokenize(command: str) -> list[str]:
    """Split a command line into argv.

    On Windows backslashes are path separators, not escapes, so split in non-POSIX
    mode and strip the surrounding quotes that survive.
    """
    if os.name == "nt":
        tokens = shlex.split(command, posix=False)
        return [t[1:-1] if len(t) >= 2 and t[0] == '"' and t[-1] == '"' else t for t in tokens]
    return shlex.split(command, posix=True)


# cl.exe's object output flag, in both spellings it accepts.
_MSVC_OBJ_FLAGS = ("/Fo", "-Fo")  # codespell:ignore fo


def _find_output(argv: list[str]) -> str:
    for i, tok in enumerate(argv):
        if tok in ("-o", *_MSVC_OBJ_FLAGS) and i + 1 < len(argv):
            return argv[i + 1]
        if tok.startswith(_MSVC_OBJ_FLAGS):
            return tok[3:]
        if tok.startswith("-o") and len(tok) > 2:
            return tok[2:]
    return ""


def load_compile_db(path) -> list[CompileEntry]:
    """Load compile_commands.json (both the `command` and `arguments` forms)."""
    data = json.loads(Path(path).read_text(encoding="utf-8"))
    entries: list[CompileEntry] = []
    for item in data:
        if item.get("arguments"):
            argv = list(item["arguments"])
        else:
            argv = tokenize(item.get("command", ""))
        output = item.get("output", "") or _find_output(argv)
        entries.append(CompileEntry(item.get("directory", ""), item.get("file", ""), output, argv))
    return entries


def resolve_compiler_path(token: str, search_path: str | None = None) -> str:
    """Resolve a bare compiler token (`cl`, `clang-cl`) to an absolute path.

    FASTBuild's `.Executable` is a path, not a PATH-searched command, so the bare names
    SCons writes into its compile database must be resolved first. Returns the token
    unchanged when it can't be found, so the caller can report a clear error.
    """
    tok = token.strip().strip('"')
    if os.path.isabs(tok) and os.path.isfile(tok):
        return tok
    found = shutil.which(tok, path=search_path)
    if not found and search_path:
        found = shutil.which(tok)
    return found or tok


def detect_family(executable: str) -> str:
    """Map a compiler executable to a FASTBuild `.CompilerFamily` ('' = auto-detect)."""
    base = os.path.basename(executable).lower()
    if base.endswith(".exe"):
        base = base[:-4]
    if "clang-cl" in base:
        return "clang-cl"
    if "clang" in base:
        return "clang"
    if base == "cl" or base.endswith("-cl"):
        return "msvc"
    if "g++" in base or "gcc" in base or base.endswith("-c++") or base in ("c++", "cc"):
        return "gcc"
    return ""


def _is_msvc_like(family: str) -> bool:
    return family in ("msvc", "clang-cl")


def _norm(path: str) -> str:
    return os.path.normpath(path).replace("\\", "/").lower()


_SRC_EXTS = (".cpp", ".cc", ".cxx", ".c", ".c++", ".m", ".mm", ".s", ".asm")

# SCons escapes a define's embedded quotes as \" (e.g. -DCONFIG_FILE=\"path\"). POSIX
# shlex unescapes them to a bare quote, which FASTBuild would then treat as argument
# grouping, so re-escape bare quotes. The lookbehind leaves the \" that the non-POSIX
# Windows tokenizer keeps untouched.
_ESC_BARE_QUOTE = re.compile(r'(?<!\\)"')


def derive_compiler_args(entry: CompileEntry) -> list[str]:
    """The entry's argv minus the compiler, the object output flag and the input file."""
    argv = entry.argv
    input_norm = _norm(entry.file)
    output_norm = _norm(entry.output) if entry.output else None

    args: list[str] = []
    i = 1  # argv[0] is the compiler.
    while i < len(argv):
        tok = argv[i]
        if tok in ("-o", *_MSVC_OBJ_FLAGS):
            i += 2
            continue
        if tok.startswith(_MSVC_OBJ_FLAGS) or (tok.startswith("-o") and len(tok) > 2):
            i += 1
            continue
        tn = _norm(tok)
        if tn == input_norm or (output_norm and tn == output_norm):
            i += 1
            continue
        if os.path.basename(tn) == os.path.basename(input_norm) and tok.lower().endswith(_SRC_EXTS):
            i += 1
            continue
        args.append(tok)
        i += 1
    return args


def embed_debug_info(args: list[str], family: str) -> list[str]:
    """Replace MSVC `/Zi` with `/Z7` and drop `/FS` so FASTBuild can cache the object.

    `/Zi` writes a shared compile-time PDB, which FASTBuild can neither cache nor
    distribute. The linker still produces the final PDB from `/Z7` objects. GCC/Clang
    `-g` already embeds debug info, so other families are returned unchanged.
    """
    if not _is_msvc_like(family):
        return args
    out: list[str] = []
    for tok in args:
        if tok in ("/Zi", "/ZI", "-Zi", "-ZI"):
            out.append("/Z7")
        elif tok in ("/FS", "-FS"):
            continue
        else:
            out.append(tok)
    return out


def _quote_arg(tok: str) -> str:
    tok = _ESC_BARE_QUOTE.sub(r'\\"', tok)
    if any(c.isspace() for c in tok):
        return f'"{tok}"'
    return tok


def compiler_options(args: list[str], family: str) -> str:
    """Join `args` into `.CompilerOptions` with the `%1`/`%2` placeholders appended."""
    args = list(args)
    if _is_msvc_like(family):
        if "/c" not in args and "-c" not in args:
            args.append("/c")
        tail = _MSVC_OBJ_FLAGS[0] + '"%2" "%1"'
    else:
        if "-c" not in args:
            args.append("-c")
        tail = '-o "%2" "%1"'
    return " ".join([_quote_arg(a) for a in args] + [tail])


def msvc_extra_files(cl_path: str) -> list[str]:
    """Files cl.exe needs on a remote worker: the DLLs next to it and its UI resources."""
    d = os.path.dirname(cl_path)
    if not d:
        return []
    files = glob.glob(os.path.join(d, "*.dll")) + glob.glob(os.path.join(d, "1033", "*.dll"))
    return sorted(files)


# ---------------------------------------------------------------------------
# compile_commands.json -> .bff
# ---------------------------------------------------------------------------


def object_extension(entry: CompileEntry) -> str:
    """The part of the SCons object name after the source stem.

    For `core/os/os.cpp` -> `bin/obj/core/os/os.windows.editor.x86_64.obj` this is
    `.windows.editor.x86_64.obj`. Raises ValueError when the object is not named
    `<stem><extension>` (e.g. with `object_prefix=`), since FBuild could not place it.
    """
    stem = os.path.splitext(os.path.basename(entry.file))[0]
    out_base = os.path.basename(entry.output)
    if not out_base.startswith(stem):
        raise ValueError(f"{entry.file} -> {entry.output}: object name is not <{stem}><extension>")
    return out_base[len(stem) :]


def engine_objects_module(
    db_path,
    *,
    compiler_search_path: str | None = None,
    embed_debug: bool = True,
    distributable: bool = False,
) -> BffModule:
    """Compile-only module reproducing SCons' exact object layout.

    Emits one `ObjectList` per translation unit whose `.CompilerOutputPath` is the
    directory of that TU's SCons object and whose `.CompilerOutputExtension` is the
    object's trailing `.<platform>.<target>.<arch>.obj`. A single-input ObjectList names
    its object `<OutputPath>/<stem><Extension>`, so this also works for out-of-tree
    sources (custom modules).

    With every object at its SCons path, SCons' archive and link commands can be
    replayed without rewriting a single path.
    """
    entries = load_compile_db(db_path)
    if not entries:
        raise ValueError(f"compile database is empty: {db_path}")

    base_dir = entries[0].directory or str(Path(db_path).resolve().parent)
    mod = BffModule(base_dir=base_dir)

    # One Compiler node per distinct executable; POSIX C and C++ drivers stay separate.
    families: dict[str, str] = {}
    for e in entries:
        if e.argv:
            families.setdefault(e.compiler, detect_family(e.compiler))
    exe_names: dict[str, str] = {}
    for idx, exe in enumerate(families):
        fam = families[exe] or "cc"
        exe_names[exe] = f"compiler-{fam}" if len(families) == 1 else f"compiler-{fam}-{idx}"
        resolved = resolve_compiler_path(exe, compiler_search_path)
        extra = msvc_extra_files(resolved) if distributable and families[exe] == "msvc" else []
        mod.add_compiler(Compiler(exe_names[exe], resolved, families[exe] or None, extra))

    names: list[str] = []
    errors: list[str] = []
    for idx, e in enumerate(entries):
        if not e.argv:
            continue
        if not e.output:
            errors.append(f"{e.file}: no object output in the compile database")
            continue
        try:
            ext = object_extension(e)
        except ValueError as err:
            errors.append(str(err))
            continue
        fam = families[e.compiler]
        args = derive_compiler_args(e)
        if embed_debug:
            args = embed_debug_info(args, fam)
        name = f"obj-{idx}"
        mod.add(
            ObjectList(
                name=name,
                compiler=exe_names[e.compiler],
                compiler_options=compiler_options(args, fam),
                input_files=[e.file],
                output_path=(_fwd(os.path.dirname(e.output)) or ".") + "/",
                output_extension=ext,
            )
        )
        names.append(name)

    if errors:
        raise ValueError(
            f"{len(errors)} translation unit(s) can't be mapped to their SCons object path "
            f"(first: {errors[0]}); the archive/link replay would reference objects FBuild didn't build"
        )

    mod.add(Alias(name="engine-objects", targets=names))
    mod.add(Alias(name="all", targets=["engine-objects"]))
    return mod
