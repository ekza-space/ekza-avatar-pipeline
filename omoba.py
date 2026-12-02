"""Package an avatar for local OMOBA Combat Test."""
from __future__ import annotations

import json
from pathlib import Path
import shlex
import shutil


def omoba_import(spec: dict) -> dict:
    slug = "avatar-" + spec["id"]
    folder = spec["id"]
    result = {
        "version": 1,
        "slug": slug,
        "class": spec["class"],
        "display_name": spec["name"],
        "model": f"{folder}/{folder}-omoba.glb",
        "preview": f"{folder}/{folder}-turnaround.png",
        "client_args": ["--combat-test", "--hero", spec["class"], "--avatar", slug],
    }
    if spec.get("version") == 2 and any(part["attachment"] == "right_hand" for part in spec["parts"]):
        result["handheld"] = f"{folder}/{folder}-handheld.glb"
    return result


def stage_omoba(base: Path, job: Path, asset: dict, author: str) -> None:
    base = base.expanduser().resolve(strict=True)
    if job.resolve().is_relative_to(base):
        raise ValueError("Put the output job outside the OMOBA asset root")
    base_avatars = base / "avatars"
    manifest = json.loads((base_avatars / "manifest.json").read_text(encoding="utf-8"))
    slug = asset["slug"]
    model_name, preview_name = f"{slug}.glb", f"{slug}-preview.png"
    if (any(row["slug"] == slug for row in manifest["avatars"])
            or any((base_avatars / name).exists() or (base_avatars / name).is_symlink()
                   for name in (model_name, preview_name))):
        raise ValueError(f"OMOBA avatar already exists: {slug}. Choose a new --id or update the recipe.")

    overlay = job / "omoba-assets"
    avatars = overlay / "avatars"
    avatars.mkdir(parents=True, exist_ok=False)
    for entry in base.iterdir():
        if entry.name != "avatars":
            (overlay / entry.name).symlink_to(entry.resolve(), target_is_directory=entry.is_dir())
    for entry in base_avatars.iterdir():
        if entry.name != "manifest.json":
            (avatars / entry.name).symlink_to(entry.resolve(), target_is_directory=entry.is_dir())
    shutil.copyfile(job / asset["model"], avatars / model_name)
    shutil.copyfile(job / asset["preview"], avatars / preview_name)
    manifest["avatars"].append({
        "slug": slug,
        "display_name": asset["display_name"],
        "collection": "Ekza Avatar Pipeline",
        "author": author,
        "license": "VRM Public License 1.0",
        "source_url": (job / asset["preview"]).resolve().as_uri(),
        "thumbnail": preview_name,
        "free": True,
    })
    path = avatars / "manifest.json"
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    env = {"OMOBA_ASSET_DIR": str(overlay), "OMOBA_AVATAR_MANIFEST": str(path)}
    (job / "omoba-env.sh").write_text(
        "".join(f"export {name}={shlex.quote(value)}\n" for name, value in env.items()),
        encoding="utf-8",
    )
