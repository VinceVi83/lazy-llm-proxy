"""Pytest wiring for the lazy-llm-proxy suite: colored progress bar (FAKELLM_BAR), per-test recap, short tracebacks."""

from common.testlib.pytest_helpers import conftest_hooks

globals().update(conftest_hooks(bar_env="FAKELLM_BAR"))