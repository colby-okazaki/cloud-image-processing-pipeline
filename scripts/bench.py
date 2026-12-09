"""Throughput and chaos tests against the local Docker stack. Standard library only.

    docker compose up -d --wait
    # 500 camera-sized JPEGs (see gen_images.py)
    docker compose run --rm --no-deps -v "$PWD/scripts:/scripts:ro" -v /tmp/bench-images:/out \\
      worker python /scripts/gen_images.py 500 /out

    python3 scripts/bench.py throughput /tmp/bench-images --workers 1 2 4
    python3 scripts/bench.py chaos /tmp/bench-images --workers 4 --kill-every 3 --crash-rate 0.05

throughput: runs the batch once per worker count and reports images per minute, measured
from the batch being queued to the last job finishing (timestamps from Postgres).

chaos: runs the batch while SIGKILLing a random worker every few seconds (and restarting it),
with workers also set to crash right after the S3 write and before the Postgres update at
the given rate. Then checks for lost results (jobs not done), duplicated results (a job
completed twice, or extra result objects) and wrong results (any result that differs from
the crash-free throughput run, byte for byte).

once: runs one batch against whatever API_URL points at, such as the AWS deployment, with
whatever workers are running there, and verifies every result:

    API_URL=http://<instance-ip>/api python3 scripts/bench.py once /tmp/bench-images --count 100

Results are written to bench-results/ (gitignored) as JSON.
"""
import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import random
import re
import struct
import subprocess
import sys
import threading
import time
import urllib.request
from datetime import datetime

API = os.environ.get("API_URL", "http://localhost:8000")
MAX_SIZE = 1024
OUT_DIR = "bench-results"
TERMINAL = {"done", "partial_failure", "failed"}


# ---------- helpers ----------

def sh(*args: str, env: dict | None = None, check: bool = True) -> str:
    r = subprocess.run(args, capture_output=True, text=True, env={**os.environ, **(env or {})})
    if check and r.returncode != 0:
        sys.exit(f"command failed: {' '.join(args)}\n{r.stderr}")
    return r.stdout


def api(method: str, path: str, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(f"{API}{path}", data=data, method=method,
                                 headers={"Content-Type": "application/json"} if data else {})
    with urllib.request.urlopen(req, timeout=60) as r:
        return json.loads(r.read())


def awslocal(*args: str) -> str:
    return sh("docker", "compose", "exec", "-T", "localstack", "awslocal", *args)


def jpeg_size(data: bytes) -> tuple[int, int]:
    i = 2
    while i < len(data):
        marker, length = data[i + 1], struct.unpack(">H", data[i + 2:i + 4])[0]
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + length
    raise ValueError("no JPEG frame header")


def expected_size(w: int, h: int) -> tuple[int, int]:
    scale = min(MAX_SIZE / w, MAX_SIZE / h, 1.0)  # same rule as worker/app/processing.py
    return (w, h) if scale == 1.0 else (max(1, round(w * scale)), max(1, round(h * scale)))


def worker_ids() -> list[str]:
    return sh("docker", "compose", "ps", "-a", "-q", "worker").split()


def set_workers(n: int, crash_rate: float = 0.0) -> None:
    """Fresh worker containers (so their logs cover only this run)."""
    sh("docker", "compose", "up", "-d", "--no-deps", "--force-recreate", "--scale", f"worker={n}", "worker",
       env={"CHAOS_CRASH_AFTER_RESULT_WRITE": str(crash_rate)})
    deadline = time.time() + 60
    while time.time() < deadline:
        logs = sh("docker", "compose", "logs", "--no-color", "worker")
        if logs.count("started, polling") >= n:
            return
        time.sleep(0.5)
    sys.exit("workers did not start")


def worker_logs() -> str:
    return sh("docker", "compose", "logs", "--no-color", "worker")


# ---------- one batch ----------

def run_batch(images: str, manifest: dict, label: str) -> dict:
    names = sorted(manifest)
    batch = api("POST", "/batches", {
        "files": [{"filename": n, "content_type": "image/jpeg", "size": os.path.getsize(os.path.join(images, n))}
                  for n in names],
        "operation": "resize", "params": {"max_width": MAX_SIZE, "max_height": MAX_SIZE},
    })
    bid = batch["batch_id"]

    def upload(target):
        with open(os.path.join(images, target["filename"]), "rb") as f:
            body = f.read()
        req = urllib.request.Request(target["upload_url"], data=body, method="PUT",
                                     headers={"Content-Type": target["content_type"]})
        urllib.request.urlopen(req, timeout=120).read()
        return len(body)

    t0 = time.time()
    with cf.ThreadPoolExecutor(16) as pool:
        uploaded = sum(pool.map(upload, batch["uploads"]))
    upload_s = time.time() - t0
    api("POST", f"/batches/{bid}/confirm")
    print(f"[{label}] batch {bid}: {len(names)} images, {uploaded / 1e6:.0f} MB uploaded in {upload_s:.1f}s; processing...")

    deadline = time.time() + 30 * 60
    while True:
        status = api("GET", f"/batches/{bid}")
        if status["status"] in TERMINAL:
            break
        if time.time() > deadline:
            sys.exit(f"batch {bid} did not finish in 30 minutes: {status['counts']}")
        time.sleep(0.5)

    # Server-side timing: from the batch being queued to the last job completing. A job's
    # updated_at is set in the same statement as its completed_at.
    finished = [datetime.fromisoformat(j["updated_at"]) for j in status["jobs"] if j["status"] == "done"]
    if not finished:
        sys.exit(f"batch {bid} finished with no completed jobs: {status['counts']}")
    process_s = (max(finished) - datetime.fromisoformat(status["queued_at"])).total_seconds()
    return {"batch_id": bid, "images": len(names), "upload_mb": round(uploaded / 1e6, 1),
            "upload_s": round(upload_s, 1), "process_s": round(process_s, 2),
            "images_per_min": round(len(names) / process_s * 60), "status": status}


def verify_results(bid: str, manifest: dict) -> dict:
    """Downloads every result; returns {filename: (sha256, size)} and the problems found."""
    results = api("GET", f"/batches/{bid}/results")["results"]

    def fetch(r):
        with urllib.request.urlopen(r["download_url"], timeout=60) as resp:
            data = resp.read()
        return r["filename"], hashlib.sha256(data).hexdigest(), jpeg_size(data)

    with cf.ThreadPoolExecutor(16) as pool:
        fetched = list(pool.map(fetch, results))
    hashes, wrong_size = {}, []
    for name, digest, size in fetched:
        hashes[name] = digest
        if size != expected_size(*manifest[name]):
            wrong_size.append(name)
    return {"hashes": hashes, "wrong_size": wrong_size}


def cleanup(bid: str) -> None:
    """Delete the batch's objects so LocalStack's storage doesn't grow across runs."""
    awslocal("s3", "rm", f"s3://pipeline-uploads/uploads/{bid}/", "--recursive", "--quiet")
    awslocal("s3", "rm", f"s3://pipeline-results/results/{bid}/", "--recursive", "--quiet")


def save(name: str, data: dict) -> str:
    os.makedirs(OUT_DIR, exist_ok=True)
    path = os.path.join(OUT_DIR, name)
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    return path


def load_manifest(images: str) -> dict:
    with open(os.path.join(images, "manifest.json")) as f:
        return json.load(f)


# ---------- commands ----------

def throughput(args) -> None:
    manifest = load_manifest(args.images)
    runs, reference = [], None
    for rep in range(1, args.repeat + 1):
        for n in args.workers:
            label = f"{n} worker{'s' if n > 1 else ''}, run {rep}/{args.repeat}"
            set_workers(n)
            r = run_batch(args.images, manifest, label)
            v = verify_results(r["batch_id"], manifest)
            done = r["status"]["counts"].get("done", 0)
            # Processing is deterministic, so every run must produce byte-identical results.
            same = reference is None or v["hashes"] == reference
            ok = done == r["images"] and not v["wrong_size"] and same
            print(f"[{label}] {r['images_per_min']} images/min ({r['process_s']}s), "
                  f"{done}/{r['images']} done, results {'verified' if ok else 'WRONG'}")
            if not ok:
                sys.exit(f"wrong sizes: {v['wrong_size'][:5]}, identical to earlier runs: {same}")
            reference = v["hashes"]
            save("reference-hashes.json", reference)  # crash-free results, for the chaos comparison
            cleanup(r["batch_id"])
            runs.append({"workers": n, "run": rep,
                         **{k: r[k] for k in ("images", "upload_mb", "upload_s", "process_s", "images_per_min")}})

    summary = []
    for n in args.workers:
        secs = sorted(r["process_s"] for r in runs if r["workers"] == n)
        median = secs[len(secs) // 2]
        summary.append({"workers": n, "median_s": median, "min_s": secs[0], "max_s": secs[-1],
                        "images_per_min": round(len(manifest) / median * 60)})
    base = summary[0]["images_per_min"]
    path = save("throughput.json", {"cpu": os.cpu_count(), "max_size": MAX_SIZE, "summary": summary, "runs": runs})
    print(f"\nmedian of {args.repeat} run(s), {len(manifest)} images each")
    print("workers  median s  (min-max)      images/min  speedup")
    for s in summary:
        print(f"{s['workers']:>7}  {s['median_s']:>8}  ({s['min_s']}-{s['max_s']})  {s['images_per_min']:>10}"
              f"  {s['images_per_min'] / base:>6.1f}x")
    print(f"saved {path}")


def chaos(args) -> None:
    manifest = load_manifest(args.images)
    ref_path = os.path.join(OUT_DIR, "reference-hashes.json")
    if not os.path.exists(ref_path):
        sys.exit("run the throughput test first: it records the crash-free results to compare against")
    with open(ref_path) as f:
        reference = json.load(f)

    set_workers(args.workers, args.crash_rate)
    project = json.loads(sh("docker", "compose", "config", "--format", "json"))["name"]
    stop = threading.Event()
    kills = []

    def killer():
        while not stop.wait(random.uniform(0.5, 1.5) * args.kill_every):
            running = sh("docker", "ps", "-q", "--filter", "label=com.docker.compose.service=worker",
                         "--filter", f"label=com.docker.compose.project={project}").split()
            if running:
                victim = random.choice(running)
                sh("docker", "kill", "-s", "KILL", victim, check=False)
                kills.append(time.time())

    def restarter():
        # Bring back workers that were killed or crashed, like a process supervisor would.
        while not stop.wait(1):
            for cid in worker_ids():
                if sh("docker", "inspect", "-f", "{{.State.Running}}", cid, check=False).strip() == "false":
                    sh("docker", "start", cid, check=False)

    threads = [threading.Thread(target=killer, daemon=True), threading.Thread(target=restarter, daemon=True)]
    for t in threads:
        t.start()
    try:
        r = run_batch(args.images, manifest, f"chaos, {args.workers} workers")
    finally:
        stop.set()
        for t in threads:
            t.join()
    logs = worker_logs()  # before recreating the workers, which discards their logs
    report = chaos_report(args, r, logs, kills, reference, manifest)
    set_workers(args.workers)  # leave normal, crash-free workers running
    cleanup(r["batch_id"])

    path = save("chaos.json", report)
    print()
    for k, v in report.items():
        print(f"  {k:<40} {v}")
    print(f"saved {path}")
    bad = report["lost"] + report["completed_twice"] + report["extra_result_objects"] + \
        report["results_differing_from_crash_free_run"] + report["wrong_size"]
    sys.exit(1 if bad else 0)


def chaos_report(args, r: dict, logs: str, kills: list, reference: dict, manifest: dict) -> dict:
    bid = r["batch_id"]
    jobs = {j["id"]: j for j in api("GET", f"/batches/{bid}")["jobs"]}
    total = len(jobs)
    # Lost: never reached a final state. A job that crashed on every one of its attempts is
    # not lost: it is marked failed with the reason, and reported separately.
    lost = [j for j in jobs.values() if j["status"] not in ("done", "failed")]
    retry_limit = [j for j in jobs.values() if j["status"] == "failed"]
    retries = sum(j["attempts"] for j in jobs.values()) - total

    done_lines = re.findall(r"job ([0-9a-f-]{36}) done in", logs)
    completions = {}
    for job_id in done_lines:
        if job_id in jobs:
            completions[job_id] = completions.get(job_id, 0) + 1
    completed_twice = [j for j, c in completions.items() if c > 1]
    injected = len([m for m in re.findall(r"chaos: crashing after S3 write.*?\(job ([0-9a-f-]{36})\)", logs) if m in jobs])
    skipped = len([m for m in re.findall(r"job ([0-9a-f-]{36}) skipped: done", logs) if m in jobs])
    redriven = len([m for m in re.findall(r"job ([0-9a-f-]{36}) redriven from the dead-letter queue", logs) if m in jobs])

    objects = awslocal("s3api", "list-objects-v2", "--bucket", "pipeline-results", "--prefix", f"results/{bid}/",
                       "--query", "Contents[].Key", "--output", "json")
    keys = json.loads(objects) or []
    v = verify_results(bid, manifest)
    differs = [n for n, h in v["hashes"].items() if reference.get(n) != h]
    dlq = json.loads(awslocal("sqs", "get-queue-attributes", "--queue-url",
                              "http://localhost:4566/000000000000/pipeline-jobs-dlq",
                              "--attribute-names", "ApproximateNumberOfMessages", "--output", "json"))
    return {
        "images": total, "workers": args.workers, "kill_every_s": args.kill_every, "crash_rate": args.crash_rate,
        "worker_kills": len(kills), "crashes_between_s3_and_postgres": injected,
        "total_crashes": len(kills) + injected,
        "retries": retries, "duplicate_deliveries_skipped": skipped, "redriven_from_dlq": redriven,
        "completed": total - len(lost) - len(retry_limit), "failed_at_retry_limit": len(retry_limit),
        "lost": len(lost), "completed_twice": len(completed_twice),
        "result_objects": len(keys), "extra_result_objects": max(0, len(keys) - total),
        "results_differing_from_crash_free_run": len(differs), "wrong_size": len(v["wrong_size"]),
        "dlq_messages": int(dlq["Attributes"]["ApproximateNumberOfMessages"]),
        "process_s": r["process_s"], "images_per_min": r["images_per_min"], "batch_id": bid,
    }


def once(args) -> None:
    manifest = load_manifest(args.images)
    if args.count:
        manifest = dict(sorted(manifest.items())[:args.count])
    r = run_batch(args.images, manifest, f"{len(manifest)} images")
    v = verify_results(r["batch_id"], manifest)
    done = r["status"]["counts"].get("done", 0)
    ok = done == r["images"] and not v["wrong_size"]
    print(f"{r['images_per_min']} images/min ({r['process_s']}s), {done}/{r['images']} done, "
          f"results {'verified' if ok else 'WRONG'}")
    path = save("once.json", {"api": API, "max_size": MAX_SIZE, "verified": ok,
                              **{k: r[k] for k in ("batch_id", "images", "upload_mb", "upload_s",
                                                   "process_s", "images_per_min")}})
    print(f"saved {path}")
    if not ok:
        sys.exit(f"wrong sizes: {v['wrong_size'][:5]}")


def main() -> None:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    t = sub.add_parser("throughput")
    t.add_argument("images")
    t.add_argument("--workers", type=int, nargs="+", default=[1, 2, 4])
    t.add_argument("--repeat", type=int, default=1, help="runs per worker count; the median is reported")
    c = sub.add_parser("chaos")
    c.add_argument("images")
    c.add_argument("--workers", type=int, default=4)
    c.add_argument("--kill-every", type=float, default=3.0, help="average seconds between worker kills")
    c.add_argument("--crash-rate", type=float, default=0.05,
                   help="chance per job that a worker crashes between the S3 write and the Postgres update")
    o = sub.add_parser("once")
    o.add_argument("images")
    o.add_argument("--count", type=int, help="use only the first N images")
    args = p.parse_args()
    {"throughput": throughput, "chaos": chaos, "once": once}[args.cmd](args)


if __name__ == "__main__":
    main()
