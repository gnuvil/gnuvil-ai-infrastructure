"""Long-skirt fix for auto-rigged characters (Blender, CPU).
Auto-rigs bind skirt vertices to one leg, so a step tears the skirt between the legs. This diffuses the
weights of vertices in the skirt zone (between the hips and just above the ankles, not inside a leg volume)
so the skirt follows a blend of both legs and the hips. Feet and everything above the hips stay untouched.
python rig_fix_skirt.py --mesh rigged.glb --out dir [--legs bone_13,bone_17] [--hips bone_0] [--repeat 40]"""
import argparse, math, os
import bpy, bmesh, mathutils

ap = argparse.ArgumentParser()
ap.add_argument("--mesh", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--name", default="rigged_skirtfix")
ap.add_argument("--hips", default=None, help="hip bone name (default: root bone)")
ap.add_argument("--legs", default=None, help="comma list of the two upper-leg bones (default: root children below the hips)")
ap.add_argument("--repeat", type=int, default=40)
ap.add_argument("--leg-radius", type=float, default=0.045, help="fraction of height treated as 'inside the leg'")
a = ap.parse_args()
os.makedirs(a.out, exist_ok=True)
bpy.ops.wm.read_factory_settings(use_empty=True)
bpy.ops.import_scene.gltf(filepath=a.mesh)
scene = bpy.context.scene
arm = next((o for o in scene.objects if o.type == "ARMATURE"), None)
if arm is None:
    raise RuntimeError(f"no ARMATURE object found in {a.mesh}")
all_meshes = [o for o in scene.objects if o.type == "MESH"]
meshes = [o for o in all_meshes if len(o.vertex_groups) and any(m.type == "ARMATURE" for m in o.modifiers)]
print("BITDA {\"stage\": \"meshes\", \"skinned\": %d, \"all\": %d}" % (len(meshes), len(all_meshes)), flush=True)
if not meshes:
    raise RuntimeError(f"no skinned meshes found in {a.mesh}")
pts = [o.matrix_world @ v.co for o in meshes for v in o.data.vertices]
if not pts:
    raise RuntimeError(f"skinned meshes in {a.mesh} contain no vertices")
zmin = min(p.z for p in pts); zmax = max(p.z for p in pts); H = zmax - zmin

bones = arm.data.bones
if a.hips:
    if a.hips not in bones:
        raise RuntimeError(f"hip bone {a.hips!r} not found in armature")
    hips = bones[a.hips]
else:
    hips = next((b for b in bones if b.parent is None), None)
    if hips is None:
        raise RuntimeError(f"no root bone found in armature of {a.mesh}")
if a.legs:
    legs = []
    for raw in a.legs.split(","):
        n = raw.strip()
        if not n:
            continue
        if n not in bones:
            raise RuntimeError(f"leg bone {n!r} not found in armature")
        legs.append(bones[n])
else:   # children of the root whose chain goes down
    legs = [c for c in hips.children if (arm.matrix_world @ c.tail_local).z < (arm.matrix_world @ c.head_local).z - 0.05 * H
            or any((arm.matrix_world @ g.head_local).z < zmin + 0.4 * H for g in c.children_recursive)]
if not legs:
    raise RuntimeError(f"no leg bones detected under hip bone {hips.name!r}")
leg_chains = []
for l in legs:
    chain = [l] + [b for b in l.children_recursive]
    leg_chains.append([(arm.matrix_world @ b.head_local, arm.matrix_world @ (b.children[0].head_local if b.children else b.tail_local)) for b in chain])
hip_z = (arm.matrix_world @ hips.head_local).z
ankle_z = min(min(seg[0].z for seg in ch) for ch in leg_chains) + 0.08 * H
print("BITDA {\"stage\": \"skirt_zone\", \"hips\": \"%s\", \"legs\": \"%s\", \"hip_z\": %.3f, \"ankle_z\": %.3f}" % (
    hips.name, ",".join(l.name for l in legs), (hip_z - zmin) / H, (ankle_z - zmin) / H), flush=True)

def seg_dist(p, a_, b_):
    ab = b_ - a_; t = max(0.0, min(1.0, (p - a_).dot(ab) / max(ab.length_squared, 1e-12)))
    return (a_ + ab * t - p).length

total = 0
for o in meshes:
    bpy.ops.object.select_all(action="DESELECT")
    bpy.context.view_layer.objects.active = o; o.select_set(True)
    bpy.ops.object.mode_set(mode="EDIT")
    bm = bmesh.from_edit_mesh(o.data)
    n = 0
    for v in bm.verts:
        p = o.matrix_world @ v.co
        inside_leg = any(seg_dist(p, s0, s1) < a.leg_radius * H for ch in leg_chains for s0, s1 in ch)
        sel = (ankle_z < p.z < hip_z) and not inside_leg
        v.select = sel; n += sel
    bmesh.update_edit_mesh(o.data)
    if n:
        bpy.ops.object.vertex_group_smooth(group_select_mode="ALL", factor=0.5, repeat=a.repeat, expand=0.0)
        bpy.ops.object.vertex_group_normalize_all(lock_active=False)
    bpy.ops.object.mode_set(mode="OBJECT")
    total += n
print("BITDA {\"stage\": \"skirt_smoothed\", \"vertices\": %d, \"repeat\": %d}" % (total, a.repeat), flush=True)
dst = os.path.join(a.out, f"{a.name}.glb")
bpy.ops.export_scene.gltf(filepath=dst, export_format="GLB", export_skins=True, export_animations=False)
print("BITDA {\"stage\": \"result\", \"path\": \"%s\"}" % dst, flush=True)
os._exit(0)
