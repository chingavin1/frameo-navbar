<div align="center">

# frameo-navbar

**Bring the on-screen navigation bar back to your Frameo digital photo frame**

Allwinner sun8i · Android 6.x · adb only · fully reversible

[![Python 3.8+](https://img.shields.io/badge/python-3.8%2B-blue?logo=python&logoColor=white)](https://www.python.org/)
[![Requires adb only](https://img.shields.io/badge/requires-adb%20only-3178c6?logo=android&logoColor=white)](https://developer.android.com/tools/releases/platform-tools)
[![No flashing](https://img.shields.io/badge/fastboot-not%20needed-success)](#how-patch-works)

</div>

---

These frames ship with the Android navigation bar (**Back · Home · Recents**)
disabled by the framework property `qemu.hw.mainkeys`. `frameo-navbar.py`
gives it back — either for the current session only, or **permanently** with a
verified patch to the boot partition.

One self-contained Python file. No vendor software, no recovery mode, no
flashing tools, nothing to pip-install.

## Requirements

- **adb** — [Google platform-tools](https://developer.android.com/tools/releases/platform-tools)
- **Python 3.8+** on your computer (standard library only)
- A USB **data** cable — not a charge-only cable
- The frame powered on; if an *Allow USB debugging?* prompt appears on its
  screen, accept it

## Quick start

```console
git clone https://github.com/chingavin1/frameo-navbar.git
cd frameo-navbar
python3 frameo-navbar.py
```

That opens an interactive menu. Prefer the command line? Every mode works
directly:

```console
python3 frameo-navbar.py status          # what state is the frame in?
python3 frameo-navbar.py quick           # bar back, this session only (zero risk)
python3 frameo-navbar.py patch           # bar back, permanently
python3 frameo-navbar.py revert          # undo everything, back to factory
```

**TL;DR:** `status` → `patch` → done.

## Commands

| Command | What it does |
| --- | --- |
| `status` | Frame info, nav-bar state, current `qemu.hw.mainkeys` value |
| `status --deep` | Also dumps the boot partition *(read-only)* and reports **PATCHED** or **stock** |
| `quick` | Session-only fix — `setprop` + framework restart. Gone after reboot |
| `patch` | **Permanent fix** — patches the boot partition, reboots, verifies |
| `patch --dry-run` | Build + verify the patched image locally; touches nothing on the frame |
| `patch --no-reboot` | Write + verify, but let *you* choose when to reboot |
| `revert` | Restore the untouched backup image and reboot |

## How patch works

The fix is a single line — `qemu.hw.mainkeys=0` — appended to `/default.prop`
inside the boot partition's ramdisk. Everything else is preserved
**byte-for-byte**:

```text
dump (read-only)
   │   validate ANDROID! header · gzip ramdisk · cpio · default.prop
   ▼
build patched image
   │   self-check: re-parse the result, kernel identical,
   │   exactly one entry changed, prop correctly set — else abort
   ▼
save backup ──▶ ~/frameo-navbar-backups/<serial>/
   ▼
stage on frame ──▶ hash-verify ──▶ dd write ──▶ read back ──▶ hash-compare
   │                                                          │
   │            mismatch ──▶ original auto-restored           │
   ▼                                                          ▼
reboot ─────────────────────────────▶ verify prop live + nav bar on screen
```

Because every step is verified against the frame's *own* live dump, the
script adapts to firmware differences within this family — and refuses to
write anything at all if the layout doesn't validate.

## Safety

- 🔒 **Nothing is written before validation** — bad header, missing
  `default.prop`, odd layout → clean abort, frame untouched
- 💾 **Backup first** — the untouched partition is saved to
  `~/frameo-navbar-backups/<serial>/` before any write
- ✅ **Readback gate** — after writing, the partition is dumped again and
  hash-compared *before* the frame reboots; on mismatch the original is
  restored automatically
- ↩️ **One-command undo** — `revert` puts the frame back exactly as it left
  the factory

> Keep the backup directory until you're happy with the result.

## Troubleshooting

<details>
<summary><b>The frame won't boot after patching</b></summary>

Hold the power button for 15–20 s to force a restart. If it still won't come
up, your untouched original is in `~/frameo-navbar-backups/<serial>/`:

```console
python3 frameo-navbar.py revert
```

(Or flash that image with fastboot, if your unit's fastboot works — some of
these bootloaders hang on `flash`, which is exactly why this script writes
from inside Android instead.)
</details>

<details>
<summary><b>adb says "unauthorized"</b></summary>

Accept the *Allow USB debugging?* prompt on the frame's screen, or unplug and
replug the USB cable. Then retry.
</details>

<details>
<summary><b>The frame is stuck showing a boot/fastboot-style screen</b></summary>

Hold its power button 15–20 s to force a power cycle. These frames boot
normally afterwards — nothing was written unless the script got as far as a
verified `dd`.
</details>

<details>
<summary><b>"no root access"</b></summary>

The permanent fix needs the frame's built-in `su` (present on this firmware
family). If your unit genuinely lacks it, the script says so plainly instead
of half-working.
</details>

<details>
<summary><b>Can I try before committing?</b></summary>

Yes — `patch --dry-run` builds and self-checks the complete patched image on
your computer and writes nothing to the frame.
</details>

## Verified on

| | |
| --- | --- |
| **Model** | Digital Photo Frame (product `102K`) |
| **Android** | 6.0.1 (SDK 23) |
| **SoC** | Allwinner sun8i |
| **Fingerprint** | `astar-xr819:6.0.1/MOB30R/20250521:eng/test-keys` |

Full cycle — `status` → `revert` → `patch` → reboot → verify — tested
end-to-end on real hardware, December 2026.

---

<div align="center">

If this brought your frame back to life, a ⭐ helps other owners find it.

</div>