"""Tier 2: every other binary that media-autobuild_suite produced.

Two kinds of tests:

* tools.exe.<name>      - for EVERY .exe found under local64/{bin,bin-audio,bin-global,bin-video}:
                          PE import scan (non-system DLL dependencies must be present next to the
                          exe) + a "launch probe" (--version / --help ...).  A crash exit code
                          (0xC0000135 missing DLL, 0xC000007B bad image, 0xC0000005 access
                          violation, ...) is a FAIL.  Non-zero exit codes from help output are fine.
* tools.func.<name>     - a real functional test for the tools we know how to drive: encode the
                          generated test video/audio, decode it back, inspect files, etc.
"""
from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import media as M
from .pecheck import read_pe
from .runner import FAIL, PASS, Outcome, Test, WARN
from .util import VapourSynth, EXE, IS_WINDOWS, RunResult, build_env, describe_exit, is_crash, run

BIN_DIRS = ("bin", "bin-audio", "bin-global", "bin-video")

# Programs that open a window / never return / need a device: launch-probe only with care.
# stdin->stdout filter programs with no help output at all
SILENT_FILTER_TOOLS = {"png-fix-itxt"}

GUI_OR_SERVER = {
    "faacgui": "GUI application",
    "tiffgt": "GUI application (OpenGL viewer)",
    "heif-view": "GUI application",
    "ffplay": "GUI player (covered by tier 3)",
    "mpv": "player (covered by tier 3)",
    "vlc": "player (covered by tier 3)",
    "vlc-cache-gen": "covered by tier 3",
    "vlc-preparser": "covered by tier 3",
    "rtmpsrv": "server, blocks waiting for connections",
    "rtmpsuck": "proxy server, blocks waiting for connections",
    "rtmpgw": "HTTP gateway server, blocks",
    "ristreceiver": "server, blocks",
    "risttunnel": "server, blocks",
    "rist2rist": "server, blocks",
    "udp2udp": "server, blocks",
    "mpeghUiManager": "interactive",
    "flite_time": "interactive demo",
    "cyanrip": "needs an optical drive",
    "bd_info": "needs a Blu-ray folder/device (exercised by func test)",
    "bd_list_titles": "needs a Blu-ray folder/device (exercised by func test)",
    "bd_splice": "needs a Blu-ray folder/device (exercised by func test)",
}

# Help-ish argument sets to try, in order.  First one that yields output wins.
HELP_ARGS: Sequence[Sequence[str]] = (["--version"], ["-version"], ["--help"], ["-h"], ["-V"], ["-?"], [])

# Per-tool overrides for the launch probe: (args, ok exit codes)
LAUNCH_OVERRIDES: Dict[str, Tuple[List[str], Tuple[int, ...]]] = {
    "ffmpeg": (["-version"], (0,)),
    "ffprobe": (["-version"], (0,)),
    "x264": (["--version"], (0,)),
    "x265": (["--version"], (0, 1)),
    "flac": (["--version"], (0,)),
    "metaflac": (["--version"], (0,)),
    "lame": (["--version"], (0,)),
    "sox": (["--version"], (0,)),
    "sox_ng": (["--version"], (0,)),
    "curl": (["--version"], (0,)),
    "jq": (["--version"], (0,)),
    "rg": (["--version"], (0,)),
    "MP4Box": (["-version"], (0,)),
    "gpac": (["-version"], (0,)),
    "mediainfo": (["--Version"], (0, 255)),
    "dav1d": (["--version"], (0,)),
    "rav1e": (["--version"], (0,)),
    "av1an": (["--version"], (0,)),
    "SvtAv1EncApp": (["--version"], (0,)),
    "aomenc": (["--help"], (0,)),
    "aomdec": (["--help"], (0,)),
    "vpxenc": (["--help"], (0,)),
    "vpxdec": (["--help"], (0,)),
    "kvazaar": (["--version"], (0,)),
    "uvg266": (["--version"], (0,)),
    "tesseract": (["--version"], (0,)),
    "luajit": (["-v"], (0,)),
    "mujs": (["-h"], (0, 1)),
    "xmllint": (["--version"], (0,)),
    "glslc": (["--version"], (0,)),
    "cjxl": (["--version"], (0,)),
    "djxl": (["--version"], (0,)),
    "cwebp": (["-version"], (0,)),
    "dwebp": (["-version"], (0,)),
    "gif2webp": (["-version"], (0,)),
    "img2webp": (["-version"], (0,)),
    "webpmux": (["-version"], (0,)),
    "webpinfo": (["-version"], (0,)),
    "avifenc": (["--version"], (0,)),
    "avifdec": (["--version"], (0,)),
    "dovi_tool": (["--version"], (0,)),
    "hdr10plus_tool": (["--version"], (0,)),
    "vmaf": (["--version"], (0,)),
    "opusenc": (["--version"], (0,)),
    "opusdec": (["--version"], (0,)),
    "opusinfo": (["--version"], (0, 1)),
    "oggenc": (["--version"], (0,)),
    "oggdec": (["--version"], (0,)),
    "fdkaac": (["--help"], (0, 1)),
    "flite": (["--version"], (0, 1)),
    "exhale": ([], (0, 1, 2)),
    "shineenc": (["-h"], (0, 1)),
    "speexenc": (["--version"], (0,)),
    "speexdec": (["--version"], (0,)),
    "gifski": (["--version"], (0,)),
    "dssim": (["--version"], (0,)),
    "idn2": (["--version"], (0,)),
    "psl": (["--version"], (0,)),
    "jo": (["-v"], (0,)),
    "minizip": ([], (0, 1)),
    "miniunzip": ([], (0, 1)),
    "fribidi": (["--version"], (0,)),
    "ffmsindex": ([], (0, 1)),
    "xvid_encraw": (["-help"], (0, 1)),
    "fc-list": (["--version"], (0,)),
    "fc-match": (["--version"], (0,)),
    "fc-cache": (["--version"], (0,)),
    "srt-live-transmit": (["-version"], (0, 1)),
    "srt-file-transmit": (["-version"], (0, 1)),
    "ristsender": (["-h"], (0, 1)),
    "ristsrppasswd": (["-h"], (0, 1)),
    "uriparse": ([], (0, 1)),
    "tifdiff": ([], (0, 1, 2)),
}


def discover(root: Path, include_vlc: bool = False) -> List[Path]:
    """All executables shipped by the suite (sorted, de-duplicated)."""
    seen: Dict[str, Path] = {}
    dirs = [root / "local64" / d for d in BIN_DIRS]
    if include_vlc:
        dirs.append(root / "local64" / "vlc")
    for d in dirs:
        if not d.is_dir():
            continue
        for p in sorted(d.iterdir()):
            if p.is_file() and (p.suffix.lower() == ".exe" or (not IS_WINDOWS and os.access(p, os.X_OK) and p.suffix == "")):
                seen.setdefault(p.name.lower(), p)
    return sorted(seen.values(), key=lambda p: (p.parent.name, p.name.lower()))


@dataclass
class ToolCtx:
    root: Optional[Path]
    tools: Dict[str, Path]              # lower-case stem -> path
    media: M.Media
    work: Path
    quick: bool = False
    network: bool = True
    extra_env: Dict[str, str] = field(default_factory=dict)
    vs: Optional[VapourSynth] = None     # optional VapourSynth (for av1an / vspipe)

    def tool(self, name: str) -> Optional[Path]:
        return self.tools.get(name.lower())

    def all_bin_dirs(self) -> List[Path]:
        return sorted({p.parent for p in self.tools.values()})

    def vs_dirs(self) -> List[Path]:
        return list(self.vs.dirs) if self.vs and self.vs.vsscript else []

    def vs_env(self) -> Dict[str, str]:
        return self.vs.env() if self.vs else {}

    def run(self, exe: Path, args: Sequence[str], timeout: float = 120, cwd: Optional[Path] = None,
            extra_dirs: Sequence[Path] = (), stdin_data: Optional[bytes] = None,
            env_extra: Optional[Dict[str, str]] = None) -> RunResult:
        env = build_env(exe, isolated=True, extra_dirs=extra_dirs,
                        extra_env={**self.extra_env, **(env_extra or {})})
        return run([str(exe)] + [str(a) for a in args], timeout=timeout, cwd=cwd or self.work, env=env,
                   stdin_data=stdin_data)

    def out(self, name: str) -> Path:
        p = self.work / name
        if p.exists():
            try:
                p.unlink()
            except OSError:
                pass
        return p


# ----------------------------------------------------------------------------------------------
# launch probe + PE check for every exe
# ----------------------------------------------------------------------------------------------

def _pe_outcome(exe: Path) -> Tuple[Optional[str], dict]:
    """Return (problem-or-None, details) for the PE import scan."""
    if not IS_WINDOWS and exe.suffix.lower() != ".exe":
        return None, {"pe": "skipped (not a PE file)"}
    pe = read_pe(exe)
    if pe.error:
        return f"PE parse error: {pe.error}", {}
    cl = pe.classify()
    det = {"machine": pe.machine, "subsystem": pe.subsystem, "bundled_dlls": cl["bundled"],
           "mingw_runtime_dlls": cl["mingw_runtime"], "msvc_runtime_dlls": cl["msvc_runtime"],
           "missing_dlls": cl["missing"]}
    if pe.machine != "x86_64":
        return f"unexpected architecture {pe.machine}", det
    if cl["missing"]:
        return "imports DLLs that are not next to the exe and not Windows system DLLs: " + ", ".join(cl["missing"]), det
    return None, det


def make_exe_test(ctx: ToolCtx, exe: Path) -> Test:
    name = exe.stem

    def f() -> Outcome:
        problem, det = _pe_outcome(exe)
        if problem:
            return Outcome.failed(problem, **det)
        reason = GUI_OR_SERVER.get(name)
        if reason:
            return Outcome.passed(f"PE imports OK; launch probe skipped ({reason})", **det)
        if name in LAUNCH_OVERRIDES:
            args, ok_codes = LAUNCH_OVERRIDES[name]
            r = ctx.run(exe, args, timeout=30)
            if r.exc:
                return Outcome.failed(f"could not start: {r.exc}", r, **det)
            if r.timed_out:
                return Outcome.warn("did not exit within 30s on " + (" ".join(args) or "<no args>"), r, **det)
            if is_crash(r.returncode):
                return Outcome.failed(f"crashed: {describe_exit(r.returncode)}", r, **det)
            if r.returncode in ok_codes or r.output.strip():
                return Outcome.passed(f"runs ({' '.join(args) or 'no args'} -> exit {r.returncode}); "
                                      f"{len(det.get('bundled_dlls', []))} bundled DLLs", r, **det)
            return Outcome.failed(f"exit {describe_exit(r.returncode)} and no output", r, **det)
        # generic: try the usual suspects
        last: Optional[RunResult] = None
        for args in HELP_ARGS:
            r = ctx.run(exe, args, timeout=20)
            last = r
            if r.exc:
                return Outcome.failed(f"could not start: {r.exc}", r, **det)
            if is_crash(r.returncode):
                return Outcome.failed(f"crashed with {' '.join(args) or 'no args'}: {describe_exit(r.returncode)}", r, **det)
            if r.timed_out:
                return Outcome.warn(f"did not exit within 20s on {' '.join(args) or '<no args>'} "
                                    f"(interactive/server tool?)", r, **det)
            if r.output.strip():
                return Outcome.passed(f"runs ({' '.join(args) or 'no args'} -> exit {r.returncode})", r, **det)
        if name in SILENT_FILTER_TOOLS:
            return Outcome.passed(f"PE imports OK; launched and exited cleanly (stdin filter tool, prints nothing "
                                  f"without input; exercised by tools.func.{name})", *([last] if last else []), **det)
        return Outcome.warn("started and exited but printed nothing for any help flag", *([last] if last else []), **det)

    return Test(f"tools.exe.{name}", "tools", f"tools/launch/{exe.parent.name}", f, quick=True,
                description=f"PE import scan + launch probe for {exe.name}")


# ----------------------------------------------------------------------------------------------
# functional tests
# ----------------------------------------------------------------------------------------------

FuncTest = Callable[[ToolCtx], Outcome]
FUNC_TESTS: List[Tuple[str, str, List[str], bool, bool, FuncTest]] = []  # (id, tool, media needs, quick, soft, fn)


def functest(tool: str, needs: Sequence[str] = (), quick: bool = False, soft: bool = False, id_: str = ""):
    def deco(fn: FuncTest):
        FUNC_TESTS.append((id_ or tool, tool, list(needs), quick, soft, fn))
        return fn
    return deco


def _judge(r: RunResult, outfile: Optional[Path] = None, ok_codes=(0,), must_match: Optional[str] = None,
           min_size: int = 1) -> Outcome:
    o = Outcome.from_run(r, ok_codes=ok_codes, must_match=must_match, outfile=outfile)
    if o.status == PASS and outfile is not None:
        size = outfile.stat().st_size
        if size < min_size:
            return Outcome.failed(f"output suspiciously small ({size} B)", r)
        o.message = f"{outfile.name}: {size} B"
    return o


def _ffmpeg_decode_check(ctx: ToolCtx, path: Path, kind: str = "v", fmt: Optional[str] = None) -> Optional[Outcome]:
    """Verify an encoder's output with the mabs ffmpeg (if we have it).  Returns None if ffmpeg
    is unavailable; otherwise a PASS/FAIL outcome."""
    ff = ctx.tool("ffmpeg")
    if not ff:
        return None
    args = ["-hide_banner", "-nostdin", "-loglevel", "error", "-stats"]
    if fmt:
        args += ["-f", fmt]
    args += ["-i", str(path), "-map", "0:" + kind, "-f", "null", "-"]
    r = ctx.run(ff, args, timeout=120)
    if r.returncode != 0:
        return Outcome.failed(f"ffmpeg could not decode the output ({describe_exit(r.returncode)}): {r.tail(3)}", r)
    m = re.findall(r"frame=\s*(\d+)", r.stderr)
    frames = int(m[-1]) if m else None
    if kind == "v" and frames is not None and frames < M.FRAMES // 2:
        return Outcome.failed(f"ffmpeg decoded only {frames} frames (expected ~{M.FRAMES})", r)
    return Outcome.passed(f"decoded back OK ({frames} frames)" if frames is not None else "decoded back OK", r)


def _combine(enc: Outcome, dec: Optional[Outcome]) -> Outcome:
    if enc.status != PASS or dec is None:
        return enc
    dec.runs = enc.runs + dec.runs
    dec.message = enc.message + "; " + dec.message
    return dec


# ---- video encoders --------------------------------------------------------------------------

@functest("x264", ["y4m"], quick=True)
def t_x264(ctx: ToolCtx) -> Outcome:
    out = ctx.out("x264.264")
    r = ctx.run(ctx.tool("x264"), ["--preset", "ultrafast", "--crf", "30", "-o", out, ctx.media["y4m"]])
    return _combine(_judge(r, out, min_size=500), _ffmpeg_decode_check(ctx, out, "v", "h264"))


@functest("x264", ["yuv10"], id_="x264_10bit")
def t_x264_10bit(ctx: ToolCtx) -> Outcome:
    out = ctx.out("x264_10.264")
    r = ctx.run(ctx.tool("x264"), ["--preset", "ultrafast", "--input-depth", "10", "--output-depth", "10",
                                   "--input-res", f"{M.W}x{M.H}", "--fps", str(M.FPS), "-o", out, ctx.media["yuv10"]])
    return _combine(_judge(r, out, min_size=500), _ffmpeg_decode_check(ctx, out, "v", "h264"))


@functest("x265", ["y4m"], quick=True)
def t_x265(ctx: ToolCtx) -> Outcome:
    out = ctx.out("x265.265")
    r = ctx.run(ctx.tool("x265"), ["--input", ctx.media["y4m"], "--preset", "ultrafast", "--crf", "30", "-o", out])
    return _combine(_judge(r, out, min_size=500), _ffmpeg_decode_check(ctx, out, "v", "hevc"))


@functest("x265", ["yuv10"], id_="x265_10bit")
def t_x265_10bit(ctx: ToolCtx) -> Outcome:
    out = ctx.out("x265_10.265")
    r = ctx.run(ctx.tool("x265"), ["--input", ctx.media["yuv10"], "--input-depth", "10", "--output-depth", "10",
                                   "--input-res", f"{M.W}x{M.H}", "--fps", str(M.FPS), "--preset", "ultrafast", "-o", out])
    return _combine(_judge(r, out, min_size=500), _ffmpeg_decode_check(ctx, out, "v", "hevc"))


@functest("SvtAv1EncApp", ["y4m"], quick=True)
def t_svtav1(ctx: ToolCtx) -> Outcome:
    out = ctx.out("svtav1.ivf")
    r = ctx.run(ctx.tool("SvtAv1EncApp"), ["-i", ctx.media["y4m"], "-b", out, "--preset", "12", "--crf", "40"], timeout=300)
    return _combine(_judge(r, out, min_size=300), _ffmpeg_decode_check(ctx, out, "v"))


@functest("SvtHevcEncApp", ["yuv"])
def t_svthevc(ctx: ToolCtx) -> Outcome:
    out = ctx.out("svthevc.265")
    r = ctx.run(ctx.tool("SvtHevcEncApp"), ["-i", ctx.media["yuv"], "-w", str(M.W), "-h", str(M.H), "-fps", str(M.FPS),
                                            "-encMode", "9", "-n", str(M.FRAMES), "-b", out], timeout=300)
    return _combine(_judge(r, out, min_size=300), _ffmpeg_decode_check(ctx, out, "v", "hevc"))


@functest("SvtVp9EncApp", ["yuv"])
def t_svtvp9(ctx: ToolCtx) -> Outcome:
    out = ctx.out("svtvp9.ivf")
    r = ctx.run(ctx.tool("SvtVp9EncApp"), ["-i", ctx.media["yuv"], "-w", str(M.W), "-h", str(M.H), "-fps", str(M.FPS),
                                           "-enc-mode", "9", "-n", str(M.FRAMES), "-b", out], timeout=300)
    return _combine(_judge(r, out, min_size=300), _ffmpeg_decode_check(ctx, out, "v"))


@functest("aomenc", ["y4m"], quick=True)
def t_aomenc(ctx: ToolCtx) -> Outcome:
    out = ctx.out("aom.ivf")
    r = ctx.run(ctx.tool("aomenc"), ["--ivf", "--cpu-used=8", "--limit=%d" % M.FRAMES, "--end-usage=q", "--cq-level=50",
                                     "-o", out, ctx.media["y4m"]], timeout=600)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("aomdec")
    if dec:
        y4m = ctx.out("aom_dec.y4m")
        r2 = ctx.run(dec, ["--rawvideo", "-o", y4m, out])
        o2 = _judge(r2, y4m, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; aomdec: {o2.message}"
        return o2
    return _combine(o, _ffmpeg_decode_check(ctx, out, "v"))


@functest("rav1e", ["y4m"], quick=True)
def t_rav1e(ctx: ToolCtx) -> Outcome:
    out = ctx.out("rav1e.ivf")
    r = ctx.run(ctx.tool("rav1e"), ["--speed", "10", "--quantizer", "200", "-o", out, ctx.media["y4m"]], timeout=300)
    return _combine(_judge(r, out, min_size=300), _ffmpeg_decode_check(ctx, out, "v"))


@functest("dav1d", ["ivf_av1"], quick=True)
def t_dav1d(ctx: ToolCtx) -> Outcome:
    out = ctx.out("dav1d.y4m")
    r = ctx.run(ctx.tool("dav1d"), ["-i", ctx.media["ivf_av1"], "-o", out])
    return _judge(r, out, min_size=M.W * M.H)


@functest("vpxenc", ["y4m"], quick=True)
def t_vpxenc(ctx: ToolCtx) -> Outcome:
    out = ctx.out("vpx.webm")
    r = ctx.run(ctx.tool("vpxenc"), ["--codec=vp9", "--good", "--cpu-used=8", "--limit=%d" % M.FRAMES, "-o", out, ctx.media["y4m"]], timeout=300)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("vpxdec")
    if dec:
        y4m = ctx.out("vpx_dec.y4m")
        r2 = ctx.run(dec, ["--i420", "-o", y4m, out])
        o2 = _judge(r2, y4m, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; vpxdec: {o2.message}"
        return o2
    return _combine(o, _ffmpeg_decode_check(ctx, out, "v"))


@functest("kvazaar", ["yuv"])
def t_kvazaar(ctx: ToolCtx) -> Outcome:
    out = ctx.out("kvazaar.265")
    r = ctx.run(ctx.tool("kvazaar"), ["-i", ctx.media["yuv"], "--input-res", f"{M.W}x{M.H}", "--input-fps", str(M.FPS),
                                      "--preset", "ultrafast", "-o", out], timeout=300)
    return _combine(_judge(r, out, min_size=300), _ffmpeg_decode_check(ctx, out, "v", "hevc"))


@functest("uvg266", ["yuv"])
def t_uvg266(ctx: ToolCtx) -> Outcome:
    out = ctx.out("uvg266.266")
    r = ctx.run(ctx.tool("uvg266"), ["-i", ctx.media["yuv"], "--input-res", f"{M.W}x{M.H}", "--input-fps", str(M.FPS),
                                     "--preset", "ultrafast", "-o", out], timeout=300)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("vvdecapp")
    if dec:
        y4m = ctx.out("uvg266_dec.yuv")
        r2 = ctx.run(dec, ["-b", out, "-o", y4m], timeout=300)
        o2 = _judge(r2, y4m, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; vvdecapp: {o2.message}"
        return o2
    return _combine(o, _ffmpeg_decode_check(ctx, out, "v", "vvc"))


@functest("vvencapp", ["y4m"])
def t_vvencapp(ctx: ToolCtx) -> Outcome:
    out = ctx.out("vvenc.266")
    r = ctx.run(ctx.tool("vvencapp"), ["-i", ctx.media["y4m"], "--preset", "faster", "-q", "40", "-o", out], timeout=600)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("vvdecapp")
    if dec:
        raw = ctx.out("vvenc_dec.yuv")
        r2 = ctx.run(dec, ["-b", out, "-o", raw], timeout=300)
        o2 = _judge(r2, raw, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; vvdecapp: {o2.message}"
        return o2
    return _combine(o, _ffmpeg_decode_check(ctx, out, "v", "vvc"))


@functest("vvencFFapp", ["y4m"])
def t_vvencffapp(ctx: ToolCtx) -> Outcome:
    out = ctx.out("vvencff.266")
    r = ctx.run(ctx.tool("vvencFFapp"), ["-i", ctx.media["y4m"], "--preset", "faster", "-q", "40", "-b", out], timeout=600)
    return _judge(r, out, min_size=300)


@functest("xeve_app", ["yuv"])
def t_xeve(ctx: ToolCtx) -> Outcome:
    out = ctx.out("xeve.evc")
    r = ctx.run(ctx.tool("xeve_app"), ["-i", ctx.media["yuv"], "-w", str(M.W), "-h", str(M.H), "-z", str(M.FPS),
                                       "--frames", str(M.FRAMES), "--preset", "fast", "-o", out], timeout=600)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("xevd_app")
    if dec:
        raw = ctx.out("xevd.yuv")
        r2 = ctx.run(dec, ["-i", out, "-o", raw], timeout=300)
        o2 = _judge(r2, raw, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; xevd_app: {o2.message}"
        return o2
    return o


@functest("xavs2", ["yuv"])
def t_xavs2(ctx: ToolCtx) -> Outcome:
    out = ctx.out("xavs2.avs")
    # xavs2 only understands "-p Name=Value" / "--Name=Value" style parameters
    r = ctx.run(ctx.tool("xavs2"), ["-p", f"InputFile={ctx.media['yuv']}", f"--SourceWidth={M.W}", f"--SourceHeight={M.H}",
                                    f"--fps={M.FPS}", f"--FramesToBeEncoded={M.FRAMES}", "--InputSampleBitDepth=8",
                                    "--SampleBitDepth=8", "--preset=0", "--thread_frames=1", "--thread_rows=1",
                                    "--initial_qp=32", f"--OutputFile={out}"], timeout=600)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("davs2")
    if dec:
        raw = ctx.out("davs2.yuv")
        r2 = ctx.run(dec, ["-i", out, "-o", raw], timeout=300)
        o2 = _judge(r2, raw, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; davs2: {o2.message}"
        return o2
    return o


@functest("oapv_app_enc", ["yuv422"])
def t_oapv(ctx: ToolCtx) -> Outcome:
    out = ctx.out("oapv.oapv")
    # APV profiles are 4:2:2 / 4:4:4 only -> feed yuv422p; 8-bit input is converted to 10-bit internally
    r = ctx.run(ctx.tool("oapv_app_enc"), ["-i", ctx.media["yuv422"], "-w", str(M.W), "-h", str(M.H), "-z", str(M.FPS),
                                           "-d", "8", "--input-csp", "2", "--max-au", str(M.FRAMES), "-o", out], timeout=300)
    o = _judge(r, out, min_size=300)
    if o.status != PASS:
        return o
    dec = ctx.tool("oapv_app_dec")
    if dec:
        raw = ctx.out("oapv_dec.yuv")
        r2 = ctx.run(dec, ["-i", out, "-o", raw], timeout=300)
        o2 = _judge(r2, raw, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; oapv_app_dec: {o2.message}"
        return o2
    return o


@functest("xvid_encraw", ["yuv"])
def t_xvid(ctx: ToolCtx) -> Outcome:
    out = ctx.out("xvid.m4v")
    r = ctx.run(ctx.tool("xvid_encraw"), ["-i", ctx.media["yuv"], "-type", "0", "-w", str(M.W), "-h", str(M.H),
                                          "-framerate", str(M.FPS), "-frames", str(M.FRAMES), "-o", out])
    return _combine(_judge(r, out, min_size=300), _ffmpeg_decode_check(ctx, out, "v", "m4v"))


@functest("xvcenc", ["yuv"], soft=True)
def t_xvc(ctx: ToolCtx) -> Outcome:
    out = ctx.out("xvc.xvc")
    r = ctx.run(ctx.tool("xvcenc"), ["-input-file", ctx.media["yuv"], "-input-width", str(M.W), "-input-height", str(M.H),
                                     "-speed-mode", "2", "-max-pictures", "10", "-output-file", out], timeout=600)
    o = _judge(r, out, min_size=100)
    if o.status != PASS:
        return o
    dec = ctx.tool("xvcdec")
    if dec:
        raw = ctx.out("xvc_dec.yuv")
        r2 = ctx.run(dec, ["-bitstream-file", out, "-output-file", raw], timeout=300)
        o2 = _judge(r2, raw, min_size=M.W * M.H)
        o2.runs.insert(0, r)
        o2.message = f"{o.message}; xvcdec: {o2.message}"
        return o2
    return o


@functest("dec265", ["hevc"], quick=True)
def t_dec265(ctx: ToolCtx) -> Outcome:
    out = ctx.out("dec265.yuv")
    r = ctx.run(ctx.tool("dec265"), ["-q", "-o", out, ctx.media["hevc"]])
    return _judge(r, out, min_size=M.W * M.H)


@functest("uavs3dec", [], soft=True)
def t_uavs3dec(ctx: ToolCtx) -> Outcome:
    # No AVS3 bitstream available; make sure the decoder at least parses its command line.
    # uavs3dec exits with -1 after printing its help text; the exit code is meaningless here.
    r = ctx.run(ctx.tool("uavs3dec"), ["-h"])
    if r.exc or r.timed_out or is_crash(r.returncode):
        return Outcome.from_run(r)
    if re.search(r"--input|--output|Arguments", r.output, re.I):
        return Outcome.passed(f"help text printed (exit {describe_exit(r.returncode)}); no AVS3 sample to decode", r)
    return Outcome.warn(f"no help text (exit {describe_exit(r.returncode)})", r)


@functest("ffmsindex", ["mp4"], quick=True)
def t_ffmsindex(ctx: ToolCtx) -> Outcome:
    src = ctx.work / "ffms_src.mp4"
    shutil.copy(ctx.media["mp4"], src)
    out = ctx.out("ffms_src.mp4.ffindex")
    r = ctx.run(ctx.tool("ffmsindex"), ["-f", src, out])
    return _judge(r, out, min_size=100)


# ---- analysis / muxing -----------------------------------------------------------------------

@functest("MP4Box", ["h264", "aac"], quick=True)
def t_mp4box(ctx: ToolCtx) -> Outcome:
    out = ctx.out("mp4box.mp4")
    r = ctx.run(ctx.tool("MP4Box"), ["-add", f"{ctx.media['h264']}:fps={M.FPS}", "-add", ctx.media["aac"], "-new", out])
    o = _judge(r, out, min_size=500)
    if o.status != PASS:
        return o
    r2 = ctx.run(ctx.tool("MP4Box"), ["-info", out])
    o2 = Outcome.from_run(r2, must_match=r"Track #\s*1|# Track|AVC|H264")
    o2.runs.insert(0, r)
    o2.message = o.message + "; -info OK"
    return _combine(o2, _ffmpeg_decode_check(ctx, out, "v"))


@functest("gpac", ["mp4"])
def t_gpac(ctx: ToolCtx) -> Outcome:
    out = ctx.out("gpac_out.mp4")
    r = ctx.run(ctx.tool("gpac"), ["-i", ctx.media["mp4"], "-o", out])
    return _judge(r, out, min_size=500)


@functest("mediainfo", ["mkv"], quick=True)
def t_mediainfo(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("mediainfo"), ["--Output=JSON", ctx.media["mkv"]])
    if r.returncode != 0:
        return Outcome.from_run(r)
    try:
        j = json.loads(r.stdout)
        tracks = j["media"]["track"]
    except Exception as e:
        return Outcome.failed(f"invalid JSON output: {e}", r)
    kinds = [t.get("@type") for t in tracks]
    if "Video" not in kinds or kinds.count("Audio") < 2:
        return Outcome.failed(f"expected 1 video + 2 audio tracks, got {kinds}", r)
    return Outcome.passed(f"tracks: {kinds}", r)


@functest("mediainfo", ["mp4"], id_="mediainfo_text")
def t_mediainfo_text(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("mediainfo"), ["--Full", ctx.media["mp4"]])
    return Outcome.from_run(r, must_match=r"Format\s*:\s*AVC|Format\s*:\s*MPEG-4")


@functest("bmxtranswrap", ["mxf"])
def t_bmxtranswrap(ctx: ToolCtx) -> Outcome:
    out = ctx.out("bmx_out.mxf")
    r = ctx.run(ctx.tool("bmxtranswrap"), ["-t", "op1a", "-o", out, ctx.media["mxf"]])
    return _judge(r, out, min_size=500)


@functest("mxf2raw", ["mxf"])
def t_mxf2raw(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("mxf2raw"), ["--info", ctx.media["mxf"]])
    return Outcome.from_run(r, must_match=r"MXF|Track|Essence")


@functest("raw2bmx", ["mxf"], soft=True)
def t_raw2bmx(ctx: ToolCtx) -> Outcome:
    # Extract mpeg2 essence with mxf2raw then rewrap with raw2bmx.
    ex = ctx.tool("mxf2raw")
    if not ex:
        return Outcome.skip("mxf2raw not available for essence extraction")
    prefix = ctx.work / "raw2bmx_ess"
    r1 = ctx.run(ex, ["--ess-out", str(prefix), ctx.media["mxf"]])
    ess = sorted(ctx.work.glob("raw2bmx_ess*"))
    ess = [p for p in ess if p.suffix.lower() in (".m2v", ".mpg", ".mpeg", ".raw")] or ess
    if r1.returncode != 0 or not ess:
        return Outcome.from_run(r1, must_match=None)
    out = ctx.out("raw2bmx.mxf")
    r = ctx.run(ctx.tool("raw2bmx"), ["-t", "op1a", "-o", out, "--mpeg2lg_422p_hl_1080i", ess[0]])
    if r.returncode != 0:
        r = ctx.run(ctx.tool("raw2bmx"), ["-t", "op1a", "-o", out, "--mpeg2lg", ess[0]])
    o = _judge(r, out, min_size=500)
    o.runs.insert(0, r1)
    return o


@functest("h264dump", ["h264"])
def t_h264dump(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("h264dump"), [ctx.media["h264"]])
    return Outcome.from_run(r, must_match=r"SPS|PPS|slice|nal", ok_codes=(0, 1))


@functest("movdump", ["mp4"])
def t_movdump(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("movdump"), [ctx.media["mp4"]])
    return Outcome.from_run(r, must_match=r"moov|mdat|ftyp", ok_codes=(0, 1))


@functest("dovi_tool", ["hevc"], quick=True)
def t_dovi_tool(ctx: ToolCtx) -> Outcome:
    out = ctx.out("dovi_rpu.bin")
    r = ctx.run(ctx.tool("dovi_tool"), ["extract-rpu", ctx.media["hevc"], "-o", out])
    # A stream without Dolby Vision RPUs is a legitimate "nothing to do" - the tool must not crash.
    if r.exc or r.timed_out or is_crash(r.returncode):
        return Outcome.from_run(r)
    return Outcome.passed(f"ran on a non-DV stream (exit {r.returncode})", r)


@functest("hdr10plus_tool", ["hevc"], quick=True)
def t_hdr10plus_tool(ctx: ToolCtx) -> Outcome:
    out = ctx.out("hdr10plus.json")
    r = ctx.run(ctx.tool("hdr10plus_tool"), ["extract", ctx.media["hevc"], "-o", out])
    if r.exc or r.timed_out or is_crash(r.returncode):
        return Outcome.from_run(r)
    return Outcome.passed(f"ran on a non-HDR10+ stream (exit {r.returncode})", r)


@functest("vmaf", ["y4m"], quick=True)
def t_vmaf(ctx: ToolCtx) -> Outcome:
    out = ctx.out("vmaf.json")
    r = ctx.run(ctx.tool("vmaf"), ["-r", ctx.media["y4m"], "-d", ctx.media["y4m"], "--json", "-o", out], timeout=300)
    o = _judge(r, out, min_size=50)
    if o.status != PASS:
        return o
    try:
        j = json.loads(out.read_text(encoding="utf-8"))
        score = j["pooled_metrics"]["vmaf"]["mean"]
    except Exception as e:
        return Outcome.failed(f"could not read vmaf score: {e}", r)
    if score < 95:
        return Outcome.failed(f"identical inputs scored vmaf={score}", r)
    return Outcome.passed(f"vmaf(identical)={score:.2f} (built-in model found)", r)


def _vs_hint(ctx: ToolCtx) -> str:
    """Explain how VapourSynth was (not) set up for this run - av1an needs VSScript at startup."""
    vs = ctx.vs
    if not vs or not vs.vsscript:
        return ("VapourSynth was not found (looked at --vapoursynth, $VSSCRIPT_PATH, <root>\\vapoursynth, "
                "Hybrid's install, PATH). Point --vapoursynth at a folder containing vsscript.dll "
                "(e.g. C:\\Program Files\\Hybrid\\64bit\\Vapoursynth\\Lib\\site-packages\\vapoursynth). "
                "Not a mabs build defect.")
    lines = [f"VSSCRIPT_PATH={vs.vsscript} ({vs.source}); PATH extras: " + os.pathsep.join(str(d) for d in vs.dirs)]
    if vs.python_dll:
        lines.append(f"python DLL: {vs.python_dll}")
    elif IS_WINDOWS:
        lines.append("python3xx.dll was NOT found next to the VapourSynth DLLs or in Hybrid's folder - vsscript.dll "
                     "-> libvapoursynth.dll -> python3xx.dll, so LoadLibrary(vsscript.dll) fails and av1an reports "
                     "'VSScript API not available'. Point --vapoursynth at the complete portable VapourSynth tree "
                     "(the one that contains python3xx.dll) or copy python3xx.dll + its python3xx.zip/DLLs next to vsscript.dll.")
    lines += vs.notes
    return "\n".join(lines)


VS_BLANK_VPY = (
    "import vapoursynth as vs\n"
    "core = vs.core\n"
    "clip = core.std.BlankClip(width={w}, height={h}, length={n}, format=vs.YUV420P8, fpsnum=30, fpsden=1, color=[81, 90, 240])\n"
    "clip.set_output()\n")


def write_vs_script(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(VS_BLANK_VPY.format(w=M.W, h=M.H, n=M.FRAMES), encoding="utf-8")
    return path


@functest("vspipe", [], quick=True, soft=True)
def t_vspipe(ctx: ToolCtx) -> Outcome:
    """Not a mabs tool: only present when a (portable) VapourSynth was found. Proves the VapourSynth
    DLL stack loads with the PATH we hand to av1an / ffmpeg's vapoursynth demuxer, and that its
    embedded Python can import the vapoursynth module (renders a BlankClip script to y4m)."""
    r = ctx.run(ctx.tool("vspipe"), ["--version"], extra_dirs=ctx.vs_dirs(), env_extra=ctx.vs_env())
    o = Outcome.from_run(r, must_match=r"VapourSynth")
    if o.status != PASS:
        o.message += f": {r.tail(3)}\n" + _vs_hint(ctx)
        return o
    vpy = write_vs_script(ctx.work / "vs_blank.vpy")
    out = ctx.out("vspipe_out.y4m")
    r2 = ctx.run(ctx.tool("vspipe"), ["-c", "y4m", vpy, out], extra_dirs=ctx.vs_dirs(), env_extra=ctx.vs_env(), timeout=120)
    if r2.returncode != 0 or not out.exists() or out.stat().st_size < 1000:
        return Outcome.warn(f"vspipe --version works but it cannot run a BlankClip script ({describe_exit(r2.returncode)}): "
                            f"{r2.tail(4)}\nUsually the embedded Python cannot import the vapoursynth module from this location "
                            f"(python3xx.zip / Lib / vapoursynth.pyd not next to python3xx.dll).\n" + _vs_hint(ctx), r, r2)
    chk = _ffmpeg_decode_check(ctx, out)
    if chk is not None and chk.status != PASS:
        chk.runs = [r, r2] + chk.runs
        chk.message = "vspipe rendered y4m but ffmpeg could not decode it: " + chk.message
        return chk
    ver = re.search(r"Core (R\d+)|VapourSynth\s+(R\d+)", r.stdout + r.stderr)
    ver = (ver.group(1) or ver.group(2)) if ver else "?"
    return Outcome.passed(f"VapourSynth {ver}: BlankClip script rendered to y4m "
                          f"({out.stat().st_size} B, verified with ffmpeg)", r, r2)


@functest("av1an", ["mkv"], soft=True)
def t_av1an(ctx: ToolCtx) -> Outcome:
    if ctx.quick:
        return Outcome.skip("skipped in --quick (slow)")
    out = ctx.out("av1an_out.mkv")
    tmp = ctx.work / "av1an_tmp"
    shutil.rmtree(tmp, ignore_errors=True)
    r = ctx.run(ctx.tool("av1an"), ["-i", ctx.media["mp4"], "-o", out, "-e", "x264", "-v", "--preset ultrafast --crf 30",
                                    "--workers", "1", "--temp", tmp, "--split-method", "none", "-c", "mkvmerge" if ctx.tool("mkvmerge") else "ffmpeg",
                                    "--pix-format", "yuv420p", "-y"],
                timeout=900, extra_dirs=ctx.all_bin_dirs() + ctx.vs_dirs(), env_extra=ctx.vs_env())
    if "VSScript API not available" in r.output:
        return Outcome.warn("av1an aborted at startup: 'VSScript API not available' - this av1an build loads "
                            "VapourSynth's VSScript DLL unconditionally (even for the ffmpeg chunk method).\n" + _vs_hint(ctx), r)
    return _judge(r, out, min_size=500)


@functest("srt-live-transmit", [], soft=True)
def t_srt_live(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("srt-live-transmit"), ["-version"])
    return Outcome.from_run(r, ok_codes=(0, 1), must_match=r"srt|SRT")


# ---- audio ------------------------------------------------------------------------------------

@functest("flac", ["wav"], quick=True)
def t_flac(ctx: ToolCtx) -> Outcome:
    out = ctx.out("flac.flac")
    r = ctx.run(ctx.tool("flac"), ["-f", "-s", "--best", "-o", out, ctx.media["wav"]])
    o = _judge(r, out, min_size=1000)
    if o.status != PASS:
        return o
    dec = ctx.out("flac_dec.wav")
    r2 = ctx.run(ctx.tool("flac"), ["-f", "-s", "-d", "-o", dec, out])
    o2 = _judge(r2, dec, min_size=1000)
    if o2.status == PASS:
        a, b = ctx.media["wav"].stat().st_size, dec.stat().st_size
        if abs(a - b) > 4096:
            return Outcome.failed(f"decoded size {b} differs from original {a}", r, r2)
        o2.message = f"{o.message}; decoded back losslessly ({b} B)"
    o2.runs.insert(0, r)
    return o2


@functest("metaflac", ["flac"], quick=True)
def t_metaflac(ctx: ToolCtx) -> Outcome:
    src = ctx.work / "metaflac.flac"
    shutil.copy(ctx.media["flac"], src)
    r = ctx.run(ctx.tool("metaflac"), ["--set-tag=TITLE=mabs", src])
    if r.returncode != 0:
        return Outcome.from_run(r)
    r2 = ctx.run(ctx.tool("metaflac"), ["--show-tag=TITLE", "--show-md5sum", src])
    o = Outcome.from_run(r2, must_match=r"TITLE=mabs")
    o.runs.insert(0, r)
    return o


@functest("lame", ["wav"], quick=True)
def t_lame(ctx: ToolCtx) -> Outcome:
    out = ctx.out("lame.mp3")
    r = ctx.run(ctx.tool("lame"), ["--quiet", "-V", "4", ctx.media["wav"], out])
    o = _judge(r, out, min_size=1000)
    if o.status != PASS:
        return o
    dec = ctx.out("lame_dec.wav")
    r2 = ctx.run(ctx.tool("lame"), ["--quiet", "--decode", out, dec])
    o2 = _judge(r2, dec, min_size=1000)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; decode: {o2.message}"
    return o2


@functest("opusenc", ["wav"], quick=True)
def t_opus(ctx: ToolCtx) -> Outcome:
    out = ctx.out("opusenc.opus")
    r = ctx.run(ctx.tool("opusenc"), ["--quiet", "--bitrate", "64", ctx.media["wav"], out])
    o = _judge(r, out, min_size=1000)
    if o.status != PASS:
        return o
    msgs = [o.message]
    if ctx.tool("opusinfo"):
        r3 = ctx.run(ctx.tool("opusinfo"), [out])
        if r3.returncode != 0 or "Opus stream" not in r3.output and "opus" not in r3.output.lower():
            return Outcome.failed("opusinfo did not recognise the file", r, r3)
        msgs.append("opusinfo OK")
    if ctx.tool("opusdec"):
        dec = ctx.out("opusdec.wav")
        r2 = ctx.run(ctx.tool("opusdec"), ["--quiet", out, dec])
        o2 = _judge(r2, dec, min_size=1000)
        if o2.status != PASS:
            o2.runs.insert(0, r)
            return o2
        msgs.append(f"opusdec {o2.message}")
    return Outcome.passed("; ".join(msgs), r)


@functest("oggenc", ["wav"], quick=True)
def t_oggenc(ctx: ToolCtx) -> Outcome:
    out = ctx.out("oggenc.ogg")
    r = ctx.run(ctx.tool("oggenc"), ["-Q", "-q", "3", "-o", out, ctx.media["wav"]])
    o = _judge(r, out, min_size=1000)
    if o.status != PASS or not ctx.tool("oggdec"):
        return o
    dec = ctx.out("oggdec.wav")
    r2 = ctx.run(ctx.tool("oggdec"), ["-Q", "-o", dec, out])
    o2 = _judge(r2, dec, min_size=1000)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; oggdec: {o2.message}"
    return o2


@functest("fdkaac", ["wav"], quick=True)
def t_fdkaac(ctx: ToolCtx) -> Outcome:
    out = ctx.out("fdkaac.m4a")
    r = ctx.run(ctx.tool("fdkaac"), ["-S", "-b", "96000", "-o", out, ctx.media["wav"]])
    return _combine(_judge(r, out, min_size=1000), _ffmpeg_decode_check(ctx, out, "a"))


@functest("faac", ["wav"])
def t_faac(ctx: ToolCtx) -> Outcome:
    out = ctx.out("faac.aac")
    r = ctx.run(ctx.tool("faac"), ["-q", "100", "-o", out, ctx.media["wav"]])
    o = _judge(r, out, min_size=1000)
    if o.status != PASS or not ctx.tool("faad"):
        return o
    dec = ctx.out("faad.wav")
    r2 = ctx.run(ctx.tool("faad"), ["-o", dec, out])
    o2 = _judge(r2, dec, min_size=1000)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; faad: {o2.message}"
    return o2


@functest("exhale", ["wav"])
def t_exhale(ctx: ToolCtx) -> Outcome:
    out = ctx.out("exhale.m4a")
    r = ctx.run(ctx.tool("exhale"), ["3", ctx.media["wav"], out])
    return _combine(_judge(r, out, min_size=500), _ffmpeg_decode_check(ctx, out, "a"))


@functest("speexenc", ["wav_mono16k"])
def t_speex(ctx: ToolCtx) -> Outcome:
    out = ctx.out("speex.spx")
    r = ctx.run(ctx.tool("speexenc"), ["--quiet", ctx.media["wav_mono16k"], out])
    o = _judge(r, out, min_size=500)
    if o.status != PASS or not ctx.tool("speexdec"):
        return o
    dec = ctx.out("speexdec.wav")
    r2 = ctx.run(ctx.tool("speexdec"), ["--quiet", out, dec])
    o2 = _judge(r2, dec, min_size=1000)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; speexdec: {o2.message}"
    return o2


@functest("shineenc", ["wav"])
def t_shine(ctx: ToolCtx) -> Outcome:
    out = ctx.out("shine.mp3")
    r = ctx.run(ctx.tool("shineenc"), ["-q", ctx.media["wav"], out])
    return _combine(_judge(r, out, min_size=1000), _ffmpeg_decode_check(ctx, out, "a"))


@functest("c2enc", ["raw_8k_mono"])
def t_codec2(ctx: ToolCtx) -> Outcome:
    out = ctx.out("codec2.c2")
    r = ctx.run(ctx.tool("c2enc"), ["3200", ctx.media["raw_8k_mono"], out])
    o = _judge(r, out, min_size=100)
    if o.status != PASS or not ctx.tool("c2dec"):
        return o
    dec = ctx.out("codec2_dec.raw")
    r2 = ctx.run(ctx.tool("c2dec"), ["3200", out, dec])
    o2 = _judge(r2, dec, min_size=8000)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; c2dec: {o2.message}"
    return o2


@functest("elc3", ["wav_mono48k"], soft=True)
def t_lc3(ctx: ToolCtx) -> Outcome:
    out = ctx.out("lc3.lc3")
    # elc3 has no default bitrate ("Bitrate: Invalid argument" without -b)
    r = ctx.run(ctx.tool("elc3"), ["-b", "64000", ctx.media["wav_mono48k"], out])
    o = _judge(r, out, min_size=100)
    if o.status != PASS or not ctx.tool("dlc3"):
        return o
    dec = ctx.out("lc3_dec.wav")
    r2 = ctx.run(ctx.tool("dlc3"), [out, dec])
    o2 = _judge(r2, dec, min_size=1000)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; dlc3: {o2.message}"
    return o2


@functest("ilbc_test", ["raw_8k_mono"], soft=True)
def t_ilbc(ctx: ToolCtx) -> Outcome:
    enc = ctx.out("ilbc.bit")
    dec = ctx.out("ilbc_dec.raw")
    r = ctx.run(ctx.tool("ilbc_test"), ["20", ctx.media["raw_8k_mono"], enc, dec])
    return _judge(r, dec, ok_codes=(0,), min_size=8000)


@functest("sox", ["wav"], quick=True)
def t_sox(ctx: ToolCtx) -> Outcome:
    out = ctx.out("sox.wav")
    r = ctx.run(ctx.tool("sox"), [ctx.media["wav"], "-r", "44100", out, "rate", "-v"])
    o = _judge(r, out, min_size=1000)
    if o.status != PASS:
        return o
    out2 = ctx.out("sox.flac")
    r2 = ctx.run(ctx.tool("sox"), [ctx.media["wav"], out2, "norm", "-3"])
    o2 = _judge(r2, out2, min_size=500)
    r3 = ctx.run(ctx.tool("sox"), ["--i", out])
    o3 = Outcome.from_run(r3, must_match=r"44100")
    for x in (o2, o3):
        if x.status != PASS:
            x.runs.insert(0, r)
            return x
    return Outcome.passed(f"rate conversion {o.message}; flac out {o2.message}; --i OK", r, r2, r3)


@functest("sox_ng", ["wav"])
def t_sox_ng(ctx: ToolCtx) -> Outcome:
    out = ctx.out("sox_ng.wav")
    r = ctx.run(ctx.tool("sox_ng"), [ctx.media["wav"], "-r", "44100", out, "rate", "-v"])
    return _judge(r, out, min_size=1000)


@functest("flite", [], quick=True)
def t_flite(ctx: ToolCtx) -> Outcome:
    out = ctx.out("flite.wav")
    r = ctx.run(ctx.tool("flite"), ["-t", "media autobuild suite test", "-o", out])
    return _judge(r, out, min_size=5000)


@functest("mpeghDecoder", [], soft=True)
def t_mpegh(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("mpeghDecoder"), ["-h"])
    return Outcome.from_run(r, ok_codes=(0, 1, 255), must_match=r"usage|input|mpeg")


# ---- images -----------------------------------------------------------------------------------

@functest("cjxl", ["png"], quick=True)
def t_jxl(ctx: ToolCtx) -> Outcome:
    out = ctx.out("cjxl.jxl")
    r = ctx.run(ctx.tool("cjxl"), [ctx.media["png"], out, "-e", "3", "-d", "1", "--quiet"])
    o = _judge(r, out, min_size=500)
    if o.status != PASS:
        return o
    msgs = [o.message]
    if ctx.tool("jxlinfo"):
        r3 = ctx.run(ctx.tool("jxlinfo"), [out])
        if r3.returncode != 0 or not re.search(rf"{M.W}\s*x\s*{M.H}", r3.output):
            return Outcome.failed("jxlinfo did not report the expected dimensions", r, r3)
        msgs.append("jxlinfo OK")
    if ctx.tool("djxl"):
        dec = ctx.out("djxl.png")
        r2 = ctx.run(ctx.tool("djxl"), [out, dec, "--quiet"])
        o2 = _judge(r2, dec, min_size=500)
        if o2.status != PASS:
            o2.runs.insert(0, r)
            return o2
        msgs.append(f"djxl {o2.message}")
    if ctx.tool("jxltran"):
        tr = ctx.out("jxltran.jxl")
        r4 = ctx.run(ctx.tool("jxltran"), [out, tr])
        if r4.returncode != 0 or not tr.exists():
            return Outcome.warn("jxltran failed", r, r4)
        msgs.append("jxltran OK")
    return Outcome.passed("; ".join(msgs), r)


@functest("cjpegli", ["png"], quick=True)
def t_jpegli(ctx: ToolCtx) -> Outcome:
    out = ctx.out("cjpegli.jpg")
    r = ctx.run(ctx.tool("cjpegli"), [ctx.media["png"], out, "-q", "85"])
    o = _judge(r, out, min_size=500)
    if o.status != PASS or not ctx.tool("djpegli"):
        return o
    dec = ctx.out("djpegli.png")
    r2 = ctx.run(ctx.tool("djpegli"), [out, dec])
    o2 = _judge(r2, dec, min_size=500)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; djpegli: {o2.message}"
    return o2


@functest("cwebp", ["png"], quick=True)
def t_webp(ctx: ToolCtx) -> Outcome:
    out = ctx.out("cwebp.webp")
    r = ctx.run(ctx.tool("cwebp"), ["-quiet", "-q", "80", ctx.media["png"], "-o", out])
    o = _judge(r, out, min_size=500)
    if o.status != PASS:
        return o
    msgs = [o.message]
    if ctx.tool("webpinfo"):
        r3 = ctx.run(ctx.tool("webpinfo"), [out])
        if r3.returncode != 0 or "RIFF" not in r3.output and "VP8" not in r3.output:
            return Outcome.failed("webpinfo did not recognise the file", r, r3)
        msgs.append("webpinfo OK")
    if ctx.tool("dwebp"):
        dec = ctx.out("dwebp.png")
        r2 = ctx.run(ctx.tool("dwebp"), ["-quiet", out, "-o", dec])
        o2 = _judge(r2, dec, min_size=500)
        if o2.status != PASS:
            o2.runs.insert(0, r)
            return o2
        msgs.append(f"dwebp {o2.message}")
    if ctx.tool("webpmux"):
        r4 = ctx.run(ctx.tool("webpmux"), ["-info", out])
        if r4.returncode != 0:
            return Outcome.failed("webpmux -info failed", r, r4)
        msgs.append("webpmux OK")
    return Outcome.passed("; ".join(msgs), r)


@functest("gif2webp", ["gif"])
def t_gif2webp(ctx: ToolCtx) -> Outcome:
    out = ctx.out("gif2webp.webp")
    r = ctx.run(ctx.tool("gif2webp"), ["-quiet", ctx.media["gif"], "-o", out])
    return _judge(r, out, min_size=200)


@functest("img2webp", ["png", "png2"])
def t_img2webp(ctx: ToolCtx) -> Outcome:
    out = ctx.out("img2webp.webp")
    r = ctx.run(ctx.tool("img2webp"), ["-loop", "0", "-d", "100", ctx.media["png"], ctx.media["png2"], "-o", out])
    return _judge(r, out, min_size=200)


@functest("avifenc", ["png"], quick=True)
def t_avif(ctx: ToolCtx) -> Outcome:
    out = ctx.out("avifenc.avif")
    r = ctx.run(ctx.tool("avifenc"), ["-s", "10", "-q", "50", ctx.media["png"], out], timeout=300)
    o = _judge(r, out, min_size=200)
    if o.status != PASS or not ctx.tool("avifdec"):
        return o
    dec = ctx.out("avifdec.png")
    r2 = ctx.run(ctx.tool("avifdec"), [out, dec])
    o2 = _judge(r2, dec, min_size=500)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; avifdec: {o2.message}"
    return o2


@functest("heif-enc", ["png"], quick=True)
def t_heif(ctx: ToolCtx) -> Outcome:
    out = ctx.out("heif-enc.heic")
    r = ctx.run(ctx.tool("heif-enc"), ["-q", "50", "-o", out, ctx.media["png"]], timeout=300)
    o = _judge(r, out, min_size=200)
    if o.status != PASS:
        return o
    msgs = [o.message]
    if ctx.tool("heif-info"):
        r3 = ctx.run(ctx.tool("heif-info"), [out])
        if r3.returncode != 0 or not re.search(rf"{M.W}\s*x\s*{M.H}", r3.output):
            return Outcome.failed("heif-info did not report the expected dimensions", r, r3)
        msgs.append("heif-info OK")
    if ctx.tool("heif-dec"):
        dec = ctx.out("heif-dec.png")
        r2 = ctx.run(ctx.tool("heif-dec"), [out, dec])
        o2 = _judge(r2, dec, min_size=500)
        if o2.status != PASS:
            o2.runs.insert(0, r)
            return o2
        msgs.append(f"heif-dec {o2.message}")
    return Outcome.passed("; ".join(msgs), r)


@functest("heif-enc", ["png"], id_="heif-enc_avif")
def t_heif_avif(ctx: ToolCtx) -> Outcome:
    out = ctx.out("heif-enc.avif")
    r = ctx.run(ctx.tool("heif-enc"), ["-A", "-q", "50", "-o", out, ctx.media["png"]], timeout=300)
    return _judge(r, out, min_size=200)


@functest("SvtJpegxsEncApp", ["yuv"])
def t_jpegxs(ctx: ToolCtx) -> Outcome:
    out = ctx.out("jpegxs.bin")
    r = ctx.run(ctx.tool("SvtJpegxsEncApp"), ["-i", ctx.media["yuv"], "-w", str(M.W), "-h", str(M.H), "--input-depth", "8",
                                              "--colour-format", "yuv420", "--bpp", "2", "-n", "5", "-b", out], timeout=300)
    o = _judge(r, out, min_size=500)
    if o.status != PASS or not ctx.tool("SvtJpegxsDecApp"):
        return o
    dec = ctx.out("jpegxs_dec.yuv")
    r2 = ctx.run(ctx.tool("SvtJpegxsDecApp"), ["-i", out, "-o", dec], timeout=300)
    o2 = _judge(r2, dec, min_size=M.W * M.H)
    o2.runs.insert(0, r)
    o2.message = f"{o.message}; dec: {o2.message}"
    return o2


@functest("tiffinfo", ["tif"], quick=True)
def t_tiff(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("tiffinfo"), [ctx.media["tif"]])
    o = Outcome.from_run(r, must_match=rf"Image Width:\s*{M.W}")
    if o.status != PASS:
        return o
    msgs = ["tiffinfo OK"]
    if ctx.tool("tiffcp"):
        out = ctx.out("tiffcp.tif")
        r2 = ctx.run(ctx.tool("tiffcp"), ["-c", "lzw", ctx.media["tif"], out])
        o2 = _judge(r2, out, min_size=500)
        if o2.status != PASS:
            return o2
        msgs.append(f"tiffcp lzw {o2.message}")
    if ctx.tool("tiff2pdf"):
        out = ctx.out("tiff2pdf.pdf")
        r3 = ctx.run(ctx.tool("tiff2pdf"), ["-o", out, ctx.media["tif"]])
        o3 = _judge(r3, out, min_size=500)
        if o3.status != PASS:
            return o3
        msgs.append(f"tiff2pdf {o3.message}")
    if ctx.tool("tiff2rgba"):
        out = ctx.out("tiff2rgba.tif")
        r4 = ctx.run(ctx.tool("tiff2rgba"), [ctx.media["tif"], out])
        o4 = _judge(r4, out, min_size=500)
        if o4.status != PASS:
            return o4
        msgs.append("tiff2rgba OK")
    return Outcome.passed("; ".join(msgs), r)


@functest("ppm2tiff", ["ppm"])
def t_ppm2tiff(ctx: ToolCtx) -> Outcome:
    out = ctx.out("ppm2tiff.tif")
    r = ctx.run(ctx.tool("ppm2tiff"), [ctx.media["ppm"], out])
    return _judge(r, out, min_size=500)


@functest("dssim", ["png", "png2"], quick=True)
def t_dssim(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("dssim"), [ctx.media["png"], ctx.media["png2"]])
    o = Outcome.from_run(r, must_match=r"^\s*\d+\.\d+")
    if o.status == PASS:
        o.message = "dssim=" + r.stdout.strip().split()[0]
    return o


@functest("gifski", ["frames"], quick=True)
def t_gifski(ctx: ToolCtx) -> Outcome:
    frames = sorted((ctx.media["frames"].parent).glob("frame*.png"))
    if not frames:
        return Outcome.skip("no frames generated")
    out = ctx.out("gifski.gif")
    r = ctx.run(ctx.tool("gifski"), ["--quiet", "--fps", "10", "-o", out] + frames, timeout=300)
    return _judge(r, out, min_size=500)


@functest("jpgicc", ["jpg"])
def t_lcms(ctx: ToolCtx) -> Outcome:
    out = ctx.out("jpgicc.jpg")
    r = ctx.run(ctx.tool("jpgicc"), ["-q", "85", ctx.media["jpg"], out])
    return _judge(r, out, min_size=500)


@functest("tesseract", ["png"], soft=True, quick=True)
def t_tesseract(ctx: ToolCtx) -> Outcome:
    exe = ctx.tool("tesseract")
    tess = exe.parent / "tessdata"
    args = []
    if tess.is_dir():
        args = ["--tessdata-dir", str(tess)]
    # draw text with ffmpeg if available, otherwise OCR the testsrc2 pattern (which has digits)
    img = ctx.media["png"]
    ff = ctx.tool("ffmpeg")
    txt_img = ctx.out("ocr.png")
    if ff:
        r0 = ctx.run(ff, ["-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-f", "lavfi",
                          "-i", "color=white:size=400x120", "-frames:v", "1",
                          "-vf", "drawtext=text='MABS 2026':fontsize=60:fontcolor=black:x=20:y=30", txt_img])
        if r0.returncode == 0 and txt_img.exists():
            img = txt_img
    r = ctx.run(exe, [img, "stdout", "-l", "eng"] + args, timeout=120)
    if r.returncode != 0:
        return Outcome.from_run(r)
    if img == txt_img and "MABS" not in r.stdout.upper():
        return Outcome.failed(f"OCR did not read 'MABS': {r.stdout.strip()[:80]!r}", r)
    return Outcome.passed(f"OCR output: {r.stdout.strip()[:60]!r}", r)


# ---- misc / global tools ---------------------------------------------------------------------

@functest("curl", [], quick=True, soft=True)
def t_curl(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("curl"), ["--version"])
    o = Outcome.from_run(r, must_match=r"Protocols:.*https")
    if o.status != PASS:
        return o
    feats = re.search(r"Features:(.*)", r.stdout)
    msg = "https protocol present"
    if feats:
        msg += "; features: " + feats.group(1).strip()[:120]
    if not ctx.network:
        return Outcome.passed(msg + " (network test disabled)", r)
    out = ctx.out("curl.html")
    r2 = ctx.run(ctx.tool("curl"), ["-sS", "-L", "--max-time", "30", "-o", out, "https://www.example.com/"], timeout=60)
    o2 = _judge(r2, out, min_size=100)
    if o2.status != PASS:
        o2.status = WARN
        o2.message = "(network) " + o2.message
        o2.runs.insert(0, r)
        return o2
    return Outcome.passed(msg + f"; TLS download OK ({out.stat().st_size} B)", r, r2)


@functest("jq", ["json"], quick=True)
def t_jq(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("jq"), ["-r", ".name", ctx.media["json"]])
    return Outcome.from_run(r, must_match=r"^mabs$")


@functest("rg", ["txt"], quick=True)
def t_rg(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("rg"), ["-n", "fox", ctx.media["txt"]])
    return Outcome.from_run(r, must_match=r"fox")


@functest("luajit", [], quick=True)
def t_luajit(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("luajit"), ["-e", "local ffi=require('ffi'); print('lua ok', 6*7, jit.version)"])
    return Outcome.from_run(r, must_match=r"lua ok\s+42")   # print() separates args with tabs


@functest("mujs", [], quick=True)
def t_mujs(ctx: ToolCtx) -> Outcome:
    js = ctx.work / "mujs_test.js"
    js.write_text("print('js ok ' + (6*7));\n", encoding="utf-8")
    r = ctx.run(ctx.tool("mujs"), [js])
    return Outcome.from_run(r, must_match=r"js ok 42")


@functest("xmllint", ["xml"], quick=True)
def t_xmllint(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("xmllint"), ["--noout", ctx.media["xml"]])
    o = Outcome.from_run(r)
    if o.status != PASS:
        return o
    r2 = ctx.run(ctx.tool("xmllint"), ["--xpath", "string(/root/item/@id)", ctx.media["xml"]])
    return Outcome.from_run(r2, must_match=r"^1$")


@functest("xmlcatalog", [])
def t_xmlcatalog(ctx: ToolCtx) -> Outcome:
    out = ctx.out("catalog.xml")
    r = ctx.run(ctx.tool("xmlcatalog"), ["--noout", "--create", out])
    r2 = ctx.run(ctx.tool("xmlcatalog"), ["--create"])
    return Outcome.from_run(r2, must_match=r"<catalog")


@functest("fc-list", [], quick=True)
def t_fontconfig(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("fc-list"), [], timeout=300)   # first run may build the font cache
    o = Outcome.from_run(r)
    if o.status != PASS:
        return o
    n = len([l for l in r.stdout.splitlines() if l.strip()])
    if n == 0:
        return Outcome.failed("fc-list found no fonts (fontconfig cannot see the Windows font dir?)", r)
    msgs = [f"{n} fonts listed"]
    if ctx.tool("fc-match"):
        r2 = ctx.run(ctx.tool("fc-match"), ["sans-serif"])
        if r2.returncode != 0 or not r2.stdout.strip():
            return Outcome.failed("fc-match sans-serif failed", r, r2)
        msgs.append("fc-match sans-serif -> " + r2.stdout.strip()[:60])
    return Outcome.passed("; ".join(msgs), r)


@functest("fribidi", [], quick=True)
def t_fribidi(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("fribidi"), ["--nopad"], stdin_data="abc \u05d0\u05d1\u05d2\n".encode("utf-8"))
    return Outcome.from_run(r, must_match=r"abc")


@functest("idn2", [], quick=True)
def t_idn2(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("idn2"), ["m\u00fcnchen.de"])
    return Outcome.from_run(r, must_match=r"xn--mnchen-3ya\.de")


@functest("psl", [], quick=True, soft=True)
def t_psl(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("psl"), ["--print-unreg-domain", "www.example.co.uk"])
    return Outcome.from_run(r, must_match=r"example\.co\.uk", ok_codes=(0, 1))


@functest("jo", [], quick=True)
def t_jo(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("jo"), ["name=mabs", "n=1"])
    return Outcome.from_run(r, must_match=r'"name":"mabs"')


@functest("uriparse", [])
def t_uriparse(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("uriparse"), ["https://example.com:8080/a/b?c=d#e"])
    return Outcome.from_run(r, must_match=r"example\.com", ok_codes=(0, 1))


@functest("glslc", ["vert"], quick=True)
def t_glslc(ctx: ToolCtx) -> Outcome:
    out = ctx.out("shader.spv")
    r = ctx.run(ctx.tool("glslc"), [ctx.media["vert"], "-o", out])
    o = _judge(r, out, min_size=20)
    if o.status == PASS:
        magic = out.read_bytes()[:4]
        if magic not in (b"\x03\x02\x23\x07", b"\x07\x23\x02\x03"):
            return Outcome.failed("output is not SPIR-V", r)
    return o


@functest("fxc", [], soft=True)
def t_fxc(ctx: ToolCtx) -> Outcome:
    hlsl = ctx.work / "shader.hlsl"
    hlsl.write_text("float4 main() : SV_Target { return float4(1,0,0,1); }\n", encoding="ascii")
    out = ctx.out("shader.cso")
    r = ctx.run(ctx.tool("fxc"), ["/nologo", "/T", "ps_5_0", "/E", "main", "/Fo", out, hlsl])
    return _judge(r, out, min_size=20)


@functest("minizip", ["txt"], quick=True)
def t_minizip(ctx: ToolCtx) -> Outcome:
    out = ctx.out("minizip.zip")
    src = ctx.work / "minizip_src.txt"
    shutil.copy(ctx.media["txt"], src)
    r = ctx.run(ctx.tool("minizip"), ["-o", out, src.name], cwd=ctx.work)
    o = _judge(r, out, min_size=50)
    if o.status != PASS or not ctx.tool("miniunzip"):
        return o
    import zipfile
    try:
        with zipfile.ZipFile(out) as z:
            names = z.namelist()
    except zipfile.BadZipFile as e:
        return Outcome.failed(f"python cannot read the zip: {e}", r)
    r2 = ctx.run(ctx.tool("miniunzip"), ["-l", out])
    o2 = Outcome.from_run(r2, must_match=re.escape(src.name))
    o2.runs.insert(0, r)
    o2.message = f"zip entries {names}; miniunzip -l OK"
    return o2


@functest("pngfix", ["png"], quick=True)
def t_pngfix(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("pngfix"), [ctx.media["png"]])
    return Outcome.from_run(r, ok_codes=(0,), must_match=r"OK|png")


@functest("png-fix-itxt", ["png"])
def t_pngfixitxt(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("png-fix-itxt"), [], stdin_data=ctx.media["png"].read_bytes())
    if r.exc or r.timed_out or is_crash(r.returncode):
        return Outcome.from_run(r)
    if r.stdout[1:4] != "PNG":   # byte 0 is 0x89 which does not survive utf-8 decoding
        return Outcome.failed("did not echo a PNG to stdout", r)
    return Outcome.passed(f"filtered PNG ({len(r.stdout)} chars)", r)


@functest("bd_info", [])
def t_bd_info(ctx: ToolCtx) -> Outcome:
    # No disc: build a minimal fake BDMV structure so libbluray/libaacs/libbdplus DLLs get loaded.
    bd = ctx.work / "fake_bd"
    (bd / "BDMV" / "PLAYLIST").mkdir(parents=True, exist_ok=True)
    (bd / "BDMV" / "STREAM").mkdir(parents=True, exist_ok=True)
    (bd / "BDMV" / "CLIPINF").mkdir(parents=True, exist_ok=True)
    r = ctx.run(ctx.tool("bd_info"), [bd], timeout=60)
    if r.exc or r.timed_out or is_crash(r.returncode):
        return Outcome.from_run(r)
    return Outcome.passed(f"libbluray loaded and handled an empty BDMV tree (exit {r.returncode})", r)


@functest("ristsender", [], soft=True)
def t_rist(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("ristsender"), ["-h"])
    return Outcome.from_run(r, ok_codes=(0, 1), must_match=r"rist|usage|input")


@functest("rtmpdump", [], soft=True)
def t_rtmpdump(ctx: ToolCtx) -> Outcome:
    r = ctx.run(ctx.tool("rtmpdump"), ["--help"])
    return Outcome.from_run(r, ok_codes=(0, 1), must_match=r"RTMPDump|rtmp")


# ----------------------------------------------------------------------------------------------

def build_tests(ctx: ToolCtx, exes: Sequence[Path], quick_only: bool = False) -> List[Test]:
    tests: List[Test] = [make_exe_test(ctx, e) for e in exes]
    for tid, tool, needs, quick, soft, fn in FUNC_TESTS:
        if quick_only and not quick:
            continue
        exe = ctx.tool(tool)
        if tool == "vspipe" and exe is None:
            continue                      # optional VapourSynth helper, not part of the mabs build

        def mk(fn=fn, exe=exe, needs=needs, tool=tool):
            def f() -> Outcome:
                if exe is None:
                    return Outcome.skip(f"{tool}{EXE} not found in this build")
                missing = [n for n in needs if not ctx.media.has(n)]
                if missing:
                    return Outcome.skip(f"required test media not generated: {missing}")
                return fn(ctx)
            return f
        tests.append(Test(f"tools.func.{tid}", "tools", "tools/functional", mk(), quick=quick, soft=soft,
                          description=f"functional test for {tool}"))
    return tests
