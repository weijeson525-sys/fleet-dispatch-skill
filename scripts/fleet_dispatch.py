#!/usr/bin/env python3
"""Fleet dispatch ledger: task codes, idempotent assign, status machine,
seat-profile snapshots with hash manifests.

Original implementation absorbing design patterns (task codes, request_id
idempotency, permission tiers, verified seat migration) observed in public
multi-agent tooling. Stdlib only. Never stores credentials: snapshot refuses
secret-looking files.
"""
import argparse, hashlib, json, os, re, sys, tempfile, time, uuid
from contextlib import contextmanager
from pathlib import Path, PurePosixPath
try:
    import fcntl
except ImportError:  # non-POSIX: no cross-process lock available
    fcntl = None

STATUSES = ["queued", "dispatched", "running", "waiting_seat", "needs_review",
            "done", "failed", "cancelled"]
TERMINAL = {"done", "failed", "cancelled"}
# Allowed transitions; terminal states only leave via explicit rerun approval.
TRANSITIONS = {
    "queued": {"dispatched", "cancelled", "waiting_seat"},
    "dispatched": {"running", "waiting_seat", "needs_review", "failed", "cancelled"},
    "running": {"done", "failed", "needs_review", "waiting_seat", "cancelled"},
    "waiting_seat": {"dispatched", "running", "cancelled", "failed"},
    "needs_review": {"running", "done", "failed", "cancelled"},
    "done": set(), "failed": set(), "cancelled": set(),
}
SECRET_RE = re.compile(r"(?i)(\.env|credential|secret|token|password|passwd|\.pem$|\.key$|\.p12$|\.pfx$|id_rsa|id_ed25519|id_ecdsa|id_dsa|\.netrc|private[_-]?key|api[_-]?key|cookie|session)")
SEAT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*$")
PREFIX_RE = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")


class LedgerError(Exception):
    """Persisted data is corrupt/invalid; refuse to modify it."""


def _seat(v):
    if not SEAT_RE.match(v):
        raise argparse.ArgumentTypeError(f"invalid seat name: {v!r}")
    return v


def _prefix(v):
    if not PREFIX_RE.match(v):
        raise argparse.ArgumentTypeError(f"invalid prefix: {v!r}")
    return v


def _positive(v):
    n = int(v)
    if n < 1:
        raise argparse.ArgumentTypeError("must be >= 1")
    return n


def ledger_path(root):
    return Path(root) / "tasks.json"


def load(root):
    p = ledger_path(root)
    if not p.exists():
        return {"seq": 0, "tasks": []}
    data = json.loads(p.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or type(data.get("seq")) is not int \
            or data["seq"] < 0 or not isinstance(data.get("tasks"), list):
        raise LedgerError("ledger must be {seq: int>=0, tasks: list}")
    codes, reqs = set(), set()
    for t in data["tasks"]:
        if not isinstance(t, dict) or not all(
                isinstance(t.get(k), str) and t[k]
                for k in ("code", "request_id", "seat", "title")) \
                or t.get("status") not in TRANSITIONS \
                or not isinstance(t.get("history"), list):
            raise LedgerError(f"invalid task entry: {t!r:.120}")
        if t["code"] in codes or t["request_id"] in reqs:
            raise LedgerError("duplicate code/request_id in ledger")
        codes.add(t["code"]); reqs.add(t["request_id"])
    return data


def atomic_write_json(path, data):
    """Write via a unique 0600 temp file in the same dir (never follows a
    pre-planted symlink), fsync, then atomically replace."""
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp",
                                dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush(); os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        try:
            os.unlink(tmp)
        except OSError:
            pass


def save(root, data):
    atomic_write_json(ledger_path(root), data)


@contextmanager
def ledger_lock(root):
    """Exclusive cross-process lock around a whole load->modify->save
    transaction (POSIX flock; no-op where fcntl is unavailable)."""
    root = Path(root)
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if fcntl is None:
        yield; return
    fd = os.open(root / ".ledger.lock",
                 os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600)
    with os.fdopen(fd, "a+b") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def _cmd_assign(a):
    data = load(a.root)
    for t in data["tasks"]:
        if t["request_id"] == a.request_id:
            if t["seat"] == a.seat and t["title"] == a.title:
                print(json.dumps({"code": t["code"], "deduped": True, "status": t["status"]},
                                 ensure_ascii=False))
                return 0
            print(json.dumps({"error": "request_id reused with different payload",
                              "code": t["code"]}, ensure_ascii=False))
            return 2
    active = [t for t in data["tasks"]
              if t["seat"] == a.seat and t["status"] not in TERMINAL]
    if len(active) >= a.max_concurrent:
        print(json.dumps({"error": "seat concurrency cap reached", "seat": a.seat,
                          "active": [t["code"] for t in active]}, ensure_ascii=False))
        return 3
    data["seq"] += 1
    code = f"{a.prefix}-{data['seq']:04d}"
    task = {"code": code, "request_id": a.request_id, "seat": a.seat,
            "title": a.title, "status": "queued", "created_at": now(),
            "history": [{"at": now(), "event": "created"}]}
    data["tasks"].append(task)
    save(a.root, data)
    print(json.dumps({"code": code, "deduped": False, "status": "queued"},
                     ensure_ascii=False))
    return 0


def cmd_assign(a):
    with ledger_lock(a.root):
        return _cmd_assign(a)


def find(data, code):
    for t in data["tasks"]:
        if t["code"] == code:
            return t
    return None


def _cmd_update(a):
    data = load(a.root)
    t = find(data, a.code)
    if not t:
        print(json.dumps({"error": "unknown code", "code": a.code})); return 2
    if a.status == t["status"]:
        if a.note or (a.result and a.result != t.get("result")):
            print(json.dumps({"error": "same-status update would drop note/result; "
                              "use reply, or set result before done",
                              "code": a.code}, ensure_ascii=False)); return 2
        print(json.dumps({"code": a.code, "status": a.status, "noop": True})); return 0
    if a.status not in TRANSITIONS[t["status"]]:
        print(json.dumps({"error": f"illegal transition {t['status']} -> {a.status}",
                          "hint": "terminal tasks need owner-approved rerun as a new task"}))
        return 3
    if a.status == "done" and not (a.result or t.get("result") or "").strip():
        print(json.dumps({"error": "done requires a non-empty --result reference",
                          "code": a.code}, ensure_ascii=False)); return 2
    t["history"].append({"at": now(), "event": f"{t['status']}->{a.status}",
                         "note": a.note or ""})
    t["status"] = a.status
    if a.result:
        t["result"] = a.result
    save(a.root, data)
    print(json.dumps({"code": a.code, "status": a.status}, ensure_ascii=False))
    return 0


def cmd_update(a):
    with ledger_lock(a.root):
        return _cmd_update(a)


def _cmd_reply(a):
    data = load(a.root)
    t = find(data, a.code)
    if not t:
        print(json.dumps({"error": "unknown code", "code": a.code})); return 2
    t["history"].append({"at": now(), "event": "reply", "note": a.note})
    if t["status"] in TERMINAL:
        t["history"].append({"at": now(), "event": "followup_on_terminal",
                             "note": "start a new task referencing this code"})
    save(a.root, data)
    print(json.dumps({"code": a.code, "status": t["status"], "logged": True},
                     ensure_ascii=False))
    return 0


def cmd_reply(a):
    with ledger_lock(a.root):
        return _cmd_reply(a)


def cmd_list(a):
    data = load(a.root)
    rows = [t for t in data["tasks"]
            if (not a.seat or t["seat"] == a.seat)
            and (not a.status or t["status"] == a.status)]
    for t in rows:
        clean = lambda v: re.sub(r"[\x00-\x1f\x7f]", " ", str(v))
        print(f"{clean(t['code'])}\t{clean(t['status'])}\t{clean(t['seat'])}\t{clean(t['title'])}")
    print(f"# {len(rows)} task(s)")
    return 0


def cmd_snapshot(a):
    src = Path(a.dir)
    if not src.is_dir():
        print(json.dumps({"error": "not a directory", "dir": str(src)})); return 2
    files, refused = {}, []
    for p in sorted(src.rglob("*")):
        if ".git" in p.parts or p.is_dir() and not p.is_symlink():
            continue
        rel = str(p.relative_to(src))
        if p.is_symlink() or not p.is_file():
            refused.append(rel); continue
        if SECRET_RE.search(rel):
            refused.append(rel); continue
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    manifest = {"seat": a.seat, "created_at": now(), "source": str(src),
                "files": files, "refused_secret_like": refused}
    out = Path(a.root) / "snapshots" / a.seat
    if out.is_symlink():
        print(json.dumps({"error": "snapshot dir is a symlink", "dir": str(out)}))
        return 2
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = out / f"{stamp}-{time.time_ns() % 10**9:09d}-{uuid.uuid4().hex[:8]}.json"
    atomic_write_json(dest, manifest)
    # Retention: keep newest N manifests (by name; unique suffix breaks ties).
    snaps = sorted(out.glob("*.json"))
    for old in snaps[:-a.keep] if len(snaps) > a.keep else []:
        try:
            old.unlink()
        except FileNotFoundError:
            pass
    print(json.dumps({"manifest": str(dest), "files": len(files),
                      "refused": refused}, ensure_ascii=False))
    return 0


def cmd_verify(a):
    manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    src = Path(a.dir)
    if not src.is_dir():
        print(json.dumps({"error": "not a directory", "dir": str(src)})); return 2
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise LedgerError("manifest must be an object with a files map")
    bad = []
    for rel, digest in manifest["files"].items():
        parts = PurePosixPath(rel)
        if parts.is_absolute() or ".." in parts.parts or not parts.parts:
            bad.append(rel); continue
        p = src.joinpath(*parts.parts)
        if p.is_symlink() or not p.is_file() \
                or hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            bad.append(rel)
    print(json.dumps({"ok": not bad, "mismatched": bad,
                      "checked": len(manifest["files"])}, ensure_ascii=False))
    return 0 if not bad else 4


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=os.path.expanduser("~/workspace/fleet-dispatch"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("assign"); p.set_defaults(fn=cmd_assign)
    p.add_argument("--seat", required=True, type=_seat); p.add_argument("--title", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--prefix", default="F", type=_prefix); p.add_argument("--max-concurrent", type=_positive, default=3)
    p = sub.add_parser("update"); p.set_defaults(fn=cmd_update)
    p.add_argument("--code", required=True); p.add_argument("--status", required=True, choices=STATUSES)
    p.add_argument("--note"); p.add_argument("--result")
    p = sub.add_parser("reply"); p.set_defaults(fn=cmd_reply)
    p.add_argument("--code", required=True); p.add_argument("--note", required=True)
    p = sub.add_parser("list"); p.set_defaults(fn=cmd_list)
    p.add_argument("--seat", type=_seat); p.add_argument("--status", choices=STATUSES)
    p = sub.add_parser("snapshot"); p.set_defaults(fn=cmd_snapshot)
    p.add_argument("--seat", required=True, type=_seat); p.add_argument("--dir", required=True)
    p.add_argument("--keep", type=_positive, default=30)
    p = sub.add_parser("verify"); p.set_defaults(fn=cmd_verify)
    p.add_argument("--manifest", required=True); p.add_argument("--dir", required=True)
    a = ap.parse_args()
    try:
        return a.fn(a)
    except (LedgerError, json.JSONDecodeError, UnicodeDecodeError) as e:
        print(json.dumps({"error": "invalid persisted data", "detail": str(e)},
                         ensure_ascii=False), file=sys.stderr)
        return 5
    except OSError as e:
        print(json.dumps({"error": "storage operation failed", "detail": str(e)},
                         ensure_ascii=False), file=sys.stderr)
        return 6


if __name__ == "__main__":
    sys.exit(main())
