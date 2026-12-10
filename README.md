# MABS binary test suite

A stdlib-only Python 3.9+ harness that exercises the binaries produced by a media-autobuild_suite run (`F:\mabs\local64\...`) and tells you what actually works, what crashes, and what is merely quirky.
 

**Status note:** v0.1.7. Developed on Linux (ffmpeg 5.1 + fake tool tree + real Windows PE files) and iterated against three real runs on a Windows 10 VPS (no GPU, ffmpeg N-129645 / ffmpeg 8 era). The v0.1.2 Windows run ended at 724 PASS / 1 FAIL / 60 WARN / 3 SKIP in 141 s. Of those, the FAIL (liblc3 round-trip) and 11 WARNs were test-recipe problems or known upstream ffmpeg quirks and are handled in v0.1.3: liblc3 is encoded from a WAV file (the lc3 muxer writes a bogus length for lavfi input), real_144 goes to Matroska (the rm demuxer only returns the first frame), libastcenc uses the `astc` muxer, xHE-AAC is decoded with libfdk_aac, harmless demuxer log noise of wsaud/g726/amv is ignored, libdavs2 is re-checked single-threaded, sofalizer gets a small SOFA file (downloaded once; SKIP with `--no-network`), lensfun looks for the suite's own database directory, ladspa SKIPs when no plugins are installed, and `ilbc_at` is SKIPped on Windows with the reason (it aborts inside ffmpeg; fix proposed in the suite fork). vlc.transcode_sout now re-runs with `acodec=none` when `vlc.exe` crashes on shutdown, to tell whether the audio encoder is involved. The remaining WARNs are expected to be hardware (36 GPU-only codecs/hwaccels/filters), librist same-host loopback (reproduced on Linux) and VLC's shutdown crash.
 

> **v0.1.4** (after Windows run 5, 733 PASS / 0 FAIL / 50 WARN / 4 SKIP): VLC's `--version` / `--list` no longer open a console window that blocks on "Press the RETURN key to continue" (the harness sets `PWD`, which VLC's `help.c` treats as "running from a shell", and feeds newlines on stdin as a fallback). New `--vapoursynth DIR` option (autodetected from `$VSSCRIPT_PATH`, `<root>\vapoursynth`, Hybrid's bundled VapourSynth, or PATH) so av1an can load VSScript; the harness runs tools with a *minimal* PATH, so a VapourSynth dir put on PATH by the caller was previously discarded. When found, a `tools.func.vspipe` check proves the VapourSynth DLL stack (`vsscript.dll -> libvapoursynth.dll -> python3xx.dll`) actually loads, and the av1an WARN explains exactly what was tried. `encoder.video.libxavs2` re-verifies with `-threads 1` on the known libdavs2 "invalid CU" noise.
> 
>
> **v0.1.5**: new `ffmpeg.demuxer.vapoursynth` test - ffmpeg's built-in `vapoursynth` demuxer evaluates a BlankClip `.vpy` with the `--vapoursynth` DLLs on PATH; `tools.func.vspipe` additionally renders the same script to y4m and verifies it with ffmpeg, so a demuxer problem can be told apart from a broken VapourSynth. Both were validated end-to-end on Linux against a real VapourSynth R73 + an ffmpeg built with `--enable-vapoursynth` (PASS, the "VSScript not loadable" SKIP/WARN path, and the "loaded but Python cannot import vapoursynth" WARN path).
> 
>
> **v0.1.6** (after Windows run 6, 736 PASS / 0 FAIL / 49 WARN / 4 SKIP): `ffmpeg.demuxer.vapoursynth` on Windows now reports SKIP (environment, not a build defect) when VapourSynth is not registered. ffmpeg's Windows `dlopen` (`compat/w32dlfcn.h`) uses `LOAD_LIBRARY_SEARCH_APPLICATION_DIR|SYSTEM32`, so PATH and `VSSCRIPT_PATH` are never searched; the demuxer only finds VSScript through `HKCU/HKLM\SOFTWARE\VapourSynth\VSScriptDLL` or a DLL next to `ffmpeg.exe` / in System32. Portable VapourSynth (Hybrid) is not registered; the SKIP message prints the optional `reg add` / `reg delete` commands to exercise it. `heavy.vlc.module_list` no longer expects `directdraw` (removed from VLC in 2019, before 4.0).
> 
>
> **v0.1.7** (after Windows run 7, 738 PASS / 0 FAIL / 47 WARN / 4 SKIP): new `heavy.vlc.transcode_crash_matrix`, which only does work when `heavy.vlc.transcode_sout` crashed on shutdown (0xC0000374 / 0xC0000005 after the fdkaac "Encoding final bytes (EOF)" lines). It re-runs audio-only transcodes swapping one component at a time (fdkaac vs avcodec-aac vs mp3 vs opus encoder, mono vs stereo, ts vs mp4 mux, AAC vs Opus vs FLAC source decoder, afterburner off) and, if `msys64\{ucrt64,mingw64}\bin\gdb.exe` exists, runs the smallest crashing command under gdb (`_NO_DEBUG_HEAP=1`) and stores the backtrace in `work/heavy/vlc_transcode_gdb.txt`. On Linux the matrix path was exercised with a shim that fakes the crash (Debian VLC 3, no fdkaac module); the gdb-on-Windows step is not verified here.

## What it tests

| Tier |     Flag     | Covers |
|:------:|------|--------|
| 1 | `--tier 1` | **ffmpeg deep test.** Static-link / PE import check, `-version`/`-buildconf`, every encoder (adaptive: picks sample rate, pixel format, container per codec, then decodes the result back and checks frame count / duration), every decoder that can be fed synthetic input, filters (~70 recipes incl. libass, frei0r, zscale, vmaf, OpenCL/Vulkan probes), muxers (read-back + ffprobe stream check), bitstream filters, protocols (file/pipe/tcp/http/data/concat/crypto...), hwaccels/hwdevices (probe only), devices, misc features (attachments, ffprobe writers, pipes). |
| 2 | `--tier 2` | **Every executable** under `local64\bin`, `bin-audio`, `bin-global`, `bin-video`: PE import scan (missing DLL detection) + launch probe (crash = FAIL, hang = WARN). Plus ~90 **functional** tool tests: x264/x265 8/10-bit, SVT-AV1/HEVC/VP9, aom, rav1e, dav1d, vpx, kvazaar, uvg266, vvenc/vvdec, xeve/xevd, xavs2/davs2, MP4Box, mediainfo, bmx tools, dovi_tool, hdr10plus_tool, vmaf, av1an, flac, lame, opus, vorbis, fdkaac, sox, cjxl/djxl, cwebp, avifenc, heif, tiff, tesseract OCR, curl, jq, rg, luajit, glslc, ... |
| 3 | `--tier 3` | **Heavy apps:** VLC headless (plugin PE scan, `vlc-cache-gen`, module list, decode mp4/mkv/opus/av1, transcode), mpv (`--vo=null --ao=null` playback incl. lavfi filters, libass subs, encode mode), ffplay `-nodisp`. |

Compare mode (`--compare <other ffmpeg.exe>`) runs the Tier-1 ffmpeg matrix a
second time against a reference build (e.g. a gyan.dev / BtbN ffmpeg) and the
report shows a side-by-side table with **regressions** (PASS in reference, FAIL
in yours) flagged.

## Running

```powershell
cd <where you unzipped>\mabs_test_suite
powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1 --quick            # <1 min smoke run
powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1                    # full run, ~5-10 min
powershell -ExecutionPolicy Bypass -File run_mabs_test.ps1 --compare "C:\ffmpeg\bin\ffmpeg.exe"
```

The launcher finds Python (`py -3`, then `python`), defaults `--root F:\mabs`
if that exists, and passes everything else through to `mabs_test.py`.

Useful options (`python mabs_test.py --help` lists them all):

| Option | Meaning |
|--------|---------|
| `--root PATH` | MABS root (contains `local64`). Autodetected from `F:\mabs`, cwd, script dir. |
| `--ffmpeg PATH` | Test a specific `ffmpeg.exe` (default: `local64\bin-video\ffmpeg.exe`). |
| `--compare PATH` | Reference ffmpeg for the side-by-side table. |
| `--quick` | Only the "quick" subset (~5 min). |
| `--tier 1,2,3` | Which tiers to run (default all). |
| `--only REGEX` / `--skip REGEX` | Filter test ids (`--list` prints them). |
| `--jobs N` | Parallel workers (default: CPU count, capped). |
| `--vapoursynth DIR` | Folder with `vsscript.dll` of a portable VapourSynth (e.g. `C:\Program Files\Hybrid\64bit\Vapoursynth\Lib\site-packages\vapoursynth`). Used by av1an, `tools.func.vspipe` and `ffmpeg.demuxer.vapoursynth`; see "VapourSynth" below. |
| `--no-network` | Skip tests needing internet (curl, http protocol...). |
| `--keep-work` | Keep generated media / encodes in `<out>\work`. |
| `--fail-fast`, `--quiet`, `--out DIR` | Self-explanatory. |

## VapourSynth (optional, av1an only)

`av1an.exe` calls VapourSynth's VSScript API at startup even when it is told to
chunk with ffmpeg, so without VapourSynth it aborts with
`VSScript API not available` (reported as WARN, not a build defect). The
harness runs every tool with a minimal PATH, so putting VapourSynth on PATH in
the calling shell has no effect - use `--vapoursynth DIR` (or set
`VSSCRIPT_PATH`, or copy the folder to `<root>\vapoursynth`). The DLL chain is
`vsscript.dll -> libvapoursynth.dll -> python3xx.dll`: a copy of only
`...\site-packages\vapoursynth` lacks the Python DLL, so the harness also
prepends the directory where it finds `python3xx.dll` (walking up from the
DLL, and Hybrid's `64bit\Vapoursynth` as a fallback). The header line
`vapoursynth:` and `tools.func.vspipe` tell you whether that worked.

## Reading the results

Output directory (default `mabs_test_results_<timestamp>`):

* `report.md` – human-readable: summary, per-section table, **failures with
  the exact command line and stderr tail**, warnings, compare table, full list.
* `results.json` – everything, machine-readable.
* `junit.xml` – for CI viewers.
* `ffmpeg_capabilities.txt` – raw `-version/-buildconf/-encoders/...` dumps.

Status semantics:

* **PASS** – did what was asked and the output verified (decoded back,
  stream count matched, OCR text recognised, ...).
* **FAIL** – crashed, wrong exit code, missing output, missing DLL, or the
  output did not verify. These are what you care about.
* **WARN** – "soft" tests: known-flaky codecs/tools, expected limitations of
  ffmpeg itself (e.g. formats it can encode but not decode), timeouts of GUI-ish
  tools, decoders logging warnings while still producing all frames. Worth a
  glance, rarely a build problem.
* **SKIP** – component not present in this build, or input not producible.

Exit code is 1 if anything FAILed, 0 otherwise.

## What to send back for debugging

Zip the whole results folder (or at least `report.md` and `results.json`).
Tests that look wrong (a FAIL caused by the test's own argument syntax rather
than the binary) can be fixed quickly from the recorded command + stderr.

## Layout

```
mabs_test.py            CLI entry point
run_mabs_test.ps1       PowerShell launcher
mabstest/
  util.py               process runner (timeouts, process-tree kill, env isolation)
  pecheck.py            minimal PE import-table parser (missing-DLL detection)
  runner.py             Test / Outcome / parallel runner
  ffinfo.py             ffmpeg capability probing (-encoders, -filters, ...)
  media.py              synthetic test media generation (lavfi sources)
  tier1_ffmpeg.py       ffmpeg matrix
  tier2_tools.py        per-exe PE+launch tests and functional tool tests
  tier3_heavy.py        VLC / mpv / ffplay
  report.py             Markdown / JSON / JUnit writers
```
