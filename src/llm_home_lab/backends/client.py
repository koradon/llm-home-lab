"""Backend adapter for ``llm-home-lab-client`` node daemons (OpenAPI contract v1)."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

import httpx

from llm_home_lab.backends.base import (
    BackendChunk,
    BackendConnectionError,
    BackendConnectTimeoutError,
    BackendDeliveryUncertainError,
    BackendError,
    BackendHealth,
    BackendResponse,
    BackendResponseError,
    BackendTimeoutError,
    BackendUnreachableError,
    extract_cached_tokens,
)
from llm_home_lab.backends.http_stream import collect_completion, inference_response
from llm_home_lab.backends.llamaserver import (
    LlamaCPPServerBackend,
    ModelNotResidentError,
    RouterAttestation,
)
from llm_home_lab.chat.models import ChatCompletionRequest
from llm_home_lab.fleet.node_state import NodeState
from llm_home_lab.placement.model_ref import ModelRef, position_of

logger = logging.getLogger(__name__)

CONTRACT_VERSION = "1"
_SHA256_RE = re.compile(r"[0-9a-fA-F]{64}")


@dataclass(frozen=True)
class SplashAttestation:
    model_name: str
    build_id: str
    maximum_context_tokens: int
    slots: int
    kv_capacity_tokens: int | None
    kv_format: str | None
    hard_budget_bytes: int | None
    fixed_runtime_bytes: int | None
    dynamic_budget_bytes: int | None
    target_weights_bytes: int | None
    draft_weights_bytes: int | None
    memory_pressure: str | None
    thermal_state: str | None
    pins: dict[str, str | None]


class NodeClientError(BackendError):
    """A client-managed node refused or failed a control-plane operation."""

    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status_code = status_code
        self.code = code
        self.message = message


class NodeAuthenticationError(NodeClientError):
    """A client-managed node answered 401 or 403: reachable, but it refused our credentials."""


_AUTH_REFUSAL_STATUSES = frozenset({401, 403})


def _control_transport_error(exc: httpx.TransportError, what: str) -> BackendError:
    """Classify a failed node control request by whether the node can have seen it.

    A refused connection and a connect timeout fail before a request byte is written, so they
    raise the route-fault types. A pool timeout is also unsent but describes this gateway's own
    pool, so it names no route. Any other transport failure (a read timeout, a reset, a dropped
    connection) can hide a request the node acted on: the caller must read the node's status
    before deciding anything, and must not send the request again.
    """
    if isinstance(exc, httpx.ConnectTimeout):
        return BackendConnectTimeoutError(str(exc) or f"{what} connect timed out")
    if isinstance(exc, httpx.PoolTimeout):
        return BackendTimeoutError(str(exc) or f"{what} request timed out")
    if isinstance(exc, httpx.ConnectError):
        return BackendUnreachableError(str(exc) or f"{what} connection refused")
    return BackendDeliveryUncertainError(
        f"{what} may have reached the node and its reply was lost: {str(exc) or type(exc).__name__}"
    )


def _raise_if_auth_refused(response: httpx.Response) -> None:
    if response.status_code in _AUTH_REFUSAL_STATUSES:
        code, message = _extract_client_error(response)
        raise NodeAuthenticationError(response.status_code, code, message)


@dataclass(frozen=True)
class ClientModelEntry:
    id: str
    engine: str
    engine_kind: str
    presence: str
    weights_present: bool
    aliases: tuple[str, ...]
    context_window: int
    parallel: int
    tool_calling: bool
    estimated_ram_gb: float
    ram_measured: bool

    @property
    def ref(self) -> ModelRef:
        return ModelRef(self.id, self.aliases)


@dataclass(frozen=True)
class ClientPolicy:
    default_engine: str
    default_model: str
    default_holder_ttl_s: int
    drain_timeout_s: int
    warm_switch_timeout_s: int
    cold_warmup_timeout_s: int


@dataclass(frozen=True)
class ClientCapabilitiesSnapshot:
    contract_version: str
    catalog_revision: str
    node_id: str
    hardware: dict[str, Any]
    policy: ClientPolicy
    models: tuple[ClientModelEntry, ...]

    def find_model(self, name: str) -> ClientModelEntry | None:
        index = position_of([entry.ref for entry in self.models], name)
        return None if index is None else self.models[index]

    def find_engine_model(self, engine: str, model_id: str) -> ClientModelEntry | None:
        for entry in self.models:
            if entry.engine == engine and entry.id == model_id:
                return entry
        return None


@dataclass(frozen=True)
class ClientTransition:
    stage: str
    elapsed_s: float

    def to_dict(self) -> dict[str, object]:
        return {"stage": self.stage, "elapsed_s": self.elapsed_s}


@dataclass(frozen=True)
class ClientStatusSnapshot:
    contract_version: str
    catalog_revision: str
    state: NodeState
    ready: bool
    active_engine: str | None
    active_model: str | None
    engine_total_slots: int | None
    lab_in_flight: int
    foreign_in_flight: int
    external_load: bool
    memory_pressure: str
    swap_used_mb: int
    holder: str | None
    holder_expires_at: str | None
    transition: ClientTransition | None

    def __post_init__(self) -> None:
        # Callers may pass the wire text; the field always holds the enum so its predicates work.
        object.__setattr__(self, "state", NodeState(self.state))


class NodeClientBackend:
    """Talks to a single ``llm-home-lab-client`` node on its unified ``:8081`` port."""

    def __init__(
        self,
        base_url: str,
        timeout: float | None,
        *,
        bearer_token: str | None = None,
        max_retries: int = 2,
        connect_timeout: float = 10.0,
        health_timeout: float = 10.0,
        transport: httpx.AsyncBaseTransport | None = None,
        pool_timeout: float = 10.0,
        write_timeout: float = 60.0,
    ) -> None:
        self.backend_id = base_url
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._max_retries = max_retries
        self.connect_timeout = connect_timeout
        self.health_timeout = health_timeout
        self._bearer_token = bearer_token
        headers: dict[str, str] = {}
        if bearer_token:
            headers["Authorization"] = f"Bearer {bearer_token}"
        self._client = httpx.AsyncClient(
            base_url=self.base_url,
            headers=headers,
            timeout=httpx.Timeout(
                timeout, connect=connect_timeout, pool=pool_timeout, write=write_timeout
            ),
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def check_health(self) -> BackendHealth:
        try:
            response = await self._client.get("/health", timeout=self.health_timeout)
        except httpx.TransportError as exc:
            return BackendHealth(healthy=False, detail=str(exc))
        if response.status_code // 100 != 2:
            return BackendHealth(
                healthy=False, detail=f"status {response.status_code}: {response.text}"
            )
        return BackendHealth(healthy=True, detail="ok")

    async def get_capabilities(self) -> ClientCapabilitiesSnapshot | None:
        """Return the catalog, ``None`` when the node is unreachable or answers badly.

        Raises ``NodeAuthenticationError`` when the node refuses the credentials (401/403).
        """
        try:
            response = await self._client.get("/v1/node/capabilities", timeout=self.health_timeout)
        except httpx.TransportError:
            return None
        _raise_if_auth_refused(response)
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        return parse_capabilities(payload)

    async def get_status(self) -> ClientStatusSnapshot | None:
        """Return the node status, ``None`` when it is unreachable or answers badly.

        Raises ``NodeAuthenticationError`` when the node refuses the credentials (401/403).
        """
        try:
            return await self.fetch_status()
        except (BackendConnectionError, BackendTimeoutError):
            return None

    async def fetch_status(self) -> ClientStatusSnapshot | None:
        """Like ``get_status``, but a failed connection raises instead of reading as ``None``.

        A refused connection or a connect timeout raises the route-fault types, so a caller can
        tell a dead address from a node that answered badly (``None``).
        """
        try:
            response = await self._client.get("/v1/node/status", timeout=self.health_timeout)
        except httpx.ConnectTimeout as exc:
            raise BackendConnectTimeoutError(str(exc) or "status connect timed out") from exc
        except httpx.ConnectError as exc:
            raise BackendUnreachableError(str(exc) or "status connection refused") from exc
        except httpx.TimeoutException as exc:
            raise BackendTimeoutError(str(exc) or "status request timed out") from exc
        except httpx.TransportError as exc:
            raise BackendConnectionError(str(exc)) from exc
        _raise_if_auth_refused(response)
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        return parse_status(payload)

    async def switch_model(
        self,
        *,
        engine: str,
        model: str,
        holder: str,
        ttl_s: int | None = None,
        drain_timeout_s: int | None = None,
        warmup_timeout_s: int | None = None,
    ) -> tuple[int, ClientStatusSnapshot]:
        body: dict[str, object] = {"engine": engine, "model": model, "holder": holder}
        if ttl_s is not None:
            body["ttl_s"] = ttl_s
        if drain_timeout_s is not None:
            body["drain_timeout_s"] = drain_timeout_s
        if warmup_timeout_s is not None:
            body["warmup_timeout_s"] = warmup_timeout_s
        try:
            response = await self._client.post(
                "/v1/node/switch", json=body, timeout=self.health_timeout
            )
        except httpx.TransportError as exc:
            raise _control_transport_error(exc, "node switch") from exc
        if response.status_code not in (200, 202):
            _raise_if_auth_refused(response)
            code, message = _extract_client_error(response)
            raise NodeClientError(response.status_code, code, message)
        parsed = _parse_json_status(response)
        if parsed is None:
            # The node answered 200 or 202, so it took the switch; only the status is unreadable.
            raise BackendDeliveryUncertainError("node switch returned malformed status payload")
        return response.status_code, parsed

    async def vacate_node(
        self,
        *,
        holder: str,
        ttl_s: int,
    ) -> tuple[int, ClientStatusSnapshot]:
        """Ask the node to stop its engine for ``holder``; a repeat by that holder renews it.

        Raises ``BackendDeliveryUncertainError`` when the node may have acted on the request
        and its reply was lost: the caller must read the node's status, never send it again.
        """
        body: dict[str, object] = {"holder": holder, "ttl_s": ttl_s}
        try:
            response = await self._client.post(
                "/v1/node/vacate", json=body, timeout=self.health_timeout
            )
        except httpx.TransportError as exc:
            raise _control_transport_error(exc, "node vacate") from exc
        if response.status_code not in (200, 202):
            _raise_if_auth_refused(response)
            code, message = _extract_client_error(response)
            raise NodeClientError(response.status_code, code, message)
        parsed = _parse_json_status(response)
        if parsed is None:
            # The node answered 200 or 202, so it took the vacate; only the status is unreadable.
            raise BackendDeliveryUncertainError("node vacate returned malformed status payload")
        return response.status_code, parsed

    async def release_holder(
        self,
        *,
        holder: str,
        force: bool = False,
    ) -> tuple[int, ClientStatusSnapshot | None]:
        body: dict[str, object] = {"holder": holder, "force": force}
        try:
            response = await self._client.post(
                "/v1/node/release", json=body, timeout=self.health_timeout
            )
        except httpx.TransportError as exc:
            raise _control_transport_error(exc, "node release") from exc
        if response.status_code == 204:
            return 204, None
        if response.status_code == 202:
            return 202, _parse_json_status(response)
        _raise_if_auth_refused(response)
        code, message = _extract_client_error(response)
        raise NodeClientError(response.status_code, code, message)

    async def list_models(self) -> list[str] | None:
        try:
            status = await self.get_status()
        except NodeAuthenticationError:
            return None
        if status is None:
            return None
        if status.ready and status.active_model:
            return [status.active_model]
        return []

    async def complete(self, request: ChatCompletionRequest) -> BackendResponse:
        return await collect_completion(
            self._stream_chunks(request),
            model=request.model,
            backend_id=self.backend_id,
            logger=logger,
        )

    def stream(self, request: ChatCompletionRequest) -> AsyncIterator[BackendChunk]:
        return self._stream_chunks(request)

    async def _stream_chunks(self, request: ChatCompletionRequest) -> AsyncIterator[BackendChunk]:
        payload = request.backend_payload({"stream"}, keep_reasoning=True) | {
            "stream": True,
            "stream_options": {"include_usage": True},
        }
        attempts = self._max_retries + 1
        last_error: httpx.ConnectError | None = None

        for _ in range(attempts):
            received_any = False
            try:
                async with inference_response(self._client, payload) as response:
                    if response.status_code // 100 != 2:
                        body = await response.aread()
                        raise BackendResponseError(
                            response.status_code, body.decode(errors="replace")
                        )

                    async for line in response.aiter_lines():
                        if not line.startswith("data: "):
                            continue
                        data = line.removeprefix("data: ")
                        if data == "[DONE]":
                            return
                        parsed = json.loads(data)
                        choices = parsed.get("choices") or []
                        raw_usage = parsed.get("usage")
                        chunk_usage = _normalize_usage(raw_usage)

                        if choices:
                            choice = choices[0]
                            delta = choice.get("delta") or {}
                            reasoning = delta.get("reasoning_content") or None
                            # A drop after a role-only delta leaves the reply unseen. So does
                            # one after reasoning when the caller waits for the whole reply;
                            # a streaming caller has already received that reasoning.
                            if (
                                delta.get("content")
                                or delta.get("tool_calls")
                                or (reasoning and request.stream)
                                or choice.get("finish_reason") is not None
                            ):
                                received_any = True
                            yield BackendChunk(
                                content=delta.get("content") or "",
                                finish_reason=choice.get("finish_reason"),
                                usage=chunk_usage,
                                tool_calls=delta.get("tool_calls"),
                                reasoning_content=reasoning,
                            )
                        elif chunk_usage is not None:
                            yield BackendChunk(content="", finish_reason=None, usage=chunk_usage)
                return
            except httpx.ConnectTimeout as exc:
                # httpcore raises it before it writes a request byte, so the chat counts as
                # never sent: the gateway may carry it over another route.
                logger.error("backend %s connect timed out: %s", self.backend_id, exc)
                raise BackendConnectTimeoutError(str(exc) or "backend connect timed out") from exc
            except httpx.PoolTimeout as exc:
                # Also raised before a byte is written, but it describes this gateway's own
                # connection pool, not the network path, so no other route is tried.
                logger.error("backend %s request timed out: %s", self.backend_id, exc)
                raise BackendTimeoutError(str(exc) or "backend request timed out") from exc
            except httpx.TimeoutException as exc:
                # A read or write timeout leaves open whether the node took the chat.
                if received_any:
                    logger.error("backend %s request timed out: %s", self.backend_id, exc)
                    raise BackendTimeoutError(str(exc) or "backend request timed out") from exc
                logger.error("backend %s delivery uncertain: %s", self.backend_id, exc)
                raise BackendDeliveryUncertainError(
                    f"chat may have reached {self.backend_id} and timed out before the "
                    f"first visible output: {str(exc) or type(exc).__name__}"
                ) from exc
            except httpx.ConnectError as exc:
                # Only a refused connection is safe to send again at the same address.
                last_error = exc
                continue
            except httpx.TransportError as exc:
                if received_any:
                    logger.error(
                        "backend %s connection failed mid-stream: %s", self.backend_id, exc
                    )
                    raise BackendConnectionError(str(exc)) from exc
                logger.error("backend %s delivery uncertain: %s", self.backend_id, exc)
                raise BackendDeliveryUncertainError(
                    f"chat may have reached {self.backend_id} and the reply was lost: "
                    f"{str(exc) or type(exc).__name__}"
                ) from exc

        logger.error(
            "backend %s unreachable after %d attempts: %s", self.backend_id, attempts, last_error
        )
        raise BackendUnreachableError(str(last_error)) from last_error

    def _router_helper(self) -> LlamaCPPServerBackend:
        # The node proxies llama-server's router endpoints, so the router calls run over this
        # backend's own client, with its connections and Authorization header.
        return LlamaCPPServerBackend(
            self.base_url,
            timeout=self.timeout,
            max_retries=self._max_retries,
            connect_timeout=self.connect_timeout,
            health_timeout=self.health_timeout,
            swap_mode="router",
            client=self._client,
        )

    async def attest_router(
        self, aliases: set[str], check_lease: Callable[[], None]
    ) -> RouterAttestation:
        return await self._router_helper().attest_router(aliases, check_lease)

    async def count_input_tokens(
        self, request: ChatCompletionRequest, check_lease: Callable[[], None]
    ) -> int:
        # The count covers the reasoning because the chat itself sends it to this node.
        return await self._router_helper().count_input_tokens(
            request, check_lease, keep_reasoning=True
        )

    async def attest_splash(self, check_lease: Callable[[], None]) -> SplashAttestation:
        try:
            response = await self._client.get("/status", timeout=self.health_timeout)
        except httpx.TimeoutException as exc:
            raise BackendTimeoutError("splash runtime status timed out") from exc
        except httpx.TransportError as exc:
            raise BackendConnectionError("splash runtime status unreachable") from exc
        check_lease()
        if response.status_code != 200:
            raise BackendError("splash runtime status unavailable")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BackendError("splash runtime status returned invalid JSON") from exc
        return _parse_splash_status(payload)

    async def count_splash_input_tokens(
        self,
        request: ChatCompletionRequest,
        canonical_model: str,
        check_lease: Callable[[], None],
    ) -> int:
        attestation = await self.attest_splash(check_lease)
        if attestation.model_name not in (canonical_model, request.model):
            raise ModelNotResidentError("requested model is not resident on the leased splash node")

        body: dict[str, Any] = {
            "model": canonical_model,
            "messages": [msg.model_dump(exclude_none=True) for msg in request.messages],
        }
        if request.tools is not None:
            body["tools"] = request.tools
        if request.tool_choice is not None:
            body["tool_choice"] = request.tool_choice
        if request.chat_template_kwargs is not None:
            body["chat_template_kwargs"] = request.chat_template_kwargs
        if request.reasoning_effort is not None:
            body["reasoning_effort"] = request.reasoning_effort

        try:
            response = await self._client.post(
                "/v1/chat/completions/count_tokens",
                json=body,
                timeout=self.health_timeout,
            )
        except httpx.TimeoutException as exc:
            raise BackendTimeoutError("splash input token count timed out") from exc
        except httpx.TransportError as exc:
            raise BackendConnectionError("splash input token count unreachable") from exc
        check_lease()
        if response.status_code != 200:
            raise BackendError("splash input token count unavailable")
        try:
            payload = response.json()
        except ValueError as exc:
            raise BackendError("splash input token count returned invalid JSON") from exc
        tokens = payload.get("input_tokens") if isinstance(payload, dict) else None
        if type(tokens) is not int or tokens <= 0:
            raise BackendError("splash did not return a valid input_tokens count")
        return tokens


def _sha256_pin(value: object) -> str | None:
    if isinstance(value, str) and _SHA256_RE.fullmatch(value):
        return value.lower()
    return None


def _pos_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def _nonneg_int(value: object) -> int | None:
    return value if type(value) is int and value >= 0 else None


def _parse_splash_status(payload: object) -> SplashAttestation:
    if not isinstance(payload, dict) or payload.get("ready") is not True:
        raise BackendError("splash engine is not ready")

    max_ctx = _pos_int(payload.get("maximum_context_tokens"))
    if max_ctx is None:
        raise BackendError("splash status missing maximum_context_tokens")

    instance = payload.get("instance")
    instance_model = instance.get("model") if isinstance(instance, dict) else None
    memory_plan = payload.get("memory_plan")
    plan_model_obj = memory_plan.get("model") if isinstance(memory_plan, dict) else None
    plan_model = plan_model_obj.get("model_name") if isinstance(plan_model_obj, dict) else None
    if (
        isinstance(instance_model, str)
        and instance_model
        and isinstance(plan_model, str)
        and plan_model
        and instance_model != plan_model
    ):
        raise BackendError("splash status reported conflicting model identities")
    model_name = (
        instance_model
        if isinstance(instance_model, str) and instance_model
        else (plan_model if isinstance(plan_model, str) and plan_model else None)
    )
    if model_name is None:
        raise BackendError("splash status missing model identity")

    budget = memory_plan.get("budget") if isinstance(memory_plan, dict) else None
    if not isinstance(budget, dict):
        raise BackendError("splash status missing memory budget")
    slots = _pos_int(budget.get("maximum_batch_width"))
    if slots is None:
        raise BackendError("splash status missing maximum_batch_width")

    identity = payload.get("identity")
    cache_id = identity.get("cache") if isinstance(identity, dict) else None
    kv_id = identity.get("kv") if isinstance(identity, dict) else None
    build_id = cache_id.get("build_id") if isinstance(cache_id, dict) else None
    if not isinstance(build_id, str) or not build_id:
        raise BackendError("splash status missing build_id")

    kv_format = kv_id.get("format") if isinstance(kv_id, dict) else None
    memory_pressure = payload.get("memory_pressure")
    thermal_state = payload.get("thermal_state")
    pins: dict[str, str | None] = {
        "weights": _sha256_pin(
            kv_id.get("target_model_sha256") if isinstance(kv_id, dict) else None
        ),
        "tokenizer": None,
        "chat_template": None,
        "launch_config": _sha256_pin(
            cache_id.get("loaded_model_layout_sha256") if isinstance(cache_id, dict) else None
        ),
    }
    return SplashAttestation(
        model_name=model_name,
        build_id=build_id,
        maximum_context_tokens=max_ctx,
        slots=slots,
        kv_capacity_tokens=_pos_int(budget.get("kv_capacity_tokens")),
        kv_format=kv_format if isinstance(kv_format, str) else None,
        hard_budget_bytes=_nonneg_int(budget.get("hard_budget_bytes")),
        fixed_runtime_bytes=_nonneg_int(budget.get("fixed_runtime_bytes")),
        dynamic_budget_bytes=_nonneg_int(budget.get("dynamic_budget_bytes")),
        target_weights_bytes=_nonneg_int(budget.get("target_weights_bytes")),
        draft_weights_bytes=_nonneg_int(budget.get("draft_weights_bytes")),
        memory_pressure=memory_pressure if isinstance(memory_pressure, str) else None,
        thermal_state=thermal_state if isinstance(thermal_state, str) else None,
        pins=pins,
    )


def _int_or_zero(value: object) -> int:
    return int(value) if isinstance(value, int) and not isinstance(value, bool) else 0


def _normalize_usage(raw: object) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    normalized: dict[str, Any] = {
        "prompt_tokens": _int_or_zero(raw.get("prompt_tokens")),
        "completion_tokens": _int_or_zero(raw.get("completion_tokens")),
    }
    cached_tokens = extract_cached_tokens(raw)
    if cached_tokens is not None:
        normalized["prompt_tokens_details"] = {"cached_tokens": cached_tokens}
    return normalized


def _extract_client_error(response: httpx.Response) -> tuple[str, str]:
    try:
        payload = response.json()
    except ValueError:
        return f"http_{response.status_code}", response.text or f"HTTP {response.status_code}"
    if isinstance(payload, dict):
        err = payload.get("error")
        if isinstance(err, dict):
            code = err.get("code")
            message = err.get("message")
            if isinstance(code, str) and isinstance(message, str):
                return code, message
    return f"http_{response.status_code}", response.text or f"HTTP {response.status_code}"


def _parse_json_status(response: httpx.Response) -> ClientStatusSnapshot | None:
    try:
        payload = response.json()
    except ValueError:
        return None
    return parse_status(payload)


def parse_capabilities(payload: object) -> ClientCapabilitiesSnapshot | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("contract_version") != CONTRACT_VERSION:
        return None
    catalog_revision = payload.get("catalog_revision")
    node_id = payload.get("node_id")
    hardware = payload.get("hardware")
    raw_policy = payload.get("policy")
    raw_engines = payload.get("engines")
    if (
        not isinstance(catalog_revision, str)
        or not isinstance(node_id, str)
        or not isinstance(hardware, dict)
        or not isinstance(raw_policy, dict)
        or not isinstance(raw_engines, list)
    ):
        return None

    try:
        policy = ClientPolicy(
            default_engine=str(raw_policy["default_engine"]),
            default_model=str(raw_policy["default_model"]),
            default_holder_ttl_s=int(raw_policy["default_holder_ttl_s"]),
            drain_timeout_s=int(raw_policy["drain_timeout_s"]),
            warm_switch_timeout_s=int(raw_policy["warm_switch_timeout_s"]),
            cold_warmup_timeout_s=int(raw_policy["cold_warmup_timeout_s"]),
        )
    except (KeyError, TypeError, ValueError):
        return None

    models: list[ClientModelEntry] = []
    for engine_obj in raw_engines:
        if not isinstance(engine_obj, dict):
            continue
        engine_name = engine_obj.get("name")
        engine_kind = engine_obj.get("kind")
        raw_models = engine_obj.get("models")
        if (
            not isinstance(engine_name, str)
            or not isinstance(engine_kind, str)
            or not isinstance(raw_models, list)
        ):
            continue
        for item in raw_models:
            if not isinstance(item, dict):
                continue
            try:
                raw_aliases = item.get("aliases", [])
                aliases = (
                    tuple(str(a) for a in raw_aliases if isinstance(a, str))
                    if isinstance(raw_aliases, list)
                    else ()
                )
                models.append(
                    ClientModelEntry(
                        id=str(item["id"]),
                        engine=engine_name,
                        engine_kind=engine_kind,
                        presence=str(item["presence"]),
                        weights_present=bool(item["weights_present"]),
                        aliases=aliases,
                        context_window=int(item["context_window"]),
                        parallel=int(item["parallel"]),
                        tool_calling=bool(item["tool_calling"]),
                        estimated_ram_gb=float(item["estimated_ram_gb"]),
                        ram_measured=bool(item["ram_measured"]),
                    )
                )
            except (KeyError, TypeError, ValueError):
                continue

    return ClientCapabilitiesSnapshot(
        contract_version=CONTRACT_VERSION,
        catalog_revision=catalog_revision,
        node_id=node_id,
        hardware=dict(hardware),
        policy=policy,
        models=tuple(models),
    )


def parse_status(payload: object) -> ClientStatusSnapshot | None:
    if not isinstance(payload, dict):
        return None
    if payload.get("contract_version") != CONTRACT_VERSION:
        return None
    try:
        raw_transition = payload.get("transition")
        transition: ClientTransition | None = None
        if isinstance(raw_transition, dict):
            stage = raw_transition.get("stage")
            elapsed = raw_transition.get("elapsed_s")
            if isinstance(stage, str) and isinstance(elapsed, int | float):
                transition = ClientTransition(stage=stage, elapsed_s=float(elapsed))

        raw_slots = payload.get("engine_total_slots")
        slots = (
            int(raw_slots)
            if isinstance(raw_slots, int) and not isinstance(raw_slots, bool)
            else None
        )
        active_engine = payload.get("active_engine")
        active_model = payload.get("active_model")
        holder = payload.get("holder")
        holder_expires_at = payload.get("holder_expires_at")
        return ClientStatusSnapshot(
            contract_version=CONTRACT_VERSION,
            catalog_revision=str(payload["catalog_revision"]),
            state=NodeState(str(payload["state"])),
            ready=bool(payload["ready"]),
            active_engine=active_engine if isinstance(active_engine, str) else None,
            active_model=active_model if isinstance(active_model, str) else None,
            engine_total_slots=slots,
            lab_in_flight=int(payload["lab_in_flight"]),
            foreign_in_flight=int(payload["foreign_in_flight"]),
            external_load=bool(payload["external_load"]),
            memory_pressure=str(payload["memory_pressure"]),
            swap_used_mb=int(payload["swap_used_mb"]),
            holder=holder if isinstance(holder, str) else None,
            holder_expires_at=holder_expires_at if isinstance(holder_expires_at, str) else None,
            transition=transition,
        )
    except (KeyError, TypeError, ValueError):
        return None
