"""Take a finished project and put it on the public site.

The website is a static site on a CDN. It has no backend, it cannot
reach the pod, and that is deliberate - nothing a visitor does should be
able to touch the GPU. So the link between the studio and the site is
not a request. It is a file:

    python -m studio.publish ramayana_16 --out ../agentic-studio-website

That writes a web-sized copy of the final cut and a poster frame into
the site's media/ folder, and merges one entry into its public.json.
You then commit and push, and the CDN serves it. Slow, manual, and
impossible to attack - which for one person publishing a few clips a
week is the right trade.

Re-running it for the same project replaces that entry rather than
adding a second one, so fixing a title is just running it again.

What it does not do: push. That stays yours.
"""
import argparse
import json
import shutil
import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

# The site is read on phones over mobile data. A 1080p master is the
# wrong thing to serve there, and the long edge is capped rather than
# the width because plenty of these are 9:16.
LONG_EDGE = 960
CRF = 26
VID = (".mp4", ".webm", ".mov", ".mkv", ".m4v")


def sh(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode:
        sys.exit(f"\n  {cmd[0]} failed:\n{(r.stderr or '').strip()[-1500:]}\n")
    return r.stdout


def probe(path):
    out = sh(["ffprobe", "-v", "error", "-select_streams", "v:0",
              "-show_entries", "stream=width,height,r_frame_rate",
              "-show_entries", "format=duration", "-of", "json", str(path)])
    d = json.loads(out)
    st = d["streams"][0]
    num, den = (st["r_frame_rate"].split("/") + ["1"])[:2]
    return {"width": int(st["width"]), "height": int(st["height"]),
            "fps": float(num) / float(den or 1),
            "seconds": float(d["format"]["duration"])}


def has_audio(path):
    out = sh(["ffprobe", "-v", "error", "-select_streams", "a:0",
              "-show_entries", "stream=codec_type", "-of", "json", str(path)])
    return bool(json.loads(out).get("streams"))


def find_final(pdir):
    """The audio pass writes <name>_final.mp4 beside <name>.mp4, so the
    one with sound is the one to prefer. A run stopped before the audio
    stage has only the silent cut, which is still worth publishing."""
    fin = pdir / "final"
    if not fin.is_dir():
        return None
    for name in (f"{pdir.name}_final.mp4", f"{pdir.name}.mp4"):
        if (fin / name).exists():
            return fin / name
    vids = [f for f in fin.iterdir() if f.suffix.lower() in VID]
    return max(vids, key=lambda f: f.stat().st_mtime) if vids else None


def read_json(path, default=None):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return default


def describe(pdir):
    """A title and one line about the clip, from what the run already
    decided. The planner writes both; a one-shot run has neither, and
    then the project name is all there is."""
    plan = read_json(pdir / "2_plan.json", {}) or {}
    state = read_json(pdir / "state.json", {}) or {}
    title = (plan.get("title") or "").strip()
    note = (plan.get("logline") or plan.get("style_line") or "").strip()
    if not title:
        title = pdir.name.replace("_", " ").replace("-", " ").strip()
    return title, note, (state.get("style") or "").strip()


def made_on(video, pdir):
    for p in (video, pdir / "state.json"):
        try:
            return date.fromtimestamp(p.stat().st_mtime).isoformat()
        except OSError:
            pass
    return date.today().isoformat()


def encode(src, dst, long_edge, crf):
    """One H.264 file that every browser plays, with the moov atom at
    the front so it starts before it has finished downloading. Without
    +faststart a phone shows a black frame until the whole file lands."""
    scale = (f"scale=w={long_edge}:h={long_edge}"
             ":force_original_aspect_ratio=decrease:force_divisible_by=2")
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(src),
           "-vf", scale,
           "-c:v", "libx264", "-profile:v", "high", "-pix_fmt", "yuv420p",
           "-crf", str(crf), "-preset", "slow",
           "-movflags", "+faststart"]
    cmd += (["-c:a", "aac", "-b:a", "96k"] if has_audio(src) else ["-an"])
    cmd.append(str(dst))
    sh(cmd)


def poster(src, dst, long_edge, at):
    scale = (f"scale=w={long_edge}:h={long_edge}"
             ":force_original_aspect_ratio=decrease:force_divisible_by=2")
    sh(["ffmpeg", "-y", "-v", "error", "-ss", f"{at:.2f}", "-i", str(src),
        "-vf", scale, "-frames:v", "1", "-q:v", "80", str(dst)])


def merge(manifest, entry):
    """Newest first, one entry per project. Replacing rather than
    appending is what makes 'run it again to fix the title' work."""
    data = read_json(manifest, None) or {}
    clips = [c for c in (data.get("clips") or [])
             if c.get("id") != entry["id"]]
    clips.append(entry)
    clips.sort(key=lambda c: (c.get("made") or "", c.get("id") or ""),
               reverse=True)
    return {"updated": datetime.now().astimezone().isoformat(timespec="seconds"),
            "clips": clips}


def main():
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("project", help="project name under --root")
    ap.add_argument("--out", default="",
                    help="the website repo (the folder holding index.html). "
                         "Left out, it publishes to <project>/publish/ "
                         "instead, which the dashboard can serve - that is "
                         "the right choice on the pod, where the site repo "
                         "is not checked out")
    ap.add_argument("--staging", action="store_true",
                    help="treat --out as a drop folder rather than the "
                         "website repo")
    ap.add_argument("--root", default="projects")
    ap.add_argument("--slug", default="",
                    help="file name on the site; defaults to the project name")
    ap.add_argument("--title", default="", help="override the planner's title")
    ap.add_argument("--note", default="", help="override the one-line caption")
    ap.add_argument("--long-edge", type=int, default=LONG_EDGE)
    ap.add_argument("--crf", type=int, default=CRF,
                    help="lower is better and bigger (18 to 30)")
    ap.add_argument("--poster-at", type=float, default=0.0,
                    help="seconds into the clip; 0 picks 10%% in")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    pdir = Path(a.root) / a.project
    if not pdir.is_dir():
        sys.exit(f"no project at {pdir}")
    # Staging lives inside the project on purpose: the dashboard serves
    # anything under a project at /files/<project>/..., so the two files
    # can be downloaded from the browser you are already looking at,
    # rather than hunted for over SSH.
    staging = a.staging or not a.out
    site = Path(a.out) if a.out else (pdir / "publish")
    if not staging and not (site / "index.html").exists():
        sys.exit(f"{site} does not look like the website repo "
                 f"(no index.html in it).\n"
                 f"  Leave --out off to publish to {pdir / 'publish'} "
                 f"instead.")

    src = find_final(pdir)
    if not src:
        sys.exit(f"{pdir}/final/ has no video in it - has the run finished?")

    info = probe(src)
    title, note, style = describe(pdir)
    title = a.title or title
    note = a.note or note
    slug = (a.slug or a.project).strip().strip("/")
    at = a.poster_at or max(0.2, info["seconds"] * 0.1)

    media = site / "media"
    vid_rel = f"media/{slug}.mp4"
    pos_rel = f"media/{slug}-poster.webp"

    print(f"\n  {src}")
    print(f"  {info['width']}x{info['height']}, {info['seconds']:.1f}s, "
          f"{info['fps']:.0f}fps, {src.stat().st_size / 1e6:.1f} MB")
    print(f"  title: {title}")
    if note:
        print(f"  note:  {note}")
    print(f"  -> {vid_rel}\n  -> {pos_rel}")

    if a.dry_run:
        print("\n  dry run, nothing written\n")
        return

    media.mkdir(parents=True, exist_ok=True)
    encode(src, media / f"{slug}.mp4", a.long_edge, a.crf)
    poster(src, media / f"{slug}-poster.webp", a.long_edge, at)
    web = probe(media / f"{slug}.mp4")

    entry = {"id": slug, "title": title, "note": note,
             "src": vid_rel, "poster": pos_rel,
             "seconds": round(web["seconds"], 1),
             "fps": round(web["fps"]),
             "width": web["width"], "height": web["height"],
             "style": style, "made": made_on(src, pdir)}
    manifest = site / "public.json"
    manifest.write_text(
        json.dumps(merge(manifest, entry), indent=2) + "\n",
        encoding="utf-8")

    size = (media / f"{slug}.mp4").stat().st_size / 1e6
    print(f"\n  wrote {web['width']}x{web['height']}, {size:.1f} MB")
    print(f"  manifest: {manifest}\n")

    if not staging:
        print(f"  now, in {site}:")
        print(f"    git add public.json {vid_rel} {pos_rel}")
        print(f"    git commit -m \"Publish {slug}\"")
        print(f"    git push\n")
        return

    # On the pod there is no site repo and no push, so the last mile is
    # a download. Print real URLs when the dashboard can serve them.
    import os
    pod = os.environ.get("RUNPOD_POD_ID")
    tok = os.environ.get("STUDIO_DASH_TOKEN")
    try:
        inside = site.resolve().relative_to(pdir.resolve())
    except ValueError:
        inside = None
    print("  download these, then drop them into the website repo:")
    for rel in (f"{slug}.mp4", f"{slug}-poster.webp", "public.json"):
        where = (media if rel.endswith((".mp4", ".webp")) else site) / rel
        if inside is not None and pod and tok:
            part = str(where.resolve().relative_to(pdir.resolve())
                       ).replace("\\", "/")
            print(f"    https://{pod}-8765.proxy.runpod.net"
                  f"/files/{pdir.name}/{part}?key={tok}")
        else:
            print(f"    {where}")
    print(f"\n  public.json here holds only {slug}. In the repo, add its one"
          f"\n  entry to the existing clips list rather than replacing the"
          f"\n  file - or run this again with --out pointing at the repo.\n")


if __name__ == "__main__":
    main()
