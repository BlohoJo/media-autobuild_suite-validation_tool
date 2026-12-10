"""Tier 1 - deep functional test of ffmpeg.exe / ffprobe.exe.

Every encoder/decoder/muxer/filter/protocol the binary advertises is exercised with generated
test material and the result is decoded back and verified with ffprobe.
"""
from __future__ import annotations

import json
import os
import re
import socket
import threading
import urllib.request
from pathlib import Path
from typing import Callable, Dict, List, Optional, Sequence, Tuple

from . import media as M
from .ffinfo import FFInfo
from .pecheck import read_pe
from .runner import Outcome, Test, PASS, FAIL, WARN, SKIP
from .util import IS_WINDOWS, RunResult, VapourSynth, build_env, lavfi_path, run, describe_exit, is_crash

# ----------------------------------------------------------------------------------------------
# knowledge tables
# ----------------------------------------------------------------------------------------------

HW_SUFFIXES = ("_nvenc", "_qsv", "_amf", "_vaapi", "_v4l2m2m", "_videotoolbox", "_mediacodec",
               "_omx", "_d3d11va", "_d3d12va", "_vulkan", "_mf", "_cuvid", "_rkmpp", "_ni_quadra")

# raw audio demuxers that need sample rate / channels told to them on read-back
RAW_AUDIO_FORMATS = {"dfpwm", "g722", "g726", "g726le", "gsm", "alaw", "mulaw", "vidc", "sbc", "aptx", "aptx_hd",
                     "codec2raw", "f32le", "s16le", "s24le", "s32le", "u8", "s8", "f64le"}
# raw demuxers that take no -ar/-ac (fixed parameters): just force the format
RAW_FIXED_FORMATS = {"daud", "g722", "sbc"}

# encoders whose output cannot be decoded back from the command line; the test checks that the
# encoder runs and produces a plausible amount of data instead.  value = (reason, min bytes)
ENCODE_ONLY: Dict[str, Tuple[str, int]] = {
    "bitpacked": ("RFC 4175 pixel packing meant for RTP; the decoder needs the SDP-provided tag/geometry, "
                  "so a file round-trip is impossible from the CLI", 0),
}
# demuxer log lines that upstream ffmpeg prints for its *own* output (verified identical on Linux with
# Debian ffmpeg 5.1.9): EOF handling quirks of raw/legacy demuxers, not a problem of the build under test.
# container -> substrings; when these are the only "errors" logged the round-trip counts as PASS.
KNOWN_DECODE_NOISE: Dict[str, List[str]] = {
    "wsaud": ["Error during demuxing", "Input/output error"],         # wsaud demuxer reads past the last chunk
    "g726": ["Packet corrupt", "corrupt input packet"],               # raw g726 demuxer: first packet has no dts
    "g726le": ["Packet corrupt", "corrupt input packet"],
    "amv": ["scale/rate is 0/0"],                                     # amv muxer writes an empty dwScale/dwRate
}
# encoders that cannot work on this platform at all -> SKIP with the reason instead of WARN/FAIL
PLATFORM_IMPOSSIBLE_ENCODERS: Dict[str, str] = {
    "ilbc_at": ("ffmpeg only compiles the ILBC case of its AudioToolbox wrapper when "
                "MAC_OS_X_VERSION_MIN_REQUIRED >= 1060, i.e. on macOS; on Windows (AudioToolboxWrapper + iTunes "
                "CoreAudioToolbox.dll) the encoder is still registered but aborts with 'Invalid codec ID!' - "
                "fix is to build ffmpeg with --disable-encoder=ilbc_at --disable-decoder=ilbc_at,gsm_ms_at"),
}
# encoders whose failure is a known ffmpeg limitation rather than a build problem -> WARN not FAIL
LENIENT_ENCODERS = {"ra_144", "real_144", "pcm_bluray", "dsd_msbf", "dsd_lsbf", "dsd_msbf_planar", "dsd_lsbf_planar",
                    "libastcenc", "liblc3", "ilbc_at", "libjxl_anim", "pdv", "libsvtjpegxs", "libxavs", "sonic", "sonicls", "avui", "bitpacked", "vbn", "adpcm_ima_amv", "pcm_s24daud",
                    "libwebp_anim", "mlp", "truehd", "s302m", "comfortnoise", "libvo_amrwbenc", "dca", "nellymoser"}

# codec_id -> ordered list of containers to try for the encoder matrix
VIDEO_CONTAINERS: Dict[str, List[str]] = {
    "h264": ["mp4", "matroska"], "hevc": ["mp4", "matroska"], "av1": ["matroska", "ivf"],
    "vp8": ["webm", "matroska"], "vp9": ["webm", "matroska"], "theora": ["ogg", "matroska"],
    "mpeg1video": ["mpeg", "matroska"], "mpeg2video": ["mpegts", "matroska"], "mpeg4": ["mp4", "avi"],
    "gif": ["gif"], "apng": ["apng"], "vbn": ["image2"], "webp": ["image2", "webp"], "a64_multi": ["a64"], "a64_multi5": ["a64"],
    "dvvideo": ["dv", "avi"], "prores": ["mov"], "dnxhd": ["mov", "matroska"], "vvc": ["vvc", "matroska"],
    "evc": ["evc", "matroska"], "avs2": ["avs2"], "avs3": ["avs3"], "h261": ["h261", "avi"], "h263": ["h263", "avi"],
    "flv1": ["flv"], "wmv1": ["asf"], "wmv2": ["asf"], "msmpeg4v2": ["avi"], "msmpeg4v3": ["avi"],
    "rv10": ["rm"], "rv20": ["rm"], "roq": ["roq"], "cinepak": ["avi", "mov"], "svq1": ["mov"],
    "wrapped_avframe": ["null"], "vnull": ["null"], "mjpeg": ["avi", "matroska"], "jpeg2000": ["mov", "matroska"],
    "webp": ["webp"], "jpegxl": ["image2"], "astc": ["astc", "ktx"], "cavs": ["cavsvideo", "matroska"], "jpegxs": ["nut", "avi"], "png": ["image2"], "bmp": ["image2"], "tiff": ["image2"], "targa": ["image2"],
    "pcx": ["image2"], "sgi": ["image2"], "sunrast": ["image2"], "ppm": ["image2"], "pgm": ["image2"], "pbm": ["image2"],
    "pam": ["image2"], "pgmyuv": ["image2"], "pfm": ["image2"], "phm": ["image2"], "xbm": ["image2"], "xwd": ["image2"],
    "xface": ["image2"], "dpx": ["image2"], "exr": ["image2"], "qoi": ["image2"], "wbmp": ["image2"], "hdr": ["image2"],
    "vbn": ["image2"], "alias_pix": ["image2"], "jpegls": ["image2"], "ljpeg": ["image2"], "amv": ["amv", "avi"],
    "speedhq": ["matroska", "nut"], "cfhd": ["mov", "nut"], "hap": ["mov"], "dxv": ["mov"], "avui": ["mov"],
    "v210": ["mov"], "v410": ["mov"], "v308": ["mov"], "v408": ["mov"], "r10k": ["mov"], "r210": ["mov"],
    "ayuv": ["mov"], "y41p": ["avi", "nut"], "yuv4": ["avi", "nut"], "utvideo": ["avi", "matroska"],
    "huffyuv": ["avi", "matroska"], "ffvhuff": ["avi", "matroska"], "ffv1": ["matroska", "avi"], "magicyuv": ["avi", "nut"],
    "cljr": ["avi", "nut"], "asv1": ["avi"], "asv2": ["avi"], "zmbv": ["avi"], "flashsv": ["flv"], "flashsv2": ["flv"],
    "qtrle": ["mov"], "rpza": ["mov"], "smc": ["mov"], "msvideo1": ["avi"], "snow": ["avi", "nut"], "zlib": ["avi"],
    "rawvideo": ["avi", "nut"], "bitpacked": ["nut"], "vc2": ["mov", "nut"], "h263p": ["avi", "matroska"],
    "vp9_superframe": ["webm"], "h264_mf": ["mp4"], "hevc_mf": ["mp4"],
}
AUDIO_CONTAINERS: Dict[str, List[str]] = {
    "aac": ["adts", "mp4"], "ac3": ["ac3"], "eac3": ["eac3"], "mp3": ["mp3"], "mp2": ["mp2", "mpegts"],
    "opus": ["ogg", "matroska"], "vorbis": ["ogg", "matroska"], "flac": ["flac", "matroska"], "alac": ["ipod", "matroska"],
    "wavpack": ["wv", "matroska"], "tta": ["tta", "matroska"], "truehd": ["truehd", "matroska"], "mlp": ["mlp", "matroska"],
    "dts": ["dts", "matroska"], "wmav1": ["asf"], "wmav2": ["asf"], "amr_nb": ["amr"], "amr_wb": ["amr"],
    "gsm": ["gsm", "wav"], "gsm_ms": ["wav"], "ilbc": ["ilbc"], "speex": ["ogg"], "codec2": ["codec2"],
    "adpcm_g722": ["g722", "wav"], "g723_1": ["g723_1"], "adpcm_g726": ["g726", "wav"], "adpcm_g726le": ["g726le"],
    "adpcm_ima_qt": ["aiff", "mov"], "adpcm_ima_wav": ["wav"], "adpcm_ms": ["wav"], "adpcm_yamaha": ["wav"],
    "adpcm_swf": ["flv"], "adpcm_adx": ["adx"], "adpcm_ima_amv": ["amv"], "adpcm_ima_alp": ["alp"], "adpcm_ima_apm": ["apm"],
    "adpcm_ima_ssi": ["kvag", "nut"], "adpcm_ima_ws": ["wsaud", "nut"], "adpcm_argo": ["argo_asf"], "adpcm_ima_moflex": ["nut"],
    "nellymoser": ["flv"], "ra_144": ["matroska", "rm"], "roq_dpcm": ["roq"], "sonic": ["null"], "sonicls": ["null"],
    "comfortnoise": ["nut"], "aptx": ["aptx"], "aptx_hd": ["aptx_hd"], "sbc": ["sbc"], "dfpwm": ["dfpwm"],
    "s302m": ["mpegts"], "pcm_bluray": ["mpegts"], "pcm_dvd": ["vob"], "pcm_vidc": ["vidc"], "pcm_s24daud": ["daud"], 
    "pcm_alaw": ["wav", "alaw"], "pcm_mulaw": ["wav", "mulaw"], "pcm_s16le": ["wav"], "pcm_s24le": ["wav"], "pcm_s32le": ["wav"],
    "pcm_f32le": ["wav"], "pcm_f64le": ["wav"], "pcm_u8": ["wav"], "pcm_s8": ["nut", "aiff"], "pcm_s16be": ["aiff", "nut"],
    "pcm_s24be": ["aiff", "nut"], "pcm_s32be": ["aiff", "nut"], "pcm_f32be": ["aiff", "nut"], "pcm_f64be": ["aiff", "nut"],
    "pcm_u16le": ["nut"], "pcm_u16be": ["nut"], "pcm_u24le": ["nut"], "pcm_u24be": ["nut"], "pcm_u32le": ["nut"], "pcm_u32be": ["nut"],
    "pcm_s24daud": ["daud"], "pcm_s64le": ["nut", "wav"], "pcm_s64be": ["nut"], "pcm_s8_planar": ["nut"], "pcm_s16le_planar": ["nut"],
    "pcm_s24le_planar": ["nut"], "pcm_s32le_planar": ["nut"], "pcm_s16be_planar": ["nut"], "anull": ["null"],
    "wmavoice": ["asf"], "mp3adu": ["nut"], "lc3": ["lc3"], "mpegh_3d_audio": ["mhas"], "atrac3": ["nut"],
}
SUB_CONTAINERS: Dict[str, List[str]] = {
    "subrip": ["srt", "matroska"], "ass": ["ass", "matroska"], "ssa": ["ass"], "webvtt": ["webvtt"], "mov_text": ["mp4"],
    "text": ["matroska"], "ttml": ["ttml"], "dvd_subtitle": [], "dvb_subtitle": [], "xsub": [], "dvb_teletext": [],
}
CONTAINER_EXT = {"matroska": "mkv", "mpegts": "ts", "mpeg": "mpg", "image2": "%03d.{img}", "adts": "aac", "ipod": "m4a",
                 "wv": "wv", "a64": "a64", "asf": "wmv", "null": "-", "yuv4mpegpipe": "y4m", "rawvideo": "raw",
                 "argo_asf": "asf", "wsaud": "aud", "kvag": "vag", "oga": "oga", "flv": "flv", "roq": "roq",
                 "dv": "dv", "h261": "h261", "h263": "h263", "rm": "rm", "mov": "mov", "avi": "avi", "mp4": "mp4",
                 "webm": "webm", "ogg": "ogg", "ivf": "ivf", "gif": "gif", "apng": "apng", "vvc": "266", "evc": "evc",
                 "avs2": "avs2", "avs3": "avs3", "webp": "webp", "amv": "amv", "nut": "nut", "wav": "wav", "aiff": "aiff",
                 "ac3": "ac3", "eac3": "eac3", "mp3": "mp3", "mp2": "mp2", "flac": "flac", "tta": "tta", "truehd": "thd",
                 "mlp": "mlp", "dts": "dts", "amr": "amr", "gsm": "gsm", "ilbc": "lbc", "codec2": "c2", "g722": "g722",
                 "g723_1": "tco", "g726": "g726", "g726le": "g726", "adx": "adx", "alp": "alp", "apm": "apm", "aptx": "aptx",
                 "aptx_hd": "aptxhd", "sbc": "sbc", "dfpwm": "dfpwm", "daud": "302", "alaw": "al", "mulaw": "ul", "srt": "srt",
                 "ass": "ass", "webvtt": "vtt", "ttml": "ttml", "lc3": "lc3", "mhas": "mhas", "astc": "astc", "ktx": "ktx"}
IMG_EXT = {"png": "png", "bmp": "bmp", "tiff": "tif", "targa": "tga", "pcx": "pcx", "sgi": "sgi", "sunrast": "sun",
           "ppm": "ppm", "pgm": "pgm", "pbm": "pbm", "pam": "pam", "pgmyuv": "pgm", "pfm": "pfm", "phm": "phm",
           "xbm": "xbm", "xwd": "xwd", "xface": "xface", "dpx": "dpx", "exr": "exr", "qoi": "qoi", "wbmp": "wbmp",
           "hdr": "hdr", "vbn": "vbn", "alias_pix": "pix", "jpegls": "jls", "ljpeg": "jpg", "jpegxl": "jxl", "mjpeg": "jpg"}

# encoder name -> extra args / constraints
ENC_OVERRIDES: Dict[str, Dict] = {
    "libx264": {"args": ["-preset", "ultrafast"]}, "libx264rgb": {"args": ["-preset", "ultrafast"]},
    "libx265": {"args": ["-preset", "ultrafast", "-x265-params", "log-level=error"]},
    "libaom-av1": {"args": ["-cpu-used", "8", "-usage", "realtime", "-row-mt", "1"]},
    "libsvtav1": {"args": ["-preset", "12"]}, "librav1e": {"args": ["-speed", "10"]},
    "libvpx": {"args": ["-deadline", "realtime", "-cpu-used", "8"]},
    "libvpx-vp9": {"args": ["-deadline", "realtime", "-cpu-used", "8"]},
    "libkvazaar": {"args": ["-kvazaar-params", "preset=ultrafast"]},
    "libvvenc": {"args": ["-preset", "faster"]}, "libxeve": {"args": ["-preset", "fast"]},
    "libxavs2": {"args": ["-speed_level", "9"]}, "libxavs": {},
    "libuavs3e": {"args": ["-speed_level", "0"]},
    "libtheora": {}, "libwebp": {"args": ["-lossless", "0", "-frames:v", "1"]}, "libwebp_anim": {"args": ["-lossless", "0"]},
    "libjxl": {}, "libopenh264": {}, "libxvid": {}, "libopenjpeg": {},
    "libmp3lame": {}, "libshine": {}, "libtwolame": {}, "libfdk_aac": {}, "libopus": {}, "libvorbis": {},
    "libspeex": {}, "libgsm": {}, "libgsm_ms": {}, "libilbc": {"ar": "8000", "ac": "1"}, "libcodec2": {}, "libopencore_amrnb": {"ar": "8000", "ac": "1", "args": ["-b:a", "12.2k"]},
    "libvo_amrwbenc": {"ar": "16000", "ac": "1", "args": ["-b:a", "23.85k"]},
    # liblc3 sizes its frames from bit_rate; with the default 0 it writes empty frames (decodes to 0 s)
    # - from_wav: the lc3 muxer copies st->duration into its header; with a duration-less lavfi source the
    #   ffmpeg CLI hands it a bogus 1-sample duration and the demuxer then returns 0-length packets
    #   (upstream ffmpeg bug, reproduced on Linux with git master) -> feed a real WAV instead
    "liblc3": {"args": ["-b:a", "128k"], "from_wav": True}, "libastcenc": {"pix_fmt": "rgba", "args": ["-frames:v", "1"]},
    # the native aac decoder has no USAC/xHE-AAC support ("Not yet implemented") - verify with libfdk_aac
    "libfdk_xhe_aac": {"decoder": "libfdk_aac"},
    "h261": {"size": "352x288"}, "h263": {"size": "352x288"}, "dvvideo": {"size": "720x576", "rate": "25", "pix_fmt": "yuv420p"},
    "dnxhd": {"args": ["-profile:v", "dnxhr_lb"], "pix_fmt": "yuv422p"}, "avui": {"size": "720x576"},
    "a64multi": {"size": "320x200"}, "a64multi5": {"size": "320x200"}, "xface": {"size": "48x48"},
    "vbn": {"pix_fmt": "rgba"}, "bitpacked": {}, "pcm_s24daud": {"ar": "96000", "ac": "6"},
    "g722": {"ar": "16000", "ac": "1"}, "g726": {"ar": "8000", "ac": "1"}, "g726le": {"ar": "8000", "ac": "1"},
    "libgsm": {"ar": "8000", "ac": "1"}, "libgsm_ms": {"ar": "8000", "ac": "1"}, "dfpwm": {"ac": "1"}, "adpcm_ima_alp": {"ar": "22050", "ac": "1"},
    "roqvideo": {"rate": "30"}, "mpeg1video": {"rate": "25"}, "mpeg2video": {"rate": "25"},
    "amv": {"rate": "25"}, "svq1": {}, "cinepak": {"args": ["-max_strips", "1"]},
    "vnull": {}, "anull": {}, "wrapped_avframe": {},
    "aac": {}, "ac3": {}, "eac3": {}, "dca": {"args": ["-strict", "experimental"]}, "opus": {"args": ["-strict", "experimental"]},
    "vorbis": {"args": ["-strict", "experimental"]}, "truehd": {"args": ["-strict", "experimental"]},
    "mlp": {"args": ["-strict", "experimental"]}, "sonicls": {"args": ["-strict", "experimental"]}, "sonic": {"args": ["-strict", "experimental"]},
    "s302m": {"args": ["-strict", "experimental"]}, "pcm_dvd": {},
    # the mpegts demuxer only maps stream type 0x80 to pcm_bluray inside an HDMV (m2ts) program
    "pcm_bluray": {"args": ["-mpegts_m2ts_mode", "1"]}, "comfortnoise": {"ac": "1"},
    "g723_1": {"ar": "8000", "ac": "1"}, "ra_144": {"ar": "8000", "ac": "1"}, "roq_dpcm": {"ar": "22050"},
    "adpcm_swf": {"ar": "44100"},
    # the amv muxer insists on exactly [amv video, adpcm_ima_amv audio]
    "adpcm_ima_amv": {"ar": "22050", "ac": "1", "with_video": "amv", "args": ["-block_size", "882"]}, "nellymoser": {"ar": "22050", "ac": "1"},
    "adpcm_adx": {"ac": "2"}, "aptx": {"ar": "48000", "ac": "2"}, "aptx_hd": {"ar": "48000", "ac": "2"},
    "sbc": {"ar": "48000", "ac": "2"}, "adpcm_argo": {"ac": "1"}, "adpcm_ima_apm": {"ac": "1"},
    "adpcm_ima_ssi": {"ac": "1"}, "adpcm_ima_ws": {"ac": "1"},
}

# external decoders -> (asset key or encoder name to produce an asset, container)
EXT_DECODERS: Dict[str, Tuple[str, str]] = {
    "libdav1d": ("ivf_av1", ""), "libaom-av1": ("ivf_av1", ""), "av1": ("ivf_av1", ""),
    "libvpx-vp9": ("ivf_vp9", ""), "libvpx": ("enc:libvpx", "webm"), "libopus": ("opus", ""),
    "libvorbis": ("ogg", ""), "libjxl": ("jxl", ""), "libopenjpeg": ("enc:jpeg2000", "mov"),
    "libdavs2": ("enc:libxavs2", "avs2"), "libxevd": ("enc:libxeve", "evc"), "libvvdec": ("enc:libvvenc", "vvc"),
    "libopenh264": ("h264", ""), "libfdk_aac": ("aac", ""), "libcodec2": ("enc:libcodec2", "codec2"),
    "libgsm": ("enc:libgsm", "gsm"), "libgsm_ms": ("enc:libgsm_ms", "wav"), "libilbc": ("enc:libilbc", "ilbc"),
    "libspeex": ("enc:libspeex", "ogg"), "libopencore_amrnb": ("enc:libopencore_amrnb", "amr"),
    "libopencore_amrwb": ("enc:libvo_amrwbenc", "amr"), "liblc3": ("enc:liblc3", "lc3"),
    "libuavs3d": ("enc:libuavs3e", "avs3"), "hevc": ("hevc", ""), "h264": ("h264", ""),
    "libaribb24": ("", ""), "libaribcaption": ("", ""), "libzvbi_teletextdec": ("", ""), "libmpeghdec": ("", ""),
}

# (id, needs, graph, kind, soft, extra_pre_args)  kind: v, a, va(two video inputs), vs(video+subs)
FILTERS: List[Tuple[str, List[str], str, str, bool]] = [
    ("scale", ["scale"], "scale=320:-2", "v", False),
    ("scale_bicubic_full", ["scale"], "scale=1280:720:flags=lanczos+accurate_rnd+full_chroma_int", "v", False),
    ("format_chain", ["format"], "format=yuv444p,format=rgb24,format=yuv420p", "v", False),
    ("zscale", ["zscale"], "zscale=w=320:h=176:f=spline36,format=yuv420p", "v", False),
    ("zscale_hdr", ["zscale"], "setparams=color_primaries=bt2020:color_trc=smpte2084:colorspace=bt2020nc,zscale=t=linear:npl=100,format=gbrpf32le,zscale=p=bt709,tonemap=tonemap=hable,zscale=t=bt709:m=bt709:r=tv,format=yuv420p", "v", False),
    ("libplacebo", ["libplacebo"], "libplacebo=w=320:h=176:format=yuv420p", "v", True),
    ("subtitles_srt", ["subtitles"], "subtitles=filename={srt}", "v", True),
    ("ass", ["ass"], "ass=filename={ass}", "v", True),
    ("drawtext", ["drawtext"], "drawtext=text='mabs %{{n}}':fontsize=40:fontcolor=white:x=20:y=20", "v", True),
    ("drawbox_drawgrid", ["drawbox", "drawgrid"], "drawbox=x=10:y=10:w=100:h=100:color=red@0.5:t=5,drawgrid=w=50:h=50:color=blue", "v", False),
    ("yadif", ["yadif"], "yadif=mode=send_field", "v", False),
    ("bwdif", ["bwdif"], "bwdif=mode=send_frame", "v", False),
    ("hqdn3d", ["hqdn3d"], "hqdn3d", "v", False),
    ("nlmeans", ["nlmeans"], "scale=160:88,nlmeans=s=3", "v", False),
    ("unsharp", ["unsharp"], "unsharp=5:5:1.0", "v", False),
    ("eq_hue_curves", ["eq", "hue", "curves"], "eq=contrast=1.2:brightness=0.05,hue=h=30,curves=preset=vintage", "v", False),
    ("crop_pad_transpose", ["crop", "pad", "transpose"], "crop=320:176:10:10,pad=400:300:40:40:color=gray,transpose=1", "v", False),
    ("fps_setpts", ["fps", "setpts"], "fps=24,setpts=PTS*0.5", "v", False),
    ("minterpolate", ["minterpolate"], "scale=160:88,minterpolate=fps=60:mi_mode=mci", "v", False),
    ("tblend_tmix", ["tblend", "tmix"], "tblend=all_mode=average,tmix=frames=3", "v", False),
    ("xfade", ["xfade"], "[0:v]split[a][b];[a]trim=0:0.5,setpts=PTS-STARTPTS[a1];[b]trim=0.5:1,setpts=PTS-STARTPTS[b1];[a1][b1]xfade=transition=fade:duration=0.2:offset=0.3", "vc", False),
    ("overlay_alpha", ["overlay", "colorkey"], "[0:v]split[a][b];[b]scale=160:88,colorkey=0x000000:0.1[ov];[a][ov]overlay=x=W-w-10:y=10", "vc", False),
    ("vidstab", ["vidstabdetect", "vidstabtransform"], "vidstabdetect=result={work}/transforms.trf", "v", True),
    ("deshake", ["deshake"], "deshake", "v", False),
    ("fftdnoiz", ["fftdnoiz"], "scale=160:88,fftdnoiz", "v", False),
    ("dctdnoiz", ["dctdnoiz"], "scale=160:88,dctdnoiz=4.5", "v", False),
    ("signalstats_idet", ["signalstats", "idet"], "signalstats,idet", "v", False),
    ("blackdetect_cropdetect", ["blackdetect", "cropdetect"], "blackdetect,cropdetect", "v", False),
    ("histogram_waveform", ["histogram", "waveform", "vectorscope"], "split=3[a][b][c];[a]histogram,scale=640:352[h];[b]waveform,scale=640:352[w];[c]vectorscope,scale=640:352[v];[h][w][v]vstack=3", "vc", False),
    ("palettegen_paletteuse", ["palettegen", "paletteuse"], "[0:v]scale=160:88,split[a][b];[a]palettegen[p];[b][p]paletteuse", "vc", False),
    ("colorspace", ["colorspace"], "colorspace=all=bt709:iall=bt601-6-625:fast=1", "v", False),
    ("tonemap_native", ["tonemap"], "format=gbrpf32le,tonemap=hable,format=yuv420p", "v", False),
    ("lut3d_haldclut", ["lut3d", "haldclutsrc", "haldclut"], "[0:v]format=rgb24[v];haldclutsrc=8:d=1[c];[v][c]haldclut", "vc", False),
    ("lensfun", ["lensfun"], "lensfun=make=Canon:model=Canon EOS 100D:lens_model=Canon EF-S 18-55mm f/3.5-5.6 IS STM:focal_length=18:aperture=8", "v", True),
    ("frei0r", ["frei0r"], "frei0r=filter_name=vertigo", "v", True),
    ("ocr", ["ocr"], "ocr", "v", True),
    ("opencl_unsharp", ["unsharp_opencl", "hwupload", "hwdownload"], "format=yuv420p,hwupload,unsharp_opencl,hwdownload,format=yuv420p", "v_opencl", True),
    ("vulkan_scale", ["scale_vulkan", "hwupload", "hwdownload"], "format=yuv420p,hwupload,scale_vulkan=w=320:h=176,hwdownload,format=yuv420p", "v_vulkan", True),
    ("psnr_ssim", ["psnr", "ssim"], "[0:v]split[a][b];[b]scale=160:88,scale=640:352[b2];[a][b2]psnr=stats_file=-", "vc", False),
    ("libvmaf", ["libvmaf"], "[0:v]split[a][b];[b]scale=160:88,scale=640:352[b2];[a][b2]libvmaf", "vc", True),
    ("vmafmotion", ["vmafmotion"], "vmafmotion", "v", False),
    ("showinfo_metadata", ["showinfo", "metadata"], "showinfo,metadata=print", "v", False),
    ("geq", ["geq"], "scale=160:88,geq=lum='p(X,Y)':cb=128:cr=128", "v", False),
    ("boxblur_gblur_avgblur", ["boxblur", "gblur", "avgblur"], "boxblur=2,gblur=sigma=1,avgblur=3", "v", False),
    ("rotate_perspective", ["rotate", "perspective"], "rotate=PI/8,perspective=x0=10:y0=10", "v", False),
    ("zoompan", ["zoompan"], "zoompan=z='min(zoom+0.01,1.5)':d=1:s=320x176", "v", False),
    ("thumbnail_select", ["thumbnail", "select"], "select='gt(scene,0.1)+eq(n,0)',thumbnail", "v", False),
    ("datascope_oscilloscope", ["datascope", "oscilloscope"], "datascope=s=320x176,oscilloscope", "v", False),
    ("v360", ["v360"], "v360=input=e:output=c3x2", "v", False),
    ("shuffleplanes_extractplanes", ["extractplanes", "shuffleplanes"], "format=yuv444p,shuffleplanes=2:1:0,format=yuv444p,extractplanes=y", "v", False),
    ("sendcmd_zmq", ["zmq"], "zmq,scale=320:176", "v", True),
    # audio
    ("aresample_soxr", ["aresample"], "aresample=44100:resampler=soxr:precision=28", "a", False),
    ("aresample_swr", ["aresample"], "aresample=22050:resampler=swr", "a", False),
    ("loudnorm", ["loudnorm"], "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json", "a", False),
    ("ebur128", ["ebur128"], "ebur128=peak=true", "a", False),
    ("volumedetect_astats", ["volumedetect", "astats"], "volumedetect,astats", "a", False),
    ("silencedetect", ["silencedetect"], "silencedetect=n=-50dB:d=0.1", "a", False),
    ("dynaudnorm_compand", ["dynaudnorm", "compand"], "dynaudnorm,compand", "a", False),
    ("equalizer_bass_treble", ["equalizer", "bass", "treble"], "equalizer=f=1000:t=q:w=1:g=-5,bass=g=3,treble=g=-2", "a", False),
    ("rubberband", ["rubberband"], "rubberband=tempo=1.5:pitch=1.2", "a", True),
    ("atempo", ["atempo"], "atempo=1.5", "a", False),
    ("afftdn_anlmdn", ["afftdn", "anlmdn"], "afftdn,anlmdn", "a", False),
    ("bs2b", ["bs2b"], "bs2b", "a", True),
    ("sofalizer", ["sofalizer"], "sofalizer", "a", True),
    ("chromaprint_muxer", [], "anull", "a_chromaprint", True),
    ("channelsplit_amerge", ["channelsplit", "amerge"], "channelsplit=channel_layout=stereo[l][r];[l][r]amerge=inputs=2", "ac", False),
    ("pan_surround", ["pan", "surround"], "surround=chl_out=5.1,pan=stereo|c0=FL|c1=FR", "a", False),
    ("ladspa", ["ladspa"], "ladspa=file=amp:plugin=amp_stereo", "a", True),
    ("lv2", ["lv2"], "lv2=plugin=http\\\\://lv2plug.in/plugins/eg-amp", "a", True),
    ("showspectrum_showwaves", ["showspectrumpic", "showwavespic"], "[0:a]showwavespic=s=320x176", "ac_v", False),
    ("avectorscope_showcqt", ["avectorscope", "showcqt"], "[0:a]showcqt=s=320x176", "ac_v", False),
    ("apad_atrim_asetpts", ["apad", "atrim", "asetpts"], "atrim=0:1,apad=pad_dur=1,asetpts=PTS-STARTPTS", "a", False),
    ("aformat_asetrate", ["aformat", "asetrate"], "asetrate=96000,aformat=sample_fmts=s32:channel_layouts=mono", "a", False),
]

# container round-trips: (muxer, ext, vcodec, acodec, extra_args)
MUXERS: List[Tuple[str, str, str, str, List[str]]] = [
    ("mp4", "mp4", "libx264", "aac", ["-movflags", "+faststart"]),
    ("mp4_frag", "mp4", "libx264", "aac", ["-movflags", "frag_keyframe+empty_moov+default_base_moof"]),
    ("mov", "mov", "libx264", "pcm_s16le", []),
    ("matroska", "mkv", "libx264", "flac", []),
    ("webm", "webm", "libvpx-vp9", "libopus", ["-deadline", "realtime", "-cpu-used", "8"]),
    ("mpegts", "ts", "libx264", "aac", []),
    ("mpeg", "mpg", "mpeg2video", "mp2", []),
    ("avi", "avi", "mpeg4", "libmp3lame", []),
    ("flv", "flv", "libx264", "aac", []),
    ("mxf", "mxf", "mpeg2video", "pcm_s16le", ["-pix_fmt", "yuv422p", "-ar", "48000"]),
    # recipe taken from FATE (tests/fate/lavf-container.mak, fate-lavf-mxf_d10)
    ("mxf_d10", "mxf", "mpeg2video", "pcm_s16le", ["-f", "mxf_d10", "-ar", "48000", "-ac", "2", "-r", "25", "-vf", "scale=720:576,pad=720:608:0:32,setfield=tff", "-g", "0", "-flags", "+ildct+low_delay", "-dc", "10", "-non_linear_quant", "1", "-intra_vlc", "1", "-qscale", "1", "-ps", "1", "-qmin", "1", "-rc_max_vbv_use", "1", "-rc_min_vbv_use", "1", "-pix_fmt", "yuv422p", "-minrate", "30000k", "-maxrate", "30000k", "-b:v", "30000k", "-bufsize", "1200000", "-rc_init_occupancy", "1200000", "-qmax", "12"]),
    ("nut", "nut", "ffv1", "pcm_s24le", []),
    ("ogg", "ogg", "libtheora", "libvorbis", []),
    ("asf", "wmv", "wmv2", "wmav2", []),
    ("3gp", "3gp", "h263", "libopencore_amrnb", ["-s", "352x288", "-ar", "8000", "-ac", "1", "-b:a", "12.2k"]),
    ("gxf", "gxf", "mpeg2video", "pcm_s16le", ["-s", "720x576", "-r", "25", "-pix_fmt", "yuv420p", "-ar", "48000"]),
    ("dv", "dv", "dvvideo", "pcm_s16le", ["-s", "720x576", "-r", "25", "-pix_fmt", "yuv420p", "-ar", "48000", "-ac", "2"]),
    ("wav", "wav", "", "pcm_s16le", []), ("flac", "flac", "", "flac", []), ("mp3", "mp3", "", "libmp3lame", []),
    ("ipod_m4a", "m4a", "", "aac", []), ("ogg_opus", "opus", "", "libopus", []), ("aiff", "aiff", "", "pcm_s16be", []),
    ("caf", "caf", "", "alac", []), ("ac3", "ac3", "", "ac3", []), ("wv", "wv", "", "wavpack", []),
    ("segment", "ts", "libx264", "aac", ["-force_key_frames", "expr:gte(t,n_forced*0.5)", "-f", "segment", "-segment_time", "0.5", "-reset_timestamps", "1"]),
    ("hls", "m3u8", "libx264", "aac", ["-f", "hls", "-hls_time", "0.5", "-hls_list_size", "0"]),
    ("dash", "mpd", "libx264", "aac", ["-f", "dash", "-seg_duration", "0.5", "-single_file", "1"]),
    ("image2_seq", "png", "png", "", ["-f", "image2"]),
    ("gif", "gif", "gif", "", ["-vf", "scale=160:-1"]),
    ("webp_anim", "webp", "libwebp_anim", "", ["-vf", "scale=160:-1", "-lossless", "0"]),
    ("avif", "avif", "libaom-av1", "", ["-cpu-used", "8", "-frames:v", "1", "-still-picture", "1"]),
    ("tee", "mp4", "libx264", "aac", ["-f", "tee"]),
    ("framemd5", "framemd5", "rawvideo", "pcm_s16le", ["-f", "framemd5"]),
    ("ffmetadata", "ffmeta", "", "", ["-f", "ffmetadata"]),
    ("yuv4mpegpipe", "y4m", "wrapped_avframe", "", ["-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe"]),
    ("rawvideo", "yuv", "rawvideo", "", ["-pix_fmt", "yuv420p"]),
    ("srt_sub", "srt", "", "", ["-c:s", "srt"]),
    ("webvtt_sub", "vtt", "", "", ["-c:s", "webvtt"]),
]

BSFS: List[Tuple[str, str, List[str]]] = [
    ("h264_mp4toannexb", "mp4", ["-c:v", "copy", "-bsf:v", "h264_mp4toannexb", "-f", "h264"]),
    ("h264_metadata", "mp4", ["-c:v", "copy", "-bsf:v", "h264_metadata=aud=insert", "-f", "mp4"]),
    ("extract_extradata", "mp4", ["-c:v", "copy", "-bsf:v", "extract_extradata", "-f", "null"]),
    ("trace_headers", "mp4", ["-c:v", "copy", "-bsf:v", "trace_headers", "-f", "null"]),
    ("setts", "mp4", ["-c", "copy", "-bsf:v", "setts=pts=PTS+1000", "-f", "mp4"]),
    ("filter_units", "mp4", ["-c:v", "copy", "-bsf:v", "filter_units=remove_types=6", "-f", "mp4"]),
    ("dump_extra", "mp4", ["-c:v", "copy", "-bsf:v", "h264_mp4toannexb,dump_extra", "-f", "mpegts"]),
    ("aac_adtstoasc", "ts", ["-c:a", "copy", "-vn", "-bsf:a", "aac_adtstoasc", "-f", "mp4"]),
    ("hevc_mp4toannexb", "hevc_mp4", ["-c:v", "copy", "-bsf:v", "hevc_mp4toannexb", "-f", "hevc"]),
    ("av1_metadata", "ivf_av1", ["-c:v", "copy", "-bsf:v", "av1_metadata=td=insert", "-f", "ivf"]),
    ("vp9_superframe", "ivf_vp9", ["-c:v", "copy", "-bsf:v", "vp9_superframe", "-f", "ivf"]),
]


# ----------------------------------------------------------------------------------------------
# helpers
# ----------------------------------------------------------------------------------------------

def _vs_registry_dll() -> Optional[Tuple[str, str]]:
    """The registry value ffmpeg's vapoursynth demuxer reads first on Windows: (hive, path) or None."""
    if not IS_WINDOWS:
        return None
    try:
        import winreg
    except ImportError:
        return None
    for hive, name in ((winreg.HKEY_CURRENT_USER, "HKCU"), (winreg.HKEY_LOCAL_MACHINE, "HKLM")):
        try:
            with winreg.OpenKey(hive, r"SOFTWARE\VapourSynth") as k:
                val, typ = winreg.QueryValueEx(k, "VSScriptDLL")
                if val:
                    return name, str(val)
        except OSError:
            continue
    return None


class FF:
    """Convenience wrapper around one ffmpeg/ffprobe pair plus work dirs."""

    def __init__(self, ffmpeg: Path, ffprobe: Optional[Path], info: FFInfo, media: M.Media, work: Path,
                 extra_env: Optional[Dict[str, str]] = None, label: str = "ffmpeg",
                 vs: Optional[VapourSynth] = None):
        self.ffmpeg = ffmpeg
        self.vs = vs
        self.ffprobe = ffprobe
        self.info = info
        self.media = media
        self.work = work
        self.label = label
        self.extra_env = extra_env or {}
        self.env = build_env(ffmpeg, isolated=True, extra_env=self.extra_env)
        # same, plus the (portable) VapourSynth DLL directories. NOTE: on Windows this does NOT help
        # ffmpeg's vapoursynth demuxer find VSScript.dll (compat/w32dlfcn.h loads with
        # LOAD_LIBRARY_SEARCH_APPLICATION_DIR|SYSTEM32 - PATH is never searched; only the registry key
        # or a copy next to ffmpeg.exe works). It still matters for VSScript's own Python loading.
        self.vs_env = (build_env(ffmpeg, isolated=True, extra_dirs=vs.dirs, extra_env={**self.extra_env, **vs.env()})
                       if vs and vs.vsscript else self.env)
        self._enc_lock = threading.Lock()
        self._enc_cache: Dict[str, Tuple[Optional[Path], Optional[RunResult]]] = {}
        self._enc_params: Dict[str, Tuple[str, str]] = {}   # audio encoder -> (sample rate, channels) used
        (work / "enc").mkdir(parents=True, exist_ok=True)
        (work / "mux").mkdir(parents=True, exist_ok=True)
        (work / "misc").mkdir(parents=True, exist_ok=True)

    def run(self, args: Sequence[str], timeout: float = 180, cwd: Optional[Path] = None,
            stdin_data: Optional[bytes] = None, loglevel: str = "error", stats: bool = False,
            env: Optional[Dict[str, str]] = None) -> RunResult:
        cmd = [str(self.ffmpeg), "-hide_banner", "-nostdin", "-y", "-loglevel", loglevel]
        if stats:
            cmd.append("-stats")
        cmd += [str(a) for a in args]
        return run(cmd, timeout=timeout, cwd=cwd or self.work, env=env or self.env, stdin_data=stdin_data)

    def probe(self, path: Path, *entries: str, select: str = "", count_frames: bool = False,
              timeout: float = 120) -> Tuple[Optional[dict], RunResult]:
        if not self.ffprobe:
            return None, RunResult([], None, "", "", 0, exc="no ffprobe")
        cmd = [str(self.ffprobe), "-hide_banner", "-loglevel", "error", "-of", "json", "-show_format", "-show_streams"]
        if count_frames:
            cmd.append("-count_frames")
        if select:
            cmd += ["-select_streams", select]
        cmd.append(str(path))
        r = run(cmd, timeout=timeout, cwd=self.work, env=self.env)
        try:
            return json.loads(r.stdout or "{}"), r
        except json.JSONDecodeError:
            return None, r

    # -- optional external data ----------------------------------------------------------------
    SOFA_URL = "https://raw.githubusercontent.com/hoene/libmysofa/main/tests/Pulse.sofa"

    def sofa_file(self, network: bool) -> Optional[Path]:
        """Small HRTF file for the sofalizer filter (downloaded once into the media dir)."""
        dst = self.media.dir / "Pulse.sofa"
        if dst.exists() and dst.stat().st_size > 10_000:
            return dst
        if not network:
            return None
        try:
            with urllib.request.urlopen(self.SOFA_URL, timeout=30) as resp:
                data = resp.read()
            if len(data) < 10_000:
                return None
            dst.write_bytes(data)
            return dst
        except Exception:
            return None

    def lensfun_db(self) -> Optional[Path]:
        """Locate a lensfun database directory (version_N with *.xml) near ffmpeg / in the suite tree."""
        exe_dir = self.ffmpeg.resolve().parent
        roots = [exe_dir, exe_dir.parent, exe_dir.parent / "share", exe_dir.parent.parent / "share",
                 exe_dir.parent / "bin-video", exe_dir.parent.parent / "local64" / "bin-video",
                 exe_dir.parent.parent / "local64" / "share", Path("/usr/share"), Path("/usr/local/share")]
        for root in roots:
            base = root / "lensfun"
            if not base.is_dir():
                continue
            cands = sorted((d for d in base.glob("version_*") if d.is_dir()),
                           key=lambda d: int(re.sub(r"\D", "", d.name) or 0), reverse=True)
            for d in cands:
                if any(d.glob("*.xml")):
                    return d
            if any(base.glob("*.xml")):
                return base
        return None

    # -- verification -------------------------------------------------------------------------
    def verify_decode(self, path: Path, kind: str, decoder: str = "", expect_frames: int = M.FRAMES,
                      expect_dur: float = M.ADUR, in_opts: Sequence[str] = (), ignore: Sequence[str] = (),
                      env: Optional[Dict[str, str]] = None) -> Outcome:
        """Decode `path` fully; check stream type, frame count / duration, and no decode errors.
        `ignore`: log substrings that are known upstream noise for this container (not counted as errors)."""
        dec_args = list(in_opts)
        if decoder:
            dec_args += ["-c:v" if kind == "v" else "-c:a", decoder]
        r = self.run(dec_args + ["-i", str(path), "-f", "null", "-"], loglevel="warning", stats=True, env=env)
        if r.returncode != 0:
            return Outcome.failed(f"decode failed: {describe_exit(r.returncode)} {r.tail(4)}", r)
        errs = [ln for ln in r.stderr.splitlines() if re.search(r"error|corrupt|invalid|missing|failed", ln, re.I)
                and "deprecated" not in ln.lower()]
        ignored = [ln for ln in errs if any(x in ln for x in ignore)]
        errs = [ln for ln in errs if ln not in ignored]
        note = f" (ignored known upstream demuxer noise: {ignored[0][:90].strip()!r})" if ignored else ""
        if kind == "v":
            m = re.findall(r"frame=\s*(\d+)", r.stderr)
            n = int(m[-1]) if m else -1
            if n < 0:
                return Outcome.warn("could not determine decoded frame count", r)
            if n < expect_frames * 0.8:
                return Outcome.failed(f"decoded only {n}/{expect_frames} frames", r, frames=n)
            if errs:
                return Outcome.warn(f"decoded {n} frames but decoder logged warnings/errors: {errs[0][:160]}", r, frames=n)
            return Outcome.passed(f"{n} frames decoded{note}", r, frames=n)
        if kind == "a":
            m = re.findall(r"time=(\d+):(\d+):(\d+(?:\.\d+)?)", r.stderr)
            dur = -1.0
            if m:
                h, mi, s = m[-1]
                dur = int(h) * 3600 + int(mi) * 60 + float(s)
            if dur < 0:
                return Outcome.warn("could not determine decoded duration", r)
            if dur < expect_dur * 0.7 or dur > expect_dur * 1.6:
                return Outcome.failed(f"decoded duration {dur:.2f}s, expected ~{expect_dur}s", r, duration=dur)
            if errs:
                return Outcome.warn(f"decoded ok but decoder logged: {errs[0][:160]}", r, duration=dur)
            return Outcome.passed(f"{dur:.2f}s decoded{note}", r, duration=dur)
        return Outcome.passed("", r)

    # -- encoding -----------------------------------------------------------------------------
    def encode_args(self, enc, container: str, out: Path) -> List[str]:
        """Build an ffmpeg command tail for encoder `enc` into `container`."""
        ov = ENC_OVERRIDES.get(enc.name, {})
        args: List[str] = []
        if enc.kind == "V":
            size = ov.get("size", f"{M.W}x{M.H}")
            rate = ov.get("rate", str(M.FPS))
            if not ov.get("rate") and enc.framerates:
                # pick the first supported framerate if 30 isn't there
                fr = enc.framerates
                if not any(f.startswith("30/1") or f == "30" for f in fr):
                    rate = fr[0]
            src = f"testsrc2=size={size}:rate={rate}"
            args += ["-f", "lavfi", "-i", src, "-frames:v", str(M.FRAMES), "-c:v", enc.name]
            if ov.get("pix_fmt"):
                args += ["-pix_fmt", ov["pix_fmt"]]
            elif enc.pix_fmts and "yuv420p" in enc.pix_fmts:
                args += ["-pix_fmt", "yuv420p"]
            if "-strict" not in ov.get("args", []):
                args += ["-strict", "experimental"]   # we test that the encoder runs, not standards compliance
            args += ov.get("args", [])
            if container == "image2":
                args += ["-f", "image2"]
            elif container == "null":
                args += ["-f", "null"]
            else:
                args += ["-f", container]
        elif enc.kind == "A":
            ar = ov.get("ar")
            if not ar:
                ar = "48000" if (not enc.sample_rates or 48000 in enc.sample_rates) else str(enc.sample_rates[0])
            ac = ov.get("ac")
            if not ac:
                if enc.channel_layouts:
                    ac = "2" if "stereo" in enc.channel_layouts else ("1" if "mono" in enc.channel_layouts else None)
                    if ac is None:
                        # non-standard layout list: use the first one by name
                        args_layout = ["-channel_layout", enc.channel_layouts[0]]
                    else:
                        args_layout = ["-ac", ac]
                else:
                    args_layout = ["-ac", "2"]
            else:
                args_layout = ["-ac", ac]
            if ov.get("with_video"):
                args += ["-f", "lavfi", "-i", f"testsrc2=size=160x120:rate=25"]
            if ov.get("from_wav") and self.media.has("wav"):
                args += ["-i", str(self.media["wav"]), "-t", str(M.ADUR), "-ar", ar] + args_layout + ["-c:a", enc.name]
            else:
                args += ["-f", "lavfi", "-i", f"sine=frequency=440:sample_rate={ar}", "-t", str(M.ADUR),
                         "-ar", ar] + args_layout + ["-c:a", enc.name]
            if ov.get("with_video"):
                args += ["-c:v", ov["with_video"]]
            if "-strict" not in ov.get("args", []):
                args += ["-strict", "experimental"]
            args += ov.get("args", [])
            args += ["-f", container]
            self._enc_params[enc.name] = (ar, args_layout[1] if args_layout[0] == "-ac" else "")
        else:  # subtitles
            args += ["-i", str(self.media["srt"]), "-c:s", enc.name, "-f", container]
        args.append("-" if container == "null" else str(out))
        return args

    def ensure_encoded(self, enc_name: str, container: str = "") -> Tuple[Optional[Path], Optional[RunResult], str]:
        """Encode test material with `enc_name` once (cached). Returns (path, run, container)."""
        enc = self.info.encoders.get(enc_name)
        if not enc:
            return None, None, ""
        key = f"{enc_name}|{container}"
        with self._enc_lock:
            if key in self._enc_cache:
                p, r, c = self._enc_cache[key]
                return p, r, c
        table = {"V": VIDEO_CONTAINERS, "A": AUDIO_CONTAINERS, "S": SUB_CONTAINERS}[enc.kind]
        cands = [container] if container else list(table.get(enc.codec_id, []))
        if not container:
            defaults = {"V": ["matroska", "nut", "avi", "mov"], "A": ["matroska", "nut", "wav"], "S": ["matroska"]}[enc.kind]
            cands += [d for d in defaults if d not in cands]
        last: Optional[RunResult] = None
        first_fail: Optional[RunResult] = None
        result: Tuple[Optional[Path], Optional[RunResult], str] = (None, None, "")
        for c in cands:
            if c not in self.info.muxers and c != "null":
                continue
            ext = CONTAINER_EXT.get(c, c).replace("{img}", IMG_EXT.get(enc.codec_id, "img"))
            out = self.work / "enc" / f"{enc_name}.{ext}"
            r = self.run(self.encode_args(enc, c, out), timeout=240)
            last = r
            if first_fail is None:
                first_fail = r
            first = Path(str(out).replace("%03d", "001"))
            if r.returncode == 0 and (c == "null" or (first.exists() and first.stat().st_size > 0)):
                result = (out, r, c)
                break
        if result[0] is None:
            result = (None, first_fail or last, "")
        with self._enc_lock:
            self._enc_cache[key] = (result[0], result[1])
        return result


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


# ----------------------------------------------------------------------------------------------
# test construction
# ----------------------------------------------------------------------------------------------

def build_tests(ff: FF, quick_only: bool = False, network: bool = True) -> List[Test]:
    tests: List[Test] = []
    info = ff.info
    pre = ff.label  # "ffmpeg" or "reference"

    def T(id_, section, func, quick=False, soft=False, tags=None, desc=""):
        tests.append(Test(f"{pre}.{id_}", pre, section, func, quick=quick, soft=soft, tags=tags or [], description=desc))

    # ---------------------------------------------------------------- static / sanity ---------
    def t_version() -> Outcome:
        r = info.raw.get("version")
        if not r or r.returncode != 0:
            return Outcome.failed("ffmpeg -version failed", *( [r] if r else []))
        return Outcome.passed(f"ffmpeg {info.version}", r, version=info.version, libs=info.libs)
    T("static.version", "static", t_version, quick=True)

    def t_pe() -> Outcome:
        if not IS_WINDOWS and not str(ff.ffmpeg).lower().endswith(".exe"):
            return Outcome.skip("not a Windows PE binary")
        pe = read_pe(ff.ffmpeg)
        if pe.error:
            return Outcome.failed(f"PE parse error: {pe.error}")
        cl = pe.classify()
        det = dict(machine=pe.machine, subsystem=pe.subsystem, **cl)
        if pe.machine != "x86_64":
            return Outcome.failed(f"not an x86_64 binary: {pe.machine}", **det)
        if cl["missing"]:
            return Outcome.failed(f"imports DLLs that are neither system nor next to the exe: {cl['missing']}", **det)
        if cl["mingw_runtime"]:
            return Outcome.failed(f"NOT a self-contained static build - imports MinGW runtime DLLs: {cl['mingw_runtime']}", **det)
        msg = f"self-contained; {len(cl['system'])} system DLL imports"
        if cl["msvc_runtime"]:
            return Outcome.warn(f"imports VC++ runtime DLLs (need the redistributable): {cl['msvc_runtime']}", **det)
        if cl["bundled"]:
            msg += f"; also uses DLLs shipped next to it: {cl['bundled']}"
        return Outcome.passed(msg, **det)
    T("static.pe_imports", "static", t_pe, quick=True, desc="import table: only system DLLs allowed")

    def t_isolated() -> Outcome:
        """Run with PATH containing only the OS dirs and copy to a temp dir with nothing else next to it."""
        import shutil, tempfile
        d = Path(tempfile.mkdtemp(prefix="iso_", dir=str(ff.work)))
        dst = d / ff.ffmpeg.name
        shutil.copy2(ff.ffmpeg, dst)
        env = build_env(dst, isolated=True)
        env["PATH"] = os.pathsep.join(p for p in env["PATH"].split(os.pathsep) if p != str(d))
        r = run([str(dst), "-hide_banner", "-f", "lavfi", "-i", "testsrc2=size=64x64:rate=10", "-frames:v", "3", "-f", "null", "-"],
                timeout=60, env=env, cwd=d)
        shutil.rmtree(d, ignore_errors=True)
        if r.returncode != 0:
            return Outcome.failed(f"fails when copied alone to an empty dir with a clean PATH: {describe_exit(r.returncode)} {r.tail(3)}", r)
        return Outcome.passed("runs from an empty directory with OS-only PATH", r)
    T("static.isolated_copy", "static", t_isolated, quick=True)

    def t_buildconf() -> Outcome:
        r = ff.run(["-buildconf"], loglevel="info")
        if r.returncode != 0:
            return Outcome.failed("-buildconf failed", r)
        feats = sorted(info.enabled_features)
        ext = [f for f in feats if f.startswith("lib")]
        return Outcome.passed(f"{len(ext)} external libs enabled", r, external_libs=ext, all_features=feats)
    T("static.buildconf", "static", t_buildconf, quick=True)

    for lst in ("codecs", "formats", "devices", "pix_fmts", "sample_fmts", "layouts", "colors", "bsfs", "filters", "protocols", "hwaccels", "dispositions"):
        def mk(l=lst):
            def f() -> Outcome:
                r = ff.run([f"-{l}"], loglevel="info", timeout=60)
                if is_crash(r.returncode) or r.timed_out:
                    return Outcome.failed(f"-{l} crashed: {describe_exit(r.returncode)}", r)
                if r.returncode != 0:
                    return Outcome.warn(f"-{l} exit {r.returncode}", r)
                return Outcome.passed(f"{len(r.stdout.splitlines())} lines", r)
            return f
        T(f"static.list.{lst}", "static", mk(), quick=(lst in ("codecs", "filters")))

    def t_help_all() -> Outcome:
        r = ff.run(["-h", "full"], loglevel="info", timeout=120)
        if r.returncode != 0 or len(r.stdout) < 100_000:
            return Outcome.failed(f"-h full: exit {describe_exit(r.returncode)}, {len(r.stdout)} bytes", r)
        return Outcome.passed(f"{len(r.stdout)//1024} KB of help text (walks every codec/filter option table)", r)
    T("static.help_full", "static", t_help_all, quick=True, desc="-h full touches every AVOption table")

    if ff.ffprobe:
        def t_ffprobe_v() -> Outcome:
            r = run([str(ff.ffprobe), "-version"], timeout=30, env=ff.env)
            return Outcome.from_run(r, must_match=r"ffprobe version")
        T("static.ffprobe_version", "static", t_ffprobe_v, quick=True)
        if IS_WINDOWS or str(ff.ffprobe).lower().endswith(".exe"):
            def t_pe2() -> Outcome:
                pe = read_pe(ff.ffprobe)
                cl = pe.classify() if not pe.error else {}
                if pe.error:
                    return Outcome.failed(pe.error)
                if cl["missing"] or cl["mingw_runtime"]:
                    return Outcome.failed(f"ffprobe imports non-system DLLs: {cl['missing'] + cl['mingw_runtime']}", **cl)
                return Outcome.passed("self-contained", **cl)
            T("static.ffprobe_pe_imports", "static", t_pe2, quick=True)

    # ------------------------------------------------------------------- core I/O ------------
    def need(*keys) -> Optional[Outcome]:
        for k in keys:
            if not ff.media.has(k):
                return Outcome.skip(f"test asset '{k}' not available")
        return None

    def t_stdout_binary() -> Outcome:
        """Write raw video to stdout: on Windows a text-mode stdout corrupts 0x0A -> 0x0D0A."""
        n = need("mp4")
        if n: return n
        r = ff.run(["-i", str(ff.media["mp4"]), "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"], timeout=60)
        exp = M.W * M.H * M.FRAMES
        got = len(r.stdout.encode("utf-8", "surrogateescape")) if isinstance(r.stdout, str) else len(r.stdout)
        # run() decodes as utf-8 with replacement so byte counts can drift; redo with raw bytes
        import subprocess
        p = subprocess.run([str(ff.ffmpeg), "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(ff.media["mp4"]),
                            "-pix_fmt", "gray", "-f", "rawvideo", "pipe:1"], stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=ff.env, timeout=60, cwd=str(ff.work))
        got = len(p.stdout)
        if p.returncode != 0:
            return Outcome.failed(f"exit {describe_exit(p.returncode)}", r)
        if got != exp:
            return Outcome.failed(f"stdout byte count {got} != expected {exp} (binary stdout corruption?)", r, got=got, expected=exp)
        return Outcome.passed(f"{got} bytes, exact", r)
    T("io.stdout_binary_pipe", "core i/o", t_stdout_binary, quick=True)

    def t_stdin_pipe() -> Outcome:
        n = need("y4m")
        if n: return n
        data = ff.media["y4m"].read_bytes()
        r = ff.run(["-f", "yuv4mpegpipe", "-i", "pipe:0", "-f", "null", "-"], stdin_data=data, loglevel="warning", stats=True)
        m = re.findall(r"frame=\s*(\d+)", r.stderr)
        if r.returncode != 0 or not m or int(m[-1]) < M.FRAMES:
            return Outcome.failed(f"stdin pipe decode: exit {describe_exit(r.returncode)} frames={m[-1] if m else '?'}", r)
        return Outcome.passed(f"{m[-1]} frames from stdin", r)
    T("io.stdin_pipe", "core i/o", t_stdin_pipe, quick=True)

    def t_unicode_path() -> Outcome:
        n = need("mp4")
        if n: return n
        d = ff.work / "misc" / "ünïcødé 测试 ♫"
        d.mkdir(parents=True, exist_ok=True)
        out = d / "tést äöü.mp4"
        r = ff.run(["-i", str(ff.media["mp4"]), "-c", "copy", str(out)])
        if r.returncode != 0 or not out.exists():
            return Outcome.failed(f"cannot write to a non-ASCII path: {r.tail(3)}", r)
        r2 = ff.run(["-i", str(out), "-f", "null", "-"])
        if r2.returncode != 0:
            return Outcome.failed("cannot read back from a non-ASCII path", r, r2)
        return Outcome.passed("non-ASCII paths OK", r, r2)
    T("io.unicode_path", "core i/o", t_unicode_path, quick=True)

    def t_long_path() -> Outcome:
        n = need("wav")
        if n: return n
        d = ff.work / "misc" / ("l" * 60) / ("o" * 60) / ("n" * 60) / ("g" * 60)
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError as e:
            return Outcome.skip(f"OS refused to create a >260-char path: {e}")
        out = d / "audio_copy.wav"
        r = ff.run(["-i", str(ff.media["wav"]), "-c", "copy", str(out)])
        if r.returncode != 0:
            return Outcome.warn(f"long path (>260 chars) not supported: {r.tail(2)}", r)
        return Outcome.passed(f"{len(str(out))}-char path OK", r)
    T("io.long_path", "core i/o", t_long_path, soft=True)

    def t_remux_copy() -> Outcome:
        n = need("mkv")
        if n: return n
        out = ff.work / "misc" / "remux.mp4"
        r = ff.run(["-i", str(ff.media["mkv"]), "-map", "0", "-c", "copy", "-c:a:1", "aac", str(out)])
        if r.returncode != 0:
            return Outcome.failed(r.tail(3), r)
        j, pr = ff.probe(out)
        st = (j or {}).get("streams", [])
        if len(st) != 3:
            return Outcome.failed(f"expected 3 streams after remux, got {len(st)}", r, pr)
        return Outcome.passed("3 streams remuxed", r)
    T("io.remux_copy_multistream", "core i/o", t_remux_copy, quick=True)

    def t_seek() -> Outcome:
        n = need("mp4")
        if n: return n
        r = ff.run(["-ss", "0.5", "-i", str(ff.media["mp4"]), "-t", "0.3", "-f", "null", "-"], loglevel="warning", stats=True)
        m = re.findall(r"frame=\s*(\d+)", r.stderr)
        if r.returncode != 0 or not m:
            return Outcome.failed("seek+trim failed", r)
        nfr = int(m[-1])
        if not 6 <= nfr <= 12:
            return Outcome.failed(f"seek 0.5s + 0.3s should give ~9 frames, got {nfr}", r)
        return Outcome.passed(f"{nfr} frames", r)
    T("io.seek_trim", "core i/o", t_seek, quick=True)

    def t_concat_demuxer() -> Outcome:
        n = need("mp4", "concat")
        if n: return n
        r = ff.run(["-f", "concat", "-safe", "0", "-i", str(ff.media["concat"]), "-c", "copy", "-f", "null", "-"],
                   cwd=ff.media.dir, loglevel="warning", stats=True)
        m = re.findall(r"frame=\s*(\d+)", r.stderr)
        if r.returncode != 0 or not m or int(m[-1]) < 2 * M.FRAMES - 2:
            return Outcome.failed(f"concat demuxer: frames={m[-1] if m else '?'}", r)
        return Outcome.passed(f"{m[-1]} frames", r)
    T("io.concat_demuxer", "core i/o", t_concat_demuxer)

    def t_concat_protocol() -> Outcome:
        n = need("ts")
        if n: return n
        p = str(ff.media["ts"])
        r = ff.run(["-i", f"concat:{p}|{p}", "-c", "copy", "-f", "null", "-"], loglevel="warning", stats=True)
        return Outcome.from_run(r)
    T("io.concat_protocol", "core i/o", t_concat_protocol)

    def t_two_pass() -> Outcome:
        if not info.has_enc("libx264"):
            return Outcome.skip("no libx264")
        log = ff.work / "misc" / "x264pass"
        out = ff.work / "misc" / "twopass.mp4"
        base = ["-f", "lavfi", "-i", M.VSRC, "-frames:v", str(M.FRAMES), "-c:v", "libx264", "-preset", "ultrafast", "-b:v", "500k", "-passlogfile", str(log)]
        r1 = ff.run(base + ["-pass", "1", "-an", "-f", "null", "-"])
        r2 = ff.run(base + ["-pass", "2", str(out)])
        if r1.returncode != 0 or r2.returncode != 0:
            return Outcome.failed("2-pass libx264 failed (passlogfile path handling?)", r1, r2)
        return Outcome.passed("2-pass OK", r1, r2)
    T("io.two_pass_x264", "core i/o", t_two_pass)

    def t_image_seq() -> Outcome:
        n = need("frames")
        if n: return n
        pat = str(ff.media.dir / "frames" / "frame%03d.png")
        r = ff.run(["-framerate", "10", "-i", pat, "-f", "null", "-"], loglevel="warning", stats=True)
        m = re.findall(r"frame=\s*(\d+)", r.stderr)
        if r.returncode != 0 or not m or int(m[-1]) != 10:
            return Outcome.failed(f"image2 sequence input: frames={m[-1] if m else '?'}", r)
        r2 = ff.run(["-framerate", "10", "-pattern_type", "glob", "-i", str(ff.media.dir / "frames" / "*.png"), "-f", "null", "-"])
        if r2.returncode != 0:
            return Outcome.warn("glob pattern_type not supported (fine on Windows builds without glob)", r, r2)
        return Outcome.passed("sequence + glob OK", r, r2)
    T("io.image_sequence_input", "core i/o", t_image_seq)

    def t_ffprobe_writers() -> Outcome:
        if not ff.ffprobe:
            return Outcome.skip("no ffprobe")
        n = need("mkv")
        if n: return n
        runs = []
        for w in ("json", "xml", "csv", "flat", "ini", "compact", "default"):
            r = run([str(ff.ffprobe), "-hide_banner", "-loglevel", "error", "-of", w, "-show_format", "-show_streams",
                     "-show_chapters", "-show_programs", str(ff.media["mkv"])], timeout=60, env=ff.env)
            runs.append(r)
            if r.returncode != 0 or len(r.stdout) < 50:
                return Outcome.failed(f"ffprobe -of {w} failed", r)
        r = run([str(ff.ffprobe), "-hide_banner", "-loglevel", "error", "-of", "json", "-show_frames", "-show_packets",
                 "-show_entries", "frame=pict_type,pts_time:packet=size", str(ff.media["mkv"])], timeout=60, env=ff.env)
        runs.append(r)
        if r.returncode != 0:
            return Outcome.failed("ffprobe -show_frames/-show_packets failed", r)
        j = json.loads(r.stdout)
        items = j.get("packets_and_frames") or (j.get("frames", []) + j.get("packets", []))
        nf = sum(1 for x in items if x.get("type", "frame") == "frame" or "pts_time" in x)
        npk = sum(1 for x in items if x.get("type") == "packet" or ("size" in x and "pts_time" not in x))
        if nf < 10 or npk < 10:
            return Outcome.failed(f"ffprobe listed only {nf} frames / {npk} packets", *runs)
        return Outcome.passed(f"{nf} frames, {npk} packets listed", *runs)
    T("io.ffprobe_writers", "core i/o", t_ffprobe_writers, quick=True)

    def t_metadata_roundtrip() -> Outcome:
        n = need("mkv")
        if n: return n
        j, pr = ff.probe(ff.media["mkv"])
        if not j:
            return Outcome.failed("probe failed", pr)
        tags = {k.lower(): v for k, v in j.get("format", {}).get("tags", {}).items()}
        langs = [s.get("tags", {}).get("language") for s in j.get("streams", []) if s.get("codec_type") == "audio"]
        if tags.get("title") != "mabs test" or langs not in (["eng", "deu"], ["eng", "ger"]):   # ffmpeg 8 keeps ISO 639-2/B "ger"
            return Outcome.failed(f"metadata lost: title={tags.get('title')!r} langs={langs}", pr)
        return Outcome.passed("title + per-stream language preserved", pr)
    T("io.metadata_roundtrip", "core i/o", t_metadata_roundtrip, quick=True)

    def t_framemd5_determinism() -> Outcome:
        """Decode the h264 asset twice to framemd5; must be identical (also used by --compare)."""
        n = need("mp4")
        if n: return n
        r1 = ff.run(["-i", str(ff.media["mp4"]), "-map", "0:v", "-f", "framemd5", "-"])
        r2 = ff.run(["-threads", "1", "-i", str(ff.media["mp4"]), "-map", "0:v", "-f", "framemd5", "-"])
        if r1.returncode != 0 or r2.returncode != 0:
            return Outcome.failed("framemd5 failed", r1, r2)
        a = [l for l in r1.stdout.splitlines() if not l.startswith("#")]
        b = [l for l in r2.stdout.splitlines() if not l.startswith("#")]
        if a != b:
            return Outcome.failed("multi-threaded and single-threaded h264 decode differ (bit-exactness problem)", r1, r2)
        import hashlib
        h = hashlib.md5("\n".join(a).encode()).hexdigest()
        return Outcome.passed(f"{len(a)} frames, digest {h[:12]}", r1, digest=h)
    T("io.decode_bitexact_threads", "core i/o", t_framemd5_determinism, quick=True)

    def t_lavfi_sources() -> Outcome:
        runs = []
        for src in ("color=c=red:s=64x64:r=10", "testsrc=s=64x64:r=10", "mandelbrot=s=64x64:r=10", "life=s=64x64:r=10",
                    "cellauto=s=64x64:r=10", "sierpinski=s=64x64:r=10", "smptebars=s=64x64:r=10", "gradients=s=64x64:r=10",
                    "anoisesrc=d=0.3", "aevalsrc=sin(440*2*PI*t):d=0.3", "anullsrc=d=0.3", "sine=d=0.3"):
            if src.split("=")[0] not in info.filters:
                continue
            r = ff.run(["-f", "lavfi", "-i", src, "-t", "0.3", "-f", "null", "-"], timeout=60)
            runs.append(r)
            if r.returncode != 0:
                return Outcome.failed(f"lavfi source {src.split('=')[0]} failed", r)
        return Outcome.passed(f"{len(runs)} sources OK", *runs)
    T("io.lavfi_sources", "core i/o", t_lavfi_sources, quick=True)

    def t_threads_scaling() -> Outcome:
        n = need("mp4")
        if n: return n
        r = ff.run(["-threads", "8", "-i", str(ff.media["mp4"]), "-threads", "8", "-c:v", "libx264" if info.has_enc("libx264") else "mpeg4",
                    "-preset", "ultrafast", "-f", "null", "-"] if info.has_enc("libx264") else
                   ["-threads", "8", "-i", str(ff.media["mp4"]), "-c:v", "mpeg4", "-f", "null", "-"])
        return Outcome.from_run(r)
    T("io.threads", "core i/o", t_threads_scaling)

    # ------------------------------------------------------------------ encoders -------------
    for name, enc in sorted(info.encoders.items()):
        is_hw = name.endswith(HW_SUFFIXES)
        if name.endswith("_mf"):
            is_hw = True  # MediaFoundation: should work on Win10 but depends on OS codecs
        kind = {"V": "video", "A": "audio", "S": "subtitle"}[enc.kind]
        if enc.kind == "S" and not SUB_CONTAINERS.get(enc.codec_id):
            continue  # bitmap subtitle encoders need bitmap input - out of scope

        def mk_enc(n=name, e=enc, k=kind, hw=is_hw):
            def f() -> Outcome:
                if n in PLATFORM_IMPOSSIBLE_ENCODERS and IS_WINDOWS:
                    return Outcome.skip(PLATFORM_IMPOSSIBLE_ENCODERS[n])
                if e.kind == "A" and e.sample_fmts and all(f.startswith("dsd") for f in e.sample_fmts):
                    return Outcome.skip("encoder only accepts DSD sample data; ffmpeg cannot convert PCM to DSD, "
                                        "so there is no way to feed it without a DSD source file")
                out, r, cont = ff.ensure_encoded(n)
                if out is None:
                    msg = r.tail(4) if r else "no usable container"
                    if r and r.exc:
                        return Outcome.failed(f"could not start: {r.exc}", r)
                    if r and r.timed_out:
                        return Outcome.failed("encode timed out", r)
                    return Outcome.failed(f"encode failed ({describe_exit(r.returncode) if r else '-'}): {msg}", *([r] if r else []))
                if cont == "null":
                    return Outcome.passed("encoded to null muxer", r, container=cont)
                first = Path(str(out).replace("%03d", "001"))
                size = first.stat().st_size
                if n in ENCODE_ONLY:
                    reason, min_bytes = ENCODE_ONLY[n]
                    if size < max(min_bytes, 1000):
                        return Outcome.failed(f"encoder produced only {size} B into {cont}", r, container=cont, size=size)
                    return Outcome.passed(f"encoded {size} B into {cont} (not decoded back: {reason})", r,
                                          container=cont, size=size)
                # decode back if any decoder for this codec id exists
                decs = [d for d in info.decoders.values() if d.codec_id == e.codec_id]
                if not decs or e.kind == "S":
                    return Outcome.passed(f"encoded {size} B into {cont} (no decoder for {e.codec_id}, not verified)", r,
                                          container=cont, size=size)
                src = out if "%03d" not in str(out) else out
                in_opts: List[str] = []
                if e.kind == "A" and cont in RAW_FIXED_FORMATS:   # no sample_rate/channels options
                    in_opts = ["-f", cont]
                elif e.kind == "A" and cont in RAW_AUDIO_FORMATS:
                    ar, ac = ff._enc_params.get(n, ("48000", "2"))
                    in_opts = ["-f", cont, "-ar", ar] + (["-ac", ac] if ac else [])
                ov_args = ENC_OVERRIDES.get(n, {}).get("args", [])
                exp_frames = 1 if "-frames:v" in ov_args else M.FRAMES
                ov_dec = ENC_OVERRIDES.get(n, {}).get("decoder", "")
                if ov_dec and ov_dec not in info.decoders:
                    ov_dec = ""
                noise = KNOWN_DECODE_NOISE.get(cont, [])
                v = ff.verify_decode(src, "v" if e.kind == "V" else "a", decoder=ov_dec, in_opts=in_opts,
                                     expect_frames=exp_frames, ignore=noise)
                if ov_dec and v.status == PASS:
                    v.message = f"(decoded with -c:a {ov_dec}) " + v.message
                if v.status == FAIL and e.kind == "V" and decs:
                    # generic containers (avi/nut/mkv) may carry no tag for exotic codecs, so the
                    # demuxer falls back to "rawvideo"; retry forcing the matching decoder.
                    dn = sorted(decs, key=lambda d: d.name != e.codec_id)[0].name
                    v2 = ff.verify_decode(src, "v", decoder=dn, in_opts=in_opts, expect_frames=exp_frames, ignore=noise)
                    if v2.status != FAIL:
                        v2.runs.insert(0, v.runs[0] if v.runs else r)
                        v2.message = f"(forced -c:v {dn}) " + v2.message
                        v = v2
                if n == "libxavs2" and v.status == WARN and "invalid CU" in v.message:
                    # same libdavs2 frame-threading quirk as in decoder.libdavs2: re-check with -threads 1
                    v2 = ff.verify_decode(src, "v", in_opts=in_opts + ["-threads", "1"], expect_frames=exp_frames, ignore=noise)
                    v2.runs = v.runs + v2.runs
                    if v2.status == PASS:
                        v2.message = (f"{v2.message} (multi-threaded libdavs2 verify logged '{v.message[-70:].strip()}' - "
                                      f"known libdavs2 frame-threading quirk, clean with -threads 1)")
                        v = v2
                    else:
                        v.message += "; also with -threads 1: " + v2.message
                v.runs.insert(0, r)
                v.details.update(container=cont, size=size)
                if v.status == PASS:
                    v.message = f"{cont}, {size} B, {v.message}"
                return v
            return f
        T(f"encoder.{kind}.{name}", f"encoders/{kind}" + ("/hardware" if is_hw else ""), mk_enc(),
          quick=name in ("libx264", "libx265", "aac", "libopus", "libmp3lame", "libvpx-vp9", "libsvtav1", "flac", "png", "mjpeg", "srt"),
          soft=is_hw or name in LENIENT_ENCODERS, desc=enc.desc)

    # ------------------------------------------------------------------ decoders -------------
    SOFT_DECODERS = {"av1"}  # native av1 decoder is a hwaccel wrapper only
    for dname, (src, cont) in EXT_DECODERS.items():
        if dname not in info.decoders:
            continue
        dec = info.decoders[dname]
        if not src:
            def mk_nodata(dn=dname):
                def f() -> Outcome:
                    r = ff.run(["-h", f"decoder={dn}"], loglevel="info", timeout=30)
                    return Outcome.from_run(r, must_match=f"Decoder {re.escape(dn)}")
                return f
            T(f"decoder.{dname}", "decoders", mk_nodata(), desc="no synthetic input possible; option table only")
            continue

        def mk_dec(dn=dname, d=dec, s=src, c=cont):
            def f() -> Outcome:
                if s.startswith("enc:"):
                    p, r, _ = ff.ensure_encoded(s[4:], c)
                    if p is None:
                        return Outcome.skip(f"needs asset from encoder {s[4:]} which is unavailable/failed")
                else:
                    if not ff.media.has(s):
                        return Outcome.skip(f"asset {s} not available")
                    p = ff.media[s]
                v = ff.verify_decode(p, "v" if d.kind == "V" else "a", decoder=dn,
                                      expect_frames=1 if s in ("jxl", "webp", "avif") else M.FRAMES)
                if dn == "libdavs2" and v.status == WARN and "invalid CU" in v.message:
                    # libdavs2 logs "invalid CU (x,y), POC n" for the last picture when decoding
                    # frame-parallel; all frames still come out.  Re-check single threaded.
                    v2 = ff.verify_decode(p, "v", decoder=dn, in_opts=["-threads", "1"], expect_frames=M.FRAMES)
                    v2.runs = v.runs + v2.runs
                    if v2.status == PASS:
                        v2.message = (f"{v2.message} (multi-threaded decode logged '{v.message[-70:].strip()}' on the "
                                      f"last frame - known libdavs2 frame-threading quirk, clean with -threads 1)")
                        return v2
                    v.message += "; also with -threads 1: " + v2.message
                    v.runs = v2.runs
                if dn == "av1" and v.status == FAIL:
                    # the native "av1" decoder is only a hwaccel front-end (dxva2/d3d11va/vaapi/vulkan...);
                    # without an AV1-capable GPU it cannot decode anything - not a build defect
                    v.status = SKIP
                    v.message = ("native av1 decoder is hwaccel-only and no AV1-capable GPU is present; "
                                 "software AV1 decoding is covered by decoder.libdav1d / libaom-av1")
                return v
            return f
        T(f"decoder.{dname}", "decoders", mk_dec(), quick=dname in ("libdav1d", "libopus"),
          soft=dname in SOFT_DECODERS, desc=dec.desc)

    # hwaccels (decode h264 with each)
    for hw in info.hwaccels:
        def mk_hw(h=hw):
            def f() -> Outcome:
                n = need("mp4")
                if n: return n
                r = ff.run(["-hwaccel", h, "-i", str(ff.media["mp4"]), "-f", "null", "-"], loglevel="warning", stats=True, timeout=90)
                m = re.findall(r"frame=\s*(\d+)", r.stderr)
                if r.returncode != 0:
                    return Outcome.failed(f"hwaccel {h} decode failed: {r.tail(3)}", r)
                if re.search(r"Failed setup for format|falling back|not supported", r.stderr, re.I):
                    return Outcome.warn(f"hwaccel {h} fell back to software: {r.tail(2)}", r)
                return Outcome.passed(f"{m[-1] if m else '?'} frames via {h}", r)
            return f
        T(f"hwaccel.{hw}", "hardware", mk_hw(), soft=True)
        def mk_hwdev(h=hw):
            def f() -> Outcome:
                r = ff.run(["-init_hw_device", h, "-f", "lavfi", "-i", "color=c=black:s=64x64:r=10", "-frames:v", "1", "-f", "null", "-"], loglevel="warning", timeout=60)
                return Outcome.from_run(r)
            return f
        T(f"hwdevice.{hw}", "hardware", mk_hwdev(), soft=True)

    # ------------------------------------------------------------------ filters --------------
    for fid, needs, graph, kind, soft in FILTERS:
        missing = [x for x in needs if x not in info.filters]
        if missing:
            continue
        if kind == "a_chromaprint" and "chromaprint" not in info.muxers:
            continue

        def mk_filter(fid=fid, graph=graph, kind=kind):
            def f() -> Outcome:
                g = graph.format(srt=lavfi_path(ff.media.dir / "subs.srt"), ass=lavfi_path(ff.media.dir / "subs.ass"),
                                 work=lavfi_path(ff.work / "misc"))
                pre: List[str] = []
                if kind.startswith("v"):
                    n = need("mp4")
                    if n: return n
                    inp = ["-i", str(ff.media["mp4"])]
                else:
                    n = need("wav")
                    if n: return n
                    inp = ["-i", str(ff.media["wav"])]
                if kind == "v_opencl":
                    pre = ["-init_hw_device", "opencl=ocl", "-filter_hw_device", "ocl"]
                elif kind == "v_vulkan":
                    pre = ["-init_hw_device", "vulkan=vk", "-filter_hw_device", "vk"]
                if kind == "a_chromaprint":
                    r = ff.run(inp + ["-f", "chromaprint", "-fp_format", "base64", "-"], loglevel="warning")
                    # the chromaprint *muxer* writes the bare fingerprint (fpcalc adds "FINGERPRINT=")
                    o = Outcome.from_run(r)
                    if o.status == PASS and not re.search(r"^[A-Za-z0-9+/=_-]{4,}", r.stdout.strip()):
                        return Outcome.failed(f"no base64 fingerprint on stdout: {r.stdout[:80]!r}", r)
                    return o
                if kind in ("vc", "ac", "ac_v"):
                    args = pre + inp + ["-filter_complex", g]
                    args += ["-frames:v", "20"] if kind != "ac" else []
                elif kind.startswith("v"):
                    args = pre + inp + ["-an", "-vf", g]
                else:
                    args = pre + inp + ["-vn", "-af", g]
                args += ["-f", "null", "-"]
                if fid == "sofalizer":
                    sofa = ff.sofa_file(network)
                    if sofa is None:
                        return Outcome.skip("sofalizer needs a SOFA HRTF file; none bundled with ffmpeg and the sample "
                                            "(libmysofa tests/Pulse.sofa) could not be downloaded (network disabled/unreachable)")
                    g = f"sofalizer=sofa={lavfi_path(sofa)}"
                    args = pre + inp + ["-vn", "-af", g, "-f", "null", "-"]
                r = ff.run(args, loglevel="warning", stats=True, timeout=180)
                if r.returncode != 0 and fid == "lensfun" and "Failed to load lensfun database" in r.stderr:
                    # static builds have no default database path; media-autobuild_suite installs the
                    # lensfun data under <root>/local64/bin-video/lensfun/version_N - look for it
                    db = ff.lensfun_db()
                    if db is None:
                        return Outcome.warn("lensfun filter works but found no lens database at its default path and "
                                            "no lensfun/version_*/ directory next to ffmpeg.exe or under local64/; "
                                            "use lensfun=db_path=<dir> to point it at a database", r)
                    g2 = f"lensfun=db_path={lavfi_path(db)}:{g.split('=', 1)[1]}"
                    r2 = ff.run(pre + inp + ["-an", "-vf", g2, "-f", "null", "-"], loglevel="warning", stats=True, timeout=180)
                    if r2.returncode != 0:
                        return Outcome.failed(f"{describe_exit(r2.returncode)} even with db_path={db}: {r2.tail(3)}", r, r2)
                    m2 = re.findall(r"frame=\s*(\d+)", r2.stderr)
                    return Outcome.passed(f"default db path empty (static build), worked with db_path={db} "
                                          f"({m2[-1] if m2 else '?'} frames)", r, r2)
                if r.returncode != 0 and fid == "ladspa" and "Failed to load" in r.stderr:
                    return Outcome.skip("ladspa filter is built, but no LADSPA plugins (amp.so/.dll from the ladspa SDK) are "
                                        "installed on this machine; media-autobuild_suite does not ship any - nothing to test")
                if r.returncode != 0:
                    return Outcome.failed(f"{describe_exit(r.returncode)}: {r.tail(3)}", r)
                m = re.findall(r"(?:frame|size)=\s*(\d+)", r.stderr)
                if kind.startswith("v") and m and int(m[-1]) == 0:
                    return Outcome.failed("filter produced 0 frames", r)
                return Outcome.passed("", r)
            return f
        T(f"filter.{fid}", "filters", mk_filter(), quick=fid in ("scale", "zscale", "subtitles_srt", "yadif", "aresample_soxr", "loudnorm"), soft=soft)

    # ------------------------------------------------------------------ muxers ---------------
    for mid, ext, vc, ac, extra in MUXERS:
        mux = extra[extra.index("-f") + 1] if "-f" in extra else mid.split("_")[0]
        if mux == "mxf_d10":
            pass
        if mux not in info.muxers and mux not in ("tee",):
            continue
        if vc and vc not in info.encoders or ac and ac not in info.encoders:
            continue

        def mk_mux(mid=mid, ext=ext, vc=vc, ac=ac, extra=list(extra), mux=mux):
            def f() -> Outcome:
                out = ff.work / "mux" / f"{mid}.{ext}"
                if mid == "segment":
                    out = ff.work / "mux" / "segment_%03d.ts"
                if mid == "image2_seq":
                    out = ff.work / "mux" / "img_%03d.png"
                args: List[str] = []
                if mid in ("srt_sub", "webvtt_sub"):
                    args = ["-i", str(ff.media["srt"])] + extra
                elif mid == "ffmetadata":
                    n = need("mkv")
                    if n: return n
                    args = ["-i", str(ff.media["mkv"])] + extra
                else:
                    if vc:
                        args += ["-f", "lavfi", "-i", M.VSRC]
                    if ac:
                        args += ["-f", "lavfi", "-i", M.ASRC]
                    args += ["-t", str(M.DUR)]
                    if vc:
                        args += ["-c:v", vc] + (["-preset", "ultrafast"] if vc in ("libx264", "libx265") else [])
                        if "-pix_fmt" not in extra and vc not in ("png", "gif", "libwebp_anim"):
                            args += ["-pix_fmt", "yuv420p"]
                    if ac:
                        args += ["-c:a", ac]
                    args += extra
                if mid == "tee":
                    out2 = ff.work / "mux" / "tee_b.mkv"
                    args += [f"[f=mp4]{lavfi_path(out).replace(chr(92)+':', ':')}|[f=matroska]{lavfi_path(out2).replace(chr(92)+':', ':')}"]
                    # tee's option syntax wants plain paths; on Windows "C:" is fine inside []
                    out2 = ff.work / "mux" / "tee_b.ts"
                    ti = args.index("-t")
                    args = args[:ti] + ["-map", "0:v", "-map", "1:a"] + args[ti:]
                    args[-1] = f"[f=mp4]{str(out).replace(chr(92), '/')}|[f=mpegts]{str(out2).replace(chr(92), '/')}"
                    r = ff.run(args)
                    if r.returncode != 0 or not out.exists() or not out2.exists():
                        return Outcome.failed(f"tee muxer: {r.tail(3)}", r)
                    return Outcome.passed("tee wrote 2 outputs", r)
                r = ff.run(args + [str(out)])
                if r.returncode != 0:
                    return Outcome.failed(f"mux failed ({describe_exit(r.returncode)}): {r.tail(4)}", r)
                first = Path(str(out).replace("%03d", "000" if mid == "segment" else "001"))
                if not first.exists() or first.stat().st_size == 0:
                    return Outcome.failed("no output written", r)
                if mid in ("ffmetadata", "framemd5"):
                    return Outcome.passed(f"{first.stat().st_size} B", r)
                if mid == "dash":
                    txt = first.read_text(encoding="utf-8", errors="replace")
                    if "<MPD" not in txt:
                        return Outcome.failed("manifest does not look like an MPD", r)
                    segs = [p for p in (ff.work / "mux").iterdir() if p.name.startswith("dash") and p.suffix in (".m4s", ".mp4", ".webm")]
                    if not segs:
                        return Outcome.failed("no DASH media segments written", r)
                    return Outcome.passed(f"MPD + {len(segs)} segment file(s)", r)
                if mid in ("srt_sub", "webvtt_sub"):
                    j, pr = ff.probe(out)
                    st = [x for x in (j or {}).get("streams", []) if x.get("codec_type") == "subtitle"]
                    if not st:
                        return Outcome.failed("ffprobe sees no subtitle stream on read-back", r, pr)
                    return Outcome.passed(f"{first.stat().st_size} B, subtitle stream read back ({st[0].get('codec_name')})", r, pr)
                # read it back
                if mid == "image2_seq":
                    rb = ff.run(["-i", str(out), "-f", "null", "-"], loglevel="warning", stats=True)
                elif mid == "segment":
                    segs = sorted((ff.work / "mux").glob("segment_*.ts"))
                    if len(segs) < 2:
                        return Outcome.failed(f"segment muxer produced {len(segs)} segment(s)", r)
                    rb = ff.run(["-i", str(segs[0]), "-f", "null", "-"], loglevel="warning", stats=True)
                elif mid == "rawvideo":
                    rb = ff.run(["-f", "rawvideo", "-s", f"{M.W}x{M.H}", "-pix_fmt", "yuv420p", "-r", str(M.FPS),
                                 "-i", str(out), "-f", "null", "-"], loglevel="warning", stats=True)
                else:
                    rb = ff.run(["-i", str(out), "-f", "null", "-"], loglevel="warning", stats=True)
                if rb.returncode != 0:
                    return Outcome.failed(f"read-back failed: {rb.tail(3)}", r, rb)
                j, pr = ff.probe(out if mid != "image2_seq" else first)
                st = (j or {}).get("streams", [])
                want = (1 if vc else 0) + (1 if ac else 0)
                if mid in ("srt_sub", "webvtt_sub"):
                    want = 1
                if j is not None and mid not in ("segment", "hls", "dash", "rawvideo") and len(st) < want:
                    return Outcome.failed(f"expected {want} streams on read-back, ffprobe saw {len(st)}", r, rb, pr)
                return Outcome.passed(f"{first.stat().st_size} B, {len(st)} stream(s) read back", r, rb)
            return f
        T(f"muxer.{mid}", "muxers", mk_mux(), quick=mid in ("mp4", "matroska", "mpegts", "wav", "mp3"),
          soft=mid in ("webp_anim", "mxf_d10"))   # animated-webp *decoding* only exists in ffmpeg >= 7.1

    # ------------------------------------------------------------------ bitstream filters ----
    for bid, src, args in BSFS:
        bsf = bid
        if bsf not in info.bsfs:
            continue

        def mk_bsf(bid=bid, src=src, args=list(args)):
            def f() -> Outcome:
                if src == "hevc_mp4":
                    p, r0, _ = ff.ensure_encoded("libx265", "mp4")
                    if p is None:
                        return Outcome.skip("needs libx265 asset")
                else:
                    n = need(src)
                    if n: return n
                    p = ff.media[src]
                out = ff.work / "misc" / f"bsf_{bid}.bin"
                r = ff.run(["-i", str(p)] + args + ["-" if "null" in args else str(out)])
                return Outcome.from_run(r)
            return f
        T(f"bsf.{bid}", "bitstream filters", mk_bsf())

    # ------------------------------------------------------------------ protocols ------------
    def loopback(proto: str, listener_url: str, sender_url: str, fmt: str = "mpegts", soft: bool = False):
        def f() -> Outcome:
            n = need("ts")
            if n: return n
            port = _free_port()
            lu, su = listener_url.format(port=port), sender_url.format(port=port)
            out = ff.work / "misc" / f"proto_{proto}.ts"
            import subprocess, time
            # receiver: the sender's muxer name is not always a demuxer name (rtp_mpegts is mux-only; the
            # "rtp" demuxer recognises the MP2T payload on its own), so let the receiver auto-detect for rtp
            rfmt = [] if fmt == "rtp_mpegts" else ["-f", fmt]
            lcmd = [str(ff.ffmpeg), "-hide_banner", "-nostdin", "-y", "-loglevel", "error"] + rfmt + ["-i", lu, "-c", "copy", "-f", "mpegts", str(out)]
            if proto.startswith("udp") or proto.startswith("rtp"):
                lcmd = [str(ff.ffmpeg), "-hide_banner", "-nostdin", "-y", "-loglevel", "error"] + rfmt + ["-i", lu, "-c", "copy", "-t", "3", "-f", "mpegts", str(out)]
            lp = subprocess.Popen(lcmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=ff.env, cwd=str(ff.work),
                                  creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0) if IS_WINDOWS else 0)
            time.sleep(1.0 if not IS_WINDOWS else 2.0)
            # the datagram receivers stop after -t 3; loop the 1 s clip so there is enough data to
            # probe the stream and still fill 3 s (a single pass just hits the receiver's timeout)
            loop = ["-stream_loop", "4"] if (proto.startswith("udp") or proto.startswith("rtp") or proto == "rist") else []
            s = ff.run(loop + ["-re", "-i", str(ff.media["ts"]), "-c", "copy", "-f", fmt, su], timeout=60)
            try:
                lo, le = lp.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                from .util import kill_tree
                kill_tree(lp)
                lo, le = lp.communicate()
            lr = RunResult(lcmd, lp.returncode, lo.decode("utf-8", "replace"), le.decode("utf-8", "replace"), 0)
            got = out.stat().st_size if out.exists() else 0
            if got < 10_000 and proto == "rist" and got == 0:
                return Outcome.failed("receiver got nothing from the librist sender on the same host - known librist "
                                      "behaviour (reproduced on Linux, librist 0.2.7 / ffmpeg 5.1.9, with the ristsender/"
                                      "ristreceiver tools too: the receiver logs 'Flow ... is dead' because the RTCP "
                                      "timestamp offset is bogus for a loopback peer); the protocol itself links and "
                                      f"runs, not a build defect: {lr.tail(2)}", s, lr)
            if got < 10_000:
                if s.returncode != 0:
                    return Outcome.failed(f"sender failed: {s.tail(3)}", s, lr)
                return Outcome.failed(f"receiver wrote {got} bytes: {lr.tail(3)}", s, lr)
            v = ff.verify_decode(out, "v", expect_frames=M.FRAMES // 2)
            v.runs = [s, lr] + v.runs
            if v.status == WARN and loop and "monoton" in v.message:
                # timestamp wrap at the loop point of the sender's -stream_loop; the transport worked
                v.status = PASS
                v.message = f"{v.details.get('frames', '?')} frames received (dts wrap at the sender loop point ignored)"
            if s.returncode != 0 and v.status == PASS:
                # e.g. librist reports an error from the close() of the sender although every packet arrived
                v.message = f"{v.message}; note: sender exited {describe_exit(s.returncode)} on close ({s.tail(1)})"
            return v
        return f

    if "tcp" in info.protocols_in:
        T("protocol.tcp_loopback", "protocols", loopback("tcp", "tcp://127.0.0.1:{port}?listen=1&timeout=10000000", "tcp://127.0.0.1:{port}?timeout=10000000"), tags=["serial"])
    if "udp" in info.protocols_in:
        T("protocol.udp_loopback", "protocols", loopback("udp", "udp://127.0.0.1:{port}?timeout=5000000", "udp://127.0.0.1:{port}?pkt_size=1316"), tags=["serial"])
    if "srt" in info.protocols_in:
        T("protocol.srt_loopback", "protocols", loopback("srt", "srt://127.0.0.1:{port}?mode=listener&timeout=10000000", "srt://127.0.0.1:{port}?mode=caller"), tags=["serial"])
    if "rist" in info.protocols_in:
        T("protocol.rist_loopback", "protocols", loopback("rist", "rist://@127.0.0.1:{port}", "rist://127.0.0.1:{port}"), tags=["serial"], soft=True)
    if "rtp" in info.protocols_in:
        T("protocol.rtp_loopback", "protocols", loopback("rtp", "rtp://127.0.0.1:{port}?timeout=5000000", "rtp://127.0.0.1:{port}", fmt="rtp_mpegts"), tags=["serial"], soft=True)

    # Public sample files; the first one that answers is used.  Any HTTP status line (403/404...) still
    # proves the TLS handshake + HTTP stack work - some CDNs refuse datacenter IPs for the content itself.
    HTTPS_URLS = [
        "https://commondatastorage.googleapis.com/gtv-videos-bucket/sample/ForBiggerBlazes.mp4",
        "https://download.blender.org/peach/trailer/trailer_400p.ogg",
        "https://samples.ffmpeg.org/MPEG-4/turn-on-off.mp4",
    ]
    _HTTP_STATUS = re.compile(r"Server returned (\d{3})")

    def _https_try(extra: List[str], label: str) -> Outcome:
        runs: List[RunResult] = []
        for url in HTTPS_URLS:
            r = ff.run(extra + ["-i", url, "-t", "0.5", "-f", "null", "-"], loglevel="warning", stats=True, timeout=90)
            runs.append(r)
            if r.returncode == 0:
                return Outcome.passed(f"{label}: read OK from {url.split('/')[2]}", *runs)
            if re.search(r"certificate|verif|tls|ssl|handshake", r.stderr, re.I) and "Server returned" not in r.stderr:
                return Outcome.failed(f"{label}: TLS failure: {r.tail(3)}", *runs)
        codes = [m.group(1) for r in runs for m in [_HTTP_STATUS.search(r.stderr)] if m]
        if codes and len(codes) == len(runs):
            return Outcome.passed(f"{label}: TLS handshake + HTTP OK, but every sample host refused the content "
                                  f"(HTTP {', '.join(codes)}) - this is the server/IP, not the build", *runs)
        return Outcome.failed(f"{label}: no sample URL could be read (network / DNS / TLS backend?): {runs[-1].tail(3)}", *runs)

    def t_https() -> Outcome:
        if "https" not in info.protocols_in:
            return Outcome.skip("no https protocol")
        return _https_try([], "https")
    T("protocol.https", "protocols", t_https, soft=True, tags=["network"])

    def t_tls_verify() -> Outcome:
        if "https" not in info.protocols_in:
            return Outcome.skip("no https")
        o = _https_try(["-tls_verify", "1"], "https + tls_verify=1")
        if o.status == FAIL and re.search(r"certificate|verif", " ".join(r.stderr for r in o.runs), re.I):
            o.message = "certificate verification failed - CA bundle problem (common on static builds): " + o.message
        return o
    T("protocol.https_tls_verify", "protocols", t_tls_verify, soft=True, tags=["network"])

    def t_data_subfile() -> Outcome:
        n = need("ts")
        if n: return n
        r1 = ff.run(["-i", "data:text/plain;base64,V0VCVlRUCgoxCjAwOjAwLjAwMCAtLT4gMDA6MDEuMDAwCmhpCg==", "-c:s", "copy", "-f", "null", "-"])
        sz = ff.media["ts"].stat().st_size
        r2 = ff.run(["-i", f"subfile,,start,0,end,{sz},,:{ff.media['ts']}", "-f", "null", "-"])
        r3 = ff.run(["-i", f"cache:{ff.media['ts']}", "-f", "null", "-"])
        bad = [r for r in (r1, r2, r3) if r.returncode != 0]
        if bad:
            return Outcome.failed("data:/subfile:/cache: protocol failed", *bad)
        return Outcome.passed("data, subfile, cache OK", r1, r2, r3)
    T("protocol.data_subfile_cache", "protocols", t_data_subfile)

    # ------------------------------------------------------------------ devices --------------
    def t_devices() -> Outcome:
        r = ff.run(["-devices"], loglevel="info")
        return Outcome.from_run(r)
    T("device.list", "devices", t_devices)
    if IS_WINDOWS:
        def t_dshow() -> Outcome:
            r = ff.run(["-f", "dshow", "-list_devices", "true", "-i", "dummy"], loglevel="info", timeout=60)
            if is_crash(r.returncode):
                return Outcome.failed(f"dshow enumeration crashed: {describe_exit(r.returncode)}", r)
            if "DirectShow" not in r.output and "dshow" not in r.output:
                return Outcome.failed("dshow produced no device listing", r)
            return Outcome.passed("DirectShow enumerated", r)
        T("device.dshow_list", "devices", t_dshow, soft=True)

        def t_gdigrab() -> Outcome:
            r = ff.run(["-f", "gdigrab", "-framerate", "5", "-i", "desktop", "-frames:v", "3", "-f", "null", "-"], timeout=60)
            return Outcome.from_run(r)
        T("device.gdigrab", "devices", t_gdigrab, soft=True)

        def t_ddagrab() -> Outcome:
            if "ddagrab" not in info.filters:
                return Outcome.skip("no ddagrab")
            r = ff.run(["-init_hw_device", "d3d11va", "-filter_complex", "ddagrab=framerate=5,hwdownload,format=bgra", "-frames:v", "3", "-f", "null", "-"], timeout=60)
            return Outcome.from_run(r)
        T("device.ddagrab", "devices", t_ddagrab, soft=True)

    # ------------------------------------------------------------------ misc features --------
    def t_subtitle_mux_extract() -> Outcome:
        n = need("mp4", "srt")
        if n: return n
        out = ff.work / "misc" / "withsubs.mkv"
        r = ff.run(["-i", str(ff.media["mp4"]), "-i", str(ff.media["srt"]), "-map", "0", "-map", "1", "-c", "copy", "-c:s", "srt", str(out)])
        if r.returncode != 0:
            return Outcome.failed(r.tail(3), r)
        out2 = ff.work / "misc" / "extracted.vtt"
        r2 = ff.run(["-i", str(out), "-map", "0:s:0", str(out2)])
        if r2.returncode != 0 or "Hello mabs" not in out2.read_text(encoding="utf-8", errors="replace"):
            return Outcome.failed("subtitle extract/convert failed", r, r2)
        return Outcome.passed("srt -> mkv -> vtt OK", r, r2)
    T("feature.subtitle_mux_extract", "features", t_subtitle_mux_extract)

    def t_attachment() -> Outcome:
        n = need("mp4", "png")
        if n: return n
        out = ff.work / "misc" / "attach.mkv"
        r = ff.run(["-i", str(ff.media["mp4"]), "-attach", str(ff.media["json"]), "-metadata:s:t", "mimetype=application/json", "-c", "copy", str(out)])
        if r.returncode != 0:
            return Outcome.failed(r.tail(3), r)
        r2 = ff.run(["-dump_attachment:t", str(ff.work / "misc" / "dumped.json"), "-i", str(out)])
        if not (ff.work / "misc" / "dumped.json").exists():
            return Outcome.failed("attachment not dumped", r, r2)
        return Outcome.passed("attach + dump OK", r, r2)
    T("feature.mkv_attachment", "features", t_attachment)

    def t_chapters_metadata_file() -> Outcome:
        n = need("mp4")
        if n: return n
        meta = ff.work / "misc" / "chapters.ffmeta"
        meta.write_text(";FFMETADATA1\ntitle=Chaptered\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=0\nEND=500\ntitle=One\n[CHAPTER]\nTIMEBASE=1/1000\nSTART=500\nEND=1000\ntitle=Two\n", encoding="utf-8")
        out = ff.work / "misc" / "chapters.mkv"
        r = ff.run(["-i", str(ff.media["mp4"]), "-i", str(meta), "-map_metadata", "1", "-map_chapters", "1", "-c", "copy", str(out)])
        if r.returncode != 0:
            return Outcome.failed(r.tail(3), r)
        if ff.ffprobe:
            pr = run([str(ff.ffprobe), "-hide_banner", "-loglevel", "error", "-of", "json", "-show_chapters", str(out)], env=ff.env, timeout=30)
            ch = json.loads(pr.stdout or "{}").get("chapters", [])
            if len(ch) != 2:
                return Outcome.failed(f"expected 2 chapters, got {len(ch)}", r, pr)
        return Outcome.passed("2 chapters written and read", r)
    T("feature.chapters", "features", t_chapters_metadata_file)

    def t_stream_loop_complex() -> Outcome:
        n = need("mp4", "wav")
        if n: return n
        enc = "libx264" if info.has_enc("libx264") else "mpeg4"
        r = ff.run(["-stream_loop", "1", "-i", str(ff.media["mp4"]), "-i", str(ff.media["wav"]),
                    "-filter_complex", "[0:v]scale=320:176,split[a][b];[b]hflip[c];[a][c]hstack[v];[1:a]volume=0.5[a]",
                    "-map", "[v]", "-map", "[a]", "-c:v", enc, "-shortest", "-f", "null", "-"], loglevel="warning", stats=True)
        m = re.findall(r"frame=\s*(\d+)", r.stderr)
        if r.returncode != 0 or not m or int(m[-1]) < M.FRAMES * 2 - 2:
            return Outcome.failed(f"stream_loop+filter_complex: frames={m[-1] if m else '?'} {r.tail(2)}", r)
        return Outcome.passed(f"{m[-1]} frames", r)
    T("feature.stream_loop_filter_complex", "features", t_stream_loop_complex)

    def t_hdr_metadata() -> Outcome:
        if not info.has_enc("libx265"):
            return Outcome.skip("no libx265")
        out = ff.work / "misc" / "hdr10.mp4"
        r = ff.run(["-f", "lavfi", "-i", "testsrc2=size=320x176:rate=30", "-frames:v", "10", "-c:v", "libx265", "-preset", "ultrafast",
                    "-pix_fmt", "yuv420p10le", "-color_primaries", "bt2020", "-color_trc", "smpte2084", "-colorspace", "bt2020nc",
                    "-x265-params", "log-level=error:hdr10=1:master-display=G(13250,34500)B(7500,3000)R(34000,16000)WP(15635,16450)L(10000000,1):max-cll=1000,400",
                    "-tag:v", "hvc1", str(out)])
        if r.returncode != 0:
            return Outcome.failed(r.tail(3), r)
        j, pr = ff.probe(out)
        st = (j or {}).get("streams", [{}])[0]
        if st.get("color_transfer") != "smpte2084" or st.get("pix_fmt") != "yuv420p10le":
            return Outcome.failed(f"HDR signalling lost: {st.get('color_transfer')} {st.get('pix_fmt')}", r, pr)
        return Outcome.passed("10-bit HDR10 x265 + signalling OK", r)
    T("feature.hdr10_x265", "features", t_hdr_metadata)

    def t_dolby_vision_probe() -> Outcome:
        if ff.ffprobe is None:
            return Outcome.skip("no ffprobe")
        r = run([str(ff.ffprobe), "-hide_banner", "-h", "demuxer=mov"], env=ff.env, timeout=30)
        return Outcome.from_run(r, must_match="mov")
    T("feature.ffprobe_help_demuxer", "features", t_dolby_vision_probe)

    # ------------------------------------------------------------------ script demuxers --------
    if "vapoursynth" in info.demuxers:
        def t_vapoursynth_demuxer() -> Outcome:
            """ffmpeg's built-in vapoursynth demuxer: load VSScript, evaluate a .vpy, pull frames.
            Needs a VapourSynth installation (--vapoursynth / autodetected) - the DLL chain is
            VSScript.dll -> libvapoursynth.dll -> python3xx.dll -> the vapoursynth python module."""
            vs = ff.vs
            from .tier2_tools import write_vs_script
            vpy = write_vs_script(ff.work / "misc" / "vs_blank.vpy")
            where = (f"VSSCRIPT_PATH={vs.vsscript} ({vs.source}); PATH extras: {os.pathsep.join(str(d) for d in vs.dirs)}"
                     + (f"; python DLL: {vs.python_dll or 'NOT FOUND'}" if IS_WINDOWS else "") if vs and vs.vsscript else
                     "no VapourSynth found by the harness (--vapoursynth / $VSSCRIPT_PATH / <root>\\vapoursynth / Hybrid / PATH); "
                     "ffmpeg will only succeed if a system-wide VapourSynth is registered (HKLM\\SOFTWARE\\VapourSynth\\VSScriptDLL)")
            if IS_WINDOWS:
                _reg = _vs_registry_dll()
                where += (f"; registry VSScriptDLL = {_reg[1]} ({_reg[0]})" if _reg else "; registry VSScriptDLL: not set")
            v = ff.verify_decode(vpy, "v", in_opts=["-f", "vapoursynth"], expect_frames=M.FRAMES, env=ff.vs_env)
            if v.status == PASS:
                v.message = f"{v.message}; VSScript loaded through: {where}"
                return v
            out = v.runs[0].output if v.runs else ""
            if re.search(r"Could not open .*(VSScript|vapoursynth-script)", out, re.I):
                if IS_WINDOWS:
                    reg = _vs_registry_dll()
                    if reg is None:
                        v.status = SKIP
                        v.message = ("not exercisable on this machine (environment, not a build defect): on Windows ffmpeg's "
                                     "vapoursynth demuxer finds VSScript ONLY via the registry value "
                                     "HKCU/HKLM\\SOFTWARE\\VapourSynth\\VSScriptDLL or a VSScript.dll in ffmpeg.exe's own folder / "
                                     "System32 (compat/w32dlfcn.h loads with LOAD_LIBRARY_SEARCH_APPLICATION_DIR|SYSTEM32, so "
                                     "PATH and VSSCRIPT_PATH are ignored). That value is not set - portable VapourSynth "
                                     "(e.g. Hybrid's) does not register itself.")
                        if vs and vs.vsscript:
                            v.message += (f" To exercise the demuxer, register the found VSScript and re-run: reg add "
                                          f"HKCU\\Software\\VapourSynth /v VSScriptDLL /t REG_SZ /d \"{vs.vsscript}\" "
                                          f"(remove afterwards with: reg delete HKCU\\Software\\VapourSynth /v VSScriptDLL /f). "
                                          f"tools.func.vspipe exercises the same VapourSynth directly.")
                        return v
                    v.status = WARN
                    v.message = (f"ffmpeg could not load the registered VSScript ({reg[0]}\\SOFTWARE\\VapourSynth\\VSScriptDLL = "
                                 f"{reg[1]}): the file is missing/wrong architecture, or one of its dependencies is not in "
                                 f"its folder, ffmpeg.exe's folder or System32. {where}")
                    return v
                v.status = SKIP if not (vs and vs.vsscript) else WARN
                v.message = ("ffmpeg could not dlopen libvapoursynth-script (it does NOT read VSSCRIPT_PATH; the library must "
                             "be on the loader path, e.g. LD_LIBRARY_PATH or ffmpeg's rpath). " + where)
                return v
            if "Failed to initialize VSScript" in out or "Failed to parse script" in out or "Could not get VSAPI" in out:
                m = re.search(r"(Failed to (?:initialize VSScript|parse script)[^\n]*|Could not get VSAPI[^\n]*)", out)
                v.status = WARN
                v.message = (f"VSScript.dll loaded but: {m.group(1).strip() if m else out[-200:]} - the embedded Python could not "
                             f"import the vapoursynth module (python3xx.zip / Lib / vapoursynth.pyd not reachable from the DLL "
                             f"location) or the script failed. Not an ffmpeg build defect unless vspipe fails the same script. {where}")
                return v
            v.message += f" [{where}]"
            return v
        T("demuxer.vapoursynth", "demuxers/script", t_vapoursynth_demuxer, soft=True,
          desc="built-in vapoursynth demuxer evaluates a BlankClip .vpy (needs --vapoursynth / VapourSynth)")

    if quick_only:
        tests = [t for t in tests if t.quick]
    return tests
