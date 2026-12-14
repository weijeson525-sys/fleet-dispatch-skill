#!/usr/bin/env python3
"""Fleet dispatch ledger: task codes, idempotent assign, status machine,
seat-profile snapshots with hash manifests.

Original implementation absorbing design patterns (task codes, request_id
idempotency, permission tiers, verified seat migration) observed in public
multi-agent tooling. Stdlib only. Never stores credentials: snapshot refuses
secret-looking files.
"""
import argparse, hashlib, json, os, re, sys, time
from pathlib import Path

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
SECRET_RE = re.compile(r"(?i)(\.env|credential|secret|token|password|passwd|\.pem$|\.key$|id_rsa|cookie|session)")


def ledger_path(root):
    return Path(root) / "tasks.json"


def load(root):
    p = ledger_path(root)
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {"seq": 0, "tasks": []}


def save(root, data):
    p = ledger_path(root)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(tmp, p)
    try:
        os.chmod(p, 0o600)
    except OSError:
        pass


def now():
    return time.strftime("%Y-%m-%dT%H:%M:%S%z")


def cmd_assign(a):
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


def find(data, code):
    for t in data["tasks"]:
        if t["code"] == code:
            return t
    return None


def cmd_update(a):
    data = load(a.root)
    t = find(data, a.code)
    if not t:
        print(json.dumps({"error": "unknown code", "code": a.code})); return 2
    if a.status == t["status"]:
        print(json.dumps({"code": a.code, "status": a.status, "noop": True})); return 0
    if a.status not in TRANSITIONS[t["status"]]:
        print(json.dumps({"error": f"illegal transition {t['status']} -> {a.status}",
                          "hint": "terminal tasks need owner-approved rerun as a new task"}))
        return 3
    t["history"].append({"at": now(), "event": f"{t['status']}->{a.status}",
                         "note": a.note or ""})
    t["status"] = a.status
    if a.result:
        t["result"] = a.result
    save(a.root, data)
    print(json.dumps({"code": a.code, "status": a.status}, ensure_ascii=False))
    return 0


def cmd_reply(a):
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


def cmd_list(a):
    data = load(a.root)
    rows = [t for t in data["tasks"]
            if (not a.seat or t["seat"] == a.seat)
            and (not a.status or t["status"] == a.status)]
    for t in rows:
        print(f"{t['code']}\t{t['status']}\t{t['seat']}\t{t['title']}")
    print(f"# {len(rows)} task(s)")
    return 0


def cmd_snapshot(a):
    src = Path(a.dir)
    if not src.is_dir():
        print(json.dumps({"error": "not a directory", "dir": str(src)})); return 2
    files, refused = {}, []
    for p in sorted(src.rglob("*")):
        if not p.is_file() or ".git" in p.parts:
            continue
        rel = str(p.relative_to(src))
        if SECRET_RE.search(rel):
            refused.append(rel); continue
        files[rel] = hashlib.sha256(p.read_bytes()).hexdigest()
    manifest = {"seat": a.seat, "created_at": now(), "source": str(src),
                "files": files, "refused_secret_like": refused}
    out = Path(a.root) / "snapshots" / a.seat
    out.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M%S")
    dest = out / f"{stamp}.json"
    dest.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    # Retention: keep newest N manifests.
    snaps = sorted(out.glob("*.json"))
    for old in snaps[:-a.keep] if len(snaps) > a.keep else []:
        old.unlink()
    print(json.dumps({"manifest": str(dest), "files": len(files),
                      "refused": refused}, ensure_ascii=False))
    return 0


def cmd_verify(a):
    manifest = json.loads(Path(a.manifest).read_text(encoding="utf-8"))
    src = Path(a.dir)
    bad = []
    for rel, digest in manifest["files"].items():
        p = src / rel
        if not p.is_file() or hashlib.sha256(p.read_bytes()).hexdigest() != digest:
            bad.append(rel)
    print(json.dumps({"ok": not bad, "mismatched": bad,
                      "checked": len(manifest["files"])}, ensure_ascii=False))
    return 0 if not bad else 4


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--root", default=os.path.expanduser("~/workspace/fleet-dispatch"))
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("assign"); p.set_defaults(fn=cmd_assign)
    p.add_argument("--seat", required=True); p.add_argument("--title", required=True)
    p.add_argument("--request-id", required=True)
    p.add_argument("--prefix", default="F"); p.add_argument("--max-concurrent", type=int, default=3)
    p = sub.add_parser("update"); p.set_defaults(fn=cmd_update)
    p.add_argument("--code", required=True); p.add_argument("--status", required=True, choices=STATUSES)
    p.add_argument("--note"); p.add_argument("--result")
    p = sub.add_parser("reply"); p.set_defaults(fn=cmd_reply)
    p.add_argument("--code", required=True); p.add_argument("--note", required=True)
    p = sub.add_parser("list"); p.set_defaults(fn=cmd_list)
    p.add_argument("--seat"); p.add_argument("--status", choices=STATUSES)
    p = sub.add_parser("snapshot"); p.set_defaults(fn=cmd_snapshot)
    p.add_argument("--seat", required=True); p.add_argument("--dir", required=True)
    p.add_argument("--keep", type=int, default=30)
    p = sub.add_parser("verify"); p.set_defaults(fn=cmd_verify)
    p.add_argument("--manifest", required=True); p.add_argument("--dir", required=True)
    a = ap.parse_args()
    return a.fn(a)


if __name__ == "__main__":
    sys.exit(main())
