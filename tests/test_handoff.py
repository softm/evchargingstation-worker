import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from scripts.seed_budget import seed

class Transfer(unittest.TestCase):
    def test_never_reset_newer_or_larger_ledger(self):
        with TemporaryDirectory() as folder:
            f = Path(folder) / "budget.json"
            for key in ("2026-12-27:90","2026-12-28:35","2026-12-28:25","2026-12-27:100"):
                seed(f,key)
            self.assertEqual(json.loads(f.read_text()),dict(date="2026-12-28",calls=35))
            with self.assertRaises(ValueError):
                seed(f, "2026-12-28:-1")
