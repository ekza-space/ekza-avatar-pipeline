"""Extract one reusable rig from an authored Blender scene."""
from pathlib import Path
import sys

import bpy


def main():
    source_path, destination = map(Path, sys.argv[sys.argv.index("--") + 1:])
    if destination.exists():
        raise FileExistsError(destination)
    bpy.ops.wm.read_factory_settings(use_empty=True)
    with bpy.data.libraries.load(str(source_path), link=False) as (available, imported):
        names = [name for name in available.objects if name.endswith("_Rig")]
        if len(names) != 1:
            raise ValueError("Source must contain exactly one *_Rig")
        imported.objects = names
    rig = imported.objects[0]
    if rig.type != "ARMATURE" or len(rig.data.bones) != 52 or "vrm_humanoid_map" not in rig:
        raise ValueError("Source is missing the expected 52-bone humanoid")
    bpy.context.scene.collection.objects.link(rig)
    rig.animation_data_clear()
    bpy.data.orphans_purge(do_local_ids=True, do_linked_ids=True, do_recursive=True)
    bpy.ops.wm.save_as_mainfile(filepath=str(destination), compress=True)


if __name__ == "__main__":
    main()
