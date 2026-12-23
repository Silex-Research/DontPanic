"""Log-safe projections. Never pass an opaque payload through the text sanitizer."""

import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

MASK = "[REDACTED]"
_CREDENTIAL = (
    r"authorization|cookie|token|password|passwd|secret|api[-_ ]?key|credential|"
    r"signature|assertion|session|code_verifier|otp|totp|mfa[-_]code|pin|pwd|passphrase|pass|auth|jwt"
)
_SENSITIVE = re.compile(_CREDENTIAL + r"|(?:^|[-_])(?:key|code|state|sig)$", re.I)
_SENSITIVE_SUFFIX = re.compile(r"(?:key|code|state|sig)s?(?:$|[-_])", re.I)
# Only start at the beginning of a key, never again after each internal dash.
_ASSIGNMENT = re.compile(r"""(?<![\w-])["']?([\w-]+)["']?[ \t]*[:=]""")
_LINE = re.compile(r"[^\r\n]+")
_URL = re.compile(r"""(?:(?<![a-zA-Z0-9+.-])[a-zA-Z][a-zA-Z0-9+.-]*:)?//[^\s"<>]+""")
_TOKEN = re.compile(
    r"(?i)\b(?:(?:bearer|basic)[ \t]+[^\s,;]+|eyJ[\w.-]+|(?:sk[-_]|gh[pousr]_|github_pat_|AIza|AKIA|xox[baprs]-)[\w.-]+)"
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


def _is_sensitive_key(key: str) -> bool:
    return bool(_SENSITIVE.search(key) or _SENSITIVE_SUFFIX.search(key))


def _redact_assignments(match: re.Match[str]) -> str:
    line = match[0]
    # A form can start with a harmless field before a sensitive one.
    start = None
    for assignment in _ASSIGNMENT.finditer(line):
        if start is None:
            start = assignment.start()
        if _is_sensitive_key(assignment[1]):
            return line[:start] + MASK
    return line


def redact_text(text: str, prefix: str = "") -> str:
    text = _URL.sub(lambda m: redact_url(m[0], prefix), text)
    text = _LINE.sub(_redact_assignments, text)
    text = _TOKEN.sub(MASK, text)
    return text.replace(prefix, MASK) if prefix else text


def redact_headers(headers: Mapping[str, str], prefix: str = "") -> dict[str, str]:
    return {k: MASK if _is_sensitive_key(k) else redact_text(v, prefix) for k, v in headers.items()}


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
            elif _is_sensitive_key(name):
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
