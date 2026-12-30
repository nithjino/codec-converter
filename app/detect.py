"""Opt-in local animation detector: OpenAI's CLIP ViT-B/32 (MIT licence) run on the CPU with onnxruntime.

Off by default. Turning it on downloads onnxruntime, numpy and the model into one folder under the cache;
turning it off deletes that folder. Frames are read and scored on this machine and never sent anywhere.
anime_labels.json holds the model's text side, computed once from the prompts it lists, so only the
image side is downloaded."""
import hashlib
import json
import shutil
import subprocess
import sys
import threading
import urllib.request
from pathlib import Path

from . import ffmpeg as ff

REVISION = "6b7c523703ae26e39be4b03774966f8571c7f523"  # pinned: anime_labels.json was computed with this revision
MODEL_URL = f"https://huggingface.co/Xenova/clip-vit-base-patch32/resolve/{REVISION}/onnx/vision_model_quantized.onnx"
MODEL_SHA256 = "583fd1110a514667812fee7d684952aaf82a99b959760c8d7dca7e0ab9839299"
PACKAGES = ["onnxruntime==1.32.0"]  # numpy comes with it
LABELS = json.loads(Path(__file__).with_name("anime_labels.json").read_text())
SIZE = 224
MEAN, STD = (0.48145466, 0.4578275, 0.40821073), (0.26862954, 0.26130258, 0.27577711)  # CLIP's own
FRAMES = 8
MIN_STD = 12  # pixel spread (0-255) under which a frame is black, a fade or a title card: left out


class Detector:
    def __init__(self, root: Path):
        self.root = root
        # the packages are built for one Python version: a rebuilt image on a newer one installs them again
        self.lib = root / f"py{sys.version_info.major}{sys.version_info.minor}"
        self.model = root / "vision_model.onnx"
        self.status = {"state": "on" if self.ready() else "off", "step": None, "progress": None, "error": None}
        self._lock = threading.Lock()
        self._session = None

    def ready(self) -> bool:
        return self.lib.is_dir() and self.model.is_file()

    def turn_on(self):
        """Download and set up in the background; status says how far it got."""
        with self._lock:
            if self.status["state"] == "installing":
                return
            self.status.update(state="installing", step="Installing onnxruntime", progress=None, error=None)
        threading.Thread(target=self._install, daemon=True).start()

    def turn_off(self):
        with self._lock:
            if self.status["state"] == "installing":
                raise RuntimeError("still setting up; turn it off when that's done")
            self._session = None
            shutil.rmtree(self.root, ignore_errors=True)
            self.status.update(state="off", step=None, progress=None, error=None)

    def _install(self):
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            if not self.lib.is_dir():
                tmp = self.lib.with_name(self.lib.name + ".tmp")
                shutil.rmtree(tmp, ignore_errors=True)
                r = subprocess.run([sys.executable, "-m", "pip", "install", "--no-cache-dir", "--disable-pip-version-check",
                                    "--only-binary=:all:", "--target", str(tmp), *PACKAGES],
                                   check=False, capture_output=True, text=True, timeout=1800)
                if r.returncode != 0:
                    raise RuntimeError(f"installing onnxruntime failed: {r.stderr.strip()[-300:]}")
                tmp.replace(self.lib)  # renamed only when complete, so a half install never counts as ready
            if not self.model.is_file():
                self.status.update(step="Downloading the model", progress=0.0)
                self._download()
            self.status.update(state="on", step=None, progress=None)
        except Exception as e:  # noqa: BLE001 - shown in Settings; turning it on again retries
            self.status.update(state="failed", step=None, progress=None, error=str(e))

    def _download(self):
        tmp = self.model.with_suffix(".tmp")
        digest = hashlib.sha256()
        with urllib.request.urlopen(MODEL_URL, timeout=60) as r, open(tmp, "wb") as f:
            total = int(r.headers.get("Content-Length") or 0)
            done = 0
            while chunk := r.read(1 << 20):
                f.write(chunk)
                digest.update(chunk)
                done += len(chunk)
                if total:
                    self.status["progress"] = done / total
        if digest.hexdigest() != MODEL_SHA256:  # the file is run as a model: only the exact one we tested
            tmp.unlink(missing_ok=True)
            raise RuntimeError("the downloaded model doesn't match the expected file")
        tmp.replace(self.model)

    def _load(self):
        with self._lock:
            if self._session is None:
                if str(self.lib) not in sys.path:
                    sys.path.insert(0, str(self.lib))
                import onnxruntime as ort  # pyright: ignore[reportMissingImports] - only there once turned on
                opts = ort.SessionOptions()
                opts.intra_op_num_threads = 2  # a few seconds per file; leave the CPU to the encodes
                self._session = ort.InferenceSession(str(self.model), opts, providers=["CPUExecutionProvider"])
            return self._session

    def score(self, src, info, cache: Path) -> float | None:
        """0-1, how animated src looks (above 0.5 is animation), or None when no frame had enough in it.
        Cached per file with the file's other previews."""
        out = cache / "anime.json"
        try:
            saved = json.loads(out.read_text())
            if saved.get("revision") == REVISION:
                return saved["score"]
        except (FileNotFoundError, ValueError):
            pass
        session = self._load()  # first: it puts the downloaded packages, numpy included, on the import path
        import numpy as np  # pyright: ignore[reportMissingImports] - installed with onnxruntime
        frames = []
        for t in ff.screenshot_times(info["duration"])[:FRAMES]:
            px = np.frombuffer(_frame(src, info, t), dtype=np.uint8)
            if px.size == SIZE * SIZE * 3 and px.std() >= MIN_STD:
                frames.append(px.reshape(SIZE, SIZE, 3))
        result = None
        if frames:
            x = (np.stack(frames).astype(np.float32) / 255 - MEAN) / STD
            emb = session.run(["image_embeds"], {"pixel_values": x.transpose(0, 3, 1, 2).astype(np.float32)})[0]
            emb /= np.linalg.norm(emb, axis=1, keepdims=True)
            logits = 100 * emb @ np.array([LABELS["anime"], LABELS["live"]], dtype=np.float32).T  # CLIP's logit scale
            p = np.exp(logits - logits.max(1, keepdims=True))
            result = round(float((p[:, 0] / p.sum(1)).mean()), 3)
        cache.mkdir(parents=True, exist_ok=True)
        out.write_text(json.dumps({"revision": REVISION, "score": result}))
        return result


def _frame(src, info, t) -> bytes:
    """One frame at t as 224x224 RGB, scaled to cover and centre-cropped like CLIP's training images.
    Empty when it won't decode: a damaged spot is just left out."""
    pre, off = ff.find_seek(src, info, t)
    vf = [*ff.dv_to_hdr10(info), ff.tonemap_filter(info)] if info["hdr"] else []
    vf.append(f"scale={SIZE}:{SIZE}:force_original_aspect_ratio=increase:flags=bicubic,crop={SIZE}:{SIZE}")
    r = subprocess.run(["ffmpeg", "-hide_banner", "-v", "error", *info.get("decode_args", ()), *ff.ss_args(pre), "-i", str(src),
                        *(["-ss", str(off)] if off else []), "-map", f"0:{info['video_index']}", "-frames:v", "1",
                        "-vf", ",".join(vf), "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
                       capture_output=True, timeout=60, check=False)  # bytes: ff.run decodes output as text
    return r.stdout if r.returncode == 0 else b""
