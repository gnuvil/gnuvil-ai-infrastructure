"""Prepare a local Gemma GGUF without network or GPU; mirror pinned upstream poly_setup."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys

ROOT = Path(__file__).resolve().parent
DATA = Path("/data")
MODELS = Path("/models")
CONFIG = DATA / "polystrata-gemma4.json"


def main():
    preset = json.loads((ROOT / "preset.json").read_text())
    entries = [line.split() for line in (ROOT / "model.sha256").read_text().splitlines() if line]
    if len(entries) != 2:
        raise ValueError("Unexpected model manifest")
    for digest, name in entries:
        path = MODELS / name
        with path.open("rb") as stream:
            if hashlib.file_digest(stream, "sha256").hexdigest() != digest:
                raise ValueError(f"Checksum mismatch: {name}")
    body, draft = (MODELS / entry[1] for entry in entries)
    pack = DATA / "packs" / entries[0][0]
    pack.mkdir(parents=True, exist_ok=True)
    subprocess.run([sys.executable, str(ROOT / "tools/strata_tokenizer.py"),
                    "--gguf", str(body), "--out", str(pack)], check=True)
    tokenizer = pack / "tokenizer"
    if not (tokenizer / "vocab.json").is_file() or not (tokenizer / "chat_template.jinja").is_file():
        raise ValueError("GGUF must contain tokenizer and chat template")
    args = ["--model", str(body), "--max-context", str(preset["context"]),
            "--expert-profile", str(pack / "expert-profile.txt"),
            "--conversation-cache-mib", str(preset["conversation_cache_mib"]),
            "--vram-reserve-mib", str(preset["vram_reserve_mib"]),
            "--threads", str(preset["threads"])]
    if preset["mtp"]:
        args += ["--draft-model", str(draft)]
    else:
        args.append("--no-draft")
    if preset["parallel"] != 1:
        raise ValueError("Only one slot is supported by this pilot preset")
    cfg = {"exe": str(ROOT / "engine-poly/strata-poly"), "cwd": str(ROOT),
           "args": args, "tokenizer": str(tokenizer),
           "model_name": "gemma4-26b-a4b-qat-uncensored-q4_k_m",
           "log": str(DATA / "engine.log"), "lib_dirs": ["/usr/local/cuda/lib64"],
           "port": 8080, "cuda": 12, "parallel": 1,
           "mtp": preset["mtp"], "open_browser": False}
    temp = CONFIG.with_suffix(".new")
    temp.write_text(json.dumps(cfg, indent=2) + "\n")
    temp.replace(CONFIG)
    print("Prepared", CONFIG)


if __name__ == "__main__":
    main()
