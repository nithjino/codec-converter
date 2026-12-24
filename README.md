# Codec Converter

A web page for shrinking movies and shows with ffmpeg. It shows what an encode will look like and how big it will be, then encodes files or whole folders in a queue.

![The compare view: a 2.21 GB film estimated at 707 MB with HEVC on the GPU, VMAF 95.3, the original and the encode under a slider](screenshots/compare.webp)

## Using it

Pick a library and a video on the left. Change the settings under **Encoding** on the right. The middle shows the estimated size, the savings and the quality score, above the original and the encode side by side. **File details** lists the tracks and how much of the file is video and audio. **Add to queue** queues the open video, and the **+** beside a file or folder queues it without opening it. Both show a confirmation first.

On a phone, the tabs at the bottom switch between Library, Preview and Encoding.

## Encoders

At startup the app test-encodes with each encoder it supports and offers only the ones that work. On an RX 7800 XT that is `hevc_vaapi`, `av1_vaapi` and `h264_vaapi` on the GPU, plus `libx265`, `libsvtav1` and `libx264` on the CPU. NVENC, Quick Sync and VideoToolbox are used on machines that have them.

## Quality

VMAF scores how close an encode looks to the original, from 0 to 100. At 95, most viewers can't tell the two apart. Netflix counts about 6 points as one step a viewer notices. At 93, the difference shows only on close inspection, and at 90 and below the picture looks softer on a big screen.

For each video, the app encodes 5 clips of 4 seconds and scores them. A binary search then finds the smallest file that reaches the target. This takes about a minute for a 1080p film, and the results are cached. VMAF was trained on SDR, so HDR videos are tonemapped on both sides before scoring. The target comes from `VMAF_TARGET` in `.env`, 95 by default. The **Target VMAF** box under Encoding changes it.

**VMAF pass rule** in Settings, Video, decides what has to reach the target:

- The default is that the average reaches it and no clip scores more than 2 below it.
- *Average, with a clip allowance you choose* lets clips go further below, from 0 to 20 points, or with no limit. Files get smaller, but a dark or grainy stretch can look worse, because easy scenes lift the average.
- *Every clip* judges by the worst clip. Files get bigger, and more of them fail or are skipped.

A new rule applies at once to the open video. Jobs already in the queue and watched folders keep the rule they were queued with.

<img src="screenshots/settings-video.webp" width="600" alt="Settings, Video tab: VMAF pass rule, HDR videos, Crop black bars and the animation detector">

The recommendation has two goals. **For speed**, the default, uses the GPU: AV1, or HEVC where the RX 7000's AV1 encoder would pad the picture, as it does at 1080p. **For quality** uses SVT-AV1 or x265 on the CPU. Its files are about 30% smaller at the same score, but a film can take hours. The queue confirmation says whether a job runs on the GPU or the CPU.

**Auto**, next to Quality, measures each queued file and encodes it at the smallest quality that reaches the target. It skips a file if the encode would save less than 10%. It fails a file if no quality reaches the target.

## Preview

The preview shows the original and the encode either stacked or under a slider you drag. The browser remembers which. There are 10 frames per 30 minutes of video, and at least 3. Zoom is synced between both sides: scroll to zoom, drag to pan, or double-click for 100%.

The size estimate encodes 4 seconds at each frame and scales up to the full length. Copied audio counts at the source's bitrate, and re-encoded audio counts at the bitrate you chose.

## Encoding options

- **Resolution** scales down to 2160p, 1440p, 1080p, 720p or 480p, and never up. Previews of a smaller encode are scaled back to the source size, the way a player shows them.
- **Content** is Auto, Animation or Live Action. Animation is encoded in 10-bit, even from an 8-bit source, because flat colour bands in 8-bit. H.264 is the exception, since few players play 10-bit H.264. libx265 also gets the settings from [kokomins' anime guide](https://kokomins.wordpress.com/2019/10/10/anime-encoding-guide-for-x265-and-why-to-never-use-flac/). Auto decides from the path, such as a folder named "anime" or a fansub name like `[Group] Title - 01.mkv`. **Detect animation with a local AI model** in Settings, Video, also checks the picture with OpenAI's CLIP model. It downloads about 240 MB once and runs on the CPU, and nothing is uploaded.
- **Audio** is copied by default, or re-encoded to Opus or AAC. Copied Blu-ray PCM becomes lossless FLAC, since MKV can't hold it. The recommendation turns FLAC, PCM and ALAC into Opus, because those tracks carry no Atmos or DTS:X. It still copies TrueHD and DTS-HD MA.
- **Keep languages** in Settings, Output, drops audio and subtitle tracks in other languages. It starts as `eng, jpn, kor`. Untagged tracks, forced subtitles and a file's only subtitle track are always kept. If no audio track matches, all audio is kept, so an encode is never silent. Use the codes in the file, usually three letters such as `eng`. Teletext and EIA-608 captions are always dropped, since MKV can't hold them.
- **Crop black bars** in Settings, Video, cuts letterbox bars before encoding. ffmpeg checks 40 points through the film and keeps every area that had picture at any of them. A short full-frame scene between those points, such as an IMAX shot, could be cut, so it is off by default. VMAF compares the encode with the same area of the original.

## HDR

HDR10 videos stay HDR by default, with their 10-bit colour and HDR10 metadata. **HDR videos** in Settings, Video, has three choices:

- *Keep HDR*. You can still tonemap one open video with the **HDR** choice under Encoding.
- *Ask for each HDR video*. The HDR choice under Encoding sets it for the open video. Queueing a folder asks once.
- *Always tonemap to SDR*.

Tonemapping makes an SDR version for TVs and players that show HDR too dark or washed out. The encode is SDR with the HDR metadata removed, and it can't be turned back into HDR. With **Delete original** on, the HDR original is gone too, and the page warns about this.

The app picks a tonemapper at startup and tries the GPU first: VAAPI, then Vulkan, then the CPU. On an RX 7800 XT, VAAPI can't tonemap. Vulkan does about 100 frames a second at 4K, and the CPU about 24. Settings and the queue confirmation say how much time tonemapping adds. VMAF compares a tonemapped encode with the source run through the same tonemapper, so the score measures only the compression.

On a screen and browser that show HDR, the preview shows HDR frames. Otherwise both sides are tonemapped to SDR, and the page warns that they may not match an HDR TV.

Dolby Vision profile 5 files are refused. They have no HDR10 picture underneath, so an encode would play green and purple.

## Other refused videos

Interlaced videos, such as many TV recordings and DVDs, are refused because an encode would show comb lines on movement. The picture itself is checked for those lines, so clean video that is only flagged as interlaced is encoded.

**Deinterlace interlaced videos** in Settings, Video, encodes them with the comb lines removed. It is off by default because it can leave artifacts, such as jagged edges, flicker or softer detail, and they can't be removed later. The VMAF score doesn't show them, since the encode is compared with the source deinterlaced the same way. Try it on a few files first: turn off **Delete original**, add them to the queue again, and watch the results. Don't use **Retry** for this, because a retried job still deletes the original if it was queued that way. ffmpeg's `fieldmatch` puts film frames back together where it can, and `bwdif` rebuilds only the frames that are still combed. The frame rate stays the same.

Videos with a rotation tag, such as upright phone clips, are refused because an encode could play sideways.

## Output files

The encode goes next to the original, so `Movie.mkv` becomes `Movie-encoded.mkv`. An **Output folder** in Settings, Output, puts encodes under that folder at the same path as the source instead. An existing encode is never overwritten. Every encode carries a `CODEC_CONVERTER` tag, and a tagged file is never encoded again. While encoding, the file is a hidden `.partial` file, so media servers don't pick it up half-written.

## Checks on every encode

Every encode is checked after it finishes:

- It has one video stream, the audio and subtitles Keep languages kept, and every attachment.
- Its chapters start where the source's do.
- Its bit depth, colour tags and HDR metadata match the plan, or it is SDR when tonemapped.
- It has the same frames as the source, each at the same time. This catches dropped or repeated frames, which still play.
- Every packet reads, and 20 stretches spread through the file decode cleanly.
- 16 keyframes spread through it each decode from scratch, the way a player starts after you skip ahead.

If the encode or a check fails while the source was decoded on the GPU, the file is encoded once more with CPU decoding before the job fails.

**Thorough integrity check** in Settings, Verification, also decodes every frame and all the audio. It plays each 6-second piece from its own start, the way Jellyfin and Plex stream. Settings and the queue confirmation say how long it adds. That figure comes from the last thorough check on this machine.

**Delete encoded file if verification fails** removes an encode that fails a check. **Damaged audio** re-encodes a file with Opus or AAC audio when the only fault is broken audio copied from the source.

An encode that comes out bigger than the original never replaces it. **Delete encodes that come out bigger than the original**, on by default in Settings, Output, deletes it and marks the job skipped.

## Deleting originals

**Delete original after a successful encode**, in Settings, Output, deletes the source only when all of these are true:

- the encode passed its checks
- it runs as long as the source, within 1% or 2 seconds
- it is smaller than the source
- the source hasn't changed since its encode started.

The encode is saved to disk before the original is touched. Otherwise the original stays, and the job says why. Other hardlinks to the original, and symlinks to it inside the libraries, are pointed at the encode.

Two more options go with it, both off by default:

- **Keep deleted originals in a trash folder** moves the original to a hidden `.codec-converter-trash` folder on the same drive. **Restore** on the job puts it back, so clearing the queue keeps that job. It is deleted for good after `TRASH_DAYS`, 7 by default.
- **Give the encode the original's name** renames `Movie-encoded.mkv` to `Movie.mkv`, so Jellyfin and Plex keep the watch history. It doesn't work with an output folder.

## Queue

The queue survives restarts. An encode cut off by a restart starts over.

<p>
  <img src="screenshots/confirm.webp" width="49%" alt="The queue confirmation, listing the encoder, quality, resolution, tracks and where the encode is saved">
  <img src="screenshots/queue.webp" width="49%" alt="The queue after one encode: 2.21 GB became 509 MB, 77% saved">
</p>

- **Pause all** stops new jobs from starting. **Top** moves a job to the front, and **Hold** skips it until you **Release** it.
- **Pause** on a running job freezes it, and **Resume** carries on from the same frame.
- `ENCODE_HOURS` in `.env` starts jobs only in those hours, such as `1-8` or `22-6`, by the container's clock. Set `TZ` for local time.
- **Encodes at once** in Settings, Performance, runs 1 to 4 jobs together. It starts from `PARALLEL_JOBS` in `.env`. RX 7000 cards have two encoders, so 2 finishes about 1.8 times sooner there. More than that gains nothing.
- **Decode on the GPU** in Settings, Performance, on by default, reads the source on the GPU, which leaves the CPU almost free. Sources the GPU can't read are read on the CPU.

## Finding and watching folders

**Find savings**, above the file list, ranks the videos in a folder by how much an encode would likely save. It reads each file's details without encoding, so it is a rough guide. Queue with Auto to measure each file. Scans run in the background and are listed under **Scans**.

When you queue a folder, the confirmation offers **Queue + watch** and **Watch only**. A watched folder is checked every 30 minutes, and new videos are queued with the same settings. A file must stay unchanged for 10 minutes first, so downloads can finish. **Watched** in the header lists the folders, where you can stop, start or remove each one.

## Run with Docker

```bash
cp .env.example .env   # then set MOUNTS_DIR, LIBRARIES, PUID/PGID, RENDER_GID, APP_USER/APP_PASSWORD
mkdir -p cache         # so Docker doesn't create it as root
docker compose up -d --build
```

Open `http://<host-ip>:<PORT>` from any machine on the LAN.

The page files in `app/static` are mounted from the checkout, so a change there shows after a browser refresh. A change to the Python code needs `docker compose up -d --build`, which restarts a running encode from 0%. Pause the queue and let the current job finish first.

Check that the container sees the GPU:

```bash
docker compose exec codec vainfo
```

The image is Fedora 44 with RPM Fusion's ffmpeg 8, which includes VMAF. `mesa-va-drivers-freeworld` adds H.264 and HEVC GPU encoding, and `mesa-vulkan-drivers` lets the GPU tonemap HDR. Nothing is installed on the host.

## Develop and test

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/python -m pytest -q tests
APP_USER=me APP_PASSWORD=test MEDIA_ROOT=/path/to/media LIBRARIES=Movies CACHE_ROOT=/tmp/cache .venv/bin/uvicorn app.main:app --port 8090
```

On a Mac, run `brew install ffmpeg python` first. Homebrew's ffmpeg has VideoToolbox, VMAF, x265 and SVT-AV1.

## Notes

- **Login.** The sign-in page checks `APP_USER` and `APP_PASSWORD`, and the app won't start without them. A session lasts 30 days, but a restart signs you out. After 10 wrong passwords in a minute, sign-in pauses for a minute. The app uses plain HTTP, so keep it on your LAN.
- **Notifications.** Set `NOTIFY_URL` to an ntfy topic, a Discord webhook or a Gotify URL. You get a message when an encode fails, when an original is kept because a check failed, and when the queue empties.
- **Settings.** They are saved on the server in `CACHE_DIR/prefs.json`, so they are the same on every device and survive rebuilds.
- **Cache.** Preview clips are deleted once measured. Folders unused for 7 days are deleted, then the oldest ones until the cache is under `CACHE_MAX_GB`, 5 by default.
- **Libraries.** Each library is a folder under `MOUNTS_DIR` listed in `LIBRARIES`. Nothing else is reachable. Drives mounted after the container starts still appear.

## Credits

The screenshots show [Big Buck Bunny](https://peach.blender.org/), © 2008 Blender Foundation, www.bigbuckbunny.org, under the [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/) license. For the screenshots, the 4K version was scaled to 1080p and re-encoded at 30 Mbps, to stand in for a Blu-ray rip.

## License

MIT. See [LICENSE](LICENSE).
