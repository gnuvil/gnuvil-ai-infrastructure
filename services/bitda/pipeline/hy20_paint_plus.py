"""Hunyuan3D-Paint 2.0, tuned for anime illustrations (bitda).
Changes vs upstream __call__:
  1. no delight (flat anime shading has no lighting to remove; delight shifted colors in tests)
  2. each generated 512px view is upscaled with Real-ESRGAN anime (x4) instead of a plain resize
  3. the ORIGINAL illustration is aligned to the mesh's front silhouette (IoU search over scale/shift/flip)
     and composited over the generated front view, then baked with a higher weight -> exact face / line art
Workdir /bitda/repos/Hunyuan3D-2."""
from contextlib import contextmanager
import os, sys
sys.path.insert(0, "."); sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir, mesh_stats
import numpy as np, torch, trimesh
from PIL import Image, ImageFilter

ap = parser("hy20 paint plus")
ap.add_argument("--image", required=True)
ap.add_argument("--mesh", required=True)
ap.add_argument("--subfolder", default="hunyuan3d-paint-v2-0")
ap.add_argument("--front-weight", type=float, default=4.0)
ap.add_argument("--no-front", action="store_true")
ap.add_argument("--no-upscale", action="store_true")
ap.add_argument("--texture-size", type=int, default=2048)
ap.add_argument("--no-palette-guard", action="store_true", help="keep colours the original art does not have")
ap.add_argument("--no-color-match", action="store_true", help="keep the multiview model's colours on unseen sides")
ap.add_argument("--left", help="member's drawing of the left profile (face toward image left)")
ap.add_argument("--back", help="member's drawing of the back")
ap.add_argument("--right", help="member's drawing of the right profile (face toward image right)")
ap.add_argument("--feather-in", type=float, default=3.0, help="px from a silhouette where the art starts (2048 px view)")
ap.add_argument("--feather-ramp", type=float, default=12.0, help="px over which the art fades in")
a = ap.parse_args(); out = outdir(a)

import diffusers
import hy3dgen.texgen.pipelines as _hp
_hp.Light_Shadow_Remover = lambda cfg: None      # never load the delight model (not used for anime art)
from hy3dgen.texgen import Hunyuan3DPaintPipeline
from hy3dgen.texgen.utils.uv_warp_utils import mesh_uv_wrap


@contextmanager
def _trust_local_pipeline_code():
    """Scope diffusers trust_remote_code=True only to loading the local Hunyuan3D-Paint checkpoint."""
    orig = diffusers.DiffusionPipeline.from_pretrained
    orig_func = orig.__func__
    # Keep the raw classmethod descriptor so subclasses still bind to their own cls after restore.
    orig_desc = diffusers.DiffusionPipeline.__dict__.get("from_pretrained")
    diffusers.DiffusionPipeline.from_pretrained = classmethod(
        lambda cls, *x, **k: orig_func(cls, *x, **{**k, "trust_remote_code": True})
    )
    try:
        yield
    finally:
        diffusers.DiffusionPipeline.from_pretrained = orig_desc if orig_desc is not None else classmethod(orig_func)

# ---------------- upscaler (Real-ESRGAN anime 6B via spandrel)
ESR = "/bitda/models/realesrgan/RealESRGAN_x4plus_anime_6B.pth"
def get_upscaler():
    if a.no_upscale:
        return None
    try:
        import spandrel
    except ImportError as error:
        raise RuntimeError(
            "spandrel is not installed in the hy20 environment; runtime installs are disabled "
            "(/bitda is read-only). Re-provision with `bash /bitda/setup/env-hy20.sh`, or pass --no-upscale."
        ) from error
    if not os.path.isfile(ESR):
        raise RuntimeError(
            f"Real-ESRGAN weights not found at {ESR}; runtime downloads are disabled. "
            "Provision them with `python /bitda/setup/download_models.py`, or pass --no-upscale."
        )
    m = spandrel.ModelLoader().load_from_file(ESR)
    return m.cuda().eval().half()

@torch.no_grad()
def upscale(model, img, size):
    if model is None:
        return img.resize((size, size), Image.LANCZOS)
    x = torch.from_numpy(np.array(img.convert("RGB"))).permute(2, 0, 1)[None].float().div(255).cuda().half()
    y = model(x).clamp(0, 1)[0].permute(1, 2, 0).float().cpu().numpy()
    return Image.fromarray((y * 255).round().astype(np.uint8)).resize((size, size), Image.LANCZOS)

# ---------------- front alignment
def mesh_mask(render, res, azim=0, elev=0):
    a0 = np.array(render.render_normal(elev, azim, resolution=res, bg_color=[0, 0, 0], use_abs_coor=True, return_type="np"))
    a1 = np.array(render.render_normal(elev, azim, resolution=res, bg_color=[1, 1, 1], use_abs_coor=True, return_type="np"))
    # the background takes bg_color, the surface does not: pixels that DIFFER are background
    return ~np.any(np.abs(a0 - a1) > 1e-3, axis=-1)

def bbox(m):
    ys, xs = np.nonzero(m)
    return xs.min(), ys.min(), xs.max() + 1, ys.max() + 1

def warp(img, s, tx, ty, flip, size, aspect=1.0):
    """Map original pixels to render pixels: x' = s*aspect*x + tx, y' = s*y + ty (after optional mirror)."""
    if flip:
        img = img.transpose(Image.FLIP_LEFT_RIGHT)
    sx, sy = s * aspect, s
    inv = (1 / sx, 0, -tx / sx, 0, 1 / sy, -ty / sy)
    return img.transform((size, size), Image.AFFINE, inv, resample=Image.BICUBIC)

def warp_mask(alpha_u8, s, tx, ty, flip, size, aspect=1.0):
    """warp() for a uint8 alpha array with OpenCV: the alignment searches run thousands of these."""
    import cv2
    a8 = alpha_u8[:, ::-1] if flip else alpha_u8
    M = np.float32([[s * aspect, 0, tx], [0, s, ty]])
    return cv2.warpAffine(np.ascontiguousarray(a8), M, (size, size), flags=cv2.INTER_LINEAR, borderValue=0)

def refine(orig, mask, s, tx, ty, flip, res=1024):
    """1 px search at 1024 px over scale, aspect and shift around the coarse 512 px fit."""
    al = ((np.array(orig.split()[-1]) > 127) * 255).astype(np.uint8)
    k = res / 512; s, tx, ty = s * k, tx * k, ty * k
    best = (-1, None)
    region = upper_region(mask)
    for ds in np.linspace(0.985, 1.015, 7):
        for asp in np.linspace(0.97, 1.03, 7):
            for dx in range(-4, 5, 2):
                for dy in range(-4, 5, 2):
                    w = warp_mask(al, s * ds, tx + dx, ty + dy, flip, res, asp) > 127
                    iou = iou_in(w, mask, region)
                    if iou > best[0]:
                        best = (iou, (s * ds / k, (tx + dx) / k, (ty + dy) / k, flip, asp))
    return best

def upper_region(mask, frac=0.6):
    """Head + torso: the top part of the mesh silhouette, where detail matters and shapes are stable
    (tails, sleeves and hems often differ between the art and the mesh)."""
    x0, y0, x1, y1 = bbox(mask)
    r = np.zeros_like(mask, dtype=bool); r[y0:int(y0 + frac * (y1 - y0)), :] = True
    return r

def iou_in(w, mask, region):
    return np.logical_and(w & mask, region).sum() / max(np.logical_and(w | mask, region).sum(), 1)

def align(orig, mask, res=512, flips=(False, True)):
    alpha = np.array(orig.split()[-1]) > 127
    best = (-1, None)
    region = upper_region(mask)
    mx0, my0, mx1, my1 = bbox(mask)
    for flip in flips:
        al = alpha[:, ::-1] if flip else alpha
        ox0, oy0, ox1, oy1 = bbox(al)
        al8 = np.ascontiguousarray((al * 255).astype(np.uint8))
        s0 = ((my1 - my0) / (oy1 - oy0) + (mx1 - mx0) / (ox1 - ox0)) / 2
        for ds in np.linspace(0.94, 1.06, 13):
            s = s0 * ds
            cx = (mx0 + mx1) / 2 - s * (ox0 + ox1) / 2
            cy = (my0 + my1) / 2 - s * (oy0 + oy1) / 2
            for dx in range(-12, 13, 3):
                for dy in range(-12, 13, 3):
                    w = warp_mask(al8, s, cx + dx, cy + dy, False, res) > 127
                    iou = iou_in(w, mask, region)
                    if iou > best[0]:
                        best = (iou, (s, cx + dx, cy + dy, flip))
    return best

# ---------------- run
with stage("load"):
    with _trust_local_pipeline_code():
        paint = Hunyuan3DPaintPipeline.from_pretrained("/bitda/models/hunyuan3d-2", subfolder=a.subfolder)
    paint.models.pop("delight_model", None)
    paint.render.set_default_texture_resolution(a.texture_size)
    up = get_upscaler()
orig = Image.open(a.image).convert("RGBA")
prompt = paint.recenter_image(orig)
prompt = prompt.convert("RGBA").resize((512, 512))
bg = Image.new("RGB", prompt.size, (255, 255, 255)); bg.paste(prompt, mask=prompt.split()[-1]); prompt = bg

mesh = trimesh.load(a.mesh, force="mesh")
emit(stage="mesh_in", **mesh_stats(mesh))
with stage("uv_unwrap_cpu"):
    mesh = mesh_uv_wrap(mesh)
paint.render.load_mesh(mesh)
cfg = paint.config
elevs, azims, weights = list(cfg.candidate_camera_elevs), list(cfg.candidate_camera_azims), list(cfg.candidate_view_weights)
ELEV_CAMERA_MAP = {-20: (1, 0), 0: (1, 12), 20: (1, 24), -90: (3, 36), 90: (3, 40)}

with stage("multiview"):
    normal_maps = paint.render_normal_multiview(elevs, azims, use_abs_coor=True)
    position_maps = paint.render_position_multiview(elevs, azims)
    camera_info = []
    for az, el in zip(azims, elevs):
        if el not in ELEV_CAMERA_MAP:
            raise ValueError(f"unsupported camera elevation {el!r}; supported: {sorted(ELEV_CAMERA_MAP)}")
        div, off = ELEV_CAMERA_MAP[el]
        camera_info.append((((az // 30) + 9) % 12) // div + off)
    views = paint.models["multiview_model"]([prompt], normal_maps + position_maps, camera_info)
w512 = Image.new("RGB", (512 * len(views), 512))
for i, v in enumerate(views):
    w512.paste(v.resize((512, 512)), (512 * i, 0))
w512.save(out / "views.png")
del paint.models["multiview_model"]; torch.cuda.empty_cache()

R = cfg.render_size
with stage("upscale_views", upscaler=up is not None):
    views = [upscale(up, v, R) for v in views]


if not a.no_color_match:
    from colorgrade import grade_unseen_views
    with stage("color_grade"):
        views, report = grade_unseen_views(views, orig)
    emit(stage="color_grade_report", **report)
    strip = Image.new("RGB", (512 * len(views), 512))
    for i, v in enumerate(views):
        strip.paste(v.resize((512, 512)), (512 * i, 0))
    (out / "views.png").replace(out / "views_raw.png")
    strip.save(out / "views.png")

EXTRA = {"left": a.left, "back": a.back, "right": a.right}
EXTRA_AZIM = {"left": 90, "back": 180, "right": 270}   # Hunyuan view order: front, +90 (left), back, +270 (right)


def project_art(tag, art, idx, azim, allow_flip):
    """Paste the member's own drawing of this side into multiview image idx, aligned to the mesh silhouette
    seen from the same camera, with feathered edges; return True when it was used."""
    import cv2
    with stage(f"align_{tag}_cpu"):
        mask512 = mesh_mask(paint.render, 512, azim)
        iou, (s, tx, ty, flip) = align(art, mask512, flips=(False, True) if allow_flip else (False,))
        iou1, (s, tx, ty, flip, asp) = refine(art, mesh_mask(paint.render, 1024, azim), s, tx, ty, flip)
    emit(stage=f"align_{tag}", iou_coarse=round(float(iou), 4), iou=round(float(iou1), 4), scale=round(float(s), 4),
         aspect=round(float(asp), 4), flip=flip)
    dbg = np.zeros((512, 512, 3), np.uint8); dbg[..., 0] = mask512 * 255
    wa = np.array(warp(art, s, tx, ty, flip, 512, asp).split()[-1]) > 127; dbg[..., 1] = wa * 255
    Image.fromarray(dbg).save(out / f"align_{tag}_overlay.png")      # red = mesh, green = art, yellow = both
    # a side drawing that does not line up with the mesh smears hair and hems across the body: then the
    # multiview model's own view is the better texture (the drawing still shaped the mesh)
    if iou1 < (0.85 if tag == "front" else 0.82):
        emit(stage=f"{tag}_skipped", reason="upper-body silhouette IoU too low", iou=round(float(iou1), 4))
        return False
    k = R / 512
    src, sk = art, 1.0
    if s * k > 1.05 and up is not None:
        # the art is smaller than the texture it lands on: upscale it first so lines are not pixelated
        x = torch.from_numpy(np.array(art.convert("RGB"))).permute(2, 0, 1)[None].float().div(255).cuda().half()
        with torch.no_grad():
            y = up(x).clamp(0, 1)[0].permute(1, 2, 0).float().cpu().numpy()
        big = Image.fromarray((y * 255).round().astype(np.uint8)).convert("RGBA")
        big.putalpha(art.split()[-1].resize(big.size, Image.BICUBIC))
        src, sk = big, art.size[0] / big.size[0]
        emit(stage=f"art_upscaled_{tag}", from_size=list(art.size), to_size=list(big.size))
    warped = warp(src, s * k * sk, tx * k, ty * k, flip, R, asp)
    maskR = mesh_mask(paint.render, R, azim)
    valid = ((np.array(warped.split()[-1]) > 200) & maskR).astype(np.uint8)
    # trust the art fully only away from silhouettes: thin parts (dolls, fingers) are where the fit is off
    dist = cv2.distanceTransform(valid, cv2.DIST_L2, 5)
    soft = np.clip((dist - a.feather_in) / a.feather_ramp, 0, 1)   # 0 near silhouettes, 1 inside (2048 px view)
    composite = views[idx].copy()
    composite.paste(warped.convert("RGB"), mask=Image.fromarray((soft * 255).astype(np.uint8)))
    views[idx] = composite
    weights[idx] *= a.front_weight
    composite.resize((768, 768)).save(out / f"{tag}_composite.png")
    return True


def view_index(azim):
    target = azim % 360
    idx = next((i for i, (el, az) in enumerate(zip(elevs, azims)) if el == 0 and az % 360 == target), None)
    if idx is None:
        raise ValueError(f"no camera view found at elev=0, azim={target} (available: {list(zip(elevs, azims))})")
    return idx


extra = {tag: Image.open(path).convert("RGBA") for tag, path in EXTRA.items() if path}
if not a.no_front:
    # with member-drawn sides the views must agree, so the front art is never mirrored then
    project_art("front", orig, view_index(0), 0, allow_flip=not extra)
for tag, art in extra.items():
    project_art(tag, art, view_index(EXTRA_AZIM[tag]), EXTRA_AZIM[tag], allow_flip=False)

import time as _t
import cv2 as _cv2
import hy3dgen.texgen.differentiable_renderer.mesh_render as _MR
@torch.no_grad()
def vertex_inpaint_gpu(tex, mask, vtx_pos, vtx_uv, pos_idx, uv_idx, iters=400):
    """Vectorized replacement for Hunyuan's pure-Python meshVerticeInpaint_smooth (8 min on 100k faces):
    colour vertices from seen texels, propagate to unseen vertices over the mesh graph, write back to UV."""
    dev = "cuda"
    H, W, C = tex.shape
    T = torch.as_tensor(tex, dtype=torch.float32, device=dev)
    M = torch.as_tensor(mask, device=dev)
    pi = torch.as_tensor(np.asarray(pos_idx), dtype=torch.long, device=dev)
    ui = torch.as_tensor(np.asarray(uv_idx), dtype=torch.long, device=dev)
    uv = torch.as_tensor(np.asarray(vtx_uv), dtype=torch.float32, device=dev)[ui.reshape(-1)]
    px = (uv[:, 0] * (W - 1)).round().long().clamp(0, W - 1)
    py = ((1 - uv[:, 1]) * (H - 1)).round().long().clamp(0, H - 1)
    corner_v = pi.reshape(-1)
    seen = M[py, px] > 0
    nv = int(np.asarray(vtx_pos).shape[0])
    col = torch.zeros(nv, C, device=dev); known = torch.zeros(nv, dtype=torch.bool, device=dev)
    col[corner_v[seen]] = T[py[seen], px[seen]]; known[corner_v[seen]] = True
    e = torch.cat([pi[:, [0, 1]], pi[:, [1, 2]], pi[:, [2, 0]]]); e = torch.cat([e, e.flip(1)])
    src, dst = e[:, 0], e[:, 1]
    for _ in range(iters):
        w = known[src].float()
        acc = torch.zeros(nv, C, device=dev).index_add_(0, dst, col[src] * w[:, None])
        cnt = torch.zeros(nv, device=dev).index_add_(0, dst, w)
        newly = (~known) & (cnt > 0)
        if not bool(newly.any()):
            break
        col[newly] = acc[newly] / cnt[newly, None]; known |= newly
    out = T.clone(); om = M.clone()
    wr = ~seen
    out[py[wr], px[wr]] = col[corner_v[wr]]; om[py[wr], px[wr]] = 255
    return out.cpu().numpy(), om.cpu().numpy()

def fast_inpaint(texture, mask_np, band=16):
    t0 = _t.time()
    tex = texture.cpu().numpy()
    vtx_pos, pos_idx, vtx_uv, uv_idx = paint.render.get_mesh()
    tex, m2 = vertex_inpaint_gpu(tex, mask_np, vtx_pos, vtx_uv, pos_idx, uv_idx)
    t1 = _t.time()
    t8 = (np.clip(tex, 0, 1) * 255).astype(np.uint8)
    ring = _cv2.dilate((m2 > 0).astype(np.uint8), np.ones((3, 3), np.uint8), iterations=band)
    hole = ((ring > 0) & (m2 == 0)).astype(np.uint8) * 255
    t8 = _cv2.inpaint(t8, hole, 3, _cv2.INPAINT_TELEA)
    emit(stage="inpaint_detail", vertex_sec=round(t1 - t0, 1), band_sec=round(_t.time() - t1, 1))
    return torch.tensor(t8 / 255.0).float().to(texture.device)

@torch.no_grad()
def palette_guard(texture, mask_np, art, bin_size=8.0, min_count=12, min_chroma=16.0, max_fraction=0.08):
    """The multiview model sometimes invents colours the character does not have (orange hair tips on a
    dark-haired girl). Mark seen texels whose colour is far from every colour of the original art as unseen,
    so the mesh-graph inpaint refills them from their neighbours. Low-chroma texels (shading, greys) are kept."""
    def lab(rgb01):                      # (N,3) float in [0,1] -> CIELAB via OpenCV (L 0..100, a/b ~ -128..127)
        return _cv2.cvtColor(rgb01.reshape(-1, 1, 3).astype(np.float32), _cv2.COLOR_RGB2Lab).reshape(-1, 3)
    arts = art if isinstance(art, (list, tuple)) else [art]
    src = np.concatenate([np.asarray(x.convert("RGBA"))[np.asarray(x.convert("RGBA"))[..., 3] > 200][:, :3]
                          for x in arts]).astype(np.float32) / 255.0
    if len(src) < 1000:
        return mask_np, 0.0
    shape = (13, 33, 33)                 # L 0..104, a/b -132..132 in 8-unit bins
    def bins(lab_arr):
        return np.stack([np.clip(lab_arr[:, 0] // bin_size, 0, shape[0] - 1),
                         np.clip((lab_arr[:, 1] + 132) // bin_size, 0, shape[1] - 1),
                         np.clip((lab_arr[:, 2] + 132) // bin_size, 0, shape[2] - 1)], 1).astype(np.int64)
    hist = np.zeros(shape, np.int32)
    np.add.at(hist, tuple(bins(lab(src)).T), 1)
    occupied = (hist >= min_count).astype(np.uint8)
    # tolerance: +-2 bins in lightness (shading), +-1 bin in hue/chroma
    occ = torch.from_numpy(occupied).float()[None, None]
    occ = torch.nn.functional.max_pool3d(occ, kernel_size=(5, 3, 3), stride=1, padding=(2, 1, 1))[0, 0].numpy() > 0
    tex = texture.detach().float().cpu().numpy()
    seen = mask_np > 0
    texels = lab(np.clip(tex[seen], 0, 1))
    chroma = np.hypot(texels[:, 1], texels[:, 2])
    b = bins(texels)
    outlier = (~occ[b[:, 0], b[:, 1], b[:, 2]]) & (chroma > min_chroma)
    frac = float(outlier.mean()) if len(outlier) else 0.0
    if frac == 0.0 or frac > max_fraction:   # nothing to do, or the art is not a fair palette (skip, keep colours)
        return mask_np, frac
    out_mask = np.zeros_like(seen)
    out_mask[seen] = outlier
    # grow a little so antialiased fringes of an invented patch go too
    out_mask = _cv2.dilate(out_mask.astype(np.uint8), np.ones((3, 3), np.uint8), iterations=2) > 0
    guarded = mask_np.copy()
    guarded[out_mask] = 0
    return guarded, frac

with stage("bake"):
    texture, mask = paint.bake_from_multiview(views, elevs, azims, weights, method=cfg.merge_method)
    mask_np = (mask.squeeze(-1).cpu().numpy() * 255).astype(np.uint8)
    if not a.no_palette_guard:
        mask_np, frac = palette_guard(texture, mask_np, [orig, *extra.values()])
        emit(stage="palette_guard", outlier_fraction=round(frac, 4), applied=0 < frac <= 0.08)
    texture = fast_inpaint(texture, mask_np)
    paint.render.set_texture(texture)
    textured = paint.render.save_mesh()
def smooth_normals(m):
    key = np.round(m.vertices, 5)
    _, inv = np.unique(key, axis=0, return_inverse=True)
    inv = inv.reshape(-1)
    fn = np.cross(m.vertices[m.faces[:, 1]] - m.vertices[m.faces[:, 0]], m.vertices[m.faces[:, 2]] - m.vertices[m.faces[:, 0]])
    acc = np.zeros((inv.max() + 1, 3))
    for c in range(3):
        np.add.at(acc, inv[m.faces[:, c]], fn)
    n = acc[inv]; n /= np.linalg.norm(n, axis=1, keepdims=True) + 1e-12
    return n
geo = textured.dump(concatenate=True) if isinstance(textured, trimesh.Scene) else textured
geo.vertex_normals = smooth_normals(geo)
# matte material: the default glossy PBR gave hard specular patches on the pale anime skin
mat = getattr(geo.visual, "material", None)
if mat is not None:
    if hasattr(mat, "roughnessFactor"):
        mat.roughnessFactor = 1.0; mat.metallicFactor = 0.0
    elif hasattr(mat, "to_pbr"):
        pbr = mat.to_pbr(); pbr.roughnessFactor = 1.0; pbr.metallicFactor = 0.0; geo.visual.material = pbr
geo.export(out / "textured.glb", include_normals=True)
emit(stage="result", path=str(out / "textured.glb"))
