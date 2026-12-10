"""Stage one explicitly selected X4 Pro binary for the paired reader."""

import argparse
from contextlib import closing
from hashlib import sha256
import os
from pathlib import Path
import re
import sqlite3

from pairing import default_host, local_ip


MAX_BYTES = 6553600  # X4 Pro OTA slot size
BOARD_TAG = re.compile(rb"CROSSPOINT-BOARD-V1:([a-z0-9-]{1,23});")
FILE_NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,123}\.bin")


class FirmwareSlot:
    def __init__(self, pairing_folder):
        self.database = Path(pairing_folder) / "pc-firmware.sqlite3"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS staged (
                slot INTEGER PRIMARY KEY CHECK (slot = 1),
                name TEXT NOT NULL, digest TEXT NOT NULL, image BLOB NOT NULL
            )""")

    def stage(self, path):
        path = Path(path)
        if not FILE_NAME.fullmatch(path.name):
            raise ValueError("Use a plain .bin filename with letters, digits, dots, hyphens or underscores")
        with path.open("rb") as source:
            image = source.read(MAX_BYTES + 1)
        if not 4096 <= len(image) <= MAX_BYTES:
            raise ValueError("Firmware size is outside the X4 Pro app slot limits")
        if image[0] != 0xe9 or image[12:14] != b"\x09\x00" or set(BOARD_TAG.findall(image)) != {b"x4pro"}:
            raise ValueError("Expected a tagged CrossInk X4 Pro firmware image")
        digest = sha256(image).hexdigest()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("REPLACE INTO staged VALUES (1, ?, ?, ?)", (path.name, digest, image))
        return path.name, digest, len(image)

    def current(self):
        # The header and bytes come from the same snapshot, even if someone
        # stages a different build while a download is in flight.
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT name, digest, image FROM staged WHERE slot = 1").fetchone()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("binary", type=Path)
    parser.add_argument("--host", help="PC address in the reader's existing pairing")
    args = parser.parse_args()
    try:
        address = local_ip(args.host or default_host())
        folder = Path(os.environ["LOCALAPPDATA"]) / "CrossInk" / "CodexBridge" / str(address)
        if not (folder / "codex-reader.cfg").is_file():
            raise ValueError("Pair the reader with this PC address before staging firmware")
        name, digest, size = FirmwareSlot(folder).stage(args.binary)
    except (OSError, sqlite3.Error, ValueError) as exc:
        parser.exit(1, f"Firmware was not staged: {exc}\n")
    print(f"Staged {name} ({size:,} bytes)\nSHA-256 {digest}")


if __name__ == "__main__":
    main()
