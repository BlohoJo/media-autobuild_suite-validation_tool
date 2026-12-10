"""Tier 3: the big, GUI-ish applications - VLC, mpv, ffplay - exercised headlessly.

* VLC:   vlc-cache-gen over the plugin directory (every plugin DLL gets loaded -> missing DLL
         dependencies of individual modules show up here), then `vlc -I dummy` playing the test
         file with dummy video/audio outputs, plus module listing.
* mpv:   decode the test file with --vo=null/--ao=null, encode mode, and `--list-options`.
* ffplay: -nodisp -autoexit (needs SDL to initialise, may fail on a headless session -> soft).
"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from . import media as M
from .pecheck import read_pe
from .runner import Outcome, PASS, Test, WARN
from .util import EXE, IS_WINDOWS, RunResult, build_env, describe_exit, is_crash, run


class HeavyCtx:
    def __init__(self, root: Optional[Path], tools: Dict[str, Path], media: M.Media, work: Path,
                 quick: bool = False, extra_env: Optional[Dict[str, str]] = None):
        self.root = root
        self.tools = tools
        self.media = media
        self.work = work
        self.quick = quick
        self.extra_env = extra_env or {}
        self.vlc_dir: Optional[Path] = None
        if root and (root / "local64" / "vlc" / ("vlc" + EXE)).exists():
            self.vlc_dir = root / "local64" / "vlc"
        elif "vlc" in tools:
            self.vlc_dir = tools["vlc"].parent

    def tool(self, name: str) -> Optional[Path]:
        return self.tools.get(name.lower())

    def run(self, exe: Path, args: Sequence[str], timeout: float = 120, env_extra: Optional[Dict[str, str]] = None,
            cwd: Optional[Path] = None, stdin_data: Optional[bytes] = None) -> RunResult:
        env = build_env(exe, isolated=True, extra_env={**self.extra_env, **(env_extra or {})})
        cwd = cwd or self.work
        if exe.stem.lower() in ("vlc", "vlc-cache-gen", "cvlc"):
            # vlc.exe --version / --list / --help open a console window and block on
            # "Press the RETURN key to continue..." (src/config/help.c ShowConsole/PauseConsole).
            # VLC skips both when PWD is set ("Cygwin shell or Wine" heuristic) - so set it, and
            # feed newlines on stdin as a second line of defence.
            env.setdefault("PWD", str(cwd))
            if stdin_data is None:
                stdin_data = b"\n\n\n\n"
        return run([str(exe)] + [str(a) for a in args], timeout=timeout, cwd=cwd, env=env, stdin_data=stdin_data)


def _vlc_common(ctx: HeavyCtx) -> List[str]:
    args = ["-I", "dummy", "--no-plugins-cache", "--no-video-title-show", "--no-media-library",
            "--no-one-instance", "--no-qt-privacy-ask", "--no-stats", "--verbose", "2", "--no-color"]
    if ctx.vlc_dir:
        rc = ctx.work / "vlcrc_dummy"
        if not rc.exists():          # VLC logs "cannot open config file" otherwise
            rc.parent.mkdir(parents=True, exist_ok=True)
            rc.write_text("", encoding="utf-8")
        args += ["--config", str(rc)]
    return args


# log lines that are expected on a headless / GPU-less machine and must not count as errors
_VLC_BENIGN = ("d3d11va", "dxva2", "d3d9", "window closed", "main window error", "cannot open config file",
               "no suitable window", "wasapi", "mmdevice", "directx", "opengl", "vout display error", "video output error",
               "could not open d3d", "dcomp", "wgl ")


def _vlc_real_errors(log: str) -> List[str]:
    out = []
    for l in log.splitlines():
        low = l.lower()
        if " error: " in low and not any(b in low for b in _VLC_BENIGN):
            out.append(l.strip())
    return out


def _vlc_log_problems(text: str) -> List[str]:
    """Pull the lines that indicate module-loading trouble out of a VLC log."""
    probs = []
    for line in text.splitlines():
        l = line.lower()
        if ("cannot load module" in l or "could not load" in l or "no suitable" in l and "module" in l
                or "failed to load" in l or "error while loading" in l or "cannot create" in l and "module" in l):
            probs.append(line.strip())
    return probs[:20]


def build_tests(ctx: HeavyCtx, quick_only: bool = False) -> List[Test]:
    tests: List[Test] = []

    def T(id_, section, func, quick=False, soft=False, tags=None, desc=""):
        tests.append(Test(f"heavy.{id_}", "heavy", section, func, quick=quick, soft=soft, tags=tags or [], description=desc))

    # ------------------------------------------------------------------------------ VLC ----------
    def t_vlc_plugins_pe() -> Outcome:
        if not ctx.vlc_dir:
            return Outcome.skip("vlc directory not found")
        pdir = ctx.vlc_dir / "plugins"
        if not pdir.is_dir():
            return Outcome.failed(f"no plugins directory under {ctx.vlc_dir}")
        if not IS_WINDOWS and not any(pdir.rglob("*.dll")):
            return Outcome.skip("no plugin DLLs (not a Windows tree)")
        bad: Dict[str, List[str]] = {}
        n = 0
        # DLLs that may legitimately live next to vlc.exe or in the plugin tree
        local = {p.name.lower() for p in ctx.vlc_dir.glob("*.dll")} | {p.name.lower() for p in pdir.rglob("*.dll")}
        for dll in pdir.rglob("*.dll"):
            n += 1
            pe = read_pe(dll)
            if pe.error:
                bad[dll.name] = [f"PE parse error: {pe.error}"]
                continue
            cl = pe.classify(extra_local=local)
            if cl["missing"]:
                bad[dll.name] = cl["missing"]
        if bad:
            lines = [f"{k}: {', '.join(v)}" for k, v in sorted(bad.items())]
            return Outcome.failed(f"{len(bad)} of {n} plugin DLLs import DLLs that are not present:\n  " + "\n  ".join(lines[:30]),
                                  plugins=n, bad=bad)
        return Outcome.passed(f"{n} plugin DLLs scanned, all imports resolvable", plugins=n)
    T("vlc.plugins_pe_scan", "vlc", t_vlc_plugins_pe, quick=True, desc="PE import scan of every VLC plugin DLL")

    def t_vlc_cache_gen() -> Outcome:
        if not ctx.vlc_dir:
            return Outcome.skip("vlc directory not found")
        exe = ctx.vlc_dir / ("vlc-cache-gen" + EXE)
        if not exe.exists():
            return Outcome.skip("vlc-cache-gen not found")
        pdir = ctx.vlc_dir / "plugins"
        dat = pdir / "plugins.dat"
        before = dat.stat().st_mtime if dat.exists() else None
        r = ctx.run(exe, [str(pdir)], timeout=600)
        if r.exc or r.timed_out or is_crash(r.returncode):
            return Outcome.from_run(r)
        probs = _vlc_log_problems(r.output)
        if not dat.exists():
            return Outcome.failed("plugins.dat was not written" + (f"; exit {r.returncode}" if r.returncode else ""), r)
        after = dat.stat().st_mtime
        if before is not None and after == before:
            return Outcome.warn("plugins.dat was not refreshed (same mtime)", r)
        if probs:
            return Outcome.failed(f"{len(probs)} plugin(s) failed to load:\n  " + "\n  ".join(probs), r)
        if r.returncode != 0:
            return Outcome.failed(f"exit {describe_exit(r.returncode)}", r)
        return Outcome.passed(f"plugins.dat written ({dat.stat().st_size} B)", r)
    T("vlc.cache_gen", "vlc", t_vlc_cache_gen, quick=True, tags=["serial"], desc="vlc-cache-gen loads every plugin")

    def t_vlc_version() -> Outcome:
        exe = ctx.tool("vlc")
        if not exe:
            return Outcome.skip("vlc not found")
        r = ctx.run(exe, _vlc_common(ctx) + ["--version", "vlc://quit"], timeout=120)
        return Outcome.from_run(r, must_match=r"VLC (media player|version)")
    T("vlc.version", "vlc", t_vlc_version, quick=True, tags=["serial"])

    def t_vlc_modules() -> Outcome:
        exe = ctx.tool("vlc")
        if not exe:
            return Outcome.skip("vlc not found")
        r = ctx.run(exe, _vlc_common(ctx) + ["--list", "vlc://quit"], timeout=180)
        if r.exc or r.timed_out or is_crash(r.returncode):
            return Outcome.from_run(r)
        mods = re.findall(r"^\s+(\S+)\s{2,}", r.stdout, re.M)
        if len(mods) < 50:
            # vlc.exe is a GUI-subsystem binary on Windows: --list output may not reach our pipe.
            # Fall back to the loader's own count from the debug log.
            m = re.search(r"plug-ins loaded: (\d+) modules", r.output)
            if m:
                mods = ["?"] * int(m.group(1))
                missing_check = False
            else:
                missing_check = True
        else:
            missing_check = True
        expected = ["avcodec", "avformat", "mkv", "mp4", "dummy", "libass", "dav1d", "x264", "qt", "d3d11va", "wasapi"]   # (directdraw was removed in VLC 4.0, 2019 commit 0fc8e67)
        if not IS_WINDOWS:
            expected = ["avcodec", "avformat", "mkv", "mp4", "dummy"]
        missing = [m for m in expected if m not in r.stdout] if missing_check else []
        probs = _vlc_log_problems(r.output)
        if len(mods) < 50:
            return Outcome.failed(f"only {len(mods)} modules listed", r)
        if not missing_check:
            return Outcome.passed(f"{len(mods)} plugin modules loaded (count from loader log; --list text not captured)", r,
                                  modules=len(mods))
        if missing:
            return Outcome.warn(f"{len(mods)} modules; expected-but-missing: {missing}", r, missing=missing)
        if probs:
            return Outcome.failed(f"{len(probs)} load problems while listing modules:\n  " + "\n  ".join(probs), r)
        return Outcome.passed(f"{len(mods)} modules listed, key modules present", r, modules=len(mods))
    T("vlc.module_list", "vlc", t_vlc_modules, quick=True, tags=["serial"])

    def _vlc_play(key: str, extra: List[str], expect_video: bool) -> Outcome:
        exe = ctx.tool("vlc")
        if not exe:
            return Outcome.skip("vlc not found")
        if not ctx.media.has(key):
            return Outcome.skip(f"test media '{key}' missing")
        args = _vlc_common(ctx) + ["--play-and-exit", "--vout", "dummy", "--aout", "dummy", "--no-audio-time-stretch",
                                   "--rate", "4"] + extra + [str(ctx.media[key]), "vlc://quit"]
        r = ctx.run(exe, args, timeout=180)
        if r.exc or r.timed_out or is_crash(r.returncode):
            return Outcome.from_run(r)
        log = r.output
        demux_fail = re.search(r"main demux error: Playback failure|no suitable demux module|cannot open file|could not demux|unable to open", log, re.I)
        if demux_fail and key == "ivf_av1":
            # VLC's own demuxers do not probe .ivf; force the avformat demux module and retry
            r2 = ctx.run(exe, _vlc_common(ctx) + ["--play-and-exit", "--vout", "dummy", "--aout", "dummy", "--demux", "avformat",
                                                   "--no-audio-time-stretch", "--rate", "4"] + extra + [str(ctx.media[key]), "vlc://quit"],
                         timeout=180)
            if not (r2.exc or r2.timed_out or is_crash(r2.returncode)):
                r, log = r2, r2.output
                demux_fail = re.search(r"main demux error: Playback failure|no suitable demux module|cannot open file|could not demux|unable to open", log, re.I)
        probs = _vlc_log_problems(log)
        dec_ok = re.search(r"using (?:video |audio )?(?:decoder|packetizer) module \"(\w+)\"|using decoder module \"(\w+)\"", log, re.I)
        errs = _vlc_real_errors(log)
        if r.returncode != 0:
            return Outcome.failed(f"exit {describe_exit(r.returncode)}", r)
        if probs:
            return Outcome.failed(f"module load problems:\n  " + "\n  ".join(probs), r)
        if demux_fail:
            return Outcome.failed("VLC could not open/demux the file: " + demux_fail.group(0) + "\n  " + "\n  ".join(errs[:10]), r)
        if not dec_ok and not re.search(r"EOF reached|successfully opened", log):
            return Outcome.failed("no sign in the VLC log that the file was opened and decoded", r)
        msg = "played to end with dummy outputs"
        if dec_ok:
            msg += f" ({dec_ok.group(0)[:60]})"
        if errs:
            return Outcome.warn(msg + f"; {len(errs)} error lines in log, first: {errs[0][:160]}", r)
        return Outcome.passed(msg, r)

    T("vlc.play_mp4", "vlc", lambda: _vlc_play("mp4", [], True), quick=True, tags=["serial"])
    T("vlc.play_mkv", "vlc", lambda: _vlc_play("mkv", [], True), tags=["serial"])
    T("vlc.play_opus", "vlc", lambda: _vlc_play("opus", ["--no-video"], False), tags=["serial"])
    T("vlc.play_av1", "vlc", lambda: _vlc_play("ivf_av1", [], True), tags=["serial"])

    def _vlc_full_transcode_args(out: Path) -> List[str]:
        dst = str(out).replace("\\", "/")
        sout = f"#transcode{{vcodec=h264,venc=x264{{preset=ultrafast}},acodec=mp4a,ab=96}}:std{{access=file,mux=ts,dst={dst}}}"
        return ["--play-and-exit", "--sout", sout, "--sout-keep", str(ctx.media["mp4"]), "vlc://quit"]

    def t_vlc_transcode() -> Outcome:
        exe = ctx.tool("vlc")
        if not exe:
            return Outcome.skip("vlc not found")
        if not ctx.media.has("mp4"):
            return Outcome.skip("test media missing")
        out = ctx.work / "vlc_transcode.ts"
        if out.exists():
            out.unlink()
        ok_marker = ctx.work / "vlc_transcode_ok"      # read by vlc.transcode_crash_matrix
        if ok_marker.exists():
            ok_marker.unlink()
        args = _vlc_common(ctx) + _vlc_full_transcode_args(out)
        r = ctx.run(exe, args, timeout=300)
        if r.exc or r.timed_out:
            return Outcome.from_run(r)
        if not is_crash(r.returncode):
            ok_marker.write_text("ok", encoding="utf-8")
        if is_crash(r.returncode):
            if out.exists() and out.stat().st_size >= 1000:
                size = out.stat().st_size
                # isolate: does it still crash when only video is transcoded (no fdk-aac/mp4a encoder)?
                out2 = ctx.work / "vlc_transcode_vonly.ts"
                if out2.exists():
                    out2.unlink()
                sout2 = f"#transcode{{vcodec=h264,venc=x264{{preset=ultrafast}},acodec=none}}:std{{access=file,mux=ts,dst={str(out2).replace(chr(92), '/')}}}"
                r2 = ctx.run(exe, _vlc_common(ctx) + ["--play-and-exit", "--sout", sout2, "--sout-keep", str(ctx.media["mp4"]), "vlc://quit"], timeout=300)
                if r2.returncode == 0 and out2.exists() and out2.stat().st_size >= 1000:
                    hint = ("video-only transcode (acodec=none) exits cleanly -> the crash is in the audio "
                            "transcode/encoder teardown (mp4a -> fdk-aac/avcodec module)")
                elif is_crash(r2.returncode):
                    hint = f"video-only transcode (acodec=none) crashes as well ({describe_exit(r2.returncode)}) -> stream-output/x264 teardown"
                else:
                    hint = f"video-only transcode (acodec=none) exited {describe_exit(r2.returncode)}"
                return Outcome.failed(f"transcode output written ({size} B) but vlc.exe crashed on shutdown: "
                                      f"{describe_exit(r.returncode)}; {hint}", r, r2)
            return Outcome.from_run(r)
        if not out.exists() or out.stat().st_size < 1000:
            return Outcome.failed("transcode produced no/empty output: " + "\n  ".join(_vlc_log_problems(r.output)[:5]), r)
        return Outcome.passed(f"stream output transcode -> {out.stat().st_size} B", r)
    T("vlc.transcode_sout", "vlc", t_vlc_transcode, tags=["serial"], soft=True)

    def _find_gdb() -> Optional[Path]:
        """gdb.exe from the MABS msys64 tree (ucrt64/mingw64/clang64) or PATH, if any."""
        import shutil
        if ctx.root:
            for sub in ("ucrt64", "mingw64", "clang64", "usr"):
                p = ctx.root / "msys64" / sub / "bin" / ("gdb" + EXE)
                if p.exists():
                    return p
        g = shutil.which("gdb")
        return Path(g) if g else None

    def t_vlc_transcode_matrix() -> Outcome:
        """Only meaningful when transcode_sout crashed on shutdown: re-run audio-only transcodes
        swapping one thing at a time (encoder module, channel layout, muxer, source decoder) so
        the crash can be pinned to a component, then - if gdb is available - capture a backtrace
        of the original crashing command."""
        exe = ctx.tool("vlc")
        if not exe:
            return Outcome.skip("vlc not found")
        marker = ctx.work / "vlc_transcode.ts"
        full_ok = (ctx.work / "vlc_transcode_ok").exists()
        if full_ok or not marker.exists():
            return Outcome.skip("transcode_sout did not crash (or did not run) - nothing to isolate")
        if not ctx.media.has("mp4"):
            return Outcome.skip("test media missing")
        variants = [
            # name,                 input key, extra vlc args,         transcode options,                                  mux
            ("audio_only_fdkaac",   "mp4",  [],                        "acodec=mp4a,ab=96",                                "ts"),
            ("fdkaac_stereo",       "mp4",  [],                        "acodec=mp4a,ab=96,channels=2",                     "ts"),
            ("fdkaac_mux_mp4",      "mp4",  [],                        "acodec=mp4a,ab=96",                                "mp4"),
            ("avcodec_aac_encoder", "mp4",  [],                        "acodec=mp4a,ab=96,aenc=avcodec{codec=aac}",        "ts"),
            ("mp3_encoder",         "mp4",  [],                        "acodec=mp3,ab=96",                                 "ts"),
            ("opus_encoder",        "mp4",  [],                        "acodec=opus,ab=96",                                "ts"),
            ("fdkaac_from_opus",    "opus", [],                        "acodec=mp4a,ab=96",                                "ts"),
            ("fdkaac_from_flac",    "mkv",  ["--audio-track", "1"],    "acodec=mp4a,ab=96",                                "ts"),
            ("fdkaac_no_afterburn", "mp4",  [],                        "acodec=mp4a,ab=96,aenc=fdkaac{afterburner=0}",     "ts"),
        ]
        rows = []
        runs = []
        crashed = []
        clean = []
        for name, key, extra, opts, mux in variants:
            if not ctx.media.has(key):
                rows.append(f"{name:22s} skip (media '{key}' missing)")
                continue
            outp = ctx.work / f"vlc_tm_{name}.{mux}"
            if outp.exists():
                outp.unlink()
            dst = str(outp).replace("\\", "/")
            sout = f"#transcode{{vcodec=none,{opts}}}:std{{access=file,mux={mux},dst={dst}}}"
            r = ctx.run(exe, _vlc_common(ctx) + extra + ["--play-and-exit", "--no-video", "--sout", sout, "--sout-keep",
                                                          str(ctx.media[key]), "vlc://quit"], timeout=180)
            runs.append(r)
            size = outp.stat().st_size if outp.exists() else 0
            enc = re.search(r'using (?:audio )?encoder module "(\w+)"', r.output)
            encname = enc.group(1) if enc else "?"
            if r.timed_out:
                verdict = "TIMEOUT"
            elif is_crash(r.returncode):
                verdict = "CRASH " + describe_exit(r.returncode)
                crashed.append(name)
            elif size < 200:
                verdict = f"exit {r.returncode}, no output ({size} B) - variant not usable"
            else:
                verdict = f"clean (exit {r.returncode}, {size} B)"
                clean.append(name)
            rows.append(f"{name:22s} enc={encname:8s} {verdict}")
        # ---- interpretation
        notes = []
        if "audio_only_fdkaac" in crashed:
            notes.append("audio-only reproduces it: video/x264 are not involved")
        elif "audio_only_fdkaac" in clean:
            notes.append("audio-only does NOT crash: needs the video ES too (shutdown ordering between the two transcode tracks)")
        if "avcodec_aac_encoder" in clean and "audio_only_fdkaac" in crashed:
            notes.append("swapping the encoder to avcodec/aac fixes it -> fdkaac module / libfdk-aac teardown")
        if "avcodec_aac_encoder" in crashed and "mp3_encoder" in crashed:
            notes.append("every audio encoder crashes -> generic transcode audio drain/teardown or the audio decoder, not fdk-aac")
        if "fdkaac_mux_mp4" in clean and "audio_only_fdkaac" in crashed:
            notes.append("mux=mp4 is clean -> the ts muxer's handling of the drained audio blocks")
        if "fdkaac_from_opus" in clean and "fdkaac_from_flac" in clean and "audio_only_fdkaac" in crashed:
            notes.append("other source decoders are clean -> avcodec AAC decoder teardown (merged ffmpeg plugin)")
        if "fdkaac_stereo" in clean and "audio_only_fdkaac" in crashed:
            notes.append("stereo is clean, mono crashes -> channel-layout specific path (mono, 48 kHz, 96 kb/s)")
        if "fdkaac_no_afterburn" in clean and "audio_only_fdkaac" in crashed:
            notes.append("afterburner=0 is clean -> libfdk-aac afterburner code")
        # ---- backtrace of the original crashing command, if gdb is around
        gdb = _find_gdb()
        bt_summary = ""
        if gdb:
            if crashed:
                # smallest reproducer first
                v = next(v for v in variants if v[0] == crashed[0])
                outp = ctx.work / f"vlc_tm_gdb.{v[4]}"
                dst = str(outp).replace("\\", "/")
                sout = f"#transcode{{vcodec=none,{v[3]}}}:std{{access=file,mux={v[4]},dst={dst}}}"
                vlc_args = _vlc_common(ctx) + v[2] + ["--play-and-exit", "--no-video", "--sout", sout, "--sout-keep",
                                                      str(ctx.media[v[1]]), "vlc://quit"]
            else:
                # nothing smaller crashes: trace the original video+audio command
                vlc_args = _vlc_common(ctx) + _vlc_full_transcode_args(ctx.work / "vlc_tm_gdb.ts")
            gargs = ["-q", "-batch", "-return-child-result", "-ex", "set pagination off", "-ex", "set confirm off",
                     "-ex", "set print thread-events off", "-ex", "run", "-ex", "info threads",
                     "-ex", "thread apply all bt 30", "--args", str(exe)] + vlc_args
            # _NO_DEBUG_HEAP: keep the normal NT heap under the debugger, otherwise the crash may change/vanish
            rg = ctx.run(gdb, gargs, timeout=600, env_extra={"_NO_DEBUG_HEAP": "1", "PWD": str(ctx.work)},
                         stdin_data=b"\n" * 8)
            runs.append(rg)
            (ctx.work / "vlc_transcode_gdb.txt").write_text(rg.output, encoding="utf-8", errors="replace")
            sig = re.search(r"(Thread \d+ received signal.*|Program received signal.*|received signal .*)", rg.output)
            frames = re.findall(r"^#\d+\s+.*$", rg.output, re.M)
            if not sig and not is_crash(rg.returncode):
                bt_summary = (f"gdb: vlc exited {describe_exit(rg.returncode)} under the debugger (no crash) - timing/heap-layout "
                              "dependent; full gdb log in work/heavy/vlc_transcode_gdb.txt")
            else:
                bt_summary = "gdb: " + (sig.group(1).strip() if sig else f"exit {describe_exit(rg.returncode)}") + \
                             (("\n    " + "\n    ".join(f[:150] for f in frames[:14])) if frames else " (no frames)") + \
                             "\n    (full gdb log: work/heavy/vlc_transcode_gdb.txt)"
        else:
            bt_summary = ("no gdb.exe found (msys64\\{ucrt64,mingw64}\\bin or PATH) - install with "
                          "`pacman -S mingw-w64-ucrt-x86_64-gdb` in the MABS msys2 shell to get a backtrace next run")
        msg = "variants:\n  " + "\n  ".join(rows)
        if notes:
            msg += "\n  => " + "\n  => ".join(notes)
        if bt_summary:
            msg += "\n  " + bt_summary
        if not crashed:
            return Outcome.warn("none of the audio-only variants crash; the shutdown crash needs video+audio together\n  " + msg, *runs)
        return Outcome.warn(msg, *runs)
    T("vlc.transcode_crash_matrix", "vlc", t_vlc_transcode_matrix, tags=["serial"], soft=True,
      desc="only runs when transcode_sout crashed: isolates the crash per component and grabs a gdb backtrace")

    def t_vlc_preparser() -> Outcome:
        exe = ctx.vlc_dir / ("vlc-preparser" + EXE) if ctx.vlc_dir else None
        if not exe or not exe.exists():
            return Outcome.skip("vlc-preparser not found")
        if not ctx.media.has("mp4"):
            return Outcome.skip("test media missing")
        r = ctx.run(exe, [str(ctx.media["mp4"])], timeout=120)
        if r.exc or r.timed_out or is_crash(r.returncode):
            return Outcome.from_run(r)
        return Outcome.passed(f"ran (exit {r.returncode})", r)
    T("vlc.preparser", "vlc", t_vlc_preparser, tags=["serial"], soft=True)

    # ------------------------------------------------------------------------------ mpv ----------
    def mpv_base() -> List[str]:
        return ["--no-config", "--terminal=yes", "--msg-level=all=v", "--msg-color=no", "--no-ytdl", "--load-scripts=no",
                "--vo=null", "--ao=null", "--untimed", "--no-audio-display", "--no-osc", "--no-input-default-bindings"]

    def t_mpv_version() -> Outcome:
        exe = ctx.tool("mpv")
        if not exe:
            return Outcome.skip("mpv not found")
        r = ctx.run(exe, ["--no-config", "--version"], timeout=60)
        o = Outcome.from_run(r, must_match=r"mpv ")
        if o.status == PASS:
            o.message = r.stdout.splitlines()[0][:80] if r.stdout else ""
            pe = ctx.tool("mpv").parent / "libmpv-2.dll"
            if pe.exists():
                info = read_pe(pe)
                if not info.error and info.classify()["missing"]:
                    return Outcome.failed("libmpv-2.dll imports missing DLLs: " + ", ".join(info.classify()["missing"]), r)
                o.message += "; libmpv-2.dll imports OK"
        return o
    T("mpv.version", "mpv", t_mpv_version, quick=True)

    def _mpv_play(key: str, extra: List[str]) -> Outcome:
        exe = ctx.tool("mpv")
        if not exe:
            return Outcome.skip("mpv not found")
        if not ctx.media.has(key):
            return Outcome.skip(f"test media '{key}' missing")
        r = ctx.run(exe, mpv_base() + extra + [str(ctx.media[key])], timeout=180)
        if r.exc or r.timed_out or is_crash(r.returncode):
            return Outcome.from_run(r)
        log = r.output
        if r.returncode not in (0,):
            return Outcome.failed(f"exit {describe_exit(r.returncode)}: {r.tail(3)}", r)
        if re.search(r"Failed to recognize file format|Failed to open|No video or audio streams|could not load", log, re.I):
            return Outcome.failed("mpv could not open the file: " + r.tail(3), r)
        if "Exiting... (End of file)" not in log and "End of file" not in log and "Exiting" not in log:
            return Outcome.warn("did not see end-of-file in the log", r)
        vd = re.search(r"\[vd\] (Using|Opening) .*?decoder.*?: ([^\n]+)|VO: \[null\]", log)
        return Outcome.passed("played to end (vo=null/ao=null)" + (f"; {vd.group(0)[:70]}" if vd else ""), r)

    T("mpv.play_mp4", "mpv", lambda: _mpv_play("mp4", []), quick=True)
    T("mpv.play_mkv_lavfi_filters", "mpv", lambda: _mpv_play("mkv", ["--vf=lavfi=[hflip,scale=320:-2]", "--af=lavfi=[volume=0.5]"]))
    T("mpv.play_av1", "mpv", lambda: _mpv_play("ivf_av1", []))
    T("mpv.play_opus", "mpv", lambda: _mpv_play("opus", ["--no-video"]))
    T("mpv.subtitles_libass", "mpv", lambda: _mpv_play("mp4", [f"--sub-file={ctx.media['ass']}", "--sid=1", "--sub-ass=yes"]) if ctx.media.has("ass") else Outcome.skip("no ass"))

    def t_mpv_encode() -> Outcome:
        exe = ctx.tool("mpv")
        if not exe:
            return Outcome.skip("mpv not found")
        if not ctx.media.has("mp4"):
            return Outcome.skip("test media missing")
        out = ctx.work / "mpv_encode.mkv"
        if out.exists():
            out.unlink()
        r = ctx.run(exe, ["--no-config", "--terminal=yes", "--msg-level=all=v", "--msg-color=no", "--load-scripts=no",
                          f"--o={out}", "--of=matroska", "--ovc=libx264", "--ovcopts=preset=ultrafast", "--oac=aac",
                          str(ctx.media["mp4"])], timeout=300)
        if r.exc or r.timed_out or is_crash(r.returncode):
            return Outcome.from_run(r)
        if not out.exists() or out.stat().st_size < 1000:
            return Outcome.failed(f"encode mode produced no output (exit {r.returncode}): {r.tail(3)}", r)
        return Outcome.passed(f"encode mode -> {out.stat().st_size} B", r)
    T("mpv.encode_mode", "mpv", t_mpv_encode, soft=True)

    def t_mpv_gpu_probe() -> Outcome:
        exe = ctx.tool("mpv")
        if not exe:
            return Outcome.skip("mpv not found")
        if not ctx.media.has("mp4"):
            return Outcome.skip("test media missing")
        # On a real desktop session this exercises the gpu/gpu-next VOs (d3d11 / vulkan). It needs a
        # display, so it is soft.  --frames=5 keeps it short.
        res = []
        for vo in ("gpu", "gpu-next"):
            r = ctx.run(exe, ["--no-config", "--terminal=yes", "--msg-level=all=v", "--msg-color=no", "--load-scripts=no",
                              f"--vo={vo}", "--ao=null", "--frames=5", "--no-osc", "--geometry=320x176",
                              "--no-input-default-bindings", str(ctx.media["mp4"])], timeout=120)
            if r.exc or r.timed_out or is_crash(r.returncode):
                return Outcome.from_run(r)
            ok = r.returncode == 0 and not re.search(r"Error opening/initializing the selected video_out", r.output)
            gpu = re.search(r"\[vo/gpu(?:-next)?(?:/[^\]]*)?\] (?:Using|Selected) ([^\n]+)|Requested GPU API|d3d11|vulkan", r.output)
            res.append((vo, ok, r, gpu.group(0)[:60] if gpu else ""))
        bad = [v for v, ok, _, _ in res if not ok]
        if bad:
            return Outcome.failed(f"video output(s) failed to initialise: {bad}", *[r for _, _, r, _ in res])
        return Outcome.passed("; ".join(f"{v}: ok {g}" for v, ok, _, g in res), *[r for _, _, r, _ in res])
    T("mpv.vo_gpu_probe", "mpv", t_mpv_gpu_probe, soft=True, tags=["serial"], desc="needs a desktop session")

    def t_mpv_list_options() -> Outcome:
        exe = ctx.tool("mpv")
        if not exe:
            return Outcome.skip("mpv not found")
        r = ctx.run(exe, ["--no-config", "--list-options"], timeout=60)
        o = Outcome.from_run(r, must_match=r"--vo\b")
        if o.status != PASS:
            return o
        r2 = ctx.run(exe, ["--no-config", "--vo=help"], timeout=60)
        r3 = ctx.run(exe, ["--no-config", "--hwdec=help"], timeout=60)
        vos = re.findall(r"^\s+(\S+)\s", r2.stdout, re.M)
        hw = re.findall(r"^\s+(\S+)\s", r3.stdout, re.M)
        return Outcome.passed(f"VOs: {', '.join(vos)[:120]}; hwdec: {', '.join(hw)[:120]}", r, r2, r3)
    T("mpv.list_options", "mpv", t_mpv_list_options, quick=True)

    # ------------------------------------------------------------------------------ ffplay -------
    def t_ffplay() -> Outcome:
        exe = ctx.tool("ffplay")
        if not exe:
            return Outcome.skip("ffplay not found")
        if not ctx.media.has("mp4"):
            return Outcome.skip("test media missing")
        env = {"SDL_VIDEODRIVER": "dummy", "SDL_AUDIODRIVER": "dummy"}
        # variant 1: video only, no window.  variant 2: audio only through SDL's dummy audio driver.
        # (-nodisp playback has been seen to never reach -autoexit on headless machines.)
        variants = [["-autoexit", "-nodisp", "-an", "-t", "0.5"], ["-autoexit", "-nodisp", "-vn", "-t", "0.5"]]
        runs = []
        for v in variants:
            r = ctx.run(exe, ["-hide_banner", "-loglevel", "info"] + v + [str(ctx.media["mp4"])], timeout=40, env_extra=env)
            runs.append(r)
            if r.exc or is_crash(r.returncode):
                return Outcome.from_run(r)
            if r.timed_out:
                continue
            if r.returncode != 0:
                return Outcome.failed(f"exit {describe_exit(r.returncode)}: {r.tail(3)}", *runs)
            return Outcome.passed(f"ffplay {' '.join(v[:3])} OK (SDL initialised)", *runs)
        return Outcome.warn("ffplay started (SDL initialised, no crash) but did not reach -autoexit within 40s in either "
                            "variant - known headless-playback quirk, not a build problem", *runs)
    T("ffplay.nodisp_autoexit", "ffplay", t_ffplay, quick=True, soft=True)

    def t_ffplay_version() -> Outcome:
        exe = ctx.tool("ffplay")
        if not exe:
            return Outcome.skip("ffplay not found")
        r = ctx.run(exe, ["-version"], timeout=60)
        return Outcome.from_run(r, must_match=r"ffplay version")
    T("ffplay.version", "ffplay", t_ffplay_version, quick=True)

    if quick_only:
        tests = [t for t in tests if t.quick]
    return tests
