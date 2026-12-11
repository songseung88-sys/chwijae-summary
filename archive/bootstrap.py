"""Cloud Run entrypoint: serialize archive writes and preserve run status."""
import os
import runpy
import sys
import traceback
import time
import uuid
from datetime import datetime, timedelta, timezone, time as clock_time
from zoneinfo import ZoneInfo

KST = ZoneInfo("Asia/Seoul")
# The deployed job has a 30-minute task timeout and zero task retries.
# A crashed process cannot hold the lock forever; the lease outlasts the task.
LEASE_SECONDS = 35 * 60

def report(status, message):
    try:
        from google.cloud import firestore
        db=firestore.Client(project=os.getenv("GCP_PROJECT_ID") or None)
        args=sys.argv[1:]
        mode=args[args.index("--mode")+1] if "--mode" in args and args.index("--mode")+1<len(args) else "full"
        db.collection("archive_status").document(mode).set({
            "mode":mode,"status":status,
            "detail":str(message)[:1400],
            "updated_at":datetime.now(KST).isoformat(),
        },merge=True)
        print("ARCHIVE_BOOTSTRAP_STATUS",mode,status,flush=True)
    except Exception as ex:
        print("ARCHIVE_BOOTSTRAP_STATUS_WRITE_FAILED",
              type(ex).__name__,str(ex)[:450],file=sys.stderr,flush=True)

def can_acquire(payload, now):
    if not payload or not payload.get("owner"):
        return True
    expiry = payload.get("expires_at")
    # Fail closed on malformed existing leases; never overlap on bad data.
    return isinstance(expiry, datetime) and expiry.tzinfo is not None and expiry <= now

def acquire(db, owner):
    from google.cloud import firestore
    ref = db.collection("archive_control").document("writer_lease")
    @firestore.transactional
    def take(tx):
        now = datetime.now(timezone.utc)
        snapshot = ref.get(transaction=tx)
        if not can_acquire(snapshot.to_dict() if snapshot.exists else {}, now):
            return False
        tx.set(ref, {"owner": owner, "expires_at": now + timedelta(seconds=LEASE_SECONDS)})
        return True
    return take(db.transaction())

def release(db, owner):
    from google.cloud import firestore
    ref = db.collection("archive_control").document("writer_lease")
    @firestore.transactional
    def drop(tx):
        snapshot = ref.get(transaction=tx)
        if snapshot.exists and (snapshot.to_dict() or {}).get("owner") == owner:
            tx.delete(ref)
    drop(db.transaction())

def needs_full_sync(payload, now):
    now = now.astimezone(KST)
    cutoff = datetime.combine(now.date(), clock_time(2,16), tzinfo=KST)
    if now < cutoff:
        return False
    if not payload or payload.get("status") != "success":
        return True
    try:
        stamp = datetime.fromisoformat(payload["updated_at"])
        return stamp.tzinfo is None or stamp.astimezone(KST) < cutoff
    except (KeyError, TypeError, ValueError):
        return True

def run():
    from google.cloud import firestore
    db = firestore.Client(project=os.getenv("GCP_PROJECT_ID") or None)
    arguments = sys.argv[1:]
    scheduled = "--scheduled" in arguments
    arguments = [arg for arg in arguments if arg != "--scheduled"]
    owner = uuid.uuid4().hex
    # A scheduled overlap is recovered by the next log invocation. A manual
    # or deployment run must explicitly fail if it could not perform work.
    deadline = time.monotonic() + (0 if scheduled else 120)
    while not acquire(db, owner):
        if time.monotonic() >= deadline:
            print("ARCHIVE_WRITER_BUSY", flush=True)
            if scheduled:
                return
            raise RuntimeError("Archive writer busy; retry after existing execution completes")
        time.sleep(5)
    try:
        # Evaluate the heartbeat only under the same writer lease. A missed
        # 02:16 full reconciliation (including a skipped overlap) is recovered next time.
        if scheduled and arguments == ["--mode", "logs", "--days", "2"]:
            snap = db.collection("archive_status").document("full").get()
            if needs_full_sync(snap.to_dict() if snap.exists else {}, datetime.now(KST)):
                arguments = ["--mode", "full", "--days", "7"]
        sys.argv = ["/app/main.py"] + arguments
        report("started","Cloud Run entrypoint reached; starting Python archive module")
        try:
            runpy.run_path("/app/main.py",run_name="__main__")
        except BaseException:
            detail=traceback.format_exc()
            print(detail,file=sys.stderr,flush=True)
            report("failure",detail)
            raise
    finally:
        try:
            release(db, owner)
        except Exception as exc:
            # On release failure the finite lease still prevents overlap.
            print("ARCHIVE_WRITER_RELEASE_FAILED",type(exc).__name__,file=sys.stderr,flush=True)

if __name__=="__main__":
    run()
