"""Regression checks for model-authored geometry and render feedback."""
import json
import contextlib
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import avatar_harness as harness
from geometry_recipe import apply_revision, validate_draft
import providers

PNG = b"\x89PNG\r\n\x1a\n" + b"fixture"
HEAD = {"id": "crown", "shape": "loft", "attachment": "head", "color": "4455AA",
        "trim": "", "sides": 10, "points": [[0, 0, 1.50, .09, .09], [0, 0, 1.77, .15, .10]]}
DRAFT = {"name": "Test Mage", "width": .54, "clothing": "493873", "boots": "EEEEEF", "parts": [HEAD]}


class GeometryRecipeTests(unittest.TestCase):
    def test_geometry_rejects_code_and_unbounded_sections(self):
        for change in (
            {"script": "example.py"},
            {"attachment": "file"},
            {"points": [[0, 0, 1.5, 20, .1], [0, 0, 1.7, .10, .10]]},
            {"points": [HEAD["points"][0], HEAD["points"][0]]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                validate_draft({**DRAFT, "parts": [{**HEAD, **change}]})

    def test_revision_replaces_by_id_and_preserves_required_head(self):
        edited, _ = apply_revision(DRAFT, {
            "parts": [{**HEAD, "color": "FFFFFF"}], "remove": [], "review": "Brighten the crown.",
        })
        self.assertEqual(edited["parts"][0]["color"], "FFFFFF")
        with self.assertRaises(ValueError):
            apply_revision(DRAFT, {"parts": [], "remove": ["crown"], "review": "Remove the whole head."})

    def test_normalizes_provider_padding_and_ring_order(self):
        loft = {**HEAD, "points": [row + [0] for row in reversed(HEAD["points"])]}
        panel = {"id": "badge", "shape": "panel", "attachment": "body", "color": "CCBB99",
                 "trim": "", "sides": 0, "points": [[0, -.24, 1.3, 0, 0], [.08, -.24, 1.2, 0, 0],
                                                   [-.08, -.24, 1.2, 0, 0]]}
        first, second = validate_draft({**DRAFT, "parts": [loft, panel]})["parts"]
        self.assertEqual(first, HEAD)
        self.assertEqual(second["sides"], 4)
        self.assertTrue(all(len(point) == 3 for point in second["points"]))

    def test_harness_sends_original_and_render_and_keeps_draft_on_invalid_revision(self):
        for valid in (True, False):
            with self.subTest(valid=valid), TemporaryDirectory() as tmp:
                root = Path(tmp)
                args = harness.arguments([
                    "--geometry", "--sketch", "example.png", "--provider", "compatible", "--model", "fixture",
                    "--base-url", "http://127.0.0.1:11434/v1", "--id", "test-mage",
                    "--hero-class", "mage", "--author", "A", "--output", str(root),
                ])
                revision = {"parts": [{**HEAD, "color": "FFFFFF"}] if valid else [],
                            "remove": [] if valid else ["crown"], "review": "Adjust the crown."}

                def build(_, spec, directory):
                    self.assertEqual(spec["version"], 2)
                    model = directory / "test-mage"
                    model.mkdir()
                    (model / "test-mage-turnaround.png").write_bytes(PNG + b"render")
                    (directory / "verification.json").write_text('{"passed":true}')
                    return {"approved": True}

                with patch.object(harness, "build", side_effect=build), patch.object(
                    harness, "propose", side_effect=[json.dumps(DRAFT), json.dumps(revision)]
                ) as api, contextlib.redirect_stderr(StringIO()):
                    spec, result = harness.geometry_from_sketch(args, PNG, root)
                self.assertEqual(api.call_args_list[0].kwargs["additional_images"], ())
                self.assertEqual(api.call_args_list[1].args[-2:], (PNG, "image/png"))
                self.assertEqual(api.call_args_list[1].kwargs["additional_images"], ((PNG + b"render", "image/png"),))
                self.assertEqual(spec["parts"][0]["color"], "FFFFFF" if valid else "4455AA")
                self.assertEqual(result["geometry"]["revision"], "applied" if valid else "draft_retained")
                self.assertTrue((root / "test-mage" / "test-mage-turnaround.png").is_file())

    def test_openai_uses_both_pngs_and_neither_is_a_remote_url(self):
        reply = {"output": [{"type": "message", "content": [{"type": "output_text", "text": "{}"}]}]}
        with patch.dict("os.environ", {"OPENAI_API_KEY": "fixture"}), patch(
            "providers._post_json", return_value=reply
        ) as send:
            providers.propose("openai", "fixture", "Review", harness.MODEL_SCHEMA, PNG, "image/png",
                              additional_images=((PNG + b"render", "image/png"),))
        content = send.call_args.args[2]["input"][0]["content"]
        self.assertEqual([part["type"] for part in content], ["input_text", "input_image", "input_image"])
        self.assertTrue(all(part["image_url"].startswith("data:image/png;base64,") for part in content[1:]))
        self.assertNotEqual(content[1]["image_url"], content[2]["image_url"])
