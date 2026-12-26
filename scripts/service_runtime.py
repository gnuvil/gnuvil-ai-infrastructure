"""Health and cooperative shutdown protocol shared by CLI and controller.

A probe must atomically block new work before acknowledging POST /drain.
No probe means work state is unknown and web shutdown is refused.
"""

import http.client
import json
import socket
import urllib.request


class ControlRefused(RuntimeError):
    """A safety restriction, rather than a service execution failure."""


class TakedownRefused(Exception):
    """An administrator's takedown stopped short; the message says what to choose next."""


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise RuntimeError("Lifecycle probe redirects are forbidden")


PROBE_HTTP = urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect())
# A service that is loading a model can answer its lifecycle socket slowly; three seconds
# turned fresh ComfyUI leases into recovery cases on the V100 host (2026-12-06).
PROBE_TIMEOUT = 10


class UnixHTTPConnection(http.client.HTTPConnection):
    def __init__(self, path):
        super().__init__("localhost", timeout=PROBE_TIMEOUT)
        self.path = path

    def connect(self):
        self.sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.sock.settimeout(self.timeout)
        self.sock.connect(self.path)


def probe(spec, action="state", *, min_idle_seconds=None, hold=False):
    if not (spec.get("probe_url") or spec.get("probe_socket")):
        raise ControlRefused("작업 상태와 안전한 종료 방법이 등록되지 않았습니다. 운영자에게 문의하세요.")
    if type(hold) is not bool or (hold and (action != "drain" or min_idle_seconds is not None)):
        raise ValueError("held drain requires a drain request without an idle threshold")
    request_body = {"hold": True} if hold else ({} if min_idle_seconds is None else {"min_idle_seconds": min_idle_seconds})
    body = None if action == "state" else json.dumps(request_body).encode()
    method = "GET" if action == "state" else "POST"
    headers = {"Content-Type": "application/json"}
    if spec.get("probe_socket"):
        connection = UnixHTTPConnection(spec["probe_socket"])
        try:
            connection.request(method, f"/{action}", body, headers)
            with connection.getresponse() as response:
                if response.status != 200:
                    raise ControlRefused("서비스의 작업 상태를 확인할 수 없습니다.")
                payload = response.read(4097)
        except (OSError, http.client.HTTPException) as error:
            raise ControlRefused("서비스의 작업 상태를 확인할 수 없습니다.") from error
        finally:
            connection.close()
    else:
        request = urllib.request.Request(f"{spec['probe_url']}/{action}", body, headers, method=method)
        with PROBE_HTTP.open(request, timeout=PROBE_TIMEOUT) as response:
            payload = response.read(4097)
    if len(payload) > 4096:
        raise RuntimeError("Lifecycle probe response is too large")
    state = json.loads(payload)
    if not isinstance(state, dict) or any(type(state.get(k)) is not bool for k in ("ready", "busy", "drained")):
        raise RuntimeError("Lifecycle probe returned an invalid state")
    return state


def idle_for(state, seconds):
    idle_seconds = state.get("idle_seconds")
    return type(idle_seconds) is int and idle_seconds >= seconds


def validated_activity(value):
    if not isinstance(value, dict) or set(value) - {"active_users", "unknown_running", "unknown_queued",
                                                    "unknown_active_requests", "backend_unattributed_busy",
                                                    "work_count", "work_idle_seconds"}:
        raise ValueError("Invalid activity")
    users = value.get("active_users")
    if not isinstance(users, list) or len(users) > 8:
        raise ValueError("Invalid activity users")
    seen = set()
    for user in users:
        if not isinstance(user, dict) or set(user) - {"uid", "name", "running", "queued", "active_requests",
                                                        "oldest_submitted_at", "oldest_started_at"}:
            raise ValueError("Invalid activity user")
        uid, name = user.get("uid"), user.get("name")
        if (not isinstance(uid, str) or not 1 <= len(uid) <= 80 or uid in seen
                or not isinstance(name, str) or not 1 <= len(name) <= 48
                or any(ord(c) < 32 or 127 <= ord(c) <= 159 for c in uid + name)):
            raise ValueError("Invalid activity identity")
        seen.add(uid)
        for field in ("running", "queued", "active_requests", "oldest_submitted_at", "oldest_started_at"):
            if field in user and (type(user[field]) is not int or not 0 <= user[field] <= 2**53):
                raise ValueError("Invalid activity count")
    for field in ("unknown_running", "unknown_queued", "unknown_active_requests"):
        if field in value and (type(value[field]) is not int or not 0 <= value[field] <= 2**31):
            raise ValueError("Invalid unknown activity count")
    if "work_count" in value and (type(value["work_count"]) is not int or not 0 <= value["work_count"] <= 2**53):
        raise ValueError("Invalid work count")
    if ("work_idle_seconds" in value and value["work_idle_seconds"] is not None
            and (type(value["work_idle_seconds"]) is not int or not 0 <= value["work_idle_seconds"] <= 2**31)):
        raise ValueError("Invalid work idle duration")
    if "backend_unattributed_busy" in value and type(value["backend_unattributed_busy"]) is not bool:
        raise ValueError("Invalid backend activity")
    return value


def lifecycle_probes(spec):
    # Close companion admission first, before draining the service it submits to.
    return [{"probe_socket": path} for path in spec.get("companion_probe_sockets", [])] + [spec]


def drain_services(specs, *, min_idle_seconds=None):
    """All-or-nothing preparation. Resume even a failed probe: its POST may have arrived."""
    attempted = []
    try:
        for spec in (probe_spec for group in specs for probe_spec in lifecycle_probes(group)):
            attempted.append(spec)
            if min_idle_seconds is None:
                state = probe(spec, "drain")
            else:
                state = probe(spec, "drain", min_idle_seconds=min_idle_seconds)
            if state["busy"] or not state["drained"] or not state["ready"]:
                raise ControlRefused("진행 중인 작업이 있거나 신규 작업 차단을 확인할 수 없어 종료하지 않았습니다.")
            if min_idle_seconds is not None and not idle_for(state, min_idle_seconds):
                raise ControlRefused("유휴 시간이 기준에 도달했는지 확인할 수 없어 종료하지 않았습니다.")
    except Exception as error:
        for spec in attempted:
            try:
                probe(spec, "resume")
            except Exception:
                pass  # Remain drained on uncertainty; never force a restart/termination.
        if min_idle_seconds is not None and not isinstance(error, ControlRefused):
            raise ControlRefused("유휴 상태를 다시 확인할 수 없어 자동 종료하지 않았습니다.") from error
        raise


def hold_drain_services(specs):
    """Close admission even while busy; never reopen it after an error.

    Returns True only if every service confirms that admission is blocked and
    no work remains. Returns False while any confirmed-drained service is busy.
    Unavailable or incompatible adapters raise ControlRefused.
    """
    if not specs:
        raise ControlRefused("종료할 서비스를 확인할 수 없습니다.")
    busy = False
    for spec in specs:
        try:
            state = probe(spec, "drain", hold=True)
        except Exception as error:
            raise ControlRefused("신규 작업 차단을 확인할 수 없습니다. 운영자 확인이 필요합니다.") from error
        if not state["ready"] or not state["drained"]:
            raise ControlRefused("신규 작업 차단을 확인할 수 없습니다. 운영자 확인이 필요합니다.")
        busy = busy or state["busy"]
    return not busy


def http_ready(spec):
    if not spec.get("ready_url"):
        return False
    try:
        with PROBE_HTTP.open(spec["ready_url"], timeout=3) as response:
            return response.status == 200
    except Exception:
        return False


def container_state(run, docker, project, spec, container_ids):
    containers = []
    primary_ids = []
    for target in spec["targets"]:
        ids = container_ids(project, target, running=False)
        if not ids:
            containers.append({"Status": "absent"})
        else:
            for container in ids:
                rows = json.loads(run((*docker, "inspect", "--format", "{{json .State}}", container)))
                containers.append(rows)
                if target == spec["targets"][0] and rows.get("Status") == "running":
                    primary_ids.append((container, rows.get("StartedAt")))
    if all(c["Status"] in {"absent", "exited", "dead", "created"} for c in containers):
        if any(c.get("ExitCode", 0) != 0 or c["Status"] == "dead" for c in containers):
            return {"state": "error", "reason": "컨테이너가 비정상 종료되었습니다. 운영자에게 문의하세요.", "can_stop": False}
        return {"state": "stopped", "reason": "", "can_stop": False}
    if spec["mode"] == "job":
        return {"state": "busy", "reason": "일회성 작업이 실행 중입니다. 완료될 때까지 기다려 주세요.", "can_stop": False}
    if any(c.get("Health", {}).get("Status") == "unhealthy" for c in containers):
        return {"state": "error", "reason": "서비스 Health Check에 실패했습니다.", "can_stop": False}
    running = all(c["Status"] == "running" for c in containers)
    healthy = all(c.get("Health", {}).get("Status") == "healthy" for c in containers)
    if not running or not (healthy or http_ready(spec)):
        return {"state": "starting", "reason": "모든 컨테이너의 Health Check 통과를 기다리고 있습니다.", "can_stop": False}
    try:
        work_items = [probe(item) for item in lifecycle_probes(spec)]
        work = {"ready": all(item["ready"] for item in work_items),
                "busy": any(item["busy"] for item in work_items),
                "drained": any(item["drained"] for item in work_items)}
        if all(idle_for(item, 0) for item in work_items):
            work["idle_seconds"] = min(item["idle_seconds"] for item in work_items)
    except Exception:
        return {"state": "ready", "reason": "접속은 가능하지만 작업 상태를 확인할 수 없어 웹 종료·전환이 제한됩니다.", "can_stop": False}
    if not work["ready"]:
        return {"state": "starting", "reason": "서비스 준비를 기다리고 있습니다.", "can_stop": False}
    state = {"state": "busy" if work["busy"] else "ready",
             "reason": "진행 중인 작업이 있습니다." if work["busy"] else ("신규 작업이 차단되어 있습니다. 운영자 확인이 필요합니다." if work["drained"] else ""),
             "can_stop": not work["busy"]}
    if len(primary_ids) == 1:
        state["_instance_id"], state["_instance_started_at"] = primary_ids[0]
    if "activity" in work_items[-1]:
        try:
            state["activity"] = validated_activity(work_items[-1]["activity"])
        except ValueError:
            state["activity_error"] = True
    companion_activities = {}
    for path, companion in zip(spec.get("companion_probe_sockets", []), work_items[:-1]):
        if "activity" in companion:
            try:
                companion_activities[path.split("/")[2].removeprefix("gnuvil-")] = validated_activity(companion["activity"])
            except ValueError:
                state["activity_error"] = True
    if companion_activities:
        state["_companion_activities"] = companion_activities
    if not work["busy"] and not work["drained"] and idle_for(work, 0):
        state["idle_seconds"] = work["idle_seconds"]
    return state
