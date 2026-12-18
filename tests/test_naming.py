from datetime import datetime

from kindle2pdf.config import CaptureConfig, Region
from kindle2pdf.naming import timestamped_path, unique_path


def test_timestamped_path_inserts_stamp():
    when = datetime(2026, 12, 18, 21, 15, 0)
    out = timestamped_path("kindle_book.pdf", when)
    assert out == "kindle_book_20261218_211500.pdf"


def test_timestamped_path_keeps_directory_and_adds_suffix():
    when = datetime(2026, 1, 2, 3, 4, 5)
    out = timestamped_path("out/book", when)      # no suffix
    assert out.replace("\\", "/") == "out/book_20260102_030405.pdf"


def test_two_timestamps_differ_by_second():
    a = timestamped_path("b.pdf", datetime(2026, 1, 1, 0, 0, 1))
    b = timestamped_path("b.pdf", datetime(2026, 1, 1, 0, 0, 2))
    assert a != b


def test_unique_path_untouched_when_free(tmp_path):
    p = tmp_path / "book.pdf"
    assert unique_path(p) == str(p)


def test_unique_path_avoids_existing(tmp_path):
    p = tmp_path / "book.pdf"
    p.write_bytes(b"x")
    out = unique_path(p)
    assert out != str(p)
    assert out.endswith("book_1.pdf")


def test_config_resolved_output_timestamps(tmp_path):
    cfg = CaptureConfig(region=Region(0, 0, 10, 10),
                        output_pdf=str(tmp_path / "book.pdf"),
                        timestamp_output=True)
    out = cfg.resolved_output()
    assert out != str(tmp_path / "book.pdf")
    assert "book_" in out and out.endswith(".pdf")


def test_config_resolved_output_no_timestamp(tmp_path):
    target = tmp_path / "book.pdf"
    cfg = CaptureConfig(region=Region(0, 0, 10, 10),
                        output_pdf=str(target), timestamp_output=False)
    assert cfg.resolved_output() == str(target)   # free -> unchanged
