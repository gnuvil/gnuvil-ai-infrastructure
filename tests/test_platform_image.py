"""Read-only image inspection with simulated Docker metadata and local test processes."""
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

from test_platform_state import ADMIN, MEMBER, OTHER, POLICY, SPEC
from test_platform_api import SECRET, req
from platform_api import Dispatcher, handle
import platform_image
from platform_image import ImageMismatch, ImageUnavailable, assess_image, deployment_plan
from platform_state import Store


def metadata(spec=SPEC):
    reference, digest = spec['image'].rsplit('@', 1)
    repo = reference.rsplit(':', 1)[0]
    return {'Id': 'sha256:' + 'f' * 64, 'RepoDigests': [repo + '@' + digest],
            'Os': 'linux', 'Architecture': 'amd64', 'Size': 1048576,
            'Config': {'ExposedPorts': {'7860/tcp': {}}, 'Volumes': None, 'Healthcheck': {'Test': ['CMD', 'true']},
                       'Env': ['SECRET=must-not-be-returned']}}


class ImageInspectionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / 'state.db', POLICY)
        self.store.register(MEMBER, SPEC)
        with self.store.connect() as db:
            self.revision = db.execute('SELECT id FROM service_revisions').fetchone()[0]

    def test_matching_digest_and_amd64_do_not_claim_hardware_support(self):
        result = assess_image(SPEC, POLICY, metadata())
        self.assertEqual(result['exposed_ports'], ['7860/tcp'])
        self.assertEqual(result['cpu_instruction_compatibility'], 'unknown')
        self.assertEqual(result['cuda_sm70_compatibility'], 'unknown')
        self.assertNotIn('SECRET', str(result))
        plan = deployment_plan(SPEC, POLICY, result)
        self.assertFalse(plan['executable'])
        self.assertTrue(any('sm_70' in item for item in plan['blockers']))

    def test_reject_digest_repository_architecture_and_variant_mismatch(self):
        for changes in ({'RepoDigests': ['ghcr.io/other/example@sha256:' + 'a' * 64]},
                        {'RepoDigests': ['ghcr.io/gnuvil/example@sha256:' + 'b' * 64]},
                        {'Architecture': 'arm64'}, {'Os': 'windows'}, {'Variant': 'v3'},
                        {'Id': 'not-a-digest'}, {'Size': True}):
            info = {**metadata(), **changes}
            with self.subTest(changes=changes), self.assertRaises(ImageMismatch):
                assess_image(SPEC, POLICY, info)

    def test_docker_hub_shorthand_matches_only_the_same_repository_and_digest(self):
        digest = 'sha256:' + 'a' * 64
        spec = {**SPEC, 'image': 'docker.io/library/alpine:3.22@' + digest}
        for name in ('alpine', 'library/alpine', 'docker.io/library/alpine', 'index.docker.io/library/alpine'):
            self.assertEqual(assess_image(spec, POLICY, {**metadata(), 'RepoDigests': [name + '@' + digest]})['image_id'],
                             metadata()['Id'])
        for name in ('ghcr.io/library/alpine', 'other/alpine'):
            with self.assertRaises(ImageMismatch):
                assess_image(spec, POLICY, {**metadata(), 'RepoDigests': [name + '@' + digest]})

    def test_declared_volumes_block_execution_and_do_not_leak_paths(self):
        info = metadata()
        info['Config']['Volumes'] = {'/private-secret-data': {}}
        result = assess_image(SPEC, POLICY, info)
        self.assertEqual(result['declared_volume_count'], 1)
        self.assertNotIn('/private-secret-data', str(result))
        self.assertTrue(any('볼륨' in item for item in deployment_plan(SPEC, POLICY, result)['blockers']))

    def test_local_id_must_match_exactly_and_still_checks_architecture(self):
        local = {**SPEC, 'image': 'sha256:' + 'f' * 64}
        info = {**metadata(), 'RepoDigests': None}
        self.assertEqual(assess_image(local, POLICY, info)['image_id'], local['image'])
        for changes in ({'Id': 'sha256:' + 'e' * 64}, {'Architecture': 'arm64'}, {'Variant': 'v3'}):
            with self.subTest(changes=changes), self.assertRaises(ImageMismatch):
                assess_image(local, POLICY, {**info, **changes})

    def test_local_listing_is_bounded_deduplicated_and_read_only(self):
        calls = []
        ids = ['sha256:' + format(i, '064x') for i in range(101)]
        def command(args, **kwargs):
            calls.append((args, kwargs))
            return '\n'.join(ids + ids[:1])
        result = platform_image.list_local_image_ids(command=command)
        self.assertEqual(result, {'ids': sorted(ids)[:100], 'truncated': True})
        self.assertEqual(calls[0][0], ('image', 'ls', '--all', '--no-trunc', '--format={{.ID}}'))
        self.assertEqual(calls[0][1], {'timeout': 2, 'max_output': 262144})
        with self.assertRaises(ImageUnavailable):
            platform_image.list_local_image_ids(command=lambda *a, **kw: 'sha256:bad')

    def test_inspection_requires_service_owner_or_admin(self):
        calls = []
        def inspector(image):
            calls.append(image)
            return metadata()
        data = {'revision': self.revision}
        with self.assertRaises(PermissionError):
            handle(self.store, req('platform-inspect-image', data, uid=OTHER.uid), SECRET, inspector=inspector)
        self.assertEqual(calls, [])
        result = handle(self.store, req('platform-inspect-image', data), SECRET, inspector=inspector)
        self.assertTrue(result['ok'])
        self.assertEqual(calls, [SPEC['image']])
        self.assertFalse(result['plan']['executable'])
        self.assertTrue(handle(self.store, req('platform-inspect-image', data, uid=ADMIN.uid, groups='gnuvil-admins'), SECRET, inspector=inspector)['ok'])

    def test_unavailable_or_mismatched_inspection_fails_closed(self):
        dispatcher = Dispatcher(Path(self.tmp.name) / 'dispatch.db', POLICY, SECRET,
                                inspector=lambda _: (_ for _ in ()).throw(ImageUnavailable()))
        self.assertTrue(dispatcher.dispatch(req('platform-register', {'spec': SPEC}))['ok'])
        data = {'revision': 1}
        result = dispatcher.dispatch(req('platform-inspect-image', data))
        self.assertEqual(result['code'], 'image_unavailable')
        dispatcher.inspector = lambda _: {**metadata(), 'Architecture': 'arm64'}
        result = dispatcher.dispatch(req('platform-inspect-image', data))
        self.assertEqual(result['code'], 'image_mismatch')
        self.assertNotIn('plan', result)

    def test_cli_uses_bounded_output_and_timeout(self):
        script = Path(self.tmp.name) / 'fake_docker.py'
        script.write_text('import sys\nsys.stdout.write(' + repr(json.dumps(metadata())) + ')\n')
        with patch.object(platform_image, 'DOCKER', (sys.executable, str(script))):
            self.assertEqual(platform_image.inspect_local(SPEC['image'])['Architecture'], 'amd64')
        script.write_text('import sys\nsys.stdout.write("x" * 300000)\n')
        with patch.object(platform_image, 'DOCKER', (sys.executable, str(script))), self.assertRaises(ImageUnavailable):
            platform_image.inspect_local(SPEC['image'])
        script.write_text('import time\ntime.sleep(5)\n')
        with patch.object(platform_image, 'DOCKER', (sys.executable, str(script))), self.assertRaises(ImageUnavailable):
            platform_image.inspect_local(SPEC['image'], timeout=0.1)


if __name__ == '__main__':
    unittest.main()
