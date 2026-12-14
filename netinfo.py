"""LAN interface discovery, virtual-adapter filtering, IP ranking, and live monitoring."""

from __future__ import annotations

import asyncio
import ipaddress
import socket
import urllib.parse
from dataclasses import asdict, dataclass
from typing import Any, Callable, Mapping, Optional, Sequence

import psutil

VIRTUAL_NAME_KEYWORDS = (
    "vethernet",
    "virtualbox",
    "vbox",
    "vmware",
    "vmnet",
    "docker",
    "wsl",
    "hyper-v",
    "virbr",
    "veth",
    "loopback",
    "bluetooth",
    "npcap",
    "teredo",
    "isatap",
    "tailscale",
    "zerotier",
    "hamachi",
)

# Well-known virtual NIC vendor OUIs (6 hex chars, lowercase, no separators)
VIRTUAL_MAC_OUIS = (
    "005056",  # VMware
    "000c29",  # VMware
    "000569",  # VMware
    "080027",  # VirtualBox
    "00155d",  # Microsoft Hyper-V
    "001c42",  # Parallels
    "0242ac",  # Docker bridge
)


@dataclass(frozen=True)
class NetworkCandidate:
    """A candidate LAN IPv4 address for sharing the stream."""

    ip: str
    adapter: str
    is_up: bool
    private_tier: int  # 3=192.168.x.x, 2=10.x.x.x, 1=172.16-31.x.x, 0=other
    is_default_route: bool
    source: str  # "psutil" | "udp_fallback"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _normalize_mac(raw: str) -> str:
    return "".join(ch for ch in (raw or "").lower() if ch in "0123456789abcdef")


def is_virtual_adapter(adapter_name: str, mac_addresses: Sequence[str] = ()) -> bool:
    """Return True if the adapter name or any associated MAC belongs to a virtual NIC."""
    low = (adapter_name or "").lower()
    if any(kw in low for kw in VIRTUAL_NAME_KEYWORDS):
        return True
    for mac in mac_addresses:
        norm = _normalize_mac(mac)
        if len(norm) >= 6 and norm[:6] in VIRTUAL_MAC_OUIS:
            return True
    return False


def private_range_tier(ip_str: str) -> Optional[int]:
    """
    Classify an IPv4 address for ranking, or return None if unusable.

    Returns:
        3 for 192.168.0.0/16
        2 for 10.0.0.0/8
        1 for 172.16.0.0/12
        0 for other unicast global/CGNAT IPv4
        None for loopback, link-local (169.254.x.x), unspecified, multicast, or invalid.
    """
    try:
        addr = ipaddress.IPv4Address(ip_str.split("%", 1)[0].strip())
    except ValueError:
        return None
    if addr.is_loopback or addr.is_link_local or addr.is_unspecified or addr.is_multicast:
        return None
    if addr in ipaddress.IPv4Network("192.168.0.0/16"):
        return 3
    if addr in ipaddress.IPv4Network("10.0.0.0/8"):
        return 2
    if addr in ipaddress.IPv4Network("172.16.0.0/12"):
        return 1
    return 0


def get_udp_connect_ip(targets: Sequence[tuple[str, int]] = (("8.8.8.8", 80), ("192.168.1.1", 80))) -> Optional[str]:
    """
    Determine the local outbound IP using a UDP socket connect() without sending packets.
    Returns None if no valid non-loopback/non-link-local IPv4 is found.
    """
    for target in targets:
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sock.settimeout(0.2)
            sock.connect(target)
            ip = sock.getsockname()[0]
            if private_range_tier(ip) is not None:
                return ip
        except OSError:
            continue
        finally:
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
    return None


def _extract_macs_and_ipv4(entries: Sequence[Any]) -> tuple[list[str], list[str]]:
    """Extract MAC addresses and IPv4 addresses from psutil addr tuples or dicts."""
    macs: list[str] = []
    ipv4s: list[str] = []
    af_link = getattr(psutil, "AF_LINK", -1)
    for item in entries:
        if isinstance(item, dict):
            fam = item.get("family")
            addr = str(item.get("address") or "")
        else:
            fam = getattr(item, "family", None)
            addr = str(getattr(item, "address", "") or "")
        if fam == socket.AF_INET:
            ipv4s.append(addr)
        elif fam == af_link or fam == "AF_LINK":
            macs.append(addr)
    return macs, ipv4s


def discover_lan_candidates(
    addrs: Optional[Mapping[str, Sequence[Any]]] = None,
    stats: Optional[Mapping[str, Any]] = None,
    udp_fallback_fn: Callable[[], Optional[str]] = get_udp_connect_ip,
) -> list[NetworkCandidate]:
    """
    Discover and rank candidate LAN IPv4 addresses.

    Filters out loopback, link-local (169.254.x.x), and virtual adapters.
    Ranks active (up) interfaces first, then private ranges (192.168 > 10 > 172.16-31),
    then default-route tie-breaker. Falls back to UDP connect() if psutil yields none.
    """
    if addrs is None:
        addrs = psutil.net_if_addrs()
    if stats is None:
        stats = psutil.net_if_stats()

    udp_ip = udp_fallback_fn()
    candidates: list[NetworkCandidate] = []
    seen_ips: set[str] = set()

    for iface_name, entries in addrs.items():
        macs, ipv4s = _extract_macs_and_ipv4(entries)
        if is_virtual_adapter(iface_name, macs):
            continue

        st = stats.get(iface_name)
        is_up = bool(st.get("isup", True) if isinstance(st, dict) else getattr(st, "isup", True)) if st is not None else True

        for raw_ip in ipv4s:
            tier = private_range_tier(raw_ip)
            if tier is None:
                continue
            ip = raw_ip.split("%", 1)[0].strip()
            if ip in seen_ips:
                continue
            seen_ips.add(ip)
            candidates.append(
                NetworkCandidate(
                    ip=ip,
                    adapter=iface_name,
                    is_up=is_up,
                    private_tier=tier,
                    is_default_route=(ip == udp_ip),
                    source="psutil",
                )
            )

    if not candidates and udp_ip:
        tier = private_range_tier(udp_ip)
        if tier is not None:
            candidates.append(
                NetworkCandidate(
                    ip=udp_ip,
                    adapter="Default Route (UDP fallback)",
                    is_up=True,
                    private_tier=tier,
                    is_default_route=True,
                    source="udp_fallback",
                )
            )

    candidates.sort(
        key=lambda c: (
            int(c.is_up),
            int(c.is_default_route),
            c.private_tier,
            _adapter_priority_hint(c.adapter),
        ),
        reverse=True,
    )
    return candidates


def _adapter_priority_hint(name: str) -> int:
    low = (name or "").lower()
    if "wi-fi" in low or "wifi" in low or "wlan" in low:
        return 2
    if "ethernet" in low or "eth" in low:
        return 1
    return 0


def build_share_url(
    host: str,
    port: int,
    pin: str = "",
    include_pin: bool = False,
) -> str:
    """Build the viewer URL for sharing / QR generation."""
    clean_host = (host or "127.0.0.1").strip()
    if ":" in clean_host and not clean_host.startswith("["):
        clean_host = f"[{clean_host}]"
    base = f"http://{clean_host}:{int(port)}/"
    if include_pin and pin:
        return f"{base}?pin={urllib.parse.quote(pin, safe='')}"
    return base


class NetworkMonitor:
    """Polls network interfaces every `interval` seconds and tracks the selected host."""

    def __init__(
        self,
        get_config: Callable[[], Any],
        on_change: Optional[Callable[[dict[str, Any]], None]] = None,
        interval: float = 5.0,
    ) -> None:
        self._get_config = get_config
        self._on_change = on_change
        self._interval = interval
        self._last_snapshot: Optional[dict[str, Any]] = None
        self._task: Optional[asyncio.Task[None]] = None

    def snapshot(self) -> dict[str, Any]:
        cfg = self._get_config()
        candidates = discover_lan_candidates()
        candidate_ips = [c.ip for c in candidates]
        best_ip = candidate_ips[0] if candidate_ips else "127.0.0.1"

        manual = (cfg.manual_host or "").strip()
        selected = (cfg.selected_ip or "").strip()
        if manual:
            active_host = manual
            selection_mode = "manual"
        elif selected and selected in candidate_ips:
            active_host = selected
            selection_mode = "selected"
        else:
            active_host = best_ip
            selection_mode = "auto"

        share_url = build_share_url(
            active_host,
            cfg.port,
            pin=cfg.pin_code if cfg.pin_enabled else "",
            include_pin=bool(cfg.pin_enabled and cfg.include_pin_in_link),
        )
        return {
            "candidates": [c.to_dict() for c in candidates],
            "best_ip": best_ip,
            "selected_ip": selected,
            "manual_host": manual,
            "active_host": active_host,
            "selection_mode": selection_mode,
            "port": cfg.port,
            "bind_address": cfg.bind_address,
            "share_url": share_url,
        }

    def start(self, loop: asyncio.AbstractEventLoop) -> None:
        self._last_snapshot = self.snapshot()
        self._task = loop.create_task(self._poll_loop())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    async def _poll_loop(self) -> None:
        while True:
            await asyncio.sleep(self._interval)
            try:
                snap = self.snapshot()
                if snap != self._last_snapshot:
                    self._last_snapshot = snap
                    if self._on_change is not None:
                        self._on_change(snap)
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
