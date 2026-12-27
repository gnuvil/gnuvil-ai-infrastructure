"""Offline plan by default. Run isolated Strata workers only on an idle maintenance GPU."""
import argparse
import csv
import fcntl
import importlib
import itertools
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parents[1]
DATA = Path("/srv/ai-data/state/strata-q4lp")
TOTAL = 10240
PREPARE_LOCK = Path("/run/gnuvil-strata-prepare.lock")


def plan(args):
    levels = ["auto", *sorted({str(int(x)) for x in args.slots if x != "auto"}, key=int, reverse=True)]
    return [dict(requested="auto", levels=levels, batch=batch, targets=args.context,
                 repeats=args.repeats, max_tokens=args.tokens)
            for batch in sorted(set(args.prefill))]


def summarize(rows):
    def total(key):
        return sum(row[key] for row in rows)

    look = total("lookups")
    routed = look + total("pcie")
    return dict(
        hit_pct=100 * total("hits") / look,
        miss_incl_pcie_pct=100 * (routed - total("hits")) / routed,
        pcie_pct=100 * total("pcie") / routed,
        draft_pct=100 * total("accepted") / total("offered") if total("offered") else None,
        prefill_tps=1000 * total("fresh") / total("prefill_ms"),
        decode_tps=1000 * total("generated") / total("decode_ms"),
        kv_decreases=sum(row["kv_status"] == "decreased" for row in rows),
        kv_ram_mib_per_request_estimate=(total("kv_ram_mib_estimate") / len(rows)
                                         if all(r["kv_ram_mib_estimate"] is not None for r in rows) else None),
        ttft_ms=total("ttft_ms") / len(rows),
    )


def report(rows, loss):
    groups = {}
    for row in rows:
        key = (row["target"], row["phase"], row["requested"], row["batch"])
        groups.setdefault(key, []).append(row)
    summary = []
    reference_batch = min(r["batch"] for r in rows if r["requested"] == "auto")
    for (target, phase, requested, batch), subset in groups.items():
        ref = groups[target, phase, "auto", reference_batch]
        valid = [r for r in subset if r["sample_status"] == "ok"]
        baseline = [r for r in ref if r["sample_status"] == "ok"]
        first = subset[0]
        metrics = summarize(valid) if valid else dict.fromkeys(summarize(subset))
        # Compare only matching repeats. Never award a pass based on a missing or mismatched run.
        common = {r["repeat"] for r in valid} & {r["repeat"] for r in baseline}
        dec = pre = None
        if common:
            test = summarize([r for r in valid if r["repeat"] in common])
            base = summarize([r for r in baseline if r["repeat"] in common])
            dec = 100 * (test["decode_tps"] / base["decode_tps"] - 1)
            pre = 100 * (test["prefill_tps"] / base["prefill_tps"] - 1)
        resize = first["resize_status"]
        complete = (resize != "unchanged" and len(common) == len(subset) == len(ref)
                    and first["actual_batch"] == batch and ref[0]["actual_batch"] == reference_batch)
        summary.append(dict(
            target=target, phase=phase, requested=requested, batch=batch, actual_batch=first["actual_batch"],
            reference_batch=reference_batch,
            resize_status=resize, slots=first["slots"], offload_pct=100 * (1 - first["slots"] / TOTAL),
            cache_gib=first["cache_gib"], runs=len(subset), valid_runs=len(valid), paired_runs=len(common),
            reuse_misses=sum(r["sample_status"] == "reuse_miss" for r in subset),
            all_ttft_ms=sum(r["ttft_ms"] for r in subset) / len(subset), **metrics,
            decode_delta_pct=dec, prefill_delta_pct=pre,
            decode_ok=complete and dec >= -loss, prefill_ok=complete and pre >= -loss,
        ))
    return summary


def recommendations(summary):
    """Require both rates to pass at every length and phase, then rank distinct objectives."""
    groups = {}
    for row in summary:
        groups.setdefault((row["requested"], row["batch"]), []).append(row)
    passed = [group for group in groups.values() if all(r["decode_ok"] and r["prefill_ok"] for r in group)]
    if not passed:
        return ()
    smallest = min(passed, key=lambda g: g[0]["slots"])
    # Maximize the worst fresh-input improvement across the tested lengths.
    fastest = max(passed, key=lambda g: min(r["prefill_delta_pct"] for r in g if r["phase"] == "fresh"))
    return smallest[0], fastest[0]


def save(path, rows):
    with path.open("w", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=list(rows[0]))
        writer.writeheader()
        for row in rows:
            writer.writerow({k: round(v, 4) if isinstance(v, float) else v for k, v in row.items()})


def guard(gpu, policy, project):
    gpu.refuse_lease_conflict(starting=True)
    targets = [name for spec in gpu.managed_specs(policy) for name in spec["targets"]]
    if gpu.active_lease_containers() or gpu.active_containers(project, targets):
        raise RuntimeError("GPU service or lease container active. No changes made.")
    if not gpu.gpu_idle(policy["idle_memory_mib"]):
        raise RuntimeError("GPU busy")
    if reason := gpu.strata_memory_block("strata"):
        raise RuntimeError(reason)


def command(gpu, image, job):
    # Only expose the prepared Standard pack and the specific read-only inputs it needs.
    directory = ROOT / "services/strata"
    digest = json.loads((directory / "preset.json").read_text())["models"]["standard"]["sha256"]
    mounts = {
        directory / "benchmark.py": "/bench.py",
        DATA / "model-configs/standard.json": "/base.json",
        DATA / "q4lp/standard": "/data/q4lp/standard",
        DATA / "q4lp-state": "/data/q4lp-state",
        Path("/srv/ai-data/models/strata-q4lp/prepared") / digest: f"/data/prepared/{digest}",
        Path("/srv/ai-data/models/llamacpp/engram/Qwen4-35B-A3B-engram-IQ4_NL.gguf_file"): "/input/ple.gguf",
        Path("/srv/ai-data/models/llamacpp/mmproj-Qwen4-35B-A3B-BF16.gguf"): "/input/qwen-vision.gguf",
    }
    cmd = [*gpu.DOCKER, "run", "--rm", "--pull=never", "--network=none", "--init",
           "--name=gnuvil-strata-benchmark", "--gpus=all", "--shm-size=1g",
           "--ulimit=memlock=-1:-1", "--user=65534:65534", "--cap-drop=ALL",
           "--security-opt=no-new-privileges:true", "--entrypoint=python"]
    for source, dest in mounts.items():
        cmd.extend(["--mount", f"type=bind,src={source},dst={dest},readonly"])
    return [*cmd, image, "-B", "-u", "/bench.py", json.dumps(job)]


def stream_case(cmd, job, out, on_complete=None):
    """Persist each worker record before waiting for the next request."""
    path = out / "requests.csv"
    expected = itertools.product(job["levels"], job["targets"], range(1, job["repeats"] + 1), ("fresh", "reuse"))
    rows = []
    with path.open("a", newline="") as file, subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True) as process:
        writer = None
        for line in process.stdout:
            row = json.loads(line)
            if (row["batch"] != job["batch"] or
                    (row["requested"], row["target"], row["repeat"], row["phase"]) != next(expected, None)):
                raise RuntimeError(f"Unexpected benchmark record in {out}")
            if writer is None:
                writer = csv.DictWriter(file, fieldnames=sorted(row))
                if file.tell() == 0:
                    writer.writeheader()
            writer.writerow(row)
            file.flush()
            rows.append(row)
            if on_complete and len(rows) % (2 * len(job["targets"]) * job["repeats"]) == 0:
                on_complete(rows)
            print(f'{row["requested"]}/{row["batch"]} slots={row["slots"]} {row["sample_status"]} '
                  f'{row["target"]} #{row["repeat"]} {row["phase"]} '
                  f'decode={row["decode_tps"]:.1f} KV={row["kv_status"]}', flush=True)
    if process.returncode or next(expected, None) is not None:
        raise RuntimeError(f'Incomplete case {job["requested"]}/{job["batch"]}, '
                           f'{len(rows)} requests saved for this case in {out}')
    return rows


def run(args):
    gpu = importlib.import_module("gpu-switch")
    if "strata" in gpu.START_BLOCKS:
        raise RuntimeError(gpu.START_BLOCKS["strata"])
    policy = gpu.read_policy()
    config = gpu.compose_config()
    gpu.validate_compose(policy, config)
    image = config["services"]["strata"]["image"]
    out = args.output
    print("Waiting up to 60s for GPU lock before checking availability...", flush=True)
    with gpu.gpu_lock_waiting(60), PREPARE_LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Strata preparation lock busy. No model loaded.") from None
        guard(gpu, policy, config["name"])
        if not Path("/srv/ai-data/models").is_mount():
            raise RuntimeError("Model SSD not mounted")
        image_id = gpu.run((*gpu.DOCKER, "image", "inspect", "--format={{.Id}}", image)).strip()
        out.mkdir(parents=True, exist_ok=False)
        (out / "plan.json").write_text(json.dumps(dict(vars(args), image=image, image_id=image_id,
                                                     cases=plan(args)), default=str, indent=2))
        rows = []

        def checkpoint(partial):
            save(out / "summary.csv", report(rows + partial, args.loss))

        for job in plan(args):
            guard(gpu, policy, config["name"])
            print(f'One model load: prefill {job["batch"]}, targets {job["levels"]}', flush=True)
            rows.extend(stream_case(command(gpu, image_id, job), job, out, checkpoint))
            gpu.wait_until(lambda: gpu.gpu_idle(policy["idle_memory_mib"]), policy["idle_timeout_seconds"],
                           "GPU still busy after worker exit")
        picks = recommendations(report(rows, args.loss))
        if not picks:
            print("No fully comparable passing configuration. Check valid_runs, paired_runs and actual_batch.")
        for name, best in zip(("Lowest capacity", "Best fresh prefill"), picks):
            print(f'{name} (loss <= {args.loss}%): {best["slots"]} slots '
                  f'({best["requested"]}), {best["offload_pct"]:.2f}% offloaded, prefill {best["batch"]}')
        print(f"Results: {out}")


def parse(argv):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--run", action="store_true", help="Start isolated workers on the idle AI VM")
    p.add_argument("--slots", nargs="+", default=["auto", "7168", "6144", "5120", "4096"],
                   help="Approximate slot targets. Each load starts at auto.")
    p.add_argument("--prefill", nargs="+", type=int, choices=[2048, 4096, 8192], default=[2048, 4096])
    p.add_argument("--context", nargs="+", type=int, default=[16384, 32768], help="Approximate input tokens")
    p.add_argument("--repeats", type=int, default=3)
    p.add_argument("--tokens", type=int, default=512)
    p.add_argument("--loss", type=float, default=5, help="Allowed throughput loss in percent")
    p.add_argument("--output", type=Path, default=ROOT / "outputs" / time.strftime("strata-%Y%m%d-%H%M%S"))
    args = p.parse_args(argv)
    if any(s != "auto" and not (s.isdecimal() and 1 <= int(s) <= TOTAL) for s in args.slots):
        p.error("Expected auto or 1..10240 expert slots")
    if not (1 <= args.repeats <= 100 and 64 <= args.tokens <= 4096 and 0 <= args.loss < 100):
        p.error("Invalid repeats, tokens or loss")
    if any(not 1024 <= n <= 380000 for n in args.context):
        p.error("Expected 1024..380000 input tokens")
    args.context = list(dict.fromkeys(args.context))
    return args


if __name__ == "__main__":
    options = parse(sys.argv[1:])
    if options.run:
        os.umask(0o077)
        run(options)
    else:
        print(json.dumps(dict(vars(options), cases=plan(options)), default=str, indent=2))
