"""Tests for LAN IP discovery, private-range ranking, virtual filtering, and UDP fallback."""

from __future__ import annotations

import socket

import psutil

from netinfo import build_share_url, discover_lan_candidates


def _addr(family, address: str) -> dict:
    return {"family": family, "address": address}


def test_ranks_private_ranges_and_filters_loopback_linklocal_virtual() -> None:
    addrs = {
        "Loopback Pseudo-Interface 1": [_addr(socket.AF_INET, "127.0.0.1")],
        "Wi-Fi": [
            _addr(psutil.AF_LINK, "B4-8C-9D-65-A5-D3"),
            _addr(socket.AF_INET, "169.254.81.115"),  # link-local -> skipped
        ],
        "vEthernet (WSL)": [
            _addr(psutil.AF_LINK, "00-15-5D-12-34-56"),
            _addr(socket.AF_INET, "172.24.160.1"),
        ],
        "VirtualBox Host-Only Network": [_addr(socket.AF_INET, "192.168.56.1")],
        "VMware Network Adapter VMnet8": [_addr(socket.AF_INET, "192.168.180.1")],
        "DockerNAT": [_addr(socket.AF_INET, "10.0.75.1")],
        "Ethernet 4": [
            # Windows renamed VMware NIC detected via MAC OUI
            _addr(psutil.AF_LINK, "00-50-56-C0-00-08"),
            _addr(socket.AF_INET, "192.168.203.1"),
        ],
        "Corp VPN": [_addr(socket.AF_INET, "172.20.4.15")],
        "Office LAN": [_addr(socket.AF_INET, "10.12.0.42")],
        "Home Ethernet": [
            _addr(psutil.AF_LINK, "58-11-22-83-3C-BF"),
            _addr(socket.AF_INET, "192.168.1.50"),
        ],
    }
    stats = {k: {"isup": True} for k in addrs}

    cands = discover_lan_candidates(addrs=addrs, stats=stats, udp_fallback_fn=lambda: "192.168.1.50")
    ips = [c.ip for c in cands]

    assert ips == ["192.168.1.50", "10.12.0.42", "172.20.4.15"]
    assert cands[0].is_default_route is True


def test_up_interface_beats_down_interface() -> None:
    addrs = {
        "Ethernet": [_addr(socket.AF_INET, "192.168.1.10")],
        "Wi-Fi": [_addr(socket.AF_INET, "10.0.0.25")],
    }
    stats = {
        "Ethernet": {"isup": False},
        "Wi-Fi": {"isup": True},
    }
    cands = discover_lan_candidates(addrs=addrs, stats=stats, udp_fallback_fn=lambda: "10.0.0.25")
    assert cands[0].ip == "10.0.0.25"


def test_udp_fallback_used_when_psutil_yields_nothing() -> None:
    addrs = {
        "Loopback": [_addr(socket.AF_INET, "127.0.0.1")],
        "Hyper-V Virtual Ethernet": [_addr(socket.AF_INET, "172.18.0.1")],
    }
    stats = {k: {"isup": True} for k in addrs}
    cands = discover_lan_candidates(addrs=addrs, stats=stats, udp_fallback_fn=lambda: "192.168.0.105")
    assert len(cands) == 1
    assert cands[0].ip == "192.168.0.105"
    assert cands[0].source == "udp_fallback"


def test_default_route_10x_beats_unrouted_192() -> None:
    addrs = {
        "Wi-Fi": [_addr(socket.AF_INET, "10.0.0.15")],
        "Secondary Ethernet": [_addr(socket.AF_INET, "192.168.88.5")],
    }
    stats = {"Wi-Fi": {"isup": True}, "Secondary Ethernet": {"isup": True}}
    cands = discover_lan_candidates(addrs=addrs, stats=stats, udp_fallback_fn=lambda: "10.0.0.15")
    assert cands[0].ip == "10.0.0.15"
    assert cands[0].is_default_route is True


def test_build_share_url_with_and_without_pin() -> None:
    assert build_share_url("192.168.1.5", 8080) == "http://192.168.1.5:8080/"
    assert build_share_url("192.168.1.5", 8080, pin="4321", include_pin=False) == "http://192.168.1.5:8080/"
    assert build_share_url("192.168.1.5", 8080, pin="4321", include_pin=True) == "http://192.168.1.5:8080/?pin=4321"
