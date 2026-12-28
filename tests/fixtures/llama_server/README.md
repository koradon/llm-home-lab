# Recorded llama-server replies

Streamed `/v1/chat/completions` replies of `llama-server` b10964 serving Gemma 4 E4B (QAT q4_0) with
`--jinja`, thinking on and `stream_options.include_usage`. Each event keeps only `choices` and `usage`.

| File | Prompt |
| --- | --- |
| `gemma-4-e4b-thinking.sse` | A short time calculation, answered with text. |
| `gemma-4-e4b-thinking-tool-call.sse` | A weather question with a `get_weather` tool. |
