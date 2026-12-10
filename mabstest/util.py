"""Process execution, environment isolation and small helpers (stdlib only)."""
from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple

IS_WINDOWS = os.name == "nt"
EXE = ".exe" if IS_WINDOWS else ""

# NTSTATUS codes Windows reports as exit codes when a process dies abnormally.
NTSTATUS_NAMES = {
    0xC0000005: "STATUS_ACCESS_VIOLATION (segfault)",
    0xC000001D: "STATUS_ILLEGAL_INSTRUCTION (CPU lacks an instruction set the binary uses, e.g. AVX2/AVX-512)",
    0xC0000094: "STATUS_INTEGER_DIVIDE_BY_ZERO",
    0xC0000096: "STATUS_PRIVILEGED_INSTRUCTION",
    0xC00000FD: "STATUS_STACK_OVERFLOW",
    0xC0000135: "STATUS_DLL_NOT_FOUND (a required DLL is missing)",
    0xC0000139: "STATUS_ENTRYPOINT_NOT_FOUND (DLL present but wrong version / missing export)",
    0xC000007B: "STATUS_INVALID_IMAGE_FORMAT (32/64-bit mismatch or corrupt DLL/EXE)",
    0xC0000142: "STATUS_DLL_INIT_FAILED",
    0xC0000374: "STATUS_HEAP_CORRUPTION",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN (fail-fast / abort)",
    0xC0000417: "STATUS_INVALID_CRUNTIME_PARAMETER",
    0xC000041D: "STATUS_FATAL_USER_CALLBACK_EXCEPTION",
    0xE06D7363: "C++ exception (MSVC)",
    0x40010004: "DBG_TERMINATE_PROCESS (killed)",
}


# FFmpeg's own error codes are negative FourCC tags (FFERRTAG); ffmpeg.exe returns them as its exit
# status, so on Windows they show up as e.g. 0xDFABA7BB (= AVERROR_EXTERNAL) and must not be
# mistaken for an NTSTATUS crash code.
AVERROR_TAGS = {
    "\xf8BSF": "AVERROR_BSF_NOT_FOUND", "BUG!": "AVERROR_BUG", "BUFS": "AVERROR_BUFFER_TOO_SMALL",
    "\xf8DEC": "AVERROR_DECODER_NOT_FOUND", "\xf8DEM": "AVERROR_DEMUXER_NOT_FOUND",
    "\xf8ENC": "AVERROR_ENCODER_NOT_FOUND", "EOF ": "AVERROR_EOF", "EXIT": "AVERROR_EXIT",
    "EXT ": "AVERROR_EXTERNAL", "\xf8FIL": "AVERROR_FILTER_NOT_FOUND", "INDA": "AVERROR_INVALIDDATA",
    "\xf8MUX": "AVERROR_MUXER_NOT_FOUND", "\xf8OPT": "AVERROR_OPTION_NOT_FOUND", "PAWE": "AVERROR_PATCHWELCOME",
    "\xf8PRO": "AVERROR_PROTOCOL_NOT_FOUND", "\xf8STR": "AVERROR_STREAM_NOT_FOUND", "UNKN": "AVERROR_UNKNOWN",
    "EXPE": "AVERROR_EXPERIMENTAL", "INCH": "AVERROR_INPUT_CHANGED", "OUCH": "AVERROR_OUTPUT_CHANGED",
}


def averror_name(u: int) -> Optional[str]:
    """If the unsigned 32-bit exit code `u` is a negated FFmpeg FourCC error tag, return its name."""
    if u < 0x80000000 or u >= 0xFFFF0000:
        return None
    v = (0x100000000 - u) & 0xFFFFFFFF
    tag = "".join(chr((v >> (8 * i)) & 0xFF) for i in range(4))
    if tag in AVERROR_TAGS:
        return AVERROR_TAGS[tag]
    if tag[0] == "\xf8" and tag[1:].isdigit():
        return f"AVERROR_HTTP_{tag[1:]}"
    if all(c.isupper() or c.isdigit() or c in " !" for c in tag):
        return f"AVERROR('{tag}')"
    return None


def describe_exit(code: Optional[int]) -> str:
    """Human-readable exit code description (handles Windows NTSTATUS and POSIX signals)."""
    if code is None:
        return "timeout/killed"
    if not IS_WINDOWS and code < 0:
        return f"killed by signal {-code}"
    u = code & 0xFFFFFFFF
    if u in NTSTATUS_NAMES:
        return f"0x{u:08X} {NTSTATUS_NAMES[u]}"
    if u >= 0xFFFF0000:
        # small negative return value (return -1 / AVERROR codes) - a normal exit, not a crash
        return f"{u - 0x100000000} (0x{u:08X})"
    av = averror_name(u)
    if av:
        return f"{av} (0x{u:08X})"
    if u >= 0xC0000000:
        return f"0x{u:08X} (abnormal termination / NTSTATUS)"
    if code == 3 and IS_WINDOWS:
        return "3 (abort() - CRT assertion/abort)"
    return str(code)


def is_crash(code: Optional[int]) -> bool:
    """True if the exit code indicates a crash rather than a 'normal' non-zero exit."""
    if code is None:
        return False
    if not IS_WINDOWS and code < 0:
        return True          # POSIX: killed by signal
    u = code & 0xFFFFFFFF
    if u >= 0xFFFF0000:      # Windows: return -1, -22 ... : normal non-zero exit
        return False
    if u in NTSTATUS_NAMES:
        return True
    if averror_name(u):      # ffmpeg returned an AVERROR_* tag as its exit status
        return False
    if u >= 0xC0000000 or u == 0xE06D7363:
        return True
    return False


@dataclass
class RunResult:
    cmd: List[str]
    returncode: Optional[int]
    stdout: str
    stderr: str
    duration: float
    timed_out: bool = False
    exc: str = ""

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out and not self.exc

    @property
    def output(self) -> str:
        return (self.stdout or "") + (self.stderr or "")

    def tail(self, n: int = 25, width: int = 400) -> str:
        lines = [ln[:width] for ln in self.output.splitlines() if ln.strip()]
        return "\n".join(lines[-n:])

    def cmdline(self) -> str:
        return subprocess.list2cmdline(self.cmd)


def system_path_entries() -> List[str]:
    """Minimal PATH that only contains OS directories (no third-party dirs)."""
    if IS_WINDOWS:
        root = os.environ.get("SystemRoot", r"C:\Windows")
        return [os.path.join(root, "System32"), root,
                os.path.join(root, "System32", "Wbem"),
                os.path.join(root, "System32", "WindowsPowerShell", "v1.0")]
    return ["/usr/local/bin", "/usr/bin", "/bin"]


def build_env(exe: Path, isolated: bool, extra_dirs: Sequence[Path] = (),
              extra_env: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Environment for running a tool.

    isolated=True: PATH = <exe dir> + <extra_dirs> + OS dirs only. This mimics a user who
    copied the binary somewhere else, and exposes hidden dependencies on other things that
    happen to be on the developer's PATH (the classic "works on my machine" failure).
    """
    env = dict(os.environ)
    dirs = [str(exe.parent)] + [str(d) for d in extra_dirs]
    if isolated:
        env["PATH"] = os.pathsep.join(dirs + system_path_entries())
    else:
        env["PATH"] = os.pathsep.join(dirs) + os.pathsep + env.get("PATH", "")
    # Deterministic, locale-independent, no interactive prompts.
    env["LC_ALL"] = "C"
    env["LANG"] = "C"
    env["TERM"] = "dumb"
    env["NO_COLOR"] = "1"
    env["AV_LOG_FORCE_NOCOLOR"] = "1"
    env.pop("FFREPORT", None)
    if extra_env:
        env.update(extra_env)
    return env


def kill_tree(proc: subprocess.Popen) -> None:
    try:
        if IS_WINDOWS:
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                           stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        else:
            try:
                os.killpg(proc.pid, signal.SIGKILL)   # whole process group (shell wrappers etc.)
            except Exception:
                proc.kill()
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def run(cmd: Sequence[str], timeout: float = 120, cwd: Optional[Path] = None,
        env: Optional[Dict[str, str]] = None, stdin_data: Optional[bytes] = None,
        max_output: int = 2_000_000) -> RunResult:
    """Run a command without a shell, capture output, enforce timeout, never raise."""
    cmd = [str(c) for c in cmd]
    t0 = time.time()
    kwargs: Dict[str, object] = dict(stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     cwd=str(cwd) if cwd else None, env=env)
    kwargs["stdin"] = subprocess.PIPE if stdin_data is not None else subprocess.DEVNULL
    if IS_WINDOWS:
        # Don't let GUI-ish tools pop a window / error dialog over the test run.
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)  # type: ignore[arg-type]
    except FileNotFoundError as e:
        return RunResult(cmd, None, "", "", 0.0, exc=f"not found: {e}")
    except OSError as e:
        # Windows raises OSError(WinError 193) for bad image format etc.
        return RunResult(cmd, None, "", "", 0.0, exc=f"OSError: {e}")
    timed_out = False
    try:
        out, err = proc.communicate(input=stdin_data, timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        kill_tree(proc)
        try:
            out, err = proc.communicate(timeout=15)
        except Exception:
            out, err = b"", b""
    dec = lambda b: (b or b"")[-max_output:].decode("utf-8", errors="replace").replace("\r\n", "\n")
    return RunResult(cmd, None if timed_out else proc.returncode, dec(out), dec(err),
                     time.time() - t0, timed_out=timed_out)


def lavfi_path(p: Path) -> str:
    """Escape a filesystem path for use inside an ffmpeg filter graph argument
    (e.g. subtitles=filename=...). Forward slashes, escaped ':' and '\\'."""
    # Two escaping levels apply: the filtergraph parser strips one backslash, the per-filter
    # option parser needs the ':' still escaped.  A single "\:" therefore breaks on "C:/..."
    # (verified: 'F\:/x' fails, 'F\\:/x' works).
    s = str(p).replace("\\", "/")
    s = s.replace(":", "\\\\:")
    s = s.replace("'", "\\\\'")
    return s


def which(name: str, dirs: Sequence[Path] = ()) -> Optional[Path]:
    for d in dirs:
        for cand in (d / name, d / (name + ".exe")):
            if cand.is_file():
                return cand
    w = shutil.which(name)
    return Path(w) if w else None


def human_size(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return f"{n:.0f} {unit}"
        n /= 1024
    return f"{n:.1f} TB"


def setup_console() -> None:
    """Make stdout/stderr UTF-8 and tolerant so Windows cp437/cp1252 consoles never crash us."""
    for s in (sys.stdout, sys.stderr):
        try:
            s.reconfigure(encoding="utf-8", errors="replace")  # type: ignore[attr-defined]
        except Exception:
            pass
    if IS_WINDOWS:
        # Child processes inherit the error mode: this stops "xyz.dll was not found" / Windows
        # Error Reporting dialogs from popping up and blocking the run until someone clicks OK.
        try:
            import ctypes
            SEM_FAILCRITICALERRORS, SEM_NOGPFAULTERRORBOX, SEM_NOOPENFILEERRORBOX = 0x1, 0x2, 0x8000
            ctypes.windll.kernel32.SetErrorMode(SEM_FAILCRITICALERRORS | SEM_NOGPFAULTERRORBOX | SEM_NOOPENFILEERRORBOX)  # type: ignore[attr-defined]
        except Exception:
            pass


class Progress:
    """Thread-safe single-line progress printer (ASCII only)."""

    def __init__(self, total: int, quiet: bool = False):
        self.total = total
        self.done = 0
        self.lock = threading.Lock()
        self.quiet = quiet
        self.t0 = time.time()

    def tick(self, status: str, name: str) -> None:
        with self.lock:
            self.done += 1
            if self.quiet:
                return
            el = time.time() - self.t0
            msg = f"[{self.done:4d}/{self.total}] {el:6.0f}s {status:<5} {name}"
            print(" ".join(msg.split())[:160] if "\n" in msg or "\r" in msg else msg[:160], flush=True)


# ---- VapourSynth (optional, for av1an / vspipe) ----------------------------------------------

HYBRID_VS_DIRS = [
    r"C:\Program Files\Hybrid\64bit\Vapoursynth",
    r"C:\Program Files (x86)\Hybrid\64bit\Vapoursynth",
]


@dataclass
class VapourSynth:
    vsscript: Optional[Path]            # the VSScript DLL we will point VSSCRIPT_PATH at
    dirs: List[Path]                    # directories to prepend to PATH (DLL search)
    python_dll: Optional[Path]          # python3xx.dll found next to it (None = not found)
    vspipe: Optional[Path]              # vspipe.exe if present
    source: str                         # how it was found
    notes: List[str]

    def env(self) -> Dict[str, str]:
        return {"VSSCRIPT_PATH": str(self.vsscript)} if self.vsscript else {}

    def describe(self) -> str:
        if not self.vsscript:
            return "-"
        s = f"{self.vsscript} ({self.source})"
        if self.python_dll:
            s += f"; {self.python_dll.name} in {self.python_dll.parent}"
        elif IS_WINDOWS:
            s += "; python3xx.dll NOT found near it"
        return s


def _py_dlls(d: Path) -> List[Path]:
    try:
        return sorted(p for p in d.iterdir() if re.match(r"python3\d*\.dll$", p.name, re.I))
    except OSError:
        return []


def _vs_pyc_tag(d: Path) -> Optional[str]:
    """Return e.g. 'cpython-314' if the folder carries compiled python files for a specific version."""
    for sub in (d, d / "__pycache__"):
        try:
            for p in sub.iterdir():
                m = re.search(r"\.(cpython-\d+)", p.name)
                if m:
                    return m.group(1)
        except OSError:
            pass
    return None


def find_vapoursynth(explicit: Optional[str], root: Optional[Path]) -> VapourSynth:
    """Locate a (portable) VapourSynth VSScript DLL and everything it needs on PATH.

    Order: --vapoursynth, $VSSCRIPT_PATH, <root>/vapoursynth, Hybrid's bundled VapourSynth,
    VSScript.dll somewhere on the current PATH.
    """
    cands: List[Tuple[str, Path]] = []
    if explicit:
        cands.append(("--vapoursynth", Path(explicit)))
    ev = os.environ.get("VSSCRIPT_PATH")
    if ev:
        cands.append(("VSSCRIPT_PATH env", Path(ev)))
    if root:
        cands.append(("<root>/vapoursynth", root / "vapoursynth"))
    for h in HYBRID_VS_DIRS:
        cands.append(("Hybrid install", Path(h) / "Lib" / "site-packages" / "vapoursynth"))
    for pe in os.environ.get("PATH", "").split(os.pathsep):
        if pe:
            cands.append(("PATH", Path(pe)))

    def resolve(p: Path) -> Optional[Path]:
        if p.is_file():
            return p
        if p.is_dir():
            for n in ("vsscript.dll", "VSScript.dll", "libvapoursynth-script.so", "libvsscript.so",
                      "libvapoursynth-script.dylib"):
                for sub in (p, p / "lib", p / "bin"):
                    c = sub / n
                    if c.exists():
                        return c
            for c in p.glob("[vV][sS][sS]cript.dll"):          # any other capitalisation
                return c
        return None

    for source, cand in cands:
        dll = resolve(cand)
        if not dll:
            continue
        dll = dll.resolve()
        d = dll.parent
        dirs: List[Path] = [d]
        notes: List[str] = []
        # python3xx.dll: VSScript -> libvapoursynth -> python3xx.dll.  Look next to the DLL, then
        # up the tree (Hybrid: 64bit\Vapoursynth\python314.dll with the DLL under Lib\site-packages\vapoursynth).
        py: Optional[Path] = None
        for up in [d] + list(d.parents)[:3]:
            dl = _py_dlls(up)
            if dl:
                py = dl[-1]
                if up != d:
                    dirs.append(up)
                break
        if not py and IS_WINDOWS:
            # The folder may be a copy of Hybrid's site-packages\vapoursynth - borrow Hybrid's python.
            for h in HYBRID_VS_DIRS:
                dl = _py_dlls(Path(h))
                if dl:
                    py = dl[-1]
                    dirs.append(Path(h))
                    notes.append(f"python DLL borrowed from {h}")
                    break
        tag = _vs_pyc_tag(d)
        if tag:
            notes.append(f"compiled for {tag}")
            want = "python" + tag.split("-")[1] + ".dll"
            if py and py.name.lower() != want.lower():
                notes.append(f"WARNING: found {py.name} but this VapourSynth wants {want}")
        vspipe = None
        for up in dirs + [d.parent / "bin"]:
            c = up / ("vspipe" + EXE)
            if c.exists():
                vspipe = c
                break
        return VapourSynth(dll, dirs, py, vspipe, source, notes)
    return VapourSynth(None, [], None, None, "not found", [])
