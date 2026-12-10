#!/usr/bin/env python3
"""mabs_test - test harness for binaries built by media-autobuild_suite.

Python 3.9+ standard library only.  See README.md.

    python mabs_test.py --root F:\\mabs --quick
    python mabs_test.py --root F:\\mabs --compare C:\\ffmpeg-gyan\\bin\\ffmpeg.exe
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from mabstest import __version__                                   # noqa: E402
from mabstest import media as M                                    # noqa: E402
from mabstest import report                                        # noqa: E402
from mabstest.ffinfo import probe                                  # noqa: E402
from mabstest.runner import FAIL, ERROR, PASS, Result, Runner, SKIP, Test, Outcome  # noqa: E402
from mabstest.util import EXE, IS_WINDOWS, find_vapoursynth, setup_console, which    # noqa: E402


def autodetect_root(explicit: Optional[str]) -> Optional[Path]:
    cands: List[Path] = []
    if explicit:
        cands.append(Path(explicit))
    env = os.environ.get("MABS_ROOT")
    if env:
        cands.append(Path(env))
    # script placed inside the suite dir, or next to it
    for p in (HERE, HERE.parent, HERE.parent.parent):
        cands.append(p)
    if IS_WINDOWS:
        cands += [Path(r"F:\mabs"), Path(r"C:\mabs"), Path(r"D:\mabs"), Path(r"E:\mabs")]
    for c in cands:
        if (c / "local64" / "bin-video").is_dir():
            return c.resolve()
    return cands[0].resolve() if explicit else None


def parse_args(argv: List[str]) -> argparse.Namespace:
    ap = argparse.ArgumentParser(prog="mabs_test", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--root", help=r"media-autobuild_suite directory (contains local64\). Autodetected if omitted.")
    ap.add_argument("--ffmpeg", help="ffmpeg binary to test (default: <root>/local64/bin-video/ffmpeg.exe)")
    ap.add_argument("--compare", metavar="FFMPEG", help="reference ffmpeg.exe (e.g. gyan.dev build) to run the same tests against")
    ap.add_argument("--quick", action="store_true", help="quick subset (~5 min) instead of everything (~20-40 min)")
    ap.add_argument("--tier", default="1,2,3", help="which tiers to run: 1=ffmpeg, 2=all other tools, 3=vlc/mpv/ffplay (default 1,2,3)")
    ap.add_argument("--jobs", type=int, default=0, help="parallel tests (default: min(4, cpu count))")
    ap.add_argument("--out", help="results directory (default: ./mabs_test_results_<timestamp>)")
    ap.add_argument("--only", metavar="REGEX", help="only run tests whose id matches this regex")
    ap.add_argument("--skip", metavar="REGEX", help="skip tests whose id matches this regex")
    ap.add_argument("--list", action="store_true", help="list test ids and exit (no tests run, media not generated)")
    ap.add_argument("--vapoursynth", metavar="DIR", help="folder containing vsscript.dll of a (portable) VapourSynth, "
                    "used for av1an/vspipe (default: $VSSCRIPT_PATH, <root>\\vapoursynth, Hybrid's bundled VapourSynth, PATH)")
    ap.add_argument("--no-network", action="store_true", help="disable tests that need internet access")
    ap.add_argument("--keep-work", action="store_true", help="keep all intermediate files (default: keep only media + logs)")
    ap.add_argument("--fail-fast", action="store_true", help="stop after first FAIL")
    ap.add_argument("--quiet", action="store_true", help="less progress output")
    ap.add_argument("--version", action="version", version=f"mabs_test {__version__}")
    return ap.parse_args(argv)


def find_tools(root: Optional[Path], ffmpeg: Optional[Path]) -> Dict[str, Path]:
    from mabstest.tier2_tools import discover
    tools: Dict[str, Path] = {}
    if root:
        for p in discover(root, include_vlc=True):
            tools.setdefault(p.stem.lower(), p)
    if ffmpeg:
        tools["ffmpeg"] = ffmpeg
        for n in ("ffprobe", "ffplay"):
            c = ffmpeg.parent / (n + ffmpeg.suffix)
            if c.exists():
                tools[n] = c
    return tools


def filter_tests(tests: List[Test], args: argparse.Namespace) -> List[Test]:
    if args.quick:
        tests = [t for t in tests if t.quick]
    if args.only:
        rx = re.compile(args.only, re.I)
        tests = [t for t in tests if rx.search(t.id)]
    if args.skip:
        rx = re.compile(args.skip, re.I)
        tests = [t for t in tests if not rx.search(t.id)]
    if args.no_network:
        tests = [t for t in tests if "network" not in t.tags]
    return tests


def main(argv: List[str]) -> int:
    setup_console()
    args = parse_args(argv)
    t_start = time.time()
    tiers = {int(x) for x in re.split(r"[,\s]+", args.tier.strip()) if x}

    root = autodetect_root(args.root)
    ffmpeg = Path(args.ffmpeg).resolve() if args.ffmpeg else None
    if not ffmpeg and root:
        c = root / "local64" / "bin-video" / ("ffmpeg" + EXE)
        if c.exists():
            ffmpeg = c
    if not ffmpeg:
        w = which("ffmpeg")
        if w and not root:
            ffmpeg = w
    if not ffmpeg or not ffmpeg.exists():
        print("ERROR: could not find ffmpeg to test. Use --root <mabs dir> or --ffmpeg <path>.", file=sys.stderr)
        return 2
    ffprobe = ffmpeg.parent / ("ffprobe" + ffmpeg.suffix)
    ffprobe_p: Optional[Path] = ffprobe if ffprobe.exists() else None
    reference = Path(args.compare).resolve() if args.compare else None
    if reference and not reference.exists():
        print(f"ERROR: --compare binary not found: {reference}", file=sys.stderr)
        return 2

    out = Path(args.out).resolve() if args.out else Path.cwd() / ("mabs_test_results_" + time.strftime("%Y%m%d_%H%M%S"))
    out.mkdir(parents=True, exist_ok=True)
    media_dir = out / "media"
    work = out / "work"
    for d in (media_dir, work / "ffmpeg", work / "reference", work / "tools", work / "heavy"):
        d.mkdir(parents=True, exist_ok=True)
    jobs = args.jobs or max(1, min(4, os.cpu_count() or 2))

    print(f"mabs_test {__version__}  (Python {sys.version.split()[0]} on {sys.platform})")
    print(f"  root      : {root or '-'}")
    print(f"  ffmpeg    : {ffmpeg}")
    print(f"  ffprobe   : {ffprobe_p or 'NOT FOUND'}")
    print(f"  reference : {reference or '-'}")
    vs = find_vapoursynth(args.vapoursynth, root)
    print(f"  vapoursynth: {vs.describe()}")
    for n in vs.notes:
        print(f"               {n}")
    print(f"  mode      : {'quick' if args.quick else 'full'}, tiers {sorted(tiers)}, {jobs} parallel jobs")
    print(f"  results   : {out}")
    print("")

    # Extra environment for plugin-ish things living inside the mabs tree.
    extra_env: Dict[str, str] = {}
    if root:
        frei0r = root / "local64" / "lib" / "frei0r-1"
        if frei0r.is_dir():
            extra_env["FREI0R_PATH"] = str(frei0r)
        ladspa = root / "local64" / "lib" / "ladspa"
        if ladspa.is_dir():
            extra_env["LADSPA_PATH"] = str(ladspa)
        lv2 = root / "local64" / "lib" / "lv2"
        if lv2.is_dir():
            extra_env["LV2_PATH"] = str(lv2)
        fonts = root / "local64" / "etc" / "fonts"
        if (fonts / "fonts.conf").exists():
            extra_env["FONTCONFIG_PATH"] = str(fonts)
            extra_env["FONTCONFIG_FILE"] = str(fonts / "fonts.conf")
        tess = root / "local64" / "bin-global" / "tessdata"
        if tess.is_dir():
            extra_env["TESSDATA_PREFIX"] = str(tess)
    extra_env["VLC_PLUGIN_PATH"] = ""

    # -------------------------------------------------------------------- probe ffmpeg(s) ----
    print("Probing ffmpeg capabilities ...", flush=True)
    info = probe(ffmpeg, deep=not args.list)
    if not info.version:
        print("ERROR: `ffmpeg -version` failed - nothing else can work. Output:", file=sys.stderr)
        r = info.raw.get("version")
        if r:
            print(r.tail(20), file=sys.stderr)
            print(f"exit: {r.returncode}  exc: {r.exc}", file=sys.stderr)
        return 2
    print(f"  {ffmpeg.name}: {info.version}; {len(info.encoders)} encoders, {len(info.decoders)} decoders, "
          f"{len(info.filters)} filters, {len(info.muxers)} muxers, {len(info.demuxers)} demuxers, "
          f"{len(info.protocols_in)}/{len(info.protocols_out)} protocols in/out, hwaccels: {', '.join(info.hwaccels) or '-'}")
    ref_info = None
    if reference:
        ref_info = probe(reference, deep=not args.list)
        print(f"  reference: {ref_info.version}; {len(ref_info.encoders)} encoders, {len(ref_info.decoders)} decoders, "
              f"{len(ref_info.filters)} filters")

    # -------------------------------------------------------------------- build test lists ---
    from mabstest.tier1_ffmpeg import FF, build_tests as build_ff_tests
    media = M.Media(media_dir)
    ff = FF(ffmpeg, ffprobe_p, info, media, work / "ffmpeg", extra_env=extra_env, label="ffmpeg", vs=vs)
    gen_tests = M.generate(media, ffmpeg, reference, lambda exe: set((info if exe == ffmpeg else ref_info).encoders))

    tests: List[Test] = []
    if 1 in tiers:
        tests += build_ff_tests(ff, network=not args.no_network)
    tools = find_tools(root, ffmpeg)
    if vs.vspipe:
        tools.setdefault("vspipe", vs.vspipe)
    if 2 in tiers:
        from mabstest.tier2_tools import ToolCtx, build_tests as build_tool_tests, discover
        exes = discover(root, include_vlc=False) if root else [p for k, p in tools.items() if k != "vspipe"]
        tctx = ToolCtx(root, tools, media, work / "tools", quick=args.quick, network=not args.no_network, extra_env=extra_env, vs=vs)
        tests += build_tool_tests(tctx, exes)
    if 3 in tiers:
        from mabstest.tier3_heavy import HeavyCtx, build_tests as build_heavy_tests
        hctx = HeavyCtx(root, tools, media, work / "heavy", quick=args.quick, extra_env=extra_env)
        tests += build_heavy_tests(hctx)
    ref_tests: List[Test] = []
    ref_ff = None
    if reference and ref_info and 1 in tiers:
        ref_probe = reference.parent / ("ffprobe" + reference.suffix)
        ref_ff = FF(reference, ref_probe if ref_probe.exists() else None, ref_info, media, work / "reference", label="reference", vs=vs)
        ref_tests = build_ff_tests(ref_ff)

    tests = filter_tests(tests, args)
    ref_tests = filter_tests(ref_tests, args)
    if args.list:
        for t in gen_tests + tests + ref_tests:
            print(f"{t.id:60s} {'quick' if t.quick else '     '} {'soft' if t.soft else ''} {t.section}")
        print(f"\n{len(gen_tests)} media generation + {len(tests)} tests" + (f" + {len(ref_tests)} reference tests" if ref_tests else ""))
        return 0

    # -------------------------------------------------------------------- run ---------------
    runner = Runner(jobs=jobs, quiet=args.quiet, fail_fast=args.fail_fast)
    print(f"\n[1/3] Generating test media with {ffmpeg.name} ({len(gen_tests)} assets) ...", flush=True)
    gen_results = Runner(jobs=1, quiet=args.quiet).run(gen_tests)
    gen_fail = [r for r in gen_results if r.status in (FAIL, ERROR)]
    if gen_fail:
        print(f"  WARNING: {len(gen_fail)} asset(s) could not be generated; dependent tests will be skipped:")
        for r in gen_fail:
            print(f"    - {r.test.id}: {r.outcome.message.splitlines()[0][:120]}")
    if not media.has("y4m") or not media.has("wav"):
        print("ERROR: even the basic raw video/audio assets could not be generated - ffmpeg is broken.", file=sys.stderr)
        print("       (continuing with static tests only)", file=sys.stderr)

    print(f"\n[2/3] Running {len(tests)} tests ...", flush=True)
    results = runner.run(tests)

    ref_results: List[Result] = []
    if ref_tests:
        print(f"\n[3/3] Running {len(ref_tests)} tests against the reference ffmpeg ...", flush=True)
        ref_results = Runner(jobs=jobs, quiet=args.quiet).run(ref_tests)
    else:
        print("\n[3/3] (no --compare given, skipping reference run)")

    # -------------------------------------------------------------------- report ------------
    elapsed = time.time() - t_start
    all_results = gen_results + results
    meta = {"date": time.strftime("%Y-%m-%d %H:%M:%S"), "root": str(root or ""), "ffmpeg": str(ffmpeg),
            "ffmpeg_version": info.version, "reference": str(reference or ""),
            "reference_version": ref_info.version if ref_info else "", "quick": args.quick,
            "tiers": sorted(tiers), "jobs": jobs, "elapsed": elapsed, "argv": argv,
            "ffmpeg_configuration": info.configuration, "ffmpeg_libs": info.libs,
            "hwaccels": info.hwaccels, "platform": sys.platform, "python": sys.version,
            "vapoursynth": vs.describe()}
    report.write_json(out / "results.json", meta, all_results + ref_results)
    report.write_junit(out / "junit.xml", all_results + ref_results)
    report.write_markdown(out / "report.md", meta, all_results, ref_results or None)
    # capability snapshot - handy to diff between builds
    cap = out / "ffmpeg_capabilities.txt"
    with cap.open("w", encoding="utf-8") as fh:
        fh.write(f"{ffmpeg}\n{info.version}\n\nconfiguration:\n{info.configuration}\n\n")
        for name, items in (("encoders", info.encoders), ("decoders", info.decoders), ("filters", info.filters),
                            ("muxers", info.muxers), ("demuxers", info.demuxers), ("bsfs", info.bsfs)):
            fh.write(f"{name} ({len(items)}):\n  " + "\n  ".join(sorted(items)) + "\n\n")
        fh.write("protocols in: " + " ".join(sorted(info.protocols_in)) + "\nprotocols out: " + " ".join(sorted(info.protocols_out))
                 + "\nhwaccels: " + " ".join(info.hwaccels) + "\n")

    if not args.keep_work:
        # Encoded outputs can add up to a few hundred MB; keep the media set, drop the rest.
        shutil.rmtree(work, ignore_errors=True)

    report.print_summary(all_results, ref_results or None)
    print(f"\n  report   : {out / 'report.md'}")
    print(f"  json     : {out / 'results.json'}")
    print(f"  junit    : {out / 'junit.xml'}")
    print(f"  elapsed  : {elapsed:.0f} s")
    print("\nTo share: zip the results folder (report.md + results.json are the useful parts).")
    return 1 if any(r.status in (FAIL, ERROR) for r in all_results) else 0


if __name__ == "__main__":
    try:
        sys.exit(main(sys.argv[1:]))
    except KeyboardInterrupt:
        print("\ninterrupted", file=sys.stderr)
        sys.exit(130)
