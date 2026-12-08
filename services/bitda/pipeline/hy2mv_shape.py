"""Hunyuan3D-2mv: the member's front + left/back/right drawings -> dense mesh.
Workdir /bitda/repos/Hunyuan3D-2 (env hy20). View tags follow Hunyuan: left = 90 deg clockwise from the front
(profile with the face toward image left), right = 270 deg (face toward image right)."""
import os, sys
sys.path.insert(0, "."); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir, mesh_stats
import torch
from PIL import Image
ap = parser("hy2mv shape")
ap.add_argument("--image", required=True, help="front")
ap.add_argument("--left")
ap.add_argument("--back")
ap.add_argument("--right")
ap.add_argument("--steps", type=int, default=50)
ap.add_argument("--octree", type=int, default=384)
ap.add_argument("--max-faces", type=int, default=40000)
ap.add_argument("--num-chunks", type=int, default=20000)
a = ap.parse_args(); out = outdir(a)
from hy3dgen.shapegen import Hunyuan3DDiTFlowMatchingPipeline, FloaterRemover, DegenerateFaceRemover, FaceReducer
from lowmem import patch_hunyuan20_shape
patch_hunyuan20_shape()   # upstream builds the model in fp32 on the CPU: OOM in an 11 GB container
views = {tag: Image.open(path).convert("RGBA")
         for tag, path in (("front", a.image), ("left", a.left), ("back", a.back), ("right", a.right)) if path}
emit(stage="views", views=sorted(views))
with stage("load"):
    pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained("tencent/Hunyuan3D-2mv", subfolder="hunyuan3d-dit-v2-mv",
                                                            use_safetensors=True, variant="fp16")
with stage("generate", steps=a.steps, octree=a.octree, views=len(views)):
    mesh = pipe(image=views, num_inference_steps=a.steps, octree_resolution=a.octree, num_chunks=a.num_chunks,
                generator=torch.manual_seed(a.seed), output_type="trimesh")[0]
emit(stage="mesh_raw", **mesh_stats(mesh))
mesh.export(out / "shape_raw.glb")
with stage("postprocess_cpu"):
    mesh = FloaterRemover()(mesh); mesh = DegenerateFaceRemover()(mesh); mesh = FaceReducer()(mesh, max_facenum=a.max_faces)
emit(stage="mesh_post", **mesh_stats(mesh))
mesh.export(out / "shape.glb")
emit(stage="result", path=str(out / "shape.glb"))
