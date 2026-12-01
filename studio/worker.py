"""Serve queued jobs from the table, one at a time.

The website cannot reach this pod and never will - there is no inbound
port and no reason to open one. So work arrives the other way round:
somebody inserts a row, and when this pod is awake it comes looking.

    python -m studio.worker --once        # take one job and stop
    python -m studio.worker               # keep taking jobs
    python -m studio.worker --max 20      # ... up to twenty, then stop

Three kinds of job, cheapest first:

    propose   read an uploaded picture, write the prompt for one like it
              (no GPU at all - a model call and some ffmpeg)
    describe  words in, one picture out
    swap      an uploaded picture with its character replaced

Each runs with every gate answered by the pipeline itself
(--unattended), because nobody is sitting in front of it. A gate with
no declared default raises rather than waiting, so the worst case is a
job marked failed in a few seconds, not a GPU billing all night with
nobody watching.

Needs, in the environment:

    SUPABASE_URL           https://<ref>.supabase.co
    SUPABASE_SERVICE_KEY   the private key, from Project Settings ->
                           API Keys. Called "secret" (sb_secret_...) on
                           a new project and "service_role" on an older
                           one; either works. It bypasses every rule in
                           setup/jobs.sql, so it belongs on the pod
                           alone - never in the website repo, and never
                           in a screenshot
    STUDIO_POD_ID          optional; defaults to the RunPod pod id
    STUDIO_NOTIFY_URL      optional; anything that accepts a POST body,
                           such as an ntfy.sh topic
"""
import argparse
import json
import os
import socket
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

UPLOADS = "uploads"
RESULTS = "results"
IMG_OK = {".png", ".jpg", ".jpeg", ".webp"}
# A job that cannot finish in this long is wedged, not slow. An image
# is seconds of GPU; ten minutes is already a hundred times that.
JOB_TIMEOUT = 600


def env(name, default=None, required=False):
    """A plain variable, or the RunPod Secret of the same name.

    RunPod does not hand a secret to the container under the name you
    gave it - a secret called FOO arrives as RUNPOD_SECRET_FOO. So
    setting it the obvious way and finding nothing is the obvious
    mistake, and this is where it gets absorbed. The rest of the repo
    does the same dance in shell."""
    v = os.environ.get(name) or os.environ.get(f"RUNPOD_SECRET_{name}")
    v = v or default
    if required and not v:
        sys.exit(f"{name} is not set (nor RUNPOD_SECRET_{name}). See the "
                 f"docstring at the top of this file for what the worker "
                 f"needs.")
    return v


class Api:
    """Supabase over plain HTTP. No SDK: the pod stays dependency-free,
    the way the dashboard is."""

    def __init__(self, url, key):
        self.url = url.rstrip("/")
        self.key = key
        self.ctx = ssl.create_default_context()

    def _call(self, method, path, body=None, ctype="application/json",
              extra=None, raw=False):
        req = urllib.request.Request(f"{self.url}{path}", method=method)
        req.add_header("apikey", self.key)
        req.add_header("Authorization", f"Bearer {self.key}")
        if body is not None:
            data = body if isinstance(body, bytes) else json.dumps(body).encode()
            req.add_header("Content-Type", ctype)
            req.data = data
        for k, v in (extra or {}).items():
            req.add_header(k, v)
        try:
            with urllib.request.urlopen(req, timeout=60,
                                        context=self.ctx) as r:
                payload = r.read()
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", "replace")[:400]
            raise RuntimeError(f"{method} {path} -> {e.code}: {detail}")
        if raw:
            return payload
        return json.loads(payload) if payload else None

    def claim(self, pod):
        """One queued job, marked running, atomically. The skip-locked
        lives in the SQL function - doing it here would race."""
        rows = self._call("POST", "/rest/v1/rpc/claim_job",
                          {"worker": pod})
        if isinstance(rows, list):
            return rows[0] if rows else None
        return rows or None

    def patch(self, job_id, fields):
        self._call("PATCH", f"/rest/v1/jobs?id=eq.{job_id}", fields,
                   extra={"Prefer": "return=minimal"})

    def get(self, bucket, path, dest):
        data = self._call("GET", f"/storage/v1/object/{bucket}/{path}",
                          raw=True)
        dest.write_bytes(data)
        return dest

    def put(self, bucket, path, src):
        ctype = {".png": "image/png", ".jpg": "image/jpeg",
                 ".jpeg": "image/jpeg", ".webp": "image/webp"}.get(
                     src.suffix.lower(), "application/octet-stream")
        self._call("POST", f"/storage/v1/object/{bucket}/{path}",
                   src.read_bytes(), ctype,
                   extra={"x-upsert": "true"})
        return path


def sh(cmd, log):
    """Run a stage of the studio, with its output kept next to the job
    so a failure can be read afterwards rather than guessed at."""
    with open(log, "ab") as fh:
        fh.write(("$ " + " ".join(cmd) + "\n\n").encode())
        fh.flush()
        p = subprocess.run(cmd, stdout=fh, stderr=subprocess.STDOUT,
                           timeout=JOB_TIMEOUT)
    if p.returncode:
        tail = Path(log).read_text(encoding="utf-8", errors="replace")
        raise RuntimeError(tail.strip()[-600:] or
                           f"exited {p.returncode}")


def newest_image(d):
    pics = [f for f in d.rglob("*") if f.suffix.lower() in IMG_OK]
    if not pics:
        return None
    return max(pics, key=lambda f: f.stat().st_mtime)


# --------------------------------------------------------------- jobs
def do_describe(job, work, log):
    prompt = (job.get("prompt") or "").strip()
    if not prompt:
        raise ValueError("a describe job needs a prompt")
    sh([sys.executable, "-m", "studio.main", "new", work.name,
        "--describe", prompt, "--until", "images",
        "--unattended", "--no-dashboard"], log)
    out = newest_image(work / "keyframes") or newest_image(work)
    if not out:
        raise RuntimeError("the run finished but produced no image")
    return out, None


def do_swap(job, work, log, api):
    src = job.get("source_path")
    if not src:
        raise ValueError("a swap job needs an uploaded picture")
    local = api.get(UPLOADS, src, work / f"source{Path(src).suffix or '.png'}")
    refs = work / "refs"
    refs.mkdir(exist_ok=True)
    who = (job.get("character") or "").strip()
    ref = job.get("reference_path")
    if ref:
        api.get(UPLOADS, ref, refs / f"ref{Path(ref).suffix or '.png'}")
    elif who and (Path("presets") / f"{who}.png").exists():
        (refs / f"{who}.png").write_bytes(
            (Path("presets") / f"{who}.png").read_bytes())
    else:
        raise ValueError(f"no reference picture for {who or 'the character'}")
    sh([sys.executable, "-m", "studio.main", "new", work.name,
        "--image", str(local), "--refs", str(refs),
        "--brief", (job.get("prompt") or f"replace the character with {who}"),
        "--until", "images", "--unattended", "--no-dashboard"], log)
    out = newest_image(work / "keyframes") or newest_image(work)
    if not out:
        raise RuntimeError("the run finished but produced no image")
    return out, None


def do_propose(job, work, log, api):
    src = job.get("source_path")
    if not src:
        raise ValueError("a propose job needs an uploaded picture")
    local = api.get(UPLOADS, src, work / f"source{Path(src).suffix or '.png'}")
    report = work / "analysis.md"
    cmd = [sys.executable, "-m", "studio.analyse", "image", str(local),
           "--out", str(report)]
    if (job.get("prompt") or "").strip():
        cmd += ["--about", job["prompt"].strip()]
    sh(cmd, log)
    if not report.exists():
        raise RuntimeError("the reader finished but wrote no report")
    return None, report.read_text(encoding="utf-8", errors="replace")


def serve(api, job, root):
    """Run one claimed job. Never raises: a job that fails is a row
    marked failed, not a worker that stops serving the queue."""
    jid = job["id"]
    work = Path(root) / f"job_{jid.replace('-', '')[:12]}"
    work.mkdir(parents=True, exist_ok=True)
    log = work / "worker.log"
    started = time.time()
    print(f"  {jid[:8]}  {job['kind']}  ...", flush=True)
    try:
        if job["kind"] == "describe":
            out, text = do_describe(job, work, log)
        elif job["kind"] == "swap":
            out, text = do_swap(job, work, log, api)
        elif job["kind"] == "propose":
            out, text = do_propose(job, work, log, api)
        else:
            raise ValueError(f"unknown kind {job['kind']!r}")

        fields = {"status": "done", "result_text": text}
        if out is not None:
            key = f"{jid}/{out.name}"
            api.put(RESULTS, key, out)
            fields["result_path"] = key
        api.patch(jid, fields)
        print(f"  {jid[:8]}  done in {time.time() - started:.0f}s", flush=True)
        return True
    except subprocess.TimeoutExpired:
        _fail(api, jid, "This one took too long and was stopped.",
              f"timed out after {JOB_TIMEOUT}s")
        print(f"  {jid[:8]}  timed out", flush=True)
    except ValueError as e:
        # Something wrong with the request itself. The submitter can
        # act on this, so it is the one case where they see the words.
        _fail(api, jid, str(e)[:200], str(e))
        print(f"  {jid[:8]}  rejected: {str(e)[:200]}", flush=True)
    except Exception as e:                       # noqa: BLE001 - see docstring
        _fail(api, jid, "The studio could not finish this one.", str(e))
        print(f"  {jid[:8]}  failed: {str(e)[:200]}", flush=True)
    return False


def _fail(api, jid, short, detail):
    """Two messages, two audiences. The short one is for whoever sent
    the job; the long one names commands and paths on this pod, so it
    goes in the column the browser is not granted."""
    api.patch(jid, {"status": "failed", "error": short,
                    "error_detail": detail[:4000]})


def notify(url, text):
    if not url:
        return
    try:
        req = urllib.request.Request(url, data=text.encode(), method="POST")
        urllib.request.urlopen(req, timeout=10).close()
    except Exception as e:                       # noqa: BLE001
        print(f"  (could not notify: {e})", flush=True)


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--root", default="projects",
                    help="where job working folders are made")
    ap.add_argument("--once", action="store_true",
                    help="take at most one job, then stop")
    ap.add_argument("--max", type=int, default=0,
                    help="stop after this many jobs (0 = no limit). The "
                         "cheap stand-in for a spend ceiling: set it to "
                         "what you are willing to pay for in one sitting")
    ap.add_argument("--poll", type=float, default=15.0,
                    help="seconds between looks at an empty queue")
    ap.add_argument("--idle-exit", type=float, default=0.0,
                    help="stop after this many seconds with nothing to "
                         "do (0 = wait forever)")
    a = ap.parse_args()

    api = Api(env("SUPABASE_URL", required=True),
              env("SUPABASE_SERVICE_KEY", required=True))
    pod = env("STUDIO_POD_ID") or env("RUNPOD_POD_ID") or socket.gethostname()
    hook = env("STUDIO_NOTIFY_URL")
    limit = 1 if a.once else a.max

    print(f"\n  worker {pod} watching the queue"
          + (f", up to {limit} job(s)" if limit else "")
          + f"\n  every {a.poll:.0f}s\n", flush=True)

    done = idle_since = 0
    while True:
        try:
            job = api.claim(pod)
        except Exception as e:                   # noqa: BLE001
            # The table being unreachable is not a reason to die - the
            # pod may have outlived a network blip.
            print(f"  cannot reach the queue: {str(e)[:200]}", flush=True)
            job = None
            time.sleep(min(60.0, a.poll * 4))
            continue

        if job is None:
            if a.once:
                print("  nothing queued\n", flush=True)
                return
            idle_since = idle_since or time.time()
            if a.idle_exit and time.time() - idle_since > a.idle_exit:
                print(f"  idle for {a.idle_exit:.0f}s, stopping\n", flush=True)
                return
            time.sleep(a.poll)
            continue

        idle_since = 0
        ok = serve(api, job, a.root)
        done += 1
        notify(hook, f"job {job['id'][:8]} ({job['kind']}) "
                     f"{'done' if ok else 'failed'}")
        if limit and done >= limit:
            print(f"\n  served {done} job(s), stopping\n", flush=True)
            return


if __name__ == "__main__":
    main()
