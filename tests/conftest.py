"""Shared by every test file; pytest loads it first."""
import functools
import subprocess

import pytest
from helpers import ffmpeg

from app import ffmpeg as ff

# each app start asks these; the answers don't change during a run, and without a GPU they take half a minute
for _detect in ("detect_encoders", "detect_tonemapper", "detect_avif", "detect_hdr_clips"):
    setattr(ff, _detect, functools.cache(getattr(ff, _detect)))


@pytest.fixture(scope="session")
def clip(tmp_path_factory):
    """A 20 s 720p clip with sound, as (its library folder, its path). Tests copy it, never change it."""
    root = tmp_path_factory.mktemp("media")
    (root / "Show" / "S01").mkdir(parents=True)
    path = root / "Show" / "S01" / "ep1.mkv"
    subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc2=size=1280x720:rate=24",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", "20",
                    "-c:v", "libx264", "-crf", "18", "-c:a", "aac", "-b:a", "128k", str(path)], check=True)
    return root, path


@pytest.fixture(scope="session")
def phone(tmp_path_factory):
    """A 6 s upright phone clip: stored sideways with a rotation tag, AAC audio, and where it was filmed."""
    d = tmp_path_factory.mktemp("phone")
    ffmpeg("-f", "lavfi", "-i", "testsrc2=size=640x360:rate=30:d=6,noise=alls=20:allf=t", "-f", "lavfi", "-i", "sine=d=6",
           "-c:v", "libx264", "-preset", "veryfast", "-c:a", "aac", str(d / "flat.mov"))
    ffmpeg("-display_rotation:v:0", "90", "-i", str(d / "flat.mov"), "-c", "copy", "-metadata", "location=+37.1-122.1/",
           str(d / "phone.mov"))
    return d / "phone.mov"
