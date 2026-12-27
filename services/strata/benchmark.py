"""Single isolated benchmark case, invoked by scripts/strata_benchmark.py."""
import json
import os
from pathlib import Path
import random
import re
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.request

LOG = Path("/tmp/benchmark.log")
BASE = "http://127.0.0.1:8080"
PROMPT = re.compile(
    r"^strata serve: prompt (\d+) tokens = (\d+) reused \+ (\d+) read in (\d+) ms .*?, "
    r"(\d+) generated in (\d+) ms .*?, drafts accepted (\d+) of (\d+), \d+ checkpoints$", re.M)
CACHE = re.compile(
    r"^strata serve: decode expert cache hit rate: [\d.]+% \((\d+) hits / (\d+) lookups\)"
    r"(?:; (\d+) more read by the GPU over PCIe or from another GPU \([\d.]+% of all (\d+) routed\))?$", re.M)
KV = re.compile(r"^strata serve: KV streaming: ([\d.]+)% of (\d+) block reads hit VRAM, "
                r"([\d.]+) MiB read from RAM(.*)$", re.M)


def parse_metrics(text):
    prompts = list(PROMPT.finditer(text))
    caches = list(CACHE.finditer(text))
    if len(prompts) != 1 or len(caches) != 1 or prompts[0].end() > caches[0].start():
        raise ValueError("Expected exactly one completed request and decode cache record")
    ctx, reused, fresh, pre, generated, dec, accepted, offered = map(int, prompts[0].groups())
    hits, lookups, pcie, routed = map(int, caches[0].groups("0"))
    if (fresh + reused != ctx or min(fresh, pre, generated, dec, lookups) <= 0 or hits > lookups
            or accepted > offered or (pcie and routed != lookups + pcie)):
        raise ValueError("Invalid counters")
    kv = KV.findall(text)
    if len(kv) != 1 or kv[0][3]:
        raise ValueError("Missing or overflowing KV stream")
    hit, blocks, mib, _ = kv[0]
    return dict(kv_hit_pct_cumulative=float(hit), kv_blocks_cumulative=int(blocks),
                kv_ram_mib_cumulative=float(mib), context=ctx, reused=reused, fresh=fresh, prefill_ms=pre, generated=generated,
                decode_ms=dec, accepted=accepted, offered=offered, hits=hits, lookups=lookups,
                pcie=pcie, prefill_tps=1000 * fresh / pre, decode_tps=1000 * generated / dec,
                hit_pct=100 * hits / lookups, miss_incl_pcie_pct=100 * (1 - hits / (lookups + pcie)))


def configure(cfg, job):
    args = cfg["args"]
    for flag, value in [("--expert-cache", job["requested"]), ("--prefill", job["batch"])]:
        if args.count(flag) != 1:
            raise ValueError(f"Missing or duplicate {flag}")
        args[args.index(flag) + 1] = str(value)
    for flag, value in [("--max-context", "393216"), ("--kv", "int8"), ("--kv-resident", "20480")]:
        if args.count(flag) != 1 or args[args.index(flag) + 1] != value:
            raise ValueError(f"Unexpected {flag}")
    if (cfg["parallel"] != 1 or cfg["qwen4_mtp_mode"] != "on" or cfg["qwen4_mtp_spec"] != 3
            or not cfg["qwen4_mtp"] or "--no-kv-grow" not in args or "--no-prefill-borrow" not in args):
        raise ValueError("Expected Standard 384K single-slot MTP 3 preset")
    cfg["vram_elastic"] = True
    cfg["vram_segment_mib"] = 128
    cfg["args_written"] = args.copy()
    cfg["log"] = str(LOG)
    return cfg


def startup(text, job):
    match = re.search(r"strata generate: expert cache (\d+) slots, ([\d.]+) GiB of VRAM", text)
    kv = re.search(r"strata generate: KV streaming: (\d+) of (\d+) cells per QSA layer in VRAM, (.+)", text)
    if not match or not kv or kv.groups()[:2] != ("20480", "393216"):
        raise ValueError("Missing cache size or unexpected KV streaming geometry")
    launches = [line for line in text.splitlines() if "engine started:" in line]
    if len(launches) != 1:
        raise ValueError("Unexpected engine restart or missing launch")
    launch = launches[0]
    for flag, value in [("--expert-cache", job["requested"]), ("--prefill", job["batch"]), ("--spec", 3)]:
        if not re.search(rf"{flag} {value}(?: |$)", launch):
            raise ValueError(f"Engine did not apply {flag}")
    if "strata mtp: draft layer loaded" not in text:
        raise ValueError("MTP not loaded")
    return dict(slots=int(match[1]), cache_gib=float(match[2]), kv_resident=int(kv[1]),
                max_context=int(kv[2]), kv_host=kv[3])


def request(path, payload=None):
    headers = {"Authorization": "Bearer " + os.environ["STRATA_API_KEY"], "Content-Type": "application/json"}
    data = json.dumps(payload).encode() if payload is not None else None
    return urllib.request.urlopen(urllib.request.Request(BASE + path, data, headers), timeout=2 if payload is None else 3600)


def make_prompt(model, target, index, step):
    # Change the prefix on every fresh pass. Replay the same synthetic workload across cases.
    rand = random.Random(target * 1000 + index)
    header = f"실험 {step:03d}-{target}-{index}. 아래 서비스 측정치를 분석하세요.\n"
    task = "\n지연 시간 이상 탐지와 복구를 위한 Python 프로그램과 단위 테스트를 자세히 작성해 주세요."

    def lines(n):
        return [f"svc-{rand.randrange(100)} delay={rand.randrange(10000)} status={rand.choice([200, 404, 503])}\n"
                for _ in range(n)]

    def count(content):
        with request("/v1/messages/count_tokens", dict(model=model, max_tokens=512,
                     messages=[dict(role="user", content=content)])) as response:
            return json.load(response)["input_tokens"]

    # Leave a common prefix past the requested boundary before appending the follow-up.
    target += 128
    sample = lines(300)
    overhead = count(header + task)
    avg = (count(header + "".join(sample) + task) - overhead) / len(sample)
    n = max(1, round((target - overhead) / avg))
    records = sample + lines(max(0, n - len(sample)))
    text = header + "".join(records[:n]) + task
    actual = count(text)
    if abs(actual - target) > 48:
        n = max(1, round(n * (target - overhead) / (actual - overhead)))
        text = header + "".join((records + lines(max(0, n - len(records))))[:n]) + task
    return text


def measure(payload):
    start = LOG.stat().st_size
    begin = time.monotonic()
    first = None
    done = False
    with request("/v1/chat/completions", payload) as response:
        for line in response:
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                done = True
                break
            for choice in json.loads(data).get("choices", []):
                delta = choice.get("delta", {})
                if first is None and any(delta.get(k) for k in ("content", "reasoning_content", "reasoning")):
                    first = time.monotonic()
    if not done or first is None:
        raise RuntimeError("Incomplete stream or empty response")
    for attempt in range(50):
        with LOG.open("rb") as stream:
            stream.seek(start)
            text = stream.read().decode(errors="replace")
        if "engine started:" in text:
            raise RuntimeError("Unexpected engine restart")
        if KV.search(text):
            return dict(ttft_ms=(first - begin) * 1000, **parse_metrics(text))
        time.sleep(0.1)
    raise RuntimeError("No decode metrics")


def kv_delta(previous, current):
    # A restore can clear the CUDA map counters. Increases cannot prove continuity either.
    if previous is None:
        return dict(kv_status="initial", kv_ram_mib_estimate=current["kv_ram_mib_cumulative"])
    blocks = current["kv_blocks_cumulative"] - previous["kv_blocks_cumulative"]
    mib = round(current["kv_ram_mib_cumulative"] - previous["kv_ram_mib_cumulative"], 1)
    if blocks < 0 or mib < 0:
        return dict(kv_status="decreased", kv_ram_mib_estimate=None)
    return dict(kv_status="assumed_continuous", kv_ram_mib_estimate=mib)


def resize(reserve):
    try:
        with request("/v1/vram", {"reserve_mib": reserve}) as response:
            state = json.load(response)
    except urllib.error.HTTPError as error:
        detail = error.read(512).decode(errors="replace")
        raise RuntimeError(f"Isolated /v1/vram HTTP {error.code}: {detail}") from error
    keys = ("expert_slots", "expert_cache_mib", "prompt_chunk", "vram_free_mib", "reserve_mib")
    if state.get("status") != "ok" or any(type(state.get(k)) is not int for k in keys):
        raise RuntimeError("Invalid Strata VRAM reply")
    if not (0 < state["expert_slots"] <= 10240 and state["expert_cache_mib"] > 0
            and state["vram_free_mib"] >= 0 and state["prompt_chunk"] > 0):
        raise RuntimeError("Invalid Strata cache geometry")
    return dict(slots=state["expert_slots"], cache_gib=state["expert_cache_mib"] / 1024,
                reserve_mib=state["reserve_mib"], free_mib=state["vram_free_mib"],
                actual_batch=state["prompt_chunk"])


def capacities(levels):
    # A reserve is an absolute free-memory target. Recompute from the last measured state.
    current = resize(None)
    yield "auto", dict(current, resize_status="baseline")
    for label in levels[1:]:
        target = int(label)
        before = current["slots"]
        if target < before:
            release = current["cache_gib"] * 1024 * (1 - target / current["slots"])
            current = resize(current["free_mib"] + round(release))
        status = "unchanged" if current["slots"] >= before else "reduced"
        yield label, dict(current, resize_status=status)


def classify(target, phase, metrics):
    if abs(metrics["context"] - target) > max(700, target * 0.05):
        return "length_mismatch"
    if phase == "fresh" and metrics["reused"] > 0.1 * target:
        return "unexpected_reuse"
    if phase == "reuse" and metrics["reused"] < 0.8 * target:
        return "reuse_miss"
    return "ok"


def collect(job, model):
    info = startup(LOG.read_text(errors="replace"), job)
    previous = None
    for step, (label, state) in enumerate(capacities(job["levels"])):
        info.update(state)
        print(f'prefill={job["batch"]} requested={label} actual={state}', file=sys.stderr, flush=True)
        for target in job["targets"]:
            for index in range(job["repeats"]):
                prompt = make_prompt(model, target, index, step)
                for phase, extra in [("fresh", ""), ("reuse", "\n추가 요구사항으로 실패 시 재시도도 구현해 주세요." * 16)]:
                    payload = dict(model=model, messages=[dict(role="user", content=prompt + extra)],
                                   max_tokens=job["max_tokens"], seed=42, temperature=0, stream=True)
                    metrics = measure(payload)
                    metrics.update(kv_delta(previous, metrics))
                    previous = metrics
                    yield dict(requested=label, batch=job["batch"], target=target, phase=phase,
                               repeat=index + 1, sample_status=classify(target, phase, metrics),
                               **info, **metrics)


def main(job):
    cfg = configure(json.loads(Path("/base.json").read_text()), job)
    path = Path("/tmp/benchmark.json")
    path.write_text(json.dumps(cfg))
    os.environ.update(STRATA_API_KEY=secrets.token_hex(32), STRATA_Q4LP_DIR="/data/q4lp/standard")
    server = subprocess.Popen([sys.executable, "-u", "serve/server.py", "--engine", "strata", "--offline",
                               "--config", str(path), "--host", "127.0.0.1", "--port", "8080"],
                              stdout=sys.stderr)
    try:
        for _ in range(600):
            if server.poll() is not None:
                raise RuntimeError("Strata startup failed")
            try:
                with request("/health") as response:
                    if json.load(response).get("loaded"):
                        break
            except OSError:
                pass
            time.sleep(1)
        else:
            raise RuntimeError("Strata not ready")
        for row in collect(job, cfg["model_name"]):
            print(json.dumps(row), flush=True)
    finally:
        if server.poll() is None:
            server.terminate()
        server.wait()


if __name__ == "__main__":
    main(json.loads(sys.argv[1]))
