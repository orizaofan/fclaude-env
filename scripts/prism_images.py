"""Convert Claude image blocks to Responses input parts, without fetching URLs."""
import base64


def image_part(block):
    src = block.get("source") or {}
    mime = src.get("media_type")
    data = src.get("data")
    if (src.get("type") != "base64" or mime not in ("image/png", "image/jpeg", "image/webp", "image/gif")
            or not isinstance(data, str) or not data or len(data) > 12 * 1024 * 1024):
        raise ValueError("Invalid embedded image")
    base64.b64decode(data, validate=True)
    return {"type": "input_image", "image_url": "data:" + mime + ";base64," + data}


def tool_output(block, text_of):
    content = block.get("content", "")
    if isinstance(content, list) and any(p.get("type") == "image" for p in content):
        parts = [image_part(p) if p["type"] == "image"
                 else {"type": "input_text", "text": text_of([p])} for p in content]
        if block.get("is_error"):
            parts.insert(0, {"type": "input_text", "text": "Tool error"})
        return parts
    return ("Tool error: " if block.get("is_error") else "") + text_of(content)
