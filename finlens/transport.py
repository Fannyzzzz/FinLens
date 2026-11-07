"""Bounded JSON-only transport, no arbitrary URLs from model/tool arguments."""
import json
import urllib.error
import urllib.parse
import urllib.request


class TransportError(RuntimeError):
    pass


def is_transient_error(exc):
    """Transport classifications, not semantic guesses about a user's request."""
    return isinstance(exc, (TimeoutError, ConnectionError)) or (
        isinstance(exc, TransportError) and str(exc) in {
            "network_or_timeout_error", "http_status_408", "http_status_429",
            "http_status_500", "http_status_502", "http_status_503", "http_status_504"})


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Do not forward credentials to redirect targets.
        raise TransportError("redirect_disabled")


def post_json(url, payload, api_key, timeout, max_bytes=2_000_000):
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.password:
        raise TransportError("HTTPS endpoint without URL credentials required")
    headers = {"Content-Type": "application/json"}
    if api_key:
        headers["Authorization"] = "Bearer " + api_key
    request = urllib.request.Request(
        url, data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers, method="POST")
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=timeout) as response:
            raw = response.read(max_bytes + 1)
            if len(raw) > max_bytes:
                raise TransportError("response_size_limit")
        result = json.loads(raw)
        if not isinstance(result, dict):
            raise TransportError("expected_json_object")
        return result
    except urllib.error.HTTPError as exc:
        # Do not log response bodies, URLs, request headers, or credentials.
        raise TransportError("http_status_%d" % exc.code) from None
    except (urllib.error.URLError, TimeoutError, OSError):
        raise TransportError("network_or_timeout_error") from None
    except (ValueError, UnicodeError):
        raise TransportError("invalid_response_json") from None
