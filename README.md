# Codec Converter

A web page for shrinking movies and shows with ffmpeg. It shows what an encode will look like and how big it will be, then encodes files or whole folders in a queue. It also converts single videos you drop on the page.

![The compare view: a 2.21 GB film estimated at 707 MB with HEVC on the GPU, VMAF 95.3, the original and the encode under a slider](screenshots/compare.webp)

## Using it

Pick a library and a video on the left. Change the settings under **Encoding** on the right. The middle shows the estimated size, the savings and the quality score, above the original and the encode side by side. **File details** lists the tracks and how much of the file is video and audio. **Add to queue** queues the open video, and the **+** beside a file or folder queues it without opening it. Both show a confirmation first.

On a phone, the tabs at the bottom switch between Library, Preview and Encoding.

## Quick convert

Click **Quick convert** in the header, or drop a video anywhere on the page. Choose what it's for, then download the result:

- **Plays anywhere** makes an MP4 with H.264 and AAC, up to 1080p. If the picture already qualifies, it is copied and not re-encoded. HDR becomes SDR.
- **Smaller, looks the same** makes an HEVC MP4 at the smallest size that reaches the target quality.
- **Fit a size limit** makes an MP4 under the MB you choose, such as 10 or 25 for a chat. It encodes in H.264 on the CPU in two passes, and lowers the resolution when the limit is tight.
- **Change to MP4 only** copies the picture bit for bit, so it takes seconds.

You can trim the video first, except when only changing it to MP4. **Compare first** opens it in the preview.

The video is uploaded to your own server and nowhere else. The upload and its results are deleted after 24 hours without use. An upload needs free disk space of twice its size plus 2 GB. A quick convert goes ahead of everything in the queue. If every encode slot is busy, it takes the next one that frees up. It also runs while the queue is paused and outside the encode hours, and **Hold all**, **Retry failed** and **Clear** leave it alone. The result has no GPS location in it.

## Presets

**Preset**, at the top of Encoding, fills in all the settings at once, for the open video or for folders you queue:

| Preset | What it does |
|---|---|
| Movies and shows | HEVC on the GPU, at the smallest size that looks the same (VMAF 95). MKV, audio copied. |
| Movies and shows, smallest files | The same quality with AV1 on the CPU. Smaller, but a film can take hours. |
| Best quality | HEVC at VMAF 97. |
| Save space | HEVC at VMAF 90 with Opus audio. Softer on a big screen. |
| Plays anywhere | MP4 with H.264 and AAC, up to 1080p. HDR becomes SDR. |
| Phone or tablet | A 720p MP4 with HEVC and AAC. |
| Change to MP4 only | The picture is copied, not encoded. |

You can change any setting afterwards. **Save as preset** keeps your current settings under a name, on every device.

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

**Auto**, next to Quality, measures each queued file and encodes it at the smallest quality that reaches the target. It skips a file if the encode would save less than 10%. When a file is too close to that line to call, it samples up to 12 more places first. It fails a file if no quality reaches the target.

## Preview

The preview shows the original and the encode either stacked or under a slider you drag. The browser remembers which. There are 10 frames per 30 minutes of video, and at least 3. Zoom is synced between both sides: scroll to zoom, drag to pan, or double-click for 100%.

**Play** plays 4 seconds from the chosen frame on both sides, in step. Zoom, pan and the slider work while it plays. Browsers can't play every codec, so both clips are converted to H.264 at a quality high enough to show the encode's own flaws. HDR plays as real HDR (10-bit VP9) on a screen and browser that support it, unless you tonemap the video.

The size estimate encodes 4 seconds at each frame and scales up to the full length. Copied audio counts at the source's bitrate, and re-encoded audio counts at the bitrate you chose. **Likely** is the range the real size should fall in. It held for 81% of 4,603 finished encodes.

## Encoding options

- **Format** is MKV or MP4. MP4 plays on phones, in browsers and in video editors. It can't hold picture subtitles, subtitle styling, attached fonts or cover art. Audio it can't hold becomes AAC. The page says what the open video would lose, and a video that would lose something always keeps its original.
- **Keep the video as it is**, under Encoder, copies the picture without encoding. Use it to change MKV to MP4, or to change only the audio.
- **Resolution** scales down to 2160p, 1440p, 1080p, 720p or 480p, and never up. Previews of a smaller encode are scaled back to the source size, the way a player shows them.
- **Content** is Auto, Animation or Live Action. Animation is encoded in 10-bit, even from an 8-bit source, because flat colour bands in 8-bit. H.264 is the exception, since few players play 10-bit H.264. libx265 also gets the settings from [kokomins' anime guide](https://kokomins.wordpress.com/2019/10/10/anime-encoding-guide-for-x265-and-why-to-never-use-flac/). Auto decides from the path, such as a folder named "anime" or a fansub name like `[Group] Title - 01.mkv`. **Detect animation with a local AI model** in Settings, Video, also checks the picture with OpenAI's CLIP model. It downloads about 240 MB once and runs on the CPU, and nothing is uploaded.
- **Film grain** appears with SVT-AV1. Grain is expensive to keep, so *Recreate* takes it out, compresses the clean picture, and has the player draw grain like it. Use it only on grainy films, at the level that matches the grain: on a clean picture it softens fine detail. Drawn grain never matches the original's pixel by pixel, which VMAF would punish, so these encodes are scored without their grain against a near-lossless copy that lost the same grain. The score then says how well the rest is compressed, but not whether detail went with the grain. Compare both sides to see that. Measuring takes longer.
- **Audio** is copied by default, or re-encoded to Opus or AAC. Copied Blu-ray PCM becomes lossless FLAC, since MKV can't hold it. The recommendation turns FLAC, PCM and ALAC into Opus, because those tracks carry no Atmos or DTS:X. It still copies TrueHD and DTS-HD MA.
- **Keep languages** in Settings, Output, drops audio and subtitle tracks in other languages. It starts as `eng, jpn, kor`. Untagged tracks, forced subtitles and a file's only subtitle track are always kept. If no audio track matches, all audio is kept, so an encode is never silent. Use the codes in the file, usually three letters such as `eng`. Teletext and EIA-608 captions are always dropped, since MKV can't hold them.
- **Add a stereo track to surround videos** in Settings, Output, keeps the surround track as the default and adds a stereo one next to it, with louder dialogue and evened-out volume (AAC, 192 kbps). It is made from the first surround track that is kept. A video that already has stereo in that language doesn't get one.
- **Crop black bars** in Settings, Video, cuts letterbox bars before encoding. ffmpeg checks 40 points through the film and keeps every area that had picture at any of them. A short full-frame scene between those points, such as an IMAX shot, could be cut, so it is off by default. VMAF compares the encode with the same area of the original.

## HDR

The page names every HDR format in a video and says what the encode will have, for example `Dolby Vision 8.1, HDR10 → HDR10`. Whatever is dropped, or could look different, is explained before you queue it. Each finished job in the queue shows the same line.

| In the source | libx265, libsvtav1 | Other HEVC and AV1 encoders | Tonemapped to SDR |
|---|---|---|---|
| HDR10, HLG | Kept | Kept | Yes |
| Dolby Vision 8.1, 8.4, 10.1, 10.4 | Kept at full size. A crop or a lower resolution leaves HDR10 or HLG | Becomes HDR10 or HLG | Yes, using its Dolby Vision data with Vulkan |
| Dolby Vision 5, 10.0 (no other picture underneath) | Converted to HDR10. Needs Vulkan, else refused | The same | Yes with Vulkan, else refused |
| Dolby Vision 7 (Blu-ray) | Becomes HDR10 | Becomes HDR10 | Yes, without its second layer |
| Dolby Vision 4, 8.2, 9 (SDR underneath) | Becomes SDR | Becomes SDR | Already SDR |
| HDR10+, HDR Vivid | Becomes HDR10 or HLG | Becomes HDR10 or HLG | Yes, without its scene-by-scene data |
| Looks like HDR but has no label | Encoded as it is, with a warning | The same | No, with a warning |

The GPU H.264 encoders are 8-bit and refuse HDR unless it is tonemapped. `libx264` keeps it, but hardly any device plays HDR in H.264, and the page says so. **Keep the video as it is** keeps every format, except Dolby Vision stored in a second video track, as on some Blu-rays. SL-HDR can't be detected, so it isn't reported.

**HDR videos** in Settings, Video, has three choices:

- *Keep HDR*. You can still tonemap one open video with the **HDR** choice under Encoding.
- *Ask for each HDR video*. The HDR choice under Encoding sets it for the open video. Queueing a folder asks once.
- *Always tonemap to SDR*.

Tonemapping makes an SDR version for TVs and players that show HDR too dark or washed out. The encode is SDR with the HDR metadata removed, and it can't be turned back into HDR. With **Delete original** on, the HDR original is gone too, and the page warns about this.

The app picks a tonemapper at startup and tries the GPU first: VAAPI, then Vulkan, then the CPU. VAAPI reads only plain HDR10, so HLG and Dolby Vision go to Vulkan or the CPU. On an RX 7800 XT, VAAPI can't tonemap. Vulkan does about 100 frames a second at 4K, and the CPU about 24. Settings and the queue confirmation say how much time tonemapping adds. VMAF compares a tonemapped encode with the source run through the same tonemapper, so the score measures only the compression.

On a screen and browser that show HDR, the preview shows HDR frames. Otherwise both sides are tonemapped to SDR, and the page warns that they may not match an HDR TV. Firefox on a Mac shows HDR video but not HDR pictures, so there the frames are SDR and **Play** is HDR. Some browsers show HDR video washed out or too bright; the encode isn't affected.

An original is always kept when its encode loses Dolby Vision, HDR10+ or HDR Vivid, even with **Delete original** on. To replace the file without losing them, copy the video with **Keep the video as it is**. A tonemapped encode does replace such an original, since you chose to give up its HDR.

## File types

The app reads MKV, MP4, MOV, AVI, WMV, FLV, MPEG, VOB, TS, 3GP, OGV, OGM, RealMedia, MXF, DV and WTV files. It leaves out the numbered parts of a DVD folder, such as `VTS_01_1.VOB`, because its menus need every part. It also leaves out disc images and `.m2v` files, which are often parts of games.

## Interlaced and rotated videos

Interlaced videos, such as many TV recordings and DVDs, are refused because an encode would show comb lines on movement. The picture itself is checked for those lines, so clean video that is only flagged as interlaced is encoded.

**Deinterlace interlaced videos** in Settings, Video, encodes them with the comb lines removed. It is off by default because it can leave artifacts, such as jagged edges, flicker or softer detail, and they can't be removed later. The VMAF score doesn't show them, since the encode is compared with the source deinterlaced the same way. Try it on a few files first: turn off **Delete original**, add them to the queue again, and watch the results. Don't use **Retry** for this, because a retried job still deletes the original if it was queued that way. ffmpeg's `fieldmatch` puts film frames back together where it can, and `bwdif` rebuilds only the frames that are still combed. The frame rate stays the same.

Videos with a rotation tag, such as upright phone clips, are turned while encoding, so they play upright everywhere. They are decoded on the CPU.

## Output files

The encode goes next to the original, so `Movie.mkv` becomes `Movie-encoded.mkv`, or `.mp4` with that format. An **Output folder** in Settings, Output, puts encodes under that folder at the same path as the source instead. An existing encode is never overwritten. Every encode carries a `CODEC_CONVERTER` tag, and a tagged file is never encoded again. While encoding, the file is a hidden `.partial` file, so media servers don't pick it up half-written.

## Checks on every encode

Every encode is checked after it finishes:

- It has one video stream, the audio and subtitles Keep languages kept, the added stereo track, and every attachment.
- Its chapters start where the source's do.
- Its bit depth, colour tags and HDR metadata match the plan, or it is SDR when tonemapped.
- It has the same frames as the source, each at the same time. This catches dropped or repeated frames, which still play.
- Every packet reads, and 20 stretches spread through the file decode cleanly.
- 16 keyframes spread through it each decode from scratch, the way a player starts after you skip ahead.

If the encode or a check fails while the source was decoded on the GPU, the file is encoded once more with CPU decoding before the job fails.

**Thorough integrity check** in Settings, Verification, also decodes every frame and all the audio. It plays each 6-second piece from its own start, the way Jellyfin and Plex stream. Settings and the queue confirmation say how long it adds. That figure comes from the last thorough check on this machine.

**Delete encoded file if verification fails** removes an encode that fails a check. **Damaged audio** re-encodes a file with Opus or AAC audio when the only fault is broken audio copied from the source.

An encode that comes out bigger than the original never replaces it. **Delete encodes that come out bigger than the original**, on by default in Settings, Output, deletes it and marks the job skipped. From halfway through, the encode is stopped as soon as it is clearly going to be bigger, which saves the rest of the time.

## Deleting originals

**Delete original after a successful encode**, in Settings, Output, deletes the source only when all of these are true:

- the encode passed its checks
- it runs as long as the source, within 1% or 2 seconds
- it is smaller than the source
- the source hasn't changed since its encode started.

The encode is saved to disk before the original is touched. Otherwise the original stays, and the job says why. Other hardlinks to the original, and symlinks to it inside the libraries, are pointed at the encode. The libraries are searched for symlinks at most once an hour, so one made since the last search is missed and stops working.

**If the original has other hardlinks** changes what happens to them. A torrent that is still seeding often shares its file with the library through a hardlink, and pointing it at the encode breaks the seeding. *Skip the file* leaves such files alone. *Wait until they are gone* holds the job, checks every hour, and encodes the file once the original has no other hardlinks. A torrent that seeds straight from the library has no hardlink, so the app can't notice it. Don't queue those until they are done.

Two more options go with it, both off by default:

- **Keep deleted originals in a trash folder** moves the original to a hidden `.codec-converter-trash` folder on the same drive. **Restore** on the job puts it back, with its hardlinks, so clearing the queue keeps that job. It is deleted for good after 7 days, or as many as you set below it.
- **Give the encode the original's name** renames `Movie-encoded.mkv` to `Movie.mkv` (or `Movie.mp4`), so Jellyfin and Plex keep the watch history. It doesn't work with an output folder.

## Queue

The queue survives restarts. An encode cut off by a restart starts over.

<p>
  <img src="screenshots/confirm.webp" width="49%" alt="The queue confirmation, listing the encoder, quality, resolution, tracks and where the encode is saved">
  <img src="screenshots/queue.webp" width="49%" alt="The queue after one encode: 2.21 GB became 509 MB, 77% saved">
</p>

- **Pause all** stops new jobs from starting, except quick converts. **Top** moves a job to the front, and **Hold** skips it until you **Release** it.
- **Pause** on a running job freezes it, and **Resume** carries on from the same frame.
- **Only start encodes at certain hours** in Settings, Schedule, keeps the queue to those hours, such as 22:00 to 06:00. Pick your time zone there too: the container's clock is UTC unless `TZ` is set.
- **Encodes at once** in Settings, Performance, runs 1 to 4 jobs together. It starts from `PARALLEL_JOBS` in `.env`. RX 7000 cards have two encoders, so 2 finishes about 1.8 times sooner there. More than that gains nothing.
- **Decode on the GPU** in Settings, Performance, on by default, reads the source on the GPU, which leaves the CPU almost free. Sources the GPU can't read are read on the CPU.

**History**, under the totals in the Queue panel, shows how much space encodes saved over time and in each library. It counts every finished encode, also one whose original was kept, and stays when you clear the queue or reset the totals. What was saved before this existed is in the table but not in the chart, since its dates weren't kept.

## Finding and watching folders

**Find savings**, above the file list, ranks the videos in a folder by how much an encode would likely save. It reads each file's details without encoding, so it is a rough guide. Queue with Auto to measure each file. Scans run in the background and are listed under **Scans**.

**The pulse button** next to it checks the videos in a folder for damage, without encoding or changing anything. *Quick check* reads each file through and decodes 20 short parts. *Every frame* decodes all of it, which misses nothing but takes minutes per film. The result lists each damaged file with the error ffmpeg gave. The check runs at the lowest CPU priority, so encodes come first, and a restart carries on where it was.

When you queue a folder, the confirmation offers **Queue + watch** and **Watch only**. A watched folder is checked every 30 minutes, or as often as Settings, Schedule says, and new videos are queued with the same settings. A file must stay unchanged for 10 minutes first, so downloads can finish. **Watched** in the header lists the folders, where you can stop, start or remove each one.

A watch can have rules, so that only some videos are queued: only H.264 or only codecs older than HEVC, only files of at least so many GB, and only files that haven't changed for so many days. Set them in the same confirmation, or later with **Rules** under **Watched**. Videos that don't match are looked at again at every check, so a file is queued once it's old enough. The rules don't apply to the plain **Queue** button.

## Scripts, phones, Sonarr and Radarr

Set `API_TOKEN` in `.env` to at least 16 characters. `openssl rand -hex 24` makes a good one. Requests can then send it as `Authorization: Bearer <token>`, as `X-Api-Key`, or as the password of basic authentication. It works for `/api/` only.

**Sonarr and Radarr.** Watch the folder here first. In Sonarr or Radarr, add a **Webhook** connection for *On File Import* and *On File Upgrade*, with the URL `http://<host-ip>:8090/api/hooks/new-files`, the method POST, any user name and the token as the password. New files are then queued as soon as they are imported, without the wait for the next check.

The other way round, the app can tell Sonarr, Radarr, Jellyfin and Plex when an encode has replaced a file, so they show the new one at once. Connect them in **Settings, Servers**, with their address, such as `http://192.168.1.5:8096`, and an API key. Plex's key is its [X-Plex-Token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/). They may mount your videos under another path. Folders are matched by name, so a library folder in Jellyfin or Plex needs the same last name as a folder here, such as `/data/Movies` for `Movies`. The same page shows whether each one answers and matches.

**Pause while someone is watching**, on the same page, freezes the running encodes while something plays on Jellyfin or Plex. They carry on from the same frame when it stops or is paused.

**A script or a phone shortcut** converts a video in four requests:

```bash
API=http://<host-ip>:8090/api AUTH="Authorization: Bearer <token>"
curl -H "$AUTH" -T clip.mov "$API/quick?name=clip.mov"                      # {"path": "@quick/..."}
curl -H "$AUTH" --json '{"path": "@quick/...", "goal": "size", "size_mb": 10}' "$API/quick/convert"   # {"job": 12}
curl -H "$AUTH" "$API/jobs/12"                                              # repeat until "state" is "done"
curl -H "$AUTH" -OJ "$API/jobs/12/download"
```

The goals are `play`, `small`, `size` and `mp4`. The goal picks the settings, and any of these sent with it to `quick/convert` replaces its choice:

| Option | Value |
| --- | --- |
| `encoder` | Such as `av1_vaapi`, `hevc_vaapi` or `libx265`, if it works on this machine |
| `auto_target` | The VMAF to reach. The app measures the file and picks the quality |
| `vmaf_rule`, `vmaf_gap` | `both`, `average` or `worst`, and how far under the target a clip may score with `average` |
| `quality`, `preset` | The encoder's own values, instead of `auto_target` |
| `max_height` | 2160, 1440, 1080, 720 or 480 |
| `container` | `mp4` or `mkv` |
| `audio`, `kbps` | `copy`, `aac` or `opus`, and the bitrate |
| `langs` | Audio and subtitle languages to keep, such as `"eng, jpn"` |
| `start`, `end` | Trim, in seconds |
| `add_stereo`, `anime`, `crop`, `deinterlace`, `tonemap` | `true` or `false` |
| `grain` | Film grain to recreate, 1 to 50, for encoders that can |
| `thorough_check` | `true` decodes every frame of the result |
| `delete_bad_output` | `true` fails the job when the result doesn't pass its check. Otherwise the job is `done`, with the problem in `error` |
| `delete_bigger` | `true` deletes a result bigger than the upload, and `false` keeps it. Only `small` deletes it unless told |

For example, `{"path": "@quick/...", "goal": "small", "encoder": "av1_vaapi", "auto_target": 95}`. `size` always uses libx264 at the quality that fits, and `mp4` never changes the picture. A job can also end as `failed`, `cancelled` or `skipped`, with the reason in `error`. `small` skips a file it would shrink by less than 10%.

## Run with Docker

On Linux, make a folder for the app and run the setup script in it:

```bash
mkdir codec-converter && cd codec-converter
curl -fsSLO https://raw.githubusercontent.com/nithjino/codec-converter/main/setup.sh
sh setup.sh
docker compose up -d
```

The script asks where your videos are and what to sign in with. It finds the GPU and the user and group IDs itself, and writes `.env`. Each folder inside the one you name becomes a library. Everyday settings are on the page, in **Settings**. The rest are explained in [.env.example](.env.example).

Open `http://<host-ip>:8090` from any machine on the LAN. To update, run `docker compose pull && docker compose up -d`.

| GPU | What it needs |
|---|---|
| AMD, Intel | Nothing more. The drivers are in the image. |
| NVIDIA | The driver and [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) on the host. The script then adds `compose.nvidia.yaml`. |
| None | Nothing more. The script adds `compose.cpu.yaml`, and encodes run on the CPU. |

Only AMD has been tested on real hardware so far.

### From source

```bash
git clone https://github.com/nithjino/codec-converter && cd codec-converter
./setup.sh
docker compose up -d --build
```

In a checkout, `compose.override.yaml` builds the image from the source. The page files in `app/static` are mounted from the checkout, so a change there shows after a browser refresh. A change to the Python code needs `docker compose up -d --build`, which restarts a running encode from 0%. Pause the queue and let the current job finish first.

Check that the container sees the GPU:

```bash
docker compose exec codec vainfo
```

The image is Fedora 44 with RPM Fusion's ffmpeg 8, which includes VMAF. `mesa-va-drivers-freeworld` adds H.264 and HEVC GPU encoding on AMD, `intel-media-driver` and `intel-vpl-gpu-rt` do so on Intel, and `mesa-vulkan-drivers` lets the GPU tonemap HDR. Nothing is installed on the host.

## Develop and test

```bash
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt pytest httpx
.venv/bin/python -m pytest -q tests
APP_USER=me APP_PASSWORD=test MEDIA_ROOT=/path/to/media LIBRARIES=Movies CACHE_ROOT=/tmp/cache .venv/bin/uvicorn app.main:app --port 8090
```

On a Mac, run `brew install ffmpeg python` first. Homebrew's ffmpeg has VideoToolbox, VMAF, x265 and SVT-AV1.

### Where to change what

The server is Python, in `app/`. Each feature has its own file, which starts by saying what it does:

| File | What it does |
|---|---|
| `main.py` | Starts the app, saves the page's settings, clears old previews |
| `library.py` | Reads `.env` settings, checks paths, turns goals into encode settings |
| `config.py` | The `.env` settings that the Settings window can change: hours, trash days, notifications, media servers |
| `login.py` | Sign-in and `API_TOKEN` |
| `preview.py` | Browsing, stills, clips, size estimate, VMAF |
| `queue.py` | Adding, holding, retrying and clearing jobs, totals, the trash |
| `worker.py` | Runs a job from start to finish, replaces the original, sends notifications |
| `quick.py` | Quick convert |
| `scans.py` | Savings finder |
| `watch.py` | Watched folders, and the Sonarr and Radarr webhook |
| `servers.py` | Tells Jellyfin, Plex, Sonarr and Radarr about replaced files, and asks who is watching |
| `detect.py` | The optional animation detector |

Everything that runs ffmpeg is in `app/ffmpeg/`, and the files above call it as `ff.`:

| File | What it does |
|---|---|
| `options.py` | The switches that change while the app runs, such as GPU decoding |
| `encoders.py` | The encoder list, and which ones work on this machine |
| `probing.py` | Reads a file's details, and picks the tracks to keep |
| `commands.py` | Turns settings into ffmpeg arguments: size, audio, size limit, HDR to SDR |
| `stills.py` | Stills, clips and samples for the previews, black bars |
| `quality.py` | VMAF, the quality search, the size estimate |
| `encoding.py` | The full encode, and the checks on its output |

The page is `app/static/`: `index.html`, `style.css` and these scripts, with no build step:

| File | What it does |
|---|---|
| `base.js` | Shared by the others: formatting, saved settings, calls to the server, messages |
| `encoding.js` | The Encoding panel, HDR, the VMAF rule, presets |
| `library.js` | The list of folders and files |
| `scans.js` | Savings finder |
| `preview.js` | The open video: details, recommendation, stills |
| `compare.js` | Moving preview, zoom, slider, phone layout |
| `measure.js` | Estimated size, VMAF, Auto quality |
| `watched.js` | The Watched panel |
| `queue.js` | Adding to the queue, and the Queue panel |
| `history.js` | Space saved over time |
| `quick.js` | Quick convert |
| `settings.js` | What each control does when it changes, and the Settings window |
| `boot.js` | Starts the page and refreshes it |

The scripts share their names, and `index.html` loads them in order: code that runs as a file loads can only use names from the files above it. To find the code behind a button, search `app/static` for its `id`. To follow it to the server, search `app/` for the `/api/...` address it calls.

The tests are in `tests/`, one file for each app file: `tests/test_queue.py` tests `app/queue.py`. `test_replacing.py` covers the part of `worker.py` that deletes or keeps originals. Shared helpers are in `helpers.py`, and the shared videos in `conftest.py`. To test one file:

```bash
.venv/bin/python -m pytest -q tests/test_queue.py
```

## Notes

- **Login.** The sign-in page checks `APP_USER` and `APP_PASSWORD`, and the app won't start without them unless `LOGIN=off`. A session lasts 30 days, but a restart signs you out. After 10 wrong passwords in a minute, sign-in pauses for a minute. The app uses plain HTTP, so keep it on your LAN.
- **No login.** `LOGIN=off` in `.env` removes the sign-in page. Anyone who can reach the port can then queue encodes and delete originals, so use it only on a network you trust, or behind a proxy that signs people in. Changes sent by other websites you have open are still refused.
- **Notifications.** Enter an ntfy topic, a Discord webhook or a Gotify URL in Settings, Servers. You get a message when an encode fails, when an original is kept because a check failed, and when the queue empties.
- **Settings.** They are saved on the server in `CACHE_DIR/prefs.json`, so they are the same on every device and survive rebuilds. Encode hours, trash days, the watch interval, notifications and media servers are in `settings.json` there. It holds the servers' API keys, so only the app's user can read it. They start from `.env`, and what you change on the page wins.
- **Cache.** Preview clips are deleted once measured. Folders unused for 7 days are deleted, then the oldest ones until the cache is under `CACHE_MAX_GB`, 5 by default.
- **Libraries.** Each library is a folder under `MOUNTS_DIR` listed in `LIBRARIES`. Nothing else is reachable. Drives mounted after the container starts still appear.

## Credits

The screenshots show [Big Buck Bunny](https://peach.blender.org/), © 2008 Blender Foundation, www.bigbuckbunny.org, under the [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/) license. For the screenshots, the 4K version was scaled to 1080p and re-encoded at 30 Mbps, to stand in for a Blu-ray rip.

## License

MIT. See [LICENSE](LICENSE).
