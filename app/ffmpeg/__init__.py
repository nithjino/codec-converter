"""Everything that runs ffmpeg and ffprobe. The rest of the app uses it as ff.probe, ff.encode and so on.

These are the names the rest of the app uses; to use another one there, add it here. Inside this folder, each file imports
only from files before it in this order: options, encoders, probing, commands, stills, quality, encoding."""
# ruff: noqa: F401 - imported for the rest of the app
from . import options
from .commands import (
    AUDIO_CODECS,
    MAX_HEIGHTS,
    _tonemap,
    audio_retry_settings,
    detect_tonemapper,
    dv_to_hdr10,
    fit,
    gpu_decodes,
    hdr_losses,
    hdr_report,
    length,
    looks_like_anime,
    out_size,
    padded_size,
    recommend,
    sample_times,
    screenshot_times,
    tonemapper_for,
    track_kbps,
    trimmed,
    video_args,
)
from .encoders import ENCODERS, VIDEO_EXTS, ToolBroken, detect_encoders
from .encoding import (
    AudioBroken,
    Outgrown,
    check_output,
    encode,
    health,
    partial_path,
    sync,
    verify,
)
from .probing import (
    MP4_VIDEO,
    _seek,
    _ss,
    file_key,
    likely_saving,
    mp4_losses,
    output_streams,
    probe,
    quick_info,
)
from .quality import (
    MAX_GAP,
    TUNE_CLIPS,
    VMAF_TARGET,
    Cancelled,
    check_target,
    estimate,
    floor,
    passes,
    score,
    tune,
)
from .stills import (
    detect_avif,
    detect_crop,
    detect_hdr_clips,
    motion,
    original_still,
    sample,
    sample_size,
    settings_key,
)
