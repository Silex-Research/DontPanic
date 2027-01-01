"""Count the exact fixed two-message chat envelope before touching the HTTP server.

Only qualify templates that reduce to three constant fragments for this restricted
request shape. The separately reviewed projection includes any special tokens, role
delimiters and the generation prefix. No evaluation of model-supplied template code.
"""

import json
from pathlib import Path


def validate(layout, spec):
    if (
        type(layout) is not dict
        or layout.keys() != {"template_digest", "tokenizer_digest", "fragments"}
        or layout["template_digest"] != spec["local"]["template_digest"]
        or layout["tokenizer_digest"] != spec["local"]["tokenizer_digest"]
        or type(layout["fragments"]) is not list
        or len(layout["fragments"]) != 3
        or not all(type(s) is str and len(s.encode()) <= 8192 for s in layout["fragments"])
    ):
        raise ValueError()


def counter(spec):
    # Offline dependency in the sealed root. No hub, model discovery or auto-loader.
    from tokenizers import Tokenizer

    layout = json.loads(Path("/weights/render.json").read_bytes())
    validate(layout, spec)
    tokenizer = Tokenizer.from_file("/weights/tokenizer.json")
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return lambda body: count(body, tokenizer, layout["fragments"])


def count(body, tokenizer, fragments):
    first, second = json.loads(body)["messages"]
    if first["role"] != "system" or second["role"] != "user":
        raise ValueError()
    start, middle, end = fragments
    text = start + first["content"] + middle + second["content"] + end
    return len(tokenizer.encode(text, add_special_tokens=False).ids)
