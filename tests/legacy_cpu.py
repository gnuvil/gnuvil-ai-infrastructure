"""Rows exactly as the removed CPU features left them in an existing database."""
import json

from platform_state import timestamp, utcnow
from test_platform_state import ADMIN, MEMBER, SPEC

CPU_SPEC = {"id": "old-cpu", "name": "이전 CPU 서비스", "description": "", "image": SPEC["image"],
            "mode": "service", "gpu": False, "port": 8000, "cpus": 1, "memory_mib": 1024, "pids": 128,
            "environment": {}}


def insert_cpu_service(store, *, status="approved", owner=MEMBER.uid, spec=CPU_SPEC):
    """Registration is refused today, so write the historical rows directly."""
    now, encoded = timestamp(utcnow()), json.dumps(spec, ensure_ascii=False, sort_keys=True)
    with store.transaction() as db:
        db.execute("INSERT INTO services(id, owner_uid, spec, status, created_at) VALUES (?, ?, ?, ?, ?)",
                   (spec["id"], owner, encoded, status, now))
        return db.execute("""INSERT INTO service_revisions(service_id, spec, status, requested_by, created_at, decided_at, decided_by)
                             VALUES (?, ?, ?, ?, ?, ?, ?)""",
                          (spec["id"], encoded, status, owner, now,
                           None if status == "pending" else now, None if status == "pending" else ADMIN.uid)).lastrowid


def insert_cpu_run(store, revision, *, status="queued", spec=CPU_SPEC):
    with store.transaction() as db:
        return db.execute("""INSERT INTO cpu_runs(owner_uid, request_key, service_id, revision_id, spec, memory_mib, status, created_at)
                             VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                          (MEMBER.uid, f"legacy-{status}-{revision}", spec["id"], revision, json.dumps(spec),
                           spec["memory_mib"], status, timestamp(utcnow()))).lastrowid
