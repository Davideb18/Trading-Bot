"""Derived, read-only minute arrays; original market-data files stay untouched."""
from __future__ import annotations

import hashlib
import json
import os
import time
import uuid
from pathlib import Path

import numpy as np


def _replace_atomic(src: Path, dst: Path) -> None:
    for attempt in range(5):
        try:
            src.replace(dst)
            return
        except PermissionError:
            if attempt == 4:
                raise
            time.sleep(0.1 * (attempt + 1))


class DetailArrayCache:
    def __init__(self, root, revision):
        self.root = Path(root) / revision
        self.root.mkdir(parents=True, exist_ok=True)

    def paths(self, key):
        token = hashlib.sha256(json.dumps(key, sort_keys=True, default=str).encode()).hexdigest()
        return tuple(self.root / (token + suffix) for suffix in (".timestamps.npy", ".ohlc.npy", ".complete"))

    def load(self, key):
        timestamps, ohlc, complete = self.paths(key)
        if not complete.exists():
            return None
        return np.load(timestamps, mmap_mode="r", allow_pickle=False), np.load(ohlc, mmap_mode="r", allow_pickle=False)

    def save(self, key, entry):
        timestamps, ohlc, complete = self.paths(key)
        if complete.exists():
            loaded = self.load(key)
            if loaded is not None:
                return loaded
        uniq = f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp"
        for path, array in zip((timestamps, ohlc), entry):
            if complete.exists():
                loaded = self.load(key)
                if loaded is not None:
                    return loaded
            temporary = path.with_name(path.name + uniq)
            try:
                with temporary.open("wb") as stream:
                    np.save(stream, array, allow_pickle=False)
                try:
                    _replace_atomic(temporary, path)
                except PermissionError:
                    # On Windows, another worker may already have mapped `path` after publishing `.complete`.
                    if complete.exists() and path.exists():
                        loaded = self.load(key)
                        if loaded is not None:
                            return loaded
                    raise
            finally:
                temporary.unlink(missing_ok=True)
        # Publish only after both exact arrays are fully written.
        temporary = complete.with_name(complete.name + uniq)
        try:
            temporary.write_text(
                "Normalized by Freqtrade; includes its existing missing-bar treatment.\n",
                encoding="utf-8",
            )
            try:
                _replace_atomic(temporary, complete)
            except PermissionError:
                if not complete.exists():
                    raise
        finally:
            temporary.unlink(missing_ok=True)
        return self.load(key)
