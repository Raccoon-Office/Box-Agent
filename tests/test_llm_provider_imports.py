"""Provider SDKs are imported only for the provider a process constructs."""

from __future__ import annotations

import subprocess
import sys
import textwrap

import pytest


def _run_fresh(script: str) -> None:
    # A fresh interpreter is essential: this test process has already imported both SDKs.
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", textwrap.dedent(script)],
        capture_output=True, text=True, encoding="utf-8", timeout=60,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_importing_acp_server_loads_no_provider_sdk() -> None:
    _run_fresh("""
        import sys
        import box_agent.acp
        loaded = {name for name in ("anthropic", "openai") if name in sys.modules}
        assert not loaded, loaded
    """)


@pytest.mark.parametrize(
    ("provider", "loaded", "skipped"),
    [("anthropic", "anthropic", "openai"), ("openai", "openai", "anthropic")],
)
def test_llm_client_imports_only_the_selected_provider_sdk(provider, loaded, skipped) -> None:
    _run_fresh(f"""
        import sys
        from box_agent.llm import LLMClient
        from box_agent.schema import LLMProvider
        client = LLMClient(api_key="test-key", provider=LLMProvider({provider!r}),
                           api_base="https://example.invalid", model="test-model")
        assert {loaded!r} in sys.modules
        assert {skipped!r} not in sys.modules, "unselected provider SDK was imported"
    """)


def test_provider_clients_remain_importable_from_llm_package() -> None:
    from box_agent.llm import AnthropicClient, OpenAIClient
    from box_agent.llm.anthropic_client import AnthropicClient as anthropic_impl
    from box_agent.llm.openai_client import OpenAIClient as openai_impl

    assert AnthropicClient is anthropic_impl
    assert OpenAIClient is openai_impl
