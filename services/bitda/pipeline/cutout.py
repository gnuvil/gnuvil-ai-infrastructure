"""Prepare uploaded illustrations for 3D: keep a real alpha cutout or cut the character out with BiRefNet,
then crop to the character with a small margin. The front is required; left/back/right drawings of the same
character are optional. Env mva (torch + transformers); runs on the GPU in a few seconds per image."""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir
import numpy as np, torch
from PIL import Image, ImageOps

ap = parser("cutout")
ap.add_argument("--image", required=True, help="front")
ap.add_argument("--left")
ap.add_argument("--back")
ap.add_argument("--right")
ap.add_argument("--max-side", type=int, default=2048)
ap.add_argument("--birefnet", default="/bitda/models/birefnet")
a = ap.parse_args(); out = outdir(a)

_net = None


def segment(img):
    global _net
    from torchvision import transforms
    if _net is None:
        from transformers import AutoModelForImageSegmentation
        _net = AutoModelForImageSegmentation.from_pretrained(a.birefnet, trust_remote_code=True).cuda().eval().half()
    tf = transforms.Compose([transforms.Resize((1024, 1024)), transforms.ToTensor(),
                             transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225])])
    rgb = img.convert("RGB")
    with torch.no_grad():
        pred = _net(tf(rgb)[None].cuda().half())[-1].sigmoid()[0, 0].float().cpu()
    mask = transforms.ToPILImage()(pred).resize(img.size, Image.BILINEAR)
    img = rgb.convert("RGBA"); img.putalpha(mask)
    return img


def main_figure(img):
    """Keep the largest blob plus pieces inside its slightly widened box. Character sheets often have stray
    parts beside a figure (a detached sleeve, a colour swatch) that would spoil the silhouette fit."""
    try:
        import cv2
    except ImportError:          # the cutout env without OpenCV: keep the cutout as it is
        return img
    a = np.asarray(img).copy()
    n, lab, st, _ = cv2.connectedComponentsWithStats((a[..., 3] > 127).astype(np.uint8), 8)
    if n <= 2:
        return img
    big = 1 + int(np.argmax(st[1:, cv2.CC_STAT_AREA]))
    x, y, w, h = st[big, :4]
    px, py = int(0.05 * w), int(0.05 * h)
    keep = [big] + [i for i in range(1, n) if i != big and st[i, 0] >= x - px and st[i, 0] + st[i, 2] <= x + w + px
                    and st[i, 1] >= y - py and st[i, 1] + st[i, 3] <= y + h + py]
    a[~np.isin(lab, keep), 3] = 0
    return Image.fromarray(a)


def prepare(tag, path, name):
    img = ImageOps.exif_transpose(Image.open(path)).convert("RGBA")
    if max(img.size) > a.max_side:
        img.thumbnail((a.max_side, a.max_side), Image.LANCZOS)
    transparent = float((np.asarray(img.split()[-1]) < 128).mean())
    # An upload that is already a cutout keeps its own alpha; anything opaque (or nearly) gets segmented.
    if 0.05 <= transparent <= 0.97:
        method = "alpha"
    else:
        method = "birefnet"
        with stage(f"segment_{tag}"):
            img = segment(img)
    img = main_figure(img)
    alpha = np.asarray(img.split()[-1])
    ys, xs = np.nonzero(alpha > 127)
    if len(ys) < 0.01 * alpha.size:
        emit(stage="error", message=f"no character found in the {tag} image")
        sys.exit(2)
    pad = int(0.04 * max(ys.max() - ys.min(), xs.max() - xs.min()))
    box = (max(0, xs.min() - pad), max(0, ys.min() - pad), min(img.width, xs.max() + pad + 1), min(img.height, ys.max() + pad + 1))
    img = img.crop(box)
    # premultiply-free clean edge: fully transparent pixels carry white, like the Phase 0 inputs
    arr = np.asarray(img).copy()
    arr[arr[..., 3] == 0, :3] = 255
    Image.fromarray(arr).save(out / name)
    emit(stage="prepared", view=tag, method=method, size=list(img.size), transparent=round(transparent, 3), path=str(out / name))


prepare("front", a.image, "input.png")
for tag in ("left", "back", "right"):
    if getattr(a, tag):
        prepare(tag, getattr(a, tag), f"{tag}.png")
emit(stage="result", path=str(out / "input.png"))
