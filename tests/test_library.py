"""Checking paths, finding videos, and turning a goal into settings: app/library.py."""
import os

import pytest
from fastapi import HTTPException
from helpers import empty_app, fresh_main

from app import ffmpeg as ff


def test_safe_path_blocks_escapes(tmp_path, monkeypatch):
    from app import library
    safe_path = library.safe_path
    root = tmp_path / "media"
    (root / "show").mkdir(parents=True)
    (root / "show" / "ep.mkv").write_bytes(b"x")
    (tmp_path / "secret").write_text("s")
    (root / "link").symlink_to(tmp_path / "secret")
    root = root.resolve()
    monkeypatch.setattr(library, "MEDIA_ROOT", root)
    monkeypatch.setattr(library, "LIBRARIES", [])
    assert safe_path("show/ep.mkv") == root / "show" / "ep.mkv"
    assert safe_path("/show/ep.mkv") == root / "show" / "ep.mkv"  # leading slash stays inside root
    for bad in ("../secret", "show/../../secret", "link"):
        with pytest.raises(HTTPException) as e:
            safe_path(bad)
        assert e.value.status_code == 403
    # with a library list, other drives sharing the mount (and the root itself) are off limits
    monkeypatch.setattr(library, "LIBRARIES", ["show"])
    (root / "OtherDrive").mkdir()
    (root / "OtherDrive" / "x.mkv").write_bytes(b"x")
    assert safe_path("show/ep.mkv") == root / "show" / "ep.mkv"
    for bad in ("OtherDrive/x.mkv", "", "show/../OtherDrive"):
        with pytest.raises(HTTPException) as e:
            safe_path(bad)
        assert e.value.status_code == 403


def test_encoded_name_next_to_original(tmp_path):
    from app.library import encoded_path, videos_under
    d = tmp_path / "Blade (1998)"
    (d / "Blade (1998).trickplay").mkdir(parents=True)
    for n in ("Blade (1998).mkv", "Blade (1998)-encoded.mkv", "Extra.mp4", ".Blade (1998)-encoded.mkv.partial",
              "Blade (1998)-original.avi",
              "movie.nfo", "folder.jpg"):
        (d / n).write_bytes(b"x")
    assert encoded_path(d / "Blade (1998).mkv") == d / "Blade (1998)-encoded.mkv"
    assert encoded_path(d / "Extra.mp4") == d / "Extra-encoded.mkv"
    assert [f.name for f in videos_under(d)] == ["Blade (1998).mkv", "Extra.mp4"]
    assert videos_under(d / "Blade (1998)-encoded.mkv") == []  # never re-encode our own output
    (d / os.fsdecode(b"No M\xe1s.mkv")).write_bytes(b"x")  # Latin-1 name: can't be hashed or sent as JSON
    bad = []
    assert [f.name for f in videos_under(d, bad)] == ["Blade (1998).mkv", "Extra.mp4"]
    assert [os.path.basename(b) for b in bad] == ["No M\ufffds.mkv"]


def test_videos_under_skips_hidden_and_follows_file_links(tmp_path, monkeypatch):
    monkeypatch.setenv("MEDIA_ROOT", str(tmp_path))
    monkeypatch.setenv("LIBRARIES", "")
    main = fresh_main()
    d = tmp_path / "Lib"
    for f in ("b/2.MKV", "b c/1.mp4", ".hidden/x.mkv", "b/.y.mkv", "b/notes.txt", "a-encoded.mkv"):
        (d / f).parent.mkdir(parents=True, exist_ok=True)
        (d / f).write_bytes(b"x")
    (d / "a-link").symlink_to(d / "b c" / "1.mp4")  # no video ending of its own
    (d / "loop.mkv").symlink_to(d / "loop.mkv")
    (d / "gone.mkv").symlink_to(d / "nothing.mkv")
    (d / "dir").symlink_to(d / "b")
    assert main.library.videos_under(d) == [d / "b c" / "1.mp4", d / "b" / "2.MKV"]
    assert main.replacing._symlinks_to({d / "b c" / "1.mp4"}) == [(d / "a-link", d / "b c" / "1.mp4")]


def test_parse_langs():
    from app.library import parse_langs
    assert parse_langs(" ENG, jpn  fr") == ["eng", "jpn", "fr"]
    assert parse_langs("") == []
    with pytest.raises(HTTPException):
        parse_langs("english")


def test_goal_settings(tmp_path, monkeypatch):
    main = empty_app(tmp_path, monkeypatch)
    main.library.available[:] = ["hevc_vaapi", "h264_vaapi", "libx264", "copy"]
    info = {"video_codec": "h264", "pix_fmt": "yuv420p", "width": 1920, "height": 1080, "interlaced": False, "hdr": False,
            "audio": [{"codec": "aac", "channels": 2}]}
    assert main.library.goal_settings("play", info) == {"container": "mp4", "audio": "copy", "encoder": "copy"}
    four_k = main.library.goal_settings("play", {**info, "width": 3840, "height": 2160, "audio": [{"codec": "dts", "channels": 6}]})
    assert four_k == {"container": "mp4", "audio": "aac", "kbps": 384, "encoder": "h264_vaapi", "max_height": 1080}
    assert main.library.goal_settings("play", {**info, "interlaced": True})["deinterlace"]
    assert main.library.goal_settings("small", info)["encoder"] == "hevc_vaapi"
    monkeypatch.setattr(ff.options, "TONEMAP", None)
    with pytest.raises(ValueError, match="tonemap"):
        main.library.goal_settings("play", {**info, "hdr": True, "pix_fmt": "yuv420p10le"})
    with pytest.raises(ValueError, match="vp8"):
        main.library.goal_settings("mp4", {**info, "video_codec": "vp8"})


def test_every_film_container_is_listed_but_no_disc_or_game_parts(tmp_path):
    from app.library import videos_under
    films = ["a.FLV", "b.mpeg", "c.mpg", "d.vob", "e.ogm", "f.rmvb", "g.3gp", "h.mts", "i.wtv", "j.mkv"]
    for n in (*films, "VIDEO_TS.VOB", "VTS_01_1.VOB", "cutscene.m2v", "game.iso", "data.dat", "TROPHY.TRP"):
        (tmp_path / n).write_bytes(b"x")
    assert [f.name for f in videos_under(tmp_path)] == films
    assert videos_under(tmp_path / "VTS_01_1.VOB") == []  # nor when it's picked itself


def test_a_damaged_state_file_is_kept(tmp_path, monkeypatch, capsys):
    library = empty_app(tmp_path, monkeypatch).library
    assert library.load_json(library.PREFS_FILE) is None and not capsys.readouterr().out  # none yet
    library.save_json(library.SETTINGS_FILE, {"a": 1}, private=True)
    assert library.load_json(library.SETTINGS_FILE) == {"a": 1} and library.SETTINGS_FILE.stat().st_mode & 0o777 == 0o600
    library.SETTINGS_FILE.write_text('{"a"')
    assert library.load_json(library.SETTINGS_FILE, "using .env") is None and "using .env" in capsys.readouterr().out
    assert not library.SETTINGS_FILE.exists() and library.SETTINGS_FILE.with_suffix(".corrupt").read_text() == '{"a"'
