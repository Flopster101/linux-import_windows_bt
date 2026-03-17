#!/usr/bin/env python3

from __future__ import annotations

import argparse
import configparser
import dataclasses
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path


MAC_RE = re.compile(r"^[0-9A-Fa-f]{12}$")
UUID_RE = re.compile(r"^[0-9A-Fa-f-]{4,36}$")
USE_COLOR = sys.stdout.isatty() and os.environ.get("TERM") not in {None, "dumb"} and "NO_COLOR" not in os.environ


class ImportErrorWithHint(RuntimeError):
    pass


@dataclasses.dataclass
class ClassicDevice:
    adapter: str
    device: str
    link_key: str
    name: str | None = None
    short_name: str | None = None
    class_of_device: int | None = None
    appearance: int | None = None
    services: tuple[str, ...] = ()
    service_records: dict[str, str] = dataclasses.field(default_factory=dict)
    vendor_source: int | None = None
    vendor_id: int | None = None
    product_id: int | None = None
    version: int | None = None


@dataclasses.dataclass
class LEDevice:
    adapter: str
    device: str
    ltk: str
    ediv: int
    rand: int
    enc_size: int
    irk: str | None = None
    csrk: str | None = None
    authenticated: int = 0
    name: str | None = None
    short_name: str | None = None
    class_of_device: int | None = None
    appearance: int | None = None
    services: tuple[str, ...] = ()
    service_records: dict[str, str] = dataclasses.field(default_factory=dict)
    vendor_source: int | None = None
    vendor_id: int | None = None
    product_id: int | None = None
    version: int | None = None


@dataclasses.dataclass(frozen=True)
class AdapterDescriptor:
    label: str | None = None
    identifier: str | None = None


PROFILE_PRESETS: dict[str, dict[str, object]] = {
    "headphones": {
        "label": "Headphones / headset",
        "class_of_device": 0x240418,
        "services": (
            "00001108-0000-1000-8000-00805f9b34fb",
            "0000110b-0000-1000-8000-00805f9b34fb",
            "0000110c-0000-1000-8000-00805f9b34fb",
            "0000110e-0000-1000-8000-00805f9b34fb",
            "0000111e-0000-1000-8000-00805f9b34fb",
            "00001131-0000-1000-8000-00805f9b34fb",
        ),
    },
    "speaker": {
        "label": "Speaker",
        "class_of_device": 0x240414,
        "services": (
            "0000110b-0000-1000-8000-00805f9b34fb",
            "0000110e-0000-1000-8000-00805f9b34fb",
        ),
    },
    "keyboard": {
        "label": "Keyboard",
        "class_of_device": 0x000540,
        "appearance": 0x03C1,
        "services": ("00001812-0000-1000-8000-00805f9b34fb",),
    },
    "mouse": {
        "label": "Mouse",
        "class_of_device": 0x000580,
        "appearance": 0x03C2,
        "services": ("00001812-0000-1000-8000-00805f9b34fb",),
    },
    "gamepad": {
        "label": "Gamepad / controller",
        "class_of_device": 0x000508,
        "appearance": 0x03C4,
        "services": ("00001812-0000-1000-8000-00805f9b34fb",),
    },
}


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=(
            "Import Bluetooth pairing keys from a mounted Windows install into "
            "BlueZ. Missing required arguments are requested through an "
            "interactive CLI prompt."
        )
    )
    parser.add_argument("--adapter-mac", help="Bluetooth adapter MAC address")
    parser.add_argument("--device-mac", help="Remote device MAC address")
    parser.add_argument(
        "--windows-mount",
        help="Mounted Windows root, for example /mnt/windows",
    )
    parser.add_argument(
        "--output-root",
        default="/var/lib/bluetooth",
        help="BlueZ storage root (default: /var/lib/bluetooth)",
    )
    parser.add_argument(
        "--device-name",
        help="Optional device name to store in the BlueZ info file",
    )
    parser.add_argument(
        "--device-profile",
        choices=sorted(PROFILE_PRESETS),
        help="Fallback device profile to improve icon/classification metadata",
    )
    parser.add_argument(
        "--no-restart",
        action="store_true",
        help="Do not restart bluetooth.service after writing files",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the resolved import plan without writing files",
    )
    return parser.parse_args()


def main() -> int:
    args = parse_args()
    try:
        if is_interactive_prompt(args):
            print(format_heading("Windows Bluetooth Key Import"))
        windows_mount = Path(
            prompt_if_missing(
                args.windows_mount,
                "Windows mount directory",
                choose_directory_prompt,
            )
        ).expanduser()
        system_hive = resolve_system_hive(windows_mount)

        control_set, devices = load_windows_devices(system_hive)
        adapter = normalize_mac(
            prompt_if_missing(
                args.adapter_mac,
                "Bluetooth adapter MAC address",
                lambda _: choose_adapter(devices),
            )
        )
        adapter_devices = devices.get(adapter)
        if not adapter_devices:
            raise ImportErrorWithHint(
                f"No Windows Bluetooth keys were found for adapter "
                f"{format_mac(adapter)} in {control_set}."
            )

        device = normalize_mac(
            prompt_if_missing(
                args.device_mac,
                "Remote device MAC address",
                lambda _: choose_device(adapter, adapter_devices),
            )
        )
        selected = select_device(adapter_devices, adapter, device)
        selected = apply_metadata_fallback(selected, args.device_profile)
        output_root = Path(args.output_root).expanduser()

        if args.dry_run:
            describe_plan(output_root, selected)
            return 0

        write_bluez_files(
            output_root=output_root,
            selected=selected,
            device_name=args.device_name,
        )
        restart_status = maybe_restart_bluetooth(output_root, args.no_restart)
        print_success_summary(output_root, selected, restart_status)
    except ImportErrorWithHint as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("error: cancelled", file=sys.stderr)
        return 130
    return 0


def prompt_if_missing(
    value: str | None,
    label: str,
    chooser: callable,
) -> str:
    if value:
        return value
    chosen = chooser(label)
    if not chosen:
        raise ImportErrorWithHint(f"Missing required value: {label}.")
    return chosen


def choose_directory_prompt(title: str) -> str:
    return input(f"{format_prompt(title)} ").strip()


def choose_adapter(devices: dict[str, dict[str, object]]) -> str:
    adapters = sorted(adapter for adapter, entries in devices.items() if entries)
    if not adapters:
        raise ImportErrorWithHint("No Bluetooth adapters were found in the Windows SYSTEM hive.")
    adapter_descriptors = get_local_adapter_descriptors()
    options = []
    for adapter in adapters:
        count = len(devices[adapter])
        suffix = "device" if count == 1 else "devices"
        adapter_label = format_mac(adapter)
        descriptor = adapter_descriptors.get(adapter)
        if descriptor and descriptor.label:
            adapter_label = descriptor.label
            if descriptor.identifier:
                adapter_label = f"{adapter_label} ({descriptor.identifier})"
            adapter_label = f"{adapter_label} [{format_mac(adapter)}]"
        options.append((f"{adapter_label}  {count} {suffix}", format_mac(adapter)))
    selection = choose_from_list("Select Bluetooth adapter", options)
    return selection


def choose_device(adapter: str, adapter_devices: dict[str, object]) -> str:
    entries = sorted(adapter_devices)
    if not entries:
        raise ImportErrorWithHint(
            f"No Bluetooth devices were found for adapter {format_mac(adapter)}."
        )
    options = []
    for device in entries:
        selected = adapter_devices[device]
        options.append((format_device_label(selected), format_mac(device)))
    return choose_from_list(
        f"Select device for adapter {format_mac(adapter)}",
        options,
    )


def choose_from_list(title: str, options: list[tuple[str, str]]) -> str:
    if len(options) == 1:
        return options[0][1]
    print(format_section(title))
    for index, (label, _) in enumerate(options, start=1):
        print(f" {format_index(index)} {label}")
    answer = input(format_choice_prompt(len(options))).strip()
    if answer.isdigit():
        index = int(answer)
        if 1 <= index <= len(options):
            return options[index - 1][1]
    return answer


def format_device_label(selected: object) -> str:
    label = format_mac(selected.device)
    if getattr(selected, "name", None):
        return f"{selected.name} [{label}]"
    return label


def is_interactive_prompt(args: argparse.Namespace) -> bool:
    return sys.stdin.isatty() and any(
        value is None for value in (args.windows_mount, args.adapter_mac, args.device_mac)
    )


def format_heading(text: str) -> str:
    line = "=" * len(text)
    return f"{color(line, '1;36')}\n{color(text, '1;36')}\n{color(line, '1;36')}"


def format_section(text: str) -> str:
    return color(f"\n{text}", "1;34")


def format_prompt(text: str) -> str:
    return color(f"{text}:", "1;33")


def format_choice_prompt(option_count: int) -> str:
    return color(f"Choice [1-{option_count} or value]:", "1;33") + " "


def format_index(value: int) -> str:
    return color(f"{value}.", "1;32")


def color(text: str, code: str) -> str:
    if not USE_COLOR:
        return text
    return f"\033[{code}m{text}\033[0m"


def resolve_system_hive(windows_mount: Path) -> Path:
    candidates = [
        windows_mount / "Windows" / "System32" / "config" / "SYSTEM",
        windows_mount / "windows" / "System32" / "config" / "SYSTEM",
        windows_mount / "WINDOWS" / "system32" / "config" / "SYSTEM",
    ]
    for candidate in candidates:
        if candidate.exists():
            return candidate
    raise ImportErrorWithHint(
        f"Could not find a Windows SYSTEM hive below {windows_mount}."
    )


def load_windows_devices(system_hive: Path) -> tuple[str, dict[str, dict[str, object]]]:
    with tempfile.TemporaryDirectory(prefix="winbt-") as tmpdir:
        tmpdir_path = Path(tmpdir)
        select_export = tmpdir_path / "select.reg"
        export_reged(system_hive, "Select", select_export)
        control_set = detect_control_set(parse_reg_file(select_export))

        keys_export = tmpdir_path / "keys.reg"
        export_reged(
            system_hive,
            rf"{control_set}\Services\BTHPORT\Parameters\Keys",
            keys_export,
        )
        device_meta_export = tmpdir_path / "devices.reg"
        export_reged_optional(
            system_hive,
            rf"{control_set}\Services\BTHPORT\Parameters\Devices",
            device_meta_export,
        )
        key_sections = parse_reg_file(keys_export)
        device_sections = parse_reg_file(device_meta_export) if device_meta_export.exists() else {}
    root_metadata, adapter_metadata = collect_device_metadata(control_set, device_sections)
    return control_set, collect_devices(control_set, key_sections, root_metadata, adapter_metadata)


def export_reged(system_hive: Path, key: str, destination: Path) -> None:
    commands = [
        ["reged", "-x", str(system_hive), "HKEY_LOCAL_MACHINE", key, str(destination)],
        ["reged", "-x", str(system_hive), "\\" + key, str(destination)],
    ]
    errors: list[str] = []
    for command in commands:
        completed = subprocess.run(
            command,
            check=False,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
        )
        if completed.returncode == 0 and destination.exists():
            return
        errors.append(completed.stderr.strip())
    raise ImportErrorWithHint(
        "reged failed to export the Windows registry. Install chntpw/reged "
        "and make sure the Windows partition is mounted readably.\n"
        + "\n".join(error for error in errors if error)
    )


def export_reged_optional(system_hive: Path, key: str, destination: Path) -> None:
    try:
        export_reged(system_hive, key, destination)
    except ImportErrorWithHint:
        return


def parse_reg_file(path: Path) -> dict[str, dict[str, str]]:
    sections: dict[str, dict[str, str]] = {}
    current_section: str | None = None
    logical_lines = unfold_reg_lines(path.read_text(encoding="utf-8", errors="replace").splitlines())

    for raw_line in logical_lines:
        line = raw_line.strip()
        if not line or line.startswith(";") or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            current_section = line[1:-1]
            sections.setdefault(current_section, {})
            continue
        if current_section is None or "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip().strip('"')
        sections[current_section][key] = value.strip()
    return sections


def unfold_reg_lines(lines: list[str]) -> list[str]:
    logical_lines: list[str] = []
    buffer = ""
    for line in lines:
        if buffer:
            buffer += line.lstrip()
        else:
            buffer = line
        if buffer.endswith("\\"):
            buffer = buffer[:-1]
            continue
        logical_lines.append(buffer)
        buffer = ""
    if buffer:
        logical_lines.append(buffer)
    return logical_lines


def detect_control_set(sections: dict[str, dict[str, str]]) -> str:
    for name, values in sections.items():
        if name.endswith("\\Select") or name == "Select":
            current = values.get("Current") or values.get('"Current"')
            if current:
                return f"ControlSet{decode_int(current):03d}"
    return "ControlSet001"


def collect_devices(
    control_set: str,
    sections: dict[str, dict[str, str]],
    root_metadata: dict[str, dict[str, object]] | None = None,
    adapter_metadata: dict[tuple[str, str], dict[str, object]] | None = None,
) -> dict[str, dict[str, object]]:
    prefix = rf"HKEY_LOCAL_MACHINE\{control_set}\Services\BTHPORT\Parameters\Keys"
    devices: dict[str, dict[str, object]] = {}
    root_metadata = root_metadata or {}
    adapter_metadata = adapter_metadata or {}

    for section_name, values in sections.items():
        normalized = section_name.rstrip("\\")
        if not normalized.startswith(prefix):
            continue
        suffix = normalized[len(prefix):].strip("\\")
        parts = [part for part in suffix.split("\\") if part]
        if len(parts) == 1 and MAC_RE.fullmatch(parts[0]):
            adapter = parts[0].lower()
            adapter_devices = devices.setdefault(adapter, {})
            for device, raw_value in values.items():
                device_key = device.strip('"').lower()
                if MAC_RE.fullmatch(device_key):
                    metadata = merge_device_metadata(
                        root_metadata.get(device_key),
                        adapter_metadata.get((adapter, device_key)),
                    )
                    adapter_devices[device_key] = ClassicDevice(
                        adapter=adapter,
                        device=device_key,
                        link_key=decode_bytes(raw_value).hex().upper(),
                        **metadata,
                    )
        elif len(parts) == 2 and all(MAC_RE.fullmatch(part) for part in parts):
            adapter, device = parts[0].lower(), parts[1].lower()
            ltk_raw = values.get("LTK")
            if not ltk_raw:
                continue
            adapter_devices = devices.setdefault(adapter, {})
            metadata = merge_device_metadata(
                root_metadata.get(device),
                adapter_metadata.get((adapter, device)),
            )
            adapter_devices[device] = LEDevice(
                adapter=adapter,
                device=device,
                ltk=decode_bytes(ltk_raw).hex().upper(),
                ediv=decode_int(values["EDIV"]),
                rand=decode_int(values["ERand"]),
                enc_size=decode_int(values.get("KeyLength", "dword:00000010")),
                irk=decode_optional_bytes(values.get("IRK")),
                csrk=decode_optional_bytes(values.get("CSRK")),
                authenticated=decode_int(values.get("AuthReq", "dword:00000000")) & 1,
                **metadata,
            )
    return devices


def collect_device_metadata(
    control_set: str,
    sections: dict[str, dict[str, str]],
) -> tuple[dict[str, dict[str, object]], dict[tuple[str, str], dict[str, object]]]:
    prefix = rf"HKEY_LOCAL_MACHINE\{control_set}\Services\BTHPORT\Parameters\Devices"
    root_metadata: dict[str, dict[str, object]] = {}
    adapter_metadata: dict[tuple[str, str], dict[str, object]] = {}
    for section_name, values in sections.items():
        normalized = section_name.rstrip("\\")
        if not normalized.startswith(prefix):
            continue
        suffix = normalized[len(prefix):].strip("\\")
        parts = [part for part in suffix.split("\\") if part]
        if not parts or not MAC_RE.fullmatch(parts[0]):
            continue
        device = parts[0].lower()
        if len(parts) == 1:
            metadata = root_metadata.setdefault(device, {})
            merge_metadata_in_place(metadata, extract_root_metadata(values))
        elif len(parts) == 2 and parts[1] in {"CachedServices", "DynamicCachedServices"}:
            metadata = root_metadata.setdefault(device, {})
            records = metadata.setdefault("service_records", {})
            for handle, raw_value in values.items():
                if re.fullmatch(r"[0-9A-Fa-f]{8}", handle):
                    records[f"0x{handle.lower()}"] = decode_bytes(raw_value).hex().upper()
        elif len(parts) >= 2 and parts[1].startswith("ServicesFor"):
            adapter = parts[1][len("ServicesFor"):].lower()
            if not MAC_RE.fullmatch(adapter):
                continue
            metadata = adapter_metadata.setdefault((adapter, device), {})
            if len(parts) >= 3 and UUID_RE.fullmatch(parts[2].strip("{}")):
                services = metadata.setdefault("services", set())
                services.add(normalize_uuid(parts[2]))
    return root_metadata, adapter_metadata


def merge_metadata_in_place(target: dict[str, object], update: dict[str, object]) -> None:
    for key, value in update.items():
        if value in (None, "", (), []):
            continue
        if key == "services":
            merged = set(target.get("services", ()))
            merged.update(value)
            target["services"] = merged
        elif key == "service_records":
            records = dict(target.get("service_records", {}))
            records.update(value)
            target["service_records"] = records
        else:
            target[key] = value


def merge_device_metadata(
    root_metadata: dict[str, object] | None,
    adapter_metadata: dict[str, object] | None,
) -> dict[str, object]:
    merged: dict[str, object] = {}
    merge_metadata_in_place(merged, root_metadata or {})
    merge_metadata_in_place(merged, adapter_metadata or {})
    services = merged.get("services")
    if isinstance(services, set):
        merged["services"] = tuple(sorted(services))
    elif isinstance(services, list):
        merged["services"] = tuple(sorted(set(services)))
    return merged


def extract_root_metadata(values: dict[str, str]) -> dict[str, object]:
    metadata: dict[str, object] = {}
    name = decode_registry_string_value(values, "Name", "FriendlyName")
    short_name = None
    class_of_device = decode_int_if_present(values.get("COD"))
    fingerprint_class = parse_fingerprint_class(values.get("FingerprintString"))
    if fingerprint_class and (not class_of_device or class_of_device < 0x1000):
        class_of_device = fingerprint_class

    eir = parse_eir(decode_optional_bytes_to_bytes(values.get("EirData")))
    if not name:
        name = eir.get("name")
    short_name = eir.get("short_name")
    appearance = decode_int_if_present(values.get("Appearance"))
    if appearance is None:
        appearance = eir.get("appearance")

    services = set(eir.get("services", ()))

    if name:
        metadata["name"] = name
    if short_name:
        metadata["short_name"] = short_name
    if class_of_device is not None:
        metadata["class_of_device"] = class_of_device
    if appearance is not None:
        metadata["appearance"] = appearance
    if services:
        metadata["services"] = services

    vendor_source = decode_int_if_present(values.get("VIDType"))
    vendor_id = decode_int_if_present(values.get("VID"))
    product_id = decode_int_if_present(values.get("PID"))
    version = decode_int_if_present(values.get("Version"))
    if vendor_source is not None:
        metadata["vendor_source"] = vendor_source
    if vendor_id is not None:
        metadata["vendor_id"] = vendor_id
    if product_id is not None:
        metadata["product_id"] = product_id
    if version is not None:
        metadata["version"] = version
    return metadata


def decode_registry_string_value(values: dict[str, str], *keys: str) -> str | None:
    for key in keys:
        raw_value = values.get(key)
        if not raw_value:
            continue
        decoded = decode_registry_string(raw_value)
        if decoded and decoded != "\x00":
            return decoded
    return None


def decode_optional_bytes_to_bytes(value: str | None) -> bytes | None:
    if not value:
        return None
    return decode_bytes(value)


def decode_int_if_present(value: str | None) -> int | None:
    if value is None:
        return None
    return decode_int(value)


def parse_fingerprint_class(value: str | None) -> int | None:
    if not value:
        return None
    decoded = decode_registry_string(value)
    if not decoded.startswith("Fingerprint:"):
        return None
    parts = decoded.split(";")
    if len(parts) < 5:
        return None
    try:
        return int(parts[4], 16)
    except ValueError:
        return None


def parse_eir(data: bytes | None) -> dict[str, object]:
    result: dict[str, object] = {"services": []}
    if not data:
        return result

    cursor = 0
    services: set[str] = set()
    while cursor < len(data):
        length = data[cursor]
        cursor += 1
        if length == 0 or cursor + length > len(data) + 1:
            break
        field = data[cursor:cursor + length]
        cursor += length
        if not field:
            continue
        ad_type = field[0]
        payload = field[1:]
        if ad_type == 0x08 and payload:
            result["short_name"] = payload.decode("utf-8", errors="replace").rstrip("\x00")
        elif ad_type == 0x09 and payload:
            result["name"] = payload.decode("utf-8", errors="replace").rstrip("\x00")
        elif ad_type == 0x19 and len(payload) >= 2:
            result["appearance"] = int.from_bytes(payload[:2], byteorder="little")
        elif ad_type in {0x02, 0x03}:
            services.update(parse_uuid16_list(payload))
        elif ad_type in {0x04, 0x05}:
            services.update(parse_uuid32_list(payload))
        elif ad_type in {0x06, 0x07}:
            services.update(parse_uuid128_list(payload))
    if services:
        result["services"] = sorted(services)
    return result


def parse_uuid16_list(payload: bytes) -> list[str]:
    uuids = []
    for offset in range(0, len(payload) - 1, 2):
        uuid16 = int.from_bytes(payload[offset:offset + 2], byteorder="little")
        uuids.append(normalize_uuid(f"{uuid16:04x}"))
    return uuids


def parse_uuid32_list(payload: bytes) -> list[str]:
    uuids = []
    for offset in range(0, len(payload) - 3, 4):
        uuid32 = int.from_bytes(payload[offset:offset + 4], byteorder="little")
        uuids.append(normalize_uuid(f"{uuid32:08x}"))
    return uuids


def parse_uuid128_list(payload: bytes) -> list[str]:
    uuids = []
    for offset in range(0, len(payload) - 15, 16):
        raw = payload[offset:offset + 16]
        little = bytes(raw)
        uuid = (
            f"{little[15]:02x}{little[14]:02x}{little[13]:02x}{little[12]:02x}-"
            f"{little[11]:02x}{little[10]:02x}-"
            f"{little[9]:02x}{little[8]:02x}-"
            f"{little[7]:02x}{little[6]:02x}-"
            f"{little[5]:02x}{little[4]:02x}{little[3]:02x}{little[2]:02x}{little[1]:02x}{little[0]:02x}"
        )
        uuids.append(normalize_uuid(uuid))
    return uuids


def normalize_uuid(value: str) -> str:
    normalized = value.strip().strip("{}").lower()
    if re.fullmatch(r"[0-9a-f]{4}", normalized):
        return f"0000{normalized}-0000-1000-8000-00805f9b34fb"
    if re.fullmatch(r"[0-9a-f]{8}", normalized):
        return f"{normalized}-0000-1000-8000-00805f9b34fb"
    if re.fullmatch(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", normalized):
        return normalized
    raise ImportErrorWithHint(f"Unsupported UUID format: {value}")


def decode_optional_bytes(value: str | None) -> str | None:
    if not value:
        return None
    return decode_bytes(value).hex().upper()


def decode_registry_string(raw_value: str) -> str:
    value = raw_value.strip()
    if value.startswith('"') and value.endswith('"'):
        return value[1:-1]
    data = decode_bytes(value)
    if looks_like_utf16(data, little_endian=True):
        try:
            decoded = data.decode("utf-16-le").rstrip("\x00").strip()
            if decoded:
                return decoded
        except UnicodeDecodeError:
            pass
    if looks_like_utf16(data, little_endian=False):
        try:
            decoded = data.decode("utf-16-be").rstrip("\x00").strip()
            if decoded:
                return decoded
        except UnicodeDecodeError:
            pass
    for encoding in ("utf-8", "latin-1"):
        try:
            decoded = data.decode(encoding).rstrip("\x00").strip()
        except UnicodeDecodeError:
            continue
        if decoded:
            return decoded
    return ""


def looks_like_utf16(data: bytes, little_endian: bool) -> bool:
    if len(data) < 4 or len(data) % 2:
        return False
    zero_positions = data[1::2] if little_endian else data[0::2]
    zero_count = sum(byte == 0 for byte in zero_positions)
    return zero_count >= max(1, len(zero_positions) // 2)


def decode_bytes(raw_value: str) -> bytes:
    if ":" not in raw_value:
        raise ImportErrorWithHint(f"Unsupported registry byte value: {raw_value}")
    kind, data = raw_value.split(":", 1)
    if not kind.startswith("hex"):
        raise ImportErrorWithHint(f"Unsupported registry byte value: {raw_value}")
    items = [chunk.strip() for chunk in data.split(",") if chunk.strip()]
    return bytes(int(item, 16) for item in items)


def decode_int(raw_value: str) -> int:
    value = raw_value.strip()
    if value.startswith("dword:"):
        return int(value.split(":", 1)[1], 16)
    if value.startswith("hex"):
        return int.from_bytes(decode_bytes(value), byteorder="little")
    if value.startswith('"') and value.endswith('"'):
        return int(value[1:-1], 0)
    return int(value, 0)


def select_device(adapter_devices: dict[str, object], adapter: str, device: str) -> object:
    selected = adapter_devices.get(device)
    if not selected:
        raise ImportErrorWithHint(
            f"Windows does not contain pairing data for device {format_mac(device)} "
            f"on adapter {format_mac(adapter)}."
        )
    return selected


def describe_plan(output_root: Path, selected: object) -> None:
    info_path = bluez_info_path(output_root, selected.adapter, selected.device)
    kind = "BLE" if isinstance(selected, LEDevice) else "classic"
    print(f"adapter: {format_mac(selected.adapter)}")
    print(f"device: {format_device_label(selected)}")
    print(f"type: {kind}")
    if getattr(selected, "class_of_device", None) is not None:
        print(f"class: 0x{selected.class_of_device:06x}")
    if getattr(selected, "appearance", None) is not None:
        print(f"appearance: 0x{selected.appearance:04x}")
    if getattr(selected, "services", ()):
        print(f"services: {len(selected.services)}")
    print(f"info path: {info_path}")


def write_bluez_files(output_root: Path, selected: object, device_name: str | None) -> None:
    adapter_dir = output_root / format_mac(selected.adapter)
    device_dir = adapter_dir / format_mac(selected.device)
    info_path = device_dir / "info"

    if output_root == Path("/var/lib/bluetooth") and os.geteuid() != 0:
        raise ImportErrorWithHint(
            "Writing to /var/lib/bluetooth requires root. Re-run with sudo or "
            "use --output-root for a dry write to another directory."
        )

    replace_existing_device(adapter_dir, selected)
    device_dir.mkdir(parents=True, exist_ok=True)
    config = load_existing_info(info_path)
    populate_general(config, selected, device_name)
    if isinstance(selected, ClassicDevice):
        populate_classic(config, selected)
    else:
        populate_le(config, selected)

    if info_path.exists():
        backup_path = info_path.with_suffix(".bak")
        shutil.copy2(info_path, backup_path)
    atomic_write_config(config, info_path)
    write_cache_file(adapter_dir, selected, device_name)


def load_existing_info(path: Path) -> configparser.ConfigParser:
    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    if path.exists():
        config.read(path, encoding="utf-8")
    return config


def replace_existing_device(adapter_dir: Path, selected: object) -> None:
    device_dir = adapter_dir / format_mac(selected.device)
    cache_path = adapter_dir / "cache" / format_mac(selected.device)
    timestamp = time.strftime("%Y%m%d-%H%M%S")

    if device_dir.exists():
        backup_dir = unique_backup_path(device_dir, timestamp)
        shutil.move(str(device_dir), str(backup_dir))

    if cache_path.exists():
        cache_backup = unique_backup_path(cache_path, timestamp)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(cache_path), str(cache_backup))


def unique_backup_path(path: Path, timestamp: str) -> Path:
    candidate = path.with_name(f"{path.name}.bak.{timestamp}")
    counter = 1
    while candidate.exists():
        candidate = path.with_name(f"{path.name}.bak.{timestamp}.{counter}")
        counter += 1
    return candidate


def populate_general(
    config: configparser.ConfigParser,
    selected: object,
    device_name: str | None,
) -> None:
    if not config.has_section("General"):
        config.add_section("General")
    general = config["General"]
    resolved_name = device_name or getattr(selected, "name", None)
    if device_name:
        general["Name"] = device_name
    elif "Name" not in general:
        general["Name"] = resolved_name or f"Imported {format_mac(selected.device)}"
    if resolved_name and "Alias" not in general:
        general["Alias"] = resolved_name
    if "Trusted" not in general:
        general["Trusted"] = "true"
    if "Blocked" not in general:
        general["Blocked"] = "false"
    if "WakeAllowed" not in general:
        general["WakeAllowed"] = "true"
    if "Services" not in general:
        general["Services"] = ""
    if getattr(selected, "services", ()):
        general["Services"] = ";".join(selected.services) + ";"
    if getattr(selected, "class_of_device", None) is not None:
        general["Class"] = f"0x{selected.class_of_device:06x}"
    elif isinstance(selected, ClassicDevice) and "Class" not in general:
        general["Class"] = "0x000000"
    if getattr(selected, "appearance", None) is not None:
        general["Appearance"] = f"0x{selected.appearance:04x}"
    elif not isinstance(selected, ClassicDevice) and "Appearance" not in general:
        general["Appearance"] = "0x0000"
    if isinstance(selected, ClassicDevice):
        general["SupportedTechnologies"] = ensure_supported_tech(
            general.get("SupportedTechnologies"),
            "BR/EDR",
        )
    else:
        if "AddressType" not in general:
            general["AddressType"] = infer_address_type(selected.device)
        general["SupportedTechnologies"] = ensure_supported_tech(
            general.get("SupportedTechnologies"),
            "LE",
        )
    populate_device_id(config, selected)


def ensure_supported_tech(existing: str | None, required: str) -> str:
    values = [item for item in (existing or "").split(";") if item]
    if required not in values:
        values.append(required)
    return ";".join(values) + ";"


def infer_address_type(device_mac: str) -> str:
    first_octet = int(device_mac[:2], 16)
    return "static" if (first_octet & 0xC0) == 0xC0 else "public"


def populate_classic(config: configparser.ConfigParser, selected: ClassicDevice) -> None:
    config.remove_section("LongTermKey")
    config.remove_section("IdentityResolvingKey")
    config.remove_section("LocalSignatureKey")
    if not config.has_section("LinkKey"):
        config.add_section("LinkKey")
    section = config["LinkKey"]
    section["Key"] = selected.link_key
    section.setdefault("Type", "4")
    section.setdefault("PINLength", "0")


def populate_le(config: configparser.ConfigParser, selected: LEDevice) -> None:
    config.remove_section("LinkKey")
    if not config.has_section("LongTermKey"):
        config.add_section("LongTermKey")
    ltk = config["LongTermKey"]
    ltk["Key"] = selected.ltk
    ltk["Authenticated"] = str(selected.authenticated)
    ltk["EncSize"] = str(selected.enc_size)
    ltk["EDiv"] = str(selected.ediv)
    ltk["Rand"] = str(selected.rand)

    if selected.irk:
        if not config.has_section("IdentityResolvingKey"):
            config.add_section("IdentityResolvingKey")
        config["IdentityResolvingKey"]["Key"] = selected.irk
    else:
        config.remove_section("IdentityResolvingKey")

    if selected.csrk:
        if not config.has_section("LocalSignatureKey"):
            config.add_section("LocalSignatureKey")
        csrk = config["LocalSignatureKey"]
        csrk["Key"] = selected.csrk
        csrk.setdefault("Counter", "0")
        csrk["Authenticated"] = str(selected.authenticated)
    else:
        config.remove_section("LocalSignatureKey")


def populate_device_id(config: configparser.ConfigParser, selected: object) -> None:
    fields = (
        getattr(selected, "vendor_source", None),
        getattr(selected, "vendor_id", None),
        getattr(selected, "product_id", None),
        getattr(selected, "version", None),
    )
    if any(value is not None for value in fields):
        if not config.has_section("DeviceID"):
            config.add_section("DeviceID")
        device_id = config["DeviceID"]
        if selected.vendor_source is not None:
            device_id["Source"] = str(selected.vendor_source)
        if selected.vendor_id is not None:
            device_id["Vendor"] = str(selected.vendor_id)
        if selected.product_id is not None:
            device_id["Product"] = str(selected.product_id)
        if selected.version is not None:
            device_id["Version"] = str(selected.version)
    else:
        config.remove_section("DeviceID")


def atomic_write_config(config: configparser.ConfigParser, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=destination.parent,
        delete=False,
    ) as handle:
        config.write(handle, space_around_delimiters=False)
        temp_name = handle.name
    os.replace(temp_name, destination)


def write_cache_file(adapter_dir: Path, selected: object, device_name: str | None) -> None:
    cache_path = adapter_dir / "cache" / format_mac(selected.device)
    resolved_name = device_name or getattr(selected, "name", None)
    if not resolved_name and not cache_path.exists():
        return

    config = configparser.ConfigParser(interpolation=None)
    config.optionxform = str
    if cache_path.exists():
        config.read(cache_path, encoding="utf-8")
    if not config.has_section("General"):
        config.add_section("General")
    if resolved_name:
        config["General"]["Name"] = resolved_name
    if getattr(selected, "short_name", None):
        config["General"]["ShortName"] = selected.short_name
    if getattr(selected, "service_records", None):
        if not config.has_section("ServiceRecords"):
            config.add_section("ServiceRecords")
        section = config["ServiceRecords"]
        for handle, record in sorted(selected.service_records.items()):
            section[handle] = record

    if cache_path.exists():
        backup_path = cache_path.with_suffix(".bak")
        shutil.copy2(cache_path, backup_path)
    atomic_write_config(config, cache_path)


def maybe_restart_bluetooth(output_root: Path, skip_restart: bool) -> str:
    if skip_restart:
        return "skipped (--no-restart)"
    if output_root != Path("/var/lib/bluetooth"):
        return f"skipped (output root: {output_root})"
    completed = subprocess.run(
        ["systemctl", "restart", "bluetooth.service"],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    if completed.returncode != 0:
        raise ImportErrorWithHint(
            "The keys were written, but bluetooth.service could not be restarted.\n"
            + completed.stderr.strip()
        )
    return "restarted bluetooth.service"


def print_success_summary(output_root: Path, selected: object, restart_status: str) -> None:
    print(format_section("Import complete"))
    print(f" adapter: {format_mac(selected.adapter)}")
    print(f" device:  {format_device_label(selected)}")
    print(f" info:    {bluez_info_path(output_root, selected.adapter, selected.device)}")
    print(f" service: {restart_status}")


def bluez_info_path(output_root: Path, adapter: str, device: str) -> Path:
    return output_root / format_mac(adapter) / format_mac(device) / "info"


def normalize_mac(value: str) -> str:
    stripped = re.sub(r"[^0-9A-Fa-f]", "", value or "")
    if not MAC_RE.fullmatch(stripped):
        raise ImportErrorWithHint(f"Invalid MAC address: {value}")
    return stripped.lower()


def format_mac(value: str) -> str:
    normalized = normalize_mac(value)
    return ":".join(normalized[index:index + 2] for index in range(0, 12, 2)).upper()


def get_local_adapter_descriptors() -> dict[str, AdapterDescriptor]:
    adapter_descriptors: dict[str, AdapterDescriptor] = {}
    sysfs_root = Path("/sys/class/bluetooth")
    if sysfs_root.exists():
        controllers = sorted(sysfs_root.iterdir())
        unresolved: list[tuple[Path, AdapterDescriptor]] = []
        for controller in controllers:
            try:
                descriptor = describe_adapter_hardware(controller)
                if not descriptor.label and not descriptor.identifier:
                    continue
                address = read_controller_address(controller)
                if address:
                    adapter_descriptors[address] = descriptor
                else:
                    unresolved.append((controller, descriptor))
            except OSError:
                continue
        if unresolved:
            addresses = list_local_adapter_addresses()
            if len(addresses) == len(controllers):
                controller_addresses = {
                    controller: addresses[index]
                    for index, controller in enumerate(controllers)
                }
                for controller, descriptor in unresolved:
                    adapter_descriptors.setdefault(controller_addresses[controller], descriptor)
    return adapter_descriptors


def describe_adapter_hardware(controller: Path) -> AdapterDescriptor:
    device_path = (controller / "device").resolve()
    manufacturer = None
    product = None
    bus_props: dict[str, str] = {}
    for candidate in (device_path, *device_path.parents):
        udev_props = read_udev_properties(candidate)
        if not bus_props and any(
            key in udev_props
            for key in (
                "ID_BUS",
                "ID_VENDOR_ID",
                "ID_MODEL_ID",
                "PCI_ID",
            )
        ):
            bus_props = udev_props
        manufacturer = (
            manufacturer
            or udev_props.get("ID_VENDOR_FROM_DATABASE")
            or udev_props.get("ID_VENDOR")
            or read_first_existing(candidate, "manufacturer")
        )
        product = (
            product
            or udev_props.get("ID_MODEL_FROM_DATABASE")
            or udev_props.get("ID_MODEL")
            or read_first_existing(candidate, "product")
        )
        if manufacturer or product:
            if read_first_existing(candidate, "product") or read_first_existing(candidate, "manufacturer"):
                break
    label_parts = []
    if manufacturer and manufacturer.lower() not in {"linux", "generic"}:
        label_parts.append(manufacturer)
    if product and product not in label_parts:
        label_parts.append(product)
    label = " ".join(label_parts).strip()
    return AdapterDescriptor(
        label=tidy_adapter_label(label) if label else None,
        identifier=describe_bus_identifier(bus_props),
    )


def read_udev_properties(path: Path) -> dict[str, str]:
    completed = subprocess.run(
        ["udevadm", "info", "-q", "property", "-p", str(path)],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if completed.returncode != 0:
        return {}
    properties: dict[str, str] = {}
    for line in completed.stdout.splitlines():
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        properties[key] = value
    return properties


def read_first_existing(path: Path, filename: str) -> str | None:
    candidate = path / filename
    if candidate.exists() and candidate.is_file():
        try:
            value = candidate.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        return value or None
    return None


def describe_bus_identifier(props: dict[str, str]) -> str | None:
    bus = (props.get("ID_BUS") or "").lower()
    vendor_id = (
        props.get("ID_VENDOR_ID")
        or props.get("ID_USB_VENDOR_ID")
    )
    model_id = (
        props.get("ID_MODEL_ID")
        or props.get("ID_USB_MODEL_ID")
    )
    if bus == "usb" and vendor_id and model_id:
        return f"USB {vendor_id.upper()}:{model_id.upper()}"

    pci_id = props.get("PCI_ID")
    if pci_id and ":" in pci_id:
        vendor_id, model_id = pci_id.split(":", 1)
        return f"PCI {vendor_id.upper()}:{model_id.upper()}"

    product = props.get("PRODUCT")
    if product:
        parts = product.split("/")
        if len(parts) >= 2:
            return f"{bus.upper() or 'BUS'} {parts[0].upper()}:{parts[1].upper()}"
    return None


def read_controller_address(controller: Path) -> str | None:
    for candidate in (controller / "address", controller / "public_address"):
        if candidate.exists() and candidate.is_file():
            try:
                return normalize_mac(candidate.read_text(encoding="utf-8", errors="replace").strip())
            except (OSError, ImportErrorWithHint):
                continue
    return None


def list_local_adapter_addresses() -> list[str]:
    completed = subprocess.run(
        ["bluetoothctl", "list"],
        check=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    if completed.returncode != 0:
        return []
    addresses: list[str] = []
    for line in completed.stdout.splitlines():
        match = re.match(r"Controller\s+([0-9A-Fa-f:]{17})\s+.+", line.strip())
        if match:
            addresses.append(normalize_mac(match.group(1)))
    return addresses


def tidy_adapter_label(value: str) -> str:
    cleaned = value.replace("_", " ").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def apply_metadata_fallback(selected: object, profile_name: str | None) -> object:
    if profile_name:
        apply_profile(selected, profile_name)
        return selected
    if not sys.stdin.isatty() or not needs_profile_prompt(selected):
        return selected
    print(
        format_section(
            f"Metadata for {format_device_label(selected)} is incomplete. "
            "Choose a profile to improve the icon and device category."
        )
    )
    options = [(preset["label"], key) for key, preset in PROFILE_PRESETS.items()]
    options.append(("Skip automatic profile", "skip"))
    choice = choose_from_list("Select fallback device profile", options)
    if choice != "skip":
        apply_profile(selected, choice)
    return selected


def needs_profile_prompt(selected: object) -> bool:
    return not any(
        (
            getattr(selected, "class_of_device", None) is not None,
            getattr(selected, "appearance", None) is not None,
            bool(getattr(selected, "services", ())),
            getattr(selected, "vendor_id", None) is not None,
        )
    )


def apply_profile(selected: object, profile_name: str) -> None:
    preset = PROFILE_PRESETS[profile_name]
    if getattr(selected, "class_of_device", None) is None and preset.get("class_of_device") is not None:
        selected.class_of_device = int(preset["class_of_device"])
    if getattr(selected, "appearance", None) is None and preset.get("appearance") is not None:
        selected.appearance = int(preset["appearance"])
    if preset.get("services"):
        selected.services = tuple(sorted(set(selected.services).union(preset["services"])))


if __name__ == "__main__":
    raise SystemExit(main())
