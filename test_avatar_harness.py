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
        width, height, depth = recipe["head_size"]
        head, torso, accent = recipe["colors"]
        reply["head_size"] = {"depth": depth, "height": height, "width": width}
        reply["colors"] = {"accent": accent, "head": head, "torso": torso}
        reply["intent"] = "  " + ("Preserve the garment silhouette.\n" * 30)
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
            self.assertEqual(written["head_size"], recipe["head_size"])
            self.assertEqual(written["colors"], recipe["colors"])
            self.assertLessEqual(len(written["intent"]), 360)
            self.assertNotIn("\n", written["intent"])

    def test_sketch_outfit_is_authoritative_when_the_provider_picks_another_profile(self):
        recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        reply = {key: recipe[key] for key in harness.MODEL_FIELDS}
        reply["detail"] = "cape"
        args = harness.arguments(["--sketch", "draft.png", "--provider", "openai", "--model", "fixture",
                                  "--id", "draft-skin", "--hero-class", "frostguard", "--outfit", "plate",
                                  "--recipe-only", "--output", "/tmp/unused"])
        with patch.object(harness, "propose", return_value=json.dumps(reply)) as api:
            self.assertEqual(harness.recipe_from_sketch(args, SKETCH)["detail"], "plate")
            api.assert_called_once()
            self.assertEqual(api.call_args.args[3]["properties"]["detail"]["enum"], ["plate"])
            self.assertIn('customer selected the "plate" outfit', api.call_args.args[2])
        self.assertIn("cape", harness.MODEL_SCHEMA["properties"]["detail"]["enum"])

    def test_cloak_and_plate_profiles_are_compatible_with_version_one_recipes(self):
        recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        self.assertEqual(harness.validate_recipe(recipe), recipe)
        for face, detail in (("hood", "cape"), ("dash", "plate")):
            candidate = {**recipe, "face": face, "detail": detail}
            with self.subTest(face=face, detail=detail):
                self.assertEqual(harness.validate_recipe(candidate), candidate)
                self.assertIn(face, harness.MODEL_SCHEMA["properties"]["face"]["enum"])
                self.assertIn(detail, harness.MODEL_SCHEMA["properties"]["detail"]["enum"])

    def test_distinct_head_and_cloak_profiles_are_available_to_vision_providers(self):
        example = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        properties = harness.MODEL_SCHEMA["properties"]
        for head, detail in (("wide_brim_hat", "edged_cape"), ("pointed_cowl", "contrast_mantle")):
            with self.subTest(head=head, detail=detail):
                self.assertIn(head, properties["head"]["enum"])
                self.assertIn(detail, properties["detail"]["enum"])
                candidate = {**example, "head": head, "detail": detail, "face": "hood"}
                self.assertEqual(harness.validate_recipe(candidate), candidate)

    def test_generated_head_must_include_depth_and_respect_the_builder_limits(self):
        recipe = json.loads(EXAMPLE.read_text(encoding="utf-8"))
        reply = {key: recipe[key] for key in harness.MODEL_FIELDS}
        args = harness.arguments(["--sketch", "draft.png", "--provider", "openai", "--model", "fixture",
                                  "--id", "draft-skin", "--hero-class", "warrior", "--recipe-only", "--output", "/tmp/unused"])
        for case in ({"width": 0.7, "height": 0.6}, {"width": 0.7, "height": 0.6, "depth": 9}):
            reply["head_size"] = case
            with self.subTest(head=case), patch.object(harness, "propose", return_value=json.dumps(reply)) as api:
                with self.assertRaisesRegex(ValueError, "head_size"):
                    harness.recipe_from_sketch(args, SKETCH)
                api.assert_called_once()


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

    def test_compatible_schema_mode_sends_the_schema_when_requested(self):
        reply = {"choices": [{"message": {"content": "{}"}}]}
        with patch.dict(os.environ, {}, clear=True), patch.object(providers, "_post_json", return_value=reply) as send:
            providers.propose("compatible", "vision", "A sketch", harness.MODEL_SCHEMA, SKETCH, "image/png",
                              base_url="http://127.0.0.1:8012/v1", compatible_structured_output=True)
        schema = send.call_args.args[2]["response_format"]
        self.assertEqual(schema, {
            "type": "json_schema",
            "json_schema": {"name": "avatar_recipe", "strict": True, "schema": harness.MODEL_SCHEMA},
        })

    def test_compatible_endpoint_rejects_credentials_in_url_and_nonlocal_http(self):
        for url in ("https://user:password@vision.example/v1", "http://vision.example/v1"):
            with self.subTest(url=url), self.assertRaises(providers.ProviderError):
                providers.propose("compatible", "vision", "A sketch", {}, SKETCH, "image/png", base_url=url)


if __name__ == "__main__":
    unittest.main()
