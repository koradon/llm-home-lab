from dataclasses import replace

from llm_home_lab.backends.llamaserver import LlamaCPPServerBackend
from llm_home_lab.backends.pool import BackendPool
from llm_home_lab.registry.models import HostCapabilities

NODE_URL = "http://node-a.invalid:8080"


# Issue #179: a backend replaced because a field its factory reads has changed is closed.
async def test_a_backend_replaced_for_a_new_swap_mode_is_closed():
    pool = BackendPool(
        {
            "llamaserver": lambda caps: LlamaCPPServerBackend(
                caps.base_url, timeout=None, swap_mode=caps.swap_mode
            )
        }
    )
    capabilities = HostCapabilities(
        backend_type="llamaserver", context_window=8192, base_url=NODE_URL
    )
    first = pool.get("node-a", capabilities, NODE_URL)

    second = pool.get("node-a", replace(capabilities, swap_mode="router"), NODE_URL)
    await pool.wait_closed()

    assert isinstance(first, LlamaCPPServerBackend)
    assert isinstance(second, LlamaCPPServerBackend)
    assert (first.swap_mode, second.swap_mode) == ("none", "router")
    assert first._client.is_closed is True
    assert second._client.is_closed is False
