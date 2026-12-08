"""Colour grade for the views the original art does not show (bitda texture stage).

The multiview model drifts the unseen sides away from the art: a cool grey cat comes back warm brownish grey
and more saturated on its back and sides. One grade is measured from the side and back views (each pixel is
matched to the art's main colours, k-means) and applied to every non-front view, so all sides stay consistent:
  1. cast: per lightness band, the median a/b offset between matched pixels and their art colour;
  2. saturation: per band, near-grey pixels (matched to a low-chroma art colour) are pulled back to the
     art colour's chroma. Colourful materials (hair, clothes) keep their saturation.
Lightness is never changed, so shading and painted detail survive. Only numpy + OpenCV."""
import cv2
import numpy as np

BANDS = ((0, 30), (30, 55), (55, 80), (80, 101))
MIDS = np.array([(lo + hi) / 2 for lo, hi in BANDS])


def lab(rgb_u8):
    return cv2.cvtColor(rgb_u8.reshape(-1, 1, 3).astype(np.float32) / 255.0, cv2.COLOR_RGB2Lab).reshape(-1, 3)


def art_clusters(art_rgba, k=10, seed=0):
    a = np.asarray(art_rgba.convert("RGBA"))
    A = lab(a[a[..., 3] > 200][:, :3])
    if len(A) < 2000:
        return None
    A = A[np.random.default_rng(seed).choice(len(A), min(len(A), 60000), replace=False)].astype(np.float32)
    cv2.setRNGSeed(seed)
    _, _, centers = cv2.kmeans(A, k, None, (cv2.TERM_CRITERIA_EPS + cv2.TERM_CRITERIA_MAX_ITER, 30, 0.5), 3,
                               cv2.KMEANS_PP_CENTERS)
    return centers


def _match(rgb_small, centers, near, wl):
    corner = rgb_small[:8, :8].reshape(-1, 3).astype(np.float32).mean(0)
    body = np.abs(rgb_small.reshape(-1, 3).astype(np.float32) - corner).max(1) > 6
    S = lab(rgb_small)
    w = np.array([wl ** 0.5, 1, 1], np.float32)
    d = np.sqrt((((S * w)[:, None] - (centers * w)[None]) ** 2).sum(-1))
    idx = d.argmin(1)
    ok = body & (d[np.arange(len(S)), idx] < near)
    return S, idx, ok


def measure(views, centers, sample=(1, 2, 3), near=20.0, wl=0.5, work=384, min_px=300, neutral=15.0):
    """Per-band cast (a, b) and saturation ratio, as medians over the sampled views."""
    cc = np.hypot(centers[:, 1], centers[:, 2])
    casts = [[] for _ in BANDS]
    ratios = [[] for _ in BANDS]
    for i in sample:
        if i >= len(views):
            continue
        small = cv2.resize(np.asarray(views[i].convert("RGB")), (work, work), interpolation=cv2.INTER_AREA)
        S, idx, ok = _match(small, centers, near, wl)
        for b, (lo, hi) in enumerate(BANDS):
            m = ok & (S[:, 0] >= lo) & (S[:, 0] < hi)
            if m.sum() < min_px:
                continue
            cast = np.median(centers[idx[m], 1:] - S[m, 1:], axis=0)
            casts[b].append(cast)
            nm = m & (cc[idx] < neutral)
            if nm.sum() >= min_px:
                after = np.hypot(S[nm, 1] + cast[0], S[nm, 2] + cast[1])
                ratios[b].append(float(np.median(cc[idx[nm]] / np.maximum(after, 1.0))))
    return casts, ratios


def grade_params(casts, ratios, limit=8.0, dead=1.5, floor=0.65):
    g_cast = np.zeros((len(BANDS), 2), np.float32)
    g_ratio = np.ones(len(BANDS), np.float32)
    for b in range(len(BANDS)):
        if len(casts[b]) >= 2:                       # a real cast shows in at least two views
            c = np.clip(np.median(np.array(casts[b]), axis=0), -limit, limit)
            g_cast[b] = c if np.hypot(*c) >= dead else 0
        if len(ratios[b]) >= 2:
            r = float(np.clip(np.median(ratios[b]), floor, 1.0))
            g_ratio[b] = r if r < 0.92 else 1.0
    return g_cast, g_ratio


def apply(view, centers, g_cast, g_ratio, strength=0.9, near=20.0, wl=0.5, work=384, neutral=15.0):
    full = np.asarray(view.convert("RGB"))
    H, W = full.shape[:2]
    F = lab(full)
    for c in (1, 2):
        F[:, c] += strength * np.interp(F[:, 0], MIDS, g_cast[:, c - 1])
    if (g_ratio < 1).any():
        small = cv2.resize(full, (work, work), interpolation=cv2.INTER_AREA)
        S, idx, ok = _match(small, centers, near, wl)
        neutral_px = ok & (np.hypot(centers[idx, 1], centers[idx, 2]) < neutral)
        scale = np.where(neutral_px, np.interp(S[:, 0], MIDS, g_ratio), 1.0).astype(np.float32)
        scale = cv2.GaussianBlur(scale.reshape(work, work), (0, 0), 1.5)
        scale = cv2.resize(scale, (W, H), interpolation=cv2.INTER_LINEAR).reshape(-1)
        F[:, 1] *= scale
        F[:, 2] *= scale
    rgb = cv2.cvtColor(F.reshape(H, W, 3), cv2.COLOR_Lab2RGB)
    from PIL import Image
    return Image.fromarray((np.clip(rgb, 0, 1) * 255).round().astype(np.uint8))


def grade_unseen_views(views, art):
    """Return (views with every non-front view graded, report dict)."""
    centers = art_clusters(art)
    if centers is None:
        return views, {"applied": False, "reason": "art too small"}
    casts, ratios = measure(views, centers)
    g_cast, g_ratio = grade_params(casts, ratios)
    if not g_cast.any() and (g_ratio == 1).all():
        return views, {"applied": False, "reason": "no consistent drift"}
    graded = [views[0]] + [apply(v, centers, g_cast, g_ratio) for v in views[1:]]
    return graded, {"applied": True, "cast_ab": np.round(g_cast, 1).tolist(), "saturation": np.round(g_ratio, 2).tolist()}
