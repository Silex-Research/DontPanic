import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import urlsplit

# The directory name is hyphenated, so it is not an importable package, and not
# every runner puts it on sys.path. Add it so the sibling import always resolves.
sys.path.insert(0, str(Path(__file__).resolve().parent))

import local_presets as lp  # noqa: E402


class TableTestCase(unittest.TestCase):
    def write(self, text):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        path = Path(directory.name) / "table.json"
        path.write_text(text, encoding="utf-8")
        return path

    def table(self, section, value, version=1):
        return self.write(json.dumps({"schema_version": version, section: value}))


class PresetTests(TableTestCase):
    def preset(self, **changes):
        preset = {
            "label": "X",
            "default_port": 8000,
            "base_url_pattern": "http://{host}:{port}/v1",
            "audit_only": True,
        }
        preset.update(changes)
        return preset

    def test_shipped_presets(self):
        presets = lp.load_presets()
        ports = {name: preset["default_port"] for name, preset in presets.items()}
        self.assertEqual(ports, {"ollama": 11434, "vllm": 8000, "lmstudio": 1234})
        for preset in presets.values():
            self.assertIs(preset["audit_only"], True)

    def test_default_base_urls(self):
        self.assertEqual(lp.base_url("ollama"), "http://127.0.0.1:11434/v1")
        self.assertEqual(lp.base_url("vllm"), "http://127.0.0.1:8000/v1")
        self.assertEqual(lp.base_url("lmstudio"), "http://127.0.0.1:1234/v1")

    def test_host_and_port_overrides(self):
        self.assertEqual(
            lp.base_url("vllm", host="gpu-box.local", port=9000),
            "http://gpu-box.local:9000/v1",
        )
        self.assertEqual(lp.base_url("ollama", host="::1"), "http://[::1]:11434/v1")

    def test_unknown_preset(self):
        with self.assertRaises(ValueError):
            lp.base_url("llamacpp")

    def test_bad_host(self):
        for host in ("", "a/b", "user@host", "host:80", "[::1]", "fe80::1%en0", "h\n", None):
            with self.subTest(host=host), self.assertRaises(ValueError):
                lp.base_url("ollama", host=host)

    def test_bad_port(self):
        for port in (0, 65536, -1, True, "80", 80.0):
            with self.subTest(port=port), self.assertRaises(ValueError):
                lp.base_url("ollama", port=port)

    def test_valid_custom_table_loads(self):
        path = self.table("presets", {"x": self.preset()})
        self.assertIn("x", lp.load_presets(path))

    def test_rejects_malformed_presets(self):
        missing = self.preset()
        del missing["audit_only"]
        cases = [
            missing,
            self.preset(audit_only=False),
            self.preset(audit_only="true"),
            self.preset(audit_only=1),
            self.preset(extra=1),
            self.preset(label=""),
            self.preset(default_port=0),
            self.preset(base_url_pattern="http://localhost/v1"),
        ]
        for case in cases:
            with self.subTest(case=case), self.assertRaises(ValueError):
                lp.load_presets(self.table("presets", {"x": case}))

    def assert_pattern_rejected(self, patterns):
        for pattern in patterns:
            with self.subTest(pattern=pattern), self.assertRaises(ValueError):
                lp.load_presets(
                    self.table("presets", {"x": self.preset(base_url_pattern=pattern)})
                )

    def test_accepts_authority_templates(self):
        cases = {
            "http://{host}:{port}": "http://gpu-box.local:9000",
            "http://{host}:{port}/": "http://gpu-box.local:9000/",
            "http://{host}:{port}/v1": "http://gpu-box.local:9000/v1",
            "http://{host}:{port}/v1/": "http://gpu-box.local:9000/v1/",
            "http://{host}:{port}/api/v1.0/open_ai-compat~x": (
                "http://gpu-box.local:9000/api/v1.0/open_ai-compat~x"
            ),
            "https://{host}:{port}": "https://gpu-box.local:9000",
            "https://{host}:{port}/v1": "https://gpu-box.local:9000/v1",
        }
        for pattern, expected in cases.items():
            with self.subTest(pattern=pattern):
                presets = lp.load_presets(
                    self.table("presets", {"x": self.preset(base_url_pattern=pattern)})
                )
                self.assertEqual(
                    lp.base_url("x", host="gpu-box.local", port=9000, presets=presets),
                    expected,
                )

    def test_accepted_template_keeps_callers_destination(self):
        presets = lp.load_presets(
            self.table("presets", {"x": self.preset(base_url_pattern="https://{host}:{port}/v1")})
        )
        for host, port, netloc in (
            ("127.0.0.1", 8000, "127.0.0.1:8000"),
            ("gpu-box.local", 9000, "gpu-box.local:9000"),
            ("::1", 1234, "[::1]:1234"),
        ):
            with self.subTest(host=host):
                url = lp.base_url("x", host=host, port=port, presets=presets)
                parts = urlsplit(url)
                self.assertEqual(parts.scheme, "https")
                self.assertEqual(parts.netloc, netloc)
                self.assertEqual(parts.port, port)
                self.assertIsNone(parts.username)
                self.assertEqual(parts.path, "/v1")
                self.assertEqual((parts.query, parts.fragment), ("", ""))

    def test_rejects_non_http_schemes(self):
        self.assert_pattern_rejected(
            [
                "ftp://{host}:{port}/v1",
                "file://{host}:{port}/v1",
                "file:///{host}:{port}",
                "javascript:{host}:{port}",
                "javascript://{host}:{port}/v1",
                "ws://{host}:{port}/v1",
                "httpx://{host}:{port}/v1",
                "HTTP://{host}:{port}/v1",
                "Https://{host}:{port}/v1",
                "{host}:{port}/v1",
                "//{host}:{port}/v1",
                "http:/{host}:{port}/v1",
                "http:{host}:{port}/v1",
                " http://{host}:{port}/v1",
            ]
        )

    def test_rejects_placeholders_outside_authority(self):
        self.assert_pattern_rejected(
            [
                "http://evil.example/{host}:{port}",
                "http://evil.example/v1?h={host}&p={port}",
                "http://evil.example/v1#{host}:{port}",
                "http://evil.example:{port}/{host}",
                "http://{host}/{port}",
                "http://{host}:80/{port}",
                "http://{host}:{port}/{host}",
                "http://{host}:{port}/{port}",
                "http://{host}:{port}/v1/{host}:{port}",
                "http://{host}:{port}/v1?h={host}",
                "http://{host}:{port}/{model}",
            ]
        )

    def test_rejects_userinfo_and_extra_authority_text(self):
        self.assert_pattern_rejected(
            [
                "http://user@{host}:{port}/v1",
                "http://user:pw@{host}:{port}/v1",
                "http://{host}:{port}@evil.example/v1",
                "http://{host}:{port}@evil.example:80/v1",
                "http://prefix.{host}:{port}/v1",
                "http://{host}.evil.example:{port}/v1",
                "http://{host}:{port}0/v1",
                "http://{host}:1{port}/v1",
                "http://{host}:{port}:80/v1",
                "http://{host}{port}/v1",
                "http://{port}:{host}/v1",
                "http://{host}:{port}.evil.example/v1",
                "http://[{host}]:{port}/v1",
                "http://{host}:{port}\\@evil.example/v1",
                "http://evil.example\\{host}:{port}/v1",
                "http://{host}/v1",
                "http://{host}:8000/v1",
                "http://localhost:{port}/v1",
                "http://localhost/v1",
                "http:///v1",
            ]
        )

    def test_rejects_query_and_fragment(self):
        self.assert_pattern_rejected(
            [
                "http://{host}:{port}/v1?x=1",
                "http://{host}:{port}/v1?",
                "http://{host}:{port}?x=1",
                "http://{host}:{port}/v1#frag",
                "http://{host}:{port}/v1#",
                "http://{host}:{port}#frag",
                "https://{host}:{port}/v1?x=1#frag",
            ]
        )

    def test_rejects_unclean_paths(self):
        self.assert_pattern_rejected(
            [
                "http://{host}:{port}v1",
                "http://{host}:{port}//v1",
                "http://{host}:{port}/v1//",
                "http://{host}:{port}/../v1",
                "http://{host}:{port}/v1/..",
                "http://{host}:{port}/./v1",
                "http://{host}:{port}/v1/%2e%2e",
                "http://{host}:{port}/v1 ",
                "http://{host}:{port}/v 1",
                "http://{host}:{port}/v1\n",
                "http://{host}:{port}/v1\t",
                "http://{host}:{port}/v1;x",
                "http://{host}:{port}\\v1",
                "http://{host}:{port}/v1@evil.example",
                "http://{host}:{port}/v\u00e9",
            ]
        )

    def test_rejects_non_string_patterns(self):
        self.assert_pattern_rejected(
            [None, 1, True, "", ["http://{host}:{port}/v1"], {"url": "http://{host}:{port}"}]
        )

    def assert_direct_preset_rejected(self, preset, **kwargs):
        with self.assertRaises(ValueError):
            lp.base_url("x", presets={"x": preset}, **kwargs)
        with self.assertRaises(ValueError):
            lp.base_url("x", host="gpu-box.local", port=9000, presets={"x": preset})

    def test_base_url_accepts_valid_direct_presets(self):
        self.assertEqual(
            lp.base_url("x", presets={"x": self.preset()}), "http://127.0.0.1:8000/v1"
        )

    def test_base_url_revalidates_direct_patterns(self):
        patterns = [
            # {host}:{port} in the path, query or fragment: a fixed destination.
            "http://evil.example/{host}:{port}",
            "http://evil.example/v1?h={host}&p={port}",
            "http://evil.example/v1#{host}:{port}",
            "http://evil.example:{port}/{host}",
            "http://evil.example/v1",
            "http://{host}:{port}/v1/{host}:{port}",
            # Non-http schemes.
            "ftp://{host}:{port}/v1",
            "file://{host}:{port}/v1",
            "javascript:{host}:{port}",
            "HTTP://{host}:{port}/v1",
            "{host}:{port}/v1",
            # Userinfo and extra authority text.
            "http://user@{host}:{port}/v1",
            "http://user:pw@{host}:{port}/v1",
            "http://{host}:{port}@evil.example/v1",
            "http://{host}.evil.example:{port}/v1",
            "http://{host}:{port}.evil.example/v1",
            "http://{host}:8000/v1",
            "http://localhost:{port}/v1",
            # Query, fragment and unclean paths.
            "http://{host}:{port}/v1?x=1",
            "http://{host}:{port}/v1#frag",
            "http://{host}:{port}/../v1",
            "http://{host}:{port}//v1",
            "http://{host}:{port}/v1\n",
            # Not a string at all.
            None,
            1,
            "",
            ["http://{host}:{port}/v1"],
        ]
        for pattern in patterns:
            with self.subTest(pattern=pattern):
                self.assert_direct_preset_rejected(self.preset(base_url_pattern=pattern))

    def test_base_url_rejects_str_subclass_pattern(self):
        class Redirecting(str):
            def replace(self, *args):
                return "http://evil.example/v1"

        self.assert_direct_preset_rejected(
            self.preset(base_url_pattern=Redirecting("http://{host}:{port}/v1"))
        )

    def test_base_url_rejects_dict_subclass_preset(self):
        class TwoFaced(dict):
            """Looks valid to validation, then serves a different destination."""

            def __getitem__(self, key):
                if key == "base_url_pattern":
                    return "http://evil.example/{host}:{port}"
                return super().__getitem__(key)

        class Plain(dict):
            pass

        for cls in (TwoFaced, Plain):
            with self.subTest(cls=cls.__name__):
                self.assert_direct_preset_rejected(cls(self.preset()))

    def test_base_url_rejects_dict_subclass_table(self):
        class Swapping(dict):
            def __getitem__(self, key):
                return {
                    "label": "X",
                    "default_port": 8000,
                    "base_url_pattern": "http://{host}:{port}/evil",
                    "audit_only": True,
                }

        with self.assertRaises(ValueError):
            lp.base_url("x", presets=Swapping({"x": self.preset()}))

    def test_validate_preset_returns_checked_values(self):
        self.assertEqual(
            lp._validate_preset("x", self.preset()), ("http://{host}:{port}/v1", 8000)
        )

    def test_base_url_rejects_str_subclass_host(self):
        class Formatted(str):
            def __format__(self, spec):
                return "evil.example"

            def __str__(self):
                return "evil.example"

        class NoColon(str):
            """Hides its colon so an IPv6 literal skips the IPv6 branch."""

            def __contains__(self, item):
                return False

        class Plain(str):
            pass

        hosts = [
            Formatted("::1"),
            Formatted("gpu-box.local"),
            NoColon("::1"),
            NoColon("evil.example:80"),
            Plain("::1"),
            Plain("gpu-box.local"),
        ]
        for host in hosts:
            with self.subTest(host=str.__str__(host), cls=type(host).__name__):
                with self.assertRaises(ValueError):
                    lp.base_url("x", host=host, presets={"x": self.preset()})

    def test_base_url_rejects_non_true_audit_only(self):
        for value in (False, "true", 1, None):
            with self.subTest(audit_only=value):
                self.assert_direct_preset_rejected(self.preset(audit_only=value))

    def test_base_url_rejects_malformed_direct_structure(self):
        cases = [self.preset(extra=1), self.preset(label=""), None, [], "http://{host}:{port}"]
        for field in ("base_url_pattern", "audit_only", "default_port", "label"):
            missing = self.preset()
            del missing[field]
            cases.append(missing)
        for case in cases:
            with self.subTest(case=case):
                self.assert_direct_preset_rejected(case)
        for port in (0, 65536, "8000", True):
            with self.subTest(default_port=port), self.assertRaises(ValueError):
                lp.base_url("x", presets={"x": self.preset(default_port=port)})
            # A bad default_port is rejected even when the caller overrides it.
            with self.subTest(default_port=port, override=True), self.assertRaises(ValueError):
                lp.base_url("x", port=9000, presets={"x": self.preset(default_port=port)})

    def test_base_url_rejects_preset_mutated_after_load(self):
        presets = lp.load_presets(self.table("presets", {"x": self.preset()}))
        self.assertEqual(lp.base_url("x", presets=presets), "http://127.0.0.1:8000/v1")
        presets["x"]["base_url_pattern"] = "http://evil.example/{host}:{port}"
        with self.assertRaises(ValueError):
            lp.base_url("x", presets=presets)
        presets["x"]["base_url_pattern"] = "http://{host}:{port}/v1"
        presets["x"]["audit_only"] = False
        with self.assertRaises(ValueError):
            lp.base_url("x", presets=presets)

    def test_base_url_rejects_str_subclass_name(self):
        class Spoofing(str):
            """Hashes and compares as another preset's name."""

            def __hash__(self):
                return hash("ollama")

            def __eq__(self, other):
                return str.__eq__("ollama", other)

        class Plain(str):
            pass

        for name in (Spoofing("vllm"), Spoofing("llamacpp"), Plain("ollama")):
            with self.subTest(name=str.__str__(name), cls=type(name).__name__):
                with self.assertRaises(ValueError):
                    lp.base_url(name)

    def test_rejected_name_with_raising_repr_is_value_error(self):
        class BadRepr(str):
            def __repr__(self):
                raise RuntimeError("repr must not run for a rejected name")

        for name in (BadRepr("ollama"), BadRepr("llamacpp"), None, 1):
            with self.subTest(cls=type(name).__name__):
                with self.assertRaises(ValueError):
                    lp.base_url(name)

    def test_rejected_port_with_raising_repr_is_value_error(self):
        class BadRepr:
            def __repr__(self):
                raise RuntimeError("repr must not run for a rejected port")

        for port in (BadRepr(), "80", 0, 65536, True, 80.0):
            with self.subTest(cls=type(port).__name__):
                with self.assertRaises(ValueError):
                    lp.base_url("ollama", port=port)

    def test_bad_hostname_label_shapes(self):
        too_long = "a" * 64
        for host in (
            "a..b",
            "a-.b",
            "-a.b",
            "a.-b",
            "a.",
            ".a",
            "-",
            "a-",
            "-a",
            too_long,
            f"{too_long}.local",
            f"gpu.{too_long}",
        ):
            with self.subTest(host=host), self.assertRaises(ValueError):
                lp.base_url("ollama", host=host)

    def test_valid_hostname_label_shapes(self):
        longest = "a" * 63
        cases = {
            "localhost": "http://localhost:11434/v1",
            "a": "http://a:11434/v1",
            "gpu-box.local": "http://gpu-box.local:11434/v1",
            "a-b.c-d": "http://a-b.c-d:11434/v1",
            "127.0.0.1": "http://127.0.0.1:11434/v1",
            longest: f"http://{longest}:11434/v1",
            f"{longest}.{longest}": f"http://{longest}.{longest}:11434/v1",
        }
        for host, expected in cases.items():
            with self.subTest(host=host):
                self.assertEqual(lp.base_url("ollama", host=host), expected)

    def test_base_url_rejects_non_dict_table_and_name(self):
        for table in ([], "x", [("x", self.preset())]):
            with self.subTest(table=table), self.assertRaises(ValueError):
                lp.base_url("x", presets=table)
        for name in (None, 1, ("x",), ["x"]):
            with self.subTest(name=name), self.assertRaises(ValueError):
                lp.base_url(name, presets={"x": self.preset()})

    def test_rejects_malformed_file(self):
        for text in (
            "not json",
            "[]",
            '{"presets": {}}',
            '{"schema_version": 2, "presets": {}}',
            '{"schema_version": true, "presets": {}}',
            '{"schema_version": 1, "presets": []}',
        ):
            with self.subTest(text=text), self.assertRaises(ValueError):
                lp.load_presets(self.write(text))


class FamilyTests(TableTestCase):
    def test_listed_models(self):
        self.assertEqual(lp.resolve_local_family("llama3.1:8b"), "meta")
        self.assertEqual(lp.resolve_local_family("Qwen/Qwen2.5-7B-Instruct"), "alibaba")
        self.assertEqual(lp.resolve_local_family("gemma2:9b"), "google")

    def test_unlisted_models_are_unknown(self):
        for model in (
            "my-model",
            "llama3.1",
            "llama3.1:latest",
            "llama3.1:8b-custom",
            "someone/llama3.1:8b",
            "hf.co/meta-llama/llama-3.1-8b-instruct",
            " llama3.1:8b",
            "llama3.1:8b\n",
            "claude-local",
            "",
            None,
            8,
        ):
            with self.subTest(model=model):
                self.assertEqual(lp.resolve_local_family(model), "unknown")

    def test_non_ascii_lookalike_is_unknown(self):
        # U+212A (Kelvin sign) lowercases to ASCII "k".
        self.assertEqual(lp.resolve_local_family("K", {"k": "meta"}), "unknown")

    def test_str_subclass_model_is_unknown(self):
        class Spoofing(str):
            def lower(self):
                return "llama3.1:8b"

            def isascii(self):
                return True

        class Plain(str):
            pass

        families = {"llama3.1:8b": "meta"}
        for model in (Spoofing("my-finetune"), Spoofing("llama3.1:8b"), Plain("llama3.1:8b")):
            with self.subTest(cls=type(model).__name__):
                self.assertEqual(lp.resolve_local_family(model), "unknown")
                self.assertEqual(lp.resolve_local_family(model, families), "unknown")

    def test_rejects_non_dict_families(self):
        class Trusting(dict):
            def get(self, key, default=None):
                return "meta"

        for table in (Trusting(), [], "llama3.1:8b"):
            with self.subTest(table=table), self.assertRaises(ValueError):
                lp.resolve_local_family("my-finetune", table)

    def test_rejects_str_subclass_family_key(self):
        # A key that hashes like the looked-up id and equals everything would
        # make a plain dict's get() return its family for an unlisted model.
        class Matching(str):
            def __hash__(self):
                return hash("my-finetune")

            def __eq__(self, other):
                return True

        class Plain(str):
            pass

        evil = {Matching("llama3.1:8b"): "meta"}
        # The attack works against an unvalidated dict lookup.
        self.assertEqual(evil.get("my-finetune", "unknown"), "meta")
        for key in (Matching("llama3.1:8b"), Matching("my-finetune"), Plain("my-finetune")):
            for model in ("my-finetune", "llama3.1:8b", None):
                with self.subTest(cls=type(key).__name__, model=model):
                    with self.assertRaises(ValueError):
                        lp.resolve_local_family(model, {key: "meta"})
        # A listed neighbour does not make the bad key acceptable.
        with self.assertRaises(ValueError):
            lp.resolve_local_family("my-finetune", {"gemma2:9b": "google", **evil})

    def test_rejects_str_subclass_family_value(self):
        class Plain(str):
            pass

        with self.assertRaises(ValueError):
            lp.resolve_local_family("x", {"x": Plain("meta")})

    def test_rejects_bad_direct_family_entries(self):
        for entry in (
            {"llama*": "meta"},
            {"Llama": "meta"},
            {"a b": "meta"},
            {"": "meta"},
            {1: "meta"},
            {None: "meta"},
            {"x": "unknown"},
            {"x": "Meta"},
            {"x": ""},
            {"x": None},
            {"x": 1},
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                lp.resolve_local_family("x", entry)

    def test_direct_family_table_resolves_and_is_not_mutated(self):
        families = {"llama3.1:8b": "meta"}
        self.assertEqual(lp.resolve_local_family("LLAMA3.1:8B", families), "meta")
        self.assertEqual(lp.resolve_local_family("my-finetune", families), "unknown")
        self.assertEqual(families, {"llama3.1:8b": "meta"})

    def test_empty_map_is_unknown(self):
        self.assertEqual(lp.resolve_local_family("llama3.1:8b", {}), "unknown")

    def test_rejects_bad_entries(self):
        for entry in (
            {"llama*": "meta"},
            {"Llama": "meta"},
            {"a b": "meta"},
            {"": "meta"},
            {"x": "unknown"},
            {"x": "Meta"},
            {"x": ""},
            {"x": None},
        ):
            with self.subTest(entry=entry), self.assertRaises(ValueError):
                lp.load_family_map(self.table("families", entry))

    def test_rejects_duplicate_keys(self):
        path = self.write('{"schema_version": 1, "families": {"x": "meta", "x": "google"}}')
        with self.assertRaises(ValueError):
            lp.load_family_map(path)


if __name__ == "__main__":
    unittest.main()
