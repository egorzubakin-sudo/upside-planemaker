"""Small bounded caches shared by the editor's renderer."""
from collections import OrderedDict
from hashlib import sha256
import json
from pathlib import Path
from tempfile import NamedTemporaryFile


def cache_key(*parts):
    return sha256(json.dumps(parts, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as stream:
        pending = Path(stream.name)
        try:
            stream.write(data)
        except Exception:
            stream.close()
            pending.unlink(missing_ok=True)
            raise
    try:
        pending.replace(path)
    finally:
        pending.unlink(missing_ok=True)


class Recent:
    """LRU with explicit resource disposal for open PDF handles."""

    def __init__(self, limit, dispose=lambda _value: None):
        self.items = OrderedDict()
        self.limit = limit
        self.dispose = dispose

    def get(self, key, build):
        if key in self.items:
            self.items.move_to_end(key)
        else:
            self.items[key] = build()
            if len(self.items) > self.limit:
                _, oldest = self.items.popitem(last=False)
                self.dispose(oldest)
        return self.items[key]

    def close(self):
        for value in self.items.values():
            self.dispose(value)
        self.items.clear()
