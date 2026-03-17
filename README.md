# Windows Bluetooth Key Importer

`import_windows_bt.py` imports Bluetooth pairing data from a mounted Windows installation into BlueZ on Linux.

It supports:
- classic Bluetooth devices using `LinkKey`
- BLE devices using `LTK`, `IRK`, and `CSRK`
- non-interactive use with explicit arguments
- interactive CLI selection for missing arguments
- replacing an existing Linux device entry with a fresh import
- importing extra metadata so desktop environments classify devices more accurately

## Requirements

- `python3`
- `reged` from `chntpw`
- a mounted Windows installation, for example `/mnt/win_os`
- root privileges when writing to `/var/lib/bluetooth`

## Basic usage

Interactive:

```bash
sudo python3 import_windows_bt.py
```

Non-interactive:

```bash
sudo python3 import_windows_bt.py \
  --windows-mount /mnt/windows \
  --adapter-mac AA:BB:CC:DD:EE:FF \
  --device-mac 11:22:33:44:55:66
```

Dry run:

```bash
python3 import_windows_bt.py \
  --windows-mount /mnt/windows \
  --adapter-mac AA:BB:CC:DD:EE:FF \
  --device-mac 11:22:33:44:55:66 \
  --dry-run
```

## Optional flags

- `--device-name NAME`: override the imported device name
- `--device-profile {headphones,speaker,keyboard,mouse,gamepad}`:
  fallback profile if Windows metadata is incomplete
- `--output-root PATH`: write to a different BlueZ-style storage root
- `--no-restart`: do not restart `bluetooth.service` after writing files

## What it imports

The script imports more than just the pairing keys when Windows provides it:

- device name
- class of device
- appearance
- service UUIDs
- cached SDP service records
- vendor/product/version identifiers

That extra metadata is what helps Bluetooth GUIs show a device as headphones, keyboard, mouse, and so on instead of just "Other device".

## Existing Linux entries

If the target device already exists in the current Linux installation, the script replaces it with a fresh import.

Before doing that, it moves the existing device directory and cache entry aside into timestamped backups such as:

```text
/var/lib/bluetooth/AA:BB:CC:DD:EE:FF/11:22:33:44:55:66.bak.20260316-213000
```

## Notes

- In many cases you do not need to pair in Linux first.
- Some BLE devices may still need one Linux-side discovery or connection attempt before the desktop UI fully refreshes.
- Adapter labels shown in interactive mode try to use the hardware model plus a bus identifier like `USB 0BDA:4852` when available.

## Credits

This script was informed by:

- BlueZ storage format documentation:
  https://bluez.readthedocs.io/en/latest/settings-storage/
- BlueZ device API documentation:
  https://bluez.readthedocs.io/en/latest/device-api/
- Earlier Windows-to-Linux dual-boot Bluetooth key import work by Mygod:
  https://gist.github.com/Mygod/f390aabf53cf1406fc71166a47236ebf
- Additional dual-boot pairing notes collected by Starrah:
  https://gist.github.com/starrah/dad7942e21b2b6f382a236762844521c

This implementation is not a direct copy of those scripts, but they were useful references for registry layout, BlueZ storage expectations, and prior art.
