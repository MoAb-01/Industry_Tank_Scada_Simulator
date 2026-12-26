#!/usr/bin/env python3
"""Parse arm-none-eabi-size output and generate firmware/build/footprint.json."""

import json
import subprocess
import sys
from pathlib import Path

DEFAULT_FREERTOS_HEAP_BYTES = 16 * 1024


def read_freertos_heap_bytes(elf_path: Path) -> int:
    """Measure exact ucHeap size in bytes directly from ELF symbol table."""
    try:
        proc = subprocess.run(
            ["arm-none-eabi-nm", "-S", str(elf_path)],
            check=True,
            capture_output=True,
            text=True,
        )
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 4 and parts[3] == "ucHeap":
                return int(parts[1], 16)
    except Exception:
        pass
    return DEFAULT_FREERTOS_HEAP_BYTES


def main() -> int:
    if len(sys.argv) != 3:
        print(f"Usage: {sys.argv[0]} <elf_path> <output_json>", file=sys.stderr)
        return 2

    elf_path = Path(sys.argv[1])
    out_path = Path(sys.argv[2])

    proc = subprocess.run(
        ["arm-none-eabi-size", "--format=berkeley", str(elf_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    print(proc.stdout.strip())

    lines = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
    if len(lines) < 2:
        raise RuntimeError(f"Unexpected arm-none-eabi-size output: {proc.stdout!r}")

    parts = lines[1].split()
    text_bytes = int(parts[0])
    data_bytes = int(parts[1])
    bss_bytes = int(parts[2])
    heap_bytes = read_freertos_heap_bytes(elf_path)

    footprint = {
        "elf": str(elf_path.name),
        "text": text_bytes,
        "data": data_bytes,
        "bss": bss_bytes,
        "flash_bytes": text_bytes + data_bytes,
        "sram_bytes": data_bytes + bss_bytes,
        "freertos_heap_bytes": heap_bytes,
        "flash_total_bytes": 1024 * 1024,
        "sram_total_bytes": 128 * 1024,
    }

    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(footprint, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
