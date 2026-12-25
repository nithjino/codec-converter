"""What the app switches while it runs: at startup, or from Settings.

Always use these as options.GPU_DECODE and so on. "from .options import GPU_DECODE" would copy the value once
and miss every change."""

GPU_DECODE = True  # decode sources on the GPU too; the app sets it from Settings
DEINTERLACE = False  # encode interlaced video by removing its comb lines, instead of refusing it; also from Settings
TONEMAP = None  # what detect_tonemapper found: {"name", "label", "fps4k"}; None: this machine can't tonemap
AVIF_STILLS = False  # libaom-av1 is here, so HDR stills can go to the browser as HDR10 AVIF; set at startup
