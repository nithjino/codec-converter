#!/bin/sh
# Writes .env for this machine: who owns the files, which GPU, where the videos are, and the sign-in.
# Works in a checkout, or in an empty folder, where it downloads the compose files.
set -eu
cd "$(dirname "$0")"
raw=https://raw.githubusercontent.com/nithjino/codec-converter/main

die() { echo "$*" >&2; exit 1; }
ask() { printf '%s' "$1" >&2; read -r answer || die "Stopped: no answer."; }  # the answer is in $answer

[ ! -e .env ] || die ".env already exists. Edit it, or move it away to start over."
command -v docker >/dev/null || die "Install Docker first: https://docs.docker.com/engine/install/"
docker compose version >/dev/null 2>&1 || die "Install the Docker Compose plugin first: https://docs.docker.com/compose/install/"

for f in compose.yaml compose.nvidia.yaml compose.cpu.yaml; do
  [ -e "$f" ] || { curl -fsSL -o "$f.part" "$raw/$f" && mv "$f.part" "$f"; } || die "Couldn't download $f"
done

# GPU: NVIDIA if Docker can use it, else the first AMD or Intel one, else none
gpu= files=compose.yaml device=/dev/dri/renderD128 group=$(id -g)
if nvidia-smi -L >/dev/null 2>&1; then
  if docker info 2>/dev/null | grep -qi nvidia; then
    gpu="NVIDIA (NVENC)" files=$files:compose.nvidia.yaml
  else
    echo "Docker can't use your NVIDIA card yet. To use it, install nvidia-container-toolkit, then run this again:" >&2
    echo "https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/install-guide.html" >&2
  fi
fi
if [ -z "$gpu" ]; then
  for node in /dev/dri/renderD*; do
    case $(cat "/sys/class/drm/${node##*/}/device/vendor" 2>/dev/null) in
      0x1002) gpu="AMD (VAAPI)" ;;
      0x8086) gpu="Intel (VAAPI and Quick Sync)" ;;
      *) continue ;;
    esac
    device=$node group=$(stat -c %g "$node")
    break
  done
fi
[ -n "$gpu" ] || { gpu="none, encodes run on the CPU"; files=$files:compose.cpu.yaml; }
[ ! -e compose.override.yaml ] || files=$files:compose.override.yaml
echo "GPU: $gpu" >&2

while :; do
  ask "Folder that holds your video folders (such as /mnt/media): "
  case $answer in
    *\'*) echo "A path with a ' in it can't be used here." >&2 ;;
    /*) [ -d "$answer" ] && break; echo "There is no folder $answer" >&2 ;;
    *) echo "Give the full path, starting with /" >&2 ;;
  esac
done
media=$answer
[ -w "$media" ] || echo "Note: you can't write to $media itself. Encodes go next to the originals, so its folders must be writable." >&2

ask "User name for the web page [admin], or 'none' for no sign-in: "
user=${answer:-admin} login=on password=
if [ "$user" = none ]; then
  user= login=off
  echo "No sign-in: anyone who can reach the page can queue encodes and delete originals." >&2
else
  case $user in *\'*) die "A user name with a ' in it can't be used here." ;; esac
  password=$(od -An -N9 -tx1 /dev/urandom | tr -d ' \n')
fi

umask 077  # it holds the password
cat > .env <<EOF
# Every setting is explained in $raw/.env.example
COMPOSE_FILE=$files
MOUNTS_DIR='$media'
LIBRARIES=
PUID=$(id -u)
PGID=$(id -g)
RENDER_GID=$group
VAAPI_DEVICE=$device
PORT=8090
TZ=$(readlink /etc/localtime 2>/dev/null | sed -n 's|.*/zoneinfo/||p')
LOGIN=$login
APP_USER='$user'
APP_PASSWORD='$password'
EOF
mkdir -p cache  # else Docker creates it, owned by root

echo
echo "Wrote .env. Start it with:  docker compose up -d"
echo "Then open http://localhost:8090"
[ -z "$password" ] || echo "Sign in as $user with the password $password (APP_PASSWORD in .env)"
