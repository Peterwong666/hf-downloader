#!/usr/bin/env python3
from __future__ import annotations

import sys
from pathlib import Path

PROGRAM_DIR = Path(__file__).resolve().parent
SRC_DIR = PROGRAM_DIR / "src"
if SRC_DIR.is_dir():
    sys.path.insert(0, str(SRC_DIR))

from hf_downloader.simple_downloader import main  # noqa: E402

if __name__ == "__main__":
    raise SystemExit(main(program_dir=PROGRAM_DIR))
