import json, subprocess, sys, tempfile, unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "fleet_dispatch.py"

def run(root, *args):
    r = subprocess.run([sys.executable, str(SCRIPT), "--root", str(root), *args],
                       capture_output=True, text=True)
    return r.returncode, r.stdout.strip()

class Dispatch(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()

    def test_idempotent_assign(self):
        c1, o1 = run(self.root, "assign", "--seat", "W03", "--title", "audit",
                     "--request-id", "r1")
        c2, o2 = run(self.root, "assign", "--seat", "W03", "--title", "audit",
                     "--request-id", "r1")
        self.assertEqual((c1, c2), (0, 0))
        self.assertEqual(json.loads(o1)["code"], json.loads(o2)["code"])
        self.assertTrue(json.loads(o2)["deduped"])

    def test_request_id_conflict(self):
        run(self.root, "assign", "--seat", "W03", "--title", "a", "--request-id", "r1")
        c, _ = run(self.root, "assign", "--seat", "W01", "--title", "b",
                   "--request-id", "r1")
        self.assertEqual(c, 2)

    def test_concurrency_cap_and_transitions(self):
        run(self.root, "assign", "--seat", "W03", "--title", "a",
            "--request-id", "r1", "--max-concurrent", "1")
        c, _ = run(self.root, "assign", "--seat", "W03", "--title", "b",
                   "--request-id", "r2", "--max-concurrent", "1")
        self.assertEqual(c, 3)
        c, _ = run(self.root, "update", "--code", "F-0001", "--status", "done")
        self.assertEqual(c, 3)  # queued -> done illegal
        for s in ("dispatched", "running", "done"):
            c, _ = run(self.root, "update", "--code", "F-0001", "--status", s)
            self.assertEqual(c, 0, s)
        c, _ = run(self.root, "update", "--code", "F-0001", "--status", "running")
        self.assertEqual(c, 3)  # terminal: no silent rerun

    def test_snapshot_refuses_secrets_and_verifies(self):
        seat = self.root / "seat"; seat.mkdir()
        (seat / "IDENTITY.md").write_text("W03", encoding="utf-8")
        (seat / "api_token.txt").write_text("nope", encoding="utf-8")
        c, o = run(self.root, "snapshot", "--seat", "W03", "--dir", str(seat))
        self.assertEqual(c, 0)
        d = json.loads(o)
        self.assertEqual(d["files"], 1); self.assertEqual(d["refused"], ["api_token.txt"])
        c, o = run(self.root, "verify", "--manifest", d["manifest"], "--dir", str(seat))
        self.assertEqual(c, 0); self.assertTrue(json.loads(o)["ok"])
        (seat / "IDENTITY.md").write_text("changed", encoding="utf-8")
        c, o = run(self.root, "verify", "--manifest", d["manifest"], "--dir", str(seat))
        self.assertEqual(c, 4)

if __name__ == "__main__":
    unittest.main()
