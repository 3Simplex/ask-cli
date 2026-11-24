"""Multimodal content helpers: media detection, encoding, token estimation, and text projection."""

import base64
import mimetypes
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


_EXT_TO_TYPE_MIME: Dict[str, Tuple[str, str]] = {
    ".png": ("image", "image/png"),
    ".jpg": ("image", "image/jpeg"),
    ".jpeg": ("image", "image/jpeg"),
    ".webp": ("image", "image/webp"),
    ".gif": ("image", "image/gif"),
    ".bmp": ("image", "image/bmp"),
    ".mp4": ("video", "video/mp4"),
    ".webm": ("video", "video/webm"),
    ".mov": ("video", "video/quicktime"),
    ".mkv": ("video", "video/x-matroska"),
    ".avi": ("video", "video/x-msvideo"),
    ".mp3": ("audio", "audio/mpeg"),
    ".wav": ("audio", "audio/wav"),
    ".ogg": ("audio", "audio/ogg"),
    ".flac": ("audio", "audio/flac"),
    ".m4a": ("audio", "audio/mp4"),
}

# Bounded character equivalent per non-text media attachment for heuristic token budgeting
_MEDIA_CHAR_ESTIMATE = 1024


def is_url(target: str) -> bool:
    return target.startswith("http://") or target.startswith("https://") or target.startswith("data:")


def detect_media_type(target: str) -> Optional[str]:
    """Return 'image', 'video', 'audio', or None for a local file path or URL."""
    if not target or not isinstance(target, str):
        return None
    if target.startswith("data:"):
        header = target.split(",", 1)[0].lower()
        if "image/" in header:
            return "image"
        if "video/" in header:
            return "video"
        if "audio/" in header:
            return "audio"
        return None

    clean = target.split("?", 1)[0].split("#", 1)[0]
    ext = Path(clean).suffix.lower()
    if ext in _EXT_TO_TYPE_MIME:
        return _EXT_TO_TYPE_MIME[ext][0]

    mime, _ = mimetypes.guess_type(clean)
    if mime:
        top = mime.split("/", 1)[0]
        if top in ("image", "video", "audio"):
            return top
    return None


def guess_media_mime(target: str, media_type: str) -> str:
    clean = target.split("?", 1)[0].split("#", 1)[0]
    ext = Path(clean).suffix.lower()
    if ext in _EXT_TO_TYPE_MIME:
        return _EXT_TO_TYPE_MIME[ext][1]
    mime, _ = mimetypes.guess_type(clean)
    if mime:
        return mime
    return {
        "image": "image/png",
        "video": "video/mp4",
        "audio": "audio/mpeg",
    }.get(media_type, "application/octet-stream")


def build_media_part(target: str) -> Tuple[Dict[str, Any], str, str]:
    """Build an OpenAI/template-compatible content part dict from a file path or URL.

    Returns (part_dict, media_type, mime_type). Raises FileNotFoundError/ValueError on bad input.
    """
    media_type = detect_media_type(target)
    if not media_type:
        raise ValueError(f"Unsupported or unrecognized media type for '{target}'.")

    mime = guess_media_mime(target, media_type)
    if is_url(target):
        uri = target
        raw_b64 = ""
    else:
        path = Path(target).expanduser()
        if not path.exists():
            raise FileNotFoundError(f"Media file '{target}' does not exist.")
        raw_bytes = path.read_bytes()
        raw_b64 = base64.b64encode(raw_bytes).decode("ascii")
        uri = f"data:{mime};base64,{raw_b64}"

    if media_type == "image":
        part = {"type": "image_url", "image_url": {"url": uri}}
    elif media_type == "video":
        # Matches Qwen multimodal templates ('video' in item or item.type == 'video')
        part = {"type": "video", "video": uri}
    else:
        fmt = mime.split("/", 1)[-1]
        if raw_b64:
            part = {"type": "input_audio", "input_audio": {"data": raw_b64, "format": fmt}}
        else:
            part = {"type": "audio", "audio": uri}
    return part, media_type, mime


def content_char_estimate(content: Any) -> int:
    """Estimate character count for str or multimodal part list without inflating base64 blobs."""
    if isinstance(content, str):
        return len(content)
    if isinstance(content, list):
        total = 0
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" or "text" in item:
                    total += len(str(item.get("text", "")))
                else:
                    total += _MEDIA_CHAR_ESTIMATE
            elif isinstance(item, str):
                total += len(item)
        return total
    return len(str(content or ""))


def content_to_text_summary(content: Any) -> str:
    """Flatten str or multimodal part list into readable text + [media] tags."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out: List[str] = []
        for item in content:
            if isinstance(item, dict):
                if item.get("type") == "text" or "text" in item:
                    txt = str(item.get("text", ""))
                    if txt:
                        out.append(txt)
                else:
                    t = item.get("type", "media")
                    out.append(f"[{t}]")
            elif isinstance(item, str):
                out.append(item)
        return "\n".join(out)
    return str(content or "")
