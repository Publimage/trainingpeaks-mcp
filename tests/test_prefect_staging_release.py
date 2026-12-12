import contextlib
import io
from pathlib import Path
import tempfile
import unittest

from deploy.prefect_staging_release import activate, digest


class ReleaseTest(unittest.TestCase):
    def test_release_rollback_and_stale_replay(self):
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            root = Path(directory)
            source = root / "source.py"
            old, new = b"VALUE = 1\n", b"VALUE = 2\n"
            source.write_bytes(old)
            (root / "approved").mkdir()
            (root / "approved" / (digest(new) + ".py")).write_bytes(new)
            health = []
            def check():
                health.append(source.read_bytes())

            options = {"read": Path.read_bytes, "check": check}
            activate(source, root, "deploy", digest(old), digest(new), **options)
            with self.assertRaisesRegex(ValueError, "baseline"):
                activate(source, root, "deploy", digest(old), digest(new), **options)
            activate(source, root, "rollback", digest(new), digest(old), **options)
            self.assertEqual(health, [new, old])
            self.assertEqual(source.read_bytes(), old)

    def test_failed_health_restores_source(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.py"
            old, new = b"VALUE = 1\n", b"VALUE = 2\n"
            source.write_bytes(old)
            (root / "approved").mkdir()
            (root / "approved" / (digest(new) + ".py")).write_bytes(new)

            def check():
                if source.read_bytes() == new:
                    raise OSError("Listener failed")

            with self.assertRaises(OSError):
                activate(source, root, "deploy", digest(old), digest(new),
                         read=Path.read_bytes, check=check)
            self.assertEqual(source.read_bytes(), old)
