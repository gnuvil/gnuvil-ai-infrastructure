"""Shared timing/memory helpers for bitda Phase 0 jobs. Each job prints `BITDA {json}` lines the runner collects."""
import argparse, contextlib, json, os, pathlib, resource, sys, time
import torch

def emit(**d):
    print("BITDA " + json.dumps(d, ensure_ascii=False), flush=True)

@contextlib.contextmanager
def stage(name, **extra):
    cuda = torch.cuda.is_available()
    if cuda:
        torch.cuda.synchronize(); torch.cuda.reset_peak_memory_stats()
    t0 = time.time()
    yield
    if cuda:
        torch.cuda.synchronize()
    d = {"stage": name, "sec": round(time.time() - t0, 2),
         "rss_peak_gb": round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 2**20, 2)}
    if cuda:
        d["vram_alloc_peak_gb"] = round(torch.cuda.max_memory_allocated() / 2**30, 2)
        d["vram_reserved_peak_gb"] = round(torch.cuda.max_memory_reserved() / 2**30, 2)
    d.update(extra)
    emit(**d)

def parser(desc):
    ap = argparse.ArgumentParser(desc)
    ap.add_argument("--out", required=True)
    ap.add_argument("--seed", type=int, default=1234)
    return ap

def outdir(a):
    p = pathlib.Path(a.out); p.mkdir(parents=True, exist_ok=True); return p

def mesh_stats(mesh):
    import trimesh
    m = mesh.dump(concatenate=True) if isinstance(mesh, trimesh.Scene) else mesh
    return {"verts": int(len(m.vertices)), "faces": int(len(m.faces)), "watertight": bool(m.is_watertight)}

emit(stage="env", torch=torch.__version__, cuda=torch.version.cuda,
     gpu=torch.cuda.get_device_name(0) if torch.cuda.is_available() else None, argv=sys.argv[1:])
