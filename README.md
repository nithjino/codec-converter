# Codec Converter

A web page for shrinking movies and shows with ffmpeg. Pick a video, see what the encode will look like and how big it will be, then queue that file or a whole folder. You can also drop a single video on the page to convert it.

![The page with a film open: 2.10 GB estimated at 646 MB with HEVC on the GPU, VMAF 95.3, and the original and the encode under a slider](screenshots/compare.webp)

- [Install](#install)
- [Use the page](#use-the-page): [quick convert](#quick-convert), [presets](#presets), [preview](#preview), [quality](#quality), [encoding options](#encoding-options), [HDR](#hdr)
- [What happens to your files](#what-happens-to-your-files): [checks](#checks-on-every-encode), [deleting originals](#deleting-originals)
- [Queue](#queue), [finding savings and damage](#finding-savings-and-damage), [watched folders](#watched-folders)
- [Sonarr, Radarr, Jellyfin and Plex](#sonarr-radarr-jellyfin-and-plex), [scripts and phone shortcuts](#scripts-and-phone-shortcuts)
- [Login, settings and storage](#login-settings-and-storage)
- [Work on the code](#work-on-the-code)

## Install

You need Linux with Docker. Make a folder for the app and run the setup script in it:

```bash
mkdir codec-converter && cd codec-converter
curl -fsSLO https://raw.githubusercontent.com/nithjino/codec-converter/main/setup.sh
sh setup.sh
docker compose up -d
```

The script asks where your videos are and which user name and password to use. It finds the GPU and the user and group IDs itself, and writes `.env`. Each folder inside the one you name becomes a library.

Then open `http://<host-ip>:8090` from any machine on your network. To update, run `docker compose pull && docker compose up -d`.

| GPU | What it needs |
|---|---|
| AMD, Intel | Nothing more. The drivers are in the image. |
| NVIDIA | The driver and [nvidia-container-toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html) on the host. The script then adds `compose.nvidia.yaml`. |
| None | Nothing more. The script adds `compose.cpu.yaml`, and encodes run on the CPU. |

Only AMD has been tested on real hardware so far. To check that the container sees an AMD or Intel GPU, run `docker compose exec codec vainfo`.

At startup the app test-encodes with every encoder it knows and offers only the ones that work. On an RX 7800 XT those are `hevc_vaapi`, `av1_vaapi` and `h264_vaapi` on the GPU, and `libx265`, `libsvtav1` and `libx264` on the CPU. It uses NVENC, Quick Sync and VideoToolbox on machines that have them.

## Use the page

1. Pick a library and a video on the left.
2. Pick a preset or change the settings under **Encoding** on the right.
3. Look at the middle. It shows the estimated size, the savings and the quality score, above the original and the encode.
4. Click **Add to queue**. To queue a file or folder without opening it, click the **+** beside it. Both ask you to confirm first.

**File details** lists the tracks and how much of the file is video and audio. On a phone, the tabs at the bottom switch between Library, Preview and Encoding.

### Quick convert

Click **Quick convert** in the header, or drop a video anywhere on the page. Choose what it's for, then download the result.

<img src="screenshots/quick.webp" width="500" alt="Quick convert with a 40-second clip: four goals to choose from, and boxes to trim it">

- **Plays anywhere** makes an MP4 with H.264 and AAC, up to 1080p. HDR becomes SDR. If the picture already qualifies, it is copied instead of encoded.
- **Smaller, looks the same** makes an HEVC MP4 at the smallest size that reaches the target quality.
- **Fit a size limit** makes an MP4 under the MB you choose, such as 10 or 25 for a chat. It uses H.264 on the CPU in two passes, and lowers the resolution when the limit is tight.
- **Change to MP4 only** copies the picture bit for bit, so it takes seconds. You can't trim with this one.

**Compare first** opens the video in the preview.

The video goes to your own server and nowhere else. The upload and its results are deleted after 24 hours without use, and the result has no GPS location in it. An upload needs free disk space of twice its size plus 2 GB.

A quick convert goes ahead of everything in the queue. If every encode slot is busy, it takes the next free one. It also runs while the queue is paused or outside the encode hours, and **Hold all**, **Retry failed** and **Clear** leave it alone.

### Presets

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

### Preview

The preview shows the original and the encode under a slider you drag, or one above the other. A video of up to 10 minutes has a frame for every minute, and at least 3. A 20-minute one has 12, a 30-minute one 15, and one of an hour 30. Longer videos have 10 per 30 minutes, and at least 30. Scroll to zoom, drag to pan, or double-click for 100%. Both sides move together.

Once the quality is measured, the frame marked **Lowest VMAF** comes from the clip that scored lowest, so you can judge the encode at its weakest. In a video of up to an hour it's an extra frame at the front; in a longer one it's in time order. Select **Lowest clip** under the score to go to it. It can move to another clip when you change the settings.

**Play** plays 4 seconds from the chosen frame on both sides, in step. Browsers can't play every codec, so both clips are converted to H.264 at a quality high enough to show the encode's own flaws.

The size estimate encodes 4 seconds at each frame and scales up to the full length. Copied audio counts at the source's bitrate, and re-encoded audio at the bitrate you chose. **Likely** is the range the real size should fall in. It held for 81% of 4,603 finished encodes.

### Quality

VMAF scores how close an encode looks to the original, from 0 to 100. Netflix counts about 6 points as one step a viewer notices.

| VMAF | What you see |
|---|---|
| 95 | Most viewers can't tell the two apart. This is the default target. |
| 93 | The difference shows only on close inspection. |
| 90 and below | The picture looks softer on a big screen. |

Scores are for a full screen: a video smaller than 1080p is scaled up to 1080p before scoring, as a player does, and one above 1440p is scored with Netflix's 4K model. Wrong colours that the encode adds cost points. Banding (visible steps in smooth gradients) doesn't: counting it made Auto pick files bigger than the source for grainy films.

Change the target with **Target VMAF** under Encoding, or its starting value with `VMAF_TARGET` in `.env`.

For each video, the app encodes clips of 4 seconds, scores them, and searches for the smallest file that reaches the target. It uses 5 clips for up to 13 minutes, 7 for a 22-minute episode, 15 for a 95-minute film and 16 at most, because a longer video varies more. This takes a few minutes for a 1080p film, and the results are kept for next time. VMAF was trained on SDR, so HDR videos are tonemapped on both sides before scoring.

**Auto**, next to Quality, does this for each queued file. It skips a file if the encode would save less than 10%, or if no quality reaches the target. When a file is too close to the 10% line to call, it measures up to 12 more places first.

The **Recommendation** has two goals:

- **For speed**, the default, uses the GPU. It picks AV1, or HEVC where the RX 7000's AV1 encoder would pad the picture, as it does at 1080p.
- **For quality** uses SVT-AV1 or x265 on the CPU. Its files are about 30% smaller at the same score, but a film can take hours.

**VMAF pass rule** in Settings, Video, decides what has to reach the target:

- *Average, and the lowest clips within 2 of it* is the default. The lowest fifth of the clips, one of 5 or three of 16, may average no more than 2 points below the target.
- *Average, with a clip allowance you choose* lets that lowest fifth fall 0 to 20 points below, or any amount. Files get smaller, but a dark or grainy stretch can look worse, because easy scenes lift the average.
- *Every clip* judges by the worst clip. Files get bigger, and more of them are skipped.

A new rule applies at once to the open video. Jobs already in the queue and watched folders keep the rule they were queued with.

<img src="screenshots/settings-video.webp" width="600" alt="Settings, Video tab: VMAF pass rule, HDR videos, Crop black bars and Deinterlace interlaced videos">

### Encoding options

Under **Encoding**:

- **Format** is MKV or MP4. MP4 plays on phones, in browsers and in video editors, but it can't hold picture subtitles, subtitle styling, attached fonts or cover art. Audio it can't hold becomes AAC. The page says what the open video would lose, and a video that would lose something always keeps its original.
- **Keep the video as it is**, under Encoder, copies the picture without encoding. Use it to change MKV to MP4, or to change only the audio.
- **Resolution** scales down to 2160p, 1440p, 1080p, 720p or 480p, and never up. The preview scales a smaller encode back to the source size, the way a player does.
- **Content** is Auto, Animation or Live Action. See [animation](#animation).
- **Film grain** appears with SVT-AV1. See [film grain](#film-grain).
- **Audio** is copied by default, or re-encoded to Opus or AAC. Blu-ray PCM becomes lossless FLAC when copied, since MKV can't hold it. Opus has no 2.1, so 2.1 sound becomes 5.1 with the extra speakers silent, which keeps the bass channel. The recommendation turns FLAC, PCM and ALAC into Opus, because those tracks carry no Atmos or DTS:X. It still copies TrueHD and DTS-HD MA.

In **Settings**:

- **Keep languages** (Output) drops audio and subtitle tracks in other languages. It starts as `eng, jpn, kor`. Use the codes in the file, usually three letters; the different codes of one language, such as `ger`, `deu` and `de`, count as the same. Untagged tracks, forced subtitles and a file's only subtitle track are always kept. If no audio track matches, all audio is kept, so an encode is never silent. Teletext and EIA-608 captions are always dropped, since MKV can't hold them; the original is then never deleted.
- **Add a stereo track to surround videos** (Output) keeps the surround track as the default and adds a stereo one with louder dialogue and evened-out volume, in AAC at 192 kbps. It is made from the first surround track that is kept. A video that already has stereo in that language doesn't get one.
- **Crop black bars** (Video) cuts letterbox bars before encoding. The app checks 40 points through the film and keeps every area that had picture at any of them. It could still cut a short full-frame scene between those points, such as an IMAX shot, so it is off by default. Before deleting an original, the app looks for such scenes at every keyframe, and keeps it if it finds one. VMAF compares the encode with the same area of the original.

#### Animation

Animation is encoded in 10-bit, even from an 8-bit source, because flat colour shows bands in 8-bit. H.264 is the exception, since few players play it in 10-bit. libx265 also gets the settings from [kokomins' anime guide](https://kokomins.wordpress.com/2019/10/10/anime-encoding-guide-for-x265-and-why-to-never-use-flac/).

Auto decides from the path, such as a folder named "anime" or a fansub name like `[Group] Title - 01.mkv`. **Detect animation with a local AI model** in Settings, Video, also checks the picture with OpenAI's CLIP model. It downloads about 240 MB once and runs on your CPU. Nothing is uploaded.

#### Film grain

Grain takes a lot of space to keep. *Recreate* takes it out, compresses the clean picture, and has the player draw similar grain. Use it only on grainy films, at the level that matches the grain. On a clean picture it softens fine detail.

Drawn grain never matches the original pixel by pixel, and VMAF would mark it down for that. So these encodes are scored without grain, against a near-lossless copy that lost the same grain. The score says how well the rest is compressed, but not whether detail went with the grain. Compare both sides to see that. Measuring takes longer.

#### Interlaced and rotated videos

Interlaced videos, such as many TV recordings and DVDs, are refused, because an encode would show comb lines on movement. The app looks for those lines in the picture itself, so it still encodes clean video that is only flagged as interlaced.

**Deinterlace interlaced videos** in Settings, Video, encodes them with the comb lines removed. It is off by default because it can leave jagged edges, flicker or softer detail, and you can't undo that later. The VMAF score doesn't show it, since the source is deinterlaced the same way before comparing.

Try it on a few files first. Turn off **Delete original**, add them to the queue again, and watch the results. Don't use **Retry** for this, because a retried job still deletes the original if it was queued that way.

ffmpeg's `fieldmatch` puts film frames back together where it can, and `bwdif` rebuilds only the frames that still show comb lines. The frame rate stays the same.

Videos with a rotation tag, such as upright phone clips, are turned while encoding, so they play upright everywhere. They are decoded on the CPU.

### HDR

With HEVC and AV1, HDR10 and HLG videos stay HDR. libx265 and libsvtav1 also keep most Dolby Vision. The page says what the encode will have before you queue it.

If an encode would lose Dolby Vision, HDR10+ or HDR Vivid, the queue skips the video instead of turning it into plain HDR. Quick converts go ahead anyway. To convert such a video with its HDR as it is, copy it with **Keep the video as it is**. That works for everything except Dolby Vision stored in a second video track, as on some Blu-rays.

You can also tonemap a video, which makes an SDR version for TVs and players that show HDR too dark or washed out. It can't be turned back into HDR, and it does replace the original with **Delete original** on. Choose this for all videos with **HDR videos** in Settings, Video, or for the open video with **HDR** under Encoding.

[HDR and Dolby Vision](docs/hdr.md) has the full table of formats, how tonemapping works, and what the preview shows.

## What happens to your files

### File types

The app reads MKV, MP4, MOV, AVI, WMV, FLV, MPEG, VOB, TS, 3GP, OGV, OGM, RealMedia, MXF, DV and WTV files. It leaves out the numbered parts of a DVD folder, such as `VTS_01_1.VOB`, because the DVD's menus need every part. It also leaves out disc images, and `.m2v` files, which are often parts of games.

### Where encodes go

The encode goes next to the original, so `Movie.mkv` becomes `Movie-encoded.mkv`, or `.mp4` with that format. With an **Output folder** in Settings, Output, encodes go under that folder instead, at the same path as the source. If that folder is gone when a job starts, because its drive isn't mounted, the job fails.

The app never overwrites an existing encode. If a file with the encode's name appears while it's being made, the job fails and that file stays. It tags every encode with `CODEC_CONVERTER`, and never encodes a tagged file again. A file being encoded is a hidden `.partial` file, so media servers don't pick it up half-written.

### Checks on every encode

After each encode, the app checks that:

- it has one video stream, every attachment, the audio and subtitles that Keep languages kept, and the added stereo track
- its chapters start where the source's do
- its bit depth, colour tags and HDR metadata match the plan, or it is SDR when tonemapped
- it has the same frames as the source, each at the same time. This catches dropped or repeated frames, which still play
- in 20 stretches of 24 frames spread through the file, the picture matches the source's. This catches green, black or smeared frames, which still play
- audio that was converted has sound wherever the source does. Over a second missing, usually because the source's audio is damaged, fails the check. In VOB and MPG files some of this damage can't be seen
- every packet reads, and 20 stretches spread through the file decode cleanly
- 16 keyframes spread through it each decode from scratch, the way a player starts after you skip ahead.

If the encode or a check fails and the source was decoded on the GPU, the app encodes the file once more with CPU decoding before it fails the job.

These settings change what happens next:

- **Thorough integrity check** (Verification) also decodes every frame and all the audio. It plays each 6-second piece from its own start, the way Jellyfin and Plex stream. Settings and the queue confirmation say how long it adds, based on the last thorough check on this machine.
- **Delete encoded file if verification fails** (Verification) removes an encode that fails a check.
- **Damaged audio** (Verification) re-encodes a file with Opus or AAC audio when the only fault is broken audio copied from the source.
- **Delete encodes that come out bigger than the original** (Output), on by default, deletes them and marks the job skipped. An encode that comes out bigger never replaces the original, even with this off. From halfway through, the app stops an encode as soon as it is clearly going to be bigger.

### Deleting originals

**Delete original after a successful encode**, in Settings, Output, deletes the source only when all of these are true:

- the encode passed its checks
- it runs as long as the source, within 1% or 2 seconds
- the drive can read all of the source, the source isn't cut off, and the encode has no second in which both picture and sound are missing, as after a stalled download. Reading it all takes as long as copying the file. A silent video whose picture stands still for over a second is kept too, since that looks the same
- it is smaller than the source
- the source has no tracks that encodes leave out: a second video track, teletext or EIA-608 subtitles, or data such as a GoPro's GPS. Timecodes and chapters are kept. TV guide data, ad markers and stream tags don't count
- a TS, MPG, VOB or FLV has no track that only begins partway through, which ffmpeg doesn't see in time to keep
- the encode still has the video's closed captions, 3D second eye and transparency, if it had any. Most AV1 encoders drop captions, and only an unchanged copy keeps the other two
- with **Crop black bars** on, no keyframe shows picture outside the crop. Looking can take a few minutes
- the source hasn't changed since its encode started.

Otherwise the original stays, and the job says why. The encode is saved to disk before the original is touched.

**Keep deleted originals in a trash folder**, on by default, moves the original to a hidden `.codec-converter-trash` folder on the same drive. **Restore** on the job puts it back, with its hardlinks, so clearing the queue keeps that job. It is deleted for good after 7 days, or the number you set, and its space is only freed then.

#### Hardlinks, symlinks and torrents

When an original is replaced, its other hardlinks, and symlinks to it anywhere under `MOUNTS_DIR`, are pointed at the encode. When the name or its extension changes, as from `.mp4` to `.mkv`, the app first searches every drive for symlinks, except in hidden folders. That can take a few minutes if the drives were asleep.

A torrent that is still seeding often shares its file with the library through a hardlink, and pointing that at the encode breaks the seeding. **If the original has other hardlinks** offers two other choices:

- *Skip the file* leaves such files alone.
- *Wait until they are gone* holds the job, checks every hour, and encodes the file once the original has no other hardlinks.

A torrent that seeds straight from the library has no hardlink, so the app can't notice it. Don't queue those until they are done.

### Keeping the original's name

**Give the encode the original's name**, in Settings, Output, off by default, renames `Movie-encoded.mkv` to `Movie.mkv` or `Movie.mp4`, so Jellyfin and Plex keep the watch history. It doesn't work with an output folder.

With **Delete original** off, the original is kept as `Movie-original.mkv`, with its own extension. Symlinks to it lead to the encode from then on. If either name is already taken, both files keep the names they had. The app never encodes a file whose name ends in `-original`. Renaming a file that a torrent is seeding straight from the library breaks the seeding.

With **Delete original** on, an original that has to be kept, for one of the reasons above, keeps its name, and so does its encode.

## Queue

<p>
  <img src="screenshots/confirm.webp" width="49%" alt="The queue confirmation, listing the encoder, quality, format, resolution, tracks and where the encode is saved">
  <img src="screenshots/queue.webp" width="49%" alt="The queue after one encode: 2.10 GB became 479 MB, 78% saved">
</p>

- **Pause all** stops new jobs from starting, except quick converts.
- **Pause** on a running job freezes it, and **Resume** carries on from the same frame.
- **Top** moves a job to the front. **Hold** skips it until you **Release** it.
- **History**, under the totals, shows how much space encodes saved over time and in each library. It counts every finished encode, even if its original was kept, and stays when you clear the queue or reset the totals. Savings from before History existed are in the table but not the chart, since their dates weren't kept.

The queue survives restarts, but an encode cut off by a restart starts over. If a crash or power cut interrupts the moment an original is replaced, the app finishes the job when it starts again: the encode gets its name, and hardlinks and symlinks are updated. If the drive isn't mounted yet, it tries again every hour.

Jobs wait while a drive they need isn't mounted, for the source or the output folder, and jobs on other drives go first. The app looks again every minute. It knows a drive by the folder it was mounted on, once it has seen it there. A job fails before it starts encoding if its drive has less free space than the encode should need.

In Settings:

- **Only start encodes at certain hours** (Schedule) keeps the queue to those hours, such as 22:00 to 06:00. Pick your time zone there too. The container's clock is UTC unless `TZ` is set.
- **Encodes at once** (Performance) runs 1 to 4 jobs together. It starts from `PARALLEL_JOBS` in `.env`. RX 7000 cards have two encoders, so 2 finishes about 1.8 times sooner there. More than that gains nothing.
- **Decode on the GPU** (Performance), on by default, leaves the CPU almost free. Sources the GPU can't read are read on the CPU.

## Finding savings and damage

**Find savings**, above the file list, ranks the videos in a folder by how much an encode would likely save. It reads each file's details without encoding, so it is a rough guide. Queue with Auto to measure each file.

**The pulse button** next to it checks the videos in a folder for damage, without changing anything. *Quick check* reads each file through and decodes 20 short parts. *Every frame* decodes all of it, which misses nothing but takes minutes per film. The result lists each damaged file with the error ffmpeg gave. The check runs at the lowest CPU priority, so encodes come first, and it carries on after a restart.

Both run in the background and are listed under **Scans**.

## Watched folders

When you queue a folder, the confirmation offers **Queue + watch** and **Watch only**. The app checks a watched folder every 30 minutes, or as often as Settings, Schedule says, and queues new videos with the same settings. A video must stay unchanged for 10 minutes first, so downloads can finish. That includes the videos already in the folder.

**Watched** in the header lists the folders. You can stop, start or remove each one there.

A watch can have rules, so that it queues only some videos:

- only H.264, or only codecs older than HEVC, VP9 and AV1
- only files of at least so many GB
- only files that haven't changed for so many days.

Set them in the same confirmation, or later with **Rules** under **Watched**. The app looks again at every check, so it queues a file once it's old enough. The rules don't apply to the plain **Queue** button.

## Sonarr, Radarr, Jellyfin and Plex

**New files from Sonarr and Radarr** can be queued as soon as they are imported, without the wait for the next check:

1. Set an [API token](#scripts-and-phone-shortcuts).
2. Watch the folder in this app.
3. In Sonarr or Radarr, add a **Webhook** connection for *On File Import* and *On File Upgrade*. The URL is `http://<host-ip>:8090/api/hooks/new-files` and the method is POST. Use any user name, and the token as the password.

**Replaced files** show up at once in Sonarr, Radarr, Jellyfin and Plex if you connect them in Settings, Servers. Each needs its address, such as `http://192.168.1.5:8096`, and an API key. Plex's key is its [X-Plex-Token](https://support.plex.tv/articles/204059436-finding-an-authentication-token-x-plex-token/). The page shows whether each one answers and matches.

They may mount your videos under another path, so the app matches folders by name. A library folder in Jellyfin or Plex needs the same last name as a folder here, such as `/data/Movies` for `Movies`.

**Pause while someone is watching**, on the same page, freezes the running encodes while something plays on Jellyfin or Plex. They carry on from the same frame when it stops or is paused.

## Scripts and phone shortcuts

Set `API_TOKEN` in `.env` to at least 16 characters. `openssl rand -hex 24` makes a good one. Send it as `Authorization: Bearer <token>`, as `X-Api-Key`, or as the password of basic authentication. It works for `/api/` only.

A script converts a video in four requests:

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
| `vmaf_rule`, `vmaf_gap` | `both`, `average` or `worst`, and how far under the target the lowest fifth of the clips may average with `average` |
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

## Login, settings and storage

- **Login.** The sign-in page checks `APP_USER` and `APP_PASSWORD`, and the app won't start without them unless `LOGIN=off`. A session lasts 30 days, but a restart signs you out. After 10 wrong passwords in a minute, sign-in pauses for a minute. The app uses plain HTTP, so keep it on your own network.
- **No login.** `LOGIN=off` in `.env` removes the sign-in page. Anyone who can reach the port can then queue encodes and delete originals, so use it only on a network you trust, or behind a proxy that signs people in. The app still refuses changes sent by other websites you have open.
- **Libraries.** Each library is a folder under `MOUNTS_DIR`. Add or remove one with the plus next to the Library list, or in Settings, Libraries. It works right away and stays after restarts and updates. A folder can be inside another, such as `Movies/Disney`. Removing one deletes no files. `LIBRARIES` in `.env` has the starting list, and what you change on the page wins.
- **What the app can reach.** It only opens, encodes and deletes videos inside the libraries, but anyone who can use the page, or has the API token, can add any folder under `MOUNTS_DIR`. Nothing outside that folder can be reached: to use a drive that's mounted elsewhere, mount it there too, or change `MOUNTS_DIR` and run `docker compose up -d`. Drives mounted there while the app runs appear by themselves.
- **Settings.** The server keeps them, so they are the same on every device and survive updates. Some start from `.env`, and what you change on the page wins. [.env.example](.env.example) explains every line of `.env`.
- **Where settings are saved.** Most are in `prefs.json` in `CACHE_DIR`. Libraries, encode hours, trash days, the watch interval, notifications and media servers are in `settings.json` there. That file holds the servers' API keys, so only the app's user can read it.
- **Notifications.** Enter an ntfy topic, a Discord webhook or a Gotify URL in Settings, Servers. You get a message when an encode fails, when an original is kept because a check failed, and when the queue empties.
- **Cache.** Preview clips are deleted once measured. Folders unused for 7 days are deleted, then the oldest ones until the cache is under `CACHE_MAX_GB`, 5 by default.

## Work on the code

[Work on the code](docs/code.md) explains how to build the image from source, run the app without Docker, run the tests, and find the file behind each feature.

## Credits

The screenshots show [Big Buck Bunny](https://peach.blender.org/), © 2008 Blender Foundation, www.bigbuckbunny.org, under the [Creative Commons Attribution 3.0](https://creativecommons.org/licenses/by/3.0/) license. For the screenshots, the 4K version was scaled to 1080p and re-encoded at 30 Mbps, to stand in for a Blu-ray rip.

## License

MIT. See [LICENSE](LICENSE).
