"""Check the dedicated mount and capacity gate without mounting a filesystem."""
import os
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import test_platform_state  # Adds scripts to the test import path.
from platform_member_storage import MemberStorage, RuntimeRefused


class MemberStorageTests(unittest.TestCase):
    def test_requires_exclusive_device_and_bounded_capacity(self):
        root = Path("/srv/ai-data/member-services")
        target = root / "member-app"
        data = target / "data"
        mountinfo = Path("/mock/mountinfo")
        storage = MemberStorage(root, {"member-app": 128}, 65534, 65534, mountinfo=mountinfo)
        device = os.makedev(8, 1)
        private = SimpleNamespace(st_mode=0o40700, st_uid=65534, st_gid=65534, st_dev=device)
        protected = SimpleNamespace(st_mode=0o40755, st_uid=0)
        line = f"44 1 8:1 / {target} rw,nosuid,nodev,noexec - ext4 /dev/mock rw"
        with patch.object(Path, "resolve", lambda path: path), \
             patch.object(Path, "lstat", lambda path: private if path == data else protected), \
             patch.object(Path, "read_text", return_value=line) as mounts, \
             patch("platform_member_storage.os.statvfs", return_value=SimpleNamespace(f_blocks=128, f_frsize=1048576, f_bfree=48, f_bavail=32)) as fs:
            self.assertIsNone(storage.source("another-app"))
            self.assertEqual(storage.source("member-app"), str(data))
            self.assertEqual(storage.usage("member-app"), {
                "limit_mib": 128, "capacity_bytes": 128 * 1048576,
                "used_bytes": 80 * 1048576, "available_bytes": 32 * 1048576,
            })
            self.assertIsNone(storage.usage("another-app"))
            fs.return_value.f_blocks += 1
            with self.assertRaises(RuntimeRefused):
                storage.source("member-app")
            fs.return_value.f_blocks -= 1
            mounts.return_value += "\n44 1 8:1 / /other rw - ext4 /dev/mock rw"
            with self.assertRaises(RuntimeRefused):
                storage.source("member-app")

    def test_inspection_accepts_only_exact_data_bind(self):
        source = "/srv/ai-data/member-services/member-app/data"
        config = {"Type": "bind", "Source": source, "Target": "/data",
                  "BindOptions": {"Propagation": "rprivate"}}
        runtime = {"Type": "bind", "Source": "/wrong", "Destination": "/data",
                   "RW": True, "Propagation": "rprivate"}
        obj = {"HostConfig": {"Mounts": [config]}, "Mounts": [runtime]}
        with self.assertRaises(RuntimeRefused):
            MemberStorage.isolate_for_validation(obj, source)
        runtime["Source"] = source
        MemberStorage.isolate_for_validation(obj, source)
        self.assertEqual(obj["HostConfig"]["Mounts"], [])
        self.assertEqual(obj["Mounts"], [])
