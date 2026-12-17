"""Manual VM measurement. Only the current model, never request a different one."""
import argparse
import json
from pathlib import Path
from statistics import median
from urllib.request import Request, build_opener, ProxyHandler

BASE = "http://127.0.0.1:8093"
PROFILES = json.loads(Path(__file__).with_name("preset.json").read_text())["models"]


def request(path, data=None):
    key = Path("/etc/gnuvil-ai/polystrata/api-key").read_text().strip()
    req = Request(BASE + path, data=json.dumps(data).encode() if data else None,
                  headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
    with build_opener(ProxyHandler({})).open(req, timeout=7200) as response:
        return json.load(response)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("profile", choices=PROFILES)
    parser.add_argument("--context", type=int, choices=[131072, 262144])
    args = parser.parse_args()
    name = PROFILES[args.profile]["id"]
    context = args.context
    repeats = context - 1024 if context else (19000 if args.profile != "gemma" else 0)
    budget = 128 if context else 2048
    speeds = []
    for i in range(1 if context else 4):
        doc = request("/api/models")
        row = next(m for m in doc["models"] if m["id"] == name)
        if (doc["current"] != name or doc["active"] or doc["switching"] or row["status"] != "loaded"
                or (context and row["context"] < context)):
            raise SystemExit("Select the requested model and context on an idle, exclusive lease first")
        prompt = " a" * repeats + "\nList the integers from 1 to 3000, one per line. Do not skip any."
        body = {"model": name, "messages": [{"role": "user", "content": prompt}],
                "temperature": 0, "max_tokens": budget, "stream": False}
        result = request("/v1/chat/completions", body)
        usage, times = result["usage"], result["timings"]
        print(json.dumps(dict(model=name, run=i, usage=usage, timings=times)), flush=True)
        if (result["model"] != name or usage["completion_tokens"] < budget // 2
                or not times["predicted_per_second"] or not result["choices"]):
            raise SystemExit("Invalid or insufficient sample")
        if context and not context - 2048 <= usage["prompt_tokens"] < context:
            raise SystemExit("Prompt did not reach the requested context window")
        if i:
            speeds.append(times["predicted_per_second"])
    if speeds:
        baseline = 102 if args.profile == "gemma" else 110
        print(json.dumps(dict(profile=args.profile, median_tps=median(speeds), reference=baseline,
                              delta_percent=round(100 * (median(speeds) / baseline - 1), 2))))
        if median(speeds) < baseline:
            raise SystemExit("Below reference; compare identical workloads before rollout")


if __name__ == "__main__":
    main()
