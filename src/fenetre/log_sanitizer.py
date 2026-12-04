import logging
import re
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

SENSITIVE_URL_QUERY_KEYS = {
    "access_token",
    "api_key",
    "apikey",
    "auth",
    "key",
    "pass",
    "password",
    "passwd",
    "pwd",
    "secret",
    "session",
    "src",
    "token",
    "u",
    "p",
    "user",
    "username",
}
_URL_IN_TEXT_RE = re.compile(r"(?P<url>(?:https?|rtsps?)://[^\s'\"<>]+)")
_SENSITIVE_PAIR_RE = re.compile(
    r"(?i)(?P<prefix>(?:[?&;]|\b)"
    r"(?:access_token|api_key|apikey|auth|key|pass|password|passwd|pwd|secret"
    r"|session|src|token|user|username)=)"
    r"(?P<value>[^&;\s'\"<>]+)"
)

# Sunba's legacy snapshot CGI uses u= and p=; only match them as query
# parameters so ordinary text isn't touched.
_SHORT_QUERY_PAIR_RE = re.compile(r"(?P<prefix>[?&](?:u|p)=)(?P<value>[^&;\s'\"<>]+)")


def sanitize_url_for_logs(url: str) -> str:
    """Redact credentials and tokens from camera URLs before logging."""
    try:
        parts = urlsplit(str(url))
        netloc = parts.netloc
        if "@" in netloc:
            netloc = f"REDACTED@{netloc.rsplit('@', 1)[1]}"

        query = urlencode(
            [
                (
                    key,
                    "REDACTED" if key.lower() in SENSITIVE_URL_QUERY_KEYS else value,
                )
                for key, value in parse_qsl(parts.query, keep_blank_values=True)
            ],
            doseq=True,
        )
        return urlunsplit((parts.scheme, netloc, parts.path, query, parts.fragment))
    except Exception:
        return "<redacted-url>"


def sanitize_text_for_logs(value: str) -> str:
    """Redact credentials from URLs and URL-like key/value pairs in log text."""

    def replace_url(match):
        return sanitize_url_for_logs(match.group("url"))

    redacted = _URL_IN_TEXT_RE.sub(replace_url, str(value))
    redacted = _SHORT_QUERY_PAIR_RE.sub(r"\g<prefix>REDACTED", redacted)
    return _SENSITIVE_PAIR_RE.sub(r"\g<prefix>REDACTED", redacted)


def sanitize_bytes_for_logs(value: bytes) -> bytes:
    """Like sanitize_text_for_logs, for raw subprocess output (ffmpeg prints
    its input URL, credentials included)."""
    if not value:
        return value
    return sanitize_text_for_logs(value.decode("utf-8", "replace")).encode("utf-8")


_installed = False


def install_log_redaction() -> None:
    """Redact credentials from every log record, including tracebacks.

    Exception messages from requests/urllib3 quote the full camera URL, query
    string passwords included, so redacting at each call site isn't enough.
    A record factory sees every record from every logger before any handler
    formats it.
    """
    global _installed
    if _installed:
        return
    _installed = True
    previous_factory = logging.getLogRecordFactory()
    exception_formatter = logging.Formatter()

    def factory(*args, **kwargs):
        record = previous_factory(*args, **kwargs)
        try:
            message = record.getMessage()
        except Exception:
            return record
        clean = sanitize_text_for_logs(message)
        if clean != message or record.args:
            record.msg, record.args = clean, None
        if record.exc_info and not record.exc_text:
            try:
                record.exc_text = sanitize_text_for_logs(
                    exception_formatter.formatException(record.exc_info)
                )
            except Exception:
                pass
        if record.stack_info:
            record.stack_info = sanitize_text_for_logs(record.stack_info)
        return record

    logging.setLogRecordFactory(factory)
