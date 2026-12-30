"""What happens to an original once its encode is checked: deleted or moved to the trash, with its hardlinks and symlinks
pointed at the encode, or kept as X-original while the encode takes its name. And back: Restore, and emptying the trash when its days are up.

worker.py calls delete_original, set_aside and leave_linked. The list of trashed files is queue.trash, saved with the jobs."""
import os
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from functools import partial
from pathlib import Path

from fastapi import APIRouter, HTTPException

from . import ffmpeg as ff
from . import servers
from .library import (
    HOST_ROOT,
    MEDIA_ROOT,
    ORIGINAL_SUFFIX,
    TRASH_DIR,
    config,
    encoded_path,
    media,
    rel,
    walk,
)
from .queue import count_saved, find_job, jobs, jobs_cv, save_jobs, trash, trash_entry

router = APIRouter()


# ---------- links to the original ----------

def _new_name(link: Path, ext: str) -> Path:
    """What a link to an original is called once it leads to an encode ending in ext. Only a video's extension changes:
    in Show.S01E01.1080p the last part is no extension."""
    return link.with_suffix(ext) if link.suffix.lower() in ff.VIDEO_EXTS else link


def _swap_in(name: Path, make: Callable[[Path], None]):
    """Put the link that make(path) creates at name, in one step: the name never goes missing."""
    tmp = name.with_name(f".{name.name}.relink")
    tmp.unlink(missing_ok=True)
    make(tmp)
    tmp.replace(name)


def _drive_root(p: Path) -> Path:
    """The highest folder above p that's still on p's drive, stopping at MEDIA_ROOT."""
    dev = p.stat().st_dev
    root = p.parent
    while root != MEDIA_ROOT and root.parent.stat().st_dev == dev:
        root = root.parent
    return root


def _other_links(src: Path) -> list[Path]:
    """Every other name of src's file, found by inode on src's drive under MEDIA_ROOT."""
    st = src.stat()
    found, dirs = [], [_drive_root(src)]
    while dirs and len(found) < st.st_nlink - 1:  # stop once every link is found
        try:
            with os.scandir(dirs.pop()) as it:
                for e in it:
                    s = e.stat(follow_symlinks=False)
                    if s.st_dev != st.st_dev:
                        continue  # another drive: hardlinks can't cross it
                    if e.is_dir(follow_symlinks=False):
                        dirs.append(Path(e.path))
                    elif s.st_ino == st.st_ino and Path(e.path) != src:
                        found.append(Path(e.path))
        except OSError:
            continue  # unreadable folder: a link inside it stays unfound, which keeps the original
    return found


def _leads_to(link: Path) -> Path:
    """The file a symlink leads to, there or not. One made outside the container names the file by its path there."""
    for _ in range(40):  # as many links in a row as Linux follows
        to = link.parent / os.readlink(link)
        if to.is_relative_to(HOST_ROOT):
            to = MEDIA_ROOT / to.relative_to(HOST_ROOT)
        if not to.is_symlink():
            return to.resolve()
        link = to
    raise RuntimeError(f"{link} is a loop")


def _symlinks_to(targets: set[Path]) -> list[tuple[Path, Path]]:
    """(link, target) for each symlink under MEDIA_ROOT that leads to one of targets, directly or through other links.
    This can take minutes on a big library whose drives were asleep, so ask only when a target's name changes."""
    found = []
    for e in walk(MEDIA_ROOT) if targets else ():
        with suppress(OSError, RuntimeError):  # gone since, or a loop
            if e.is_symlink() and (t := _leads_to(p := Path(e.path))) in targets:
                found.append((p, t))
    return found


def _repoint(job, links: list[tuple[Path, Path]], moved: dict[Path, Path], final: Path):
    """Point each symlink at the file that replaced the one it led to: moved's for that name, else final. Same folder,
    named by _new_name, and an absolute, relative or outside path like the link had."""
    for p, was in links:
        to = moved.get(was, final)
        if was.exists():  # the encode took that very name: the link already works
            continue
        new = _new_name(p, final.suffix)
        try:
            if not (new.is_symlink() and _leads_to(new) == to):  # else done before a crash
                if new != p and (new.exists() or new.is_symlink()):
                    raise RuntimeError(f"{rel(new)} already exists")
                old = Path(os.readlink(p))
                target = (os.path.relpath(to, p.parent) if not old.is_absolute()
                          else str(HOST_ROOT / rel(to) if old.is_relative_to(HOST_ROOT) else to))
                _swap_in(new, partial(os.symlink, target))
            if new != p:
                p.unlink(missing_ok=True)
            ff.sync(new.parent)
            job["relinked"].append(rel(new))
        except (OSError, RuntimeError) as e:  # the encode is fine; this link still points at the deleted original
            job["error"] = "; ".join(filter(None, [job["error"], f"symlink {rel(p)} not updated: {e}"]))


def _links_back(job, links: list[str], src: Path):
    """Make the names that were hardlinks of the restored original links to it again, unless something else has
    taken their place."""
    encode = media(job["dst"])
    for name in links:
        p = MEDIA_ROOT / name
        now = _new_name(p, encode.suffix)  # the name it got when it was moved to the encode
        try:
            if not now.samefile(encode):
                continue
            if now != p and p.exists():
                if p.samefile(src):  # cut short between making the new name and removing the old one
                    now.unlink()
                continue
            _swap_in(p, partial(os.link, src))
            if now != p:
                now.unlink()
            job["relinked"] = [x for x in job["relinked"] if x != rel(now)]
        except OSError as e:  # the original itself is back; this link stays on the encode
            print(f"couldn't link {name} to the restored original: {e}", flush=True)


# ---------- originals that something else still uses ----------

OTHER_LINKS = "it has other hardlinks, such as a torrent that may still be seeding"


def leave_linked(job, src: Path) -> bool:
    """Whether to leave this original alone because other hardlinks share its data; then the job is skipped, or held
    until release_unlinked finds them gone. Before the encode, which would only take up more space."""
    if not job.get("delete_original") or job.get("linked", "follow") == "follow" or src.stat().st_nlink == 1:
        return False
    with jobs_cv:
        if job["state"] == "running":  # not cancelled meanwhile
            if job["linked"] == "skip":
                job.update(state="skipped", error=f"{OTHER_LINKS}; left as it is")
            else:
                job.update(state="held", waits_for_links=True, error=f"{OTHER_LINKS}; it starts within an hour of them going")
    return True


def release_unlinked():
    """Put the jobs that waited for their original's other hardlinks to go back in line, once they are gone."""
    with jobs_cv:
        held = [j for j in jobs if j["state"] == "held" and j["waits_for_links"]]
    free = set()
    for j in held:  # not under the lock: a sleeping drive takes a while to answer
        try:
            if media(j["src"]).stat().st_nlink == 1:
                free.add(j["id"])
        except OSError:  # gone, or its drive isn't mounted: looked at again next hour
            pass
    if not free:
        return
    with jobs_cv:
        for j in jobs:
            if j["id"] in free and j["state"] == "held" and j["waits_for_links"]:
                j.update(state="queued", waits_for_links=False, error=None)
        jobs_cv.notify_all()
    save_jobs()


# ---------- replacing ----------

# one at a time: two finished jobs whose originals are hardlinks of each other would each replace the other's
replace_lock = threading.Lock()


def _plan(job, dst: Path, links: list[tuple[Path, Path]], hard: list[Path] | None = None, kept: Path | None = None):
    """Save what's about to be moved before any of it is, so finish_interrupted can pick it up after a crash.
    hard: the original's other hardlinks; kept: the name it gets when it stays."""
    with jobs_cv:
        job["moving"] = {"size": dst.stat().st_size, "links": [[rel(p), rel(was)] for p, was in links],
                         "hard": [rel(p) for p in hard or []], "kept": kept and rel(kept)}
    if not save_jobs(flush=True):
        raise OSError("the queue couldn't be saved")


def _hand_over(job, src: Path, dst: Path):
    """The original has left its name: give that to the encode and point the symlinks at it. Carries on from a crash
    anywhere in here too."""
    plan, ext = job["moving"], dst.suffix
    links = [(MEDIA_ROOT / p, MEDIA_ROOT / was) for p, was in plan["links"]]
    hard = [MEDIA_ROOT / p for p in plan["hard"]]
    if job.get("rename") and not job["renamed"]:
        _take_name(job, src, dst)
        if not job["renamed"]:
            if plan["kept"]:
                if not src.exists():
                    (MEDIA_ROOT / plan["kept"]).rename(src)
                return
            links = links or _symlinks_to({src, *hard})  # not searched for when every name was going to stay
    _repoint(job, links, {p: _new_name(p, ext) for p in hard}, media(job["dst"]))


def _finish_moves(job) -> bool:
    """Whether a job that a crash cut short while it moved files could be settled. With its original still in place
    everything goes back, to be checked and replaced again. With the original gone, the rest is done."""
    plan, src = job["moving"], media(job["src"])
    ext = Path(job["dst"]).suffix
    dst = next((p for p in (media(job["dst"]), src.with_suffix(ext)) if p.is_file() and p.stat().st_size == plan["size"]), None)
    if dst is None or not src.parent.is_dir():  # a drive isn't mounted: never take that for a deleted original
        return False
    if src.exists() and ff.file_key(src) == job["src_key"]:
        for p in (MEDIA_ROOT / x for x in plan["hard"]):
            for name in (p, _new_name(p, ext)):
                name.with_name(f".{name.name}.relink").unlink(missing_ok=True)
        _links_back(job, plan["hard"], src)
        with jobs_cv:
            job.update(state=job["state"] if job["state"] in ("cancelled", "held") else "queued", check_only=True,
                       error=None, relinked=[], original_deleted=False, trashed_until=None, moving=None)
            jobs_cv.notify_all()
        return True
    job["relinked"] = [rel(new) for x in plan["hard"] if (new := _new_name(MEDIA_ROOT / x, ext)).exists()]
    job.update(original_deleted=not plan["kept"], error=None)
    if rel(dst) != job["dst"]:
        job.update(dst=rel(dst), renamed=True)
    _hand_over(job, src, dst)
    servers.changed([src, media(job["dst"]), *(MEDIA_ROOT / x for x in job["relinked"])])
    with jobs_cv:
        count_saved(job)
        job.update(state="done", progress=1.0, moving=None)
    return True


def finish_interrupted():
    """Settle the jobs that a crash or restart cut short while their files were moved. At startup, and hourly for those
    whose drive wasn't mounted yet; the worker leaves them alone until then."""
    with jobs_cv:
        cut = [j for j in jobs if j.get("moving") and j["state"] != "running"]
    for j in cut:
        try:
            if not _finish_moves(j):
                j["error"] = "a restart cut short replacing the original; it's finished once its drive is mounted"
        except Exception as e:  # noqa: BLE001 - tried again next hour, and the other jobs still get their turn
            j["error"] = f"a restart cut short replacing the original, and finishing it failed: {e}"
    if cut:
        save_jobs()


def _check_unchanged(job, src: Path):
    if job.get("src_key") and ff.file_key(src) != job["src_key"]:  # replaced or edited (an upgrade, a tagger)
        raise RuntimeError("it changed while it was being encoded, so the encode may be of the old file")


def delete_original(job, src, dst, info):
    """Delete the source only when the finished output plays as long as it does; otherwise keep it and say why.
    Other hardlinks of the source (e.g. a sorted library) would keep its data on disk, so each is first
    swapped for a hardlink to the output: same folder, named by _new_name. Symlinks to the source are
    pointed at the output once it has its final name. When the source is kept after all, so are its hardlinks."""
    ext, hard = dst.suffix, []
    try:
        if info.get("clip"):  # refused when it's queued too
            raise RuntimeError("the encode is only a part of it")
        if lost := ff.dropped_tracks(info, job["settings"]):
            raise RuntimeError(f"the encode doesn't have its {' and '.join(lost)}")
        if lost := ff.mp4_losses(job["settings"], info):
            raise RuntimeError(f"an MP4 can't hold its {', '.join(lost)}")
        if lost := ff.hdr_losses(job["settings"], info):
            raise RuntimeError(f"the encode doesn't have its {' and '.join(lost)}")
        if src.is_symlink():  # queued before links were resolved: deleting it would free nothing
            raise RuntimeError(f"it's a symlink to {src.resolve()}; queue that file to replace it")
        _check_unchanged(job, src)
        got = ff.probe(dst)["duration"]
        # only shorter is a loss: a longer one means the source's header understated it, and its frames are matched
        if info["duration"] - got > max(2.0, 0.01 * info["duration"]):
            raise RuntimeError(f"output runs {got:.0f} s, source {info['duration']:.0f} s")
        with src.open("rb", buffering=0) as f:  # all of it: where a drive can't, this raises, but ffmpeg only stops early
            while f.read(1 << 22):
                pass
        if lost := ff.lost(src, info, dst, job["settings"]):
            raise RuntimeError(f"the encode doesn't have its {' and '.join(lost)}")
        if (n := src.stat().st_nlink - 1) > 0:
            if job.get("linked", "follow") != "follow":  # checked before the encode too: this one was made meanwhile
                raise RuntimeError(OTHER_LINKS)
            hard = _other_links(src)
            if len(hard) != n:
                raise RuntimeError(f"found {len(hard)} of its {n} other hardlink(s) under the media folder")
            if dst.stat().st_dev != src.stat().st_dev:
                raise RuntimeError("it has other hardlinks and the output is on another drive, so they can't point at it")
            if taken := [new for p in hard if (new := _new_name(p, ext)) != p and new.exists()]:
                raise RuntimeError(f"{rel(taken[0])} already exists")
        names = {src.resolve(), *hard}
        same_names = job.get("rename") and all(_new_name(p, ext) == p for p in names)  # then symlinks to them keep working
        links = [] if same_names else _symlinks_to(names)
        _check_unchanged(job, src)  # again: the searches can take minutes
        _plan(job, dst, links, hard)
        for p in hard:
            new = _new_name(p, ext)
            if not p.samefile(src) or (new != p and new.exists() and not new.samefile(dst)):  # an upgrade came meanwhile
                raise RuntimeError(f"its hardlink {rel(p)} was replaced meanwhile")
            _swap_in(new, partial(os.link, dst))
            job["relinked"].append(rel(new))
            if new != p:
                p.unlink()
            ff.sync(new.parent)
        _check_unchanged(job, src)  # and again: a drive that was asleep takes a while to save the plan and move links
        if src.stat().st_nlink > 1:
            raise RuntimeError("a new hardlink to it appeared meanwhile")
        if job.get("trash"):
            _to_trash(job, src, hard)
        else:
            src.unlink()
            job["original_deleted"] = True
        ff.sync(src.parent)
    except Exception as e:  # noqa: BLE001 - the encode itself succeeded; only the delete is abandoned
        if not job["original_deleted"]:
            job["error"] = f"original kept: {e}"
            _links_back(job, [rel(p) for p in hard if rel(_new_name(p, ext)) in job["relinked"]], src)
            return
        job["error"] = f"couldn't save the original's removal to disk: {e}"
    _hand_over(job, src, dst)


def _take_name(job, src: Path, dst: Path):
    """Rename the encode to its original's name, which the original has already left."""
    final = src.with_suffix(dst.suffix)
    try:
        if final.exists():  # e.g. the source was X.mp4 and an X.mkv is there too
            raise RuntimeError(f"{rel(final)} already exists")
        dst.rename(final)  # same inode, so relinked hardlinks still point at the encode
        job.update(dst=rel(final), renamed=True)
        ff.sync(final.parent)
    except Exception as e:  # noqa: BLE001 - the encode itself is fine
        job["error"] = f"couldn't save the new name to disk: {e}" if job["renamed"] else f"kept the -encoded name: {e}"


def set_aside(job, src: Path, dst: Path):
    """Keep the source as X-original and give the encode its name. When either name is taken, both files keep theirs.
    Symlinks to the source lead to the encode after; its hardlinks stay with it."""
    kept = src.with_stem(src.stem + ORIGINAL_SUFFIX)
    links = [] if src.suffix == dst.suffix else _symlinks_to({src})
    try:
        if job.get("src_key") and ff.file_key(src) != job["src_key"]:  # replaced or edited (an upgrade, a tagger)
            raise RuntimeError("the original changed while it was being encoded, so the encode may be of the old file")
        if kept.exists():
            raise RuntimeError(f"{rel(kept)} already exists")
        _plan(job, dst, links, kept=kept)
        src.rename(kept)
    except Exception as e:  # noqa: BLE001 - the encode is fine under its -encoded name
        job["error"] = f"kept the -encoded name: {e}"
        return
    _hand_over(job, src, dst)


# ---------- the trash ----------

def _to_trash(job, src: Path, links: list[Path] | None = None):
    """Move src into the trash folder at the top of its own drive: a rename, never a copy.
    links: the names that were hardlinks of src and now belong to the encode, for Restore."""
    root = _drive_root(src)
    to = root / TRASH_DIR / f"{int(time.time())}-{job['id']}" / src.relative_to(root)
    entry = {"job_id": job["id"], "src": job["src"], "path": rel(to), "until": time.time() + config["trash_days"] * 86400,
             "links": [rel(p) for p in links or []]}
    with jobs_cv:
        trash.insert(0, entry)  # first: trash_entry must find it before one left by a crash just before the move
        job["trashed_until"] = entry["until"]
    try:
        if not save_jobs(flush=True):  # before the move: a crash right after it must not lose track of the file
            raise OSError("the list of trashed files couldn't be saved")
        to.parent.mkdir(parents=True, exist_ok=True)
        src.rename(to)
    except OSError as e:
        with jobs_cv:
            trash.remove(entry)
            job["trashed_until"] = None
        raise RuntimeError(f"couldn't move it to the trash: {e}") from e
    job["original_deleted"] = True
    ff.sync(to.parent)


@router.post("/api/jobs/{job_id}/restore")
def restore_original(job_id: int):
    """Put a trashed original back, in its old folder even if that was renamed or removed since. An encode that took its
    name goes back to its -encoded name first, unless it's no longer there. Hardlinks moved to the encode come back too,
    and so do symlinks that would lead to a name that's gone; the others stay on the encode."""
    with jobs_cv:
        job = find_job(job_id)
        entry = trash_entry(job) or {}
        ext = Path(job["dst"]).suffix
        moved = {new: p for n in ([job["src"]] if job["renamed"] else []) + entry.get("links", [])
                 if (new := _new_name(p := media(n), ext)) != p}
    links = _symlinks_to(set(moved)) if entry else []  # not under the lock: it can take minutes
    with jobs_cv:
        job = find_job(job_id)
        entry = trash_entry(job)
        if entry is None:
            raise HTTPException(409, "the original isn't in the trash")
        src, kept = media(job["src"]), MEDIA_ROOT / entry["path"]
        back = encoded_path(src, Path(job["dst"]).suffix)
        if job["renamed"] and back.exists():
            raise HTTPException(409, f"{rel(back)} already exists")
        if src.exists() and not (job["renamed"] and job["dst"] == job["src"]):
            raise HTTPException(409, f"{job['src']} exists again")
        if not kept.exists():
            raise HTTPException(409, "the trashed original is missing (is its drive mounted?)")
        try:
            if job["renamed"]:
                if (dst := media(job["dst"])).exists():
                    dst.rename(back)
                job.update(dst=rel(back), renamed=False)
            src.parent.mkdir(parents=True, exist_ok=True)
            kept.rename(src)
            _links_back(job, entry.get("links", []), src)  # entries from before links were recorded have none
            if links := [(p, was) for p, was in links if not was.exists()]:
                on_encode = job["relinked"][:]
                _repoint(job, links, moved, src)
                job["relinked"] = [x for x in on_encode if x not in {rel(p) for p, _ in links}]
        except OSError as e:
            raise RuntimeError(f"couldn't restore the original: {e}") from e
        trash.remove(entry)
        job.update(original_deleted=False, trashed_until=None)
    servers.changed([src, media(job["dst"]), *(MEDIA_ROOT / x for x in entry.get("links", []))])
    _tidy(kept.parent)
    save_jobs()
    return {"ok": True}


def _tidy(d: Path):
    """Remove the empty folders a trashed file leaves, up to the trash folder itself."""
    while d.name != TRASH_DIR and d != MEDIA_ROOT:
        try:
            d.rmdir()
        except OSError:  # not empty, or already gone
            break
        d = d.parent


def purge_trash(now: float | None = None):
    """Delete trashed originals whose time is up. One on a drive that isn't mounted waits for the next run."""
    now = now or time.time()
    with jobs_cv:
        due = [t for t in trash if t["until"] <= now]
    for t in due:
        p = MEDIA_ROOT / t["path"]
        if not (MEDIA_ROOT / t["path"].split(TRASH_DIR)[0] / TRASH_DIR).is_dir():
            continue  # its drive isn't mounted: unlinking "nothing" would forget a file that's still there
        try:
            p.unlink(missing_ok=True)
        except OSError as e:
            print(f"couldn't purge {t['path']}: {e}", flush=True)
            continue
        _tidy(p.parent)
        with jobs_cv:
            if t not in trash:  # restored meanwhile
                continue
            trash.remove(t)
            # still in the trash: t was only what a crash left of an earlier try
            if (job := next((j for j in jobs if j["id"] == t["job_id"] and j["src"] == t["src"]), None)) and not trash_entry(job):
                job["trashed_until"] = None
    if due:
        save_jobs()
