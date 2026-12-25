"""Log-safe projections. Never pass an opaque payload through the text sanitizer."""

import re
from collections.abc import Mapping
from urllib.parse import urlsplit, urlunsplit

MASK = "[REDACTED]"
_CREDENTIAL = (
    r"authorization|cookie|token|password|passwd|secret|api[-_ ]?key|credential|"
    r"signature|assertion|session|code_verifier|otp|totp|mfa[-_]code|pin|pwd|passphrase|pass|auth|jwt|"
    r"software_statement"
)
_SENSITIVE = re.compile(_CREDENTIAL, re.I)
# Substrings, because names such as privatekeypem carry no word boundary.
_SENSITIVE_PART = re.compile(r"key|code|state|sig")
# The only names exempt from _SENSITIVE_PART. Extend this list, never the rule above.
# A code compound must end the name, so statusCodeVerifier stays sensitive.
_BENIGN = re.compile(
    r"(?<![^_])(?:(?:status|error|exit|return)_?codes?$|(?:keyboard|statement)s?(?![^_]))"
)
_WORD_BREAK = re.compile(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])|[\W_]+")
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
    # statusCode, status-code and "Status Code" all become status_code.
    name = _WORD_BREAK.sub("_", key).lower()
    rest = _BENIGN.sub("", name)
    # Splitting can cut a sensitive word, as in ssh_ke_ys from sshKEYs. Search the original
    # name, or whatever surrounds an exempt part with the breaks closed again.
    text = key.lower() if rest == name else rest.replace("_", "")
    return bool(_SENSITIVE.search(key) or _SENSITIVE.search(name) or _SENSITIVE_PART.search(text))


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
