"""Load deterministic vector/Hough evidence produced during S0.

The evidence is auxiliary: Claude remains the only component allowed to assert
drawing values, while Codex may use the same payload to challenge an
extraction.  Files are discovered only inside the part's renders directory and
are bounded before being placed in a model request.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

_PATTERNS = ("*_vector.json", "*_raster_hough.json")


def evidence_paths(part_dir: Path) -> list[Path]:
    renders = (part_dir / "renders").resolve()
    if not renders.is_dir():
        return []
    manifest_path = part_dir / "output" / "render_manifest.json"
    if manifest_path.is_file():
        try:
            manifest = json.loads(manifest_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            manifest = None
        if isinstance(manifest, dict) and isinstance(manifest.get("evidence_paths"), list):
            selected: list[Path] = []
            for raw in manifest["evidence_paths"]:
                candidate = (part_dir / str(raw)).resolve()
                try:
                    candidate.relative_to(renders)
                except ValueError:
                    continue
                if candidate.is_file() and candidate.suffix.lower() == ".json":
                    selected.append(candidate)
            return sorted(set(selected), key=lambda item: item.name.casefold())
    paths: set[Path] = set()
    for pattern in _PATTERNS:
        for candidate in renders.glob(pattern):
            resolved = candidate.resolve()
            try:
                resolved.relative_to(renders)
            except ValueError:
                continue
            if resolved.is_file():
                paths.add(resolved)
    return sorted(paths, key=lambda item: item.name.casefold())


def _compact(payload: Any) -> Any:
    if not isinstance(payload, dict):
        return payload
    result = dict(payload)
    result.pop("source", None)
    entities = result.get("entities")
    if isinstance(entities, list) and len(entities) > 2000:
        result["entities"] = entities[:2000]
        result["entities_truncated"] = len(entities) - 2000
    pages = result.get("pages")
    if isinstance(pages, list):
        compact_pages: list[Any] = []
        for page in pages:
            if not isinstance(page, dict):
                compact_pages.append(page)
                continue
            item = dict(page)
            lines = item.get("lines")
            if isinstance(lines, list) and len(lines) > 1000:
                item["lines"] = lines[:1000]
                item["lines_truncated"] = len(lines) - 1000
            words = item.get("native_text_words")
            if isinstance(words, list) and len(words) > 4000:
                item["native_text_words"] = words[:4000]
                item["native_text_words_prompt_truncated"] = len(words) - 4000
            compact_pages.append(item)
        result["pages"] = compact_pages
    return result


def load_geometry_evidence(part_dir: Path, *, max_chars: int = 240_000) -> dict[str, Any]:
    """Return bounded S0 evidence and the files that contributed to it."""

    records: list[dict[str, Any]] = []
    used = 0
    for path in evidence_paths(part_dir):
        try:
            payload = _compact(json.loads(path.read_text(encoding="utf-8-sig")))
        except (OSError, UnicodeError, json.JSONDecodeError):
            continue
        rendered = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        remaining = max_chars - used
        if remaining <= 0:
            break
        truncated = len(rendered) > remaining
        preview = rendered[:remaining]
        records.append(
            {
                "file": path.name,
                "json": preview,
                "truncated": truncated,
            }
        )
        used += len(preview)
    return {"files": records, "character_count": used}


__all__ = ["evidence_paths", "load_geometry_evidence"]
