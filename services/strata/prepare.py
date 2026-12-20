"""Offline subset of terminal/setup.py install_qwen4_gguf for a mixed-source PLE."""
import argparse
import hashlib
import json
import sys
from pathlib import Path

import numpy as np
import setup
from tools._paths import gguf_lib
from strata_control import qwen4_family as family


def checked(path, size, digest):
    if path.stat().st_size != size:
        raise SystemExit(f"Unexpected size: {path}")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise SystemExit(f"Unexpected SHA-256: {path}")


def merged_head(trunk, adapter, target):
    """The pinned adapter has only a rank-37 LM head update. Keep the trunk byte-exact."""
    gguf = gguf_lib()
    types = gguf.GGMLQuantizationType
    model = gguf.GGUFReader(str(trunk))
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
        raise ValueError("Adapter did not affect the quantized head")
    tmp = target.with_suffix(".tmp")
    writer = gguf.GGUFWriter(str(tmp), arch="qwen4exp")
    for key, field in model.fields.items():
        if key.startswith("qwen4exp."):
            writer.add_key_value(key, field.contents(), *field.types)
    writer.add_tensor("output.weight", output, raw_dtype=types.Q8_0)
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_tensors_to_file()
    writer.close()
    saved, = gguf.GGUFReader(str(tmp)).tensors
    if saved.name != "output.weight" or saved.tensor_type != types.Q8_0 or not np.array_equal(saved.data, output):
        raise ValueError("Head readback failed")
    tmp.replace(target)
    print(f"Verified Q8_0 output.weight with multilingual fix v3.1, {changed} rows changed")


def main():
    data = Path("/data")
    preset = json.loads(Path("preset.json").read_text())
    build = preset["build"]
    if preset["family"] != family.FAMILY or build != "GSQ-RCO-IQ3_XXS-abliterated":
        raise SystemExit("Only the audited SC117 IQ3_XXS pair is supported")
    files = setup.own_file_map(argparse.Namespace(
        gguf_file=["shard1=/input/body.gguf", "shard2=/input/ple.gguf"]))
    body, ple = files["shard1"], files["shard2"]
    quant = family.GGUF_QUANTS[build]
    digest = quant["shard1"][2]
    adapter = Path("/input/adapter.gguf")
    with adapter.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != "b126f7b39ce909caab34ba9ab9eb5eb5d69d360bbd56f5367326f49e48979554":
            raise SystemExit("Unexpected Multilingual Fix v3.1 adapter")
    print("Checking SC117 and PLE files")
    checked(body, quant["shard1"][1], digest)
    # Standalone per_layer_token_embd GGUF from this VM, not the UD shard header.
    checked(ple, 11_520_258_240, "da740466adc6ca45106b7bb1612a6f47be3c0079364be382c299aa001287ba2b")
    prep = data / "prepared" / digest
    prep.mkdir(parents=True, exist_ok=True)
    pack = prep / "pack"
    trunk = setup.qwen4_gguf_prepare(prep, body, pack, build)
    tokenizer = pack / "tokenizer"
    if not (tokenizer / "vocab.json").is_file():
        raise SystemExit("Missing GGUF tokenizer")
    profile = prep / family.GGUF_PROFILE_FILE
    family.write_uniform_profile(profile)
    runtime = setup.qwen4_gguf_file_mtp_rt(prep, build, body, own=True)
    if not runtime or not (runtime / "dense.bin").is_file():
        raise SystemExit("Missing embedded blk.40 runtime")
    args = family.gguf_engine_args(trunk, ple, pack=pack, profile=profile, backend="cuda")
    for flag, value in preset["options"].items():
        if flag in args:
            args[args.index(flag) + 1] = value
        else:
            args.extend([flag, value])
    head = prep / "multilingual-fix-v3.1-q8_0.gguf"
    merged_head(trunk, adapter, head)
    args.extend(["--native-head-gguf", str(head)])
    args.extend(preset["flags"])
    cfg = {
        "exe": str(setup.engine_dir(12) / "strata"), "cwd": str(setup.ROOT), "cuda": 12,
        "args": args, "tokenizer": str(tokenizer), "model_name": family.model_key(build),
        "arch": family.ARCH, "log": str(data / "engine.log"), "port": 8080,
        "lib_dirs": ["/usr/local/cuda/lib64"], "drafting": "off",
        "vision": {**preset["vision"], "model": str(trunk)}, "vram_elastic": True,
        "parallel": preset["parallel"], "env": family.gguf_run_env(build),
        family.MTP_CONFIG_KEY: str(runtime), family.MTP_MODE_KEY: "on",
        family.MTP_SPEC_CONFIG_KEY: preset["spec"], "open_browser": False,
        **family.effort_keys("high"),
    }
    candidate = prep / "strata-qwen4.json"
    setup.write_setup_config(candidate, cfg)
    if "--stage" not in sys.argv:
        temp = data / "strata-qwen4.new"
        temp.write_bytes(candidate.read_bytes())
        temp.replace(data / "strata-qwen4.json")


if __name__ == "__main__":
    main()
