# Testing LOKI

```bash
python3 -m unittest discover -s tests -t .        # everything
python3 -m unittest tests.test_web -v             # one module
```

Current status: **183 tests, all passing, ~37 s, no network access, no GPU.**

| Module | Tests | Covers |
|---|---|---|
| `tests/test_config.py` | 13 | defaults, validation, persistence, migrations, profiles, cloud flags |
| `tests/test_providers.py` | 18 | all adapters against fake APIs: discovery, models, generate, stream, embed, cloud consent |
| `tests/test_discovery_selection.py` | 26 | registry dedupe, compatibility, budgets, profiles, preference, preview |
| `tests/test_runtime.py` | 29 | supervisor spawn/reuse/stop/identity, lifecycle transitions, resource monitor, manager recovery |
| `tests/test_services.py` | 50 | database, migrations, FTS, audit chain, guardian, memory, conversations, tools, REA, notifications, background, websocket, phone, diagnostics |
| `tests/test_app.py` | 14 | full startup pipeline: first run, degraded run, fast second run, service order, progress, shutdown |
| `tests/test_web.py` | 22 | HTTP API, SSE, WebSocket, static SPA, security headers, traversal, early-boot API |
| `tests/test_cli.py` | 11 | every CLI subcommand through `main()` |

Sum: 13+18+26+29+50+14+22+11 = 183 tests.

## Principles

1. **No Python-level mocks.** Providers are exercised against real HTTP servers
   (`tests/support/fake_servers.py`) that implement the wire protocol of the tool
   they imitate — status codes, JSON shapes, headers, streaming, failure modes.
2. **Real processes.** `tests/support/fake_ollama_cli.py` and
   `fake_llama_server.py` are executables; the supervisor starts and stops them
   for real, including PID identity checks and log capture.
3. **Isolated homes.** `LokiTestEnv` creates a temporary `LOKI_HOME` with its own
   config, database, logs and `PATH` shim, so tests never touch your real data.
4. **Honest failures are asserted.** Several tests require LOKI to *report*
   failure (`no_active_model`, `Provider returned an empty response`,
   `cloud inference is disabled`). Do not "fix" these by returning success.

## Required scenarios → where they are proven

| Requirement | Scenario | Test |
|---|---|---|
| discovery | runtime installed and running | `test_providers.*`, `test_engine_builds_registry_and_statuses` |
| discovery | runtime installed but stopped | `test_runtime.test_starts_a_stopped_runtime_with_a_real_process`, `test_cli.test_discover_without_engine` |
| discovery | nothing installed at all | `test_runtime.test_no_engine_is_reported_honestly`, `test_app.*degraded*` |
| discovery | engine running with zero models | `test_runtime.test_engine_without_models_is_reported_clearly` |
| discovery | provider API down / broken metadata | `test_providers` (fail_show, unreachable), `test_runtime.test_partial_metadata_failure_is_tolerated` |
| discovery | env-var endpoint override | `test_environment_variable_endpoint_is_discovered` |
| models | duplicate weights on several providers are merged | `test_discovery_selection` (dedupe suite) |
| models | normalisation (family/params/context/quant) | `test_discovery_selection` (registry suite) |
| selection | model too large for RAM | `test_runtime.test_explicit_switch_never_silently_picks_another_model` |
| selection | lightweight / balanced / performance ladders | `test_discovery_selection` (profile matrix) |
| selection | user preference honoured but never over a hard limit | `test_discovery_selection.test_preference_*` |
| lifecycle | legal/illegal state transitions | `test_runtime` (lifecycle suite) |
| lifecycle | real inference test decides ACTIVE | `test_runtime.test_failed_inference_is_never_reported_as_success`, `test_first_launch_pipeline` |
| runtime | no duplicate processes, PID identity, bounded retries | `test_runtime` (supervisor suite) |
| startup | first launch → full pipeline + report | `test_app.test_first_launch_*` |
| startup | subsequent launch is fast and reuses state | `test_app.test_second_startup_is_fast_and_consistent` |
| startup | runtime dies mid-session → recovery | `test_runtime.test_monitor_recovers_when_the_provider_dies` |
| cloud | blocked without consent, allowed with it | `test_providers` (cloud suite), `test_web.test_cloud_consent_endpoint`, `test_web.test_cloud_provider_cannot_be_enabled_without_consent` |
| interface | HTTP/SSE/WebSocket + first-launch boot API | `test_web` (all), `EarlyBootTests` |
| interface | settings, profiles, model switch, provider toggles, refresh | `test_web` (settings/switch/enable/toggle tests) |
| cli | every command, including honest failure exit codes | `test_cli` |

## Support helpers

```python
with LokiTestEnv() as env:
    env.only("ollama")                              # disable other providers
    env.provider("ollama", endpoint=fake.endpoint, binary="/nonexistent")
    app = env.app()                                 # no web server
    app.initialize(first_run=True)

with FakeOllama(models=[ollama_model("llama3.2:1b", size=1_300_000_000)]) as fake:
    ...                                             # real HTTP, real models list
```

* `FakeOllama(..., requests=…)`, `empty_chat=True`, `fail_show=True` reproduce
  the awkward provider behaviours (empty completions, broken metadata).
* `env.make_gguf(size=…)` writes a valid GGUF header for llama.cpp tests.
* `env.fake_binary("ollama")` puts an executable on the test `PATH`.

## Adding tests

* Prefer a new test in the module that owns the behaviour.
* Assert on observable outcomes (files, HTTP responses, DB rows, process state),
  never on private attributes or call counts.
* If a test needs a different API shape than the code produces, decide which one
  is right: the code is the product, the test is the specification. Change the
  code when the code is wrong; change the test when the expectation was wrong.
  The comments in the suite flag every case where this happened during the build.
