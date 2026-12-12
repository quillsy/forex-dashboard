"""Last offline privacy check for the data files named in a publication step.

Runs without provider secrets. This supplements field projections and does not
attempt to classify arbitrary human names or identify unknown opaque values.
"""
import json
from pathlib import Path
import re
import sys
from urllib.parse import unquote, urlsplit


_PRIVATE = re.compile(
    r"@|(?:^|[\s:=(\x22'])/(?:Users|home|private|root|tmp)/|\b[A-Z]:[/\\]|file://|"
    r"-----BEGIN [\w ]*PRIVATE KEY-----|"
    r"\b(?:github_pat_[\w]{40,}|gh[pousr]_[\w]{28,}|sk-[\w-]{30,}|AKIA[A-Z0-9]{16}|"
    r"eyJ[\w-]{6,}\.[\w-]{8,}\.[\w-]{8,})\b|"
    r"\b(?:bearer|basic|token|api[-_ ]?key)\s+\S|"
    r"(?:^|[^a-z0-9])(?:auth(?:orization)?|credentials?|(?:api|subscription)[-_. ]?key|"
    r"(?:client|user|app|session|access)[-_. ]?id|(?:access[-_. ]?)?token|secret|"
    r"username|password|passwd|cookie|signature|e[-_ ]?mail)(?:$|[\x22']?\s*[:=])|"
    r"(?:^|[?&;\s])key\s*=",
    re.IGNORECASE,
)


def _check(text):
    if text in ("NO_API_KEY", "\U0001f534 EODHD API KEY MISSING"):
        return
    for _ in range(4):
        if _PRIVATE.search(text.replace("\\", "/")):
            raise ValueError
        decoded = unquote(text, errors="strict")
        if decoded == text:
            return
        text = decoded
    raise ValueError


def safe_manual_field(text):
    """Check user-supplied descriptions before persistence and export."""
    if not isinstance(text, str):
        return False
    try:
        _check(text)
    except ValueError:
        return False
    return True


def safe_manual_reference(text):
    """Validate a public citation offline. Never fetch the URL or echo invalid input."""
    if (not isinstance(text, str) or not text or len(text) > 500 or re.search(r"\s", text)
            or not safe_manual_field(text)):
        return False
    try:
        parts = urlsplit(text)
        if (parts.scheme != "https" or not parts.hostname or parts.username is not None
                or parts.port not in (443, None) or parts.query or parts.fragment):
            return False
        host = parts.hostname.encode("idna").decode("ascii").lower().rstrip(".")
        labels = host.split(".")
        if (len(labels) < 2 or not re.search("[a-z]", labels[-1])
                or labels[-1] in {"local", "internal", "localhost", "lan", "home", "localdomain"}
                or any(not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                       for label in labels)):
            return False
        # Reject encoded contacts, query strings, fragments and credential paths.
        # Ordinary spaces in a percent-encoded report title are fine.
        for _ in range(4):
            if (re.search(r'[?#<>@"\\\x00-\x1f\x7f]', text)
                    or re.search(r"(?:api[_-]?key|token|secret|password|ghp_|github_pat_)", text, re.I)
                    or re.search(r"/(?:auth(?:orization)?|credentials?|signature|key|passwd|cookie)(?:/|=)", text, re.I)):
                return False
            decoded = unquote(text, errors="strict")
            if decoded == text:
                return True
            text = decoded
    except ValueError:
        return False
    return False


def _pairs(items):
    result = {}
    # D.NZ is the public BIS policy series identifier in the vintage log.
    for key, value in items:
        if key in result or (key.strip().casefold() == "key" and value != "D.NZ"):
            raise ValueError
        result[key] = value
    return result


def _strings(value):
    if isinstance(value, dict):
        for key, child in value.items():
            yield key
            yield from _strings(child)
    elif isinstance(value, list):
        for child in value:
            yield from _strings(child)
    elif isinstance(value, str):
        yield value


def validate_outputs(files):
    """Stop the complete step on suspect content. Never log paths or payloads."""
    try:
        if not files:
            raise ValueError
        for name in files:
            path = Path(name)
            if path.is_symlink() or path.suffix not in {".json", ".csv"}:
                raise ValueError
            if not path.exists():  # Optional products may not have been generated.
                continue
            # The Japanese Ministry of Finance publishes this specific CSV
            # in Windows-31J. Decode it exactly as the source parser does.
            raw = path.read_text(encoding="cp932" if path.name == "mof_week.csv" else "utf-8-sig")
            if path.suffix == ".csv":
                _check(raw)
            else:
                document = json.loads(raw, object_pairs_hook=_pairs)
                if path.name == "cot_context.json":
                    from cot_context import decode_context
                    safe = decode_context(document)
                    if safe is None or safe["calendar_html"] != document["calendar_html"]:
                        raise ValueError
                for text in set(_strings(document)):
                    _check(text)
    except Exception:
        raise ValueError("PUBLICATION_CHECK_FAILED") from None


if __name__ == "__main__":
    try:
        validate_outputs(sys.argv[1:])
    except ValueError:
        raise SystemExit("PUBLICATION_CHECK_FAILED") from None
