#!/usr/bin/env python3
"""
frameo-navbar - restore the navigation bar on Frameo digital photo frames
(Allwinner sun8i "Digital_Photo_Frame" / Android 6.x family).

These frames ship with the on-screen navigation bar disabled (framework
fallback: qemu.hw.mainkeys). This script gives it back, either for the
current session only, or permanently by patching the boot partition's
ramdisk /default.prop.

Requirements: adb (Google platform-tools) on your PATH, Python 3.8+.
Nothing else - no root tools, no vendor software, no recovery mode.

Usage:
  python3 frameo-navbar.py                 interactive menu
  python3 frameo-navbar.py status [--deep] show frame + navbar state
  python3 frameo-navbar.py quick           session-only fix (setprop + framework restart)
  python3 frameo-navbar.py patch [--dry-run] [--no-reboot] [--yes]
                                           permanent fix (patch boot partition)
  python3 frameo-navbar.py revert [--backup-file PATH] [--yes]
                                           restore boot partition from backup

Safety model for patch/revert:
  * the partition is dumped and structurally validated BEFORE anything happens
  * a backup of the untouched partition is saved to
    ~/frameo-navbar-backups/<serial>/ before any write
  * the image is staged on the frame and hash-verified before writing
  * after writing, the partition is read back and hash-compared; on mismatch
    the original image is automatically restored
  * the frame is only rebooted after verification passes
"""

import argparse
import glob
import gzip
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import time
import zlib
from datetime import datetime

VERSION = "1.0"

BOOT_PART = "/dev/block/by-name/boot"
STAGE_REMOTE = "/data/local/tmp/frameo_navbar_stage.img"
BACKUP_ROOT = os.path.expanduser("~/frameo-navbar-backups")
PROP_KEY = b"qemu.hw.mainkeys"
PROP_LINE = b"qemu.hw.mainkeys=0"
KNOWN_MODEL_HINTS = ("photo", "frame", "frameo", "digital")


class Fail(Exception):
    """Fatal, user-presentable error."""


class WritePreError(Fail):
    """Failure before the boot partition was touched."""


class WritePostError(Fail):
    """Failure after the boot partition write - state unknown, restore needed."""


def sha256(b):
    return hashlib.sha256(b).hexdigest()


def ok(msg):
    print("[ok] " + msg)


def warn(msg):
    print("[!]  " + msg)


def die(msg, code=1):
    print("[x]  ERROR: " + str(msg), file=sys.stderr)
    sys.exit(code)


# ----------------------------------------------------------------------------
# adb wrapper
# ----------------------------------------------------------------------------

def list_devices(adb_path):
    try:
        p = subprocess.run([adb_path, "devices"], capture_output=True, timeout=30)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Fail("cannot run adb (%s): %s" % (adb_path, e))
    valid_states = {"device", "offline", "unauthorized", "bootloader",
                    "recovery", "sideload", "host"}
    devs = []
    for line in p.stdout.decode(errors="replace").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] in valid_states:
            devs.append((parts[0], parts[1]))
    return devs


class Adb:
    def __init__(self, adb_path, serial=None):
        self.adb_path = adb_path
        self.su = None
        self.timeout = 120
        devs = list_devices(adb_path)
        states = dict(devs)
        if serial:
            if serial not in states:
                listing = ", ".join("%s (%s)" % (s, st) for s, st in devs) or "none"
                die("serial %r not found. Attached devices: %s" % (serial, listing))
            if states[serial] != "device":
                if states[serial] == "unauthorized":
                    die("frame %s is UNAUTHORIZED - accept the RSA fingerprint prompt "
                        "on the frame's screen (or unplug/replug USB) and retry." % serial)
                die("frame %s is '%s' - wait for it to settle, or unplug/replug USB."
                    % (serial, states[serial]))
            self.serial = serial
        else:
            ready = [s for s, st in devs if st == "device"]
            if len(ready) == 1:
                self.serial = ready[0]
            elif len(ready) > 1:
                lst = "\n".join("  " + s for s in ready)
                die("multiple frames attached - pick one with --serial:\n" + lst)
            else:
                if not devs:
                    die("no ADB device found.\n"
                        "  - check the USB cable (must be a DATA cable, not charge-only)\n"
                        "  - if the frame is showing a fastboot-style screen, hold its power\n"
                        "    button 15-20 s to force a restart, then retry\n"
                        "  - on the frame, make sure USB debugging is enabled (Settings)")
                lst = ", ".join("%s (%s)" % (s, st) for s, st in devs)
                die("no authorized frame attached. Found but not ready: %s\n"
                    "  - 'unauthorized': accept the RSA prompt on the frame screen\n"
                    "  - 'offline': run 'adb kill-server' then retry" % lst)
        self._base = [adb_path, "-s", self.serial]

    # -- low level -----------------------------------------------------------

    def _run(self, args, timeout=None):
        cmd = list(self._base) + args
        try:
            p = subprocess.run(cmd, capture_output=True, timeout=timeout or self.timeout)
        except subprocess.TimeoutExpired:
            raise Fail("adb %s timed out" % " ".join(args[:2]))
        except OSError as e:
            raise Fail("adb execution failed: %s" % e)
        return p.returncode, p.stdout, p.stderr

    def shell(self, cmd, root=False, timeout=None):
        if root:
            if not self.su:
                raise Fail("root shell not established (run status/quick/patch first)")
            cmd = self.su + " " + cmd
        return self._run(["shell", cmd], timeout=timeout)

    def exec_out(self, cmd, root=True, timeout=None):
        """Run a command and return raw stdout bytes (binary-safe, no PTY)."""
        if root:
            if not self.su:
                raise Fail("root shell not established")
            cmd = self.su + " " + cmd
        rc, out, err = self._run(["exec-out", cmd], timeout=timeout)
        if rc != 0:
            raise Fail("command failed (rc=%d): %s"
                       % (rc, err.decode(errors="replace").strip()[:200]))
        return out

    def push(self, local, remote):
        rc, out, err = self._run(["push", local, remote], timeout=300)
        if rc != 0:
            raise Fail("adb push failed: %s" % err.decode(errors="replace").strip()[:200])

    # -- device helpers ------------------------------------------------------

    def getprop(self, key):
        rc, out, err = self.shell("getprop " + key)
        return out.decode(errors="replace").strip()

    def detect_root(self):
        for prefix in ("su 0", "su root"):
            rc, out, err = self.shell(prefix + " id")
            if b"uid=0" in out:
                self.su = prefix
                return True
        return False

    def navbar_present(self):
        rc, out, err = self.shell("dumpsys window windows | grep -m1 NavigationBar")
        return b"NavigationBar" in out


# ----------------------------------------------------------------------------
# boot image surgery (pure stdlib; byte-faithful by construction)
# ----------------------------------------------------------------------------

def parse_header(img):
    if len(img) < 64:
        raise Fail("boot image too small (%d bytes)" % len(img))
    if img[:8] != b"ANDROID!":
        raise Fail("not a boot image (missing 'ANDROID!' magic)")
    ks, ka, rs, ra, ss, sa, ta, ps = struct.unpack_from("<8I", img, 8)
    if ps not in (2048, 4096, 8192, 16384):
        raise Fail("unexpected page_size %d in boot header" % ps)
    if ks == 0 or ks >= len(img):
        raise Fail("kernel_size %d out of range" % ks)
    if ss != 0:
        raise Fail("boot image carries a second-stage payload - unsupported layout")
    rd_off = ps + ((ks + ps - 1) // ps) * ps
    if rd_off >= len(img):
        raise Fail("computed ramdisk offset past end of image")
    if rs == 0 or rd_off + rs > len(img):
        raise Fail("ramdisk_size %d out of range" % rs)
    return {"kernel_size": ks, "ramdisk_size": rs, "page_size": ps, "rd_off": rd_off}


def extract_ramdisk(img, h):
    gz = img[h["rd_off"]:h["rd_off"] + h["ramdisk_size"]]
    if len(gz) != h["ramdisk_size"]:
        raise Fail("ramdisk extends past end of image")
    if gz[:3] != b"\x1f\x8b\x08":
        raise Fail("no gzip magic at ramdisk offset - firmware layout differs")
    flg = gz[3]
    if flg != 0:
        raise Fail("unsupported gzip header flags 0x%02x" % flg)
    mtime, = struct.unpack_from("<I", gz, 4)
    wrapper = (flg, mtime, gz[8], gz[9])
    try:
        cpio = gzip.decompress(gz)
    except OSError as e:
        raise Fail("ramdisk is not valid gzip: %s" % e)
    return cpio, wrapper


def regzip(wrapper, data):
    flg, mtime, xfl, osb = wrapper
    co = zlib.compressobj(9, zlib.DEFLATED, -15)
    body = co.compress(data) + co.flush()
    hdr = b"\x1f\x8b\x08" + bytes([flg]) + struct.pack("<I", mtime) + bytes([xfl, osb])
    tail = struct.pack("<II", zlib.crc32(data) & 0xFFFFFFFF, len(data) & 0xFFFFFFFF)
    return hdr + body + tail


def parse_cpio(buf):
    if buf[:6] != b"070701":
        raise Fail("ramdisk is not cpio 'newc' format (unsupported)")
    entries = []
    off = 0
    trailer_off = None
    while off + 110 <= len(buf):
        if buf[off:off + 6] != b"070701":
            raise Fail("corrupt cpio: bad entry magic at offset %d" % off)
        f = [int(buf[off + 6 + i * 8:off + 14 + i * 8], 16) for i in range(13)]
        mode, filesize, namesize = f[1], f[6], f[11]
        if namesize < 2 or namesize > 4096:
            raise Fail("corrupt cpio: bad namesize %d at offset %d" % (namesize, off))
        name_with_nul = buf[off + 110:off + 110 + namesize]
        data_off = (off + 110 + namesize + 3) & ~3
        if data_off + filesize > len(buf):
            raise Fail("corrupt cpio: entry data overruns buffer at offset %d" % off)
        if name_with_nul.rstrip(b"\0") == b"TRAILER!!!":
            trailer_off = off
            break
        entries.append({
            "hdr_off": off, "hdr": buf[off:off + 110],
            "namesize": namesize, "name_with_nul": name_with_nul,
            "name": name_with_nul.rstrip(b"\0"),
            "filesize": filesize, "mode": mode, "data_off": data_off,
        })
        off = data_off + ((filesize + 3) & ~3)
    if trailer_off is None:
        raise Fail("corrupt cpio: no TRAILER found")
    return entries, trailer_off


def find_entry(entries, want):
    for i, e in enumerate(entries):
        n = e["name"]
        while n.startswith(b"./") or n.startswith(b"/"):
            n = n[1:] if n.startswith(b"/") else n[2:]
        if n == want:
            return i
    return None


def patch_prop_content(data):
    """Return new default.prop content, or None if already exactly correct."""
    lines = data.split(b"\n")
    found = changed = False
    for i, ln in enumerate(lines):
        k, sep, v = ln.partition(b"=")
        if sep and k.strip() == PROP_KEY:
            found = True
            if v.strip() != b"0":
                lines[i] = PROP_LINE
                changed = True
    if not found:
        if data and not data.endswith(b"\n"):
            data += b"\n"
        return data + PROP_LINE + b"\n"
    if not changed:
        return None
    return b"\n".join(lines)


def _hex8(n, sample):
    s = format(n, "08x")
    if any(65 <= c <= 70 for c in sample) and not any(97 <= c <= 102 for c in sample):
        s = s.upper()
    return s.encode()


def rebuild_cpio(cpio, entries, trailer_off, idx, new_data):
    """Byte-faithful rebuild: every entry copied verbatim except default.prop."""
    out = bytearray()
    for i, e in enumerate(entries):
        end = entries[i + 1]["hdr_off"] if i + 1 < len(entries) else trailer_off
        if i != idx:
            out += cpio[e["hdr_off"]:end]
            continue
        hdr = bytearray(e["hdr"])
        hdr[54:62] = _hex8(len(new_data), e["hdr"][6:110])  # filesize field, case-matched
        pad_before = cpio[e["hdr_off"] + 110 + e["namesize"]:e["data_off"]]
        pad_after = b"\0" * ((-len(new_data)) % 4)
        out += bytes(hdr) + e["name_with_nul"] + pad_before + new_data + pad_after
    out += cpio[trailer_off:]
    return bytes(out)


def build_image(orig, new_gz, h):
    part = len(orig)
    if h["rd_off"] + len(new_gz) > part:
        raise Fail("patched ramdisk (%d B) does not fit in partition (%d B)"
                   % (h["rd_off"] + len(new_gz), part))
    img = bytearray(orig[:h["rd_off"]])
    img += new_gz
    img += b"\0" * (part - len(img))
    struct.pack_into("<I", img, 0x10, len(new_gz))  # ramdisk_size field
    return bytes(img)


def selfcheck(orig, new):
    """Re-derive everything from the built image; abort on any deviation."""
    if len(new) != len(orig):
        raise Fail("selfcheck: size changed")
    ho, hn = parse_header(orig), parse_header(new)
    if ho["kernel_size"] != hn["kernel_size"] or ho["rd_off"] != hn["rd_off"]:
        raise Fail("selfcheck: header geometry changed")
    for i in range(ho["rd_off"]):
        if orig[i] != new[i] and not (0x10 <= i <= 0x13):
            raise Fail("selfcheck: unexpected difference at offset 0x%x" % i)
    cpio_o, _ = extract_ramdisk(orig, ho)
    cpio_n, _ = extract_ramdisk(new, hn)
    eo, to = parse_cpio(cpio_o)
    en, tn = parse_cpio(cpio_n)
    if [e["name"] for e in eo] != [e["name"] for e in en]:
        raise Fail("selfcheck: cpio entry list changed")
    changed = []
    for a, b in zip(eo, en):
        da = cpio_o[a["data_off"]:a["data_off"] + a["filesize"]]
        db = cpio_n[b["data_off"]:b["data_off"] + b["filesize"]]
        if da != db:
            changed.append(a["name"].decode(errors="replace"))
    if changed != ["default.prop"]:
        raise Fail("selfcheck: unexpected entries changed: %r" % changed)
    i = find_entry(en, b"default.prop")
    dp = cpio_n[en[i]["data_off"]:en[i]["data_off"] + en[i]["filesize"]]
    good = any(l.partition(b"=")[0].strip() == PROP_KEY
               and l.partition(b"=")[2].strip() == b"0"
               for l in dp.split(b"\n"))
    if not good:
        raise Fail("selfcheck: qemu.hw.mainkeys=0 not properly set in new default.prop")


# ----------------------------------------------------------------------------
# partition IO with verification gates
# ----------------------------------------------------------------------------

DD_SUMMARY_RE = re.compile(
    rb"\d+\+\d+ records in\r?\n"
    rb"\d+\+\d+ records out\r?\n"
    rb"\d+ bytes transferred in [^\r\n]*\r?\n*\Z")


def get_partition_size(adb):
    """Authoritative boot partition size in bytes, or None if unavailable."""
    try:
        out = adb.exec_out("blockdev --getsize64 " + BOOT_PART, timeout=30)
        return int(out.decode(errors="replace").strip().split()[-1])
    except (Fail, IndexError, ValueError):
        return None


def read_raw(adb, src, size, timeout=240):
    """Binary-safe read of a block device or file.

    The frame's dd leaks its 'N+M records in/out ... bytes transferred'
    summary into the output stream (observed on the 102K frame), which would
    corrupt hashes and length checks. Suppress stderr device-side, strip any
    surviving trailer, and trim to the authoritative size when known.
    """
    out = adb.exec_out("dd if=%s bs=1048576 2>/dev/null" % src, timeout=timeout)
    out = DD_SUMMARY_RE.sub(b"", out)
    if size is not None:
        if len(out) > size:
            out = out[:size]
        if len(out) != size:
            raise Fail("read of %s returned %d bytes, expected %d"
                       % (src, len(out), size))
    elif len(out) < 1048576:
        raise Fail("read of %s returned only %d bytes" % (src, len(out)))
    return out


def dump_partition(adb, timeout=240):
    return read_raw(adb, BOOT_PART, get_partition_size(adb), timeout=timeout)


def write_partition(adb, image, label):
    """Stage -> verify staged -> write -> sync -> readback-verify (the gate)."""
    want = sha256(image)
    tmpdir = tempfile.mkdtemp(prefix="frameo-navbar-")
    local = os.path.join(tmpdir, "stage.img")
    try:
        with open(local, "wb") as f:
            f.write(image)
        print("      staging %s on the frame ..." % label)
        try:
            adb.push(local, STAGE_REMOTE)
        except Fail as e:
            raise WritePreError("could not stage image on frame: %s" % e)
        try:
            staged = read_raw(adb, STAGE_REMOTE, len(image), timeout=240)
        except Fail as e:
            raise WritePreError("could not read the staged image back: %s" % e)
        if len(staged) != len(image) or sha256(staged) != want:
            raise WritePreError("staged image failed hash verification - "
                                "aborting BEFORE the partition is touched")
        print("      writing boot partition ...")
        rc, out, err = adb.shell("dd if=%s of=%s bs=1048576" % (STAGE_REMOTE, BOOT_PART),
                                 root=True, timeout=300)
        for line in ((out or b"") + (err or b"")).decode(errors="replace").strip().splitlines()[-3:]:
            print("      dd: " + line)
        adb.shell("sync", root=True, timeout=60)
        try:
            adb.shell("sh -c 'echo 3 > /proc/sys/vm/drop_caches'", root=True, timeout=15)
        except Fail:
            pass  # best effort only
        print("      reading partition back for verification ...")
        try:
            back = read_raw(adb, BOOT_PART, len(image), timeout=240)
        except Fail as e:
            raise WritePostError("could not verify the write by readback: %s" % e)
        if sha256(back) != want:
            raise WritePostError("readback hash does not match the %s" % label)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)
        try:
            adb.shell("rm -f " + STAGE_REMOTE, timeout=15)
        except Exception:
            pass


def safe_write(adb, image, restore_image, label):
    try:
        write_partition(adb, image, label)
    except WritePreError as e:
        raise Fail("%s - the boot partition was NOT touched" % e)
    except WritePostError as e:
        print("[!!] %s" % e)
        print("[!!] restoring the original boot image automatically ...")
        try:
            write_partition(adb, restore_image, "original (automatic restore)")
            raise Fail("write verification failed, but the ORIGINAL image was "
                       "restored - the frame should boot normally")
        except Fail as e2:
            raise Fail("write verification failed AND automatic restore failed: %s\n"
                       "      EMERGENCY: do not power off the frame. A backup is on disk\n"
                       "      in ~/frameo-navbar-backups/<serial>/ - run 'revert' there." % e2)


# ----------------------------------------------------------------------------
# backups
# ----------------------------------------------------------------------------

def save_backup(serial, data, meta):
    d = os.path.join(BACKUP_ROOT, serial)
    try:
        os.makedirs(d, exist_ok=True)
    except OSError as e:
        raise Fail("cannot create backup directory %s: %s" % (d, e))
    ts = datetime.now().strftime("%Y%m%d-%H%M%S")
    path = os.path.join(d, "boot_orig_%s.img" % ts)
    with open(path, "wb") as f:
        f.write(data)
    meta = dict(meta)
    meta.update({"serial": serial, "backup_file": path, "sha256": sha256(data),
                 "size": len(data), "created": datetime.now().isoformat(timespec="seconds"),
                 "tool": "frameo-navbar.py v" + VERSION})
    with open(path + ".json", "w") as f:
        json.dump(meta, f, indent=2)
    return path


def find_backup(serial, explicit):
    if explicit:
        if not os.path.isfile(explicit):
            die("backup file not found: %s" % explicit)
        return explicit
    d = os.path.join(BACKUP_ROOT, serial)
    if not os.path.isdir(d):
        die("no backups found for this frame (%s).\n"
            "      point at one with --backup-file PATH" % d)
    cands = sorted(glob.glob(os.path.join(d, "boot_orig_*.img")),
                   key=os.path.getmtime, reverse=True)
    if not cands:
        die("no backup images found in %s" % d)
    return cands[0]


# ----------------------------------------------------------------------------
# device state helpers
# ----------------------------------------------------------------------------

def frame_info(adb):
    return {
        "model": adb.getprop("ro.product.model") or "?",
        "product": adb.getprop("ro.product.name") or "?",
        "device": adb.getprop("ro.product.device") or "?",
        "android": adb.getprop("ro.build.version.release") or "?",
        "fingerprint": adb.getprop("ro.build.fingerprint") or "?",
    }


def ramdisk_prop_state(adb):
    """Dump partition (read-only) and report whether the prop is baked in."""
    img = dump_partition(adb)
    h = parse_header(img)
    cpio, _ = extract_ramdisk(img, h)
    entries, _ = parse_cpio(cpio)
    i = find_entry(entries, b"default.prop")
    if i is None:
        return img, h, None, "default.prop not found in ramdisk"
    e = entries[i]
    if e["mode"] & 0o170000 != 0o100000:
        return img, h, i, "default.prop is not a regular file (mode %o)" % e["mode"]
    data = cpio[e["data_off"]:e["data_off"] + e["filesize"]]
    if patch_prop_content(data) is None:
        return img, h, i, "PATCHED (qemu.hw.mainkeys=0 present in ramdisk)"
    return img, h, i, "stock (prop not set in ramdisk)"


def confirm(assume_yes, text):
    if assume_yes:
        return True
    print(text)
    try:
        ans = input("Continue? [y/N] ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return False
    return ans in ("y", "yes")


def reboot_and_wait(adb, timeout=300):
    print("      rebooting the frame ...")
    adb._run(["reboot"], timeout=30)
    # phase 1: wait for the frame to drop off USB, so we never mistake the
    # OLD boot's sys.boot_completed=1 for the new one
    grace = time.time() + 60
    dropped = False
    while time.time() < grace:
        try:
            states = dict(list_devices(adb.adb_path))
        except Fail:
            states = {}
        if states.get(adb.serial) != "device":
            dropped = True
            break
        time.sleep(2)
    if not dropped:
        warn("frame never dropped off USB - the reboot may not have taken effect")
    # phase 2: wait for a completed boot of the NEW image
    deadline = time.time() + timeout
    while time.time() < deadline:
        time.sleep(5)
        try:
            states = dict(list_devices(adb.adb_path))
        except Fail:
            states = {}
        if states.get(adb.serial) != "device":
            continue
        try:
            if adb.getprop("sys.boot_completed") == "1":
                time.sleep(8)  # let the framework settle
                return True
        except Fail:
            pass
        print(".", end="", flush=True)
    print()
    return False


def recovery_instructions(backup_path):
    print("""
[x]  The frame did not complete boot within the timeout.

    Recovery steps:
      1. Power-cycle the frame: hold its power button 15-20 seconds, then
         power it on normally. Give it a few minutes.
      2. If it still won't boot, your untouched original boot image is at:
             %s
         From a computer with platform-tools you can try:
             fastboot flash boot <that file>
         NOTE: some units of this frame have a fastboot implementation that
         hangs on 'flash' - if yours does, keep the backup file safe and ask
         for help from the frame community / the script author.
      3. Do NOT delete the backup directory ~/frameo-navbar-backups/.
""" % backup_path)


# ----------------------------------------------------------------------------
# modes
# ----------------------------------------------------------------------------

def cmd_status(adb, deep=False):
    info = frame_info(adb)
    root_ok = adb.detect_root()
    prop = adb.getprop("qemu.hw.mainkeys")
    nav = adb.navbar_present()
    print("Frame      : %s (product %s, device %s)" % (info["model"], info["product"], info["device"]))
    print("Android    : %s" % info["android"])
    print("Fingerprint: %s" % info["fingerprint"])
    print("Serial     : %s" % adb.serial)
    print("Root (su)  : %s" % ("yes - " + adb.su if root_ok else "NOT available"))
    print("Prop       : qemu.hw.mainkeys = %r" % prop)
    print("Navbar     : %s" % ("VISIBLE" if nav else "not visible"))
    if deep:
        print("Boot part  : inspecting (read-only dump, ~16 MB) ...")
        try:
            _, _, _, state = ramdisk_prop_state(adb)
            print("             %s" % state)
        except Fail as e:
            print("             could not inspect: %s" % e)
        d = os.path.join(BACKUP_ROOT, adb.serial)
        if os.path.isdir(d):
            print("Backups    : %s" % ", ".join(sorted(os.listdir(d))))
    else:
        print("(run 'status --deep' to also inspect the boot partition)")
    if nav:
        ok("navigation bar is working")
    elif root_ok:
        print("-> the bar is missing; use 'quick' (session only) or 'patch' (permanent)")
    else:
        print("-> the bar is missing and this frame has no root; the fix cannot be applied")


def cmd_quick(adb):
    if adb.navbar_present():
        ok("navigation bar is already visible - nothing to do")
        return
    if not adb.detect_root():
        die("the quick fix needs root (su). This frame does not provide it.")
    adb.shell("setprop qemu.hw.mainkeys 0", root=True)
    if adb.getprop("qemu.hw.mainkeys") != "0":
        die("setprop did not take effect")
    print("restarting the framework (stop/start) - this takes a few seconds ...")
    adb.shell("stop", root=True)
    time.sleep(2)
    adb.shell("start", root=True)
    for _ in range(16):
        time.sleep(2.5)
        try:
            if adb.navbar_present():
                ok("navigation bar is back (SESSION ONLY - it will disappear on reboot)")
                print("-> to make it permanent, run:  python3 frameo-navbar.py patch")
                return
        except Fail:
            pass
    die("framework restarted but the navigation bar did not appear.\n"
        "      Try rebooting the frame manually (adb reboot), then re-run 'status'.")


def cmd_patch(adb, dry_run=False, no_reboot=False, assume_yes=False):
    print("=== frameo-navbar v%s : permanent navigation bar patch ===" % VERSION)
    info = frame_info(adb)
    print("[1/8] frame check")
    print("      model=%r product=%r android=%s serial=%s"
          % (info["model"], info["product"], info["android"], adb.serial))
    print("      fingerprint: %s" % info["fingerprint"])
    blob = (info["model"] + " " + info["fingerprint"]).lower()
    if not any(h in blob for h in KNOWN_MODEL_HINTS):
        warn("this does not look like a Frameo-style photo frame - double-check "
             "you have the right device connected")
    if not adb.detect_root():
        die("no root access (tried 'su 0 id' and 'su root id'). "
            "This fix requires a rooted frame.")
    ok("root available (%s)" % adb.su)

    print("[2/8] dumping boot partition (read-only) ...")
    orig = dump_partition(adb)
    print("      %d bytes, sha256 %s" % (len(orig), sha256(orig)))

    print("[3/8] validating boot image ...")
    h = parse_header(orig)
    cpio, wrapper = extract_ramdisk(orig, h)
    entries, trailer_off = parse_cpio(cpio)
    idx = find_entry(entries, b"default.prop")
    if idx is None:
        die("ramdisk has no default.prop - firmware layout differs from the\n"
            "      supported frames; NOT patching (nothing was written)")
    e = entries[idx]
    if e["mode"] & 0o170000 != 0o100000:
        die("default.prop is not a regular file (mode %o) - NOT patching" % e["mode"])
    data = cpio[e["data_off"]:e["data_off"] + e["filesize"]]
    new_content = patch_prop_content(data)
    if new_content is None:
        ok("boot partition already contains qemu.hw.mainkeys=0 - nothing to do")
        print("      (if you really need to re-patch, run 'revert' first)")
        return
    print("      kernel %d B | ramdisk %d B gz / %d B cpio | %d entries | default.prop OK"
          % (h["kernel_size"], h["ramdisk_size"], len(cpio), len(entries)))

    print("[4/8] building patched image ...")
    new_cpio = rebuild_cpio(cpio, entries, trailer_off, idx, new_content)
    new_gz = regzip(wrapper, new_cpio)
    new_img = build_image(orig, new_gz, h)
    selfcheck(orig, new_img)
    ok("self-check passed: kernel byte-identical, only default.prop changed, "
       "prop line present")
    if dry_run:
        out_path = os.path.join(os.getcwd(), "frameo-navbar-dryrun-%s.img" % adb.serial)
        with open(out_path, "wb") as f:
            f.write(new_img)
        ok("dry run complete - device untouched. Patched image written to:\n"
           "      %s" % out_path)
        return

    print("[5/8] saving backup of the current boot partition ...")
    bpath = save_backup(adb.serial, orig, {
        "model": info["model"], "fingerprint": info["fingerprint"],
        "action": "pre-patch backup"})
    ok("backup: %s" % bpath)

    if not confirm(assume_yes,
                   "About to WRITE the patched image to the boot partition of\n"
                   "      frame %s (%s).\n"
                   "      Untouched backup saved at:\n      %s\n"
                   "      The frame will be rebooted and verified afterwards."
                   % (adb.serial, info["model"], bpath)):
        print("aborted - nothing was written")
        return

    print("[6/8] staging, writing and verifying the boot partition ...")
    safe_write(adb, new_img, orig, "patched image")
    ok("boot partition verified by readback (sha256 match)")

    if no_reboot:
        ok("patch applied. Reboot the frame manually to activate it "
           "(adb reboot), then run 'status'.")
        return

    print("[7/8] reboot + boot wait ...")
    if not reboot_and_wait(adb):
        recovery_instructions(bpath)
        sys.exit(2)
    ok("frame is back up")

    print("[8/8] post-boot verification ...")
    prop = adb.getprop("qemu.hw.mainkeys")
    nav = adb.navbar_present()
    print("      qemu.hw.mainkeys=%r  NavigationBar=%s" % (prop, "yes" if nav else "no"))
    if prop == "0" and nav:
        ok("SUCCESS - the navigation bar is now PERMANENT (survives reboots)")
        print("      backup kept at: %s" % bpath)
        print("      to undo everything:  python3 frameo-navbar.py revert")
    elif prop == "0":
        warn("prop is set from the ramdisk but no NavigationBar window was found yet -\n"
             "      wait a minute and run 'status' again; if still missing, run 'quick'")
    else:
        warn("frame booted but qemu.hw.mainkeys is %r - unexpected.\n"
             "      you can undo with:  python3 frameo-navbar.py revert" % prop)


def cmd_revert(adb, backup_file=None, assume_yes=False):
    print("=== frameo-navbar v%s : revert boot partition ===" % VERSION)
    if not adb.detect_root():
        die("revert needs root (su).")
    bpath = find_backup(adb.serial, backup_file)
    with open(bpath, "rb") as f:
        backup = f.read()
    print("[1/4] backup : %s" % bpath)
    print("      %d bytes, sha256 %s" % (len(backup), sha256(backup)))
    h = parse_header(backup)  # validate structure
    cpio, _ = extract_ramdisk(backup, h)
    parse_cpio(cpio)
    ok("backup image is structurally valid")

    print("[2/4] dumping current partition (also serves as the restore target) ...")
    cur = dump_partition(adb)
    print("      %d bytes, sha256 %s" % (len(cur), sha256(cur)))
    if cur == backup:
        ok("boot partition already matches this backup - nothing to do")
        return

    if not confirm(assume_yes,
                   "Restore the boot partition of frame %s from:\n      %s\n"
                   "      and reboot the frame?" % (adb.serial, bpath)):
        print("aborted - nothing was written")
        return

    print("[3/4] staging, writing and verifying ...")
    safe_write(adb, backup, cur, "backup image")
    ok("boot partition restored and verified by readback")

    print("[4/4] reboot + boot wait ...")
    if not reboot_and_wait(adb):
        recovery_instructions(bpath)
        sys.exit(2)
    prop = adb.getprop("qemu.hw.mainkeys")
    nav = adb.navbar_present()
    ok("frame is back up (qemu.hw.mainkeys=%r, NavigationBar=%s)"
       % (prop, "yes" if nav else "no"))
    print("      reverted to the backup image; the navigation bar follows whatever")
    print("      that image contains (stock = bar hidden).")


# ----------------------------------------------------------------------------
# interactive + main
# ----------------------------------------------------------------------------

def interactive(adb):
    print("frameo-navbar v%s - navigation bar fix for Frameo photo frames" % VERSION)
    try:
        info = frame_info(adb)
        prop = adb.getprop("qemu.hw.mainkeys")
        nav = adb.navbar_present()
        print("frame: %s | android %s | serial %s" % (info["model"], info["android"], adb.serial))
        print("navbar: %s | qemu.hw.mainkeys=%r" % ("VISIBLE" if nav else "hidden", prop))
    except Fail as e:
        print("could not read frame state: %s" % e)
    while True:
        print("\n  1) full status check (incl. boot partition)\n"
              "  2) quick fix - this session only, zero risk\n"
              "  3) permanent fix - patch the boot partition\n"
              "  4) revert permanent fix (restore backup)\n"
              "  0) exit")
        try:
            c = input("\nChoice [0-4]: ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if c == "0":
            break
        try:
            if c == "1":
                cmd_status(adb, deep=True)
            elif c == "2":
                cmd_quick(adb)
            elif c == "3":
                cmd_patch(adb)
            elif c == "4":
                cmd_revert(adb)
            else:
                print("invalid choice")
        except Fail as e:
            print("[x]  %s" % e)
        except KeyboardInterrupt:
            print("\ninterrupted - if this happened during a partition write, "
                  "run option 4 (revert) to be safe")
            break


def main():
    ap = argparse.ArgumentParser(
        prog="frameo-navbar.py",
        description="Restore the navigation bar on Frameo digital photo frames "
                    "(Allwinner sun8i / Android 6.x).",
        epilog="examples:\n"
               "  python3 frameo-navbar.py               # interactive menu\n"
               "  python3 frameo-navbar.py status --deep\n"
               "  python3 frameo-navbar.py quick\n"
               "  python3 frameo-navbar.py patch --dry-run\n"
               "  python3 frameo-navbar.py patch\n"
               "  python3 frameo-navbar.py revert\n",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--adb", default=None, help="path to the adb executable "
                    "(default: adb found on PATH)")
    ap.add_argument("--serial", default=None, help="device serial (only needed "
                    "when multiple frames are attached)")
    ap.add_argument("--version", action="version", version="frameo-navbar " + VERSION)
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("status", help="show frame + navigation bar state")
    p.add_argument("--deep", action="store_true", help="also inspect the boot partition (read-only)")

    sub.add_parser("quick", help="session-only fix: setprop + framework restart")

    p = sub.add_parser("patch", help="permanent fix: patch the boot partition ramdisk")
    p.add_argument("--dry-run", action="store_true", help="build+verify the patched image locally; touch nothing on the frame")
    p.add_argument("--no-reboot", action="store_true", help="write+verify but do not reboot")
    p.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")

    p = sub.add_parser("revert", help="restore the boot partition from a backup")
    p.add_argument("--backup-file", default=None, help="specific backup image to restore")
    p.add_argument("--yes", "-y", action="store_true", help="skip the confirmation prompt")

    args = ap.parse_args()

    adb_path = args.adb or shutil.which("adb")
    if not adb_path:
        die("adb not found on PATH.\n"
            "      Install Google platform-tools: https://developer.android.com/tools/releases/platform-tools\n"
            "      (or pass its location with --adb /path/to/adb)")

    try:
        adb = Adb(adb_path, args.serial)
        if args.cmd == "status":
            cmd_status(adb, deep=args.deep)
        elif args.cmd == "quick":
            cmd_quick(adb)
        elif args.cmd == "patch":
            cmd_patch(adb, dry_run=args.dry_run, no_reboot=args.no_reboot, assume_yes=args.yes)
        elif args.cmd == "revert":
            cmd_revert(adb, backup_file=args.backup_file, assume_yes=args.yes)
        else:
            interactive(adb)
    except Fail as e:
        print("\n[x]  ERROR: %s" % e, file=sys.stderr)
        sys.exit(1)
    except KeyboardInterrupt:
        print("\n[x]  Interrupted. If this happened during a boot-partition write, "
              "re-run with the 'revert' subcommand to restore your backup.",
              file=sys.stderr)
        sys.exit(130)


if __name__ == "__main__":
    main()