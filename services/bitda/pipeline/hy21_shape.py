"""Hunyuan3D 2.1 shape: image -> dense mesh. Run with workdir /bitda/repos/Hunyuan3D-2.1."""
import os, sys
sys.path.insert(0, "./hy3dshape"); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir, mesh_stats
import torch
from PIL import Image
ap = parser("hy21 shape")
ap.add_argument("--image", required=True)
ap.add_argument("--steps", type=int, default=30)
ap.add_argument("--octree", type=int, default=384)
ap.add_argument("--offload", action="store_true", help="module-level CPU offload")
ap.add_argument("--flashvdm", action="store_true")
ap.add_argument("--max-faces", type=int, default=40000)
ap.add_argument("--num-chunks", type=int, default=8000)
a = ap.parse_args(); out = outdir(a)
from hy3dshape.pipelines import Hunyuan3DDiTFlowMatchingPipeline
from lowmem import patch_hunyuan21_shape
patch_hunyuan21_shape()      # upstream builds the 3.3B DiT in fp32 on CPU (~14 GB RAM): OOM on this VM
from hy3dshape.postprocessors import FloaterRemover, DegenerateFaceRemover, FaceReducer
with stage("load"):
    pipe = Hunyuan3DDiTFlowMatchingPipeline.from_pretrained("tencent/Hunyuan3D-2.1")
    if a.offload:
        pipe.enable_model_cpu_offload()
    if a.flashvdm:
        pipe.enable_flashvdm()
img = Image.open(a.image).convert("RGBA")
with stage("generate", steps=a.steps, octree=a.octree, offload=a.offload, flashvdm=a.flashvdm):
    mesh = pipe(image=img, num_inference_steps=a.steps, octree_resolution=a.octree,
                generator=torch.manual_seed(a.seed), num_chunks=a.num_chunks)[0]
emit(stage="mesh_raw", **mesh_stats(mesh))
mesh.export(out / "shape_raw.glb")
with stage("postprocess_cpu"):
    mesh = FloaterRemover()(mesh); mesh = DegenerateFaceRemover()(mesh); mesh = FaceReducer()(mesh, max_facenum=a.max_faces)
emit(stage="mesh_post", **mesh_stats(mesh))
mesh.export(out / "shape.glb")
