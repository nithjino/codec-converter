#!/bin/sh
# Starts an image without a GPU and sends one video through Quick convert: scripts/smoke-test.sh IMAGE
set -eu
image=$1
name=codec-smoke-$$
trap 'docker rm -f "$name" >/dev/null' EXIT
docker run -d --name "$name" --user 1000:1000 --tmpfs /cache:mode=1777 --tmpfs /media:mode=1777 -e LOGIN=off "$image" >/dev/null
docker exec -i "$name" python3 - <<'PY' || { docker logs "$name"; exit 1; }
import json, subprocess, time, urllib.request

def call(path, method="GET", data=None, kind="application/json"):
    req = urllib.request.Request("http://localhost:8080" + path, data, {"Content-Type": kind}, method=method)
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read()

for _ in range(60):  # it tests every encoder before it answers
    try:
        caps = json.loads(call("/api/capabilities"))
        break
    except OSError:
        time.sleep(1)
print("encoders:", [e["name"] for e in caps["encoders"]])
assert {"libx264", "libx265", "libsvtav1"} <= {e["name"] for e in caps["encoders"]}
subprocess.run(["ffmpeg", "-v", "error", "-f", "lavfi", "-i", "testsrc2=size=640x360:d=6", "-f", "lavfi", "-i", "sine=d=6",
                "-c:v", "libx264", "/tmp/in.mkv"], check=True)
path = json.loads(call("/api/quick?name=in.mkv", "PUT", open("/tmp/in.mkv", "rb").read(), "application/octet-stream"))["path"]
job = json.loads(call("/api/quick/convert", "POST", json.dumps({"path": path, "goal": "size", "size_mb": 0.5}).encode()))["job"]
for _ in range(120):
    j = json.loads(call(f"/api/jobs/{job}"))
    if j["state"] not in ("queued", "running"):
        break
    time.sleep(0.5)
size = len(call(f"/api/jobs/{job}/download")) if j["state"] == "done" else 0
print("quick convert:", j["state"], j["error"], size)
assert 0 < size <= 500_000
PY
