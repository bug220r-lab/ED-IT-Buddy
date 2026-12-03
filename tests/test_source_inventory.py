"""Inventory uses a registered source root once per request."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from media_worker.core import Engine


class SourceInventoryTests(unittest.TestCase):
    def test_inventory_keeps_scoped_paths_order_and_truncation_with_one_lookup(self):
        with tempfile.TemporaryDirectory() as directory:
            base = Path(directory)
            source = base / "media"
            nested = source / "nested"
            nested.mkdir(parents=True)
            first = source / "wide-stage.mp4"
            second = nested / "écloseup.MOV"
            first.write_bytes(b"wide")
            second.write_bytes(b"close")
            (source / "notes.txt").write_text("not footage", encoding="utf-8")
            engine = Engine(base / "state", {"expected_host": "", "source_allowlist": [str(source)]})
            root_id = engine.register_root({"path": str(source)})["root_id"]
            expected = [
                {"root_id": root_id, "relative_path": str(path.relative_to(source)),
                 "bytes": path.stat().st_size, "modified_at": path.stat().st_mtime}
                for path in (first, second)
            ]
            for limit in (1, 2, 3):
                with self.subTest(limit=limit), patch.object(engine, "root", wraps=engine.root) as lookup:
                    result = engine.handle("inventory", {"root_id": root_id, "limit": limit})
                    self.assertEqual(result, {"files": expected[:limit], "truncated": limit < len(expected)})
                    lookup.assert_called_once_with(root_id)
