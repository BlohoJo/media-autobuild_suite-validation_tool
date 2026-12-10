"""Introspection of an ffmpeg binary: what it claims to support."""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Set

from .util import RunResult, build_env, run


@dataclass
class Codec:
    name: str
    kind: str          # V A S
    desc: str
    flags: str
    # from -h encoder=/decoder=
    pix_fmts: List[str] = field(default_factory=list)
    sample_fmts: List[str] = field(default_factory=list)
    sample_rates: List[int] = field(default_factory=list)
    channel_layouts: List[str] = field(default_factory=list)
    framerates: List[str] = field(default_factory=list)
    is_experimental: bool = False
    codec_id: str = ""   # "libx264 (h264)" -> h264 when derivable


@dataclass
class FFInfo:
    exe: Path
    version: str = ""
    configuration: str = ""
    libs: Dict[str, str] = field(default_factory=dict)
    encoders: Dict[str, Codec] = field(default_factory=dict)
    decoders: Dict[str, Codec] = field(default_factory=dict)
    filters: Dict[str, str] = field(default_factory=dict)     # name -> "V->V" etc
    muxers: Set[str] = field(default_factory=set)
    demuxers: Set[str] = field(default_factory=set)
    protocols_in: Set[str] = field(default_factory=set)
    protocols_out: Set[str] = field(default_factory=set)
    hwaccels: List[str] = field(default_factory=list)
    bsfs: Set[str] = field(default_factory=set)
    enabled_features: Set[str] = field(default_factory=set)  # --enable-xxx from buildconf
    errors: List[str] = field(default_factory=list)
    raw: Dict[str, RunResult] = field(default_factory=dict)

    def has_filter(self, name: str) -> bool:
        return name in self.filters

    def has_enc(self, name: str) -> bool:
        return name in self.encoders

    def has_dec(self, name: str) -> bool:
        return name in self.decoders


_CODEC_LINE = re.compile(r"^ ([VAS][F.][S.][X.][B.][D.]) (\S+)\s+(.*)$")
_DEC_LINE = re.compile(r"^ ([VAS][F.][S.][X.][B.][D.]) (\S+)\s+(.*)$")
_FILTER_LINE = re.compile(r"^ [TSC.]{2,4} (\S+)\s+(\S+)\s+(.*)$")   # ffmpeg <=7: 3 flag chars, ffmpeg 8: 2
_MUX_LINE = re.compile(r"^ ([DE ]{2,3})\s*(\S+)\s+")


def _run(exe: Path, args: List[str], timeout=60) -> RunResult:
    return run([str(exe), "-hide_banner", "-nostdin"] + args, timeout=timeout,
               env=build_env(exe, isolated=True))


def probe(exe: Path, deep: bool = True) -> FFInfo:
    info = FFInfo(exe=exe)
    r = _run(exe, ["-version"])
    info.raw["version"] = r
    if r.returncode != 0:
        info.errors.append(f"-version failed: {r.exc or r.tail(5)}")
        return info
    m = re.search(r"ffmpeg version (\S+)", r.stdout)
    info.version = m.group(1) if m else "?"
    m = re.search(r"configuration:\s*(.*)", r.stdout)
    info.configuration = m.group(1).strip() if m else ""
    info.enabled_features = set(re.findall(r"--enable-([\w-]+)", info.configuration))
    for lm in re.finditer(r"^\s*(lib\w+)\s+(\d+\.\s*\d+\.\s*\d+)", r.stdout, re.M):
        info.libs[lm.group(1)] = lm.group(2).replace(" ", "")

    r = _run(exe, ["-encoders"]); info.raw["encoders"] = r
    for line in r.stdout.splitlines():
        m = _CODEC_LINE.match(line)
        if m:
            flags, name, desc = m.groups()
            info.encoders[name] = Codec(name, flags[0], desc.strip(), flags,
                                        is_experimental="(codec" in desc and False)
    r = _run(exe, ["-decoders"]); info.raw["decoders"] = r
    for line in r.stdout.splitlines():
        m = _DEC_LINE.match(line)
        if m:
            flags, name, desc = m.groups()
            info.decoders[name] = Codec(name, flags[0], desc.strip(), flags)
    for c in list(info.encoders.values()) + list(info.decoders.values()):
        mm = re.search(r"\(codec (\w+)\)", c.desc)
        c.codec_id = mm.group(1) if mm else c.name

    r = _run(exe, ["-filters"]); info.raw["filters"] = r
    for line in r.stdout.splitlines():
        m = _FILTER_LINE.match(line)
        if m:
            info.filters[m.group(1)] = m.group(2)
    r = _run(exe, ["-muxers"]); info.raw["muxers"] = r
    for line in r.stdout.splitlines():
        m = _MUX_LINE.match(line)
        if m and "E" in m.group(1):
            info.muxers.add(m.group(2))
    r = _run(exe, ["-demuxers"]); info.raw["demuxers"] = r
    for line in r.stdout.splitlines():
        m = _MUX_LINE.match(line)
        if m and "D" in m.group(1):
            info.demuxers.add(m.group(2))
    r = _run(exe, ["-protocols"]); info.raw["protocols"] = r
    mode = None
    for line in r.stdout.splitlines():
        s = line.strip()
        if s == "Input:":
            mode = "in"
        elif s == "Output:":
            mode = "out"
        elif s and mode and ":" not in s and " " not in s:
            (info.protocols_in if mode == "in" else info.protocols_out).add(s)
    r = _run(exe, ["-hwaccels"]); info.raw["hwaccels"] = r
    info.hwaccels = [s.strip() for s in r.stdout.splitlines()[1:] if s.strip()]
    r = _run(exe, ["-bsfs"]); info.raw["bsfs"] = r
    info.bsfs = {s.strip() for s in r.stdout.splitlines()[1:] if s.strip()}
    if deep:
        for c in info.encoders.values():
            enrich_codec(exe, c, "encoder")
    return info


def enrich_codec(exe: Path, c: Codec, kind: str) -> None:
    """Parse `-h encoder=NAME` to learn supported formats so tests can adapt to each codec."""
    r = _run(exe, ["-h", f"{kind}={c.name}"], timeout=30)
    txt = r.stdout
    c.is_experimental = "experimental" in txt.lower().split("general capabilities")[0] if "General capabilities" in txt else False
    m = re.search(r"General capabilities:\s*(.*)", txt)
    if m and "experimental" in m.group(1):
        c.is_experimental = True
    m = re.search(r"Supported pixel formats:\s*(.*)", txt)
    if m:
        c.pix_fmts = m.group(1).split()
    m = re.search(r"Supported sample formats:\s*(.*)", txt)
    if m:
        c.sample_fmts = m.group(1).split()
    m = re.search(r"Supported sample rates:\s*(.*)", txt)
    if m:
        c.sample_rates = [int(x) for x in m.group(1).split() if x.isdigit()]
    m = re.search(r"Supported channel layouts:\s*(.*)", txt)
    if m:
        c.channel_layouts = m.group(1).split()
    m = re.search(r"Supported framerates:\s*(.*)", txt)
    if m:
        c.framerates = m.group(1).split()
