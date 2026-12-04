"""Bounded public Hugging Face GGUF downloads for the host controller."""
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import threading
from urllib.parse import quote, unquote, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

MODEL_ROOT = Path(os.environ.get('GNUVIL_LLM_MODEL_DIR', '/srv/ai-data/models/llamacpp'))
REPO = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,95}/[A-Za-z0-9][A-Za-z0-9_.-]{0,95}$')
SHA = re.compile(r'^[a-f0-9]{40}$')
HASH = re.compile(r'^[a-f0-9]{64}$')
LOG = logging.getLogger('gnuvil.controller.models')


def valid_filename(name):
    return (isinstance(name, str) and 0 < len(name.encode('utf-8')) <= 255
            and not name.startswith('.') and name.lower().endswith('.gguf')
            and '/' not in name and '\\' not in name
            and not any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in name))


def safe_url(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.username or parts.password or parts.port not in (None, 443):
        return False
    host = (parts.hostname or '').lower()
    return host == 'huggingface.co' or host.endswith('.huggingface.co') or host.endswith('.hf.co') or host.endswith('.xethub.hf.co')


class SafeRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not safe_url(newurl):
            raise ValueError('허용되지 않은 다운로드 주소입니다.')
        return super().redirect_request(req, fp, code, msg, headers, newurl)


OPENER = build_opener(SafeRedirect())


def open_url(url):
    if not safe_url(url):
        raise ValueError('허용되지 않은 주소입니다.')
    return OPENER.open(Request(url, headers={'User-Agent': 'gnuvil-model-manager/1'}), timeout=30)


def parse_repo(url):
    parts = urlsplit(url)
    if parts.scheme != 'https' or parts.netloc != 'huggingface.co' or parts.query or parts.fragment:
        raise ValueError('공개 Hugging Face 모델 저장소 주소를 입력하세요.')
    path = unquote(parts.path).strip('/').split('/')
    if len(path) < 2 or not REPO.fullmatch('/'.join(path[:2])):
        raise ValueError('모델 저장소 주소가 올바르지 않습니다.')
    if len(path) > 2 and (len(path) < 5 or path[2] not in ('blob', 'resolve')):
        raise ValueError('모델 저장소 또는 GGUF 파일 주소를 입력하세요.')
    return '/'.join(path[:2])


def parse_reference(url):
    repo = parse_repo(url)
    path = unquote(urlsplit(url).path).strip('/').split('/')
    if len(path) == 2:
        return repo, None, None
    revision = path[3]
    filename = '/'.join(path[4:])
    if (not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9._-]{0,127}', revision)
            or any(part in ('', '.', '..') for part in path[4:])
            or not valid_filename(path[-1])):
        raise ValueError('올바른 GGUF 파일 주소를 입력하세요.')
    return repo, revision, filename


class ModelManager:
    def __init__(self, root=MODEL_ROOT, *, require_mount=True):
        self.root = Path(root)
        self.require_mount = require_mount
        self.lock = threading.Lock()
        self.job = {'state': 'idle'}
        self.catalog = []
        self.repo = None
        self.commit = None

    def check_root(self):
        if any(path.is_symlink() for path in (self.root, self.root.parent, self.root.parent.parent)) or not self.root.is_dir():
            raise ValueError('모델 디렉터리를 확인할 수 없습니다.')
        if self.require_mount and not any(os.path.ismount(p) for p in (self.root.parent, self.root.parent.parent)):
            raise ValueError('모델 데이터 마운트를 확인할 수 없습니다.')

    def list(self):
        self.check_root()
        files = []
        for path in sorted(self.root.iterdir(), key=lambda p: p.name.casefold()):
            if path.is_symlink() or not path.is_file() or not path.name.lower().endswith('.gguf'):
                continue
            files.append({'name': path.name, 'size': path.stat().st_size})
        usage = shutil.disk_usage(self.root)
        with self.lock:
            return {'files': files[:500], 'used': usage.used, 'total': usage.total, 'free': usage.free,
                    'job': dict(self.job), 'catalog': list(self.catalog), 'repo': self.repo, 'commit': self.commit}

    def inspect(self, url):
        repo, revision, filename = parse_reference(url)
        with self.lock:
            if self.job['state'] in ('searching', 'downloading'):
                raise ValueError('다른 모델 작업이 진행 중입니다.')
            self.catalog, self.repo, self.commit = [], None, None
            self.job = {'state': 'searching'}
        threading.Thread(target=self._inspect, args=(repo, revision, filename), daemon=True).start()

    def _inspect(self, repo, revision=None, filename=None):
        try:
            api_url = 'https://huggingface.co/api/models/' + repo
            if revision:
                api_url += '/revision/' + quote(revision, safe='')
            with open_url(api_url + '?blobs=true') as response:
                data = json.loads(response.read(2_000_001))
            commit = data['sha']
            if not SHA.fullmatch(commit):
                raise ValueError('저장소 버전을 확인할 수 없습니다.')
            files = []
            for item in data['siblings']:
                name = item.get('rfilename', '')
                lfs = item.get('lfs') or {}
                digest = lfs.get('sha256') or lfs.get('oid', '').removeprefix('sha256:')
                size = lfs.get('size') or item.get('size')
                if (isinstance(name, str) and (filename is None or filename == name) and name.lower().endswith('.gguf') and len(name) <= 512
                        and all(part not in ('', '.', '..') for part in name.split('/'))
                        and valid_filename(name.split('/')[-1])
                        and isinstance(digest, str) and HASH.fullmatch(digest)
                        and type(size) is int and size > 0):
                    files.append({'name': name, 'size': size, 'sha256': digest})
            with self.lock:
                self.repo, self.commit, self.catalog = repo, commit, files[:200]
                self.job = {'state': 'ready', 'message': '다운로드할 GGUF 파일을 선택하세요.' if files else '검증 가능한 공개 GGUF 파일이 없습니다.'}
        except Exception as error:
            LOG.warning('model metadata lookup failed: type=%s status=%s', type(error).__name__, getattr(error, 'code', None))
            with self.lock:
                self.job = {'state': 'error', 'message': '공개 저장소를 읽을 수 없습니다. 주소와 접근 권한을 확인하세요.'}

    def download(self, name):
        self.check_root()
        with self.lock:
            if self.job['state'] not in ('ready', 'complete') or not isinstance(name, str):
                raise ValueError('먼저 모델 저장소를 조회하세요.')
            item = next((dict(item) for item in self.catalog if item['name'] == name), None)
            if item is None:
                raise ValueError('목록에서 파일을 선택하세요.')
            target = self.root / Path(name).name
            if target.exists() or target.is_symlink():
                raise ValueError('같은 이름의 파일이 이미 있습니다.')
            if shutil.disk_usage(self.root).free < item['size'] + 1024**3:
                raise ValueError('저장 공간이 부족합니다. 최소 1 GiB의 여유 공간이 필요합니다.')
            self.job = {'state': 'downloading', 'name': target.name, 'bytes': 0, 'total': item['size']}
            repo, commit = self.repo, self.commit
        threading.Thread(target=self._download, args=(repo, commit, item), daemon=True).start()

    def _download(self, repo, commit, item):
        name = Path(item['name']).name
        partial = self.root / ('.' + name + '.gnuvil-download')
        target = self.root / name
        created = False
        try:
            self.check_root()
            url = 'https://huggingface.co/' + repo + '/resolve/' + commit + '/' + quote(item['name'], safe='/')
            digest, written = hashlib.sha256(), 0
            with open_url(url) as response, open(partial, 'xb') as out:
                created = True
                os.chmod(partial, 0o644)
                while True:
                    chunk = response.read(1024 * 1024)
                    if not chunk:
                        break
                    written += len(chunk)
                    if written > item['size']:
                        raise ValueError('파일 크기가 일치하지 않습니다.')
                    out.write(chunk)
                    digest.update(chunk)
                    with self.lock:
                        self.job['bytes'] = written
            if written != item['size'] or digest.hexdigest() != item['sha256']:
                raise ValueError('파일 검증에 실패했습니다.')
            os.link(partial, target, follow_symlinks=False)
            partial.unlink()
            with self.lock:
                self.job = {'state': 'complete', 'name': name, 'bytes': written, 'total': item['size'], 'message': '다운로드와 SHA-256 검증을 완료했습니다. 모델 검색을 위해 llama.cpp를 다시 시작하세요.'}
        except Exception as error:
            LOG.warning('model download failed: type=%s status=%s errno=%s downloaded_bytes=%s expected_bytes=%s',
                        type(error).__name__, getattr(error, 'code', None), getattr(error, 'errno', None),
                        locals().get('written', 0), item['size'])
            try:
                if created:
                    partial.unlink(missing_ok=True)
            except OSError:
                pass
            if isinstance(error, ValueError) and str(error) in {'파일 크기가 일치하지 않습니다.', '파일 검증에 실패했습니다.'}:
                message = str(error)
            else:
                message = '다운로드 연결 또는 저장 공간 오류가 발생했습니다. 운영자가 Controller 로그를 확인하세요.'
            with self.lock:
                self.job = {'state': 'error', 'message': message}

    def delete(self, name):
        self.check_root()
        if not valid_filename(name):
            raise ValueError('올바른 모델 파일을 선택하세요.')
        path = self.root / name
        with self.lock:
            if path.is_symlink() or not path.is_file():
                raise ValueError('모델 파일을 확인할 수 없습니다.')
            path.unlink()
