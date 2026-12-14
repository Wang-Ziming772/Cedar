"""Regression tests for safe, user-visible upload filenames."""

import pytest

from app.services.document import _sanitize_filename


def test_sanitize_filename_preserves_unicode_display_name() -> None:
    assert _sanitize_filename("深度学习技术报告（最终版）.pdf") == "深度学习技术报告（最终版）.pdf"


def test_sanitize_filename_removes_path_components() -> None:
    assert _sanitize_filename(r"..\uploads/项目资料.md") == "项目资料.md"


def test_sanitize_filename_replaces_windows_forbidden_characters() -> None:
    assert _sanitize_filename('资料:版本?1*.pdf') == "资料_版本_1.pdf"


@pytest.mark.parametrize(
    ("original", "expected"),
    [
        ("CON.txt", "_CON.txt"),
        ("aux.PDF", "_aux.PDF"),
        ("COM1.md", "_COM1.md"),
        ("lpt9.txt", "_lpt9.txt"),
    ],
)
def test_sanitize_filename_prefixes_windows_device_names(
    original: str,
    expected: str,
) -> None:
    assert _sanitize_filename(original) == expected
