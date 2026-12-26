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

Not part of this change. Points to handle when wiring it into DontPanic:

- DontPanic represents an unknown family as `None`. Convert `"unknown"` to
  `None`; passed through as a string it could look like an independent family.
- DontPanic's built-in patterns run before configured `families`. A local model
  named like `claude*` or `gpt-*` gets that vendor's family there, while this
  loader returns `unknown` unless the id is listed.
- DontPanic treats `families` keys as patterns. The ids here are literals, and
  the loader rejects wildcard characters.
- An `openai_compatible` local provider is currently display only: there is no
  executor for it.
