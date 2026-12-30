"""Offline CLI regressions for archive failures and optional media."""

import json

import pytest

from threadhoard import cli


@pytest.fixture
def offline_id(monkeypatch, sample_thread):
    # Single-post and batch post mode share the same syndication client.
    monkeypatch.setattr(cli.SYND, "fetch", lambda pid, **kw: {"id_str": pid, "text": "ok"})
    monkeypatch.setattr(cli, "build", lambda *args, **kw: sample_thread)
    return sample_thread.start_id


@pytest.mark.parametrize("options", [["--batch"], ["--mode", "post"], ["--mode", "thread"]])
def test_output_directory_exits_4(options, offline_id, tmp_path, capsys):
    assert cli.main([*options, offline_id, "--output", str(tmp_path)]) == 4
    captured = capsys.readouterr()
    assert not captured.out
    assert "error:" in captured.err


@pytest.mark.parametrize("mode,step", [("post", "to_tweet"), ("thread", "render_markdown")])
def test_archive_internal_error_exits_4(mode, step, offline_id, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise KeyError("shape changed")

    monkeypatch.setattr(cli, step, fail)
    assert cli.main(["--mode", mode, offline_id]) == 4
    captured = capsys.readouterr()
    assert not captured.out
    assert "shape changed" in captured.err


@pytest.mark.parametrize("mode", ["post", "thread"])
def test_media_error_still_writes_archive(mode, offline_id, monkeypatch, capsys):
    def fail(*args, **kwargs):
        raise OSError("media unavailable")

    monkeypatch.setattr(cli, "fetch_media", fail)
    assert cli.main(["--mode", mode, offline_id, "--media", "--json"]) == 0
    archive = json.loads(capsys.readouterr().out)
    assert any(post["id"] == offline_id for post in archive["posts"])
    notes = archive.get("diagnostics", archive)["media_notes"]
    assert any("media unavailable" in note for note in notes)
