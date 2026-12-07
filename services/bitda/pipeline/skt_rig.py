"""SkinTokens/TokenRig via its CLI (spawns its own bpy server). Workdir /bitda/repos/SkinTokens."""
import os, subprocess, sys, time
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir
ap = parser("skintokens")
ap.add_argument("--mesh", required=True)
ap.add_argument("--transfer", action="store_true")
a = ap.parse_args(); out = outdir(a)
import os
cmd = [sys.executable, "demo.py", "--input", a.mesh, "--output", str(out / "rigged.glb")] + (["--use_transfer"] if a.transfer else [])
with stage("rig_cli", transfer=a.transfer, max_length=2048, beams=10):
    r = subprocess.run(cmd)
if r.returncode != 0:
    # many bones (wings, tails) can run out of tokens before the skin weights are generated:
    # retry with a longer budget and fewer beams so the KV cache still fits the V100
    env = dict(os.environ, BITDA_MAXLEN="4096")
    with stage("rig_cli_retry", transfer=a.transfer, max_length=4096, beams=4):
        r = subprocess.run(cmd + ["--num_beams", "4"], env=env)
emit(stage="result", returncode=r.returncode, path=str(out / "rigged.glb"))
sys.exit(r.returncode)
