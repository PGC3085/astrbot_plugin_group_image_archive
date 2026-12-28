"""Extract image segments and raw bytes from AstrBot group message events."""

from __future__ import annotations

import base64
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import unquote, urlsplit


@dataclass(frozen=True)
class ExtractedImage:
    """Reference to one image component discovered inside a message."""

    component: Any
    source: str  # "message" | "forwarded" | "reply"


def _component_type_name(comp: Any) -> str:
    comp_type = getattr(comp, "type", None)
    if comp_type is not None:
        val = getattr(comp_type, "value", comp_type)
        return str(val)
    return type(comp).__name__


def extract_image_components(
    components: list[Any] | tuple[Any, ...] | None,
    *,
    include_forwarded: bool = True,
    include_reply: bool = False,
    _source: str = "message",
    _depth: int = 0,
) -> list[ExtractedImage]:
    """Recursively collect Image components from a message component chain."""
    if not components or _depth > 8:
        return []

    found: list[ExtractedImage] = []
    for comp in components:
        if comp is None:
            continue
        type_name = _component_type_name(comp)
        if type_name == "Image":
            found.append(ExtractedImage(component=comp, source=_source))
        elif include_forwarded and type_name == "Nodes":
            nodes = getattr(comp, "nodes", None) or []
            for node in nodes:
                node_content = getattr(node, "content", None) or []
                found.extend(
                    extract_image_components(
                        node_content,
                        include_forwarded=True,
                        include_reply=include_reply,
                        _source="forwarded",
                        _depth=_depth + 1,
                    )
                )
        elif include_forwarded and type_name == "Node":
            node_content = getattr(comp, "content", None) or []
            found.extend(
                extract_image_components(
                    node_content,
                    include_forwarded=True,
                    include_reply=include_reply,
                    _source="forwarded",
                    _depth=_depth + 1,
                )
            )
        elif include_reply and type_name == "Reply":
            reply_chain = getattr(comp, "chain", None) or []
            found.extend(
                extract_image_components(
                    reply_chain,
                    include_forwarded=include_forwarded,
                    include_reply=False,
                    _source="reply",
                    _depth=_depth + 1,
                )
            )
    return found


def infer_fallback_ext(component: Any) -> str:
    """Best-effort extension guess from component file/url attributes."""
    for attr in ("path", "file", "url"):
        raw = str(getattr(component, attr, "") or "").strip()
        if not raw or raw.startswith(("base64://", "data:")):
            continue
        parsed = urlsplit(raw)
        candidate = unquote(parsed.path if parsed.scheme else raw)
        suffix = Path(candidate).suffix.lower()
        if suffix in {".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".avif", ".heic"}:
            return ".jpg" if suffix == ".jpeg" else suffix
    return ".jpg"


async def resolve_image_bytes(component: Any) -> bytes:
    """Resolve an AstrBot Image component into raw bytes before event temp cleanup."""
    last_error: Exception | None = None

    # Prefer AstrBot's built-in MediaResolver via convert_to_file_path()
    converter = getattr(component, "convert_to_file_path", None)
    if callable(converter):
        try:
            local_path = await converter()
            if local_path:
                path = Path(str(local_path))
                if path.is_file():
                    return path.read_bytes()
        except Exception as exc:
            last_error = exc

    # Fallback: direct convert_to_base64()
    b64_converter = getattr(component, "convert_to_base64", None)
    if callable(b64_converter):
        try:
            encoded = await b64_converter()
            if encoded:
                return base64.b64decode(str(encoded))
        except Exception as exc:
            last_error = exc

    # Offline/unit-test fallback: base64:// or local filesystem path
    for attr in ("path", "file", "url"):
        raw = str(getattr(component, attr, "") or "").strip()
        if not raw:
            continue
        try:
            if raw.startswith("base64://"):
                return base64.b64decode(raw[len("base64://") :])
            if raw.startswith("data:") and ";base64," in raw:
                return base64.b64decode(raw.split(";base64,", 1)[1])
            path = Path(raw)
            if path.is_file():
                return path.read_bytes()
        except Exception as exc:
            last_error = exc

    if last_error is not None:
        raise ValueError(f"Unable to resolve image bytes: {last_error}") from last_error
    raise ValueError("Unable to resolve image bytes from Image component")
