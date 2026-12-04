#!/usr/bin/env python
"""Build the Godot engine through FASTBuild (Windows, MSVC or clang-cl).

Usage:

    scons platform=windows target=editor fastbuild=yes [SCons options]
    python misc/fastbuild/build.py [--target editor] [--llvm] [SCons options as key=value]

Flow:

1. One SCons pass writes `compile_commands.json` and refreshes the generated sources
   and headers, compiling nothing.
2. Generated files the first pass couldn't name are regenerated if missing.
3. The compile database becomes a `.bff` placing every object at its SCons path.
4. FBuild compiles every translation unit (with its cache and workers if enabled).
5. SCons' archive and link commands, captured from a verbose dry run and cached, are
   replayed.

See misc/fastbuild/README.md.
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import os
import platform
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

GODOT_ROOT = Path(__file__).resolve().parents[2]
if str(GODOT_ROOT) not in sys.path:
    sys.path.insert(0, str(GODOT_ROOT))

from misc.fastbuild import backend, bff, msvc_env  # noqa: E402
from misc.fastbuild.backend import Commands, Env  # noqa: E402
from misc.utility.color import print_error, print_info, print_warning  # noqa: E402

OUT_DIR = GODOT_ROOT / "bin" / "obj" / "fastbuild"
DB_FILE = GODOT_ROOT / "compile_commands.json"

_TARGETS = ("editor", "template_debug", "template_release")
_SUPPORTED_ARCHES = ("x86_64", "arm64")
_ARCH_ALIASES = {"x64": "x86_64", "amd64": "x86_64", "x86-64": "x86_64", "aarch64": "arm64", "armv8": "arm64"}
_SCONS_TRUE = {"y", "yes", "t", "true", "1", "on", "all"}
_SCONS_FALSE = {"n", "no", "f", "false", "0", "off", "none", ""}

# Arguments this script sets itself.
_MANAGED_ARGS = {"p", "platform", "target", "arch", "use_llvm", "fastbuild"}
# Arguments that don't change any command line, kept out of the variant key so that
# e.g. `verbose=yes` doesn't start from an empty FBuild database.
_OUTPUT_ONLY_ARGS = {"verbose", "progress", "num_jobs", "silence_msvc", "cache_path", "cache_limit"}
_UNSUPPORTED_ARGS = {
    "c_compiler_launcher": "compiler launchers can't be combined with FASTBuild",
    "cpp_compiler_launcher": "compiler launchers can't be combined with FASTBuild",
    "ninja": "the Ninja backend can't be combined with FASTBuild",
}

# Object-free shader directories. Naming a directory as a SCons target regenerates
# every out-of-date `*.glsl.gen.h` under it without compiling anything, and is a no-op
# when the renderer is disabled. Individual headers can't be named safely: include
# fragments and unwired shaders have no builder, and an unknown target aborts SCons.
_SHADER_DIRS = (
    "drivers/gles3/shaders",
    "servers/rendering/renderer_rd/shaders",
)

# Generated files declared in every configuration, as (target, declaring SCsub). They
# are named in the compile database pass so SCons refreshes any that are out of date;
# the compile database never lists headers, and its generated sources only exist once
# their builder has run. An entry whose SCsub no longer mentions it is skipped rather
# than aborting SCons on an unknown target.
_ALWAYS_GENERATED = (
    ("core/authors.gen.h", "core/SCsub"),
    ("core/disabled_classes.gen.h", "core/SCsub"),
    ("core/donors.gen.h", "core/SCsub"),
    ("core/license.gen.h", "core/SCsub"),
    ("core/script_encryption_key.gen.cpp", "core/SCsub"),
    ("core/version_generated.gen.h", "core/SCsub"),
    ("core/version_hash.gen.cpp", "core/SCsub"),
    ("core/io/certs_compressed.gen.h", "core/SCsub"),
    ("core/extension/ext_wrappers.gen.h", "core/extension/SCsub"),
    ("core/extension/gdextension_interface.gen.h", "core/extension/SCsub"),
    ("core/extension/gdextension_interface_dump.gen.h", "core/extension/SCsub"),
    ("core/input/default_controller_mappings.gen.cpp", "core/input/SCsub"),
    ("core/object/gdvirtual.gen.h", "core/object/SCsub"),
    # Depends on the `profiler` option, so it goes stale when that changes.
    ("core/profiling/profiling.gen.h", "core/profiling/SCsub"),
    ("main/app_icon.gen.h", "main/SCsub"),
    ("main/splash.gen.h", "main/SCsub"),
    # Re-derives the module set; a stale one silently drops modules from registration.
    ("modules/register_module_types.gen.cpp", "modules/SCsub"),
    ("platform/register_platform_apis.gen.cpp", "platform/SCsub"),
    ("scene/theme/default_font.gen.h", "scene/theme/SCsub"),
    ("scene/theme/default_theme_icons.gen.h", "scene/theme/icons/SCsub"),
    ("servers/rendering/storage/ltc_lut.gen.h", "servers/rendering/storage/SCsub"),
)

# Generated files declared in every editor build (`target=editor`).
_EDITOR_GENERATED = (
    ("editor/doc/doc_data_class_path.gen.h", "editor/SCsub"),
    ("editor/doc/doc_data_compressed.gen.h", "editor/SCsub"),
    ("editor/export/register_exporters.gen.cpp", "editor/SCsub"),
    ("editor/translations/doc_translations.gen.cpp", "editor/SCsub"),
    ("editor/translations/editor_translations.gen.cpp", "editor/SCsub"),
    ("editor/translations/extractable_translations.gen.cpp", "editor/SCsub"),
    ("editor/translations/property_translations.gen.cpp", "editor/SCsub"),
    ("editor/themes/builtin_fonts.gen.h", "editor/themes/SCsub"),
    ("editor/themes/editor_icons.gen.h", "editor/icons/SCsub"),
)


class UsageError(Exception):
    pass


@dataclass
class Options:
    target: str
    arch: str
    llvm: bool
    scons_args: list[str]
    cache: bool
    dist: bool
    jobs: int | None
    backend_cache: bool
    gen_only: bool
    dry_run: bool


def _rel(path: Path) -> str:
    try:
        return Path(path).relative_to(GODOT_ROOT).as_posix()
    except ValueError:
        return str(path)


def _run(cmd: list[str], *, env: Env = None, dry_run: bool = False) -> int:
    print("> " + subprocess.list2cmdline(cmd), flush=True)
    if dry_run:
        return 0
    try:
        return subprocess.call(cmd, cwd=str(GODOT_ROOT), env=env)
    except OSError as err:
        print_error(f"Could not run {cmd[0]}: {err}")
        return 1


# ---------------------------------------------------------------------------
# Tools and environment
# ---------------------------------------------------------------------------


def find_fbuild() -> Path | None:
    """FBuild.exe from the FBUILD environment variable, else from PATH."""
    configured = os.environ.get("FBUILD")
    if configured:
        return Path(configured) if Path(configured).is_file() else None
    found = shutil.which("FBuild") or shutil.which("fbuild")
    return Path(found) if found else None


def scons_command() -> list[str] | None:
    """How to run SCons: `python -m SCons` with this interpreter when possible.

    The SConstruct hook puts the running SCons on PYTHONPATH, so this re-runs the exact
    SCons that delegated here.
    """
    try:
        if importlib.util.find_spec("SCons.__main__") is not None:
            return [sys.executable, "-m", "SCons"]
    except ImportError:
        pass
    found = shutil.which("scons")
    return [found] if found else None


def compiler_env(arch: str, llvm: bool) -> tuple[Env, str | None]:
    """`(env, search_path)` for SCons, FBuild and the replayed tools.

    `env` is the captured `vcvarsall.bat` environment, or None when the current one
    already works (developer prompt, or delegated from SCons). `search_path` resolves
    the bare tool names SCons uses (`cl`, `link`). With `llvm`, the clang-cl directory
    goes first on both, since a plain LLVM install leaves it off PATH.
    """
    env = msvc_env.compiler_environment(arch)
    search_path = msvc_env.path_of(env) if env else os.environ.get("PATH")
    if llvm:
        llvm_bin = msvc_env.llvm_bin_dir()
        if llvm_bin:
            env = msvc_env.prepend_path(env if env is not None else dict(os.environ), llvm_bin)
            search_path = llvm_bin + os.pathsep + (search_path or "")
    return env, search_path


def _host_arch() -> str:
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"


def shaping_args(opts: Options) -> list[str]:
    """The SCons arguments that can change a command line."""
    return [a for a in opts.scons_args if a.split("=", 1)[0] not in _OUTPUT_ONLY_ARGS]


def variant_dir(opts: Options) -> Path:
    """Per-configuration directory for the .bff, FBuild database and back-end cache.

    Keyed by the SCons arguments, so switching between configurations keeps each one's
    FBuild database (and so its incremental state).
    """
    key = hashlib.sha256("\x00".join(shaping_args(opts)).encode("utf-8")).hexdigest()[:10]
    name = f"windows.{opts.target}.{opts.arch}" + (".llvm" if opts.llvm else "")
    return OUT_DIR / f"{name}-{key}"


# ---------------------------------------------------------------------------
# Generated sources
# ---------------------------------------------------------------------------

_scsub_text: dict[str, str] = {}


def _declares(scsub: str, target: str) -> bool:
    if scsub not in _scsub_text:
        try:
            _scsub_text[scsub] = (GODOT_ROOT / scsub).read_text(encoding="utf-8")
        except OSError:
            _scsub_text[scsub] = ""
    return os.path.basename(target) in _scsub_text[scsub]


def codegen_targets(editor_build: bool) -> list[str]:
    """SCons arguments for the pass that writes the compile database and generated files.

    SCons' compilation_db tool records an entry per translation unit while the SCsub
    files are evaluated, so building only these targets still writes the complete
    database. `compiledb_gen_only=yes` can't be used: it exits before any builder runs,
    so generated sources would never be refreshed.
    """
    targets = ["compiledb=yes", "compile_commands.json"]
    targets += [d for d in _SHADER_DIRS if (GODOT_ROOT / d).is_dir()]
    for target, scsub in _ALWAYS_GENERATED + (_EDITOR_GENERATED if editor_build else ()):
        if _declares(scsub, target):
            targets.append(target)
        else:
            print_warning(f"{scsub} no longer declares {target}; not refreshing it.")
    return targets


def _enabled_modules() -> set[str] | None:
    """Uppercase names of the modules the current configuration enables."""
    gen_h = GODOT_ROOT / "modules" / "modules_enabled.gen.h"
    if not gen_h.exists():
        return None
    return set(re.findall(r"MODULE_([A-Z0-9_]+)_ENABLED", gen_h.read_text(encoding="utf-8", errors="ignore")))


def module_drift(entries: list[bff.CompileEntry]) -> list[str]:
    """Modules the database compiles but `modules_enabled.gen.h` doesn't enable.

    Compiled-but-unregistered modules silently lose their classes, so this is a safety
    net for a stale module header. Enabled-but-not-compiled is normal (header-only).
    """
    enabled = _enabled_modules()
    if enabled is None:
        return []
    compiled: set[str] = set()
    for e in entries:
        m = re.search(r"(?:^|/)modules/([A-Za-z0-9_]+)/", e.file.replace("\\", "/"))
        if m:
            compiled.add(m.group(1).upper())
    return sorted(m.lower() for m in compiled - enabled)


def _stale_module_shader_headers() -> list[str]:
    """Module `*.glsl.gen.h` that are missing or older than their module's shaders.

    Module shaders (betsy, lightmapper_rd) share their directory with `.cpp` files, so
    the directory can't be named without compiling; each header is named instead. Only
    enabled modules declare a builder, and include fragments never have one.
    """
    enabled = _enabled_modules()
    modules_dir = GODOT_ROOT / "modules"
    if enabled is None or not modules_dir.is_dir():
        return []
    builders = GODOT_ROOT / "glsl_builders.py"
    builders_mtime = builders.stat().st_mtime if builders.exists() else 0.0
    out: list[str] = []
    for glsl in sorted(modules_dir.rglob("*.glsl")):
        if glsl.name.endswith("_inc.glsl") or glsl.relative_to(modules_dir).parts[0].upper() not in enabled:
            continue
        hdr = glsl.with_name(glsl.name + ".gen.h")
        newest = max([builders_mtime] + [p.stat().st_mtime for p in glsl.parent.glob("*.glsl")])
        if not hdr.exists() or hdr.stat().st_mtime < newest:
            out.append(hdr.relative_to(GODOT_ROOT).as_posix())
    return out


def _missing_wayland_protocol_headers(entries: list[bff.CompileEntry]) -> list[str]:
    """Wayland protocol headers whose `.gen.c` the database compiles but that are missing.

    Each protocol has separate code and header builders; only the code is a compiled
    source, so the database never names the header.
    """
    out: set[str] = set()
    for e in entries:
        m = re.search(r"(?:^|/)(platform/linuxbsd/wayland/protocol/[^/]+)\.gen\.c$", e.file.replace("\\", "/"))
        if m and not (GODOT_ROOT / (m.group(1) + ".gen.h")).exists():
            out.add(m.group(1) + ".gen.h")
    return sorted(out)


def _missing_gated_headers(entries: list[bff.CompileEntry], scons_args: list[str]) -> list[str]:
    """Missing generated headers that only some configurations declare.

    Each is named only when the database proves its builder exists, since naming an
    undeclared target aborts SCons.
    """
    files = [e.file.replace("\\", "/") for e in entries]
    want: list[str] = []
    if any(f.startswith("servers/rendering/renderer_rd/") for f in files):
        want += [
            "servers/rendering/renderer_rd/effects/smaa_area_tex.gen.h",
            "servers/rendering/renderer_rd/effects/smaa_search_tex.gen.h",
        ]
    if any(f.startswith("tests/") for f in files):
        want += ["modules/modules_tests.gen.h", "tests/force_link.gen.h"]
    if any(f.startswith("editor/") for f in files):
        splash = backend.arg_value(scons_args, "no_editor_splash")
        if splash is not None and splash.lower() in _SCONS_FALSE and (GODOT_ROOT / "main/splash_editor.png").exists():
            want.append("main/splash_editor.gen.h")
        for mod in sorted({m.group(1) for f in files if (m := re.match(r"modules/([^/]+)/editor/", f))}):
            if (GODOT_ROOT / "modules" / mod / "editor" / "script_templates" / "SCsub").exists():
                want.append(f"modules/{mod}/editor/script_templates/templates.gen.h")
        if any(f.startswith("thirdparty/icu4c/") for f in files):
            want.append("thirdparty/icu4c/icudata.gen.h")
        exporters = {m.group(1) for f in files if (m := re.match(r"platform/([^/]+)/export/[^/]+\.cpp$", f))}
        for p in sorted(exporters):
            for svg in sorted((GODOT_ROOT / "platform" / p / "export").glob("*.svg")):
                want.append(f"platform/{p}/export/{svg.stem}_svg.gen.h")
    return sorted(h for h in want if not (GODOT_ROOT / h).exists())


def _missing_db_sources(entries: list[bff.CompileEntry]) -> list[str]:
    missing = {e.file for e in entries if not (GODOT_ROOT / e.file).exists() and not Path(e.file).exists()}
    return sorted(f.replace("\\", "/") for f in missing)


def recover_generated(scons: list[str], entries: list[bff.CompileEntry], opts: Options, env: Env) -> int:
    """Regenerate files the database needs that the first pass couldn't name.

    Naming them as SCons targets runs only their builders. Skipped entirely (no extra
    SCons run) when nothing is missing or stale.
    """
    shader_headers = _stale_module_shader_headers()
    targets = (
        _missing_db_sources(entries)
        + shader_headers
        + _missing_wayland_protocol_headers(entries)
        + _missing_gated_headers(entries, opts.scons_args)
    )
    if not targets:
        return 0
    print_info(f"Regenerating {len(targets)} generated file(s) the compile database needs.")
    rc = _run(scons + targets, env=env)
    if rc != 0:
        print_error(f"SCons exited with code {rc} while regenerating generated files.")
        return rc
    # A header SCons considered up to date keeps its old timestamp; touch it so the
    # next build doesn't run this pass again.
    for hdr in shader_headers:
        if (GODOT_ROOT / hdr).exists():
            os.utime(GODOT_ROOT / hdr)
    still = (
        _missing_db_sources(entries)
        + [h for h in shader_headers if not (GODOT_ROOT / h).exists()]
        + _missing_wayland_protocol_headers(entries)
        + _missing_gated_headers(entries, opts.scons_args)
    )
    if still:
        print_error(
            f"{len(still)} generated file(s) are still missing (e.g. {still[0]}). Run a regular `scons` build once."
        )
        return 1
    return 0


# ---------------------------------------------------------------------------
# Back-end
# ---------------------------------------------------------------------------


def _delete_archives(entries: list[bff.CompileEntry], scons_args: list[str]) -> int:
    """Delete this configuration's static libraries before capturing the back-end.

    The dry run only prints commands for targets SCons considers out of date. After a
    regular SCons build, a library whose objects FBuild rebuilt bit-for-bit would be
    left out of the capture, and later builds would keep replaying an archive list
    without it. Every library is re-archived by the replay anyway.
    """
    entry = next((e for e in entries if e.argv and e.output), None)
    if entry is None:
        return 0
    base, _, obj_ext = bff.object_extension(entry).rpartition(".")
    lib_ext = {"obj": ".lib", "o": ".a"}.get(obj_ext.lower())
    if not base or not lib_ext:
        return 0
    tail = base + lib_ext  # e.g. ".windows.editor.x86_64.lib"
    redirect = backend.arg_value(scons_args, "redirect_build_objects")
    root = GODOT_ROOT if redirect is not None and redirect.lower() in _SCONS_FALSE else GODOT_ROOT / "bin" / "obj"
    count = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if not d.startswith(".") and Path(dirpath, d) != OUT_DIR]
        for name in filenames:
            if name.endswith(tail):
                os.remove(os.path.join(dirpath, name))
                count += 1
    return count


def capture(
    scons: list[str], entries: list[bff.CompileEntry], opts: Options, env: Env, cache_file: Path
) -> tuple[Commands | None, Commands | None]:
    """Capture the archive and link commands; cache them when they match the database."""
    objects = [e.output for e in entries if e.argv and e.output]
    _delete_archives(entries, opts.scons_args)
    start = time.time()
    archives, links, message = backend.capture_backend(GODOT_ROOT, scons, env)
    if archives is None:
        print_error(f"Could not capture the SCons archive and link commands: {message}")
        return None, None
    if not links:
        print_info(f"{message}; nothing to link.")
        return archives, links
    print_info(f"Captured {len(archives)} archive and {len(links)} link command(s) in {int(time.time() - start)}s.")
    reason = backend.check_objects(archives, links, objects)
    if reason:
        print_warning(f"The captured commands don't match the compile database ({reason}); not caching them.")
    elif opts.backend_cache:
        fingerprint = backend.backend_fingerprint(GODOT_ROOT, shaping_args(opts))
        backend.store_backend_cache(cache_file, fingerprint, archives, links)
    return archives, links


def recover_backend_objects(scons: list[str], archives: Commands, links: Commands, env: Env) -> int:
    """Build the link inputs that aren't translation units (Windows resource objects).

    They never reach the compile database, so FBuild doesn't build them; naming them as
    SCons targets runs only their builders.
    """
    missing = backend.missing_inputs(GODOT_ROOT, archives, links)
    if not missing:
        return 0
    print_info(f"Building {len(missing)} non-compiled link input(s) with SCons (e.g. {missing[0]}).")
    rc = _run(scons + missing, env=env)
    if rc != 0:
        print_error(f"SCons exited with code {rc} while building link inputs.")
        return rc
    still = backend.missing_inputs(GODOT_ROOT, archives, links)
    if still:
        print_error(f"{len(still)} link input(s) are still missing (e.g. {still[0]}).")
        return 1
    return 0


def run_fbuild(exe: Path, bff_file: Path, opts: Options, env: Env) -> int:
    """Run FBuild from the Godot root, where the compile commands' relative paths resolve."""
    cmd = [str(exe), "-config", str(bff_file), "-summary"]
    if opts.cache:
        cmd.append("-cache")
    if opts.dist:
        cmd.append("-dist")
    if opts.jobs:
        cmd.append(f"-j{opts.jobs}")
    cmd.append("engine-objects")
    fb_env = dict(env) if env is not None else dict(os.environ)
    if opts.cache and not fb_env.get("FASTBUILD_CACHE_PATH"):
        fb_env["FASTBUILD_CACHE_PATH"] = str(OUT_DIR / "cache")
    return _run(cmd, env=fb_env)


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------


def build(opts: Options) -> int:
    start = time.time()
    vdir = variant_dir(opts)
    toolchain = "clang-cl" if opts.llvm else "MSVC"
    print_info(f"FASTBuild engine build: windows {opts.target} {opts.arch} ({toolchain}) in {_rel(vdir)}")

    fbuild_exe = find_fbuild()
    if fbuild_exe is None and not (opts.dry_run or opts.gen_only):
        if os.environ.get("FBUILD"):
            print_error(f"FBUILD is set to {os.environ['FBUILD']!r}, which is not a file.")
        else:
            print_error(
                "FBuild.exe was not found. Install FASTBuild from https://www.fastbuild.org and put FBuild.exe "
                "on PATH, or set the FBUILD environment variable to its full path."
            )
        return 1
    scons = scons_command()
    if scons is None:
        print_error("SCons was not found. Install it with `python -m pip install scons`.")
        return 1
    scons += opts.scons_args
    env, search_path = (None, os.environ.get("PATH")) if opts.dry_run else compiler_env(opts.arch, opts.llvm)

    # 1. Compile database and generated files, compiling nothing.
    rc = _run(scons + codegen_targets(opts.target == "editor"), env=env, dry_run=opts.dry_run)
    if rc != 0:
        print_error(f"SCons exited with code {rc} while writing the compile database.")
        return rc
    if opts.dry_run:
        print_info(
            "Dry run: would translate compile_commands.json to a .bff, compile it with FBuild, "
            "then replay the SCons archive and link commands."
        )
        return 0
    if not DB_FILE.exists():
        print_error(f"SCons did not write {_rel(DB_FILE)}.")
        return 1
    entries = bff.load_compile_db(DB_FILE)

    # 2. Generated files the first pass couldn't name.
    rc = recover_generated(scons, entries, opts, env)
    if rc != 0:
        return rc
    drift = module_drift(entries)
    if drift:
        print_error(
            f"{len(drift)} module(s) are compiled but not enabled in modules/modules_enabled.gen.h: "
            f"{', '.join(drift[:6])}. Run a regular `scons` build once."
        )
        return 1

    # 3. Compile database -> .bff.
    probe = bff.resolve_compiler_path(entries[0].compiler, search_path)
    if not os.path.isabs(probe):
        tools = "LLVM or the Visual Studio C++ Clang tools" if opts.llvm else "the Visual Studio C++ tools"
        print_error(f"Could not locate the compiler `{entries[0].compiler}`; install {tools}.")
        return 1
    try:
        mod = bff.engine_objects_module(DB_FILE, compiler_search_path=search_path, distributable=opts.dist)
    except ValueError as err:
        print_error(str(err))
        return 1
    bff_file = mod.write(vdir / "engine.bff")
    print_info(f"Wrote {_rel(bff_file)} ({len(entries)} translation units).")
    if opts.gen_only:
        return 0

    # 4. Compile.
    assert fbuild_exe is not None
    t0 = time.time()
    rc = run_fbuild(fbuild_exe, bff_file, opts, env)
    if rc != 0:
        print_error(f"FBuild exited with code {rc}.")
        return rc
    print_info(f"Compiled with FASTBuild in {int(time.time() - t0)}s.")

    # 5. Archive and link.
    cache_file = vdir / "backend.json"
    objects = [e.output for e in entries if e.argv and e.output]
    archives: Commands | None = None
    links: Commands | None = None
    cached = False
    if opts.backend_cache:
        hit = backend.load_backend_cache(cache_file, backend.backend_fingerprint(GODOT_ROOT, shaping_args(opts)))
        if hit is not None:
            reason = backend.check_objects(hit[0], hit[1], objects)
            if reason:
                print_info(f"Cached archive and link commands are stale ({reason}).")
            else:
                archives, links = hit
                cached = True
                print_info("Using the cached SCons archive and link commands.")
    if archives is None:
        archives, links = capture(scons, entries, opts, env, cache_file)
        if archives is None or links is None:
            return 1
        if not links:
            return 0
    assert links is not None  # The cache and capture() set both lists together.

    rc = recover_backend_objects(scons, archives, links, env)
    if rc != 0:
        return rc
    rsp_dir = vdir / "rsp"
    print_info(f"Replaying {len(archives)} archive and {len(links)} link command(s).")
    rc, failed, skipped = backend.replay_backend(archives, links, GODOT_ROOT, env, rsp_dir, search_path)
    if rc != 0 and cached:
        # A config change the fingerprint missed makes a cached replay fail: recapture
        # once. A failure with fresh commands is a real error.
        print_warning("Replaying the cached commands failed; capturing them again.")
        backend.invalidate_backend_cache(cache_file)
        archives, links = capture(scons, entries, opts, env, cache_file)
        if archives is None or links is None:
            return 1
        if not links:
            return 0
        rc = recover_backend_objects(scons, archives, links, env)
        if rc != 0:
            return rc
        rc, failed, skipped = backend.replay_backend(archives, links, GODOT_ROOT, env, rsp_dir, search_path)
    if rc != 0:
        print_error(f"Archive/link step exited with code {rc}: {' '.join((failed or [])[:8])}")
        return rc
    if skipped:
        print_info(f"{skipped} archive/link command(s) were already up to date.")

    for out in backend.link_outputs(links):
        print_info(f"Built {out.replace(os.sep, '/')}")
    print_info(f"FASTBuild engine build finished in {int(time.time() - start)}s.")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def resolve_options(ns: argparse.Namespace) -> Options:
    """Validate the arguments and build the canonical SCons argument list."""
    if os.name != "nt":
        raise UsageError("FASTBuild support is currently limited to Windows hosts.")
    pairs: list[tuple[str, str]] = []
    for a in ns.scons_args:
        key, sep, value = a.partition("=")
        if not sep or not key:
            raise UsageError(f"Unsupported argument `{a}`: pass SCons options as key=value (targets aren't supported).")
        pairs.append(("platform" if key == "p" else key, value))
    values = dict(pairs)

    if values.get("platform", "windows").lower() != "windows":
        raise UsageError("FASTBuild support is currently limited to `platform=windows`.")
    if values.get("use_mingw", "no").lower() in _SCONS_TRUE:
        raise UsageError("FASTBuild support requires MSVC or clang-cl (`use_llvm=yes`), not MinGW.")
    for key, reason in _UNSUPPORTED_ARGS.items():
        if key in values and values[key].lower() not in _SCONS_FALSE:
            raise UsageError(f"`{key}` is not supported: {reason}.")

    target = (ns.target or values.get("target", "editor")).lower()
    if target not in _TARGETS:
        raise UsageError(f"Unknown target `{target}` (expected one of: {', '.join(_TARGETS)}).")
    arch = (ns.arch or values.get("arch", "auto")).lower()
    arch = _ARCH_ALIASES.get(arch, arch)
    if arch == "auto":
        arch = _host_arch()
    if arch not in _SUPPORTED_ARCHES:
        raise UsageError(f"Unsupported arch `{arch}` (supported: {', '.join(_SUPPORTED_ARCHES)}).")
    llvm = ns.llvm if ns.llvm is not None else values.get("use_llvm", "no").lower() in _SCONS_TRUE

    args = [f"{k}={v}" for k, v in pairs if k not in _MANAGED_ARGS and not k.startswith("compiledb")]
    args += ["platform=windows", f"target={target}", f"arch={arch}", f"use_llvm={'yes' if llvm else 'no'}"]
    # Explicit, so a `custom.py` enabling FASTBuild can't make the SCons passes recurse.
    args.append("fastbuild=no")

    return Options(
        target=target,
        arch=arch,
        llvm=llvm,
        scons_args=args,
        cache=ns.cache if ns.cache is not None else bool(os.environ.get("FASTBUILD_CACHE_PATH")),
        dist=ns.dist,
        jobs=ns.jobs,
        backend_cache=ns.backend_cache,
        gen_only=ns.gen_only,
        dry_run=ns.dry_run,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="misc/fastbuild/build.py",
        description="Build the Godot engine through FASTBuild (Windows, MSVC or clang-cl).",
        epilog="Any other SCons option can be passed as key=value, e.g. dev_build=yes.",
    )
    parser.add_argument("--target", help="editor (default), template_debug or template_release")
    parser.add_argument("--arch", help="x86_64 or arm64 (default: host architecture)")
    parser.add_argument(
        "--llvm", action=argparse.BooleanOptionalAction, default=None, help="compile with clang-cl (use_llvm=yes)"
    )
    parser.add_argument(
        "--cache",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="read and write the FASTBuild cache (default: on when FASTBUILD_CACHE_PATH is set)",
    )
    parser.add_argument("--dist", action="store_true", help="distribute compilation to FASTBuild workers")
    parser.add_argument("-j", "--jobs", type=int, help="number of local FBuild compile jobs")
    parser.add_argument(
        "--backend-cache",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="reuse the captured archive/link commands while the configuration is unchanged (default: on)",
    )
    parser.add_argument("--gen-only", action="store_true", help="write the .bff and stop")
    parser.add_argument("--dry-run", action="store_true", help="print the first SCons command and stop")
    parser.add_argument("--from-scons", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("scons_args", nargs="*", metavar="KEY=VALUE", help="SCons options")
    ns = parser.parse_args(argv)
    try:
        opts = resolve_options(ns)
    except UsageError as err:
        print_error(str(err))
        return 2
    return build(opts)


if __name__ == "__main__":
    sys.exit(main())
