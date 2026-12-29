# Providers

Every provider is an adapter implementing the same interface
(`loki/providers/base.py`):

```python
discover(deep: bool) -> ProviderStatus      # installed? running? which models?
health() -> bool
list_models() -> list[ModelInfo]
load(model) / unload(model)                 # no-op when the provider has no load step
generate(model, messages, **opts) -> GenerationResult
stream(model, messages, **opts) -> Iterator[dict]
embed(model, texts) -> list[list[float]]    # raises CapabilityNotSupported if absent
start_runtime() / stop_runtime()            # only when LOKI may manage the process
```

`ProviderStatus.usable` means: reachable **and** at least one model, or reachable
and able to list models. Discovery errors are attached, never raised, so one
broken provider cannot stop the others.

## Detection matrix

| Provider | Binary / install evidence | API evidence | Model source | LOKI can start it? |
|---|---|---|---|---|
| **Ollama** | `ollama` on PATH, `/usr/local/bin`, `~/.ollama`, `%LOCALAPPDATA%\Programs\Ollama` | `GET /api/tags`, `/api/ps`, `/api/version` | `/api/tags`, manifests + blobs on disk (size/quant from GGUF headers) | yes — `ollama serve` (only if not already responding) |
| **LM Studio** | `lms` CLI, app bundles, `~/.lmstudio`, `~/.cache/lm-studio` | `GET /api/v0/models` (native, richer), fallback `GET /v1/models` | native endpoint + `lms ls --json`, LM Studio model dirs | yes — `lms server start` when the `lms` CLI exists |
| **llama.cpp** | `llama-server` / `server` on PATH or in `~/llama.cpp/build/bin` | `GET /v1/models`, `GET /health` | GGUF files in configured + known directories | yes — supervised `llama-server --model … --port …` |
| **LocalAI** | `local-ai` binary, `~/localai`, docker hints | `GET /v1/models` | `/v1/models` | only if a local binary is known; otherwise external |
| **KoboldCpp** | `koboldcpp` binary, `~/koboldcpp` | `GET /v1/models`, `/api/v1/model` | `/v1/models` + model dirs | yes — `koboldcpp --model … --port …` |
| **Jan** | `jan` binary / app dirs | `GET /v1/models` on 1337 | `/v1/models` | no (Jan owns its own server; LOKI uses it when running) |
| **Generic OpenAI-compatible** | user config | `GET /v1/models` | `/v1/models` | no (external service) |
| **Custom endpoints** | config `providers.custom` | `GET <base>/models` | `/models` | no |
| **OpenAI / Groq / Together / OpenRouter** | API key in env/config | **never probed without consent** | `/models` once enabled | no (hosted) |

Environment overrides honoured during discovery: `OLLAMA_HOST`,
`LMSTUDIO_HOME`, `LOKI_LLAMACPP_MODEL_DIR`, `LOKI_EXTRA_MODEL_DIRS`,
`OPENAI_API_KEY`, `GROQ_API_KEY`, `TOGETHER_API_KEY`, `OPENROUTER_API_KEY`.

## Behaviour notes (exact)

* **Ollama** — `discover` reads `/api/tags` for models and `/api/ps` for loaded
  ones; `deep` additionally calls `/api/show` per model (family, parameters,
  context length, template) and parses manifests for on-disk sizes. `load`
  issues a 1-token `/api/chat` warm-up because Ollama loads lazily; the real
  inference test follows. `/api/embed` is used for memory embeddings; if the
  running Ollama predates it the capability is reported as unsupported instead
  of silently degrading.
* **LM Studio** — prefers the native `/api/v0/models` (carries `type`,
  `quantization`, `max_context_length`, `state`). `load`/`unload` use
  `lms load`/`lms unload`, and only when the CLI is present. Without `lms`,
  LOKI reads state and generates but reports `managed_by_loki=False`.
* **llama.cpp** — models are GGUF files discovered on disk, so LOKI can select a
  model **and** launch `llama-server` for it. One server serves one model, so a
  model switch restarts the process (recorded as
  `restart_required_for_model_switch`). Health checks poll `/health`, then
  `/v1/models`.
* **KoboldCpp** — OpenAI-compatible `/v1`; only started when a local binary and
  a GGUF model are both known.
* **Cloud** — `requires_consent = True`. Without `config.cloud_enabled` and a
  key, `discover()` returns a status with `error="cloud inference is disabled"`
  and **no network request is made**. With consent, `/models` is queried and
  models appear with `is_cloud=True`; the selector can then use them (and marks
  the conversation degraded-free but cloud-sourced in the reply metadata).
  Revoking consent immediately removes them from selection.

## Adding a provider

1. Subclass `ProviderAdapter` (or `OpenAICompatibleAdapter` if it speaks `/v1`).
2. Implement `discover`, `list_models`, `generate`, `stream` (+ `load`,
   `start_runtime`, `embed` when applicable).
3. Register it in `loki/providers/registry.py::CONSTRUCTORS`.
4. Add a test with a faithful fake HTTP server (`tests/support/fake_servers.py`).

No provider may simulate success: if an endpoint is unreachable, the status must
carry the real error and `reachable=False`.
