"""SkinTokens/TokenRig via its CLI (spawns its own bpy server). Workdir /bitda/repos/SkinTokens."""
import os, signal, subprocess, sys
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from common import stage, emit, parser, outdir

ap = parser("skintokens")
ap.add_argument("--mesh", required=True)
ap.add_argument("--transfer", action="store_true")
a = ap.parse_args(); out = outdir(a)

TIMEOUT_S = int(os.environ.get("BITDA_SKT_TIMEOUT", "900"))
RETRY_TIMEOUT_S = int(os.environ.get("BITDA_SKT_RETRY_TIMEOUT", str(max(TIMEOUT_S, 1200))))


def run_rig(cmd, *, timeout, env=None):
    """Run demo.py in its own session so a timeout kills any spawned bpy child processes too."""
    proc = subprocess.Popen(cmd, env=env, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(proc.pid, signal.SIGTERM)
            proc.wait(timeout=10)
        except (ProcessLookupError, subprocess.TimeoutExpired):
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
        emit(stage="rig_timeout", timeout_s=timeout)
        return 124


cmd = [sys.executable, "demo.py", "--input", a.mesh, "--output", str(out / "rigged.glb")] + (["--use_transfer"] if a.transfer else [])
with stage("rig_cli", transfer=a.transfer, max_length=2048, beams=10, timeout_s=TIMEOUT_S):
    rc = run_rig(cmd, timeout=TIMEOUT_S)
if rc != 0:
    # many bones (wings, tails) can run out of tokens before the skin weights are generated:
    # retry with a longer budget and fewer beams so the KV cache still fits the V100
    env = dict(os.environ, BITDA_MAXLEN="4096")
    with stage("rig_cli_retry", transfer=a.transfer, max_length=4096, beams=4, timeout_s=RETRY_TIMEOUT_S):
        rc = run_rig(cmd + ["--num_beams", "4"], timeout=RETRY_TIMEOUT_S, env=env)
emit(stage="result", returncode=rc, path=str(out / "rigged.glb"))
sys.exit(rc)
