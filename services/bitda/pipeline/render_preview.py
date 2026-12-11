"""Render a mesh (glb/gltf/obj/fbx) to a 4-view contact sheet with Blender Cycles on the CPU.
Run in any env that has bpy (skt / mia / hy21):  python render_preview.py --mesh x.glb --out dir [--frame N]"""
import argparse, math, os, sys, tempfile
import bpy, mathutils

ap = argparse.ArgumentParser()
ap.add_argument("--mesh", required=True)
ap.add_argument("--out", required=True)
ap.add_argument("--name", default="preview")
ap.add_argument("--size", type=int, default=384)
ap.add_argument("--samples", type=int, default=24)
ap.add_argument("--frame", type=int, default=None, help="animation frame to pose (rigged files)")
ap.add_argument("--seed", type=int, default=0)
ap.add_argument("--unlit", action="store_true", help="show texture colors only (emission), to separate texture defects from shading")
ap.add_argument("--detail", action="store_true", help="also render 768px close-ups: face front/back, upper body, lower body")
a = ap.parse_args()
os.makedirs(a.out, exist_ok=True)

bpy.ops.wm.read_factory_settings(use_empty=True)
ext = a.mesh.lower().rsplit(".", 1)[-1]
if ext in ("glb", "gltf"):
    bpy.ops.import_scene.gltf(filepath=a.mesh)
elif ext == "obj":
    bpy.ops.wm.obj_import(filepath=a.mesh)
elif ext == "fbx":
    bpy.ops.import_scene.fbx(filepath=a.mesh)
else:
    sys.exit(f"unsupported: {ext}")
scene = bpy.context.scene
if a.frame is not None:
    scene.frame_set(a.frame)
dg = bpy.context.evaluated_depsgraph_get()
meshes = [o for o in scene.objects if o.type == "MESH"]
if not meshes:
    sys.exit("no mesh objects")
pts = []
for o in meshes:
    ev = o.evaluated_get(dg)
    pts += [ev.matrix_world @ mathutils.Vector(c) for c in ev.bound_box]
mn = mathutils.Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
mx = mathutils.Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
ctr, ext3 = (mn + mx) / 2, mx - mn
span = max(ext3.x, ext3.y, ext3.z)

for o in meshes:                                 # smooth shading (keeps imported custom normals)
    for poly in o.data.polygons:
        poly.use_smooth = True
if a.unlit:
    for mat in bpy.data.materials:
        if not mat.use_nodes:
            continue
        nt = mat.node_tree
        bsdf = next((n for n in nt.nodes if n.type == "BSDF_PRINCIPLED"), None)
        outn = next((n for n in nt.nodes if n.type == "OUTPUT_MATERIAL"), None)
        if bsdf is None or outn is None:
            continue
        em = nt.nodes.new("ShaderNodeEmission")
        src = bsdf.inputs["Base Color"]
        if src.is_linked:
            nt.links.new(src.links[0].from_socket, em.inputs["Color"])
        else:
            em.inputs["Color"].default_value = src.default_value
        nt.links.new(em.outputs["Emission"], outn.inputs["Surface"])
grey = bpy.data.materials.new("bitda_grey"); grey.use_nodes = True
grey.node_tree.nodes["Principled BSDF"].inputs["Base Color"].default_value = (0.72, 0.72, 0.74, 1)
for o in meshes:
    if not o.data.materials:
        o.data.materials.append(grey)

world = bpy.data.worlds.new("w"); scene.world = world; world.use_nodes = True
world.node_tree.nodes["Background"].inputs[0].default_value = (0.82, 0.83, 0.86, 1)
world.node_tree.nodes["Background"].inputs[1].default_value = 0.7
sun = bpy.data.objects.new("sun", bpy.data.lights.new("sun", "SUN")); scene.collection.objects.link(sun)
sun.data.energy = 1.3; sun.rotation_euler = (math.radians(50), 0, math.radians(30))
cam = bpy.data.objects.new("cam", bpy.data.cameras.new("cam")); scene.collection.objects.link(cam)
cam.data.type = "ORTHO"; cam.data.ortho_scale = span * 1.12; scene.camera = cam

scene.render.engine = "CYCLES"
scene.cycles.device = "CPU"; scene.cycles.samples = a.samples; scene.cycles.use_denoising = True
scene.render.resolution_x = scene.render.resolution_y = a.size
scene.render.image_settings.file_format = "PNG"
scene.render.threads_mode = "FIXED"; scene.render.threads = 16
scene.view_settings.view_transform = "Standard"   # AgX/Filmic shift saturated reds toward orange
scene.view_settings.look = "None"

tiles = []
for k, az in enumerate([0, 90, 180, 270]):      # front (-Y), right, back, left
    r = math.radians(az); d = span * 3
    cam.location = ctr + mathutils.Vector((math.sin(r) * d, -math.cos(r) * d, ext3.z * 0.05))
    cam.rotation_euler = (ctr - cam.location).to_track_quat("-Z", "Y").to_euler()
    path = os.path.join(tempfile.gettempdir(), f"bitda_view{k}.png")
    scene.render.filepath = path
    bpy.ops.render.render(write_still=True)
    tiles.append(path)

from PIL import Image
ims = [Image.open(p).convert("RGB") for p in tiles]
sheet = Image.new("RGB", (a.size * 4, a.size), (200, 200, 200))
for i, im in enumerate(ims):
    sheet.paste(im, (i * a.size, 0))
dst = os.path.join(a.out, f"{a.name}.jpg"); sheet.save(dst, quality=88)
print("BITDA {\"stage\": \"preview\", \"path\": \"%s\"}" % dst, flush=True)

if a.detail:
    D = 768
    scene.render.resolution_x = scene.render.resolution_y = D
    scene.cycles.samples = max(a.samples, 48)
    H = ext3.z
    shots = [("face_front", 0, 0.90, 0.26), ("face_back", 180, 0.90, 0.26),
             ("upper_front", 0, 0.66, 0.46), ("lower_front", 0, 0.25, 0.55)]
    crops = []
    for name, az, zf, sc in shots:
        r = math.radians(az); d = span * 3
        tgt = mathutils.Vector((ctr.x, ctr.y, mn.z + H * zf))
        cam.data.ortho_scale = H * sc
        cam.location = tgt + mathutils.Vector((math.sin(r) * d, -math.cos(r) * d, 0))
        cam.rotation_euler = (tgt - cam.location).to_track_quat("-Z", "Y").to_euler()
        path = os.path.join(tempfile.gettempdir(), f"bitda_{name}.png")
        scene.render.filepath = path
        bpy.ops.render.render(write_still=True)
        crops.append(path)
    grid = Image.new("RGB", (D * 2, D * 2), (200, 200, 200))
    for i, pth in enumerate(crops):
        grid.paste(Image.open(pth).convert("RGB"), ((i % 2) * D, (i // 2) * D))
    dst2 = os.path.join(a.out, f"{a.name}_detail.jpg"); grid.save(dst2, quality=92)
    print("BITDA {\"stage\": \"detail\", \"path\": \"%s\"}" % dst2, flush=True)
os._exit(0)   # bpy segfaults during interpreter teardown (exit 139) after the work is done
