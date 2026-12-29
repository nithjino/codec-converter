"""Cut /r down to the packages something the app runs or loads by name links to."""
import glob
import os
import shutil
import subprocess as sp

R = "/r"
PY = f"{R}/usr/lib64/python3.14"
for d in ("idlelib", "turtledemo", "test", "tkinter", "sqlite3", "curses", "dbm", "ensurepip", "pydoc_data", "lib2to3"):
    shutil.rmtree(f"{PY}/{d}", ignore_errors=True)
for pat in ("_sqlite3*", "_curses*", "_tkinter*", "_dbm*", "_gdbm*", "readline*", "_test*", "_ctypes_test*", "_xx*", "xx*"):
    for f in glob.glob(f"{PY}/lib-dynload/{pat}"): os.remove(f)
for f in glob.glob(f"{PY}/**/*.opt-[12].pyc", recursive=True): os.remove(f)
L = f"{R}/usr/lib64"
roots = [f"{R}/usr/bin/python3.14", f"{L}/libX11.so.6", f"{L}/libXext.so.6"]  # X11: NVIDIA's Vulkan driver, from the host, links to it
for pat in ("opt/av/bin/*", "opt/av/lib/*.so*", "venv/**/*.so", "usr/lib64/python3.14/**/*.so", "usr/lib64/dri-nonfree/*.so", "usr/lib64/dri/libgallium_drv_video.so",
            "usr/lib64/dri/radeonsi_drv_video.so", "usr/lib64/dri/r600_drv_video.so", "usr/lib64/libvulkan*.so*", "usr/lib64/libmfx-gen*", "usr/lib64/libmfx-gen/*.so", "usr/lib64/libva*.so*",
            "usr/lib64/libx265*.so*", "usr/lib64/ossl-modules/*.so", "usr/lib64/libvpl.so*", "usr/lib64/libresolv.so.2", "usr/lib64/libnss_*.so.2"):
    roots += glob.glob(f"{R}/{pat}", recursive=True)
libs = set()
for f in {r for r in roots if os.path.isfile(r)}:
    out = sp.run(["chroot", R, "/lib64/ld-linux-x86-64.so.2", "--list", f[len(R):]], check=False, capture_output=True, text=True).stdout
    for line in out.splitlines():
        if "not found" in line: raise SystemExit(f"{f}: {line}")
        p = line.split("=>")[-1].split()
        if p and p[0].startswith("/"): libs.add(p[0])
libs |= {r[len(R):] for r in roots}
def owner(p):
    for q in {p, os.path.realpath(R + p)[len(R):] if os.path.realpath(R + p).startswith(R) else p}:
        r = sp.run(["rpm", "--root", R, "-qf", "--qf", "%{NAME}\n", q], check=False, capture_output=True, text=True)
        if r.returncode == 0: yield from r.stdout.split()
keep = {o for p in libs for o in owner(p)}
keep |= {"python3", "python3-libs", "glibc", "glibc-common", "glibc-minimal-langpack", "ca-certificates", "tzdata", "libgcc", "filesystem", "setup", "crypto-policies",
         "fedora-release", "fedora-release-common", "fedora-release-identity-basic", "libX11-common"}
have = set(sp.check_output(["rpm", "--root", R, "-qa", "--qf", "%{NAME}\n"], text=True).split())
drop = sorted(have - keep - {"gpg-pubkey"})
print("KEEP", len(have & keep), *sorted(have & keep)); print("DROP", len(drop), *drop)
sp.run(["rpm", "--root", R, "-e", "--nodeps", "--noscripts", "--notriggers", *drop], check=True)
# files of kept packages that nothing here runs
for p in ("var/cache", "var/log", "var/lib/dnf", "usr/share/doc", "usr/share/man", "usr/share/info", "usr/share/locale", "usr/share/X11/locale", "usr/lib64/gconv", "usr/libexec",
          "usr/share/licenses", "usr/share/hwdata", "etc/yum.repos.d", "usr/share/drirc.d.bak", "tmp", "usr/lib/locale", "usr/share/i18n"):
    if p != "usr/share/licenses": shutil.rmtree(f"{R}/{p}", ignore_errors=True)
for f in os.listdir(f"{R}/usr/bin"):
    if not f.startswith("python3"): os.unlink(f"{R}/usr/bin/{f}")
os.makedirs(f"{R}/tmp", exist_ok=True); os.chmod(f"{R}/tmp", 0o1777); os.makedirs(f"{R}/var/tmp", exist_ok=True); os.chmod(f"{R}/var/tmp", 0o1777)
for d, _, fs in os.walk(R):  # no setuid
    for f in fs:
        p = os.path.join(d, f)
        if not os.path.islink(p) and os.stat(p).st_mode & 0o6000: print("SETUID removed", p); os.remove(p)
sp.run(["ldconfig", "-r", R], check=True)
