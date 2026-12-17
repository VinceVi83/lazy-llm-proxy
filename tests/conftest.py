"""Pytest wiring for the lazy-llm-proxy suite: colored progress bar (PROGRESS_BAR), per-test recap, short tracebacks, and rpi-mode deselection."""

from common.testlib.pytest_helpers import conftest_hooks

_hooks = conftest_hooks(bar_env="PROGRESS_BAR")
globals().update(_hooks)

# Router-local tests target llm_proxy.py (normal mode), not rpi-proxy.py.
CFG_ROUTER_LOCAL_TESTS = {
    "test_router_untrusted_ip_without_key_returns_401",
    "test_router_untrusted_ip_with_valid_key_reaches_engine",
    "test_router_filter_rewrites_2_plus_2_prompt",
}


def _rpi_mode() -> bool:
    # llm_gateway.mode (stamped by linux/rpi/install.sh); absent = normal mode.
    from common.conf_manager import cfg

    mode = str(getattr(cfg.common.llm_gateway, "mode", "") or "").strip().lower()
    return mode == "rpi"


def pytest_collection_modifyitems(session, config, items):
    if _rpi_mode():
        kept = [item for item in items if item.name not in CFG_ROUTER_LOCAL_TESTS]
        dropped = len(items) - len(kept)
        items[:] = kept
        if dropped:
            print(f"[rpi mode] {dropped} router-local test(s) deselected (they target llm_proxy.py, normal mode)")
    _hooks["pytest_collection_modifyitems"](session, config, items)