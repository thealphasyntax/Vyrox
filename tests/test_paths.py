"""Tests for path canonicalization, traversal protection, and filename sanitization."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from media import (
    PathValidationError,
    is_within_allowed_roots,
    resolve_within_root,
    sanitize_filename,
    validate_media_file,
)


def test_resolve_within_root_valid_names(tmp_path: Path) -> None:
    sub = tmp_path / "Show S02 (Ep.01-08)"
    sub.mkdir()
    vid = sub / "Episode 01 (1080p) [日本語].mkv"
    vid.write_bytes(b"fake")

    res = resolve_within_root(tmp_path, "Show S02 (Ep.01-08)/Episode 01 (1080p) [日本語].mkv")
    assert res == vid.resolve()


@pytest.mark.parametrize(
    "malicious",
    [
        "../secret.mkv",
        "..\\secret.mkv",
        "sub/../../secret.mkv",
        "",
        "   ",
        "video.mkv\x00.txt",
        "\\\\server\\share\\movie.mkv",
        "//server/share/movie.mkv",
        "\\\\?\\C:\\Windows\\win.ini",
        "C:relative.mkv",
        "CON.mkv",
        "sub/NUL",
    ],
)
def test_resolve_within_root_blocks_traversal_and_special_paths(tmp_path: Path, malicious: str) -> None:
    (tmp_path / "sub").mkdir(exist_ok=True)
    with pytest.raises(PathValidationError):
        resolve_within_root(tmp_path, malicious, must_exist=False)


def test_resolve_within_root_blocks_absolute_escape(tmp_path: Path) -> None:
    root = tmp_path / "allowed"
    root.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"x")

    with pytest.raises(PathValidationError):
        resolve_within_root(root, str(outside))


def test_is_within_allowed_roots(tmp_path: Path) -> None:
    r1 = tmp_path / "movies"
    r2 = tmp_path / "other"
    r1.mkdir()
    r2.mkdir()
    inside = r1 / "clip.mp4"
    inside.write_bytes(b"x")
    outside = r2 / "secret.mp4"
    outside.write_bytes(b"x")

    assert is_within_allowed_roots(inside, [r1]) == inside.resolve()
    with pytest.raises(PathValidationError):
        is_within_allowed_roots(outside, [r1])


def test_symlink_escape_is_blocked(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"secret")
    link = root / "escape.mkv"
    try:
        os.symlink(outside, link)
    except OSError:
        pytest.skip("Symlink privilege not available on this Windows account")

    with pytest.raises(PathValidationError):
        resolve_within_root(root, "escape.mkv")


def test_validate_media_file_extensions(tmp_path: Path) -> None:
    good = tmp_path / "Movie (2026).mkv"
    good.write_bytes(b"data")
    bad = tmp_path / "script.exe"
    bad.write_bytes(b"mz")

    assert validate_media_file(good) == good.resolve()
    with pytest.raises(PathValidationError):
        validate_media_file(bad)
    with pytest.raises(PathValidationError):
        validate_media_file(tmp_path)


def test_sanitize_filename_handles_long_unicode_and_reserved() -> None:
    long_name = "日本語_" + ("a" * 240) + ".mkv"
    cleaned = sanitize_filename(long_name, max_len=120)
    assert cleaned.endswith(".mkv")
    assert len(cleaned) <= 120
    assert sanitize_filename("CON.mp4").startswith("_CON")
    assert "/" not in sanitize_filename("../../evil:name?.mkv")
