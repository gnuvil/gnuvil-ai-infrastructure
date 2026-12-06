"""Queue approved registry images and pull them through the local Docker daemon."""
from contextlib import closing, contextmanager
import fcntl
import json
import os
from pathlib import Path
import shutil
import stat

from platform_sandbox import docker_command
from platform_image import assess_image, inspect_local
from platform_state import LOCAL_IMAGE, role, timestamp, utcnow, validate_spec


class DownloadStorageUnavailable(Exception):
    """The configured free-space reserve cannot be confirmed."""


class ImageDownloads:
    def __init__(self, store):
        self.store = store

    def request(self, principal, revision_id):
        member_role = role(principal, self.store.policy)
        if type(revision_id) is not int or revision_id < 1:
            raise ValueError('이미지 버전을 확인하세요.')
        with self.store.transaction() as db:
            row = db.execute('''SELECT r.spec, r.status AS revision_status, s.owner_uid, s.status,
                s.spec AS current_spec, s.deleted_at,
                (SELECT max(id) FROM service_revisions WHERE service_id=s.id AND status='approved') AS current_revision
                FROM service_revisions r JOIN services s ON s.id=r.service_id
                WHERE r.id=?''', (revision_id,)).fetchone()
            if not row or (row['owner_uid'] != principal.uid and member_role != 'admin'):
                raise PermissionError('이미지를 요청할 권한이 없습니다.')
            spec = validate_spec(json.loads(row['spec']), self.store.policy)
            if (row['deleted_at'] is not None or row['status'] != 'approved' or row['revision_status'] != 'approved'
                    or row['current_revision'] != revision_id or spec != json.loads(row['current_spec'])
                    or not spec['gpu'] or LOCAL_IMAGE.fullmatch(spec['image'])):
                raise ValueError('현재 승인된 Registry 이미지만 다운로드할 수 있습니다.')
            if db.execute("SELECT 1 FROM image_downloads WHERE revision_id=? AND status IN ('queued','downloading','recovery_required')", (revision_id,)).fetchone():
                raise ValueError('이미 요청한 이미지입니다.')
            count = db.execute("SELECT count(*) FROM image_downloads WHERE owner_uid=? AND status='queued'", (row['owner_uid'],)).fetchone()[0]
            if count >= 2:
                raise ValueError('대기 중인 이미지 요청이 너무 많습니다.')
            cursor = db.execute("INSERT INTO image_downloads(revision_id,owner_uid,spec,status,created_at) VALUES (?,?,?,'queued',?)",
                                (revision_id, row['owner_uid'], json.dumps(spec, sort_keys=True), timestamp(utcnow())))
            return cursor.lastrowid

    def history(self, principal, *, own=False):
        member_role = role(principal, self.store.policy)
        with closing(self.store.connect()) as db:
            query = 'SELECT id, revision_id, status, created_at, finished_at, image_id, reason FROM image_downloads'
            args = () if member_role == 'admin' and not own else (principal.uid,)
            if args: query += ' WHERE owner_uid=?'
            return [dict(row) for row in db.execute(query + ' ORDER BY id DESC LIMIT 100', args)]


class ImageDownloadWorker:
    def __init__(self, store, membership, *, command=docker_command, inspector=inspect_local,
                 disk_usage=shutil.disk_usage, lock_path=Path('/run/gnuvil-ai/image-download.lock'), min_free_mib=10240,
                 containerd_root=None):
        self.store, self.membership, self.command, self.inspector = store, membership, command, inspector
        self.disk_usage, self.lock_path, self.min_free_mib = disk_usage, Path(lock_path), min_free_mib
        self.containerd_root = Path(containerd_root) if containerd_root else None
        if self.containerd_root and (not self.containerd_root.is_absolute() or not self.containerd_root.is_dir()):
            raise ValueError("configured containerd root must be an existing absolute directory")

    @contextmanager
    def exclusive(self):
        fd = os.open(self.lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077 or info.st_nlink != 1:
                raise RuntimeError('invalid download lock')
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(fd)

    def recover_after_restart(self):
        with self.exclusive(), self.store.transaction() as db:
            db.execute("UPDATE image_downloads SET status='recovery_required', reason='controller restarted during download' WHERE status='downloading'")

    def clear_uncertain(self, principal, download_id):
        if role(principal, self.store.policy) != 'admin':
            raise PermissionError('운영진 권한이 필요합니다.')
        if type(download_id) is not int or download_id < 1:
            raise ValueError('다운로드 번호를 확인하세요.')
        with self.exclusive(), self.store.transaction() as db:
            updated = db.execute("""UPDATE image_downloads SET status='failed', reason='operator verified Docker is idle', finished_at=?
                WHERE id=? AND status='recovery_required'""", (timestamp(utcnow()), download_id))
            if updated.rowcount != 1:
                raise ValueError('확인이 필요한 다운로드를 찾을 수 없습니다.')

    def has_reserve(self, roots):
        return all(self.disk_usage(path).free // 1048576 >= self.min_free_mib for path in roots)

    def verify_reserve(self, roots):
        try:
            if self.has_reserve(roots):
                return
        except OSError as exc:
            raise DownloadStorageUnavailable from exc
        raise DownloadStorageUnavailable

    def tick(self):
        with self.exclusive():
            with self.store.transaction() as db:
                if db.execute("SELECT 1 FROM image_downloads WHERE status IN ('downloading','recovery_required')").fetchone(): return False
                row = db.execute("SELECT * FROM image_downloads WHERE status='queued' ORDER BY id LIMIT 1").fetchone()
                if not row: return False
                revision = db.execute('''SELECT r.status AS revision_status, r.spec AS revision_spec, s.status, s.spec,
                    s.deleted_at, (SELECT max(id) FROM service_revisions WHERE service_id=s.id AND status='approved') AS current_revision
                    FROM service_revisions r JOIN services s ON s.id=r.service_id WHERE r.id=?''', (row['revision_id'],)).fetchone()
                valid = (revision and revision['revision_status'] == 'approved' and revision['status'] == 'approved'
                         and revision['deleted_at'] is None and revision['current_revision'] == row['revision_id'] and json.loads(revision['spec']) == json.loads(row['spec']) == json.loads(revision['revision_spec']))
                if not valid:
                    db.execute("UPDATE image_downloads SET status='failed',reason='approval changed',finished_at=? WHERE id=?", (timestamp(utcnow()), row['id']))
                    return True
                db.execute("UPDATE image_downloads SET status='downloading' WHERE id=?", (row['id'],))
            try:
                if self.membership.is_current_member(row['owner_uid']) is not True: raise ValueError('membership')
                spec = validate_spec(json.loads(row['spec']), self.store.policy)
                if not spec['gpu'] or LOCAL_IMAGE.fullmatch(spec['image']): raise ValueError('unsupported image')
                info = json.loads(self.command(('info', '--format={{json .}}'), timeout=3))
                root = info.get('DockerRootDir')
                if not isinstance(root, str) or not root.startswith('/') or '\x00' in root: raise ValueError('storage')
                storage_roots = {root}
                containerd = self.containerd_root or Path('/var/lib/containerd')
                if self.containerd_root or containerd.is_dir():
                    storage_roots.add(str(containerd))
                self.verify_reserve(storage_roots)
            except Exception:
                with self.store.transaction() as db:
                    db.execute("UPDATE image_downloads SET status='failed', reason='identity or storage unavailable', finished_at=? WHERE id=? AND status='downloading'", (timestamp(utcnow()), row['id']))
                return True
            # Authorization and filesystem checks can take time. Recheck the
            # approved revision before giving Docker the pinned reference.
            with self.store.transaction() as db:
                current = db.execute("""SELECT s.spec, s.deleted_at, s.status, max(r.id) AS revision
                    FROM services s JOIN service_revisions r ON r.service_id=s.id AND r.status='approved'
                    WHERE s.id=? GROUP BY s.id""", (spec['id'],)).fetchone()
                if (not current or current['deleted_at'] is not None or current['status'] != 'approved'
                        or current['revision'] != row['revision_id'] or json.loads(current['spec']) != spec):
                    db.execute("UPDATE image_downloads SET status='failed', reason='approval changed', finished_at=? WHERE id=?",
                               (timestamp(utcnow()), row['id']))
                    return True
            try:
                self.command(('image', 'pull', '--platform', 'linux/amd64', '--', spec['image']), timeout=1800,
                             max_output=1048576, monitor=lambda: self.verify_reserve(storage_roots))
                inspection = assess_image(spec, self.store.policy, self.inspector(spec['image']))
                self.verify_reserve(storage_roots)
            except Exception as exc:
                # A CLI error or timeout does not prove the daemon stopped pulling.
                with self.store.transaction() as db:
                    reason = 'storage reserve exhausted' if isinstance(exc, DownloadStorageUnavailable) else 'download result uncertain; inspect Docker and disk'
                    db.execute("UPDATE image_downloads SET status='recovery_required', reason=? WHERE id=? AND status='downloading'",
                               (reason, row['id']))
                return True
            with self.store.transaction() as db:
                db.execute("UPDATE image_downloads SET status='completed', image_id=?, finished_at=? WHERE id=? AND status='downloading'", (inspection['image_id'], timestamp(utcnow()), row['id']))
            return True
