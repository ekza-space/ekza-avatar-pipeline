#!/usr/bin/env python3
"""Verify the pack's editable sources and its paired VRM 1.0 / OMOBA GLB exports."""

import argparse
import hashlib
import json
import math
import re
import struct
import subprocess
import sys
from collections import deque
from pathlib import Path


MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_JSON_BYTES = 4 * 1024 * 1024
MAX_NODES = 4096
ALLOWED_REQUIRED = {"KHR_materials_unlit", "KHR_texture_transform"}
COMPONENTS = {
    5120: ("b", None), 5121: ("B", 255), 5122: ("h", None),
    5123: ("H", 65535), 5125: ("I", None), 5126: ("f", None),
}
WIDTHS = {"SCALAR": 1, "VEC2": 2, "VEC3": 3, "VEC4": 4, "MAT4": 16}
SLUG = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
IDENTITY = tuple(float(row == column) for row in range(4) for column in range(4))


def bone_parents():
    parents = {"hips": None, "spine": "hips", "chest": "spine",
               "upperChest": "chest", "neck": "upperChest", "head": "neck"}
    for side in ("left", "right"):
        for chain, attachment in [
            (("UpperLeg", "LowerLeg", "Foot", "Toes"), "hips"),
            (("Shoulder", "UpperArm", "LowerArm", "Hand"), "upperChest"),
        ]:
            for limb in chain:
                parents[side + limb], attachment = attachment, side + limb
        for digit in ("Index", "Middle", "Ring", "Little", "Thumb"):
            parts = ("Metacarpal", "Proximal", "Distal") if digit == "Thumb" else (
                "Proximal", "Intermediate", "Distal")
            attachment = side + "Hand"
            for part in parts:
                bone = side + digit + part
                parents[bone], attachment = attachment, bone
    return parents


BONE_PARENTS = bone_parents()


def require(condition, message):
    if not condition:
        raise ValueError(message)


def index(value, sequence, label):
    require(type(value) is int and 0 <= value < len(sequence), f"{label} index out of range")
    return value


def natural(value, label):
    require(type(value) is int and value >= 0, f"{label} must be a nonnegative integer")
    return value


def glb(path):
    require(20 <= path.stat().st_size <= MAX_FILE_BYTES, "GLB size outside OMOBA limits")
    payload = path.read_bytes()
    magic, version, size = struct.unpack_from("<4sII", payload)
    require((magic, version, size) == (b"glTF", 2, len(payload)), "invalid GLB header")
    chunks = {}
    cursor = 12
    while cursor < len(payload):
        require(cursor + 8 <= size, "truncated GLB chunk header")
        length, type_ = struct.unpack_from("<I4s", payload, cursor)
        cursor += 8
        require(length % 4 == 0 and cursor + length <= size, "invalid GLB chunk length")
        chunks[type_] = memoryview(payload)[cursor:cursor + length]
        require(list(chunks) in ([b"JSON"], [b"JSON", b"BIN\x00"]), "unexpected GLB chunks")
        require(type_ != b"JSON" or cursor == 20, "more than one JSON chunk")
        require(type_ != b"BIN\x00" or cursor + length == size, "more than one BIN chunk")
        cursor += length
    require(list(chunks) == [b"JSON", b"BIN\x00"], "missing GLB JSON or BIN chunk")
    require(len(chunks[b"JSON"]) <= MAX_JSON_BYTES, "GLB JSON exceeds OMOBA limit")
    doc = json.loads(bytes(chunks[b"JSON"]))
    binary = chunks[b"BIN\x00"]
    require(doc["asset"]["version"] == "2.0", "asset does not declare glTF 2.0")
    buffers = doc["buffers"]
    require(len(buffers) == 1 and "uri" not in buffers[0], "expected one embedded buffer")
    used = natural(buffers[0]["byteLength"], "buffer length")
    require(0 <= len(binary) - used <= 3, "embedded buffer has the wrong length")
    return doc, binary[:used], hashlib.sha256(payload).hexdigest()


def buffer_view(doc, binary, number):
    views = doc["bufferViews"]
    view = views[index(number, views, "buffer view")]
    require(view["buffer"] == 0, "buffer view points outside embedded buffer")
    offset = natural(view.get("byteOffset", 0), "buffer view offset")
    length = natural(view["byteLength"], "buffer view length")
    require(offset + length <= len(binary), "buffer view exceeds the embedded buffer")
    return view, binary[offset:offset + length]


def accessor(doc, binary, number, shape, allowed_types, normalized=None):
    accessors = doc["accessors"]
    item = accessors[index(number, accessors, "accessor")]
    component = item["componentType"]
    require(item["type"] == shape and component in allowed_types,
            f"accessor {number} has an unexpected type")
    require("sparse" not in item, f"accessor {number} must use dense export data")
    is_normalized = item.get("normalized", False)
    require(type(is_normalized) is bool, f"accessor {number} has invalid normalization")
    if normalized is not None:
        require(is_normalized == normalized, f"accessor {number} has invalid normalization")

    code, divisor = COMPONENTS[component]
    require(not is_normalized or divisor is not None, f"accessor {number} cannot be normalized")
    packed = struct.Struct("<" + code * WIDTHS[shape])
    view, raw = buffer_view(doc, binary, item["bufferView"])
    stride = natural(view.get("byteStride", packed.size), "accessor stride")
    start = natural(item.get("byteOffset", 0), "accessor offset")
    count = natural(item["count"], "accessor count")
    require(count > 0 and stride >= packed.size, f"accessor {number} has invalid layout")
    require(start + (count - 1) * stride + packed.size <= len(raw),
            f"accessor {number} exceeds its buffer view")

    def rows():
        for offset in range(start, start + count * stride, stride):
            values = packed.unpack_from(raw, offset)
            yield tuple(value / divisor for value in values) if is_normalized else values

    return count, rows()


def multiply(a, b):
    return tuple(sum(a[row * 4 + k] * b[k * 4 + column] for k in range(4))
                 for row in range(4) for column in range(4))


def point(matrix, position):
    x, y, z = position
    return tuple(matrix[i] * x + matrix[i + 1] * y + matrix[i + 2] * z + matrix[i + 3]
                 for i in (0, 4, 8))


def vector(node, key, default):
    value = node.get(key, default)
    require(len(value) == len(default)
            and all(type(x) in (int, float) and math.isfinite(x) for x in value),
            f"node has invalid {key}")
    return value


def local_matrix(node):
    require("matrix" not in node, "node must use explicit TRS for OMOBA runtime")
    dx, dy, dz = vector(node, "translation", (0, 0, 0))
    require(max(abs(dx), abs(dy), abs(dz)) <= 1e6, "node translation exceeds OMOBA limit")
    x, y, z, w = vector(node, "rotation", (0, 0, 0, 1))
    require(abs(math.hypot(x, y, z, w) - 1) <= 1e-4, "node rotation is not a unit quaternion")
    scale = vector(node, "scale", (1, 1, 1))
    s = scale[0]
    require(all(1e-6 <= v <= 1e6 and abs(v - s) <= s * 1e-5 for v in scale),
            "node scale is not positive and uniform")
    return (
        s * (1 - 2 * y * y - 2 * z * z), s * (2 * x * y - 2 * z * w),
        s * (2 * x * z + 2 * y * w), dx,
        s * (2 * x * y + 2 * z * w), s * (1 - 2 * x * x - 2 * z * z),
        s * (2 * y * z - 2 * x * w), dy,
        s * (2 * x * z - 2 * y * w), s * (2 * y * z + 2 * x * w),
        s * (1 - 2 * x * x - 2 * y * y), dz,
        0, 0, 0, 1,
    )


def scene_graph(doc):
    nodes = doc["nodes"]
    require(0 < len(nodes) <= MAX_NODES, "node count outside OMOBA limits")
    require(doc.get("scene", 0) == 0, "expected scene 0 as the default scene")
    roots = doc["scenes"][0]["nodes"]
    require(roots and len(roots) == len(set(roots)), "scene 0 has invalid roots")
    for root in roots:
        index(root, nodes, "scene root")

    parents = {}
    for owner, node in enumerate(nodes):
        require("camera" not in node and "KHR_lights_punctual" not in node.get("extensions", {}),
                "studio object leaked into game export")
        for value in node.get("children", []):
            child = index(value, nodes, "child")
            require(child not in parents, "node has duplicate parents")
            parents[child] = owner

    worlds = {}
    queue = deque((root, IDENTITY) for root in roots)
    require(not set(roots).intersection(parents), "scene root has a parent")
    while queue:
        node, parent_matrix = queue.popleft()
        require(node not in worlds, "scene graph contains a cycle")
        worlds[node] = multiply(parent_matrix, local_matrix(nodes[node]))
        queue.extend((child, worlds[node]) for child in nodes[node].get("children", []))
    require(len(worlds) == len(nodes), "export has unreachable nodes or a disconnected cycle")
    return nodes, parents, worlds


def inspect_rig(doc, binary, nodes, parents, worlds):
    require("VRMC_vrm" in doc.get("extensionsUsed", []), "VRM 1.0 extension is undeclared")
    vrm = doc["extensions"]["VRMC_vrm"]
    require(vrm["specVersion"] == "1.0", "expected VRM 1.0")
    meta = vrm["meta"]
    require(isinstance(meta["name"], str) and bool(meta["name"].strip()),
            "VRM metadata has no name")
    require(bool(meta["authors"]) and all(isinstance(a, str) and a.strip() for a in meta["authors"]),
            "VRM metadata has no authors")
    require(meta["licenseUrl"] == "https://vrm.dev/licenses/1.0/", "VRM license URL is invalid")
    raw_bones = vrm["humanoid"]["humanBones"]
    require(raw_bones.keys() == BONE_PARENTS.keys(),
            f"expected the complete set_01 map of {len(BONE_PARENTS)} semantic bones")
    bones = {semantic: index(value["node"], nodes, semantic) for semantic, value in raw_bones.items()}
    inverse = {node: bone for bone, node in bones.items()}
    require(len(inverse) == len(bones), "multiple humanoid bones refer to the same joint")
    for name, expected in BONE_PARENTS.items():
        parent = parents.get(bones[name])
        while parent is not None and parent not in inverse:
            parent = parents.get(parent)
        require(inverse.get(parent) == expected, f"unexpected parent for {name}")

    skins = doc["skins"]
    require(len(skins) == 1, "expected one combined avatar skin")
    skin = skins[0]
    joints = [index(joint, nodes, "skin joint") for joint in skin["joints"]]
    require(len(set(joints)) == len(joints) and set(bones.values()) <= set(joints),
            "skin joints are duplicated or omit humanoid bones")
    if "skeleton" in skin:
        index(skin["skeleton"], nodes, "skin skeleton")
    count, inverse_binds = accessor(doc, binary, skin["inverseBindMatrices"], "MAT4", {5126}, False)
    require(count == len(joints), "inverse bind matrix count does not match joints")
    skin_matrices = []
    for joint, matrix in zip(joints, inverse_binds):
        require(all(math.isfinite(value) for value in matrix), "nonfinite inverse bind matrix")
        row_major = tuple(matrix[column * 4 + row] for row in range(4) for column in range(4))
        require(all(abs(a - b) <= 1e-5 for a, b in zip(row_major[12:], (0, 0, 0, 1))),
                "inverse bind matrix is not affine")
        skin_matrices.append(multiply(worlds[joint], row_major))
    return bones, joints, skin_matrices


def check_materials(doc, binary):
    required = set(doc.get("extensionsRequired", []))
    require(required <= ALLOWED_REQUIRED, "unsupported required glTF extension")
    require(not doc.get("cameras"), "studio camera leaked into game export")
    images = doc.get("images", [])
    for image in images:
        require("uri" not in image and image["mimeType"] in ("image/png", "image/jpeg"),
                "texture image must be embedded PNG or JPEG")
        _, raw = buffer_view(doc, binary, image["bufferView"])
        signature = b"\x89PNG\r\n\x1a\n" if image["mimeType"] == "image/png" else b"\xff\xd8"
        require(bytes(raw[:len(signature)]) == signature, "embedded image signature is invalid")
    textures = doc.get("textures", [])
    for texture in textures:
        index(texture["source"], images, "texture source")
    materials = doc["materials"]
    require(bool(materials), "model has no materials")
    for material in materials:
        require(material.get("alphaMode", "OPAQUE") in {"OPAQUE", "MASK", "BLEND"},
                "material has invalid alpha mode")
        pbr = material.get("pbrMetallicRoughness", {})
        rgba = vector(pbr, "baseColorFactor", (1, 1, 1, 1))
        require(all(0 <= value <= 1 for value in rgba), "base color is outside [0,1]")
        for name in ("metallicFactor", "roughnessFactor"):
            require(0 <= pbr.get(name, 1) <= 1, f"material has invalid {name}")
        for holder, names in (
            (pbr, ("baseColorTexture", "metallicRoughnessTexture")),
            (material, ("normalTexture", "occlusionTexture", "emissiveTexture")),
        ):
            for name in names:
                if name in holder:
                    index(holder[name]["index"], textures, name)


def check_mesh(doc, binary, nodes, bones, joints, matrices):
    meshes = doc["meshes"]
    mesh_nodes = [node for node in nodes if "mesh" in node]
    require(len(mesh_nodes) == 1 and len(meshes) == 1, "expected one joined skinned mesh")
    node = mesh_nodes[0]
    require(node.get("skin") == 0, "avatar mesh is not skinned")
    primitives = meshes[index(node["mesh"], meshes, "mesh")]["primitives"]
    require(bool(primitives), "mesh has no primitives")
    low = [math.inf] * 3
    high = [-math.inf] * 3
    weighted = set()
    total_vertices = 0
    total_triangles = 0
    for primitive in primitives:
        require(primitive.get("mode", 4) == 4, "expected triangle primitives")
        index(primitive["material"], doc["materials"], "primitive material")
        attrs = primitive["attributes"]
        require("JOINTS_1" not in attrs and "WEIGHTS_1" not in attrs,
                "use up to four influences per vertex for OMOBA")
        count, positions = accessor(doc, binary, attrs["POSITION"], "VEC3", {5126}, False)
        n_count, normals = accessor(doc, binary, attrs["NORMAL"], "VEC3", {5126}, False)
        j_count, joint_rows = accessor(doc, binary, attrs["JOINTS_0"], "VEC4", {5121, 5123}, False)
        w_count, weight_rows = accessor(doc, binary, attrs["WEIGHTS_0"], "VEC4", {5121, 5123, 5126})
        require(count == n_count == j_count == w_count, "mismatched vertex attribute counts")
        total_vertices += count
        indices, index_rows = accessor(doc, binary, primitive["indices"], "SCALAR",
                                      {5121, 5123, 5125}, False)
        require(indices % 3 == 0 and all(item[0] < count for item in index_rows),
                "triangle indices are malformed")
        total_triangles += indices // 3
        for position, normal, joint_row, weights in zip(positions, normals, joint_rows, weight_rows):
            require(all(math.isfinite(v) for v in position + normal + weights),
                    "nonfinite vertex data")
            require(0.97 <= math.hypot(*normal) <= 1.03, "vertex normal is not normalized")
            require(all(value < len(joints) for value in joint_row), "invalid vertex joint index")
            require(all(0 <= weight <= 1 for weight in weights)
                    and abs(sum(weights) - 1) <= 1e-4, "vertex weights are not normalized")
            binding = [(j, weight) for j, weight in zip(joint_row, weights) if weight > 1e-6]
            require(len({j for j, _ in binding}) == len(binding), "duplicate effective vertex joint")
            actual = [0.0] * 3
            for joint, weight in binding:
                weighted.add(joints[joint])
                for axis, coord in enumerate(point(matrices[joint], position)):
                    actual[axis] += coord * weight
            for axis, coord in enumerate(actual):
                low[axis] = min(low[axis], coord)
                high[axis] = max(high[axis], coord)
    weighted_names = {semantic for semantic, joint in bones.items() if joint in weighted}
    core = {"head", "leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm",
            "leftUpperLeg", "rightUpperLeg", "leftLowerLeg", "rightLowerLeg",
            "leftFoot", "rightFoot"}
    require(core <= weighted_names, f"skin omits weighted controls: {sorted(core - weighted_names)}")
    extent = [high[axis] - low[axis] for axis in range(3)]
    require(1.10 <= extent[1] <= 2.50 and 0.20 <= extent[0] <= 2.50 and 0.12 <= extent[2] <= 1.50,
            f"implausible skinned metre extents {extent}")
    require(abs(low[1]) <= 0.09, f"feet are off the floor by {low[1]:.3f} m")
    require(abs((low[0] + high[0]) / 2) <= 0.15, "avatar is not centered horizontally")
    return {
        "vertices": total_vertices, "triangles": total_triangles, "primitives": len(primitives),
        "effectively_weighted_bones": len(weighted_names),
        "world_bounds_m": [[round(value, 5) for value in row] for row in (low, high)],
    }


def portrait_dimensions(doc, binary):
    thumbnail = doc["extensions"]["VRMC_vrm"]["meta"].get("thumbnailImage")
    if thumbnail is None:
        return None
    images = doc.get("images", [])
    image = images[index(thumbnail, images, "portrait")]
    require(image["mimeType"] == "image/png", "expected a PNG portrait")
    _, raw = buffer_view(doc, binary, image["bufferView"])
    require(len(raw) >= 24 and raw[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
            "portrait PNG header is invalid")
    width, height = struct.unpack_from(">II", raw, 16)
    require(width == height and 0 < width <= 4096, "portrait must be square")
    return [width, height]


def inspect_asset(path):
    doc, binary, digest = glb(path)
    nodes, parents, worlds = scene_graph(doc)
    bones, joints, matrices = inspect_rig(doc, binary, nodes, parents, worlds)
    check_materials(doc, binary)
    mesh_stats = check_mesh(doc, binary, nodes, bones, joints, matrices)
    report = {
        "sha256": digest, "bytes": path.stat().st_size, "version": "VRM 1.0",
        "nodes": len(nodes), "human_bones": len(bones), "joints": len(joints),
        "materials": len(doc["materials"]), "images": len(doc.get("images", [])), **mesh_stats,
    }
    portrait = portrait_dimensions(doc, binary)
    if portrait:
        report["portrait_pixels"] = portrait
    return doc, binary, bones, report


def runtime_difference(source, runtime):
    source_doc, source_bin, source_bones, source_report = source
    runtime_doc, runtime_bin, runtime_bones, runtime_report = runtime
    require(source_bones == runtime_bones, "source and game semantic bone maps differ")
    require(source_bin == runtime_bin, "source and game BIN data differ")
    require(source_report["triangles"] == runtime_report["triangles"], "source and game meshes differ")
    shared_fields = set(source_doc) | set(runtime_doc)
    require(all(source_doc.get(name) == runtime_doc.get(name)
                for name in shared_fields - {"nodes", "scenes"}),
            "game export changed data beyond node and scene transforms")
    source_nodes = source_doc["nodes"]
    runtime_nodes = runtime_doc["nodes"]
    require(runtime_nodes[:-1] == source_nodes, "game export changed source nodes")
    facing = runtime_nodes[-1]
    turn = facing.get("rotation")
    require(turn in ([0, 1, 0, 0], [0, -1, 0, 0]),
            "game export is missing the 180-degree OMOBA facing rotation")
    source_roots = set(source_doc["scenes"][0]["nodes"])
    mesh_roots = {i for i in source_roots if "skin" in source_nodes[i]}
    require(len(source_roots - mesh_roots) == len(mesh_roots) == 1,
            "source rig and skinned mesh must be separate scene-0 roots")
    require(set(facing.get("children", [])) == source_roots - mesh_roots,
            "game facing rotation must wrap the rig only")
    require(set(runtime_doc["scenes"][0]["nodes"]) == mesh_roots | {len(runtime_nodes) - 1},
            "runtime scene roots do not match the OMOBA rig wrapper")


def png_size(path):
    with path.open("rb") as stream:
        head = stream.read(24)
    require(len(head) == 24 and head[:16] == b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR",
            "turnaround file is not a PNG")
    width, height = struct.unpack(">II", head[16:])
    require(width >= 1000 and height >= 440 and width >= 1.65 * height,
            "turnaround PNG has unexpected resolution or layout")
    return [width, height]


def find_turnaround(pack, entry):
    slug = entry["id"]
    filename = f"{slug}-turnaround.png"
    candidates = [pack / filename, pack / slug / filename, pack / "turntables" / filename]
    override = entry.get("turntable") or entry.get("turnaround")
    if override:
        explicit = (pack / override).resolve()
        require(pack.resolve() in explicit.parents, "turnaround override points outside its pack")
        candidates.insert(0, explicit)
    return next((path for path in candidates if path.is_file()), candidates[0])


def verify_entry(pack, entry, validator):
    slug = entry["id"]
    directory = pack / slug
    blend = directory / f"{slug}.blend"
    source_path = directory / f"{slug}.vrm"
    runtime_path = directory / f"{slug}-omoba.glb"
    turnaround = find_turnaround(pack, entry)
    dimensions = png_size(turnaround)
    with blend.open("rb") as stream:
        header = stream.read(7)
    require(blend.stat().st_size >= 1000
            and header.startswith((b"BLENDER", b"\x28\xb5\x2f\xfd", b"\x1f\x8b")),
            "editable source is not a Blender file")
    source = inspect_asset(source_path)
    runtime = inspect_asset(runtime_path)
    runtime_difference(source, runtime)
    result = {
        "id": slug, "name": entry["name"], "turnaround_pixels": dimensions,
        "blend_bytes": blend.stat().st_size,
        "vrm": source[-1], "game_glb": runtime[-1],
    }
    if entry.get("recipe_version") == 2 and any(
        part["attachment"] == "right_hand" for part in entry["parts"]
    ):
        prop = directory / f"{slug}-handheld.glb"
        doc, binary, digest = glb(prop)
        grip = doc["asset"].get("extras", {}).get("ekza_handheld_v1")
        require(isinstance(grip, dict) and grip.get("bone") == "rightHand"
                and set(grip) == {"bone", "offset", "rotation_degrees", "scale"}
                and not doc.get("skins") and bool(doc.get("meshes")), "invalid standalone handheld prop")
        check_materials(doc, binary)
        triangles = 0
        for model in doc["meshes"]:
            for primitive in model["primitives"]:
                count, positions = accessor(doc, binary, primitive["attributes"]["POSITION"], "VEC3", {5126}, False)
                require(all(math.isfinite(coord) for position in positions for coord in position),
                        "handheld prop has nonfinite positions")
                size, indices = accessor(doc, binary, primitive["indices"], "SCALAR", {5121, 5123, 5125}, False)
                require(primitive.get("mode", 4) == 4 and size % 3 == 0
                        and all(item[0] < count for item in indices), "handheld prop has invalid triangles")
                triangles += size // 3
        require(0 < triangles <= 25_000, "handheld prop exceeds the triangle budget")
        result["handheld"] = {"path": prop.name, "sha256": digest, "triangles": triangles}
    if validator:
        result["runtime_validator"] = []
        for path in (source_path, runtime_path):
            process = subprocess.run([str(validator), str(path)], capture_output=True, text=True,
                                     timeout=30, check=False)
            require(process.returncode == 0,
                    f"{path.name}: native runtime validator rejected file: {process.stderr.strip()}")
            lines = process.stdout.strip().splitlines()
            require(bool(lines), f"{path.name}: native runtime validator gave no result")
            result["runtime_validator"].append(lines[0])
    warnings = []
    if runtime[-1]["triangles"] > 25_000:
        warnings.append("more than 25,000 triangles")
    if runtime[-1]["primitives"] > 8:
        warnings.append("more than eight material batches")
    if warnings:
        result["warnings"] = warnings
    return result


def roster(pack):
    manifest = json.loads((pack / "roster.json").read_text(encoding="utf-8"))
    require(isinstance(manifest["collection"], str) and manifest["collection"].strip(),
            "roster has no collection name")
    entries = manifest["avatars"]
    require(isinstance(entries, list) and bool(entries), "roster has no avatars")
    names = set()
    avatars = {}
    for entry in entries:
        slug, name, class_id = entry["id"], entry["name"], entry["class"]
        require(isinstance(slug, str) and SLUG.fullmatch(slug), "avatar id is not a canonical slug")
        require(isinstance(class_id, str) and SLUG.fullmatch(class_id),
                f"{slug}: avatar class is not a canonical slug")
        require(isinstance(name, str) and name.strip() == name and bool(name),
                f"{slug}: avatar needs a display name")
        require(slug not in avatars and name.casefold() not in names,
                f"{slug}: duplicate avatar id or name")
        avatars[slug] = entry
        names.add(name.casefold())
    return manifest["collection"], avatars


def check_staged_catalog(assets, collection, avatars, entries, prefix):
    manifest = json.loads((assets / "avatars" / "manifest.json").read_text(encoding="utf-8"))
    indexed = {}
    for row in manifest["avatars"]:
        require(row["slug"] not in indexed, f"duplicate staged slug: {row['slug']}")
        indexed[row["slug"]] = row
    checked = []
    for result in avatars:
        identifier = result["id"]
        slug = f"{prefix}-{identifier}"
        require(slug in indexed, f"missing staged avatar: {slug}")
        row = indexed[slug]
        require(row["display_name"] == entries[identifier]["name"] and row["collection"] == collection,
                f"staged avatar metadata mismatch: {slug}")
        require(row.get("license") and row.get("source_url"), f"staged provenance missing: {slug}")
        model = assets / "avatars" / f"{slug}.glb"
        require(hashlib.sha256(model.read_bytes()).hexdigest() == result["game_glb"]["sha256"],
                f"staged game model checksum mismatch: {slug}")
        checked.append(slug)
    return checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, default=Path(__file__).resolve().parent.parent)
    parser.add_argument("--only", nargs="+", metavar="ID")
    parser.add_argument("--runtime-validator", type=Path, metavar="EXECUTABLE")
    parser.add_argument("--staged-assets", type=Path, metavar="ASSET_ROOT")
    parser.add_argument("--prefix", default="set02", help="slug prefix for the staged catalog")
    parser.add_argument("--json", "--output", dest="report_path", type=Path, metavar="REPORT")
    args = parser.parse_args()
    pack = args.pack.expanduser().resolve()
    validator = args.runtime_validator.expanduser().resolve() if args.runtime_validator else None
    try:
        collection, entries = roster(pack)
        selected = args.only or list(entries)
        require(len(selected) == len(set(selected)), "duplicate id in --only")
        require(set(selected) <= entries.keys(), f"unknown ids: {sorted(set(selected) - entries.keys())}")
        require(SLUG.fullmatch(args.prefix), "prefix is not a canonical slug")
    except (OSError, ValueError, TypeError, KeyError) as error:
        parser.exit(1, f"Invalid roster: {error}\n")

    report = {"collection": collection, "checked": len(selected), "avatars": [], "errors": []}
    for slug in selected:
        try:
            result = verify_entry(pack, entries[slug], validator)
        except (OSError, ValueError, TypeError, KeyError, struct.error,
                IndexError, subprocess.SubprocessError) as error:
            report["errors"].append({"id": slug, "error": str(error)})
            print(f"{slug}: FAIL ({error})", file=sys.stderr)
        else:
            report["avatars"].append(result)
            print(f"{slug}: VRM 1.0 · {result['vrm']['human_bones']} bones · "
                  f"{result['game_glb']['triangles']} triangles")
            for warning in result.get("warnings", []):
                print(f"{slug}: {warning}", file=sys.stderr)
    if args.staged_assets and not report["errors"]:
        try:
            report["staged_catalog"] = check_staged_catalog(
                args.staged_assets.expanduser(), collection, report["avatars"], entries, args.prefix)
        except (OSError, ValueError, TypeError, KeyError) as error:
            report["errors"].append({"id": "staged-catalog", "error": str(error)})
            print(f"staged catalog: FAIL ({error})", file=sys.stderr)
        else:
            print(f"staged catalog: {len(report['staged_catalog'])} entries match verified GLBs")
    report["passed"] = not report["errors"]
    if args.report_path:
        args.report_path.parent.mkdir(parents=True, exist_ok=True)
        args.report_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n",
                                    encoding="utf-8")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
