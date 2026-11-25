"""Reject unsafe filesystem exports without creating namespaces or mounts."""

import importlib.util
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

SCRIPT = Path(__file__).resolve().parents[1] / "scripts/research_rootfs.py"
spec = importlib.util.spec_from_file_location("research_rootfs", SCRIPT)
rootfs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rootfs)


@unittest.skipUnless(os.name == "posix", "real POSIX permissions and symlinks")
class RootfsExportTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.root = self.directory / "public"
        self.release = self.root / "releases/fixed-version"
        self.release.mkdir(parents=True)
        (self.root / "current").symlink_to(self.release, target_is_directory=True)
        (self.root / "config").mkdir()
        self.data = self.root / "live-data"
        self.data.mkdir()
        self.settings = self.root / "config/service.json"
        self.configure()
        configured = patch.object(rootfs, "SERVICE_ROOT", self.root)
        configured.start()
        self.addCleanup(configured.stop)

    def configure(self, **updates):
        config = {"RESEARCH_PUBLIC_MODE": "1", "RESEARCH_DATA_DIR": str(self.data)}
        config.update(updates)
        self.settings.write_text(json.dumps(config), encoding="utf-8")
        self.settings.chmod(0o600)

    def test_only_dedicated_public_data_and_fixed_release_are_exported(self):
        self.assertEqual(rootfs.public_paths(self.root), (self.release, self.data))

    def test_private_or_shared_paths_are_rejected_before_mounting(self):
        outside = self.directory / "private"
        outside.mkdir()
        for path in (outside, self.root, self.root / "config", self.release):
            with self.subTest(path=path):
                self.configure(RESEARCH_DATA_DIR=str(path))
                with self.assertRaisesRegex(ValueError, "dedicated"):
                    rootfs.public_paths(self.root)

    def test_symlinked_data_and_release_cannot_export_workspace(self):
        outside = self.directory / "private"
        outside.mkdir()
        linked = self.root / "linked-data"
        linked.symlink_to(outside, target_is_directory=True)
        self.configure(RESEARCH_DATA_DIR=str(linked))
        with self.assertRaises(ValueError):
            rootfs.public_paths(self.root)
        self.configure()
        (self.root / "current").unlink()
        (self.root / "current").symlink_to(outside, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "releases"):
            rootfs.public_paths(self.root)

    def test_public_web_export_and_private_audience_are_refused(self):
        for updates in ({"RESEARCH_WEB_DIR": "/root"}, {"RESEARCH_PUBLIC_MODE": "0"}):
            self.configure(**updates)
            with self.assertRaisesRegex(ValueError, "standalone public"):
                rootfs.public_paths(self.root)

    def test_shared_configuration_permissions_are_refused(self):
        self.settings.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "protected regular"):
            rootfs.public_paths(self.root)

    def tunnel_config(self, **updates):
        path = self.root / "config/tunnel.json"
        path.write_text(json.dumps({"mode": "quick"} | updates), encoding="utf-8")
        path.chmod(0o644)
        return path

    def named_tunnel(self):
        token = self.root / "config/tunnel.token"
        token.write_text("synthetic-token", encoding="ascii")
        token.chmod(0o600)
        self.tunnel_config(
            mode="named", public_url="https://research.example.org", token_file=str(token)
        )
        return token

    def test_quick_and_named_tunnels_keep_existing_export_signature(self):
        self.tunnel_config()
        self.assertEqual(rootfs.public_paths(self.root), (self.release, self.data))
        self.named_tunnel()
        self.assertEqual(rootfs.public_paths(self.root), (self.release, self.data))

    def test_symlinked_or_writable_tunnel_configuration_is_rejected(self):
        path = self.tunnel_config()
        path.chmod(0o666)
        with self.assertRaises(ValueError):
            rootfs.public_paths(self.root)
        path.chmod(0o644)
        other = path.with_suffix(".other")
        path.rename(other)
        path.symlink_to(other)
        with self.assertRaises(ValueError):
            rootfs.public_paths(self.root)
        other.unlink()
        with self.assertRaises(ValueError):
            rootfs.public_paths(self.root)

    def test_unsafe_named_tokens_are_rejected_before_any_mount(self):
        token = self.named_tunnel()
        with patch.object(rootfs, "mount") as mount:
            for mode in ("loose", "empty", "missing", "symlink", "escaped", "traversal"):
                with self.subTest(mode=mode):
                    token.unlink(missing_ok=True)
                    token = self.named_tunnel()
                    if mode == "loose":
                        token.chmod(0o644)
                    elif mode == "empty":
                        token.write_text("")
                    elif mode == "missing":
                        token.unlink()
                    elif mode == "symlink":
                        other = token.with_suffix(".other")
                        token.rename(other)
                        token.symlink_to(other)
                    else:
                        target = (
                            self.directory / "outside.token"
                            if mode == "escaped"
                            else token.parent / ".." / "config" / token.name
                        )
                        self.tunnel_config(
                            mode="named",
                            public_url="https://research.example.org",
                            token_file=str(target),
                        )
                    with self.assertRaises(ValueError):
                        rootfs.prepare_rootfs(self.root, self.directory / "resolv.conf")
                    mount.assert_not_called()

    def test_named_missing_token_field_and_invalid_mode_are_rejected(self):
        for config in (
            {"mode": "named", "public_url": "https://research.example.org"},
            {"mode": "unknown"},
        ):
            self.tunnel_config(**config)
            with self.assertRaises(ValueError):
                rootfs.public_paths(self.root)
