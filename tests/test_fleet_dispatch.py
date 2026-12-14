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
        for s in ("dispatched", "running"):
            c, _ = run(self.root, "update", "--code", "F-0001", "--status", s)
            self.assertEqual(c, 0, s)
        c, _ = run(self.root, "update", "--code", "F-0001", "--status", "done")
        self.assertEqual(c, 2)  # done requires a result reference
        c, _ = run(self.root, "update", "--code", "F-0001", "--status", "done",
                   "--result", "report.md")
        self.assertEqual(c, 0)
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

    def test_audit_regressions(self):
        # seat path traversal / bad keep rejected by argparse (exit 2)
        seat = self.root / "seat"; seat.mkdir()
        (seat / "IDENTITY.md").write_text("W03", encoding="utf-8")
        c, _ = run(self.root, "snapshot", "--seat", "../evil", "--dir", str(seat))
        self.assertEqual(c, 2)
        c, _ = run(self.root, "snapshot", "--seat", "W03", "--dir", str(seat),
                   "--keep", "-1")
        self.assertEqual(c, 2)
        # symlink in profile is refused, not hashed through
        (seat / "link.md").symlink_to(seat / "IDENTITY.md")
        c, o = run(self.root, "snapshot", "--seat", "W03", "--dir", str(seat))
        self.assertEqual(c, 0); self.assertIn("link.md", json.loads(o)["refused"])
        # verify: missing dir and escaping manifest path fail
        c, _ = run(self.root, "verify", "--manifest", json.loads(o)["manifest"],
                   "--dir", str(self.root / "nope"))
        self.assertEqual(c, 2)
        # corrupt ledger: structured error, exit 5, no traceback overwrite
        (self.root / "tasks.json").write_text("{", encoding="utf-8")
        c, _ = run(self.root, "list")
        self.assertEqual(c, 5)

    def test_concurrent_assign_no_lost_updates(self):
        procs = [subprocess.Popen(
            [sys.executable, str(SCRIPT), "--root", str(self.root), "assign",
             "--seat", "W03", "--title", f"t{i}", "--request-id", f"r{i}",
             "--max-concurrent", "100"],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
            for i in range(20)]
        codes = []
        for pr in procs:
            out, err = pr.communicate()
            self.assertEqual(pr.returncode, 0, err)
            codes.append(json.loads(out)["code"])
        self.assertEqual(len(set(codes)), 20)
        data = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
        self.assertEqual(len(data["tasks"]), 20)

if __name__ == "__main__":
    unittest.main()

class DispatchPending(unittest.TestCase):
    """Audit batch1 pending items: roles/owner, reply idempotency,
    restorable snapshots, concurrency semantics, rerun approval."""
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
    def tearDown(self): self.tmp.cleanup()

    def test_role_gate_and_owner(self):
        c, _ = run(self.root, "--role", "read", "assign", "--seat", "W03",
                   "--title", "x", "--request-id", "r1")
        self.assertEqual(c, 3)
        c, o = run(self.root, "--actor", "W05", "--role", "dispatch", "assign",
                   "--seat", "W03", "--title", "x", "--request-id", "r1")
        self.assertEqual(c, 0)
        # another dispatcher cannot update W05's task; staff can
        c, _ = run(self.root, "--actor", "W01", "--role", "dispatch", "update",
                   "--code", "F-0001", "--status", "dispatched")
        self.assertEqual(c, 3)
        c, _ = run(self.root, "--actor", "W05", "--role", "staff", "update",
                   "--code", "F-0001", "--status", "dispatched")
        self.assertEqual(c, 0)
        # dispatch list hides other owners' tasks
        c, o = run(self.root, "--actor", "W01", "--role", "dispatch", "list")
        self.assertIn("# 0 task(s)", o)

    def test_reply_and_update_idempotent(self):
        run(self.root, "assign", "--seat", "W03", "--title", "x", "--request-id", "r1")
        for _ in range(2):
            c, o = run(self.root, "reply", "--code", "F-0001", "--note", "ping",
                       "--operation-id", "op1")
            self.assertEqual(c, 0)
        self.assertTrue(json.loads(o)["deduped"])
        c, _ = run(self.root, "reply", "--code", "F-0001", "--note", "different",
                   "--operation-id", "op1")
        self.assertEqual(c, 2)
        data = json.loads((self.root / "tasks.json").read_text(encoding="utf-8"))
        replies = [h for h in data["tasks"][0]["history"] if h["event"] == "reply"]
        self.assertEqual(len(replies), 1)

    def test_cap_queue_and_persisted(self):
        run(self.root, "assign", "--seat", "W03", "--title", "a",
            "--request-id", "r1", "--max-concurrent", "1")
        # cap persisted: no flag needed, reject by default
        c, _ = run(self.root, "assign", "--seat", "W03", "--title", "b",
                   "--request-id", "r2")
        self.assertEqual(c, 3)
        c, o = run(self.root, "assign", "--seat", "W03", "--title", "b",
                   "--request-id", "r2", "--on-cap", "queue")
        self.assertEqual(c, 0); self.assertTrue(json.loads(o)["over_cap_queued"])

    def test_snapshot_restore_roundtrip(self):
        seat = self.root / "seat"; (seat / "memory").mkdir(parents=True)
        (seat / "IDENTITY.md").write_text("W03", encoding="utf-8")
        (seat / "memory" / "note.md").write_text("hello", encoding="utf-8")
        c, o = run(self.root, "snapshot", "--seat", "W03", "--dir", str(seat))
        self.assertEqual(c, 0); manifest = json.loads(o)["manifest"]
        dest = self.root / "restored"
        c, o = run(self.root, "restore", "--manifest", manifest, "--dir", str(dest))
        self.assertEqual(c, 0); self.assertEqual(json.loads(o)["restored"], 2)
        self.assertEqual((dest / "memory" / "note.md").read_text(), "hello")
        # differing existing file refuses without --force
        (dest / "IDENTITY.md").write_text("tampered", encoding="utf-8")
        c, _ = run(self.root, "restore", "--manifest", manifest, "--dir", str(dest))
        self.assertEqual(c, 3)
        c, _ = run(self.root, "restore", "--manifest", manifest, "--dir", str(dest),
                   "--force")
        self.assertEqual(c, 0)
        # verify --exact flags extra files
        (dest / "extra.md").write_text("x", encoding="utf-8")
        c, o = run(self.root, "verify", "--manifest", manifest, "--dir", str(dest))
        self.assertEqual(c, 0)
        c, o = run(self.root, "verify", "--manifest", manifest, "--dir", str(dest),
                   "--exact")
        self.assertEqual(c, 4); self.assertEqual(json.loads(o)["extra"], ["extra.md"])

    def test_rerun_requires_approval_and_secret_text_refused(self):
        run(self.root, "assign", "--seat", "W03", "--title", "x", "--request-id", "r1")
        for s in ("dispatched", "running"):
            run(self.root, "update", "--code", "F-0001", "--status", s)
        run(self.root, "update", "--code", "F-0001", "--status", "done",
            "--result", "r.md")
        c, _ = run(self.root, "update", "--code", "F-0001", "--status", "queued")
        self.assertEqual(c, 3)
        c, o = run(self.root, "update", "--code", "F-0001", "--status", "queued",
                   "--rerun-approved-by", "owner")
        self.assertEqual(c, 0); self.assertTrue(json.loads(o)["rerun"])
        c, _ = run(self.root, "assign", "--seat", "W03",
                   "--title", "key sk-abcdefghijklmnopqrstuvwx",
                   "--request-id", "r9")
        self.assertEqual(c, 2)
