"""Estimate request usage without counting inline image bytes as text."""
import json

# This is a reservation estimate, not any one provider's billing rule.
IMAGE_TOKEN_ESTIMATE = 4096
# 16 MiB encoded is about 12 MiB raw, above the normal 7 MiB image pipeline budget.
MAX_ENCODED_IMAGES = 16 * 1024 * 1024


def _image_payload(block):
    """Return a copy with only the recognized image bytes removed, and their size."""
    if not isinstance(block, dict):
        return block, 0
    if block.get('type') == 'image_url':
        image = block.get('image_url')
        url = image.get('url') if isinstance(image, dict) else None
        if isinstance(url, str) and url.startswith('data:image/'):
            marker = url.find(';base64,', 11, 64)
            if marker >= 0 and len(url) > marker + 8:
                start = marker + 8
                return {**block, 'image_url': {**image, 'url': url[:start]}}, len(url) - start
    if block.get('type') == 'image':
        source = block.get('source')
        if isinstance(source, dict) and source.get('type') == 'base64':
            mime, data = source.get('media_type'), source.get('data')
            if isinstance(mime, str) and mime.startswith('image/') and isinstance(data, str) and data:
                return {**block, 'source': {**source, 'data': ''}}, len(data)
    return block, 0


def _strip_images(messages):
    clean, images, encoded = [], 0, 0
    for message in messages:
        content = message.get('content') if isinstance(message, dict) else None
        if not isinstance(content, list):
            clean.append(message)
            continue
        blocks = []
        for block in content:
            reduced, length = _image_payload(block)
            blocks.append(reduced)
            images += bool(length)
            encoded += length
        clean.append({**message, 'content': blocks})
    return clean, images, encoded


def estimate_request(body):
    """Return input reservation and whether the encoded-image payload is oversized."""
    messages = body.get('messages')
    images, encoded = 0, 0
    if isinstance(messages, list):
        messages, images, encoded = _strip_images(messages)
        if images:
            body = {**body, 'messages': messages}
    size = len(json.dumps(body, ensure_ascii=False).encode('utf8'))
    return size + images * IMAGE_TOKEN_ESTIMATE, encoded > MAX_ENCODED_IMAGES
