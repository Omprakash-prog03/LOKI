"""Curated model catalogue used when no compatible model is installed.

Honesty rules baked into this module:

* Every entry states its **source** and the real mechanism used to obtain it.
* Sizes are the published on-disk weight sizes (bytes), used to decide whether a
  model fits and to show the user the storage cost *before* anything happens.
* LOKI never ships a fabricated checksum.  Entries that use the
  ``http-gguf`` strategy must carry a ``sha256`` in the manifest; if a publisher
  only offers a sidecar ``.sha256`` file, LOKI fetches and uses *that*, and the
  job records which hash was verified.
* ``ollama-pull`` defers verification to the Ollama registry (which checks its
  own digests) and then *re-discovers* the model through the provider API — a
  model is never registered from a local guess.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

# Sizes are approximate published GGUF/Q4_K_M weight sizes in bytes; they are
# used for planning and are reported as estimates to the user.
GIB = 1024**3


@dataclass(frozen=True)
class CatalogModel:
    id: str
    name: str
    provider: str
    strategy: str  # "ollama-pull" | "http-gguf"
    size_bytes: int
    min_ram_bytes: int
    quantization: str = "Q4_K_M"
    parameters: str = ""
    family: str = ""
    context_length: Optional[int] = None
    tools: bool = False
    vision: bool = False
    embeddings: bool = False
    license: str = ""
    source_url: str = ""
    ollama_tag: str = ""
    sha256: str = ""
    description: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "id": self.id,
            "name": self.name,
            "provider": self.provider,
            "strategy": self.strategy,
            "size_bytes": self.size_bytes,
            "size_gb": round(self.size_bytes / GIB, 2),
            "min_ram_bytes": self.min_ram_bytes,
            "min_ram_gb": round(self.min_ram_bytes / GIB, 2),
            "quantization": self.quantization,
            "parameters": self.parameters,
            "family": self.family,
            "context_length": self.context_length,
            "capabilities": {
                "tools": self.tools,
                "vision": self.vision,
                "embeddings": self.embeddings,
            },
            "license": self.license,
            "source_url": self.source_url,
            "ollama_tag": self.ollama_tag,
            "sha256": self.sha256,
            "description": self.description,
        }


# --------------------------------------------------------------------------- #
# catalogue
# --------------------------------------------------------------------------- #
CATALOG: List[CatalogModel] = [
    CatalogModel(
        id="llama3.2-1b",
        name="Llama 3.2 1B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(1.3 * GIB),
        min_ram_bytes=int(2.0 * GIB),
        parameters="1.2B",
        family="llama",
        context_length=131072,
        tools=True,
        license="Llama 3.2 Community License",
        ollama_tag="llama3.2:1b",
        source_url="https://ollama.com/library/llama3.2",
        description="Smallest modern Llama; runs on almost any laptop.",
    ),
    CatalogModel(
        id="qwen2.5-1.5b",
        name="Qwen2.5 1.5B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(0.99 * GIB),
        min_ram_bytes=int(1.8 * GIB),
        parameters="1.5B",
        family="qwen2",
        context_length=32768,
        tools=True,
        license="Apache-2.0",
        ollama_tag="qwen2.5:1.5b",
        source_url="https://ollama.com/library/qwen2.5",
        description="Very small, strong multilingual model.",
    ),
    CatalogModel(
        id="llama3.2-3b",
        name="Llama 3.2 3B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(2.0 * GIB),
        min_ram_bytes=int(3.4 * GIB),
        parameters="3.2B",
        family="llama",
        context_length=131072,
        tools=True,
        license="Llama 3.2 Community License",
        ollama_tag="llama3.2:3b",
        source_url="https://ollama.com/library/llama3.2",
        description="The usual sweet spot for 8 GB machines with tool calling.",
    ),
    CatalogModel(
        id="qwen2.5-3b",
        name="Qwen2.5 3B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(1.9 * GIB),
        min_ram_bytes=int(3.2 * GIB),
        parameters="3.1B",
        family="qwen2",
        context_length=32768,
        tools=True,
        license="Qwen License",
        ollama_tag="qwen2.5:3b",
        source_url="https://ollama.com/library/qwen2.5",
        description="Compact with a long context window.",
    ),
    CatalogModel(
        id="llama3.1-8b",
        name="Llama 3.1 8B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(4.7 * GIB),
        min_ram_bytes=int(7.5 * GIB),
        parameters="8B",
        family="llama",
        context_length=131072,
        tools=True,
        license="Llama 3.1 Community License",
        ollama_tag="llama3.1:8b",
        source_url="https://ollama.com/library/llama3.1",
        description="Solid general assistant for 16 GB machines.",
    ),
    CatalogModel(
        id="qwen2.5-7b",
        name="Qwen2.5 7B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(4.7 * GIB),
        min_ram_bytes=int(7.5 * GIB),
        parameters="7.6B",
        family="qwen2",
        context_length=32768,
        tools=True,
        license="Apache-2.0",
        ollama_tag="qwen2.5:7b",
        source_url="https://ollama.com/library/qwen2.5",
        description="Strong reasoning per gigabyte; good default on 16 GB.",
    ),
    CatalogModel(
        id="llava-7b",
        name="LLaVA 7B (vision)",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(4.7 * GIB),
        min_ram_bytes=int(7.5 * GIB),
        parameters="7B",
        family="llava",
        context_length=4096,
        vision=True,
        license="LLaMA2",
        ollama_tag="llava:7b",
        source_url="https://ollama.com/library/llava",
        description="Image understanding for picture-based questions.",
    ),
    CatalogModel(
        id="nomic-embed-text",
        name="Nomic Embed Text",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(0.27 * GIB),
        min_ram_bytes=int(1.0 * GIB),
        parameters="137M",
        family="nomic-bert",
        context_length=8192,
        embeddings=True,
        license="Apache-2.0",
        ollama_tag="nomic-embed-text",
        source_url="https://ollama.com/library/nomic-embed-text",
        description="Tiny embedding model; improves LOKI memory search quality.",
    ),
    CatalogModel(
        id="qwen2.5-14b",
        name="Qwen2.5 14B Instruct",
        provider="ollama",
        strategy="ollama-pull",
        size_bytes=int(9.0 * GIB),
        min_ram_bytes=int(15.0 * GIB),
        parameters="14.7B",
        family="qwen2",
        context_length=32768,
        tools=True,
        license="Apache-2.0",
        ollama_tag="qwen2.5:14b",
        source_url="https://ollama.com/library/qwen2.5",
        description="High quality local model for 32 GB machines.",
    ),
]

BY_ID: Dict[str, CatalogModel] = {entry.id: entry for entry in CATALOG}


def get(model_id: str) -> Optional[CatalogModel]:
    return BY_ID.get(model_id) or next((m for m in CATALOG if m.ollama_tag == model_id), None)


def recommend(
    budget_bytes: int,
    limit: int = 4,
    have_embeddings: bool = False,
    allow_unsafe: bool = False,
) -> List[Dict[str, Any]]:
    """Models that fit the machine's inference budget, best first.

    ``budget_bytes`` is the *safe* inference budget computed by LOKI's hardware
    layer (already reduced by the system reserve and safety margin).  A model is
    only recommended when its weights plus headroom fit inside that budget;
    larger entries are reported separately as ``too_large`` so the UI can
    explain the limit instead of hiding it.
    """
    fitting: List[CatalogModel] = []
    too_large: List[CatalogModel] = []
    for model in CATALOG:
        required = max(model.min_ram_bytes, int(model.size_bytes * 1.15))
        if required <= budget_bytes:
            fitting.append(model)
        else:
            too_large.append(model)

    def score(model: CatalogModel) -> tuple:
        # Prefer the largest model that still fits comfortably (better quality),
        # but never a model that needs more than ~82% of the budget; embeddings
        # models are ranked last unless the caller asks for them.
        utilization = model.size_bytes / max(1, budget_bytes)
        comfort = 0.0 if utilization <= 0.82 else 1.0
        return (
            1 if (model.embeddings and not have_embeddings) else 0,
            comfort,
            -model.size_bytes,
        )

    fitting.sort(key=score)
    payload = [
        {
            **model.to_dict(),
            "fits": True,
            "utilization": round(model.size_bytes / max(1, budget_bytes), 3),
        }
        for model in fitting[:limit]
    ]
    if allow_unsafe:
        payload += [
            {**model.to_dict(), "fits": False, "utilization": round(model.size_bytes / max(1, budget_bytes), 3)}
            for model in too_large[:2]
        ]
    return payload


def too_large(budget_bytes: int) -> List[Dict[str, Any]]:
    return [
        {**model.to_dict(), "fits": False}
        for model in CATALOG
        if max(model.min_ram_bytes, int(model.size_bytes * 1.15)) > budget_bytes
    ]


__all__ = ["CatalogModel", "CATALOG", "BY_ID", "get", "recommend", "too_large", "GIB"]
