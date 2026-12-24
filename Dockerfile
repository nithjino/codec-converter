# Fedora + RPM Fusion: ffmpeg 8 with libvmaf (Debian doesn't package it) and
# mesa-va-drivers-freeworld (Fedora's own Mesa drops H.264/HEVC encode) for VAAPI on RDNA3.
# intel-media-driver and intel-vpl-gpu-rt do the same for Intel (VAAPI and Quick Sync); they exist for x86 only.
# NVIDIA's libraries come from the host, through its container toolkit (compose.nvidia.yaml).
FROM fedora:44
RUN dnf install -y https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-44.noarch.rpm \
      https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-44.noarch.rpm \
 && dnf install -y --allowerasing --setopt=install_weak_deps=False \
      ffmpeg mesa-va-drivers-freeworld mesa-vulkan-drivers libva-utils python3 \
      $([ "$(uname -m)" = x86_64 ] && echo intel-media-driver intel-vpl-gpu-rt) \
 && dnf clean all
WORKDIR /srv
COPY requirements.txt .
RUN python3 -m venv /venv && /venv/bin/pip install --no-cache-dir -r requirements.txt
COPY app app
# HOME=/tmp gives Mesa a writable shader cache when running as an arbitrary PUID
ENV MEDIA_ROOT=/media CACHE_ROOT=/cache PATH=/venv/bin:$PATH HOME=/tmp
EXPOSE 8080
# nice 10: encodes, VMAF and scans (and every ffmpeg they start) yield the CPU to whatever else the machine is
# doing, and still use all of it when it's idle. A GPU encode whose source is decoded on the CPU uses ~6 cores.
CMD ["nice", "-n", "10", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]
