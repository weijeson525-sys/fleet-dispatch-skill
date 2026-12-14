#!/usr/bin/env python3
"""Fleet dispatch ledger: task codes, idempotent assign, status machine,
seat-profile snapshots with hash manifests.

Original implementation absorbing design patterns (task codes, request_id
idempotency, permission tiers, verified seat migration) observed in public
multi-agent tooling. Stdlib only. Never stores credentials: snapshot refuses
secret-looking files.
"""
import argparse, hashlib, json, os, re, shutil, sys, tempfile, time, uuid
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
# Obvious credential shapes in free text (title/note/result): refuse to
# persist them in the ledger. Known formats only; not a guarantee.
SECRET_TEXT_RE = re.compile(
    r"(sk-[A-Za-z0-9_-]{16,}|ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}"
    r"|Bearer\s+[A-Za-z0-9._-]{20,}|-----BEGIN [A-Z ]*PRIVATE KEY-----"
    r"|AKIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,})")
ROLES = ("read", "dispatch", "staff")
ROLE_COMMANDS = {
    "read": {"list", "verify"},
    "dispatch": {"assign", "update", "reply", "list", "verify"},
    "staff": {"assign", "update", "reply", "list", "verify", "snapshot", "restore"},
}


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
            or data["seq"] < 0 or not isinstance(data.get("tasks"), list) \
            or not isinstance(data.get("seat_caps", {}), dict):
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


def _secret_text(*values):
    return any(v and SECRET_TEXT_RE.search(v) for v in values)


def _permission(a, task=None):
    """Role/owner gate. Enforced only when --role/--actor (or the env
    equivalents) are supplied: a same-OS-user CLI cannot be a security
    boundary by itself, so this is discipline enforcement layered on top
    of the external executor (e.g. MuseLink tiers), not a substitute."""
    if not a.role:
        return None
    if a.cmd not in ROLE_COMMANDS[a.role]:
        return f"role {a.role} may not run {a.cmd}"
    if a.role == "dispatch" and task is not None:
        owner = task.get("owner")
        if owner and a.actor and owner != a.actor:
            return f"task {task['code']} is owned by {owner}, not {a.actor}"
    return None


def _op_seen(task, operation_id, note):
    """Return 'dup' / 'conflict' / None for reply/update idempotency."""
    if not operation_id:
        return None
    for h in task["history"]:
        if h.get("operation_id") == operation_id:
            return "dup" if h.get("note", "") == (note or "") else "conflict"
    return None


def _cmd_assign(a):
    if _secret_text(a.title):
        print(json.dumps({"error": "title looks like it contains a credential; "
                          "refusing to persist it"}, ensure_ascii=False)); return 2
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
    if a.rerun_of and not find(data, a.rerun_of):
        print(json.dumps({"error": "rerun-of code not found", "code": a.rerun_of},
                         ensure_ascii=False)); return 2
    # Concurrency cap semantics: cap counts the seat's non-terminal tasks
    # (queued+dispatched+running+waiting_seat+needs_review). The cap is
    # persisted per seat when explicitly given, so later assigns need not
    # repeat it. --on-cap queue creates the task anyway (it waits in
    # queued); default reject preserves the original behaviour.
    caps = data.setdefault("seat_caps", {})
    if a.max_concurrent is not None:
        caps[a.seat] = a.max_concurrent
    cap = caps.get(a.seat, 3)
    active = [t for t in data["tasks"]
              if t["seat"] == a.seat and t["status"] not in TERMINAL]
    over_cap = len(active) >= cap
    if over_cap and a.on_cap == "reject":
        print(json.dumps({"error": "seat concurrency cap reached", "seat": a.seat,
                          "cap": cap, "active": [t["code"] for t in active]},
                         ensure_ascii=False))
        return 3
    data["seq"] += 1
    code = f"{a.prefix}-{data['seq']:04d}"
    task = {"code": code, "request_id": a.request_id, "seat": a.seat,
            "title": a.title, "status": "queued", "created_at": now(),
            "owner": a.owner or a.actor or "",
            "history": [{"at": now(), "event": "created",
                         "note": f"rerun_of={a.rerun_of}" if a.rerun_of else ""}]}
    if over_cap:
        task["over_cap_queued"] = True
        task["history"].append({"at": now(), "event": "queued_over_cap",
                                "note": f"cap={cap} active={len(active)}"})
    if a.rerun_of:
        task["rerun_of"] = a.rerun_of
    data["tasks"].append(task)
    save(a.root, data)
    print(json.dumps({"code": code, "deduped": False, "status": "queued",
                      "over_cap_queued": over_cap}, ensure_ascii=False))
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
    if _secret_text(a.note, a.result):
        print(json.dumps({"error": "note/result looks like it contains a "
                          "credential; refusing to persist it"},
                         ensure_ascii=False)); return 2
    data = load(a.root)
    t = find(data, a.code)
    if not t:
        print(json.dumps({"error": "unknown code", "code": a.code})); return 2
    denied = _permission(a, t)
    if denied:
        print(json.dumps({"error": denied, "code": a.code}, ensure_ascii=False)); return 3
    seen = _op_seen(t, a.operation_id, a.note)
    if seen == "dup":
        print(json.dumps({"code": a.code, "status": t["status"], "deduped": True},
                         ensure_ascii=False)); return 0
    if seen == "conflict":
        print(json.dumps({"error": "operation_id reused with different note",
                          "code": a.code}, ensure_ascii=False)); return 2
    # Rerun: terminal -> queued only with a named approver (and staff role
    # when roles are enforced). Prefer assign --rerun-of for a fresh code.
    if t["status"] in TERMINAL and a.status == "queued":
        if not a.rerun_approved_by:
            print(json.dumps({"error": "rerun of a terminal task requires "
                              "--rerun-approved-by <name> (or assign --rerun-of)",
                              "code": a.code}, ensure_ascii=False)); return 3
        if a.role and a.role != "staff":
            print(json.dumps({"error": "rerun approval requires staff role",
                              "code": a.code}, ensure_ascii=False)); return 3
        t["history"].append({"at": now(), "event": "rerun_approved",
                             "note": a.note or "",
                             "approved_by": a.rerun_approved_by,
                             **({"operation_id": a.operation_id} if a.operation_id else {})})
        t["status"] = "queued"
        t.pop("result", None)
        save(a.root, data)
        print(json.dumps({"code": a.code, "status": "queued", "rerun": True},
                         ensure_ascii=False)); return 0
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
                         "note": a.note or "",
                         **({"operation_id": a.operation_id} if a.operation_id else {})})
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
    if _secret_text(a.note):
        print(json.dumps({"error": "note looks like it contains a credential; "
                          "refusing to persist it"}, ensure_ascii=False)); return 2
    data = load(a.root)
    t = find(data, a.code)
    if not t:
        print(json.dumps({"error": "unknown code", "code": a.code})); return 2
    denied = _permission(a, t)
    if denied:
        print(json.dumps({"error": denied, "code": a.code}, ensure_ascii=False)); return 3
    seen = _op_seen(t, a.operation_id, a.note)
    if seen == "dup":
        print(json.dumps({"code": a.code, "status": t["status"], "logged": False,
                          "deduped": True}, ensure_ascii=False)); return 0
    if seen == "conflict":
        print(json.dumps({"error": "operation_id reused with different note",
                          "code": a.code}, ensure_ascii=False)); return 2
    t["history"].append({"at": now(), "event": "reply", "note": a.note,
                         **({"operation_id": a.operation_id} if a.operation_id else {})})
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
            and (not a.status or t["status"] == a.status)
            and not (a.role == "dispatch" and a.actor and t.get("owner")
                     and t["owner"] != a.actor)]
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
    out = Path(a.root) / "snapshots" / a.seat
    if out.is_symlink():
        print(json.dumps({"error": "snapshot dir is a symlink", "dir": str(out)}))
        return 2
    out.mkdir(mode=0o700, parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    name = f"{stamp}-{time.time_ns() % 10**9:09d}-{uuid.uuid4().hex[:8]}"
    dest = out / f"{name}.json"
    archive_dir = None
    if not a.no_archive:
        # Restorable snapshot: copy contents (0600 files, 0700 dirs) next
        # to the manifest so `restore` can rebuild the profile.
        archive_dir = out / name
        for rel in files:
            target = archive_dir.joinpath(*PurePosixPath(rel).parts)
            target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            fd = os.open(target, os.O_CREAT | os.O_EXCL | os.O_WRONLY
                         | getattr(os, "O_NOFOLLOW", 0), 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(src.joinpath(*PurePosixPath(rel).parts).read_bytes())
    manifest = {"seat": a.seat, "created_at": now(), "source": str(src),
                "files": files, "refused_secret_like": refused,
                "archive": str(archive_dir) if archive_dir else None}
    atomic_write_json(dest, manifest)
    # Retention: keep newest N snapshots (manifest + archive dir together).
    snaps = sorted(out.glob("*.json"))
    for old in snaps[:-a.keep] if len(snaps) > a.keep else []:
        try:
            old.unlink()
        except FileNotFoundError:
            pass
        old_archive = out / old.stem
        if old_archive.is_dir() and not old_archive.is_symlink():
            shutil.rmtree(old_archive, ignore_errors=True)
    print(json.dumps({"manifest": str(dest), "files": len(files),
                      "archive": str(archive_dir) if archive_dir else None,
                      "refused": refused}, ensure_ascii=False))
    return 0


def cmd_restore(a):
    """Restore a snapshot archive into --dir. Verifies every archived
    file's hash against the manifest before writing; refuses to overwrite
    a differing existing file unless --force; never follows symlinks."""
    manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
        raise LedgerError("manifest must be an object with a files map")
    archive = manifest.get("archive")
    if not archive or not Path(archive).is_dir():
        print(json.dumps({"error": "manifest has no archive (hash-only "
                          "snapshot cannot restore content)"},
                         ensure_ascii=False)); return 2
    archive = Path(archive)
    dest_root = Path(a.dir)
    plan = []
    for rel, digest in manifest["files"].items():
        parts = PurePosixPath(rel)
        if parts.is_absolute() or ".." in parts.parts or not parts.parts:
            print(json.dumps({"error": "escaping path in manifest", "path": rel},
                             ensure_ascii=False)); return 2
        if SECRET_RE.search(rel):
            print(json.dumps({"error": "secret-like path in manifest", "path": rel},
                             ensure_ascii=False)); return 2
        src_file = archive.joinpath(*parts.parts)
        if src_file.is_symlink() or not src_file.is_file() \
                or hashlib.sha256(src_file.read_bytes()).hexdigest() != digest:
            print(json.dumps({"error": "archive file missing or hash mismatch",
                              "path": rel}, ensure_ascii=False)); return 4
        target = dest_root.joinpath(*parts.parts)
        if target.is_symlink():
            print(json.dumps({"error": "restore target is a symlink", "path": rel},
                             ensure_ascii=False)); return 2
        if target.exists() and hashlib.sha256(target.read_bytes()).hexdigest() != digest \
                and not a.force:
            print(json.dumps({"error": "target exists with different content; "
                              "use --force to overwrite", "path": rel},
                             ensure_ascii=False)); return 3
        plan.append((src_file, target))
    for src_file, target in plan:
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=".restore.", dir=target.parent)
        try:
            with os.fdopen(fd, "wb") as f:
                f.write(src_file.read_bytes())
                f.flush(); os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, target)
        finally:
            try: os.unlink(tmp)
            except OSError: pass
    print(json.dumps({"restored": len(plan), "dir": str(dest_root)},
                     ensure_ascii=False))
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
    extra = []
    if a.exact:
        known = set(manifest["files"])
        for pth in sorted(src.rglob("*")):
            if ".git" in pth.parts or (pth.is_dir() and not pth.is_symlink()):
                continue
            rel = str(pth.relative_to(src))
            if rel not in known and not SECRET_RE.search(rel):
                extra.append(rel)
    print(json.dumps({"ok": not bad and not extra, "mismatched": bad,
                      "extra": extra, "checked": len(manifest["files"])},
                     ensure_ascii=False))
    return 0 if not bad and not extra else 4


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=os.path.expanduser("~/workspace/fleet-dispatch"))
    ap.add_argument("--actor", default=os.environ.get("FLEET_DISPATCH_ACTOR"))
    ap.add_argument("--role", choices=ROLES,
                    default=os.environ.get("FLEET_DISPATCH_ROLE") or None,
                    help="permission tier; enforced when supplied "
                         "(discipline gate, not an OS security boundary)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("assign"); p.set_defaults(fn=cmd_assign)
    p.add_argument("--seat", required=True, type=_seat); p.add_argument("--title", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--prefix", default="F", type=_prefix)
    p.add_argument("--max-concurrent", type=_positive, default=None,
                   help="per-seat non-terminal cap; persisted when given (default 3)")
    p.add_argument("--on-cap", choices=["reject", "queue"], default="reject")
    p.add_argument("--owner", help="task owner (default: --actor)")
    p.add_argument("--rerun-of", help="code of the terminal task this reruns")
    p = sub.add_parser("update"); p.set_defaults(fn=cmd_update)
    p.add_argument("--code", required=True); p.add_argument("--status", required=True, choices=STATUSES)
    p.add_argument("--note"); p.add_argument("--result")
    p.add_argument("--operation-id", help="idempotency key for this update")
    p.add_argument("--rerun-approved-by",
                   help="named approver; required to move a terminal task back to queued")
    p = sub.add_parser("reply"); p.set_defaults(fn=cmd_reply)
    p.add_argument("--code", required=True); p.add_argument("--note", required=True)
    p.add_argument("--operation-id", help="idempotency key; retries with the "
                   "same id+note are deduped instead of double-logged")
    p = sub.add_parser("list"); p.set_defaults(fn=cmd_list)
    p.add_argument("--seat", type=_seat); p.add_argument("--status", choices=STATUSES)
    p = sub.add_parser("snapshot"); p.set_defaults(fn=cmd_snapshot)
    p.add_argument("--seat", required=True, type=_seat); p.add_argument("--dir", required=True)
    p.add_argument("--keep", type=_positive, default=30)
    p.add_argument("--no-archive", action="store_true",
                   help="hash manifest only (not restorable)")
    p = sub.add_parser("verify"); p.set_defaults(fn=cmd_verify)
    p.add_argument("--manifest", required=True); p.add_argument("--dir", required=True)
    p.add_argument("--exact", action="store_true",
                   help="also fail on extra files not in the manifest")
    p = sub.add_parser("restore"); p.set_defaults(fn=cmd_restore)
    p.add_argument("--manifest", required=True); p.add_argument("--dir", required=True)
    p.add_argument("--force", action="store_true",
                   help="overwrite existing files with different content")
    a = ap.parse_args()
    denied = _permission(a)
    if denied:
        print(json.dumps({"error": denied}, ensure_ascii=False))
        return 3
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
