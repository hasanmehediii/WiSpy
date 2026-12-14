"""Build both ESP32 roles from an ESP-IDF shell and package verified flash segments."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys


APP = Path(__file__).resolve().parent
ROLES = ("receiver", "transmitter")


def package_build(build, release, role):
    args = json.loads((build / "flasher_args.json").read_text(encoding="utf-8"))
    description = json.loads((build / "project_description.json").read_text(encoding="utf-8"))
    if description["target"] != "esp32" or description["project_name"] != f"wispy_{role}":
        raise ValueError(f"Unexpected firmware target or role in {build}.")
    segments = []
    source_files = sorted(args["flash_files"].items(), key=lambda segment: int(segment[0], 0))
    if not source_files:
        raise ValueError(f"No flash segments in {build}.")
    release.mkdir(parents=True, exist_ok=True)
    for offset, relative in source_files:
        source = (build / relative).resolve()
        if not source.is_relative_to(build.resolve()):
            raise ValueError(f"External flash segment in {build}.")
        name = Path(relative).name
        with source.open("rb") as stream:
            digest = hashlib.file_digest(stream, "sha256").hexdigest()
        shutil.copyfile(source, release / name)
        segments.append({"offset": offset, "file": name, "sha256": digest})
    manifest = {"role": role, "chip": "esp32", "firmware_version": description["project_version"],
                "flash_mode": args["flash_settings"]["flash_mode"],
                "flash_freq": args["flash_settings"]["flash_freq"], "segments": segments}
    (release / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build-dir", type=Path, default=APP / "workspace" / "firmware")
    parser.add_argument("--release-dir", type=Path, default=APP / "firmware" / "release")
    parser.add_argument("--package-only", action="store_true", help="Package existing ESP-IDF builds")
    args = parser.parse_args()
    build_dir = args.build_dir.resolve()
    if not args.package_only:
        idf = Path(os.environ.get("IDF_PATH", "")) / "tools" / "idf.py"
        if not idf.is_file():
            raise ValueError("Run this build script from an ESP-IDF shell with IDF_PATH set.")
        for role in ROLES:
            subprocess.run([sys.executable, str(idf), "-C", str(APP / "firmware"), "-B", str(build_dir / role),
                            "-D", f"SDKCONFIG={build_dir / ('sdkconfig.' + role)}", "-D", "IDF_TARGET=esp32",
                            "-D", f"WISPY_ROLE={role}", "build"], check=True)
    for role in ROLES:
        package_build(build_dir / role, args.release_dir.resolve() / role, role)
        print(f"Packaged {role} firmware")


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from error
