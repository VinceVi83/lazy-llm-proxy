"""Pytest wiring for the lazy-llm-proxy suite: colored progress bar (PROGRESS_BAR), per-test recap, short tracebacks, and rpi-mode deselection."""

from common.testlib.pytest_helpers import conftest_hooks

_hooks = conftest_hooks(bar_env="PROGRESS_BAR")
globals().update(_hooks)

# rpi mode: 127.0.0.1:<llm_gateway.port> is served by rpi-proxy.py (pure forwarder +
# WOL, no local router auth). The tests below exercise llm_proxy.py (normal mode,
# AI PC side): local 401s, router.yaml clients/filters, requests.log. They are
# deselected on the Pi side so the suite reflects what actually runs where.
CFG_ROUTER_LOCAL_TESTS = {
    "test_router_untrusted_ip_without_key_returns_401",
    "test_router_untrusted_ip_with_valid_key_reaches_engine",
    "test_router_filter_rewrites_2_plus_2_prompt",
}


def _rpi_mode() -> bool:
    # /proxy-health exists only in rpi-proxy.py; llm_proxy.py answers 404 (normal mode).
    import httpx

    from common.conf_manager import cfg

    try:
        response = httpx.get(f"http://127.0.0.1:{cfg.common.llm_gateway.port}/proxy-health", timeout=5)
        return response.status_code == 200 and "audio_mode" in response.json()
    except (httpx.HTTPError, OSError, ValueError):
        return False


def pytest_collection_modifyitems(session, config, items):
    if _rpi_mode():
        kept = [item for item in items if item.name not in CFG_ROUTER_LOCAL_TESTS]
        dropped = len(items) - len(kept)
        items[:] = kept
        if dropped:
            print(f"[rpi mode] {dropped} router-local test(s) deselected (they target llm_proxy.py, normal mode)")
    _hooks["pytest_collection_modifyitems"](session, config, items)