"""Everything that runs ffmpeg and ffprobe. The rest of the app uses it as ff.probe, ff.encode and so on.

These are the names the rest of the app uses; to use another one there, add it here. Inside this folder, each file imports
only from files before it in this order: options, encoders, probing, sizes, hdr, commands, stills, quality, encoding."""
# ruff: noqa: F401 - imported for the rest of the app
from . import options
from .commands import (
    AUDIO_CODECS,
    audio_retry_settings,
    fit,
    gpu_decodes,
    length,
    looks_like_anime,
    preview_times,
    recommend,
    sample_times,
    screenshot_times,
    track_kbps,
    trimmed,
    video_args,
)
from .encoders import ENCODERS, VIDEO_EXTS, ToolBroken, detect_encoders, shorten
from .encoding import (
    AudioBroken,
    Outgrown,
    check_output,
    encode,
    health,
    lost,
    partial_path,
    sync,
    verify,
)
from .hdr import (
    detect_tonemapper,
    dv_to_hdr10,
    hdr_losses,
    hdr_report,
    tonemap_filter,
    tonemapper_for,
)
from .probing import (
    MP4_VIDEO,
    dropped_tracks,
    file_key,
    find_seek,
    likely_saving,
    mp4_losses,
    output_streams,
    probe,
    quick_info,
    ss_args,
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
    score_clips,
    tune,
    tune_clips,
)
from .sizes import MAX_HEIGHTS, out_size, padded_size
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
