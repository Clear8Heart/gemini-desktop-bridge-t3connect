"""Stable ACP model IDs shared by the picker, pool and SuperAgent."""

from __future__ import annotations

from collections import Counter
import hashlib
import re
import unicodedata


# Public IDs already stored by T3 favorites and conversation bindings. The label
# here is just a fallback for offline routing. Always submit the live UI label.
TIERS = {
    "fast": ("gemini-8b0ee5cabd04d5ba", "日常帮助、氦"),
    "deep": ("gemini-5fd0a487730c84de", "更深入的分析、Neon"),
    "complex": ("gemini-4bb5948c97f86429", "代码和复杂工作、Carbon"),
}
# Hydrogen was replaced by 氦. This is the only intentional name migration.
_NAMES = {"氦": "fast", "helium": "fast", "hydrogen": "fast", "neon": "deep", "carbon": "complex"}


def label_slug(label: str) -> str:
    return "gemini-" + hashlib.sha256(label.encode()).hexdigest()[:16]


# IDs advertised by the short-lived full-label release. Keep these even when
# fallback labels or descriptions change again.
_ALIASES = {
    "gemini-7da352d86aa7d53d": TIERS["fast"][0],
    "gemini-176fec66c83cabd3": TIERS["deep"][0],
    "gemini-74b47bad3d6e26fc": TIERS["complex"][0],
}


def model_slug(label: str) -> str:
    """Use the model name, independent of localized description and generation."""
    text = unicodedata.normalize("NFKC", label).casefold()
    name = " ".join(re.split(r"[、,:]", text)[-1].split())
    name = re.sub(r"^(?:gemini\s+)?(?:v?\d+(?:\.\d+)*\s+)?", "", name)
    tier = _NAMES.get(name)
    if tier:
        return TIERS[tier][0]
    return label_slug("name:" + name) if name else label_slug(label)


def index_task_models(catalog) -> dict[str, dict]:
    """Disambiguate simultaneous variants without relying on menu order."""
    rows = {m["label"]: m for m in catalog if isinstance(m, dict)
            and isinstance(m.get("label"), str) and m["label"].strip()}
    slugs = {label: model_slug(label) for label in rows}
    counts = Counter(slugs.values())
    models = {}
    for label, model in rows.items():
        if not model.get("available"):
            continue
        slug = slugs[label]
        if counts[slug] > 1:
            slug = label_slug(label)
        models[slug] = model
    return models


def resolve_slug(value: str, models: dict[str, dict]) -> str:
    """Resolve only against advertised choices. Callers still reject unknown IDs."""
    if value in models:
        return value
    for slug, model in models.items():
        label = model.get("label")
        if label and label_slug(label) == value:
            return slug
    canonical = _ALIASES.get(value)
    if canonical in models:
        return canonical
    return value
