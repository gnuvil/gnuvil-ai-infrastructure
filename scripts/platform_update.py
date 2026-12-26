"""Fixed-action update mailbox and the Ansible-installed host worker."""
import argparse
from contextlib import closing, contextmanager
from datetime import datetime, timedelta, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import socket
import sqlite3
import stat
import subprocess
import tempfile
import time
import urllib.request

UPSTREAM = "https://github.com/gnuvil/gnuvil-ai-infrastructure.git"
CONTROLLER = "gnuvil-ai-controller.service"
DISCORD = "gnuvil-ai-discord-bot.service"
SHA = re.compile(r"[0-9a-f]{40}")
WINDOW = timedelta(minutes=25)
GPU_LOCK = Path("/run/gnuvil-ai-gpu.lock")
ACTIVE = ("starting", "ready", "draining", "stopping", "blocked", "recovery_required")
BUSY = {"pending", "running"}


class UpdateRefused(ValueError):
    pass


def needs_idle_gpu(plan):
    # Older status records may not have a plan. Keep their conservative guard.
    return plan.get("controller") is not False or plan.get("migration") is not False


def require_idle_window(impact):
    if impact["active"] or impact["near"]:
        raise UpdateRefused("활성 GPU 사용권이 있거나 25분 이내에 예약이 시작됩니다.")


def utc_stamp():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


class Mailbox:
    def __init__(self, directory):
        self.directory = Path(directory)
        info = self.directory.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077:
            raise UpdateRefused("업데이트 상태 디렉터리를 보호해야 합니다.")

    @contextmanager
    def lock(self, name="state.lock", *, nonblocking=False):
        with (self.directory / name).open("a") as fd:
            fcntl.flock(fd, fcntl.LOCK_EX | (fcntl.LOCK_NB if nonblocking else 0))
            yield

    def read(self):
        try:
            return json.loads((self.directory / "status.json").read_text())
        except FileNotFoundError:
            return {}

    def save(self, data):
        path = self.directory / "status.tmp"
        with path.open("w") as stream:
            json.dump(data, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        path.replace(self.directory / "status.json")
        fd = os.open(self.directory, os.O_DIRECTORY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)

    @contextmanager
    def reservation_admission(self):
        with self.lock():
            job = self.read().get("job", {})
            if (job.get("status") in BUSY and job.get("operation") in {"apply", "rollback"}
                    and job.get("needs_idle_gpu", True)):
                raise UpdateRefused("플랫폼 업데이트가 끝난 뒤 예약을 다시 요청하세요.")
            yield

    def submit(self, operation, actor, expected=None, *, gpu_check=None):
        with self.lock():
            data = self.read()
            if data.get("job", {}).get("status") in BUSY:
                raise UpdateRefused("이미 업데이트 작업을 처리 중입니다.")
            source = target = None
            plan = {}
            if operation == "apply":
                check = data.get("check", {})
                if not check.get("applicable") or expected != check.get("target"):
                    raise UpdateRefused("적용 가능한 최신 버전을 다시 확인하세요.")
                source, target = check["current"], check["target"]
                plan = check.get("plan", {})
            elif operation == "rollback":
                previous = data.get("rollback", {})
                if not previous.get("available") or expected != previous.get("target"):
                    raise UpdateRefused("롤백 가능한 이전 버전이 없습니다.")
                source, target = previous["current"], previous["target"]
                plan = previous.get("plan", {})
            elif operation != "check":
                raise UpdateRefused("허용되지 않은 업데이트 요청입니다.")
            if operation != "check" and not all(isinstance(sha, str) and SHA.fullmatch(sha) for sha in (source, target)):
                raise UpdateRefused("업데이트 커밋을 확인하세요.")
            gpu_guard = operation != "check" and needs_idle_gpu(plan)
            if gpu_guard and gpu_check is not None:
                require_idle_window(gpu_check())
            data["job"] = {"operation": operation, "actor": actor, "source": source, "target": target,
                           "needs_idle_gpu": gpu_guard, "status": "pending", "phase": "실행기 대기", "requested_at": utc_stamp(), "log": []}
            self.save(data)

    def begin(self):
        with self.lock():
            data = self.read()
            job = data.get("job", {})
            if job.get("status") == "running":
                job.update(status="failed", phase="실행기 중단", finished_at=utc_stamp(),
                           error="실행기가 중단되었습니다. 호스트 로그와 배포 상태를 확인하세요.")
                if job["operation"] != "check":
                    data["last"] = job
                    data.pop("rollback", None)
                else:
                    data.pop("check", None)
                self.save(data)
                return None
            if job.get("status") != "pending":
                return None
            job.update(status="running", started_at=utc_stamp())
            if job["operation"] == "check":
                data.pop("check", None)
            self.save(data)
            return data


def changes_for(paths):
    portal, build, controller, discord, migration = False, False, False, False, False
    for path in paths:
        if (path.startswith(("docs/", "tests/", ".github/", "services/portal/ui/")) or path in {"README.md", "AGENTS.md"}):
            continue
        if path in {".dockerignore", "services/portal/Dockerfile", "services/portal/uv.lock", "services/portal/pyproject.toml"}:
            portal = build = True
        elif path.startswith(("services/portal/templates/", "services/portal/static/")) or path in {
            "services/portal/app.py", "scripts/platform_ui.py", "configs/portal.yaml"
        }:
            portal = True
            build |= path != "configs/portal.yaml"
            controller |= path == "configs/portal.yaml"
        elif path.startswith("scripts/") and path.endswith(".py") and path not in {
            "scripts/platform_update.py", "scripts/portal-access.py", "scripts/check-controller-files.py",
        }:
            module = Path(path).stem
            discord |= module.startswith(("discord_", "platform_discord")) or module in {
                "discord-bot", "platform_identity_lookup", "platform_state", "service_config"}
            controller |= module not in {"discord-bot", "discord_interactions", "discord_outbox",
                                         "discord_bot_client", "discord_messages", "discord_http",
                                         "validate", "platform-preflight", "strata_ui", "llm_api"}
            bundled = module in {"platform_state", "service_config", "platform_auth", "identity",
                                 "strata_ui", "llm_api"}
            portal |= bundled
            build |= bundled
            migration |= path == "scripts/platform_state.py"
        elif path == "configs/platform-policy.yaml":
            controller = portal = build = discord = True
        else:
            raise UpdateRefused("호스트 구성, GPU 서비스 또는 실행기 변경이 포함되어 운영자 배포가 필요합니다.")
    return {"portal": portal, "build": build, "controller": controller,
            "discord": discord, "migration": migration}


def gpu_impact(db):
    columns = {row[1] for row in db.execute("PRAGMA table_info(leases)")}
    active = db.execute(f"SELECT status FROM leases WHERE status IN ({','.join('?' for _ in ACTIVE)})", ACTIVE).fetchone()
    upcoming = (db.execute("""SELECT min(scheduled_at) FROM leases WHERE status='queued'
                             AND scheduled_at IS NOT NULL""").fetchone()[0]
                if "scheduled_at" in columns else None)
    blocked = upcoming and datetime.fromisoformat(upcoming) <= datetime.now(timezone.utc) + WINDOW
    return {"active": active[0] if active else None, "upcoming": upcoming, "near": bool(blocked)}


class Worker:
    def __init__(self, root, database, mailbox):
        self.root, self.database, self.mailbox = root, database, mailbox
        self.env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "LANG": "C.UTF-8",
                    "COMPOSE_DISABLE_ENV_FILE": "1", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
                    "GIT_TERMINAL_PROMPT": "0", "PYTHONDONTWRITEBYTECODE": "1"}
        gpu_service_root = os.environ.get("GNUVIL_GPU_SERVICE_ROOT")
        if gpu_service_root:
            service_dir = Path(gpu_service_root)
            if not service_dir.is_absolute() or service_dir.name != "services" or service_dir.resolve() != service_dir:
                raise UpdateRefused("운영 GPU 서비스 디렉터리의 경로를 확인하세요.")
            self.env["GNUVIL_GPU_SERVICE_ROOT"] = gpu_service_root
        self.data = None

    def phase(self, label):
        job = self.data["job"]
        job["phase"] = label
        job["log"].append({"at": utc_stamp(), "message": label})
        self.mailbox.save(self.data)
        print(label, flush=True)

    def run(self, *argv, cwd=None, timeout=30, log=False):
        # Detailed tool output stays in the root-visible journal. The portal
        # renders only fixed stage labels and safe diagnostics.
        return subprocess.run(argv, cwd=cwd or self.root, env=self.env, check=True, timeout=timeout,
                              text=True, umask=0o022, stdout=None if log else subprocess.PIPE,
                              stderr=None if log else subprocess.PIPE).stdout

    def git(self, *args, raw=False, **kwargs):
        result = self.run("/usr/bin/git", "-c", "core.hooksPath=/dev/null", "-c", "http.followRedirects=false",
                        "-c", "protocol.allow=never", "-c", "protocol.https.allow=always", *args, **kwargs)
        return result if raw else result.strip()

    def local_head(self):
        head = self.git("rev-parse", "--verify", "HEAD")
        if not SHA.fullmatch(head):
            raise UpdateRefused("배포된 Git 커밋을 확인할 수 없습니다.")
        return head

    def compare(self, current, target):
        return self.git("diff", "--name-only", "--no-renames", "-z", current, target, "--", raw=True).split("\0") if current != target else []

    def changed_local_inputs(self, paths):
        # Ansible may manage portal.yaml, and operators enable the GPU in platform-policy.yaml.
        # Git preserves these files only when the target keeps their committed versions.
        local = set(self.git("diff", "--name-only", "--no-renames", "-z", "HEAD", "--", raw=True).split("\0")) - {""}
        staged = self.git("diff", "--cached", "--name-only", "HEAD", "--")
        return bool(staged or local - {"configs/portal.yaml", "configs/platform-policy.yaml"}
                    or local.intersection(paths))

    def check(self):
        self.phase("GitHub main 가져오기")
        self.git("fetch", "--no-tags", "--no-recurse-submodules", UPSTREAM, "refs/heads/main", timeout=90, log=False)
        current, target = self.local_head(), self.git("rev-parse", "--verify", "FETCH_HEAD^{commit}")
        if not SHA.fullmatch(target):
            raise UpdateRefused("GitHub main 커밋을 확인할 수 없습니다.")
        ahead, behind = map(int, self.git("rev-list", "--left-right", "--count", f"{current}...{target}").split())
        paths = [path for path in self.compare(current, target) if path]
        reason = ""
        if self.changed_local_inputs(paths):
            reason = "배포 체크아웃에 로컬 변경이 있습니다."
        elif ahead:
            reason = "배포 커밋이 GitHub main의 조상이 아닙니다. 운영자 확인이 필요합니다."
        try:
            plan = changes_for(paths)
        except UpdateRefused as exc:
            plan = {}
            reason = reason or str(exc)
        fmt = "%H%x09%cs%x09%s"
        commits = []
        for line in self.git("log", "-10", f"--format={fmt}", f"{current}..{target}").splitlines():
            fields = line.split("\t", 2)
            if len(fields) == 3 and SHA.fullmatch(fields[0]):
                commits.append({"sha": fields[0], "date": fields[1], "subject": fields[2][:180]})
        self.data["check"] = {"current": current, "target": target, "checked_at": utc_stamp(),
                              "ahead": ahead, "behind": behind, "commits": commits, "changed": paths[:25],
                              "changed_count": len(paths), "applicable": bool(behind and not reason),
                              "reason": reason, "plan": plan}

    def protected(self):
        # The clone itself, Git metadata and root-operated Makefile are trusted
        # host inputs. Do not follow a linked .git directory or symlink.
        for path in [self.root, *self.root.parents, self.root / "Makefile", self.root / ".git",
                     *(self.root / ".git").rglob("*")]:
            info = path.lstat()
            if (not (stat.S_ISREG(info.st_mode) or stat.S_ISDIR(info.st_mode))
                    or info.st_uid != 0 or info.st_mode & 0o022):
                raise UpdateRefused("root 소유의 보호된 일반 Git 체크아웃이 필요합니다.")
        if not (self.root / ".git").is_dir() or (self.root / ".git/objects/info/alternates").exists():
            raise UpdateRefused("독립 Git 클론이 필요합니다.")
        self.run("/usr/bin/python3", "-I", str(self.root / "scripts/check-controller-files.py"), str(self.root))

        if service_dir := self.env.get("GNUVIL_GPU_SERVICE_ROOT"):
            self.run("/usr/bin/python3", "-I", str(self.root / "scripts/check-controller-files.py"),
                     str(Path(service_dir).parent))

    def database_connection(self):
        return closing(sqlite3.connect(self.database.as_uri() + "?mode=rw", uri=True, timeout=5))

    def check_gpu(self):
        with self.database_connection() as db:
            impact = gpu_impact(db)
        require_idle_window(impact)
        probe = """import runpy, sys
sys.path.insert(0, 'scripts')
from platform_gpu_runtime import GpuDockerRuntime
from platform_state import validate_policy
from service_config import load_yaml
from types import SimpleNamespace
gpu = SimpleNamespace(**runpy.run_path('scripts/gpu-switch.py'))
runtime = GpuDockerRuntime(validate_policy(load_yaml('configs/platform-policy.yaml')), None, None, gpu, gpu.read_policy())
sys.exit(0 if runtime.gpu_idle() is True else 1)
"""
        try:
            self.run("/usr/bin/python3", "-c", probe, timeout=45)
        except (subprocess.SubprocessError, OSError) as exc:
            raise UpdateRefused("GPU 또는 컨테이너 유휴 상태를 확인할 수 없습니다.") from exc

    def migrate(self, checkout, database):
        migration = """import sys
sys.path.insert(0, 'scripts')
from platform_state import Store
from service_config import load_yaml
Store(sys.argv[1], load_yaml('configs/platform-policy.yaml'))
"""
        self.run("/usr/bin/python3", "-c", migration, str(database), cwd=checkout, log=True)

    def active(self, service):
        try:
            return self.run("/usr/bin/systemctl", "is-active", service).strip() == "active"
        except subprocess.CalledProcessError as exc:
            if exc.returncode in {3, 4}:
                return False
            raise

    def healthy(self, plan):
        self.phase("업데이트 후 상태 확인")
        if plan["controller"]:
            for attempt in range(8):
                try:
                    with socket.socket(socket.AF_UNIX) as client:
                        client.settimeout(5)
                        client.connect("/run/gnuvil-ai/controller.sock")
                        client.sendall(b'{"action":"snapshot"}\n')
                        with client.makefile("rb") as response:
                            if json.loads(response.readline(262144)).get("ok") and self.active(CONTROLLER):
                                break
                except (OSError, ValueError):
                    pass
                time.sleep(2)
            else:
                raise UpdateRefused("Controller 상태 응답을 확인할 수 없습니다.")
        if plan["portal"]:
            for attempt in range(20):
                try:
                    with urllib.request.urlopen("http://127.0.0.1:8080/healthz", timeout=2) as response:
                        if response.status == 200:
                            break
                except OSError:
                    pass
                time.sleep(2)
            else:
                raise UpdateRefused("포털 healthz가 응답하지 않습니다.")
        if plan["discord"] and not self.active(DISCORD):
            raise UpdateRefused("Discord 알림 서비스가 시작되지 않았습니다.")

    def build_portal(self, checkout):
        self.phase("포털 이미지 빌드")
        try:
            self.run("/usr/bin/make", "portal-build", cwd=checkout, timeout=480, log=True)
        except (OSError, subprocess.SubprocessError) as exc:
            raise UpdateRefused("포털 이미지 빌드에 실패했습니다. 업데이트 실행기 journal의 Docker 로그를 확인하세요.") from exc

    def activate(self, plan):
        if plan["controller"]:
            self.phase("Controller 재시작")
            self.run("/usr/bin/systemctl", "restart", CONTROLLER, timeout=60, log=True)
        if plan["discord"]:
            self.phase("Discord 알림 서비스 재시작")
            self.run("/usr/bin/systemctl", "restart", DISCORD, timeout=60, log=True)
        if plan["portal"]:
            self.phase("포털 컨테이너 재생성")
            self.run("/usr/bin/make", "portal-up", "PORTAL_UP_OPTIONS=--force-recreate", timeout=90, log=True)
        self.healthy(plan)

    def deploy(self, job):
        source, target = job["source"], job["target"]
        if not all(isinstance(sha, str) and SHA.fullmatch(sha) for sha in (source, target)):
            raise UpdateRefused("업데이트 커밋을 확인하세요.")
        paths = [path for path in self.compare(source, target) if path]
        if self.local_head() != source or self.changed_local_inputs(paths):
            raise UpdateRefused("배포 버전 또는 로컬 변경을 확인한 뒤 다시 요청하세요.")
        if job["operation"] == "apply":
            remote = self.git("ls-remote", "--exit-code", UPSTREAM, "refs/heads/main", timeout=45)
            if remote != f"{target}\trefs/heads/main":
                raise UpdateRefused("GitHub main이 변경되었습니다. 다시 확인하세요.")
            self.git("merge-base", "--is-ancestor", source, target)
        else:
            self.git("merge-base", "--is-ancestor", target, source)
        plan = changes_for(paths)
        if job["operation"] == "rollback" and plan["migration"]:
            raise UpdateRefused("데이터베이스 코드가 변경되어 웹 롤백을 지원하지 않습니다.")

        job["needs_idle_gpu"] = needs_idle_gpu(plan)
        self.phase("대상 커밋 및 Compose 사전 검증")
        # The deployment parent already passed the root ownership check.
        # Persistent data directories can legitimately have other owners.
        with tempfile.TemporaryDirectory(dir=self.root.parent, prefix=".gnuvil-verify-") as temp:
            stage = Path(temp) / "checkout"
            docker_config = Path(temp) / "docker-config"
            docker_config.mkdir(mode=0o700)
            self.git("worktree", "add", "--detach", str(stage), target, timeout=90)
            try:
                # Buildx writes client state. Keep it private and writable
                # without exposing /root to the systemd service.
                self.env["DOCKER_CONFIG"] = str(docker_config)
                self.run("/usr/bin/python3", "-I", str(self.root / "scripts/check-controller-files.py"), str(stage))
                for name in ("portal.yaml", "platform-policy.yaml"):
                    path = "configs/" + name
                    if path not in paths:
                        (stage / path).write_bytes((self.root / path).read_bytes())
                self.run("/usr/bin/python3", str(stage / "scripts/validate.py"), cwd=stage, timeout=60, log=True)
                self.critical_deploy(job, plan, stage)
            finally:
                self.env.pop("DOCKER_CONFIG", None)
                self.git("worktree", "remove", "--force", str(stage), timeout=30)

    @contextmanager
    def gpu_deployment_guard(self, plan):
        if not needs_idle_gpu(plan):
            yield
            return
        self.phase("GPU 사용권·예약 및 유휴 상태 확인")
        with GPU_LOCK.open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise UpdateRefused("GPU 제어가 진행 중입니다. 잠시 후 다시 요청하세요.") from exc
            self.check_gpu()
            yield

    def critical_deploy(self, job, plan, stage):
        source, target = job["source"], job["target"]
        with self.gpu_deployment_guard(plan):
            if plan["discord"]:
                plan["discord"] = self.active(DISCORD)
            if plan["migration"]:
                self.phase("SQLite 백업 및 마이그레이션 예행연습")
                backup = self.mailbox.directory / f"platform-{time.time_ns()}.sqlite3"
                trial = stage.parent / "trial.sqlite3"
                with self.database_connection() as db, closing(sqlite3.connect(backup)) as dest:
                    db.backup(dest)
                with closing(sqlite3.connect(backup)) as db, closing(sqlite3.connect(trial)) as dest:
                    db.backup(dest)
                job["backup"] = backup.name
                self.migrate(stage, trial)
            if plan["build"]:
                self.build_portal(stage)
            switched = migration_attempted = stopped = False
            try:
                if plan["migration"]:
                    self.phase("마이그레이션 전 DB 사용 서비스 중지")
                    stopped = True
                    services = (DISCORD, CONTROLLER) if plan["discord"] else (CONTROLLER,)
                    self.run("/usr/bin/systemctl", "stop", *services, timeout=60, log=True)
                    with self.database_connection() as db, closing(sqlite3.connect(backup)) as dest:
                        db.backup(dest)
                self.phase("고정 커밋 적용")
                self.git("switch", "--detach", "--no-overwrite-ignore", target)
                switched = True
                self.data.pop("rollback", None)
                if plan["migration"]:
                    self.phase("SQLite 마이그레이션")
                    migration_attempted = True
                    self.migrate(self.root, self.database)
                self.activate(plan)
            except Exception:
                if migration_attempted:
                    self.phase("데이터베이스 변경 가능성 확인 필요 · 호스트 복구")
                elif switched or stopped:
                    self.phase("실패 후 이전 커밋 복구")
                    if switched:
                        self.git("switch", "--detach", "--no-overwrite-ignore", source)
                    if plan["build"]:
                        self.build_portal(self.root)
                    self.activate(plan)
                    self.phase("이전 커밋 복구 완료")
                raise
            if not plan["migration"] and job["operation"] == "apply":
                self.data["rollback"] = {"available": True, "current": target, "target": source, "plan": plan}

    def work(self):
        with self.mailbox.lock("worker.lock", nonblocking=True):
            self.data = self.mailbox.begin()
            if self.data is None:
                state = self.mailbox.read()
                if not state.get("deployed") and not state.get("last"):
                    with self.mailbox.lock():
                        state = self.mailbox.read()
                        if not state.get("job"):
                            self.protected()
                            state["deployed"] = self.local_head()
                            self.mailbox.save(state)
                return
            job = self.data["job"]
            try:
                self.phase("보호된 체크아웃 확인")
                self.protected()
                if job["operation"] == "check":
                    self.check()
                else:
                    self.deploy(job)
                if job["operation"] != "check" or not self.data.get("deployed"):
                    self.data["deployed"] = self.local_head()
                job.update(status="succeeded", phase="완료")
            except Exception as exc:
                if isinstance(exc, subprocess.CalledProcessError):
                    # Git stderr may contain host details. Only the journal sees it.
                    print(exc.stderr or f"명령 종료 코드 {exc.returncode}", flush=True)
                else:
                    print(f"{type(exc).__name__}: {exc}", flush=True)
                job.update(status="failed", error=str(exc) if isinstance(exc, UpdateRefused) else
                           "호스트 실행에 실패했습니다. 실행기 journal에서 마지막 단계와 원인을 확인하세요.")
            job["finished_at"] = utc_stamp()
            if job["operation"] != "check":
                self.data["last"] = job
                if self.data.get("check"):
                    self.data["check"]["applicable"] = False
            try:
                self.data["checkout"] = self.local_head()
            except (UpdateRefused, subprocess.SubprocessError, OSError):
                pass
            with self.mailbox.lock():
                self.mailbox.save(self.data)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    os.umask(0o077)
    default_db = args.directory.parent / "platform.sqlite3"
    database = Path(os.environ.get("PLATFORM_STATE_PATH", str(default_db)))
    if database != default_db:
        raise UpdateRefused("Controller와 같은 기본 플랫폼 DB 경로가 필요합니다.")
    Worker(args.root, database, Mailbox(args.directory)).work()


if __name__ == "__main__":
    main()
