"""Blender operations for validated, model-authored geometry recipes."""
import json
from math import cos, pi, sin
import struct
from pathlib import Path
from tempfile import TemporaryDirectory

import bpy
from mathutils import Matrix, Vector


BODY_ANCHORS = ((.95, "hips"), (1.17, "spine"), (1.31, "chest"), (1.43, "upper_chest"))


def body_weights(height):
    if height <= BODY_ANCHORS[0][0]:
        return {"hips": 1}
    for (lower, first), (upper, second) in zip(BODY_ANCHORS, BODY_ANCHORS[1:]):
        if height <= upper:
            blend = (height - lower) / (upper - lower)
            return {first: 1 - blend, second: blend}
    return {"upper_chest": 1}


def panel_geometry(points, trim):
    outline = [Vector(point) for point in points]
    size = len(outline)
    center = sum(outline, Vector((0, 0, 0))) / size
    offset = .009 if center.y >= 0 else -.009
    inner = [point.lerp(center, .075) for point in outline] if trim else []
    surface = outline + inner
    outside_faces = ([(i, (i+1)%size, (i+1)%size+size, i+size) for i in range(size)] if trim else [])
    outside_faces.append(tuple(range(len(surface)-size, len(surface))))
    count = len(surface)
    points = surface + [point + Vector((0, -offset, 0)) for point in surface]
    faces = outside_faces + [tuple(i+count for i in reversed(face)) for face in outside_faces]
    faces.extend((i, (i+1)%size, (i+1)%size+count, i+count) for i in range(size))
    edge_faces = [*range(size), *range(size+1, 2*size+1), *range(2*size+2, 3*size+2)] if trim else []
    return points, faces, edge_faces


def loft_geometry(rows, sides, trim):
    # Rings are horizontal even when a crown's centerline leans sideways.
    # A planar brim gets a thin rim so it has volume and consistent normals.
    rings = [list(row) for row in rows]
    if rings[0][2] == rings[-1][2]:
        rings[0][2] -= .004
        rings[-1][2] += .004
    if trim:
        rings.insert(1, [a + .10*(b-a) for a, b in zip(rings[0], rings[1])])
    angles = [2*pi*(index+.5)/sides for index in range(sides)]
    points, indices = [], []
    for index, (x, y, z, rx, ry) in enumerate(rings):
        start = len(points)
        if rx == ry == 0 and index in (0, len(rings)-1):
            points.append((x, y, z))
            indices.append((start,) * sides)
        else:
            points.extend((x + max(rx, .004)*cos(angle), y + max(ry, .004)*sin(angle), z) for angle in angles)
            indices.append(tuple(range(start, len(points))))
    faces = [tuple(reversed(indices[0]))] if indices[0][0] != indices[0][1] else []
    trim_count = len(faces)
    for row, (lower, upper) in enumerate(zip(indices, indices[1:])):
        for index in range(sides):
            following = (index+1)%sides
            face = tuple(dict.fromkeys((lower[index], lower[following], upper[following], upper[index])))
            if len(face) >= 3:
                faces.append(face)
        if row == 0:
            trim_count = len(faces)
    if indices[-1][0] != indices[-1][1]:
        faces.append(indices[-1])
    return points, faces, range(trim_count) if trim else ()


def build_geometry(char, style, mesh, material, collection):
    materials = {}
    props = []
    prop_collection = None
    for part in style["parts"]:
        # Parts with the same color share material slots in the editable and exported models.
        for color in (part["color"], part["trim"]):
            if color and color not in materials:
                materials[color] = material(f"Palette · {color}", color)
        trim = part["trim"]
        if part["shape"] == "panel":
            points, faces, edge_faces = panel_geometry(part["points"], trim)
        else:
            points, faces, edge_faces = loft_geometry(part["points"], part["sides"], trim)
        name = part["id"]
        colored = materials[part["color"]]
        attachment = part["attachment"]
        if attachment == "right_hand":
            if prop_collection is None:
                prop_collection = collection("Handheld · editable geometry", char.scene)
            obj = mesh(name, points, faces, colored, prop_collection)
            props.append(obj)
        else:
            weights = "head" if attachment == "head" else [body_weights(point[2]) for point in points]
            obj = char.weighted(name, points, faces, colored, weights)
        if trim:
            obj.data.materials.append(materials[trim])
            for i in edge_faces:
                obj.data.polygons[i].material_index = 1
    return props


def export_and_pose_prop(char, parts, output, select, write_glb):
    if not parts:
        return
    with TemporaryDirectory(prefix="avatar-handheld-") as temporary:
        intermediate = Path(temporary) / "prop.glb"
        select(parts, parts[0])
        bpy.ops.export_scene.gltf(filepath=str(intermediate), export_format="GLB", use_selection=True,
                                  export_animations=False, export_cameras=False, export_lights=False)
        raw = intermediate.read_bytes()
    length, = struct.unpack_from("<I", raw, 12)
    doc = json.loads(raw[20:20+length])
    doc["asset"].setdefault("extras", {})["ekza_handheld_v1"] = {
        "bone": "rightHand", "offset": [0, 0, 0], "rotation_degrees": [0, 0, 0], "scale": 1,
    }
    write_glb(output / (char.style["id"] + "-handheld.glb"), doc, raw[20+length:])
    hand = char.arm.pose.bones[char.humanoid["rightHand"]]
    # Position the prop upright for the current presentation pose. Its export
    # stays in grip-local coordinates, so gameplay can attach it independently.
    grip = char.arm.matrix_world @ hand.head.lerp(hand.tail, .67)
    for obj in parts:
        obj.parent = char.arm
        obj.parent_type = "BONE"
        obj.parent_bone = hand.name
        obj.matrix_world = Matrix.Translation(grip)
