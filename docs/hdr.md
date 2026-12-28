# HDR and Dolby Vision

What happens to an HDR video when you encode it, convert it to SDR or preview it. The [README](../README.md) covers the rest of the app.

## What an encode keeps

The page names every HDR format in a video and says what the encode will have, for example `Dolby Vision 8.1, HDR10 → HDR10`. Before you queue it, the page explains whatever is dropped or could look different. Each finished job in the queue shows the same line.

| In the source | libx265, libsvtav1 | Other HEVC and AV1 encoders | Tonemapped to SDR |
|---|---|---|---|
| HDR10, HLG | Kept | Kept | Yes |
| Dolby Vision 8.1, 8.4, 10.1, 10.4 | Kept at full size. A crop or a lower resolution leaves HDR10 or HLG | Becomes HDR10 or HLG | Yes, using its Dolby Vision data with Vulkan |
| Dolby Vision 5, 10.0 (no other picture underneath) | Converted to HDR10. Needs Vulkan, else refused | The same | Yes with Vulkan, else refused |
| Dolby Vision 7 (Blu-ray) | Becomes HDR10 | Becomes HDR10 | Yes, without its second layer |
| Dolby Vision 4, 8.2, 9 (SDR underneath) | Becomes SDR | Becomes SDR | Already SDR |
| HDR10+, HDR Vivid | Becomes HDR10 or HLG | Becomes HDR10 or HLG | Yes, without its scene-by-scene data |
| Looks like HDR but has no label | Encoded as it is, with a warning | The same | No, with a warning |

- **H.264.** The GPU encoders are 8-bit and refuse HDR unless it is tonemapped. `libx264` keeps it, but hardly any device plays HDR in H.264, and the page says so.
- **Keep the video as it is** keeps every format, except Dolby Vision stored in a second video track, as on some Blu-rays.
- **SL-HDR** can't be detected, so the page doesn't mention it.

The original is always kept when its encode loses Dolby Vision, HDR10+ or HDR Vivid, even with **Delete original** on. To replace the file without losing them, copy the video with **Keep the video as it is**. If you tonemap a video, you chose to give up its HDR, so that encode does replace the original.

## Tonemapping to SDR

Tonemapping makes an SDR version for TVs and players that show HDR too dark or washed out. It can't be turned back into HDR. With **Delete original** on, the HDR original is gone too, and the page warns about this.

**HDR videos** in Settings, Video, has three choices:

- *Keep HDR*. You can still tonemap one open video with the **HDR** choice under Encoding.
- *Ask for each HDR video*. The **HDR** choice under Encoding sets it for the open video. Queueing a folder asks once.
- *Always tonemap to SDR*.

At startup the app picks the first tonemapper that works: VAAPI, then Vulkan, then the CPU. VAAPI reads only plain HDR10, so HLG and Dolby Vision go to Vulkan or the CPU. An RX 7800 XT can't tonemap with VAAPI. Its Vulkan does about 100 frames a second at 4K, and the CPU about 24. Settings and the queue confirmation say how much time tonemapping adds.

VMAF compares a tonemapped encode with the source run through the same tonemapper, so the score measures only the compression.

## HDR in the preview

On a screen and browser that show HDR, the preview shows HDR frames, and **Play** plays 10-bit VP9 in HDR, unless you tonemap the video. Otherwise both sides are tonemapped to SDR, and the page warns that they may not match an HDR TV.

Firefox on a Mac shows HDR video but not HDR pictures, so there the frames are SDR and **Play** is HDR. Some browsers show HDR video washed out or too bright. The encode isn't affected.
