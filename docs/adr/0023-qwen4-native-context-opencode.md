# Advertise Qwen4's native context in OpenCode

## Status

accepted

## Context

The OpenCode provider advertises a 131072-token context for `qwen4-35b-a3b` and cuts a request after 300000 ms without headers or chunks, or 600000 ms in total. Splash 1.8.0 on a 32 GB Mac Mini serves the model's native window of 1048576 tokens when the splash command uses `--max-context 1024K` (`K` is 1024; `1M` is 1000000). A 1048469-token prompt recalled a fact from its start exactly in a 10-token completion. Time to first token was 1321 seconds, about 22 minutes, at about 793 tokens per second of prefill. Swap stayed flat and memory pressure stayed normal. A 128K prompt took about 88 seconds.

## Decision

We will set the checked-in `limit.context` for `qwen4-35b-a3b` to 1048576 and leave `limit.output` at 8192. We will set the provider `headerTimeout` and `chunkTimeout` to 1800000 ms and `timeout` to 3600000 ms. A streaming prefill may withhold headers until the first token or stay silent between chunks for the whole prefill, so both phase limits sit above the measured 1321 seconds. For the 60-minute time budget, the measured prefill took about 22 minutes and generating 8192 tokens at the measured decode rate of about 19 tokens per second would take about 7 minutes. Reserving all 8192 output tokens leaves at most 1040384 tokens for total input.

## Consequences

OpenCode advertises the full native window shared by input and output. A prompt near the window limit can take about 22 minutes before the first token. Ordinary sessions stay far below that because compaction and prompt caching keep the prompt well under the native window. The longer timeouts apply to every model on this provider. The checked-in provider advertises the target window independently of each Mini's live capacity. An eligible Mini that still reports 131072 can receive a prompt beyond its window, so rollout requires verifying the native per-model window on every eligible Mini after applying `--max-context 1024K`.

## Related

- [OpenCode gateway provider spec](../specs/20261210-opencode-gateway-provider.md)
- [OpenCode provider decision](0021-opencode-gateway-provider.md)
- [Setup and troubleshooting](../runbooks/opencode-qwen4-splash.md)
