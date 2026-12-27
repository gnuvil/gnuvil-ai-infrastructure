"""Resolve first-party web routes from the trusted deployment checkout only."""
import re
from pathlib import Path

import yaml


def official_routes(project_root, domain):
    root = Path(project_root)
    services = yaml.safe_load((root / "configs/portal.yaml").read_text())["services"]
    routes = {}
    ports = set()
    # Compatibility for sites with host-keyed token files and pre-transition catalogs.
    legacy = {
        "comfyui": "comfyui.gnuvil.org", "studio": "ai-studio.gnuvil.org",
        "bitda": "bitda.gnuvil.org",
        "live2d": "live2d.gnuvil.org",
    }
    for name, service in services.items():
        if name in {"llamacpp", "strata", "polystrata"}:
            continue
        host = f"{name}.{domain}"
        if not (service.get("url") == f"https://{host}"
                or (name in legacy and service.get("url") == f"https://{legacy[name]}")
                or (name == "comfyui" and service.get("url") is None)):
            continue
        if not re.fullmatch(r"[a-z][a-z0-9-]{0,47}", name) or name in {
            "auth", "default", "include", "hostnames", "volatile",
        }:
            raise ValueError(f"Invalid official service ID: {name}")
        cpu = (service.get("cpu_service") or {}).get("service") == name
        gpu = service.get("gpu_service") == ("comfyui" if name == "studio" else name)
        if cpu == gpu or (cpu and "gpu_service" in service) or (gpu and "cpu_service" in service):
            raise ValueError(f"Ambiguous service policy: {name}")
        compose = root / "services" / name / "compose.yaml"
        entry = yaml.safe_load(compose.read_text())["services"][name]
        bindings = [str(p) for p in entry["ports"] if str(p).startswith("127.0.0.1:")]
        match = re.fullmatch(r"127\.0\.0\.1:([1-9][0-9]{3,4}):[0-9]+(?:/tcp)?", bindings[0]) if len(bindings) == 1 else None
        if not match:
            raise ValueError(f"Expected one loopback HTTP binding: {name}")
        port = int(match[1])
        if port in ports or port in (8080, 8092, 9009) or not 1024 <= port <= 65535:
            raise ValueError(f"Reserved or duplicate binding: {name}")
        ports.add(port)
        routes[name] = dict(port=port, identity=legacy.get(name, host), gpu=gpu)
    return routes


class FilterModule:
    def filters(self):
        return {"official_routes": official_routes}
