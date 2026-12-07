"""Job records for bitda: one directory per job holding job.json, the upload and every stage's output.

Directories, not a database: a job is a folder a person can inspect or delete by hand, and the service
keeps at most a few hundred of them. Writes are atomic (temp file + rename) and happen on one event loop."""

import json
import os
import re
import secrets
import shutil
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

JOB_ID = re.compile(r"\d{8}-\d{6}-[0-9a-f]{6}")
STATES = ("queued", "running", "done", "failed", "canceled", "interrupted")
ACTIVE = ("queued", "running")
# The image has no tzdata; the club works in KST.
KST = timezone(timedelta(hours=9), "KST")


class Store:
    def __init__(self, root):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.jobs = {}
        for path in sorted(self.root.glob("*/job.json")):
            try:
                job = json.loads(path.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if isinstance(job, dict) and JOB_ID.fullmatch(str(job.get("id", ""))) and job["id"] == path.parent.name:
                self.jobs[job["id"]] = job

    def path(self, job_id):
        if not JOB_ID.fullmatch(job_id or ""):
            raise KeyError(job_id)
        return self.root / job_id

    def new_id(self):
        while True:
            job_id = datetime.now(KST).strftime("%Y%m%d-%H%M%S-") + secrets.token_hex(3)
            if job_id not in self.jobs and not (self.root / job_id).exists():
                return job_id

    def create(self, job):
        job_dir = self.path(job["id"])
        job_dir.mkdir()
        self.jobs[job["id"]] = job
        self.save(job)
        return job_dir

    def save(self, job):
        job["updated_at"] = int(time.time())
        target = self.path(job["id"]) / "job.json"
        temp = target.with_suffix(".tmp")
        temp.write_text(json.dumps(job, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temp, target)

    def get(self, job_id):
        return self.jobs[job_id]

    def owned(self, job_id, uid):
        job = self.jobs.get(job_id)
        if job is None or job["owner"]["uid"] != uid:
            raise KeyError(job_id)
        return job

    def list(self, uid):
        return sorted((job for job in self.jobs.values() if job["owner"]["uid"] == uid),
                      key=lambda job: job["id"], reverse=True)

    def queued(self):
        return sorted((job for job in self.jobs.values() if job["status"] == "queued"),
                      key=lambda job: (job.get("queued_at", 0), job["id"]))

    def active(self):
        return [job for job in self.jobs.values() if job["status"] in ACTIVE]

    def delete(self, job_id):
        job_dir = self.path(job_id)
        self.jobs.pop(job_id, None)
        shutil.rmtree(job_dir, ignore_errors=True)

    def pause_unfinished(self, reason):
        """A new process means a new GPU lease: earlier unfinished work waits for its owner to resume it."""
        for job in self.jobs.values():
            if job["status"] in ACTIVE:
                job["status"] = "interrupted"
                job["message"] = reason
                for stage in job["stages"]:
                    if stage["status"] == "running":
                        stage["status"] = "pending"
                self.save(job)
