# Local endpoint presets

Data and a small loader for local OpenAI-compatible endpoints. Python 3 standard
library only. It makes no network calls, registers no executor, and DontPanic
does not read it yet.

## Presets (`presets.json`)

| Name | Server | Default base URL | `audit_only` |
|---|---|---|---|
| `ollama` | Ollama | `http://127.0.0.1:11434/v1` | `true` |
| `vllm` | vLLM | `http://127.0.0.1:8000/v1` | `true` |
| `lmstudio` | LM Studio | `http://127.0.0.1:1234/v1` | `true` |

These are the servers' usual defaults; override `host` or `port` if yours differ.

All presets are chat-only, so they stay audit-only: no implementer role. The
loader rejects any preset whose `audit_only` is not `true`, even if the server
or model supports tool calls.

## Model families (`family_map.json`)

A model resolves to a family only when its whole id is listed (ASCII case is
ignored). There are no prefixes or wildcards. Everything else is `unknown`,
including `:latest`, other sizes, quantizations, fine-tunes and re-uploads.

To add a model, add its exact id in lowercase, as your server reports it, only
if you know what it was built from. A mapping trusts the name: it does not
verify the weights behind it, and a local tag can be pointed at anything.

## Use

```python
import local_presets as lp

lp.base_url("ollama")                   # "http://127.0.0.1:11434/v1"
lp.base_url("vllm", host="gpu-box")     # "http://gpu-box:8000/v1"
lp.resolve_local_family("llama3.1:8b")  # "meta"
lp.resolve_local_family("my-finetune")  # "unknown"
```

## Test

From this directory:

```bash
python3 -m unittest
```

## Later integration

Not part of this change. Requirements to settle when wiring it into DontPanic:

- When DontPanic wires in this loader, convert `"unknown"` to `None` if DontPanic
  represents an unknown family that way. Passed through as a string, it could
  look like an independent family.
- If DontPanic checks built-in vendor patterns such as `claude*` or `gpt-*`
  before configured families, decide which wins for a local model named like
  one of them. This loader returns `unknown` unless the exact id is listed.
- If DontPanic treats configured family keys as patterns, note that the ids here
  are literals and the loader rejects wildcard characters.
- If a local `openai_compatible` provider is added for display only, it will
  need an executor before it can run anything.
