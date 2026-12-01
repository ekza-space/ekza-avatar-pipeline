"""Render a settled job using the packaged Blender pipeline."""
from __future__ import annotations

from contextlib import contextmanager
import fcntl
import json
import logging
import os
from pathlib import Path
import shutil
import signal
import sqlite3
import subprocess
import sys
import time

from avatar_harness import MAC_BLENDER, sha256, validate_recipe
from providers import PROVIDER_KEYS, provider_configured
from .delivery import recipe_checkpoint
from .inference_receipts import import_receipt, recover_receipts
from .storage import is_disk_full
from .store import InferencePlan


HARNESS = Path(__file__).resolve().parents[1] / "avatar_harness.py"
MAX_RECIPE_OUTPUT_TOKENS = 4096


class WorkerBusy(RuntimeError):
    pass


@contextmanager
def renderer_lock(root: Path):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / ".worker.lock").open("ab") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise WorkerBusy("The single-host render slot is already held") from exc
        yield stream.fileno()


def terminate_group(process):
    try:
        os.killpg(process.pid, signal.SIGTERM)
        process.wait(timeout=5)
    except ProcessLookupError:
        process.wait()
    except subprocess.TimeoutExpired:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        process.wait()


def render(command, attempt, root_fd, heartbeat, timeout, *, extra_env=None, log_name="worker.log", observe=None):
    env = {key: os.environ[key] for key in ("PATH", "LANG", "LC_ALL") if key in os.environ}
    env.update(extra_env or {})
    with (attempt / log_name).open("xb") as log:
        process = subprocess.Popen(
            command, cwd=attempt, env=env, stdout=log, stderr=subprocess.STDOUT,
            start_new_session=True, pass_fds=(root_fd,),
        )
        started = time.monotonic()
        deadline = started + timeout
        renew_at = started + 10
        try:
            while True:
                now = time.monotonic()
                remaining = deadline - now
                if remaining <= 0:
                    raise RuntimeError("render_deadline")
                try:
                    returncode = process.wait(timeout=min(1 if observe else 10, remaining, max(0, renew_at - now)))
                except subprocess.TimeoutExpired:
                    if observe and observe():
                        observe = None
                    now = time.monotonic()
                    if now >= renew_at:
                        if not heartbeat():
                            raise RuntimeError("lease_lost")
                        renew_at = now + 10
                    continue
                if returncode:
                    raise RuntimeError("render_failed")
                return
        finally:
            if process.poll() is None:
                terminate_group(process)


def durable(path: Path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def verify_manifest(output, job_id):
    report = json.loads((output / "verification.json").read_text(encoding="utf-8"))
    job = json.loads((output / "job.json").read_text(encoding="utf-8"))
    if report.get("passed") is not True or job.get("status") != "verified" or job.get("id") != job_id:
        raise RuntimeError("validation_failed")
    names = {
        "blend": f"{job_id}/{job_id}.blend",
        "vrm": f"{job_id}/{job_id}.vrm",
        "omoba_glb": f"{job_id}/{job_id}-omoba.glb",
        "turnaround": f"{job_id}/{job_id}-turnaround.png",
        "recipe": "spec.json",
        "import_manifest": "omoba-import.json",
        "validation_report": "verification.json",
    }
    expected = {item["path"]: item["sha256"] for item in job["artifacts"]}
    manifest = []
    for kind, name in names.items():
        path = output / name
        if path.is_symlink() or not path.is_file() or not path.resolve().is_relative_to(output.resolve()):
            raise RuntimeError("missing_artifact")
        digest = sha256(path)
        if kind in ("blend", "vrm", "omoba_glb", "turnaround") and expected.get(name) != digest:
            raise RuntimeError("artifact_digest_mismatch")
        if kind == "recipe" and job.get("spec_sha256") != digest:
            raise RuntimeError("recipe_digest_mismatch")
        durable(path)
        manifest.append({"id": kind, "kind": kind, "filename": path.name, "path": name,
                         "bytes": path.stat().st_size, "sha256": digest})
    return manifest


class Worker:
    def __init__(self, store, root: Path, *, blender=None, runtime_validator=None, timeout=750,
                 provider=None, model=None, compatible_url=None, compatible_structured_output=False):
        if compatible_structured_output and provider != "compatible":
            raise ValueError("--compatible-structured-output requires --provider compatible")
        self.store = store
        self.root = root.resolve()
        self.blender = blender
        self.runtime_validator = runtime_validator
        self.timeout = timeout
        self.provider, self.model, self.compatible_url = provider, model, compatible_url
        self.compatible_structured_output = compatible_structured_output

    def run_once(self) -> bool:
        with renderer_lock(self.root) as fd:
            provider, model = self.provider, self.model
            if self.store.environment == "mainnet":
                self._check_render_tools()
                if not provider_configured(provider, model, self.compatible_url):
                    provider = model = None
            recovered = recover_receipts(self.store, self.root, running_only=True)
            if recovered["invalid_jobs"]:
                logging.getLogger(__name__).warning("Could not import a provider receipt from an interrupted attempt")
            inference = InferencePlan(provider, model, self._has_recipe_checkpoint)
            claim = self.store.claim(inference=inference)
            if claim is None:
                return False
            try:
                self._run(claim, fd)
            except RuntimeError as error:
                codes = {
                    "render_failed", "render_deadline", "validation_failed", "missing_artifact",
                    "artifact_digest_mismatch", "recipe_digest_mismatch", "recipe_outcome_unknown",
                    "provider_unconfigured", "input_digest_mismatch",
                }
                reason = str(error) if str(error) in codes else "render_needs_attention"
                if reason == "render_failed" and self.store.storage_status()["renderer_blocked"]:
                    self._finish_storage_error(claim)
                else:
                    self.store.finish(claim, None, reason)
            except (OSError, sqlite3.Error) as error:
                if is_disk_full(error):
                    self._finish_storage_error(claim)
                elif isinstance(error, sqlite3.Error):
                    raise
                else:
                    self.store.finish(claim, None, "render_needs_attention")
            except (ValueError, KeyError, TypeError):
                self.store.finish(claim, None, "render_needs_attention")
            return True

    def _check_render_tools(self) -> None:
        blender = shutil.which(os.path.expanduser(str(self.blender or "blender")))
        if self.blender is None and blender is None:
            blender = shutil.which(str(MAC_BLENDER))
        if blender is None:
            raise RuntimeError("Mainnet renderer requires an executable Blender")
        self.blender = Path(blender).resolve()
        if self.runtime_validator is not None:
            validator = self.runtime_validator.expanduser().resolve()
            if shutil.which(str(validator)) is None:
                raise RuntimeError("Configured runtime validator is not executable")
            self.runtime_validator = validator

    def _finish_storage_error(self, claim) -> None:
        try:
            self.store.finish(claim, None, "storage_exhausted")
        except sqlite3.Error as error:
            if not is_disk_full(error):
                raise
            logging.getLogger(__name__).warning("Unable to record a render failure while the database volume is full")

    def _has_recipe_checkpoint(self, job_id: str) -> bool:
        return recipe_checkpoint(self.root, job_id) is not None

    def _run(self, claim, fd):
        job = self.root / claim.job_id
        attempt = job / f"attempt-{claim.fence}"
        attempt.mkdir(mode=0o700, parents=True)
        recipe = self._recipe(claim, job, attempt, fd)
        output = attempt / "staging"
        command = [
            sys.executable, "-B", str(HARNESS), "--spec", str(recipe), "--output", str(output),
            f"--author={claim.payload['author']}", "--avatar-permission", claim.payload["avatar_permission"],
            "--commercial-usage", claim.payload["commercial_usage"],
        ]
        if claim.payload["allow_redistribution"]:
            command.append("--allow-redistribution")
        if self.blender:
            command.extend(("--blender", str(self.blender)))
        if self.runtime_validator:
            command.extend(("--runtime-validator", str(self.runtime_validator)))
        if not self.store.advance_job_stage(claim, "rendering"):
            raise RuntimeError("lease_lost")

        def record_validation():
            # The harness opens this log immediately before starting its verifier.
            if not (output / "verify.log").is_file():
                return False
            if not self.store.advance_job_stage(claim, "validating"):
                raise RuntimeError("lease_lost")
            return True

        render(command, attempt, fd, lambda: self.store.heartbeat(claim), self.timeout, observe=record_validation)
        if not self.store.advance_job_stage(claim, "validating"):
            raise RuntimeError("lease_lost")
        manifest = verify_manifest(output, claim.job_id)
        durable(output / claim.job_id)
        durable(output)
        if not self.store.heartbeat(claim):
            raise RuntimeError("lease_lost")
        published = attempt / "published"
        output.rename(published)
        durable(attempt)
        durable(job)
        durable(self.root)
        for artifact in manifest:
            artifact["path"] = str((published / artifact["path"]).relative_to(self.root))
        if not self.store.finish(claim, manifest):
            raise RuntimeError("lease_lost")

    def _recipe(self, claim, job, attempt, fd):
        if "recipe" in claim.payload:
            recipe = attempt / "recipe.json"
            recipe.write_text(json.dumps(claim.payload["recipe"], ensure_ascii=False), encoding="utf-8")
            return recipe

        outfit = claim.payload.get("outfit")
        checkpoint = job / "recipe.json"
        if checkpoint.is_file():
            if outfit:
                self._validate_sketch_recipe(claim, checkpoint)
            return checkpoint
        if not claim.inference_reserved:
            raise RuntimeError("recipe_outcome_unknown")
        if self.provider not in PROVIDER_KEYS or not self.model:
            raise RuntimeError("provider_unconfigured")
        upload = claim.payload["upload"]
        sketch = self.root / "inputs" / upload["sha256"]
        if sketch.stat().st_size != upload["bytes"] or sha256(sketch) != upload["sha256"]:
            raise RuntimeError("input_digest_mismatch")

        # A provider outage may still have charged the call. Record the dispatch
        # before sending it and require an operator to resolve uncertain outcomes.
        marker = job / "recipe-requested"
        try:
            marker.touch(exist_ok=False)
        except FileExistsError as exc:
            raise RuntimeError("recipe_outcome_unknown") from exc
        durable(marker)
        durable(job)
        durable(self.root)
        output = attempt / "proposal"
        command = [
            sys.executable, "-B", str(HARNESS), "--sketch", str(sketch), "--recipe-only",
            "--provider", self.provider, "--model", self.model, "--id", claim.job_id,
            "--max-output-tokens", str(MAX_RECIPE_OUTPUT_TOKENS),
            "--record-provider-usage",
            "--hero-class", claim.payload["class"], f"--brief={claim.payload['brief']}",
            "--output", str(output),
        ]
        if outfit:
            command.extend(("--outfit", outfit))
        if self.compatible_url:
            command.extend(("--base-url", self.compatible_url))
        if self.compatible_structured_output:
            command.append("--compatible-structured-output")
        key = PROVIDER_KEYS[self.provider]
        extra_env = {key: os.environ[key]} if key in os.environ else {}
        try:
            render(command, attempt, fd, lambda: self.store.heartbeat(claim), 90,
                   extra_env=extra_env, log_name="proposal.log")
        except RuntimeError as exc:
            raise RuntimeError("recipe_outcome_unknown") from exc
        finally:
            import_receipt(self.store, self.root, claim.job_id, claim.fence)
        candidate = output / "spec.json"
        self._validate_sketch_recipe(claim, candidate)
        durable(candidate)
        if not self.store.heartbeat(claim):
            raise RuntimeError("lease_lost")
        candidate.rename(checkpoint)
        durable(job)
        return checkpoint

    @staticmethod
    def _validate_sketch_recipe(claim, recipe: Path) -> None:
        spec = validate_recipe(json.loads(recipe.read_text(encoding="utf-8")))
        outfit = claim.payload.get("outfit")
        if (spec["id"] != claim.job_id or spec["class"] != claim.payload["class"]
                or (outfit and spec["detail"] != outfit)):
            raise RuntimeError("recipe_outcome_unknown")
