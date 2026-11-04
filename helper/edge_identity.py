"""Verify the Cloudflare Worker's short-lived identity assertions."""
import base64
import hashlib
import hmac
import json
import re
import time


def verify(header: str, key: str, method: str, path: str) -> dict:
    if not key or len(header) > 2048:
        raise ValueError("Invalid identity")
    encoded, separator, signature = header.partition(".")
    if not separator or not re.fullmatch(r"[A-Za-z0-9_-]+", encoded):
        raise ValueError("Invalid identity")
    expected = hmac.new(key.encode(), ("mydj-edge-v1." + encoded).encode("ascii"), hashlib.sha256).hexdigest()
    if not re.fullmatch(r"[0-9a-f]{64}", signature) or not hmac.compare_digest(signature, expected):
        raise ValueError("Invalid identity")
    try:
        claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, UnicodeError) as error:
        raise ValueError("Invalid identity") from error
    if not isinstance(claims, dict) or set(claims) != {"sub", "method", "path", "purpose", "exp"}:
        raise ValueError("Invalid claims")
    now = time.time()
    if type(claims["exp"]) is not int or not now < claims["exp"] <= now + 120:
        raise ValueError("Expired identity")
    if claims["method"] != method or claims["path"] != path:
        raise ValueError("Identity does not match request")
    if claims["purpose"] == "wake":
        if claims["sub"] != "" or method != "POST" or path != "/api/wake":
            raise ValueError("Invalid wake identity")
    elif claims["purpose"] != "user" or not isinstance(claims["sub"], str) or not re.fullmatch(r"[a-z0-9_-]{1,32}", claims["sub"]):
        raise ValueError("Invalid user identity")
    return claims
