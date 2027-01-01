"""Offline Linux builder. Needs separately reviewed inputs. Never pulls or installs.

Input tree: base/ (minimal ARM64 root), fast/ and code/ (one store and tokenizer
each). The independently pinned input index covers the entire tree and modes.
Only ordinary files and directories are accepted. Output is for quarantine and
independent review, never trusted merely because this builder emitted it.
"""

import argparse
import json
import os
import shutil
import stat
import subprocess
import tempfile
from hashlib import sha256
from pathlib import Path

from dontpanic_orchestrate.muse_broker.contracts import _unique
from dontpanic_orchestrate.muse_broker.local_proxy import image_spec, require
from dontpanic_orchestrate.muse_broker.model_policy import parse_policy
from guest import renderer

HERE = Path(__file__).resolve().parent
CONTRACTS = HERE.parents[2] / "scripts/dontpanic_orchestrate/muse_broker/contracts.py"


def digest(path):
    h = sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1 << 20), b""):
            h.update(block)
    return "sha256:" + h.hexdigest()


def index(tree):
    require(not tree.is_symlink() and tree.is_dir())
    files = {}
    for path in sorted(tree.rglob("*")):
        info = path.lstat()
        require(not info.st_mode & 0o7022)
        if stat.S_ISDIR(info.st_mode):
            continue
        require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1)
        require(bool(info.st_mode & stat.S_IROTH))  # all-root SquashFS, unprivileged readers
        files[str(path.relative_to(tree))] = [stat.S_IMODE(info.st_mode), digest(path)]
    return files


def document(path):
    require(path.stat().st_size <= 1 << 20)
    return json.loads(path.read_bytes().decode(), object_pairs_hook=_unique)


def verify_store(source, spec):
    files = index(source)
    name, tag = spec["model"].split(":")
    manifest = Path("store/manifests/registry.ollama.ai/library") / name / tag
    local = spec["local"]
    require(files[str(manifest)][1] == spec["revision"])
    require(files["tokenizer.json"][1] == local["tokenizer_digest"])
    renderer.validate(document(source / "render.json"), spec)
    approved = {str(manifest), "tokenizer.json", "render.json"}
    data = document(source / manifest)
    require(data["schemaVersion"] == 2)
    total = 0
    types = set()
    for row in [data["config"], *data["layers"]]:
        key = row["digest"]
        path = "store/blobs/" + key.replace(":", "-")
        require(path in files and files[path][1] == key and path not in approved)
        approved.add(path)
        size = (source / path).stat().st_size
        require(type(row["size"]) is int and size == row["size"] > 0)
        total += size
        if row is data["config"]:
            require(document(source / path)["file_type"] == local["quantization"])
            continue
        require(row["mediaType"].startswith("application/vnd.ollama.image."))
        kind = row["mediaType"].removeprefix("application/vnd.ollama.image.")
        require(kind in ("model", "template", "params", "license") and kind not in types)
        types.add(kind)
        if kind == "template":
            require(key == local["template_digest"])
    require("model" in types and "template" in types)
    require(total == local["expected_size_bytes"] and files.keys() == approved)


def squash(source, target, floor):
    require(not os.path.lexists(target))
    require(shutil.disk_usage(target.parent).free >= floor)
    subprocess.run(  # noqa: S603
        [
            "/usr/bin/mksquashfs",
            source,
            target,
            "-noappend",
            "-all-root",
            "-no-xattrs",
            "-no-progress",
            "-noI",
            "-noD",
            "-noF",
            "-noX",
            "-processors",
            "1",
            "-all-time",
            "0",
            "-mkfs-time",
            "0",
        ],
        env={},
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=True,
        timeout=1800,
    )
    target.chmod(0o444)
    require(shutil.disk_usage(target.parent).free >= floor)
    return digest(target)


def build(inputs, output, policy, input_digest):
    specs = {slot: image_spec(policy, slot) for slot in ("fast", "code")}
    require(digest(inputs / "index.json") == input_digest)
    sources = inputs / "sources"
    approved = document(inputs / "index.json")
    require(index(sources) == approved)
    base = sources / "base"
    for path in (
        "usr/bin/python3",
        "usr/bin/ollama",
        "usr/bin/mount",
        "usr/sbin/ip",
        "usr/sbin/nft",
        "runtime/tokenizers/__init__.py",
    ):
        require((base / path).is_file())
        if path.startswith("usr/"):
            require(bool((base / path).stat().st_mode & stat.S_IXOTH))
    for slot, spec in specs.items():
        verify_store(sources / slot, spec)
    disk = policy.limits["disk"]
    floor = disk["free_gib"] << 30
    require(shutil.disk_usage(output.parent).free >= floor + (disk["reservation_gib"] << 30))
    output.mkdir(mode=0o700)
    hashes = {}
    for name in ("base", *specs):
        with tempfile.TemporaryDirectory(dir=output) as staging:
            # Same-volume hard links avoid an extra full copy of the staged weights.
            tree = Path(staging) / "tree"
            shutil.copytree(sources / name, tree, copy_function=os.link)
            # Only directory modes change. Input hard links stay untouched.
            tree.chmod(0o755)
            for directory in tree.rglob("*"):
                if directory.is_dir():
                    directory.chmod(0o755)
            if name == "base":
                for directory in ("proc", "dev", "sys", "run", "weights"):
                    (tree / directory).mkdir(exist_ok=True)
                for src, dest in (
                    (HERE / "guest/init.py", "init"),
                    (HERE / "guest/bridge.py", "runtime/bridge.py"),
                    (HERE / "guest/renderer.py", "runtime/renderer.py"),
                    (CONTRACTS, "runtime/contracts.py"),
                ):
                    with (tree / dest).open("xb") as stream:
                        stream.write(src.read_bytes())
                    (tree / dest).chmod(0o555 if dest == "init" else 0o444)
                target = "root.sqfs"
            else:
                with (tree / "runtime.json").open("x") as stream:
                    json.dump(specs[name], stream)
                (tree / "runtime.json").chmod(0o444)
                target = name + ".sqfs"
            hashes[target] = squash(tree, output / target, floor)
    require(index(sources) == approved)
    return hashes


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for name in ("inputs", "output", "policy"):
        parser.add_argument(name, type=Path)
    parser.add_argument("--input-digest", required=True)
    parser.add_argument("--policy-digest", required=True)
    args = parser.parse_args()
    try:
        os.umask(0o077)
        rules = parse_policy(args.policy.read_bytes())
        require(rules.digest == args.policy_digest)
        print(json.dumps(build(args.inputs, args.output, rules, args.input_digest)))
    except Exception:
        raise SystemExit("image preparation refused") from None
