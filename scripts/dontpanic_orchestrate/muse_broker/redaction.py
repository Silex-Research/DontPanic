"""Log-safe projections. Never pass an opaque payload through the text sanitizer."""

import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

MASK = "[REDACTED]"
_SENSITIVE = re.compile(
    r"authorization|cookie|token|password|passwd|secret|api[-_ ]?key|credential|"
    r"signature|assertion|session|code_verifier|(?:^|[-_])(?:key|code|state|sig)$",
    re.I,
)
_ASSIGNMENT = re.compile(
    r"""(?ix)\b[\w-]*(?:password|passwd|secret|token|api[-_ ]?key|authorization|cookie|"""
    r"""code_verifier|assertion|session|signature|state|code|sig|key)["']?\s*[:=]\s*"""
    r"""(?:"(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'|[^\n,;&]+)"""
)
_TOKEN = re.compile(
    r"(?i)\b(?:(?:bearer|basic)\s+[^\s,;]+|eyJ[\w.-]+|(?:sk[-_]|gh[pousr]_|github_pat_|AIza|AKIA|xox[baprs]-)[\w.-]+)"
)


def redact_url(url: str, prefix: str = "") -> str:
    try:
        parts = urlsplit(url)
    except ValueError:
        return MASK
    result = urlunsplit(
        (parts.scheme, parts.netloc.rsplit("@", 1)[-1], parts.path, MASK if parts.query else "", "")
    )
    return result.replace(prefix, MASK) if prefix else result


def redact_text(text: str, prefix: str = "") -> str:
    text = re.sub(r"""(?i)https?://[^\s"'<>]+""", lambda m: redact_url(m[0], prefix), text)
    text = _ASSIGNMENT.sub(MASK, _TOKEN.sub(MASK, text))
    return text.replace(prefix, MASK) if prefix else text


def redact_headers(headers: Mapping[str, str], prefix: str = "") -> dict[str, str]:
    return {k: MASK if _SENSITIVE.search(k) else redact_text(v, prefix) for k, v in headers.items()}


def redact_body(body: bytes | str) -> str:
    size = len(body.encode("utf8", "replace")) if isinstance(body, str) else len(body)
    return f"[REDACTED_BODY bytes={size}]"


def sanitize(value: object, prefix: str = "") -> object:
    if isinstance(value, dict):
        result: dict[str, object] = {}
        for key, item in value.items():
            name = str(key)
            if name.lower().endswith(("body", "payload")):
                clean: object = redact_body(item) if isinstance(item, (str, bytes)) else MASK
            elif _SENSITIVE.search(name):
                clean = MASK
            else:
                clean = sanitize(item, prefix)
            result[redact_text(name, prefix)] = clean
        return result
    if isinstance(value, (list, tuple)):
        return [sanitize(item, prefix) for item in value]
    if isinstance(value, str):
        return redact_text(value, prefix)
    if isinstance(value, bytes):
        return redact_body(value)
    return value if isinstance(value, (int, float, bool, type(None))) else MASK
