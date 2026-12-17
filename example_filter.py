"""Public example of a per-client filter: modify the body or raise RejectRequest (403)."""

from router_filter import RejectRequest  # noqa: F401


def handle(endpoint: str, body: dict) -> dict:
    # body.pop("user", None)  |  body["temperature"] = 0.5  |  raise RejectRequest("content not allowed")
    return body
