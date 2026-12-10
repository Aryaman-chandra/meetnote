"""
Zero-overhead cross-platform active UDP socket table readers & process table helpers.

- Linux: reads `/proc/net/udp` and `/proc/net/udp6` directly (no subprocesses!)
- Windows: calls `iphlpapi.dll` `GetExtendedUdpTable` via ctypes
- macOS: reads `lsof -nP -iUDP` (no Screen Recording or Accessibility permissions)
"""

from __future__ import annotations

import ipaddress
import os
import shutil
import socket
import struct
import subprocess
import sys
from pathlib import Path

from meetnote.detector.base import UDPSocketEntry


# ---------------------------------------------------------------------------
# Linux `/proc/net/udp` & `/proc/net/udp6` parsers
# ---------------------------------------------------------------------------
def _parse_proc_ipv4(hex_ip: str) -> str:
    raw = bytes.fromhex(hex_ip)
    # /proc/net/udp stores IPv4 in host byte order (little-endian on x86_64/arm64)
    val = struct.unpack("<I", raw)[0] if sys.byteorder == "little" else struct.unpack(">I", raw)[0]
    return str(ipaddress.IPv4Address(val))


def _parse_proc_ipv6(hex_ip: str) -> str:
    raw = bytes.fromhex(hex_ip)
    # /proc/net/udp6 stores four 32-bit words in host byte order
    words = struct.unpack("<4I" if sys.byteorder == "little" else ">4I", raw)
    be_bytes = struct.pack(">4I", *words)
    addr = ipaddress.IPv6Address(be_bytes)
    # Unwrap IPv4-mapped IPv6 (::ffff:a.b.c.d) — browsers on Linux commonly use dual-stack UDP6!
    if addr.ipv4_mapped is not None:
        return str(addr.ipv4_mapped)
    return str(addr)


def parse_proc_net_udp_text(text: str, *, ipv6: bool = False) -> list[UDPSocketEntry]:
    """Parse contents of `/proc/net/udp` or `/proc/net/udp6` into connected remote UDP entries."""
    entries: list[UDPSocketEntry] = []
    lines = text.splitlines()
    for line in lines[1:]:
        parts = line.split()
        if len(parts) < 10:
            continue
        local_addr_hex = parts[1]
        rem_addr_hex = parts[2]
        inode_str = parts[9]
        if ":" not in rem_addr_hex or ":" not in local_addr_hex:
            continue
        rem_ip_hex, rem_port_hex = rem_addr_hex.split(":", 1)
        _, local_port_hex = local_addr_hex.split(":", 1)

        rem_port = int(rem_port_hex, 16)
        if rem_port == 0:
            continue  # Unconnected listening/unbound UDP socket

        try:
            rem_ip = _parse_proc_ipv6(rem_ip_hex) if ipv6 else _parse_proc_ipv4(rem_ip_hex)
            ip_obj = ipaddress.ip_address(rem_ip)
        except ValueError:
            continue

        # Skip unspecified, loopback, link-local, and multicast destinations
        if ip_obj.is_unspecified or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast:
            continue

        inode = int(inode_str) if inode_str.isdigit() else None
        entries.append(
            UDPSocketEntry(
                remote_ip=rem_ip,
                remote_port=rem_port,
                local_port=int(local_port_hex, 16),
                inode=inode,
            )
        )
    return entries


def resolve_linux_inodes_to_pids(target_inodes: set[int]) -> dict[int, tuple[int, str]]:
    """
    Lazily map ONLY the specific socket inodes we care about to `(pid, comm)`.
    Scans `/proc/<pid>/fd` only when `target_inodes` is non-empty, keeping idle CPU ~0%.
    """
    if not target_inodes:
        return {}
    wanted = {f"socket:[{inode}]": inode for inode in target_inodes}
    found: dict[int, tuple[int, str]] = {}
    proc_root = Path("/proc")
    try:
        pid_dirs = [p for p in proc_root.iterdir() if p.name.isdigit()]
    except OSError:
        return found

    for pdir in pid_dirs:
        if len(found) == len(wanted):
            break
        fd_dir = pdir / "fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd_name in fds:
            try:
                link = os.readlink(fd_dir / fd_name)
            except OSError:
                continue
            inode = wanted.get(link)
            if inode is not None and inode not in found:
                pid = int(pdir.name)
                try:
                    comm = (pdir / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                except OSError:
                    comm = ""
                found[inode] = (pid, comm)
                if len(found) == len(wanted):
                    break
    return found


def _read_linux_udp_sockets(*, resolve_pids: bool = False) -> list[UDPSocketEntry]:
    entries: list[UDPSocketEntry] = []
    for path_str, is_v6 in (("/proc/net/udp", False), ("/proc/net/udp6", True)):
        p = Path(path_str)
        if not p.exists():
            continue
        try:
            entries.extend(parse_proc_net_udp_text(p.read_text(encoding="utf-8"), ipv6=is_v6))
        except OSError:
            continue

    if resolve_pids and entries:
        inodes = {e.inode for e in entries if e.inode is not None}
        inode_map = resolve_linux_inodes_to_pids(inodes)
        for e in entries:
            if e.inode is not None and e.inode in inode_map:
                e.pid, e.process_name = inode_map[e.inode]
    return entries


# ---------------------------------------------------------------------------
# macOS UDP socket reader (`lsof -nP -iUDP -F pcn`)
# ---------------------------------------------------------------------------
def parse_macos_lsof_udp(output: str) -> list[UDPSocketEntry]:
    """Parse `lsof -nP -iUDP -F pcn` output into connected UDPSocketEntry objects."""
    entries: list[UDPSocketEntry] = []
    cur_pid: int | None = None
    cur_cmd: str | None = None

    for line in output.splitlines():
        if not line:
            continue
        tag, val = line[0], line[1:]
        if tag == "p" and val.isdigit():
            cur_pid = int(val)
        elif tag == "c":
            cur_cmd = val.strip()
        elif tag == "n" and "->" in val:
            local_part, remote_part = val.split("->", 1)
            # Parse remote_part like "74.125.250.10:19305" or "[2001:4860:4864:5::1]:19305"
            if remote_part.startswith("["):
                if "]:" not in remote_part:
                    continue
                ip_str, port_str = remote_part[1:].split("]:", 1)
            else:
                if ":" not in remote_part:
                    continue
                ip_str, port_str = remote_part.rsplit(":", 1)

            if not port_str.isdigit():
                continue
            rem_port = int(port_str)
            try:
                ip_obj = ipaddress.ip_address(ip_str)
            except ValueError:
                continue
            if ip_obj.is_unspecified or ip_obj.is_loopback or ip_obj.is_link_local or ip_obj.is_multicast:
                continue

            local_port = 0
            if ":" in local_part:
                lp = local_part.rsplit(":", 1)[1]
                if lp.isdigit():
                    local_port = int(lp)

            entries.append(
                UDPSocketEntry(
                    remote_ip=str(ip_obj),
                    remote_port=rem_port,
                    local_port=local_port,
                    pid=cur_pid,
                    process_name=cur_cmd,
                )
            )
    return entries


def _read_macos_udp_sockets() -> list[UDPSocketEntry]:
    if not shutil.which("lsof"):
        return []
    try:
        proc = subprocess.run(
            ["lsof", "-nP", "-iUDP", "-F", "pcn"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
        return parse_macos_lsof_udp(proc.stdout)
    except (OSError, subprocess.SubprocessError):
        return []


# ---------------------------------------------------------------------------
# Windows UDP socket reader (`iphlpapi.dll` GetExtendedUdpTable via ctypes)
# ---------------------------------------------------------------------------
def _read_windows_udp_sockets() -> list[UDPSocketEntry]:
    """
    Use Windows `GetExtendedUdpTable` / `netstat -ano -p UDP` fallback.
    Note: Windows `MIB_UDPROW_OWNER_PID` exposes local UDP endpoints; for connected
    remote UDP endpoints on Windows (QUIC/WebRTC), `GetExtendedUdpTable` returns
    bound ports while `Process` + `WASAPI` session telemetry complements it.
    """
    import ctypes
    from ctypes import wintypes

    entries: list[UDPSocketEntry] = []
    try:
        iphlpapi = ctypes.windll.iphlpapi  # type: ignore[attr-defined]
        UDP_TABLE_OWNER_PID = 1

        class MIB_UDPROW_OWNER_PID(ctypes.Structure):
            _fields_ = [
                ("dwLocalAddr", wintypes.DWORD),
                ("dwLocalPort", wintypes.DWORD),
                ("dwOwningPid", wintypes.DWORD),
            ]

        size = wintypes.DWORD(0)
        iphlpapi.GetExtendedUdpTable(None, ctypes.byref(size), False, socket.AF_INET, UDP_TABLE_OWNER_PID, 0)
        if size.value == 0:
            return entries
        buf = ctypes.create_string_buffer(size.value)
        ret = iphlpapi.GetExtendedUdpTable(buf, ctypes.byref(size), False, socket.AF_INET, UDP_TABLE_OWNER_PID, 0)
        if ret != 0:
            return entries

        num_entries = struct.unpack_from("<I", buf.raw, 0)[0]
        row_size = ctypes.sizeof(MIB_UDPROW_OWNER_PID)
        proc_names = list_running_processes()
        for i in range(num_entries):
            row = MIB_UDPROW_OWNER_PID.from_buffer_copy(buf.raw, 4 + i * row_size)
            local_port = socket.ntohs(row.dwLocalPort & 0xFFFF)
            pid = int(row.dwOwningPid)
            entries.append(
                UDPSocketEntry(
                    remote_ip="0.0.0.0",
                    remote_port=0,
                    local_port=local_port,
                    pid=pid,
                    process_name=proc_names.get(pid),
                )
            )
    except Exception:
        pass
    return entries


def read_active_udp_sockets(*, resolve_pids: bool = False) -> list[UDPSocketEntry]:
    """Read active UDP sockets for the current OS."""
    if sys.platform.startswith("linux"):
        return _read_linux_udp_sockets(resolve_pids=resolve_pids)
    if sys.platform == "darwin":
        return _read_macos_udp_sockets()
    if sys.platform.startswith("win"):
        return _read_windows_udp_sockets()
    return []


# ---------------------------------------------------------------------------
# Lightweight cross-platform process table reader (PID -> process name)
# ---------------------------------------------------------------------------
def list_running_processes() -> dict[int, str]:
    """Return mapping of `{pid: process_name}` with near-zero overhead."""
    procs: dict[int, str] = {}
    if sys.platform.startswith("linux"):
        proc_root = Path("/proc")
        try:
            for entry in proc_root.iterdir():
                if not entry.name.isdigit():
                    continue
                try:
                    comm = (entry / "comm").read_text(encoding="utf-8", errors="ignore").strip()
                    if comm:
                        procs[int(entry.name)] = comm
                except OSError:
                    continue
        except OSError:
            pass
        return procs

    if sys.platform == "darwin":
        try:
            res = subprocess.run(
                ["ps", "-axo", "pid=,comm="],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
            )
            for line in res.stdout.splitlines():
                parts = line.strip().split(None, 1)
                if len(parts) == 2 and parts[0].isdigit():
                    procs[int(parts[0])] = Path(parts[1]).name
        except (OSError, subprocess.SubprocessError):
            pass
        return procs

    if sys.platform.startswith("win"):
        try:
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["tasklist", "/FO", "CSV", "/NH"],
                capture_output=True,
                text=True,
                timeout=3,
                check=False,
                creationflags=flags,
            )
            for line in res.stdout.splitlines():
                parts = [p.strip('"') for p in line.split('","')]
                if len(parts) >= 2 and parts[1].isdigit():
                    procs[int(parts[1])] = parts[0]
        except (OSError, subprocess.SubprocessError):
            pass
        return procs

    return procs
