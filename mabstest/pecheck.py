"""Minimal PE (Windows EXE/DLL) import-table reader - no third-party modules.

Used to answer: "is this binary really self-contained?"  The #1 cause of a mabs build that
works on the build machine but fails elsewhere is an import of a non-system DLL
(libwinpthread-1.dll, libgcc_s_seh-1.dll, libstdc++-6.dll, zlib1.dll, ...) that is only
present in msys64/ucrt64/bin.
"""
from __future__ import annotations

import os
import struct
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional, Set

# DLLs that ship with every supported Windows (10/11) install, or are installed by GPU/driver
# vendors system-wide. Importing these is fine. (lower-case, without path)
SYSTEM_DLLS: Set[str] = {
    "kernel32.dll", "kernelbase.dll", "ntdll.dll", "user32.dll", "gdi32.dll", "advapi32.dll",
    "shell32.dll", "shlwapi.dll", "ole32.dll", "oleaut32.dll", "uuid.dll", "comdlg32.dll",
    "comctl32.dll", "ws2_32.dll", "wsock32.dll", "winmm.dll", "msvcrt.dll", "ucrtbase.dll",
    "bcrypt.dll", "crypt32.dll", "secur32.dll", "sspicli.dll", "wintrust.dll", "imm32.dll",
    "version.dll", "psapi.dll", "iphlpapi.dll", "dnsapi.dll", "userenv.dll", "setupapi.dll",
    "cfgmgr32.dll", "hid.dll", "dbghelp.dll", "powrprof.dll", "propsys.dll", "avrt.dll",
    "dwmapi.dll", "uxtheme.dll", "opengl32.dll", "glu32.dll", "d3d9.dll", "d3d11.dll",
    "d3d12.dll", "dxgi.dll", "d2d1.dll", "dwrite.dll", "dxva2.dll", "d3dcompiler_47.dll",
    "windowscodecs.dll", "mfplat.dll", "mf.dll", "mfuuid.dll", "mfreadwrite.dll", "ksuser.dll",
    "mmdevapi.dll", "winhttp.dll", "wininet.dll", "normaliz.dll", "wldap32.dll", "rpcrt4.dll",
    "synchronization.dll", "shcore.dll", "msimg32.dll", "winspool.drv", "netapi32.dll",
    "mpr.dll", "credui.dll", "ncrypt.dll", "cryptui.dll", "oleacc.dll", "gdiplus.dll",
    "strmiids.dll", "quartz.dll", "evr.dll", "mfcore.dll", "bthprops.cpl", "wtsapi32.dll",
    "winusb.dll", "xinput1_4.dll", "xinput9_1_0.dll", "dinput8.dll", "dsound.dll", "amsi.dll",
    "authz.dll", "pdh.dll", "pathcch.dll", "profapi.dll", "xaudio2_9.dll", "mscoree.dll",
    "ddraw.dll", "vssapi.dll", "msacm32.dll", "wevtapi.dll", "fwpuclnt.dll", "ntdsapi.dll",
    "activeds.dll", "tdh.dll", "wer.dll", "icu.dll", "icuuc.dll", "icuin.dll",
    "bcryptprimitives.dll", "avicap32.dll", "avifil32.dll", "msvfw32.dll", "xmllite.dll",
    "msdmo.dll", "dmoguids.dll", "mscms.dll", "wmvcore.dll", "wmcodecdspuuid.dll", "mfsensorgroup.dll",
    "d3d10.dll", "d3d10_1.dll", "d3d10warp.dll", "dxcore.dll", "dcomp.dll", "windows.storage.dll",
    "winsta.dll", "cryptbase.dll", "sechost.dll", "msctf.dll", "comsvcs.dll", "ole32.dll",
    "inkobjcore.dll", "twinapi.appcore.dll", "coremessaging.dll", "cabinet.dll", "msi.dll",
    "rstrtmgr.dll", "clbcatq.dll", "wsock32.dll", "mswsock.dll", "nsi.dll", "winnsi.dll",
    "hhctrl.ocx", "odbc32.dll", "urlmon.dll", "mshtml.dll", "webio.dll", "dhcpcsvc.dll",
    "bluetoothapis.dll", "sensorsapi.dll", "locationapi.dll", "portabledeviceapi.dll",
    "vulkan-1.dll", "opencl.dll", "nvcuda.dll", "nvencodeapi64.dll", "nvcuvid.dll", "amfrt64.dll",
    "libmfx.dll", "libvpl.dll", "libmfxhw64.dll", "mfx.dll",
    # vendor-installed, system-wide:
    "vulkan-1.dll", "opencl.dll", "nvcuda.dll", "nvencodeapi64.dll", "nvcuvid.dll",
    "amfrt64.dll", "libmfxhw64.dll", "libvpl.dll", "igdfcl64.dll",
}

# Classic MinGW/MSYS2 runtime leaks: present -> build is NOT fully static.
MINGW_RUNTIME_DLLS = {"libwinpthread-1.dll", "libgcc_s_seh-1.dll", "libgcc_s_dw2-1.dll",
                      "libstdc++-6.dll", "libgomp-1.dll", "libssp-0.dll", "libatomic-1.dll",
                      "libquadmath-0.dll", "libc++.dll", "libunwind.dll", "zlib1.dll",
                      "libiconv-2.dll", "libintl-8.dll", "libbz2-1.dll", "liblzma-5.dll",
                      "libcrypto-3-x64.dll", "libssl-3-x64.dll"}

MSVC_RUNTIME_PREFIXES = ("vcruntime", "msvcp", "msvcr", "concrt", "api-ms-win-", "ext-ms-win-")


@dataclass
class PEInfo:
    path: Path
    machine: str = "?"
    is_64bit: bool = False
    subsystem: str = "?"
    imports: List[str] = field(default_factory=list)
    delay_imports: List[str] = field(default_factory=list)
    error: str = ""

    def classify(self, extra_local: Optional[set] = None) -> dict:
        """Split imports into system / bundled-next-to-exe / mingw-runtime-leak / missing.
        `extra_local` is an optional set of lower-case DLL names that count as present
        (e.g. the DLLs next to vlc.exe when scanning its plugins)."""
        res = {"system": [], "bundled": [], "mingw_runtime": [], "msvc_runtime": [], "missing": []}
        exe_dir = self.path.parent
        extra_local = extra_local or set()
        for dll in self.imports + self.delay_imports:
            low = dll.lower()
            if low in extra_local and not (exe_dir / dll).is_file():
                res["bundled"].append(dll + " (app dir)")
            elif low in SYSTEM_DLLS or low.startswith(("api-ms-win-", "ext-ms-win-")) or _in_system32(low):
                res["system"].append(dll)
            elif low.startswith(MSVC_RUNTIME_PREFIXES):
                # vcruntime140.dll etc: part of the VC++ redistributable, usually present on
                # Win10 but not guaranteed. Reported separately.
                res["msvc_runtime"].append(dll)
            elif low in MINGW_RUNTIME_DLLS:
                res["mingw_runtime"].append(dll + (" (present next to exe)" if (exe_dir / dll).is_file() else " (MISSING)"))
            elif (exe_dir / dll).is_file():
                res["bundled"].append(dll)
            else:
                res["missing"].append(dll)
        return res


_SYS32_CACHE: dict = {}


def _in_system32(low: str) -> bool:
    """On Windows: does this DLL exist in %SystemRoot%\System32 (or SysWOW64)?  Cached."""
    if os.name != "nt":
        return False
    if low not in _SYS32_CACHE:
        root = os.environ.get("SystemRoot") or os.environ.get("WINDIR") or r"C:\Windows"
        _SYS32_CACHE[low] = any(os.path.isfile(os.path.join(root, d, low)) for d in ("System32", "SysWOW64"))
    return _SYS32_CACHE[low]


_MACHINES = {0x8664: "x86_64", 0x14C: "i386", 0xAA64: "arm64", 0x1C0: "arm"}
_SUBSYSTEMS = {2: "GUI", 3: "CONSOLE", 1: "NATIVE", 9: "WINDOWS_CE_GUI", 10: "EFI"}


def _rva_to_off(rva: int, sections) -> Optional[int]:
    for va, vsize, raw, rsize in sections:
        if va <= rva < va + max(vsize, rsize):
            return rva - va + raw
    return None


def _read_cstr(data: bytes, off: int) -> str:
    end = data.find(b"\0", off)
    return data[off:end if end != -1 else off + 256].decode("latin-1", errors="replace")


def read_pe(path: Path) -> PEInfo:
    info = PEInfo(path=path)
    try:
        data = path.read_bytes()
        if data[:2] != b"MZ":
            info.error = "not an MZ executable"
            return info
        pe_off = struct.unpack_from("<I", data, 0x3C)[0]
        if data[pe_off:pe_off + 4] != b"PE\0\0":
            info.error = "PE signature not found"
            return info
        machine, nsect, _, _, _, opt_size, _ = struct.unpack_from("<HHIIIHH", data, pe_off + 4)
        info.machine = _MACHINES.get(machine, hex(machine))
        opt = pe_off + 24
        magic = struct.unpack_from("<H", data, opt)[0]
        info.is_64bit = magic == 0x20B
        if info.is_64bit:
            subsystem = struct.unpack_from("<H", data, opt + 68)[0]
            dd_off = opt + 112
        else:
            subsystem = struct.unpack_from("<H", data, opt + 68)[0]
            dd_off = opt + 96
        info.subsystem = _SUBSYSTEMS.get(subsystem, str(subsystem))
        n_dd = struct.unpack_from("<I", data, dd_off - 4)[0]
        dirs = [struct.unpack_from("<II", data, dd_off + 8 * i) for i in range(min(n_dd, 16))]
        sect_off = opt + opt_size
        sections = []
        for i in range(nsect):
            s = sect_off + 40 * i
            vsize, va, rsize, raw = struct.unpack_from("<IIII", data, s + 8)
            sections.append((va, vsize, raw, rsize))
        # Import directory (index 1)
        if len(dirs) > 1 and dirs[1][0]:
            off = _rva_to_off(dirs[1][0], sections)
            while off is not None:
                ilt, _, _, name_rva, iat = struct.unpack_from("<IIIII", data, off)
                if not (ilt or name_rva or iat):
                    break
                name_off = _rva_to_off(name_rva, sections)
                if name_off is not None:
                    info.imports.append(_read_cstr(data, name_off))
                off += 20
        # Delay-load import directory (index 13)
        if len(dirs) > 13 and dirs[13][0]:
            off = _rva_to_off(dirs[13][0], sections)
            while off is not None:
                attrs, name_rva = struct.unpack_from("<II", data, off)
                if not name_rva:
                    break
                # If attrs bit0 == 0 the fields are VAs, not RVAs (old-style); handle both.
                if not (attrs & 1) and info.is_64bit:
                    image_base = struct.unpack_from("<Q", data, opt + 24)[0]
                    name_rva -= image_base
                elif not (attrs & 1):
                    image_base = struct.unpack_from("<I", data, opt + 28)[0]
                    name_rva -= image_base
                name_off = _rva_to_off(name_rva, sections)
                if name_off is not None:
                    info.delay_imports.append(_read_cstr(data, name_off))
                off += 32
    except Exception as e:  # corrupt file etc.
        info.error = f"{type(e).__name__}: {e}"
    return info
