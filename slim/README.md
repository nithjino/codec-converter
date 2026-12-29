# Slim image

A smaller, more locked-down build of the same app. It keeps the AMD, Intel, NVIDIA and CPU encoders. The main image in `../Dockerfile` doesn't depend on anything here.

Measured on 29 December 2026:

| | Main image | Slim image |
|---|---|---|
| Size on disk | 1.15 GB | 325 MB |
| Download, gzipped | 431 MB | 119 MB |
| Fedora packages | 386 | under 60 |
| Shell, dnf, sudo, setuid programs | yes | none |
| FFmpeg | 8.1.4, from RPM Fusion | 9.1, built here |
| Known vulnerabilities (grype) | 94, none listed for FFmpeg | 33: 29 in FFmpeg, 4 in pip |

The two vulnerability counts don't measure the same thing. In the main image, grype compares the FFmpeg package only with Fedora's advisories, so it lists nothing for it. The same FFmpeg version built from source showed 203. Version 9.1 brought that down to 29.

## Build and run it

It builds on x86 only. The first build takes a few minutes, because it compiles FFmpeg, libvmaf and AMD's Mesa drivers.

1. Set up `.env` as for the main image (see the [main README](../README.md)).
2. Choose the compose files in `.env`:

   | GPU | Line in `.env` |
   |---|---|
   | AMD or Intel | `COMPOSE_FILE=compose.yaml:slim/compose.yaml` |
   | NVIDIA | `COMPOSE_FILE=compose.yaml:compose.nvidia.yaml:slim/compose.yaml` |
   | None | `COMPOSE_FILE=compose.yaml:compose.cpu.yaml:slim/compose.yaml` |

3. Pause the queue and let the current job finish. Replacing the container restarts a running encode from 0%.
4. From the project folder, not from `slim/`, run:

   ```sh
   docker compose up -d --build
   ```

To go back, restore the old `COMPOSE_FILE` line (or remove it if there was none) and run `docker compose up -d`. Settings, the queue and the cache are in `CACHE_DIR`, so both images use the same ones.

To build the image without starting it:

```sh
docker build -f slim/Dockerfile -t codec-slim .
```

To convert a test video with it, without a GPU and away from your files:

```sh
scripts/smoke-test.sh codec-slim
```

## What's in it

- The base is an empty image (`FROM scratch`). `strip.py` copies in only the Fedora packages that the app's programs and drivers link to. It keeps the package database, so scanners can still read it.
- FFmpeg is built with only the outside libraries the app uses. RPM Fusion's build also brings in Samba, GTK and OCR.
- AMD's Mesa drivers are built without LLVM, which saves 147 MB. Intel's drivers are Fedora's and RPM Fusion's own files.
- `libX11` and `libXext` look unused, but NVIDIA's Vulkan driver, which comes from the host, needs them to tonemap HDR.
- pip stays, because the anime detector installs onnxruntime with it when it is turned on.

`slim/compose.yaml` also makes the filesystem read-only, drops every Linux capability and blocks programs from gaining privileges. The app can write to your media folder, `/cache` and `/tmp`.

`/tmp` is a volume on disk, set in the main `compose.yaml` for both images. Don't make it a tmpfs: fitting a whole film to a size can write gigabytes of two-pass data there, which would fill the RAM.

## Why it isn't smaller

- Alpine doesn't work. NVIDIA's driver libraries need glibc, which Alpine doesn't use, and onnxruntime 1.32.0 has no Alpine build.
- Intel's drivers take about 100 MB. An image without them would be about 220 MB, but it would no longer run on all hardware.

## Keeping it up to date

A rebuild doesn't update FFmpeg, Mesa or libvmaf. Their versions are fixed in the `Dockerfile`, so watch for security releases of FFmpeg and Mesa.

- To update FFmpeg or Mesa, change the version and the SHA-256 next to it.
- The FFmpeg 9.1 file was checked against the FFmpeg release signature. Mesa's checksum is only that of the file downloaded on 29 December 2026.
- libvmaf here is 3.2.1, and Fedora's 3.0.0 in the main image. On a test clip both gave the same VMAF v0.6.1 score. Compare them again if you change the version.
- For Fedora's fixes, build with `--pull --no-cache`. Docker otherwise reuses the packages it already downloaded.

CI doesn't build this image. The test step in `.github/workflows/image.yml` runs `sh` inside the image, so it needs changing first.

## What was checked

Checked on an AMD RX 7800 XT and with no GPU, against the main image where it says so:

- The app finds the same encoders and picks the same tonemapper as in the main image.
- VMAF scores of the same encode are identical to the main image's.
- Test encodes with `hevc_vaapi`, `av1_vaapi`, `libx265` and `libsvtav1` are within 8 bytes of the main image's.
- The app starts as a normal user with the limits in `slim/compose.yaml`, and the anime detector installs and loads its model.
- `scripts/smoke-test.sh codec-slim` passes: the app converts a 6-second video to fit a size on the CPU, without the limits in `slim/compose.yaml`.

Not checked: Intel and NVIDIA hardware, ARM, a full conversion through the app on a GPU or with those limits, and the test suite.

To debug a running container, use Python, since there is no shell: `docker compose exec codec python3`.
