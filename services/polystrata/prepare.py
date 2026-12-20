"""Build a complete PolyStrata registry offline, publishing only after validation."""
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
DATA = Path("/data")
PLE = Path("/input/ple.gguf")
ADAPTER = Path("/input/multilingual.gguf")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


QWEN = {
    "sc117": Path("/input/sc117/Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-abliterated-00001-of-00002.gguf"),
    "stock": Path("/input/stock/Qwen4-35B-A3B-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf"),
    "cyber": Path("/input/cyber/Qwen4-35B-A3B-Cyber-GSQ-RCO-IQ3_XXS-00001-of-00002.gguf"),
}


def checked(path, expected):
    if digest(path) != expected:
        raise ValueError(f"Checksum mismatch: {path}")
    print("Verified", path)
    return path


def merged_path(key, hashes):
    pack = hashes[key + ".gguf"] + "-" + hashes[ADAPTER.name]
    return DATA / "packs" / pack / "multilingual-v3.1-IQ3_XXS.gguf"


def qwen_body(key, hashes):
    source = QWEN[key]
    body = merged_path(key, hashes)
    expected = hashes[key + ".merged.gguf"]
    if not body.exists():
        checked(source, hashes[key + ".gguf"])
        if shutil.disk_usage(DATA).free < source.stat().st_size + 3 * 2**30:
            raise ValueError("Insufficient disk for verified output")
        body.parent.mkdir(parents=True, exist_ok=True)
        adapted_model(source, ADAPTER, body)
    # Never overwrite the only copy or trust a stamp in the writable data directory.
    return checked(body, expected)


def checked_files():
    hashes = {name: sha for sha, name in (line.split() for line in (ROOT / "model.sha256").read_text().splitlines())}
    gemma, = (Path("/models") / name for name in hashes if name.startswith("Gemma4-"))
    draft, = (Path("/models") / name for name in hashes if name.startswith("mtp-gemma-"))
    shared = [gemma, draft, PLE, ADAPTER, Path("/input/qwen-vision.gguf"), Path("/input/gemma-vision.gguf")]
    with ThreadPoolExecutor(max_workers=3) as pool:
        list(pool.map(lambda path: checked(path, hashes[path.name]), shared))
        if all(merged_path(key, hashes).exists() for key in QWEN):
            bodies = dict(zip(QWEN, pool.map(lambda key: qwen_body(key, hashes), QWEN)))
        else:
            # Rebuild sequentially to bound RAM and temporary disk usage.
            bodies = {key: qwen_body(key, hashes) for key in QWEN}
    verify_metadata(list(bodies.values()), gemma, draft)
    bodies["gemma"] = gemma
    return bodies, draft, DATA / "packs" / (hashes[gemma.name] + "-poly")


def verify_metadata(qwen, gemma, draft):
    from gguf_reader import GGUFFile
    first, *others = map(GGUFFile, qwen)
    target, assistant = map(GGUFFile, (gemma, draft))
    a = first.metadata
    if (any(o.tensors != first.tensors or o.metadata != a for o in others) or a["general.architecture"] != "qwen4exp"
            or a["qwen4exp.nextn_predict_layers"] != 1 or not first.find("blk.40.")
            or len(a["tokenizer.ggml.tokens"]) != 248320):
        raise ValueError("Qwen tokenizer, MTP or PLE geometry changed")
    m, d = target.metadata, assistant.metadata
    if (m["general.architecture"] != "gemma4" or d["general.architecture"] != "gemma4-assistant"
            or m["tokenizer.ggml.tokens"] != d["tokenizer.ggml.tokens"]
            or d["gemma4-assistant.embedding_length_out"] != m["gemma4.embedding_length"]
            or d["gemma4-assistant.attention.sliding_window"] != m["gemma4.attention.sliding_window"]):
        raise ValueError("Incompatible Gemma assistant")


def adapted_model(source, adapter, target):
    """Keep the embedded MTP and merged projections. The old 40-layer Strata trunk omits them."""
    import numpy as np
    import strata_gguf as gguf
    types = gguf.GGMLQuantizationType
    model = gguf.GGUFReader(str(source))
    lora = gguf.GGUFReader(str(adapter))
    head, = (t for t in model.tensors if t.name == "output.weight")
    tensors = {t.name: t.data for t in lora.tensors}
    a = tensors.pop("output.weight.lora_a").astype(np.float32)
    b = tensors.pop("output.weight.lora_b").astype(np.float32)
    alpha = float(lora.fields["adapter.lora.alpha"].contents())
    if (tensors or alpha != 37 or a.shape != (37, 2048) or b.shape != (248320, 37)
            or head.tensor_type != types.Q6_K or tuple(head.shape) != (2048, 248320)):
        raise ValueError("Unexpected output head or LoRA geometry")
    # llama.cpp --lora defaults to scale 1.0. GGUF's row-major arrays are [out, in].
    output = np.empty((b.shape[0], 2048 // 32 * 34), dtype=np.uint8)
    changed = 0
    for start in range(0, len(b), 2048):
        rows = slice(start, start + 2048)
        base = gguf.quants.dequantize(head.data[rows], head.tensor_type)
        delta = (b[rows] @ a) * (alpha / a.shape[0])
        merged = base + delta
        if not np.isfinite(merged).all():
            raise ValueError("Non-finite head")
        output[rows] = gguf.quants.quantize(merged, types.Q8_0)
        if np.any(delta):
            plain = gguf.quants.quantize(base, types.Q8_0)
            changed += int(np.count_nonzero(np.any(output[rows] != plain, axis=1)))
    if not changed:
        raise ValueError("LoRA had no effect")
    tmp = target.with_suffix(".partial")
    writer = gguf.GGUFWriter(str(tmp), arch="qwen4exp")
    writer.data_alignment = model.alignment
    for key, field in model.fields.items():
        if not key.startswith(("GGUF.", "split.")) and key != "general.architecture":
            writer.add_key_value(key, field.contents(), *field.types)
    for tensor in model.tensors:
        if tensor.name == "output.weight":
            writer.add_tensor(tensor.name, output, raw_dtype=types.Q8_0)
        else:
            writer.add_tensor(tensor.name, tensor.data, raw_dtype=tensor.tensor_type)
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_tensors_to_file()
    writer.close()
    saved = gguf.GGUFReader(str(tmp))
    if len(saved.tensors) != len(model.tensors):
        raise ValueError("Missing tensors")
    for old, new in zip(model.tensors, saved.tensors):
        is_head = old.name == "output.weight"
        expected = output if is_head else old.data
        if (new.name != old.name or not np.array_equal(new.shape, old.shape)
                or new.tensor_type != (types.Q8_0 if is_head else old.tensor_type)
                or not np.array_equal(expected.view(np.uint8), new.data.view(np.uint8))):
            raise ValueError(f"Readback failed: {old.name}")
    tmp.replace(target)
    print(f"{target.name}: verified {changed} changed output rows; all other tensors byte-identical")


def config(key, p, body, draft, pack):
    gemma = key == "gemma"
    ctx = p["context"]
    allowed_contexts = (32768, 131072, 262144)
    if key in ("sc117", "stock"):
        allowed_contexts += (393216,)
    if (ctx not in allowed_contexts or not 1 <= p["threads"] <= 20
            or not 0 <= p["expert_swaps"] <= 256
            or not 256 <= p["reserve_mib"] <= 4096 or not 0 <= p["conversation_mib"] <= 4096
            or type(p["mtp"]) is not bool or p["kv"] not in (("int8", "fp16") if gemma else ("q8_0", "fp16"))
            or not 0 <= p["resident"] < ctx or (gemma and p["resident"])):
        raise ValueError(f"Invalid preset: {key}")
    args = ["--model", str(body), "--max-context", str(ctx), "--expert-profile", str(pack / "expert-profile.txt"),
            "--conversation-cache-mib", str(p["conversation_mib"]), "--vram-reserve-mib", str(p["reserve_mib"]),
            "--kv", p["kv"], "--threads", str(p["threads"]),
            # Prompt misses are staged to the GPU. Decode promotes hot experts dynamically.
            "--cpu-share", "0", "--stage-ahead", "1024", "--stage-ring", "1",
            "--stage-next", "1", "--expert-swaps", str(p["expert_swaps"])]
    if not gemma:
        args += ["--ple-gguf", str(PLE)]
        if p["resident"]:
            args += ["--kv-resident", str(p["resident"])]
    mtp = p["mtp"] and (not gemma or ctx <= 131072)
    if not mtp:
        args.append("--no-draft")
    elif gemma:
        args += ["--draft-model", str(draft)]
    vision = {"exe": str(ROOT / "engine-poly/strata-vision"), "model": str(body),
              "mmproj": "/input/gemma-vision.gguf" if gemma else "/input/qwen-vision.gguf",
              "gpu": True, "max_tokens": 1024, "elastic": True, "elastic_idle_s": 60,
              "elastic_mib": 2560 if gemma else 2048}
    return {"exe": str(ROOT / "engine-poly/strata-poly"), "cwd": str(ROOT), "args": args,
            "tokenizer": str(pack / "tokenizer"), "model_name": p["id"], "display_name": p["display_name"],
            "aliases": p["aliases"], "log": str(DATA / f"{key}.log"), "lib_dirs": ["/usr/local/cuda/lib64"],
            "arch": "gemma4" if gemma else "qwen4exp", "port": 8080, "cuda": 12, "parallel": 1,
            "vision": vision, "vram_elastic": True,
            "mtp": mtp, "open_browser": False, "switch_on_request": True}


def main():
    sys.path.insert(0, str(ROOT / "tools"))
    from serve import models
    preset = json.loads((ROOT / "preset.json").read_text())
    if set(preset["models"]) != {*QWEN, "gemma"} or preset["default"] not in preset["models"]:
        raise ValueError("Unexpected registry members or default")
    if not os.access(ROOT / "engine-poly/strata-vision", os.X_OK):
        raise ValueError("Missing vision encoder")
    bodies, draft, gemma_pack = checked_files()
    gemma_pack.mkdir(parents=True, exist_ok=True)
    registry = Path(tempfile.mkdtemp(prefix="registry-", dir=DATA))
    for key, p in preset["models"].items():
        if "PREPARE_CONTEXT" in os.environ:
            p = dict(p, context=int(os.environ["PREPARE_CONTEXT"]))
        body = bodies[key]
        pack = gemma_pack if key == "gemma" else body.parent
        # Work in a new directory so PR #39's tokenizer and config remain usable.
        local = registry / key
        local.mkdir()
        subprocess.run([sys.executable, str(ROOT / "tools/strata_tokenizer.py"), "--gguf", str(body),
                        "--out", str(local)], check=True)
        cfg = config(key, p, body, draft, pack)
        cfg["tokenizer"] = str(local / "tokenizer")
        if not (local / "tokenizer/chat_template.jinja").is_file():
            raise ValueError(f"Missing template: {key}")
        (registry / f"strata-{key}.json").write_text(json.dumps(cfg, indent=2))
    entries = models.discover(registry)
    if (len(entries) != len(preset["models"]) or {e["id"] for e in entries} != {p["id"] for p in preset["models"].values()}
            or any(e["status"] != "available" or not e["multimodal"]
                   or e["mtp"] != json.loads(Path(e["config"]).read_text())["mtp"]
                   for e in entries)):
        raise ValueError([(e["id"], e["problem"]) for e in entries])
    (registry / "default").write_text(preset["default"])
    link = DATA / (registry.name + ".next")
    link.symlink_to(registry.name)
    os.replace(link, DATA / "current")
    print("Published", registry, [e["id"] for e in entries])


if __name__ == "__main__":
    main()
