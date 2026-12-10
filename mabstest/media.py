"""Generation of synthetic test media with ffmpeg (test patterns + sine tones).

Everything the suite needs is derived from lavfi sources, so no external sample files are
required.  Generation is done with the ffmpeg under test (that is a test in itself); if that
fails and a reference ffmpeg (--compare) is available, the reference is used so the rest of the
suite can still run.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .runner import Outcome, Test, PASS
from .util import RunResult, build_env, run

W, H, FPS, FRAMES = 640, 352, 30, 30     # 352 = 16*22 -> keeps block-based encoders happy
DUR = FRAMES / FPS                        # 1.0 s video
ADUR = 2.0                                # seconds of audio
VSRC = f"testsrc2=size={W}x{H}:rate={FPS}"
ASRC = "sine=frequency=440:sample_rate=48000"
SRT = """1
00:00:00,000 --> 00:00:00,900
Hello mabs

2
00:00:00,900 --> 00:00:01,800
Second line <i>italic</i>
"""
ASS = """[Script Info]
ScriptType: v4.00+
PlayResX: 640
PlayResY: 352

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Default,Arial,28,&H00FFFFFF,&H000000FF,&H00000000,&H00000000,0,0,0,0,100,100,0,0,1,2,0,2,10,10,10,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
Dialogue: 0,0:00:00.00,0:00:00.90,Default,,0,0,0,,Hello mabs
Dialogue: 0,0:00:00.90,0:00:01.80,Default,,0,0,0,,{\\i1}Second line{\\i0}
"""


@dataclass
class Media:
    dir: Path
    files: Dict[str, Path] = field(default_factory=dict)
    generator: Optional[Path] = None      # which ffmpeg actually produced the assets
    failures: List[str] = field(default_factory=list)

    def __getitem__(self, key: str) -> Path:
        return self.files[key]

    def has(self, key: str) -> bool:
        p = self.files.get(key)
        if p and "%03d" in str(p):          # image sequence pattern -> check its first frame
            p = Path(str(p).replace("%03d", "001"))
        return bool(p and p.exists() and p.stat().st_size > 0)


# (key, filename, ffmpeg args after the exe). {dir} is replaced.
RECIPES: List[Tuple[str, str, List[str]]] = [
    ("y4m", "video.y4m", ["-f", "lavfi", "-i", VSRC, "-frames:v", str(FRAMES), "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe"]),
    ("yuv", "video.yuv", ["-f", "lavfi", "-i", VSRC, "-frames:v", str(FRAMES), "-pix_fmt", "yuv420p", "-f", "rawvideo"]),
    ("yuv422", "video422.yuv", ["-f", "lavfi", "-i", VSRC, "-frames:v", str(FRAMES), "-pix_fmt", "yuv422p", "-f", "rawvideo"]),
    ("yuv10", "video10.yuv", ["-f", "lavfi", "-i", VSRC, "-frames:v", str(FRAMES), "-pix_fmt", "yuv420p10le", "-f", "rawvideo"]),
    ("wav", "audio.wav", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "2", "-c:a", "pcm_s16le"]),
    ("wav_mono16k", "audio_16k_mono.wav", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "1", "-ar", "16000", "-c:a", "pcm_s16le"]),
    ("wav_mono48k", "audio_48k_mono.wav", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "1", "-ar", "48000", "-c:a", "pcm_s16le"]),
    ("raw_8k_mono", "audio_8k_mono.raw", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "1", "-ar", "8000", "-f", "s16le"]),
    ("png", "image.png", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-pix_fmt", "rgb24"]),
    ("png2", "image2.png", ["-f", "lavfi", "-i", VSRC, "-ss", "0.5", "-frames:v", "1", "-pix_fmt", "rgb24"]),
    ("jpg", "image.jpg", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-pix_fmt", "yuvj420p", "-q:v", "3"]),
    ("bmp", "image.bmp", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-pix_fmt", "bgr24"]),
    ("tif", "image.tif", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-pix_fmt", "rgb24"]),
    ("ppm", "image.ppm", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-pix_fmt", "rgb24"]),
    ("gif", "anim.gif", ["-f", "lavfi", "-i", f"testsrc2=size=160x96:rate=10", "-frames:v", "10"]),
    ("frames", "frames/frame%03d.png", ["-f", "lavfi", "-i", f"testsrc2=size=160x96:rate=10", "-frames:v", "10", "-pix_fmt", "rgb24"]),
]

# Compressed assets: (key, filename, args, list of acceptable video codec names in preference order)
COMPRESSED: List[Tuple[str, str, List[str], List[str]]] = [
    ("mp4", "video_h264.mp4",
     ["-f", "lavfi", "-i", VSRC, "-f", "lavfi", "-i", ASRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv420p",
      "-preset", "ultrafast", "-c:a", "aac", "-b:a", "96k", "-movflags", "+faststart"], ["libx264", "h264_mf", "mpeg4"]),
    ("h264", "video.264",
     ["-f", "lavfi", "-i", VSRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-f", "h264"], ["libx264"]),
    ("hevc", "video.265",
     ["-f", "lavfi", "-i", VSRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv420p", "-preset", "ultrafast", "-f", "hevc"], ["libx265"]),
    ("mkv", "video_multi.mkv",
     ["-f", "lavfi", "-i", VSRC, "-f", "lavfi", "-i", ASRC, "-f", "lavfi", "-i", "sine=frequency=880:sample_rate=44100",
      "-t", str(DUR), "-map", "0:v", "-map", "1:a", "-map", "2:a", "-c:v", "{vcodec}", "-pix_fmt", "yuv420p",
      "-preset", "ultrafast", "-c:a:0", "aac", "-c:a:1", "flac",
      "-metadata", "title=mabs test", "-metadata:s:a:0", "language=eng", "-metadata:s:a:1", "language=deu"],
     ["libx264", "mpeg4"]),
    ("mxf", "video.mxf",
     ["-f", "lavfi", "-i", VSRC, "-f", "lavfi", "-i", ASRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv422p",
      "-c:a", "pcm_s16le", "-ar", "48000", "-f", "mxf"], ["mpeg2video"]),
    ("ivf_vp9", "video_vp9.ivf",
     ["-f", "lavfi", "-i", VSRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv420p", "-deadline", "realtime", "-cpu-used", "8", "-f", "ivf"],
     ["libvpx-vp9"]),
    ("ivf_av1", "video_av1.ivf",
     ["-f", "lavfi", "-i", VSRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv420p", "-preset", "12", "-f", "ivf"],
     ["libsvtav1"]),
    ("flac", "audio.flac", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "2", "-c:a", "{vcodec}"], ["flac"]),
    ("aac", "audio.aac", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "2", "-c:a", "{vcodec}", "-f", "adts"], ["aac"]),
    ("mp3", "audio.mp3", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "2", "-c:a", "{vcodec}"], ["libmp3lame"]),
    ("opus", "audio.opus", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "2", "-c:a", "{vcodec}"], ["libopus"]),
    ("ogg", "audio.ogg", ["-f", "lavfi", "-i", ASRC, "-t", str(ADUR), "-ac", "2", "-c:a", "{vcodec}"], ["libvorbis"]),
    ("webp", "image.webp", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-c:v", "{vcodec}"], ["libwebp"]),
    ("jxl", "image.jxl", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-c:v", "{vcodec}"], ["libjxl"]),
    ("avif", "image.avif", ["-f", "lavfi", "-i", VSRC, "-frames:v", "1", "-pix_fmt", "yuv420p", "-c:v", "{vcodec}", "-still-picture", "1", "-f", "avif"], ["libaom-av1"]),
    ("ts", "video.ts", ["-f", "lavfi", "-i", VSRC, "-f", "lavfi", "-i", ASRC, "-t", str(DUR), "-c:v", "{vcodec}", "-pix_fmt", "yuv420p",
                        "-preset", "ultrafast", "-c:a", "aac", "-f", "mpegts"], ["libx264", "mpeg2video"]),
]


def _ffmpeg(exe: Path, args: List[str], out: Path, timeout: float = 120) -> RunResult:
    out.parent.mkdir(parents=True, exist_ok=True)
    cmd = [str(exe), "-hide_banner", "-nostdin", "-y", "-loglevel", "error"] + args + [str(out)]
    return run(cmd, timeout=timeout, env=build_env(exe, isolated=True), cwd=out.parent)


def _ok(r: RunResult, out: Path) -> bool:
    # frames/frame%03d.png -> check first frame
    p = Path(str(out).replace("%03d", "001"))
    return r.returncode == 0 and p.exists() and p.stat().st_size > 0


def generate(media: Media, primary: Path, fallback: Optional[Path], encoders_available) -> List[Test]:
    """Return a list of Tests that generate the media set.  They are tagged 'serial' and must run
    first.  `encoders_available(exe) -> set[str]` tells us which codec names an ffmpeg offers."""
    tests: List[Test] = []

    def mk_simple(key: str, fname: str, args: List[str]):
        def f() -> Outcome:
            out = media.dir / fname
            r = _ffmpeg(primary, args, out)
            if _ok(r, out):
                media.files[key] = out
                media.generator = media.generator or primary
                return Outcome.passed("", r, size=out.stat().st_size if "%" not in fname else None)
            if fallback:
                r2 = _ffmpeg(fallback, args, out)
                if _ok(r2, out):
                    media.files[key] = out
                    media.failures.append(key)
                    return Outcome.failed(f"ffmpeg under test failed to create {fname} (reference ffmpeg succeeded): {r.tail(3)}", r, r2)
            media.failures.append(key)
            return Outcome.failed(f"could not generate {fname}: {r.tail(3) or r.exc}", r)
        return f

    for key, fname, args in RECIPES:
        tests.append(Test(f"media.gen.{key}", "ffmpeg", "media generation", mk_simple(key, fname, args),
                          quick=True, tags=["serial"], description=f"generate {fname} with lavfi"))

    def mk_compressed(key: str, fname: str, args: List[str], codecs: List[str]):
        def f() -> Outcome:
            out = media.dir / fname
            avail = encoders_available(primary)
            cands = [c for c in codecs if c in avail]
            if not cands:
                # the fallback ffmpeg may have it
                if fallback:
                    fav = encoders_available(fallback)
                    fc = [c for c in codecs if c in fav]
                    if fc:
                        r = _ffmpeg(fallback, [a.replace("{vcodec}", fc[0]) for a in args], out)
                        if _ok(r, out):
                            media.files[key] = out
                            return Outcome.warn(f"none of {codecs} in ffmpeg under test; asset made with reference ffmpeg", r)
                return Outcome.skip(f"none of the encoders {codecs} available")
            last = None
            for c in cands:
                r = _ffmpeg(primary, [a.replace("{vcodec}", c) for a in args], out)
                last = r
                if _ok(r, out):
                    media.files[key] = out
                    return Outcome.passed(f"via {c}", r, codec=c, size=out.stat().st_size)
            if fallback:
                fav = encoders_available(fallback)
                for c in [c for c in codecs if c in fav]:
                    r2 = _ffmpeg(fallback, [a.replace("{vcodec}", c) for a in args], out)
                    if _ok(r2, out):
                        media.files[key] = out
                        return Outcome.failed(f"ffmpeg under test failed ({cands}); reference ffmpeg produced the asset", last, r2)
            media.failures.append(key)
            return Outcome.failed(f"could not generate {fname} with {cands}: {last.tail(4) if last else ''}", *( [last] if last else []))
        return f

    for key, fname, args, codecs in COMPRESSED:
        tests.append(Test(f"media.gen.{key}", "ffmpeg", "media generation", mk_compressed(key, fname, args, codecs),
                          quick=True, tags=["serial"], description=f"generate {fname}"))

    def text_assets() -> Outcome:
        (media.dir / "subs.srt").write_text(SRT, encoding="utf-8")
        (media.dir / "subs.ass").write_text(ASS, encoding="utf-8")
        (media.dir / "sample.json").write_text('{"a": 1, "b": [1, 2, 3], "name": "mabs"}\n', encoding="utf-8")
        (media.dir / "sample.xml").write_text('<?xml version="1.0"?><root><item id="1">mabs</item></root>\n', encoding="utf-8")
        (media.dir / "sample.txt").write_text("the quick brown fox\njumps over the lazy dog\nmabs line\n", encoding="utf-8")
        (media.dir / "shader.vert").write_text("#version 450\nlayout(location=0) in vec4 p;\nvoid main(){gl_Position=p;}\n", encoding="utf-8")
        (media.dir / "concat.txt").write_text("file 'video_h264.mp4'\nfile 'video_h264.mp4'\n", encoding="utf-8")
        for k in ("srt", "ass", "json", "xml", "txt", "vert", "concat"):
            name = {"srt": "subs.srt", "ass": "subs.ass", "json": "sample.json", "xml": "sample.xml",
                    "txt": "sample.txt", "vert": "shader.vert", "concat": "concat.txt"}[k]
            media.files[k] = media.dir / name
        return Outcome.passed()
    tests.append(Test("media.gen.text", "ffmpeg", "media generation", text_assets, quick=True, tags=["serial"]))
    return tests
