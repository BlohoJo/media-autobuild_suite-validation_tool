"""Report writers: Markdown (human), JSON (machine), JUnit XML (CI), compare table."""
from __future__ import annotations

import json
import platform
import sys
import time
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Dict, List, Optional
from xml.sax.saxutils import escape

from . import __version__
from .runner import ERROR, FAIL, PASS, Result, SKIP, WARN

ORDER = [FAIL, ERROR, WARN, PASS, SKIP]
ICON = {PASS: "PASS", FAIL: "FAIL", WARN: "WARN", SKIP: "skip", ERROR: "ERR "}


def _strip_label(tid: str) -> str:
    return tid.split(".", 1)[1] if "." in tid else tid


def _md_code(s: str, max_len: int = 1600) -> str:
    s = s.strip()
    if len(s) > max_len:
        s = s[:max_len] + "\n... (truncated)"
    return "```\n" + s.replace("```", "'''") + "\n```"


def summarize(results: List[Result]) -> Dict[str, int]:
    c = Counter(r.status for r in results)
    return {k: c.get(k, 0) for k in ORDER}


def write_json(path: Path, meta: dict, results: List[Result]) -> None:
    data = {"meta": meta, "summary": summarize(results), "results": [r.to_dict() for r in results]}
    path.write_text(json.dumps(data, indent=1, default=str), encoding="utf-8")


def write_junit(path: Path, results: List[Result]) -> None:
    by_group: Dict[str, List[Result]] = OrderedDict()
    for r in results:
        by_group.setdefault(r.test.group, []).append(r)
    out = ['<?xml version="1.0" encoding="UTF-8"?>', "<testsuites>"]
    for g, rs in by_group.items():
        s = summarize(rs)
        out.append(f'<testsuite name="{escape(g)}" tests="{len(rs)}" failures="{s[FAIL]}" errors="{s[ERROR]}" '
                   f'skipped="{s[SKIP]}" time="{sum(r.duration for r in rs):.1f}">')
        for r in rs:
            out.append(f'<testcase classname="{escape(r.test.section)}" name="{escape(r.test.id)}" time="{r.duration:.2f}">')
            msg = escape(r.outcome.message or "", {'"': "&quot;"})
            detail = escape("\n\n".join(f"$ {x.cmdline()}\n[exit {x.returncode}] {x.tail(30)}" for x in r.outcome.runs))
            if r.status == FAIL:
                out.append(f'<failure message="{msg}">{detail}</failure>')
            elif r.status == ERROR:
                out.append(f'<error message="{msg}">{detail}</error>')
            elif r.status == SKIP:
                out.append(f'<skipped message="{msg}"/>')
            elif r.status == WARN:
                out.append(f"<system-out>WARN: {msg}\n{detail}</system-out>")
            out.append("</testcase>")
        out.append("</testsuite>")
    out.append("</testsuites>")
    path.write_text("\n".join(out), encoding="utf-8")


def write_markdown(path: Path, meta: dict, results: List[Result], compare: Optional[List[Result]] = None) -> str:
    s = summarize(results)
    total = len(results)
    L: List[str] = []
    L.append(f"# mabs build test report")
    L.append("")
    L.append(f"- Generated: {meta.get('date')}  (mabs_test {__version__}, Python {platform.python_version()}, {platform.platform()})")
    L.append(f"- Root: `{meta.get('root')}`")
    L.append(f"- ffmpeg under test: `{meta.get('ffmpeg')}`  ({meta.get('ffmpeg_version', '?')})")
    if meta.get("reference"):
        L.append(f"- Reference ffmpeg: `{meta.get('reference')}`  ({meta.get('reference_version', '?')})")
    if meta.get("vapoursynth") and meta.get("vapoursynth") != "-":
        L.append(f"- VapourSynth (for av1an/vspipe): {meta.get('vapoursynth')}")
    L.append(f"- Mode: {'quick' if meta.get('quick') else 'full'}; tiers {meta.get('tiers')}; jobs {meta.get('jobs')}; "
             f"wall time {meta.get('elapsed', 0):.0f} s")
    L.append("")
    L.append("## Summary")
    L.append("")
    L.append("| Status | Count |")
    L.append("|---|---:|")
    for k in ORDER:
        L.append(f"| {k} | {s[k]} |")
    L.append(f"| **total** | **{total}** |")
    L.append("")
    verdict = "ALL GOOD" if s[FAIL] == 0 and s[ERROR] == 0 else f"{s[FAIL]} FAIL / {s[ERROR]} harness errors"
    L.append(f"**Verdict: {verdict}**" + ("  (WARN = optional/hardware/network features that did not work here; see below)" if s[WARN] else ""))
    L.append("")

    # per-section table
    L.append("## Per section")
    L.append("")
    L.append("| Section | PASS | FAIL | WARN | SKIP | ERR | time (s) |")
    L.append("|---|---:|---:|---:|---:|---:|---:|")
    sections: Dict[str, List[Result]] = OrderedDict()
    for r in results:
        sections.setdefault(f"{r.test.group}/{r.test.section}", []).append(r)
    for name, rs in sections.items():
        c = summarize(rs)
        L.append(f"| {name} | {c[PASS]} | {c[FAIL]} | {c[WARN]} | {c[SKIP]} | {c[ERROR]} | {sum(r.duration for r in rs):.0f} |")
    L.append("")

    # failures
    def dump(rs: List[Result], title: str, full: bool):
        if not rs:
            return
        L.append(f"## {title} ({len(rs)})")
        L.append("")
        for r in rs:
            L.append(f"### `{r.test.id}`")
            L.append("")
            if r.test.description:
                L.append(f"_{r.test.description}_  ")
            L.append(f"**{r.status}** - {r.outcome.message or '(no message)'}  ")
            L.append(f"section: {r.test.group}/{r.test.section}, {r.duration:.1f} s")
            if r.outcome.details:
                det = {k: v for k, v in r.outcome.details.items() if k not in ("bundled_dlls", "mingw_runtime_dlls") or full}
                if det:
                    L.append("")
                    L.append("details: " + ", ".join(f"{k}={v}" for k, v in det.items())[:800])
            for x in r.outcome.runs[-3:] if not full else r.outcome.runs:
                L.append("")
                L.append(f"`$ {x.cmdline()}`  ")
                L.append(f"exit: {x.returncode if not x.timed_out else 'TIMEOUT'} ({x.duration:.1f} s)")
                tail = x.tail(30 if full else 15)
                if tail.strip():
                    L.append(_md_code(tail))
            L.append("")

    dump([r for r in results if r.status in (FAIL, ERROR)], "Failures", True)
    dump([r for r in results if r.status == WARN], "Warnings (optional / hardware / network)", False)

    # compare
    if compare:
        L.append("## Comparison with reference ffmpeg")
        L.append("")
        L.append("Same test ids, run against both binaries. Rows where the two differ are listed first.")
        L.append("")
        ref = {_strip_label(r.test.id): r for r in compare}
        mine = {_strip_label(r.test.id): r for r in results if r.test.group == "ffmpeg"}
        rows = []
        for key in sorted(set(ref) | set(mine)):
            a = mine.get(key)
            b = ref.get(key)
            sa = a.status if a else "-"
            sb = b.status if b else "-"
            rows.append((key, sa, sb, a, b))
        diff = [x for x in rows if x[1] != x[2]]
        same = [x for x in rows if x[1] == x[2]]
        worse = [x for x in diff if x[1] in (FAIL, ERROR) and x[2] == PASS]
        better = [x for x in diff if x[2] in (FAIL, ERROR, "-", SKIP) and x[1] == PASS]
        L.append(f"- identical outcome: {len(same)}; different: {len(diff)}")
        L.append(f"- **worse than reference (FAIL here, PASS there): {len(worse)}**")
        L.append(f"- better than reference (PASS here, not there): {len(better)}")
        L.append("")
        if diff:
            L.append("| test | mabs build | reference | note |")
            L.append("|---|---|---|---|")
            for key, sa, sb, a, b in sorted(diff, key=lambda x: (x not in worse, x[0])):
                note = ""
                if a and a.status != PASS:
                    note = a.outcome.message
                elif b and b.status != PASS:
                    note = "ref: " + b.outcome.message
                note = note.replace("|", "\\|").replace("\n", " ")[:140]
                flag = " **<-- regression**" if (key, sa, sb, a, b) in worse else ""
                L.append(f"| `{key}` | {sa} | {sb} | {note}{flag} |")
            L.append("")

    # full listing
    L.append("## All results")
    L.append("")
    L.append("| test | status | time (s) | message |")
    L.append("|---|---|---:|---|")
    for r in results:
        msg = (r.outcome.message or "").replace("|", "\\|").replace("\n", " ")[:140]
        L.append(f"| `{r.test.id}` | {r.status} | {r.duration:.1f} | {msg} |")
    L.append("")
    text = "\n".join(L)
    path.write_text(text, encoding="utf-8")
    return text


def print_summary(results: List[Result], compare: Optional[List[Result]] = None) -> None:
    s = summarize(results)
    print("")
    print("=" * 78)
    print(f" RESULT: {s[PASS]} pass, {s[FAIL]} FAIL, {s[WARN]} warn, {s[SKIP]} skip, {s[ERROR]} error  ({len(results)} tests)")
    print("=" * 78)
    bad = [r for r in results if r.status in (FAIL, ERROR)]
    for r in bad[:40]:
        print(f"  {ICON[r.status]}  {r.test.id}: {(r.outcome.message or '').splitlines()[0][:110] if r.outcome.message else ''}")
    if len(bad) > 40:
        print(f"  ... and {len(bad) - 40} more (see report)")
    if compare:
        ref = {_strip_label(r.test.id): r.status for r in compare}
        worse = [r for r in results if r.test.group == "ffmpeg" and r.status in (FAIL, ERROR)
                 and ref.get(_strip_label(r.test.id)) == PASS]
        print(f"  compare: {len(worse)} test(s) FAIL here but PASS with the reference ffmpeg")
