"""Bounded discovery of model weight files on disk.

LOKI never walks an entire drive.  It looks in the documented model directories
of each engine (plus user configured directories) to a limited depth and stops
after a fixed number of hits.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable, List, Optional

from ..modelmeta import parse_parameter_size, parse_quantization
from ..paths import os_family

MODEL_EXTENSIONS = (".gguf", ".safetensors", ".bin", ".ggml")
MAX_SCAN_FILES = 500
MAX_DEPTH = 3
MIN_MODEL_BYTES = 1024 * 1024  # ignore tiny/corrupt files


@dataclass
class ModelFile:
    path: Path
    size_bytes: int
    stem: str
    quant: Optional[str]
    parameter_size: Optional[str]
    parameter_count: Optional[float]
    extension: str

    def to_dict(self) -> dict:
        return {
            "path": str(self.path),
            "size_bytes": self.size_bytes,
            "stem": self.stem,
            "quant": self.quant,
            "parameter_size": self.parameter_size,
            "extension": self.extension,
        }


def default_model_roots() -> List[str]:
    """Well known weight directories across engines and platforms."""
    home = Path.home()
    roots = [
        home / "models",
        home / ".cache" / "loki" / "models",
        home / ".local" / "share" / "llamacpp" / "models",
        home / "llama.cpp" / "models",
        home / ".lmstudio" / "models",
        home / ".ollama" / "models",
        home / "jan" / "models",
        home / ".local" / "share" / "local-ai" / "models",
    ]
    if os_family() == "windows":
        local = os.environ.get("LOCALAPPDATA")
        user = os.environ.get("USERPROFILE")
        if local:
            roots.extend(
                [
                    Path(local) / "LM-Studio" / "models",
                    Path(local) / "llama.cpp" / "models",
                ]
            )
        if user:
            roots.append(Path(user) / "models")
    elif os_family() == "macos":
        roots.extend(
            [
                home / "Library" / "Application Support" / "Jan" / "data" / "models",
                home / "Library" / "Application Support" / "LM Studio" / "models",
            ]
        )
    return [str(path) for path in roots]


def scan_model_files(
    roots: Iterable[str],
    extensions: tuple = MODEL_EXTENSIONS,
    max_files: int = MAX_SCAN_FILES,
    max_depth: int = MAX_DEPTH,
) -> List[ModelFile]:
    """Scan ``roots`` for model weight files without descending too far."""
    results: List[ModelFile] = []
    seen: set = set()
    for root in roots:
        base = Path(str(root)).expanduser()
        try:
            if not base.is_dir():
                continue
        except OSError:
            continue
        try:
            walker = os.walk(base, followlinks=False)
            for dirpath, dirnames, filenames in walker:
                try:
                    depth = len(Path(dirpath).relative_to(base).parts)
                except ValueError:  # pragma: no cover - defensive
                    depth = 0
                if depth >= max_depth:
                    dirnames[:] = []
                dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
                for filename in sorted(filenames):
                    if len(results) >= max_files:
                        return _sorted(results)
                    lowered = filename.lower()
                    if not lowered.endswith(extensions):
                        continue
                    path = Path(dirpath) / filename
                    try:
                        info = path.stat()
                    except OSError:
                        continue
                    if info.st_size < MIN_MODEL_BYTES:
                        continue
                    key = str(path.resolve()) if _can_resolve(path) else str(path)
                    if key in seen:
                        continue
                    seen.add(key)
                    stem = filename[: -len(Path(filename).suffix)]
                    _, params = parse_parameter_size(stem)
                    results.append(
                        ModelFile(
                            path=path,
                            size_bytes=info.st_size,
                            stem=stem,
                            quant=parse_quantization(stem) or parse_quantization(path.parent.name),
                            parameter_size=parse_parameter_size(stem)[0],
                            parameter_count=params,
                            extension=Path(filename).suffix.lower(),
                        )
                    )
        except OSError:
            continue
    return _sorted(results)


def _can_resolve(path: Path) -> bool:
    try:
        path.resolve()
        return True
    except OSError:  # pragma: no cover
        return False


def _sorted(items: List[ModelFile]) -> List[ModelFile]:
    return sorted(items, key=lambda item: (-item.size_bytes, str(item.path)))


__all__ = ["ModelFile", "scan_model_files", "default_model_roots", "MODEL_EXTENSIONS"]
