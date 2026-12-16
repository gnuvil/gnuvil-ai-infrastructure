"""Offline subset of terminal/setup.py install_qwen4_gguf for a mixed-source PLE."""
import argparse
import hashlib
import json
from pathlib import Path

import setup
from strata_control import qwen4_family as family


def checked(path, size, digest):
    if path.stat().st_size != size:
        raise SystemExit(f"Unexpected size: {path}")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise SystemExit(f"Unexpected SHA-256: {path}")


def main():
    data = Path("/data")
    preset = json.loads(Path("preset.json").read_text())
    build = preset["build"]
    if preset["family"] != family.FAMILY or build != "GSQ-RCO-IQ3_XXS":
        raise SystemExit("Only the audited ISTA IQ3_XXS pair is supported")
    files = setup.own_file_map(argparse.Namespace(
        gguf_file=["shard1=/input/body.gguf", "shard2=/input/ple.gguf"]))
    body, ple = files["shard1"], files["shard2"]
    quant = family.GGUF_QUANTS[build]
    # This VM has the first ISTA release. Never graft the newer MTP in place.
    digest = quant["mtp_patch"]["old_sha256"]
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
    args.extend(preset["flags"])
    cfg = {
        "exe": str(setup.engine_dir(12) / "strata"), "cwd": str(setup.ROOT), "cuda": 12,
        "args": args, "tokenizer": str(tokenizer), "model_name": family.model_key(build),
        "arch": family.ARCH, "log": str(data / "engine.log"), "port": 8080,
        "lib_dirs": ["/usr/local/cuda/lib64"], "drafting": "off",
        "parallel": preset["parallel"], "env": family.gguf_run_env(build),
        family.MTP_CONFIG_KEY: str(runtime), family.MTP_MODE_KEY: "on",
        family.MTP_SPEC_CONFIG_KEY: preset["spec"], "open_browser": False,
        **family.effort_keys("high"),
    }
    setup.write_setup_config(data / "strata-qwen4.json", cfg)


if __name__ == "__main__":
    main()
