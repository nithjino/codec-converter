# The slim image: see slim/README.md. Build it from the project folder: docker build -f slim/Dockerfile -t codec-slim .
# x86 only. Every version and checksum here is bumped by hand.
FROM fedora:44 AS build
RUN --mount=type=cache,target=/var/cache/libdnf5,sharing=locked dnf --setopt=fastestmirror=True --setopt=keepcache=True install -y https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-44.noarch.rpm \
 && dnf --setopt=fastestmirror=True --setopt=keepcache=True install -y --setopt=install_weak_deps=False gcc gcc-c++ git-core meson nasm xxd make diffutils xz bzip2 cpio pkgconf \
      bison flex python3-mako python3-pyyaml python3-packaging glslang libdrm-devel expat-devel zlib-ng-compat-devel libzstd-devel elfutils-libelf-devel \
      libva-devel libvpl-devel libplacebo-devel vulkan-headers vulkan-loader-devel x264-devel x265-devel svt-av1-devel libaom-devel \
      libvpx-devel opus-devel libdav1d-devel zimg-devel bzip2-devel xz-devel spirv-headers-devel spirv-tools nv-codec-headers

# libvmaf 3.2.1: scores the same with VMAF v0.6.1 as Fedora's 3.0.0 in ../Dockerfile
FROM build AS vmaf
WORKDIR /vmaf
RUN git init -q && git remote add origin https://github.com/Netflix/vmaf && git sparse-checkout set libvmaf model \
 && git fetch -q --depth 1 --filter=blob:none origin f85a853692a8c730d0270cd733c8bb30b5b93b7c && git checkout -q FETCH_HEAD \
 && meson setup build libvmaf --buildtype release --strip --prefix /opt/av --libdir lib --default-library shared \
      -Denable_tests=false -Denable_docs=false -Denable_tools=false && meson install -C build

# Only the outside libraries the app uses; FFmpeg's own decoders and formats are all in
FROM vmaf AS ffmpeg
WORKDIR /ff
RUN curl -fsSL --retry 3 -o /src.tar.xz https://ffmpeg.org/releases/ffmpeg-9.1.tar.xz \
 && echo "1a4d394ae63d190a526cd052eb4415c156b5c5e2df37efab41a7de0b8fde2433  /src.tar.xz" | sha256sum -c \
 && tar xJf /src.tar.xz --strip-components=1 \
 && { PKG_CONFIG_PATH=/opt/av/lib/pkgconfig ./configure --prefix=/opt/av --libdir=/opt/av/lib --enable-shared --disable-static \
      --disable-doc --disable-ffplay --disable-debug --disable-network --disable-autodetect --enable-gpl --enable-version3 \
      --extra-cflags='-fstack-protector-strong -D_FORTIFY_SOURCE=3 -fstack-clash-protection -fcf-protection' --extra-ldflags='-Wl,-z,relro,-z,now' \
      --enable-zlib --enable-bzlib --enable-lzma --enable-libdrm --enable-vaapi --enable-vulkan --enable-libplacebo --enable-libvpl \
      --enable-ffnvcodec --enable-nvenc --enable-nvdec --enable-cuvid --enable-libx264 --enable-libx265 --enable-libsvtav1 --enable-libaom \
      --enable-libvpx --enable-libdav1d --enable-libopus --enable-libzimg --enable-libvmaf || { tail -30 ffbuild/config.log; exit 1; }; } \
 && make -j12 && make install && rm -rf /opt/av/include /opt/av/share /opt/av/lib/pkgconfig

# AMD's drivers without LLVM, which takes 147 MB and which only Fedora's build of them needs
FROM build AS mesa
WORKDIR /mesa
RUN curl -fsSL --retry 3 -o /src.tar.xz https://archive.mesa3d.org/mesa-26.3.2.tar.xz \
 && echo "a517285df253e605b5f5cb3ed600c2b2d44540e32ce46aa118d244bec89b103d  /src.tar.xz" | sha256sum -c \
 && tar xJf /src.tar.xz --strip-components=1 \
 && meson setup build --buildtype release --strip --prefix /usr --libdir lib64 -Dllvm=disabled -Dplatforms= -Dglx=disabled -Degl=disabled \
      -Dgbm=disabled -Dopengl=false -Dgles1=disabled -Dgles2=disabled -Dgallium-drivers=radeonsi,r600 -Dvulkan-drivers=amd \
      -Dgallium-va=enabled -Dvideo-codecs=all \
 && ninja -C build -j12 && DESTDIR=/out meson install -C build
# Intel's Vulkan drivers don't use LLVM: Fedora's own files
RUN --mount=type=cache,target=/var/cache/libdnf5,sharing=locked dnf download --destdir /rpm --arch x86_64 mesa-vulkan-drivers && cd /out && rpm2cpio /rpm/*.rpm | cpio -idm './usr/lib64/libvulkan_intel*' './usr/share/vulkan/icd.d/intel*'

FROM build AS venv
COPY requirements.txt /
RUN python3 -m venv /venv && /venv/bin/pip install --no-cache-dir --no-compile -r /requirements.txt

FROM fedora:44 AS root
RUN --mount=type=cache,target=/var/cache/libdnf5,sharing=locked dnf --setopt=fastestmirror=True --setopt=keepcache=True install -y https://mirrors.rpmfusion.org/free/fedora/rpmfusion-free-release-44.noarch.rpm https://mirrors.rpmfusion.org/nonfree/fedora/rpmfusion-nonfree-release-44.noarch.rpm \
 && dnf --setopt=fastestmirror=True --setopt=keepcache=True install -y --installroot /r --use-host-config --setopt=install_weak_deps=False --setopt=tsflags=nodocs \
      glibc-minimal-langpack python3 libstdc++ ca-certificates tzdata \
      libva libdrm libvpl libplacebo vulkan-loader x264-libs x265-libs svt-av1-libs libaom libvpx opus libdav1d zimg bzip2-libs xz-libs \
      expat zlib-ng-compat libzstd elfutils-libelf libX11 libXext libX11-xcb libxcb libxshmfence libwayland-client libdisplay-info intel-media-driver intel-vpl-gpu-rt
# Mesa's own build, below, replaces these
RUN rpm --root /r -e --nodeps --noscripts --notriggers mesa-dri-drivers mesa-libGL mesa-libgbm libglvnd libglvnd-glx llvm-libs llvm-filesystem \
 && rm -f /r/usr/lib64/libva-glx.so* /r/usr/lib64/libva-x11.so* /r/usr/lib64/libva-wayland.so*
COPY --from=ffmpeg /opt/av /r/opt/av
COPY --from=mesa /out/usr /r/usr
COPY --from=venv /venv /r/venv
RUN echo /opt/av/lib > /r/etc/ld.so.conf.d/00-av.conf && ldconfig -r /r

FROM build AS strip
COPY --from=root /r /r
COPY slim/strip.py /
RUN python3 /strip.py

FROM scratch
COPY --from=strip /r /
COPY app /srv/app
WORKDIR /srv
ENV MEDIA_ROOT=/media CACHE_ROOT=/cache PATH=/venv/bin:/opt/av/bin:/usr/bin HOME=/tmp
USER 1000:1000
EXPOSE 8080
# nice 10, as in ../Dockerfile; this image has no nice command
CMD ["python3", "-c", "import os; os.nice(10); os.execvp('uvicorn', ['uvicorn', 'app.main:app', '--host', '0.0.0.0', '--port', '8080'])"]
