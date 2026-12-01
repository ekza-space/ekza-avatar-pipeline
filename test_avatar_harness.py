import contextlib
import io
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import avatar_harness as harness
import providers


EXAMPLE = Path(__file__).parent / "examples" / "warrior-sketch.json"
SKETCH = b"\x89PNG\r\n\x1a\n" + b"stub"


class RecipeTests(unittest.TestCase):
    def test_bad_slug_unknown_fields_and_unbounded_dimensions_are_rejected(self):
        recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        for mutation in ({"id": "../outside"}, {"script": "external.py"}, {"head_size": [9, 0.5, 0.5]}):
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                harness.validate_recipe({**recipe, **mutation})
        with self.assertRaisesRegex(ValueError, "duplicate JSON key"):
            harness.decode_recipe('{"id": "first", "id": "second"}')

    def test_sketch_recipe_is_saved_with_the_caller_id_and_class(self):
        recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        reply = {key: recipe[key] for key in harness.MODEL_FIELDS}
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            sketch = root / "draft.png"
            sketch.write_bytes(SKETCH)
            output = root / "job"
            argv = [
                "avatar_harness.py", "--sketch", str(sketch), "--provider", "openai",
                "--model", "fixture", "--hero-class", "mage", "--id", "draft-skin",
                "--recipe-only", "--output", str(output),
            ]
            with patch("sys.argv", argv), patch.object(harness, "propose", return_value=json.dumps(reply)) as api:
                with contextlib.redirect_stdout(io.StringIO()):
                    self.assertEqual(harness.main(), 0)
                with contextlib.redirect_stderr(io.StringIO()):
                    self.assertEqual(harness.main(), 1, "an existing job is rejected before paying again")
                api.assert_called_once()
                self.assertEqual(api.call_args.args[-2:], (SKETCH, "image/png"))
            written = json.loads((output / "spec.json").read_text(encoding="utf-8"))
            self.assertEqual((written["id"], written["class"]), ("draft-skin", "mage"))


class ProviderTests(unittest.TestCase):
    def test_vision_request_shapes_and_text_extraction(self):
        schema = harness.MODEL_SCHEMA
        cases = [
            ("openai", None, {"output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]}),
            ("anthropic", None, {"content": [{"type": "text", "text": "{}"}]}),
            ("compatible", "http://127.0.0.1:8012/v1", {"choices": [{"message": {"content": "{}"}}]}),
        ]
        env = {"OPENAI_API_KEY": "fixture-openai", "ANTHROPIC_API_KEY": "fixture-claude"}
        with patch.dict(os.environ, env, clear=True):
            for provider, base_url, reply in cases:
                with self.subTest(provider=provider), patch.object(providers, "_post_json", return_value=reply) as send:
                    self.assertEqual(
                        providers.propose(provider, "vision", "A sketch", schema, SKETCH, "image/png", base_url=base_url),
                        "{}",
                    )
                    url, headers, payload, _ = send.call_args.args
                    if provider == "openai":
                        self.assertTrue(url.endswith("/v1/responses"))
                        self.assertEqual(headers["Authorization"], "Bearer fixture-openai")
                        self.assertFalse(payload["store"])
                        self.assertEqual(payload["text"]["format"]["schema"], schema)
                        self.assertEqual(payload["input"][0]["content"][1]["type"], "input_image")
                    elif provider == "anthropic":
                        self.assertTrue(url.endswith("/v1/messages"))
                        self.assertEqual(headers["x-api-key"], "fixture-claude")
                        self.assertEqual(payload["messages"][0]["content"][0]["source"]["type"], "base64")
                    else:
                        self.assertEqual(url, base_url + "/chat/completions")
                        self.assertFalse(headers)
                        self.assertEqual(payload["messages"][0]["content"][1]["type"], "image_url")

    def test_compatible_endpoint_rejects_credentials_in_url_and_nonlocal_http(self):
        for url in ("https://user:password@vision.example/v1", "http://vision.example/v1"):
            with self.subTest(url=url), self.assertRaises(providers.ProviderError):
                providers.propose("compatible", "vision", "A sketch", {}, SKETCH, "image/png", base_url=url)


if __name__ == "__main__":
    unittest.main()
