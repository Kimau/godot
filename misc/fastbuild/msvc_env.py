"""MSVC environment discovery for running FBuild off a plain shell.

FBuild spawns `cl.exe` / `clang-cl.exe`, `link.exe` and `lib.exe` with its own process
environment. Outside a Visual Studio developer prompt that environment has no `INCLUDE`
/ `LIB` / `LIBPATH` and the tools aren't on `PATH`. SCons sidesteps this by detecting
Visual Studio itself; FBuild doesn't, so this module runs `vcvarsall.bat` for the
target architecture and captures the resulting environment.

When the build is delegated from `scons fastbuild=yes`, SCons already hands over the
environment it set up, which looks like a developer prompt, so no capture happens.

Standard library only.
"""

from __future__ import annotations

import os
import platform
import shutil
import subprocess
import tempfile
from pathlib import Path

_CACHE: dict[str, dict[str, str] | None] = {}


def _host_is_arm64() -> bool:
    return platform.machine().lower() in ("arm64", "aarch64")


def vcvars_arch(arch: str) -> str:
    """The `vcvarsall.bat` architecture argument for building `arch` on this host."""
    if _host_is_arm64():
        return {"arm64": "arm64", "x86_64": "arm64_amd64", "x86_32": "arm64_x86"}.get(arch, "arm64")
    return {"x86_64": "x64", "x86_32": "x64_x86", "arm64": "x64_arm64", "arm32": "x64_arm"}.get(arch, "x64")


def path_of(env: dict[str, str] | None) -> str | None:
    """The PATH value of `env`, whatever its key casing (`set` dumps it as `Path`)."""
    if not env:
        return None
    for key, val in env.items():
        if key.upper() == "PATH":
            return val
    return None


def prepend_path(env: dict[str, str], directory: str) -> dict[str, str]:
    """A copy of `env` with `directory` first on PATH, keeping the existing key casing."""
    out = dict(env)
    for key in list(out):
        if key.upper() == "PATH":
            out[key] = directory + os.pathsep + out[key]
            return out
    out["PATH"] = directory
    return out


def _vswhere() -> Path | None:
    pf = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    vswhere = Path(pf) / "Microsoft Visual Studio" / "Installer" / "vswhere.exe"
    return vswhere if vswhere.exists() else None


def _vs_install_path() -> Path | None:
    vswhere = _vswhere()
    if vswhere is None:
        return None
    try:
        out = subprocess.run(
            [
                str(vswhere),
                "-latest",
                "-products",
                "*",
                "-requires",
                "Microsoft.VisualStudio.Component.VC.Tools.x86.x64",
                "-property",
                "installationPath",
            ],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except OSError:
        return None
    return Path(out) if out else None


def find_vcvarsall() -> Path | None:
    """`vcvarsall.bat` of the latest Visual Studio with the C++ toolset."""
    vsdir = _vs_install_path()
    if vsdir is None:
        return None
    vcvars = vsdir / "VC" / "Auxiliary" / "Build" / "vcvarsall.bat"
    return vcvars if vcvars.exists() else None


def in_developer_prompt() -> bool:
    """True when the current environment already has the MSVC toolset set up."""
    return bool(os.environ.get("INCLUDE") and os.environ.get("LIB") and shutil.which("cl"))


_MARKER = "__VCVARS_CAPTURE__"


def _capture_vcvars_env(arch: str) -> dict[str, str] | None:
    vcvars = find_vcvarsall()
    if vcvars is None:
        return None
    # Run vcvarsall from a temporary .bat: its path contains spaces, and the nested
    # quoting an inline `cmd /c "call ..."` needs gets mangled by cmd's parser.
    tmpdir = Path(tempfile.mkdtemp(prefix="fastbuild_vcvars_"))
    bat = tmpdir / "capture.bat"
    bat.write_text(
        "@echo off\r\n"
        f'call "{vcvars}" {vcvars_arch(arch)} >nul\r\n'
        "if errorlevel 1 exit /b 1\r\n"
        f"echo {_MARKER}\r\n"
        "set\r\n",
        encoding="ascii",
    )
    try:
        proc = subprocess.run(["cmd", "/c", str(bat)], capture_output=True, text=True, errors="replace", check=False)
    except OSError:
        return None
    finally:
        try:
            bat.unlink()
            tmpdir.rmdir()
        except OSError:
            pass
    if proc.returncode != 0 or _MARKER not in proc.stdout:
        return None
    env: dict[str, str] = {}
    seen = False
    for line in proc.stdout.splitlines():
        if not seen:
            seen = line.strip() == _MARKER
            continue
        key, sep, val = line.partition("=")
        if sep and key:
            env[key] = val
    keys = {k.upper() for k in env}
    if not (path_of(env) and "INCLUDE" in keys and "LIB" in keys):
        return None
    return env


def compiler_environment(arch: str) -> dict[str, str] | None:
    """Environment for spawning the MSVC tools for `arch` (cached per architecture).

    None means "use the current environment": already in a developer prompt, not on
    Windows, or Visual Studio couldn't be found (resolving the compiler then fails with
    a clear error).
    """
    if os.name != "nt" or in_developer_prompt():
        return None
    if arch not in _CACHE:
        _CACHE[arch] = _capture_vcvars_env(arch)
    return _CACHE[arch]


def _vswhere_clang_cl() -> str | None:
    """clang-cl.exe from the Visual Studio "C++ Clang tools for Windows" component."""
    vswhere = _vswhere()
    if vswhere is None:
        return None
    try:
        out = subprocess.run(
            [str(vswhere), "-latest", "-products", "*", "-find", r"**\clang-cl.exe"],
            capture_output=True,
            text=True,
            check=False,
        ).stdout.strip()
    except OSError:
        return None

    # Prefer the binary matching the host over the cross-hosted ones.
    def rank(p: str) -> int:
        low = p.lower().replace("/", "\\")
        host_dir = "\\arm64\\bin\\" if _host_is_arm64() else "\\x64\\bin\\"
        if host_dir in low:
            return 0
        if "\\bin\\" in low and "\\arm64\\" not in low:
            return 1
        return 2

    for p in sorted((ln.strip() for ln in out.splitlines() if ln.strip()), key=rank):
        if Path(p).exists():
            return p
    return None


def llvm_bin_dir() -> str | None:
    """Directory holding clang-cl.exe: PATH, then Visual Studio, then the LLVM installer default.

    A plain LLVM install leaves clang-cl off PATH, but SCons (`use_llvm=yes` runs a bare
    `clang-cl`), compiler resolution and FBuild all need it there.
    """
    if os.name != "nt":
        return None
    clang_cl = shutil.which("clang-cl") or _vswhere_clang_cl()
    if not clang_cl:
        default = Path(os.environ.get("ProgramFiles", r"C:\Program Files")) / "LLVM" / "bin" / "clang-cl.exe"
        clang_cl = str(default) if default.exists() else None
    return os.path.dirname(clang_cl) if clang_cl else None
