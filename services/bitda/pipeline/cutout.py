"""Prepare an uploaded illustration for 3D: keep a real alpha cutout or cut the character out with BiRefNet,
then crop to the character with a small margin. Env mva (torch + transformers); runs on the GPU in a few seconds."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir
import numpy as np, torch
from PIL import Image, ImageOps

ap = parser("cutout")
ap.add_argument("--image", required=True)
ap.add_argument("--max-side", type=int, default=2048)
ap.add_argument("--birefnet", default="/bitda/models/birefnet")
a = ap.parse_args(); out = outdir(a)

img = ImageOps.exif_transpose(Image.open(a.image))
img = img.convert("RGBA")
if max(img.size) > a.max_side:
    img.thumbnail((a.max_side, a.max_side), Image.LANCZOS)
alpha = np.asarray(img.split()[-1])
transparent = float((alpha < 128).mean())
# An upload that is already a cutout keeps its own alpha; anything opaque (or nearly) gets segmented.
if 0.05 <= transparent <= 0.97:
    method = "alpha"
else:
    from transformers import AutoModelForImageSegmentation
    from torchvision import transforms
    method = "birefnet"
    with stage("segment"):
        net = AutoModelForImageSegmentation.from_pretrained(a.birefnet, trust_remote_code=True).cuda().eval().half()
        tf = transforms.Compose([transforms.Resize((1024, 1024)), transforms.ToTensor(),
                                 transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
        rgb = img.convert("RGB")
        with torch.no_grad():
            pred = net(tf(rgb)[None].cuda().half())[-1].sigmoid()[0, 0].float().cpu()
        mask = transforms.ToPILImage()(pred).resize(img.size, Image.BILINEAR)
        img = rgb.convert("RGBA"); img.putalpha(mask)
    alpha = np.asarray(img.split()[-1])
ys, xs = np.nonzero(alpha > 127)
if len(ys) < 0.01 * alpha.size:
    emit(stage="error", message="no character found in the image")
    sys.exit(2)
pad = int(0.04 * max(ys.max() - ys.min(), xs.max() - xs.min()))
box = (max(0, xs.min() - pad), max(0, ys.min() - pad), min(img.width, xs.max() + pad + 1), min(img.height, ys.max() + pad + 1))
img = img.crop(box)
# premultiply-free clean edge: fully transparent pixels carry white, like the Phase 0 inputs
arr = np.asarray(img).copy()
arr[arr[..., 3] == 0, :3] = 255
Image.fromarray(arr).save(out / "input.png")
emit(stage="result", method=method, size=list(img.size), transparent=round(transparent, 3), path=str(out / "input.png"))
