"""Tests for playlist ordering, drag-reorder, loop modes (off/one/all), and shuffle."""

from __future__ import annotations

import random

from media import PlaylistItem, PlaylistManager


def _item(idx: int) -> PlaylistItem:
    return PlaylistItem(
        id=f"id{idx}",
        path=f"C:/media/v{idx}.mkv",
        title=f"Video {idx}",
        duration=100.0,
        size_bytes=1024,
        has_video=True,
        has_audio=True,
        width=1280,
        height=720,
        video_codec="h264",
        fps=30.0,
    )


def test_add_play_next_and_reorder() -> None:
    pl = PlaylistManager()
    a, b, c = _item(1), _item(2), _item(3)
    pl.add(a)
    pl.add(b)
    pl.play(a.id)
    pl.add(c, play_next=True)
    assert [x.id for x in pl.items] == ["id1", "id3", "id2"]

    pl.reorder(["id2", "id1", "id3"])
    assert [x.id for x in pl.items] == ["id2", "id1", "id3"]
    assert pl.current_index() == 1


def test_loop_off_one_all_behavior() -> None:
    pl = PlaylistManager(loop_mode="off")
    a, b = _item(1), _item(2)
    pl.add(a)
    pl.add(b)
    pl.play(a.id)

    assert pl.next(auto=True) == b
    assert pl.next(auto=True) is None

    pl.set_loop_mode("one")
    assert pl.next(auto=True) == b  # auto EOF repeats current
    pl.play(a.id)
    assert pl.next(auto=False) == b  # manual Next advances even in loop one

    pl.set_loop_mode("all")
    assert pl.next(auto=True) == a  # wraps to start
    assert pl.prev() == b or pl.prev() == a


def test_loop_all_prev_wraps() -> None:
    pl = PlaylistManager(loop_mode="all")
    a, b, c = _item(1), _item(2), _item(3)
    pl.add(a)
    pl.add(b)
    pl.add(c)
    pl.play(a.id)
    assert pl.prev() == c


def test_shuffle_covers_all_before_repeating() -> None:
    rng = random.Random(42)
    pl = PlaylistManager(loop_mode="off", shuffle=True, rng=rng)
    items = [_item(i) for i in range(1, 6)]
    for it in items:
        pl.add(it)

    seen = [pl.play(items[0].id).id]
    while True:
        nxt = pl.next(auto=True)
        if nxt is None:
            break
        seen.append(nxt.id)

    assert len(seen) == 5
    assert set(seen) == {x.id for x in items}

    # With loop_mode="all", shuffle starts a new cycle after completing all 5
    pl.set_loop_mode("all")
    nxt2 = pl.next(auto=True)
    assert nxt2 is not None
    assert nxt2.id != seen[-1]


def test_remove_current_and_non_current() -> None:
    pl = PlaylistManager()
    a, b, c = _item(1), _item(2), _item(3)
    pl.add(a)
    pl.add(b)
    pl.add(c)
    pl.play(b.id)

    _, was_cur = pl.remove(a.id)
    assert not was_cur
    assert pl.current_id == b.id

    _, was_cur2 = pl.remove(b.id)
    assert was_cur2
    assert pl.current_id is None
