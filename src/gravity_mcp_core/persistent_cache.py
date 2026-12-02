from __future__ import annotations

import hashlib
import json
import logging
import os
from pathlib import Path
import tempfile
import threading
import time
from typing import Any, Optional


logger = logging.getLogger(__name__)


class PersistentTTLCache:
    def __init__(
        self,
        cache_name: str,
        sections: list[str],
        ttl_seconds: int = 60 * 60 * 24,
        max_entries_per_section: int = 128,
        hash_keys: bool = False,
    ) -> None:
        cache_dir = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "gravity-mcp"
        self.path = cache_dir / cache_name
        self.ttl_seconds = ttl_seconds
        self.max_entries_per_section = max_entries_per_section
        self.hash_keys = hash_keys
        self.data: dict[str, dict[str, Any]] = {section: {} for section in sections}
        self._lock = threading.RLock()
        self._load()

    def _entry_valid(self, entry: Optional[dict[str, Any]]) -> bool:
        if not entry:
            return False
        expires_at = entry.get("expires_at", 0)
        return isinstance(expires_at, (int, float)) and expires_at > time.time()

    def _storage_key(self, key: str) -> str:
        if not self.hash_keys:
            return key
        return hashlib.sha256(key.encode("utf-8")).hexdigest()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            loaded = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(loaded, dict):
                return
            with self._lock:
                for section in self.data:
                    value = loaded.get(section, {})
                    self.data[section] = value if isinstance(value, dict) else {}
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            with self._lock:
                self.data = {section: {} for section in self.data}
            logger.warning("Could not load cache %s (%s)", self.path.name, type(exc).__name__)

    def _prune_section(self, section: str) -> None:
        entries = self.data.get(section, {})
        valid_items = [
            (key, value)
            for key, value in entries.items()
            if self._entry_valid(value)
        ]
        valid_items.sort(key=lambda item: item[1].get("expires_at", 0), reverse=True)
        self.data[section] = dict(valid_items[: self.max_entries_per_section])

    def save(self) -> None:
        temp_path: Path | None = None
        try:
            with self._lock:
                self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
                os.chmod(self.path.parent, 0o700)
                for section in self.data:
                    self._prune_section(section)
                payload = json.dumps(self.data, ensure_ascii=True, indent=2)

                fd, raw_temp_path = tempfile.mkstemp(
                    prefix=f".{self.path.name}.",
                    suffix=".tmp",
                    dir=self.path.parent,
                )
                temp_path = Path(raw_temp_path)
                try:
                    os.chmod(temp_path, 0o600)
                    with os.fdopen(fd, "w", encoding="utf-8") as handle:
                        fd = -1
                        handle.write(payload)
                        handle.flush()
                        os.fsync(handle.fileno())
                    os.replace(temp_path, self.path)
                    temp_path = None
                except Exception:
                    if fd >= 0:
                        os.close(fd)
                    raise
        except (OSError, TypeError, ValueError) as exc:
            logger.warning("Could not save cache %s (%s)", self.path.name, type(exc).__name__)
        finally:
            if temp_path is not None:
                try:
                    temp_path.unlink(missing_ok=True)
                except OSError:
                    logger.warning("Could not remove temporary cache file for %s", self.path.name)

    def get(self, section: str, key: str) -> Optional[Any]:
        with self._lock:
            storage_key = self._storage_key(key)
            entry = self.data.get(section, {}).get(storage_key)
            if self._entry_valid(entry):
                return entry.get("value")
            if entry is not None:
                self.data.get(section, {}).pop(storage_key, None)
            return None

    def set(self, section: str, key: str, value: Any) -> None:
        with self._lock:
            self.data.setdefault(section, {})[self._storage_key(key)] = {
                "expires_at": time.time() + self.ttl_seconds,
                "value": value,
            }
            self.save()
