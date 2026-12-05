# frameo-navbar

Restore the on-screen **navigation bar** (Back / Home / Recents) on Frameo-style
digital photo frames — the Allwinner sun8i "Digital_Photo_Frame" family running
Android 6.x (e.g. product `102K`, fingerprint `astar-xr819 ... :eng/test-keys`).

These frames ship with the nav bar disabled via the Android framework property
`qemu.hw.mainkeys`. The script gives it back — either for the current session
only, or **permanently** by patching the boot partition's ramdisk.

## Requirements

- **adb** (Google platform-tools) on your computer — the only device-side tool needed
- **Python 3.8+** on your computer (standard library only — nothing to pip-install)
- A USB **data** cable (not charge-only)
- The frame must be powered on with USB debugging available (these frames ship
  with it; if a fingerprint prompt appears on the frame's screen, accept it)

No vendor software, no recovery mode, no flashing tools.

## Quick start

```
python3 frameo-navbar.py
```

That opens an interactive menu. Or use the commands directly:

| Command | What it does |
|---|---|
| `status` | Show frame info, nav-bar state, and the `qemu.hw.mainkeys` prop |
| `status --deep` | Also dumps the boot partition (read-only) and reports PATCHED / stock |
| `quick` | Session-only fix: `setprop` + framework restart. Zero risk, gone after reboot |
| `patch` | **Permanent fix**: patches the boot partition, reboots, verifies |
| `patch --dry-run` | Build + verify the patched image locally; touch nothing on the frame |
| `revert` | Restore the boot partition from your backup (undo everything) |

Typical flow: `status` → `patch` → done. If you want to try before committing,
`patch --dry-run` first.

## How patch works (and why it's safe)

1. Dumps the boot partition **read-only** and validates its structure
   (`ANDROID!` magic, header geometry, cpio ramdisk, `default.prop` present)
2. Appends `qemu.hw.mainkeys=0` to the ramdisk's `/default.prop` — every other
   byte (kernel, all other ramdisk entries, the whole header except the
   ramdisk-size field) is preserved verbatim
3. Re-parses the rebuilt image and **self-checks**: kernel byte-identical,
   exactly one entry changed, prop correctly set — aborts otherwise
4. Saves an untouched backup to `~/frameo-navbar-backups/<serial>/`
5. Stages the image on the frame, hash-verifies it, writes it with `dd`,
   then **reads the partition back and hash-compares** before rebooting.
   On any mismatch the original image is restored automatically.
6. Reboots and verifies the prop is live and the nav bar appeared.

## If something goes wrong

- **Frame won't boot after patch**: hold the power button 15–20 s to force a
  restart. Your untouched backup is in `~/frameo-navbar-backups/<serial>/` —
  `python3 frameo-navbar.py revert` restores it (or flash it with fastboot if
  your unit's fastboot works; some of these bootloaders hang on `flash`).
- **Do not delete the backup directory** until you're happy with the result.
- `revert` puts the frame back exactly as it left the factory.

## Verified on

`Digital Photo Frame` (product `102K`), Android 6.0.1, Allwinner sun8i,
build `astar-xr819:6.0.1/MOB30R/20250521` — full cycle (status → revert →
patch → reboot → verify) tested end-to-end on 2026-12-06.

The script re-derives everything from your frame's own partition dump at
runtime, so it adapts to firmware differences within this family; it refuses
to write anything if the layout doesn't match.