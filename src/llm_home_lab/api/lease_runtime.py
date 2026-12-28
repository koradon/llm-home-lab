import hashlib
import json
from functools import cache
from pathlib import Path

from llm_home_lab.backends.base import BackendError
from llm_home_lab.backends.client import (
    ClientCapabilitiesSnapshot,
    ClientStatusSnapshot,
    SplashAttestation,
)
from llm_home_lab.backends.llamaserver import MODEL_PIN_FIELDS, RouterAttestation
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.leases.models import LeaseSettings
from llm_home_lab.registry.models import HostInfo

# These are the fixed keys, aliases and identity labels in the lease runtime protocol.
CANONICAL_MODELS = {
    "e4b": ("gemma-4-e4b", "gemma-4-e4b"),
    "gemma26": ("gemma-4-26B-A4B-it", "Gemma 4 26B-A4B-it UD-Q4_K_M"),
    "hy": ("Hy-MT2-30B-A3B", "Hy-MT2-30B-A3B Q4_K_M"),
    "euro": ("EuroLLM-22B-Instruct-2512", "EuroLLM-22B-Instruct-2512 Q4_K_M"),
}
CANONICAL_MODEL_ALIASES = frozenset(alias for alias, _ in CANONICAL_MODELS.values())


@cache
def gateway_build() -> str:
    # Fingerprint the installed package, including editable and image builds
    # without release-version changes or a Git checkout.
    package = Path(__file__).resolve().parents[1]
    sources = {
        source.relative_to(package).as_posix(): hashlib.sha256(source.read_bytes()).hexdigest()
        for source in package.rglob("*.py")
    }
    return "sha256:" + hashlib.sha256(json.dumps(sources, sort_keys=True).encode()).hexdigest()


def runtime_body(
    host: HostInfo,
    attestation: RouterAttestation,
    build: str,
    settings: LeaseSettings,
    autoload_models: set[str],
    client_models: dict[str, tuple[int, int]] | None = None,
) -> dict[str, object]:
    caps = host.capabilities
    models = {}
    for key, (alias, identity) in CANONICAL_MODELS.items():
        if caps.allowed_models is not None and alias not in caps.allowed_models:
            continue
        if (
            alias not in attestation.model_pins
            and alias not in (caps.model_limits or {})
            and alias not in (caps.allowed_models or [])
            and alias not in (client_models or {})
        ):
            continue
        if client_models is not None and alias in client_models:
            slots, context = client_models[alias]
        else:
            slots = host.effective_max_concurrent_requests(alias)
            context = host.effective_context_window(alias)
        models[key] = {
            "identity": identity,
            "alias": alias,
            "context": context,
            "slot_class": f"{slots}x{context}",
            "pins": attestation.model_pins.get(alias, dict.fromkeys(MODEL_PIN_FIELDS)),
            "slots": slots,
            "autoload": alias in autoload_models and alias in attestation.model_pins,
        }
    return {
        "schema": "lease-runtime-v1",
        "host_id": host.host_id,
        "backend_type": caps.backend_type,
        "router_max_resident_models": attestation.max_resident_models,
        # The llama-server adapter forwards the generation fields accepted by this model.
        "forwards_seed": "seed" in ChatCompletionRequest.model_fields,
        "gateway": build,
        "llama_server": attestation.build,
        "lease_settings": {
            "ttl_seconds": int(settings.ttl.total_seconds()),
            "max_ceiling_seconds": int(settings.max_ceiling.total_seconds()),
            "min_active_nodes": settings.min_active_nodes,
        },
        "models": models,
    }


def _is_splash_profile(model_id: str) -> bool:
    # Splash names its own models OWNER/REPO[:QUANT]. A launch profile, which runs such a model
    # with an adapter under a name of its own, has no owner in its id. The node contract does
    # not mark profiles, so the id is the only sign.
    return "/" not in model_id


def may_run_splash_profile(
    capabilities: ClientCapabilitiesSnapshot | None, polled: ClientStatusSnapshot | None
) -> bool:
    """Whether the node's catalog lists a launch profile or its last status names one. The
    catalog alone is not enough: it may be unread, or older than the profile."""
    listed = capabilities is not None and any(
        entry.engine == "splash" and _is_splash_profile(entry.id) for entry in capabilities.models
    )
    active = polled.active_model if polled is not None else None
    return listed or (active is not None and _is_splash_profile(active))


def resident_splash_model(
    capabilities: ClientCapabilitiesSnapshot | None,
    status: ClientStatusSnapshot | None,
    attestation: SplashAttestation,
) -> str:
    """The catalog id of the model a node with launch profiles runs.

    Splash attests the base model whichever profile it was started with, so only the node knows
    the profile. The two must agree: a profile or a base the node's catalog does not list is
    refused, and so is a node that names no model.
    """
    active = status.active_model if status is not None else None
    if status is None or not status.ready or status.active_engine != "splash" or active is None:
        raise BackendError("leased node did not confirm its splash model")
    if not _is_splash_profile(active) or active == attestation.model_name:
        return attestation.model_name
    if capabilities is None:
        raise BackendError("the catalog of the leased node has not been read")
    base = capabilities.find_engine_model("splash", attestation.model_name)
    if (
        capabilities.find_engine_model("splash", active) is None
        or base is None
        or _is_splash_profile(base.id)
    ):
        raise BackendError("splash runs a base model that does not match the node's profile")
    return active


def splash_runtime_body(
    host: HostInfo,
    attestation: SplashAttestation,
    build: str,
    settings: LeaseSettings,
    model: str,
    aliases: tuple[str, ...] = (),
) -> dict[str, object]:
    model_key = aliases[0] if aliases else model
    base = {} if model == attestation.model_name else {"base_model": attestation.model_name}
    return {
        "schema": "lease-runtime-v1",
        "host_id": host.host_id,
        "backend_type": host.capabilities.backend_type,
        "active_engine": "splash",
        "router_max_resident_models": 1,
        "forwards_seed": "seed" in ChatCompletionRequest.model_fields,
        "gateway": build,
        "llama_server": None,
        "splash": {
            "build_id": attestation.build_id,
            "maximum_context_tokens": attestation.maximum_context_tokens,
            "kv_capacity_tokens": attestation.kv_capacity_tokens,
            "kv_format": attestation.kv_format,
            "maximum_batch_width": attestation.slots,
            "hard_budget_bytes": attestation.hard_budget_bytes,
            "fixed_runtime_bytes": attestation.fixed_runtime_bytes,
            "dynamic_budget_bytes": attestation.dynamic_budget_bytes,
            "target_weights_bytes": attestation.target_weights_bytes,
            "draft_weights_bytes": attestation.draft_weights_bytes,
            "memory_pressure": attestation.memory_pressure,
            "thermal_state": attestation.thermal_state,
        },
        "lease_settings": {
            "ttl_seconds": int(settings.ttl.total_seconds()),
            "max_ceiling_seconds": int(settings.max_ceiling.total_seconds()),
            "min_active_nodes": settings.min_active_nodes,
        },
        "models": {
            model_key: {
                "identity": model,
                "alias": model,
                **base,
                "aliases": list(aliases),
                "context": attestation.maximum_context_tokens,
                "slot_class": f"{attestation.slots}x{attestation.maximum_context_tokens}",
                "pins": dict(attestation.pins),
                "slots": attestation.slots,
                "autoload": False,
            }
        },
    }
