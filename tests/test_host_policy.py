"""Tests for host policy state machine, room access control, and server-side enforcement."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from broadcaster import Broadcaster
from config import AppConfig
from room import ADMIN_SENTINEL, Client, HostPermissionError, RoomManager


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.closed = False

    async def send_json(self, payload: dict) -> None:
        self.sent.append(payload)

    async def close(self, **_: object) -> None:
        self.closed = True


def _make_room(tmp_path: Path, **cfg_overrides) -> tuple[RoomManager, Broadcaster]:
    loop = asyncio.new_event_loop()
    cfg = AppConfig(**cfg_overrides)
    bc = Broadcaster(loop=loop, get_config=lambda: cfg)
    # Give broadcaster a dummy loaded file so clock/control tests work
    bc.path = "dummy.mkv"
    bc.duration = 120.0
    bc.has_video = True
    bc.has_audio = True
    room = RoomManager(broadcaster=bc, get_config=lambda: cfg)
    return room, bc


def test_first_joiner_promotion_and_reset_on_last_leave(tmp_path: Path) -> None:
    room, bc = _make_room(tmp_path, host_policy="first_joiner")
    v1 = Client(FakeWS(), ip="192.168.1.10", name="Alice")
    v2 = Client(FakeWS(), ip="192.168.1.11", name="Bob")

    room.add_client(v1)
    assert room.host_id == v1.id
    assert room.can_client_control(v1)

    room.add_client(v2)
    assert room.host_id == v1.id
    assert not room.can_client_control(v2)

    bc.seek(45.0)
    asyncio.run(room.remove_client(v1))
    assert room.host_id == v2.id
    assert room.can_client_control(v2)

    asyncio.run(room.remove_client(v2))
    assert room.host_id is None
    assert not bc.active
    assert bc.seek_target == 0.0


def test_admin_preview_does_not_steal_first_joiner_host(tmp_path: Path) -> None:
    room, _ = _make_room(tmp_path, host_policy="first_joiner")
    preview = Client(FakeWS(), is_admin_preview=True)
    v1 = Client(FakeWS(), ip="192.168.1.10", name="Alice")

    room.add_client(preview)
    assert room.host_id is None  # preview does not take host automatically under first_joiner

    room.add_client(v1)
    assert room.host_id == v1.id

    room.take_host()
    assert room.host_id == preview.id
    assert not room.can_client_control(v1)
    assert room.can_client_control(preview)

    room.release_host()
    assert room.host_id == v1.id


def test_admin_only_policy_blocks_viewer_host(tmp_path: Path) -> None:
    room, _ = _make_room(tmp_path, host_policy="first_joiner")
    v1 = Client(FakeWS(), ip="192.168.1.10", name="Alice")
    preview = Client(FakeWS(), is_admin_preview=True)

    room.add_client(v1)
    assert room.host_id == v1.id

    room.set_host_policy("admin")
    assert room.host_id == ADMIN_SENTINEL
    assert not room.can_client_control(v1)

    with pytest.raises(HostPermissionError):
        room.assign_host(v1.id)

    room.add_client(preview)
    assert room.host_id == preview.id

    asyncio.run(room.remove_client(preview))
    assert room.host_id == ADMIN_SENTINEL  # stays admin-owned, never falls back to v1


def test_manual_policy_no_auto_promotion(tmp_path: Path) -> None:
    room, _ = _make_room(tmp_path, host_policy="manual")
    v1 = Client(FakeWS(), ip="192.168.1.10", name="Alice")
    v2 = Client(FakeWS(), ip="192.168.1.11", name="Bob")

    room.add_client(v1)
    room.add_client(v2)
    assert room.host_id is None

    room.assign_host(v2.id)
    assert room.host_id == v2.id

    asyncio.run(room.remove_client(v2))
    assert room.host_id is None  # no auto-promotion to v1


def test_let_everyone_control_and_server_enforcement(tmp_path: Path) -> None:
    room, bc = _make_room(tmp_path, host_policy="manual")
    v1 = Client(FakeWS(), ip="192.168.1.10", name="Alice")
    room.add_client(v1)

    assert not room.handle_viewer_control(v1, {"action": "pause"})
    assert not bc.paused

    room.let_everyone_control = True
    assert room.handle_viewer_control(v1, {"action": "pause"})
    assert bc.paused


def test_pause_on_host_disconnect(tmp_path: Path) -> None:
    room, bc = _make_room(tmp_path, host_policy="first_joiner", pause_on_host_disconnect=True)
    v1 = Client(FakeWS(), ip="192.168.1.10", name="Alice")
    v2 = Client(FakeWS(), ip="192.168.1.11", name="Bob")

    room.add_client(v1)
    room.add_client(v2)
    assert not bc.paused

    asyncio.run(room.remove_client(v1))
    assert bc.paused


def test_room_pin_rate_limit_lock_and_max_viewers(tmp_path: Path) -> None:
    room, _ = _make_room(tmp_path, pin_enabled=True, pin_code="2468", max_viewers=1)
    for _ in range(5):
        ok, _ = room.verify_pin("192.168.1.50", "0000")
        assert not ok
    ok, msg = room.verify_pin("192.168.1.50", "2468")
    assert not ok
    assert "Too many" in msg

    assert room.verify_pin("192.168.1.51", "2468")[0]

    v1 = Client(FakeWS(), ip="192.168.1.51", name="Alice")
    room.add_client(v1)
    gate = room.check_join_allowed("192.168.1.52")
    assert gate is not None and gate[0] == "room_full"

    room.locked = True
    room.max_viewers = 5
    gate2 = room.check_join_allowed("192.168.1.52")
    assert gate2 is not None and gate2[0] == "room_locked"
