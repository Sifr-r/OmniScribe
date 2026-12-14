"""Initial ``/api/config`` store seeding for the OCR service.

Extracted from ``plugins/ocr/service.py`` in Phase 3.8 (4.8,
2026-09-05). Owns the canonical configuration key catalogue and the
seeded defaults that ``OCRServiceImpl`` reads on construction.

The catalogue is documented inline; new keys must be added to
:data:`_SEED_DEFAULTS` and (when they need a non-default seed) the
``settings``-derived head of :func:`seed_config` in the same patch —
:data:`CONFIG_KEY_SET` is derived from the defaults dict, so the GET
allow-list can no longer drift from what gets seeded.

Public surface:

- :func:`seed_config` — the single public entry point. Returns a
  dict with the canonical keys populated from ``RuntimeSettings`` plus
  the historical defaults.
- :data:`CONFIG_KEY_SET` — re-exported under a non-underscore name
  for callers (and tests) that want to iterate the catalogue.
"""

from __future__ import annotations

from typing import Any

from omniscribe.config import RuntimeSettings

#: Documents the exposed configuration keys across endpoints, pipeline
#: tunables, and feature flags:
#:
#: 1. ``api_base``: Base URL of the OpenAI-compatible VLM endpoint (e.g. LM Studio, Ollama).
#: 2. ``api_key``: Authentication key for the VLM endpoint (masked as ``******`` in GET responses).
#:    Masked skip contract (smell 6.86): GET ``/api/config`` returns ``******`` instead of the raw
#:    secret to prevent credential exposure in UI responses. When clients submit updates via
#:    ``update_config``, sending ``api_key == "******"`` is treated as an explicit no-op sentinel
#:    that preserves the existing active secret rather than replacing it with literal asterisks.
#: 3. ``model``: Target VLM model identifier loaded on the inference server.
#: 4. ``concurrency``: Number of PDF pages rasterized and processed concurrently.
#: 5. ``dpi``: Target rasterization resolution (DPI) for PDF rendering.
#: 6. ``max_image_dim``: Maximum pixel dimension for page images fed to the VLM.
#: 7. ``verify_model``: Pre-flight check verifying the requested model is loaded on the VLM server.
#: 8. ``pipeline_mode``: OCR execution pipeline (bbox-native ``grounded`` VLM workflow).
#: 9. ``grounded_profile``: Optional grounded VLM protocol profile override (or ``None`` for auto).
#: 10. ``spellcheck``: Post-OCR dictionary spellcheck mode ('none', 'auto', or ISO language code).
#: 11. ``cross_page``: Multi-page cross-page text alignment and paragraph flow reconciliation.
#: 12. ``preprocess_pages``: Master toggle for page preprocessing transforms before OCR.
#: 13. ``orientation_detection``: Automatic detection and correction of EXIF/page rotation.
#: 14. ``deskew``: Image deskewing to straighten tilted or rotated scans.
#: 15. ``denoise``: Noise reduction filtering to eliminate scan artifacts.
#: 16. ``normalize_contrast``: Dynamic contrast adjustment for low-contrast or faded documents.
#: 17. ``crop_cleanup``: Margin cropping and border artifact cleanup.
#: 18. ``document_processors``: Enabled post-OCR document analysis processors (e.g. reading order).


def seed_config(settings: RuntimeSettings) -> dict[str, Any]:
    """Initial ``/api/config`` store: LLM coordinates from settings, the
    rest at grounded-only workstation defaults.
    """
    seeded: dict[str, Any] = dict(_SEED_DEFAULTS)
    seeded["api_base"] = settings.llm_api_base
    seeded["api_key"] = settings.llm_api_key
    seeded["model"] = settings.llm_model
    seeded["pipeline_mode"] = settings.ocr_pipeline_mode
    seeded["grounded_profile"] = settings.grounded_profile
    for key in ("dpi", "concurrency", "max_image_dim"):
        seeded[key] = getattr(settings, f"ocr_{key}")
    return seeded


#: Boot-time defaults for every canonical ``/api/config`` key.
_SEED_DEFAULTS: dict[str, Any] = {
    "concurrency": 3,
    "dpi": 192,
    "max_image_dim": 1024,
    "verify_model": True,
    "pipeline_mode": "grounded",
    "grounded_profile": None,
    "spellcheck": "none",
    "cross_page": False,
    "preprocess_pages": False,
    "orientation_detection": False,
    "deskew": False,
    "denoise": False,
    "normalize_contrast": False,
    "crop_cleanup": False,
    "document_processors": [],
}

#: Canonical set of keys exposed by ``/api/config`` and seeded in
#: :func:`seed_config` — derived from :data:`_SEED_DEFAULTS` plus the
#: settings-backed LLM coordinates so the allow-list cannot drift.
CONFIG_KEY_SET: frozenset[str] = frozenset(_SEED_DEFAULTS) | {
    "api_base",
    "api_key",
    "model",
}


__all__ = ["CONFIG_KEY_SET", "seed_config"]
