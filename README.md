# ekza-avatar-pipeline

Build rigged game characters from a sketch or a saved JSON recipe. Each build produces an editable Blender scene, a VRM 1.0 avatar with 52 mapped humanoid bones, an OMOBA-oriented GLB, a four-view preview, and a validation report with SHA-256 hashes. The VRM and GLB include a square portrait in the VRM `thumbnailImage` field. [VRM 1.0 metadata](https://github.com/vrm-c/vrm-specification/blob/master/specification/VRMC_vrm-1.0/meta.md#metathumbnailimage)

## Quick start

You need Python 3.9 or later and Blender. The pipeline has been tested with Blender 5.0.1. The scripts, shape profiles, sample recipe, and rig are included. The CLI detects Blender on your PATH or in the standard macOS application directory. Use `--blender /path/to/blender` to select a different installation.

```sh
python3 avatar_harness.py \
  --spec examples/warrior-sketch.json --author "Your name" \
  --output runs/red-hood
```

A version 1 recipe defines head and body shapes, proportions, colors, and a detail preset. The builder combines these into a stylized character. Use the `hood` face for a dark hood opening, the `cape` detail for a skinned cloak and front mantle, or the `plate` detail for pauldrons, forearm plates, and boots in the accent color. Custom garment cuts, complex hair, facial expressions, and props require additional templates or editing in Blender. Use a new output directory for each build.

The `wide_brim_hat` and `pointed_cowl` head profiles include a shaded face and their own silhouettes. Use `edged_cape` for a cloak and mantle in the torso color with accent-colored trim. Use `contrast_mantle` for a solid accent-colored mantle over the same edged cloak.

## Generate a recipe from a sketch

Choose a model that supports image input and is available in your API account. Set the API key in your environment. The selected provider receives the sketch and your art brief.

| Provider | Environment variable | API |
| --- | --- | --- |
| `openai` | `OPENAI_API_KEY` | Responses |
| `anthropic` | `ANTHROPIC_API_KEY` | Claude Messages |
| `compatible` | `AVATAR_COMPATIBLE_API_KEY` | Chat Completions with image input. Set `--base-url`, for example `http://127.0.0.1:8000/v1`. |

The compatible provider accepts a loopback endpoint without a key. An existing image-capable Ollama model can use `--provider compatible --base-url http://127.0.0.1:11434/v1 --model <installed-model> --compatible-structured-output`. Use structured output with compatible endpoints that accept the Chat Completions JSON Schema response format. To use another provider, generate a recipe separately and pass it to `--spec`. [Ollama OpenAI compatibility](https://docs.ollama.com/api/openai-compatibility)

```sh
python3 avatar_harness.py \
  --sketch /path/to/turnaround.png --provider openai --model "$AVATAR_MODEL" \
  --id crimson-warden --hero-class warrior --author "Your name" \
  --brief "Keep the angular red hood and a clear silhouette" \
  --output runs/crimson-warden
```

Choose `--outfit plate` for rigid armor or `--outfit cape` for a cloak. This choice fixes the recipe's detail profile while the model reads colors and proportions from the sketch. Use `--recipe-only` to save the validated JSON for review. Edit it and pass it to `--spec` to rebuild without another API call. Blender receives validated recipe data. Set author and usage metadata with `--author`, `--avatar-permission`, `--commercial-usage`, and `--allow-redistribution`.

Add `--record-provider-usage` to save a private token receipt. The [inference cost report](docs/local-paid-pilot.md#estimate-inference-spend-in-usd) estimates USD for a standalone build or paid order using observed token counts and an operator rate card.

## Generate geometry and review a render

Use `--geometry` to create version 2 recipes. The model authors polygon outlines and loft cross-sections in meters. The Blender worker builds them on the common humanoid rig, renders four views, and sends that preview alongside the original sketch for one revision. A failed revision leaves the validated draft available. If the initial recipe is invalid, the second call is used to repair it instead of reviewing a render. Use `--draft-only` for one model request or `--geometry --recipe-only` to get the initial geometry data without running Blender.

```sh
python3 avatar_harness.py \
  --sketch /path/to/turnaround.png --geometry \
  --provider openai --model "$AVATAR_MODEL" \
  --id new-mage --hero-class mage --author "Your name" \
  --record-provider-usage --output runs/new-mage
```

For an Ollama model that supports vision and structured outputs, use `--provider compatible --base-url http://127.0.0.1:11434/v1 --compatible-structured-output`. Add `--compatible-no-thinking` if your compatible endpoint supports `reasoning_effort: none`. Draft and revision recipes, validation logs and requested receipts are retained in their pass directories. Rebuild the final `spec.json` through `--spec` without any inference calls.

Geometry parts use simple closed panel outlines or horizontal lofts. Attachment controls whether a part follows the head, blends over the torso, or belongs to an independent right-hand prop. Handheld parts export as `<id>-handheld.glb` with a grip hint. The game must select and bind the prop. A single reference can still leave depth or occluded geometry ambiguous, and exact cloth reconstruction and animation quality need visual review.

With `--record-provider-usage`, `inference-usage.json` totals reported tokens across the draft and revision. Use `python -m avatar_service.inference_cost --job-dir runs/new-mage --provider openai --prices prices.json` to estimate charges from both receipts. The paid sketch queue continues to use its single-request workflow.

## Game integration

- **VRM 1.0 games.** Import `<id>.vrm` and retarget the rig to the game's animation library. An engine may also specify its own material profile, size limits, or required blend shapes.
- **OMOBA.** Use `<id>-omoba.glb` and the class listed in `omoba-import.json`. Add `--omoba-assets /path/to/omoba-bevy/client/assets` to create a local asset overlay and `omoba-env.sh`. To validate both exports with OMOBA, pass `--runtime-validator /path/to/validate-runtime-vrm`. Published skins follow OMOBA's game profile, class binding, and asset approval process.
- **Ekza Studio.** Import the VRM or GLB for editing. The paid-job pilot exposes a signed checkout API with private artifact downloads for Studio server builds.

### OMOBA Combat Test

Build an overlay, then use a compatible OMOBA dev or QA build on a dedicated loopback port.

```sh
python3 avatar_harness.py \
  --spec examples/warrior-sketch.json --author "Your name" \
  --omoba-assets /path/to/omoba-bevy/client/assets \
  --output runs/red-hood-omoba

source runs/red-hood-omoba/omoba-env.sh
export SERVER_ADDR=127.0.0.1:4010 GAME_SERVER_ADDR=127.0.0.1:4010
export OMOBA_MATCH_MODE=dev OMOBA_COMBAT_SANDBOX=1
/path/to/omoba-bevy/target/debug/server &
/path/to/omoba-bevy/target/debug/client --combat-test --hero warrior --avatar avatar-red-hood
```

## Verification and provenance

Run `python3 -B -m unittest discover -v`. The tests use mock API responses, fixture recipes, and temporary asset directories. Each full build validates the humanoid hierarchy, skin weights, export orientation, and artifact formats and dimensions.

The bundled template contains the rig extracted from Wotori's OMOBA Set 01 Warrior scene, created with Codex. The builder and validator are based on OMOBA Shape Parade Set 02. Input sketches are read from user-supplied paths, API keys are read from the environment, and generated assets are written to the output directory.

## Paid generation specifications

[Product, FastAPI service, and payment verification](docs/paid-generation/README.md) describe the Studio checkout, single-host Blender queue, and verification for ETH, SOL, and BNB.

[Local paid-job pilot](docs/local-paid-pilot.md) documents the FastAPI setup, Studio server integration, worker, and testnet verification flow.
