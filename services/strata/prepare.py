"""Offline subset of terminal/setup.py install_qwen4_gguf for a mixed-source PLE."""
import argparse
import hashlib
import json
from pathlib import Path

import setup
from qwen4_lang_policy import PolicyEngine, VocabPack
from release import _write_atomic
from strata_control import qwen4_family as family
from strata_tokenizer import Tokenizer


def checked(path, size, digest):
    if path.stat().st_size != size:
        raise SystemExit(f"Unexpected size: {path}")
    with path.open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
            raise SystemExit(f"Unexpected SHA-256: {path}")


def prepare_korean_policy(tokenizer, directory):
    vocab_ids = json.loads((tokenizer / "vocab.json").read_text(encoding="utf-8"))
    tokens = [None] * len(vocab_ids)
    for token, index in vocab_ids.items():
        tokens[index] = token
    types = json.loads((tokenizer / "token_type.json").read_text(encoding="utf-8"))
    config = json.loads((tokenizer / "tokenizer.json").read_text(encoding="utf-8"))
    tok = Tokenizer(tokens, [], types, config["pre"], config.get("special_ids"), normalizer=config.get("normalizer"))
    vocab = VocabPack.from_strata_tokens(tok.tokens, tok.token_types, token_bytes=tok.token_bytes)
    blob = PolicyEngine("ko", vocab).serialize()
    manifest = {
        "vocab_size": len(vocab.tokens),
        "tokenizer_fingerprint": vocab.tokenizer_fingerprint,
        "eos_ids": list(vocab.eos_ids),
        "tables": {"ko": {"file": "ko.q4lp", "sha256": hashlib.sha256(blob).hexdigest()}},
    }
    _write_atomic(directory / "ko.q4lp", blob)
    _write_atomic(directory / "runtime.json", (json.dumps(manifest, indent=2) + "\n").encode("utf-8"))


def main():
    data = Path("/data")
    preset = json.loads(Path("preset.json").read_text())
    parser = argparse.ArgumentParser()
    parser.add_argument("model", nargs="?", choices=preset["models"], default="standard")
    key = parser.parse_args().model
    model = preset["models"][key]
    build = model["build"]
    if preset["family"] != family.FAMILY:
        raise SystemExit("Unexpected model family")
    files = setup.own_file_map(argparse.Namespace(
        gguf_file=["shard1=/input/body.gguf", "shard2=/input/ple.gguf"]))
    body, ple = files["shard1"], files["shard2"]
    quant = family.GGUF_QUANTS[build]
    digest = model["sha256"]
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
    prepare_korean_policy(tokenizer, data / "q4lp" / key)
    try:
        with (data / "q4lp-state").open("x", encoding="utf-8") as stream:
            stream.write("on\n")
    except FileExistsError:
        pass  # Preserve the operator's existing choice when preparing again.
    args = family.gguf_engine_args(trunk, ple, pack=pack, profile=profile, backend="cuda")
    options = {**preset["options"], **model.get("options", {})}
    if int(options["--max-context"]) <= 262144:
        options.pop("--rope-scaling", None)
        options.pop("--rope-scale", None)
    for flag, value in options.items():
        if flag in args:
            args[args.index(flag) + 1] = value
        else:
            args.extend([flag, value])
    args.extend(preset["flags"])
    cfg = {
        "exe": str(setup.engine_dir(12) / "strata"), "cwd": str(setup.ROOT), "cuda": 12,
        "args": args, "tokenizer": str(tokenizer), "model_name": model["id"],
        "arch": family.ARCH, "log": str(data / f"{key}.log"), "port": 8080,
        "lib_dirs": ["/usr/local/cuda/lib64"], "drafting": "off",
        "vision": {**preset["vision"], "model": str(trunk)}, "vram_elastic": True,
        "parallel": preset["parallel"], "env": family.gguf_run_env(build),
        family.MTP_CONFIG_KEY: str(runtime), family.MTP_MODE_KEY: "on",
        family.MTP_SPEC_CONFIG_KEY: preset["spec"], "open_browser": False,
        **family.effort_keys("high"),
    }
    cfg_path = data / "model-configs" / f"{key}.json"
    cfg_path.parent.mkdir(exist_ok=True)
    setup.write_setup_config(cfg_path, cfg)


if __name__ == "__main__":
    main()
