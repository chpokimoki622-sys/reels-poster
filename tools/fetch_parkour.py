"""Один раз: находит на YouTube бесплатный геймплей «паркур в Minecraft» (с пометкой no copyright / free to use),
готовит из него нижнюю половину кадра 1080x960 без звука и кладёт на Яндекс.Диск (disk:/reels_poster_parkour)."""
import json
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from pathlib import Path

TOK = re.sub(r"\s+", "", os.environ.get("YANDEX_TOKEN", ""))
DIR = "disk:/reels_poster_parkour"
OUT = Path("parkour_out")
OUT.mkdir(exist_ok=True)
QUERIES = sys.argv[1:] or ["minecraft parkour gameplay no copyright free to use",
                           "minecraft parkour no copyright gameplay for tiktok"]
OK_WORDS = ("no copyright", "copyright free", "free to use", "royalty free", "без авторских")


def ya(method, url, data=None):
    req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"OAuth {TOK}"})
    try:
        with urllib.request.urlopen(req, timeout=600) as r:
            b = r.read()
            return json.loads(b) if b else {}
    except urllib.error.HTTPError as e:
        if e.code == 409:
            return {}
        raise


def run(cmd):
    print("+", " ".join(cmd)[:200], flush=True)
    return subprocess.run(cmd, capture_output=True, text=True)


found = []
for q in QUERIES:
    r = run(["yt-dlp", "--flat-playlist", "-J", f"ytsearch12:{q}"])
    if r.returncode:
        print("search failed:", r.stderr[-800:])
        continue
    for e in json.loads(r.stdout).get("entries", []):
        title = (e.get("title") or "")
        dur = e.get("duration") or 0
        print(f"  {e.get('id')} | {dur:>5}s | {title[:90]}")
        if 300 <= dur <= 3 * 3600 and any(w in title.lower() for w in OK_WORDS) and e["id"] not in [f[0] for f in found]:
            found.append((e["id"], title, dur))
print("candidates:", len(found))

done = 0
for vid, title, dur in found:
    if done >= 3:
        break
    raw = OUT / f"{vid}.mp4"
    r = None
    for client in ("tv_simply", "web_safari", "ios", "mweb", "android_vr"):
        r = run(["yt-dlp", "--extractor-args", f"youtube:player_client={client}", "-f",
                 "bv*[height<=1080][ext=mp4]/bv*[height<=1080]/b[height<=1080]/b", "--download-sections", "*120-780",
                 "-o", str(raw), f"https://www.youtube.com/watch?v={vid}"])
        if r.returncode == 0 and raw.exists():
            break
        print("  client", client, "failed:", r.stderr.strip().splitlines()[-1][:160] if r.stderr.strip() else "?")
    if r.returncode or not raw.exists():
        print("download failed:", vid, r.stderr[-600:])
        continue
    out = OUT / f"parkour_{done + 1}.mp4"
    vf = "scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,fps=30,setsar=1"
    r = run(["ffmpeg", "-v", "error", "-y", "-i", str(raw), "-an", "-vf", vf, "-c:v", "libx264", "-preset", "veryfast",
             "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart", str(out)])
    if r.returncode:
        print("ffmpeg failed:", r.stderr[-400:])
        continue
    print(f"ready {out.name}: {out.stat().st_size / 1e6:.0f} MB from {vid} «{title}»")
    if TOK:
        ya("PUT", "https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({"path": DIR}))
        path = f"{DIR}/{out.name}"
        up = ya("GET", "https://cloud-api.yandex.net/v1/disk/resources/upload?" +
                urllib.parse.urlencode({"path": path, "overwrite": "true"}))
        with open(out, "rb") as f:
            urllib.request.urlopen(urllib.request.Request(up["href"], data=f.read(), method="PUT"), timeout=900).read()
        print("uploaded to", path, "| source:", f"https://www.youtube.com/watch?v={vid}")
    done += 1
if done == 0:
    print("YouTube не отдал — пробую Internet Archive")
    q = urllib.parse.urlencode({"q": "minecraft parkour gameplay AND mediatype:movies", "fl[]": "identifier",
                                "rows": 25, "output": "json"})
    try:
        ids = [d["identifier"] for d in json.load(urllib.request.urlopen(
            f"https://archive.org/advancedsearch.php?{q}", timeout=60))["response"]["docs"]]
    except Exception as e:
        ids = []
        print("archive search failed:", e)
    for ident in ids:
        if done >= 2:
            break
        try:
            meta = json.load(urllib.request.urlopen(f"https://archive.org/metadata/{ident}", timeout=60))
        except Exception as e:
            print("meta failed", ident, e)
            continue
        lic = (meta.get("metadata", {}).get("licenseurl") or "")
        title = meta.get("metadata", {}).get("title", "")
        mp4s = [f for f in meta.get("files", []) if f.get("name", "").endswith(".mp4") and 5e6 < int(f.get("size", 0)) < 1.5e9]
        print(f"  {ident} | {title[:70]} | license={lic or '-'} | mp4={len(mp4s)}")
        if not mp4s:
            continue
        f0 = sorted(mp4s, key=lambda f: -int(f.get("size", 0)))[0]
        raw = OUT / f"ia_{done}.mp4"
        url = f"https://archive.org/download/{ident}/{urllib.parse.quote(f0['name'])}"
        r = run(["ffmpeg", "-v", "error", "-y", "-ss", "60", "-t", "660", "-i", url, "-an", "-vf",
                 "scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,fps=30,setsar=1",
                 "-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p", "-movflags", "+faststart",
                 str(OUT / f"parkour_ia_{done + 1}.mp4")])
        out = OUT / f"parkour_ia_{done + 1}.mp4"
        if r.returncode or not out.exists() or out.stat().st_size < 1e6:
            print("ffmpeg failed:", r.stderr[-300:])
            continue
        print(f"ready {out.name}: {out.stat().st_size / 1e6:.0f} MB from archive.org/{ident} «{title}» {lic}")
        if TOK:
            ya("PUT", "https://cloud-api.yandex.net/v1/disk/resources?" + urllib.parse.urlencode({"path": DIR}))
            up = ya("GET", "https://cloud-api.yandex.net/v1/disk/resources/upload?" +
                    urllib.parse.urlencode({"path": f"{DIR}/{out.name}", "overwrite": "true"}))
            with open(out, "rb") as fh:
                urllib.request.urlopen(urllib.request.Request(up["href"], data=fh.read(), method="PUT"), timeout=900).read()
            print("uploaded", out.name)
        done += 1
print("done:", done)
