"""The size of the encoded picture: cropped, scaled down, and padded by some encoders."""
from .encoders import ENCODERS

MAX_HEIGHTS = [2160, 1440, 1080, 720, 480]
FIT_HEIGHTS = [*MAX_HEIGHTS, 360, 240]  # a size limit may need less than the page offers


def scaled_size(info, max_height, crop=None):
    """(w, h) to downscale to, keeping aspect with even dims; None if no downscale is needed. A cropped picture
    shrinks by the factor that fits the whole frame in max_height, so "Max 1080p" stays a 1080p-class picture. An
    upright picture is measured by its width: an upright 1080p phone clip is 1080 wide."""
    side = min(info["width"], info["height"])
    if not max_height or side <= max_height:
        return None
    if max_height not in FIT_HEIGHTS:
        raise ValueError(f"bad max_height {max_height}")
    w, h = crop[:2] if crop else (info["width"], info["height"])
    return round(w * max_height / side / 2) * 2, round(h * max_height / side / 2) * 2


def crop_of(settings):
    """[w, h, x, y] of picture to keep, or None. settings["crop"] is resolved per file by detect_crop first."""
    crop = settings.get("crop")
    if crop is True:
        raise ValueError("crop is on but this file's black bars haven't been measured")
    return crop or None


def out_size(settings, info):
    """(w, h) of the encoded picture: cropped, then downscaled."""
    crop = crop_of(settings)
    return (scaled_size(info, settings.get("max_height"), crop)
            or (tuple(crop[:2]) if crop else (info["width"], info["height"])))


def padded_size(settings, info):
    """(w, h) the encoder will really output if it pads the picture with black, else None."""
    a = ENCODERS[settings["encoder"]]["pad_to"]
    w, h = out_size(settings, info)
    if not a or (w % a[0] == 0 and h % a[1] == 0):
        return None
    # measured on the RX 7800 XT: 1080 rows become 1082 (a hardware quirk, not 1088); others round up to 16
    return -(-w // a[0]) * a[0], 1082 if h == 1080 else -(-h // a[1]) * a[1]
