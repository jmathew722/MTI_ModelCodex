"""Small deterministic I/O helpers shared by pipeline stages."""

from __future__ import annotations

import base64
import hashlib
import json
import mimetypes
import os
import tempfile
from pathlib import Path
from typing import Any


def canonical_json(value: Any) -> str:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def content_hash(*values: Any) -> str:
    digest = hashlib.sha256()
    for value in values:
        if isinstance(value, Path):
            digest.update(value.name.encode("utf-8"))
            with value.open("rb") as handle:
                for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                    digest.update(chunk)
        elif isinstance(value, bytes):
            digest.update(value)
        else:
            digest.update(canonical_json(value).encode("utf-8"))
        digest.update(b"\0")
    return digest.hexdigest()


def read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    with path.open("r", encoding="utf-8") as handle:
        return json.load(handle)


def atomic_write_json(path: Path, value: Any) -> None:
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    atomic_write_text(path, json.dumps(value, indent=2, ensure_ascii=False) + "\n")


def atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Request-keyed artifact names can be long. Repeating the full target name
    # in mkstemp's prefix crosses legacy Windows path limits even when the final
    # path itself is valid, so retain only a short human hint plus a stable hash.
    name_hash = hashlib.sha256(path.name.encode("utf-8")).hexdigest()[:12]
    temp_prefix = f".{path.stem[:16]}.{name_hash}."
    fd, temp_name = tempfile.mkstemp(prefix=temp_prefix, suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    except BaseException:
        try:
            os.unlink(temp_name)
        except FileNotFoundError:
            pass
        raise


def image_data_url(path: Path) -> str:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def anthropic_image_block(path: Path) -> dict[str, Any]:
    mime = mimetypes.guess_type(path.name)[0] or "image/png"
    return {
        "type": "image",
        "source": {
            "type": "base64",
            "media_type": mime,
            "data": base64.b64encode(path.read_bytes()).decode("ascii"),
        },
    }


def append_jsonl(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(canonical_json(value) + "\n")
