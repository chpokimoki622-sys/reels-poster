"""Бот для Instagram Reels: берёт видео из папки на Яндекс.Диске (или из локальной папки) и выкладывает их на аккаунт.

Работает в GitHub Actions каждые 20 минут. Сам решает, пора ли публиковать: не чаще, чем нужно для
posts_per_day роликов в окне day_start..day_end. Все секреты (ключ Instagram, Telegram, ссылка на папку)
берутся из GitHub-секрета BOT_CONFIG и в репозитории не хранятся.

Команды:  python mellbot.py            обычный запуск (по темпу)
          python mellbot.py --now      выложить одно видео прямо сейчас
          python mellbot.py --dry-run  подготовить видео, но ничего не выкладывать
          python mellbot.py --check    проверить аккаунт и ключ Instagram
          python mellbot.py --status   показать, что уже выложено и что осталось"""
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from hashlib import sha1
from pathlib import Path

import yaml

BASE = Path(__file__).resolve().parent
GRAPH = "https://graph.facebook.com/v27.0"
YA = "https://cloud-api.yandex.net/v1/disk/public/resources"
EXT = {".mp4", ".mov", ".m4v", ".mkv", ".webm", ".avi"}
STATE_FILE = BASE / "state.json"
LOCK_FILE = BASE / "bot.lock"
WORK = BASE / "work"

for s in (sys.stdout, sys.stderr):
    try:
        s.reconfigure(encoding="utf-8")
    except Exception:
        pass
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s",
                    handlers=[logging.FileHandler(BASE / "bot.log", encoding="utf-8")] +
                             ([logging.StreamHandler()] if sys.stderr else []))
log = logging.getLogger("mellbot")

DEFAULTS = {
    "name": "MELLSTROY",
    "paused": False,
    "layout": "split",           # split — клип сверху, паркур Minecraft снизу; full — только клип
    "parkour_disk_dir": "disk:/reels_poster_parkour",
    "videos_source": "yandex",   # yandex — публичная папка Яндекс.Диска (videos_url), folder — папка на компьютере (videos_dir)
    "videos_url": "",
    "videos_disk_path": "disk:/Mellstroy",   # та же папка по пути на Диске — чтобы удалять выложенные видео
    "delete_posted": True,       # после публикации удалять видео с Яндекс.Диска навсегда (нужен ключ yandex_token)
    "yandex_token": "",
    "videos_dir": "",
    "tz_offset_hours": None,     # часовой пояс окна публикаций (Ташкент = 5); None — время компьютера
    "posts_per_day": 10,
    "day_start": "09:00",
    "day_end": "23:30",
    "min_seconds": 3,
    "max_seconds": 90,
    "order": "name",          # name | oldest | newest | random
    "move_posted": True,
    "low_left": 5,
    "captions": [""],
    "hashtags": "",
    "caption_prefix": "",        # первая строка каждой подписи (например «Twitch: ...»), потом всё остальное
    "cover_url": "",
    "instagram_user_id": "",
    "instagram_token": "",
    "telegram_token": "",
    "telegram_chat": "",
    "ffmpeg_dir": "",
}


def load_cfg():
    cfg = dict(DEFAULTS)
    cfg.update(yaml.safe_load(open(BASE / "config.yaml", encoding="utf-8")) or {})
    if os.environ.get("YANDEX_TOKEN", "").strip():  # отдельный GitHub-секрет с ключом Яндекс.Диска
        cfg["yandex_token"] = re.sub(r"\s+", "", os.environ["YANDEX_TOKEN"])
    secret = os.environ.get("BOT_CONFIG", "").strip()  # секретные значения из GitHub-секрета
    if secret:
        cfg.update({k: v for k, v in parse_secret(secret).items() if v not in (None, "")})
    return cfg


SECRET_KEYS = ("videos_url", "instagram_user_id", "instagram_token", "telegram_token", "telegram_chat", "yandex_token")


def parse_secret(text):
    """Секрет вставляют руками, и длинный ключ может перенестись на новую строку или разбиться пробелами.
    Поэтому известные поля читаются построчно: значение — всё до следующего поля, без пробелов и кавычек."""
    out = {}
    try:
        d = yaml.safe_load(text)
        if isinstance(d, dict):
            out.update(d)
    except yaml.YAMLError:
        pass
    marks = list(re.finditer(r"^[ \t]*(" + "|".join(SECRET_KEYS) + r")[ \t]*:", text, re.M))
    for i, m in enumerate(marks):
        end = marks[i + 1].start() if i + 1 < len(marks) else len(text)
        val = re.sub(r"\s+", "", text[m.end():end]).strip("\"'")
        if val:
            out[m.group(1)] = val
    return out


def now_local(cfg):
    off = cfg.get("tz_offset_hours")
    if off is None:
        return datetime.now()
    return (datetime.now(timezone.utc) + timedelta(hours=float(off))).replace(tzinfo=None)


def load_state():
    try:
        st = json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except Exception:
        st = {}
    st.setdefault("posted", [])
    st.setdefault("failed", {})
    st.setdefault("skipped", {})
    st.setdefault("notified", {})
    st.setdefault("last_post", None)
    st.setdefault("last_caption", None)
    return st


def save_state(st):
    st["posted"] = st["posted"][-1000:]
    if len(st.get("fpcache", {})) > 3000:
        st["fpcache"] = {}
    tmp = STATE_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(STATE_FILE)


def notify(cfg, text):
    tok, chat = cfg.get("telegram_token"), cfg.get("telegram_chat")
    if not tok or not chat:
        return
    try:
        data = urllib.parse.urlencode({"chat_id": chat, "text": f"{cfg['name']}: {text}"}).encode()
        urllib.request.urlopen(urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendMessage", data=data),
                               timeout=30).read()
    except Exception as e:
        log.warning("Telegram не ответил: %s", e)


# ---------- видео ----------

def tool(cfg, name):
    d = cfg.get("ffmpeg_dir")
    if d:
        for ext in ("", ".exe"):
            p = Path(d) / (name + ext)
            if p.exists():
                return str(p)
    p = shutil.which(name)
    if not p:
        raise RuntimeError(f"Не найден {name}. Установите ffmpeg: в PowerShell «winget install Gyan.FFmpeg», "
                           "затем перезапустите компьютер (или укажите папку в ffmpeg_dir).")
    return p


def fingerprint(path):
    size = path.stat().st_size
    h = sha1(str(size).encode())
    with open(path, "rb") as f:
        h.update(f.read(1 << 20))
        if size > (2 << 20):
            f.seek(-(1 << 20), 2)
            h.update(f.read(1 << 20))
    return h.hexdigest()[:20]


def natural_key(p):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", p.name)]


def _get_json(url, timeout=60):
    for n in range(4):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            if e.code in (429, 500, 502, 503) and n < 3:
                time.sleep(20 * (n + 1))  # Яндекс.Диск иногда просит подождать
                continue
            raise RuntimeError(f"Яндекс.Диск ответил {e.code} (проверьте ссылку на папку)") from None
        except OSError as e:
            if n == 3:
                raise RuntimeError(f"Яндекс.Диск недоступен: {e}") from None
            time.sleep(10 * (n + 1))


def _yandex_items(cfg):
    key = cfg["videos_url"]
    if not key:
        raise RuntimeError("Не задана ссылка на папку Яндекс.Диска (videos_url)")
    items, off = [], 0
    while True:
        q = urllib.parse.urlencode({"public_key": key, "limit": 200, "offset": off})
        emb = _get_json(f"{YA}?{q}").get("_embedded", {}).get("items", [])
        items += [i for i in emb if i.get("type") == "file"]
        if len(emb) < 200:
            return items
        off += 200


def _ts(s):
    try:
        return datetime.fromisoformat(str(s)).timestamp()
    except ValueError:
        return 0.0


def list_videos(cfg, st):
    """Ещё не выложенные видео в нужном порядке: [{id, name, size, mtime, path | ypath}]."""
    vids = []
    cache = st.setdefault("fpcache", {})
    if cfg["videos_source"] == "folder":
        d = Path(cfg["videos_dir"])
        if not d.is_dir():
            raise RuntimeError(f"Папка с видео не найдена: {d}")
        for p in d.iterdir():
            if p.is_file() and p.suffix.lower() in EXT and time.time() - p.stat().st_mtime > 30:
                key = f"{p.name}|{p.stat().st_size}|{int(p.stat().st_mtime)}"
                vids.append({"id": cache.get(key) or cache.setdefault(key, fingerprint(p)), "name": p.name,
                             "size": p.stat().st_size, "mtime": p.stat().st_mtime, "path": p})
    else:
        for i in _yandex_items(cfg):
            if Path(i["name"]).suffix.lower() not in EXT and not str(i.get("mime_type", "")).startswith("video/"):
                continue
            vid = i.get("md5") or sha1(f"{i['name']}|{i.get('size')}".encode()).hexdigest()
            vids.append({"id": vid[:20], "name": i["name"], "size": int(i.get("size") or 0),
                         "mtime": _ts(i.get("modified")), "ypath": i.get("path") or "/" + i["name"]})
    order = cfg["order"]
    if order == "oldest":
        vids.sort(key=lambda v: v["mtime"])
    elif order == "newest":
        vids.sort(key=lambda v: -v["mtime"])
    elif order == "random":
        random.shuffle(vids)
    else:
        vids.sort(key=lambda v: natural_key(Path(v["name"])))
    done = {p["id"] for p in st["posted"]}
    seen, out = set(), []
    for v in vids:  # одинаковые файлы под разными именами выкладываются один раз
        if v["id"] in done or v["id"] in st["skipped"] or st["failed"].get(v["id"], 0) >= 3 or v["id"] in seen:
            continue
        seen.add(v["id"])
        out.append(v)
    return out


def fetch(cfg, v):
    """Путь к файлу на диске. Для Яндекс.Диска скачивает его во временную папку. Возвращает (путь, скачан_ли)."""
    if "path" in v:
        return v["path"], False
    WORK.mkdir(exist_ok=True)
    dst = WORK / ("dl_" + v["id"] + Path(v["name"]).suffix.lower())
    q = urllib.parse.urlencode({"public_key": cfg["videos_url"], "path": v["ypath"]})
    last = None
    for n in range(3):
        try:
            href = _get_json(f"{YA}/download?{q}")["href"]
            with urllib.request.urlopen(urllib.request.Request(href, headers={"User-Agent": "Mozilla/5.0"}),
                                        timeout=300) as r, open(dst, "wb") as f:
                shutil.copyfileobj(r, f, 1 << 20)
            if dst.stat().st_size < 1000:
                raise RuntimeError("скачался пустой файл")
            return dst, True
        except (OSError, RuntimeError, KeyError) as e:
            last = e
            time.sleep(10 * (n + 1))
    dst.unlink(missing_ok=True)
    raise RuntimeError(f"Не удалось скачать видео с Яндекс.Диска: {last}")


def probe(cfg, path):
    r = subprocess.run([tool(cfg, "ffprobe"), "-v", "error", "-show_streams", "-show_format", "-of", "json", str(path)],
                       capture_output=True, text=True)
    if r.returncode:
        raise RuntimeError(f"Файл не читается: {r.stderr.strip()[:200]}")
    j = json.loads(r.stdout)
    v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), None)
    a = next((s for s in j.get("streams", []) if s.get("codec_type") == "audio"), None)
    if not v:
        raise RuntimeError("В файле нет видео")
    dur = float(j.get("format", {}).get("duration") or v.get("duration") or 0)
    rot = 0
    for sd in v.get("side_data_list", []) or []:
        if "rotation" in sd:
            rot = abs(int(float(sd["rotation"]))) % 360
    w, h = int(v["width"]), int(v["height"])
    if rot in (90, 270) or (v.get("tags", {}) or {}).get("rotate") in ("90", "270"):
        w, h = h, w
    return {"v": v.get("codec_name"), "a": a.get("codec_name") if a else None, "w": w, "h": h, "dur": dur,
            "size": int(j.get("format", {}).get("size") or path.stat().st_size), "rot": rot}


def is_vertical(i):
    return 0.54 <= i["w"] / i["h"] <= 0.58


def needs_transcode(i, cfg=None):
    if cfg is not None and cfg.get("layout") == "split":
        return True
    return (i["v"] != "h264" or (i["a"] and i["a"] != "aac") or not is_vertical(i) or i["rot"]
            or i["size"] > 90e6 or i["w"] < 720)


PARKOUR = BASE / "parkour"


def parkour_files(cfg):
    """Ролики с паркуром (нижняя половина кадра) — с Яндекс.Диска; в GitHub они хранятся в кэше между запусками."""
    PARKOUR.mkdir(exist_ok=True)
    have = {p.name: p for p in PARKOUR.glob("*.mp4") if p.stat().st_size > 100000}
    if cfg.get("yandex_token"):
        try:
            d = _ya(cfg, "GET", f"{YA_DISK}?" + urllib.parse.urlencode({"path": cfg["parkour_disk_dir"], "limit": 50}))
            for it in d.get("_embedded", {}).get("items", []):
                name = it.get("name", "")
                if it.get("type") != "file" or not name.endswith(".mp4"):
                    continue
                if name in have and have[name].stat().st_size == it.get("size"):
                    continue
                href = _ya(cfg, "GET", f"{YA_DISK}/download?" + urllib.parse.urlencode({"path": it["path"]}))["href"]
                with urllib.request.urlopen(href, timeout=600) as r, open(PARKOUR / name, "wb") as f:
                    shutil.copyfileobj(r, f, 1 << 20)
                have[name] = PARKOUR / name
                log.info("Скачал паркур %s (%.0f МБ)", name, have[name].stat().st_size / 1e6)
        except (RuntimeError, OSError) as e:
            log.warning("Не получил паркур с Диска: %s", e)
    return sorted(have.values())


def _duration(cfg, path):
    r = subprocess.run([tool(cfg, "ffprobe"), "-v", "error", "-show_entries", "format=duration", "-of",
                        "default=nw=1:nk=1", str(path)], capture_output=True, text=True)
    try:
        return float(r.stdout.strip())
    except ValueError:
        return 0.0


def compose_split(cfg, src, info, light=False):
    """1080x1920: сверху клип (обрезан по центру), снизу паркур из Minecraft с случайного места, звук — от клипа."""
    parts = parkour_files(cfg)
    if not parts:
        raise RuntimeError("Нет роликов с паркуром (папка reels_poster_parkour на Яндекс.Диске пуста)")
    bg = random.choice(parts)
    span = _duration(cfg, bg)
    off = random.uniform(0, max(0.0, span - info["dur"] - 1)) if span > info["dur"] + 1 else 0.0
    WORK.mkdir(exist_ok=True)
    out = WORK / (src.stem[:40] + "_split.mp4")
    half = "scale=1080:960:force_original_aspect_ratio=increase,crop=1080:960,setsar=1,fps=30"
    fc = f"[0:v]{half}[top];[1:v]{half}[bot];[top][bot]vstack=inputs=2[v]"
    kbps = 3500 if light else 6000
    cmd = [tool(cfg, "ffmpeg"), "-v", "error", "-y", "-i", str(src), "-ss", f"{off:.2f}", "-stream_loop", "-1",
           "-i", str(bg), "-filter_complex", fc, "-map", "[v]", "-map", "0:a?", "-t", f"{info['dur']:.2f}",
           "-c:v", "libx264", "-preset", "veryfast", "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p",
           "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k", "-bufsize", f"{2 * kbps}k", "-c:a", "aac", "-b:a", "128k",
           "-ar", "44100", "-ac", "2", "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode or not out.exists():
        raise RuntimeError(f"ffmpeg не смог склеить клип с паркуром: {r.stderr.strip()[:300]}")
    log.info("Склеил клип с паркуром (%s с %.0f с): %.1f МБ", bg.name, off, out.stat().st_size / 1e6)
    return out


def transcode(cfg, src, info, light=False):
    """Вертикальный ролик 1080x1920 (H.264 + AAC). Если исходник не вертикальный, кладёт его по центру на размытый фон.
    В формате split — клип сверху и паркур снизу."""
    if cfg.get("layout") == "split":
        return compose_split(cfg, src, info, light)
    WORK.mkdir(exist_ok=True)
    out = WORK / (src.stem[:40] + "_ig.mp4")
    if is_vertical(info):
        cmd_f = ["-vf", "scale=1080:1920:flags=lanczos,setsar=1,fps=30"]
    else:
        fc = ("[0:v]split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,boxblur=30:5[bg];"
              "[b]scale=1080:1920:force_original_aspect_ratio=decrease[fg];[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1,fps=30[v]")
        cmd_f = ["-filter_complex", fc, "-map", "[v]", "-map", "0:a?"]
    kbps = 3500 if light else 6000
    cmd = [tool(cfg, "ffmpeg"), "-v", "error", "-y", "-i", str(src), *cmd_f, "-c:v", "libx264", "-preset", "veryfast",
           "-profile:v", "main", "-level", "4.0", "-pix_fmt", "yuv420p", "-b:v", f"{kbps}k", "-maxrate", f"{kbps}k",
           "-bufsize", f"{2 * kbps}k", "-c:a", "aac", "-b:a", "128k", "-ar", "44100", "-ac", "2",
           "-movflags", "+faststart", str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode or not out.exists():
        raise RuntimeError(f"ffmpeg не смог обработать видео: {r.stderr.strip()[:300]}")
    log.info("Подготовил ролик: %.1f МБ", out.stat().st_size / 1e6)
    return out


# ---------- Instagram ----------

def _http(req, tok, timeout=120):
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore").replace(tok, "***")
        raise RuntimeError(f"Instagram API {e.code}: {body[:400]}") from None


def api(cfg, path, post=False, **params):
    tok = cfg["instagram_token"]
    params["access_token"] = tok
    q = urllib.parse.urlencode(params)
    req = urllib.request.Request(f"{GRAPH}/{path}", data=q.encode()) if post else \
        urllib.request.Request(f"{GRAPH}/{path}?{q}")
    return _http(req, tok)


def resolve_token(cfg):
    """В секрете может лежать долгосрочный ключ пользователя (из «Продлить маркер доступа»).
    Тогда берём из него вечный ключ страницы, к которой привязан наш Instagram. Ключ страницы оставляем как есть."""
    tok = cfg.get("instagram_token")
    if not tok or not cfg.get("instagram_user_id"):
        return
    q = urllib.parse.urlencode({"fields": "access_token,instagram_business_account", "limit": 100, "access_token": tok})
    try:
        d = _http(urllib.request.Request(f"{GRAPH}/me/accounts?{q}"), tok)
    except (RuntimeError, OSError):
        return  # это уже ключ страницы
    for p in d.get("data", []):
        if str((p.get("instagram_business_account") or {}).get("id")) == str(cfg["instagram_user_id"]) and p.get("access_token"):
            if os.environ.get("GITHUB_ACTIONS"):
                print(f"::add-mask::{p['access_token']}")  # чтобы ключ не попал в открытые логи
            cfg["instagram_token"] = p["access_token"]
            return


def upload_once(cfg, path, caption):
    data = Path(path).read_bytes()
    params = {"media_type": "REELS", "upload_type": "resumable", "caption": caption, "share_to_feed": "true"}
    if cfg.get("cover_url"):
        params["cover_url"] = cfg["cover_url"]
    c = api(cfg, f"{cfg['instagram_user_id']}/media", post=True, **params)
    cid = c["id"]
    uri = c.get("uri") or f"https://rupload.facebook.com/ig-api-upload/v27.0/{cid}"
    tok = cfg["instagram_token"]
    _http(urllib.request.Request(uri, data=data, headers={"Authorization": f"OAuth {tok}", "offset": "0",
                                                          "file_size": str(len(data))}), tok, timeout=900)
    st = None
    for _ in range(40):  # до ~10 минут, раз в 15 с
        st = api(cfg, cid, fields="status_code").get("status_code")
        if st in ("FINISHED", "ERROR", "EXPIRED"):
            break
        time.sleep(15)
    if st != "FINISHED":
        raise RuntimeError(f"Instagram не принял видео (статус {st})")
    return cid


def _ya(cfg, method, url, data=None, timeout=120):
    """Запрос к API Яндекс.Диска с нашим ключом. Возвращает JSON или {}."""
    tok = cfg["yandex_token"]
    req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"OAuth {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            return json.loads(body) if body else {}
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"Яндекс.Диск {e.code}: {e.read().decode('utf-8', 'ignore').replace(tok, '***')[:200]}") from None


YA_DISK = "https://cloud-api.yandex.net/v1/disk/resources"
TMP_DIR = "disk:/reels_poster_tmp"


def yandex_link(cfg, v, path):
    """Прямая ссылка на видео, которую Instagram скачает сам. Исходник берём прямо из папки; подготовленную копию
    сначала кладём во временную папку на Диске. Возвращает (ссылка, временный_путь_или_None)."""
    if path is None:
        disk_path = cfg["videos_disk_path"].rstrip("/") + "/" + v["ypath"].lstrip("/")
        tmp = None
    else:
        try:
            _ya(cfg, "PUT", f"{YA_DISK}?" + urllib.parse.urlencode({"path": TMP_DIR}))
        except RuntimeError as e:
            if "409" not in str(e):  # 409 — папка уже есть
                raise
        disk_path = tmp = f"{TMP_DIR}/{v['id']}.mp4"
        up = _ya(cfg, "GET", f"{YA_DISK}/upload?" + urllib.parse.urlencode({"path": disk_path, "overwrite": "true"}))
        with open(path, "rb") as f:
            urllib.request.urlopen(urllib.request.Request(up["href"], data=f.read(), method="PUT"), timeout=600).read()
    href = _ya(cfg, "GET", f"{YA_DISK}/download?" + urllib.parse.urlencode({"path": disk_path}))["href"]
    return href, tmp


def drop_tmp(cfg, tmp):
    if tmp:
        try:
            _ya(cfg, "DELETE", f"{YA_DISK}?" + urllib.parse.urlencode({"path": tmp, "permanently": "true"}))
        except RuntimeError as e:
            log.warning("Не удалил временный файл: %s", e)


def container_from_url(cfg, url, caption):
    """Instagram сам скачивает видео по ссылке — так проходят и длинные ролики, на которых прямая загрузка падает."""
    params = {"media_type": "REELS", "video_url": url, "caption": caption, "share_to_feed": "true"}
    if cfg.get("cover_url"):
        params["cover_url"] = cfg["cover_url"]
    cid = api(cfg, f"{cfg['instagram_user_id']}/media", post=True, **params)["id"]
    st = d = None
    time.sleep(30)  # Instagram сначала скачивает файл — раньше спрашивать незачем
    for _ in range(40):  # до ~14 минут, раз в 20 с: приложение Meta общее с мем-ботами, лишние запросы ни к чему
        d = api(cfg, cid, fields="status_code,status")
        st = d.get("status_code")
        if st in ("FINISHED", "ERROR", "EXPIRED"):
            break
        time.sleep(20)
    if st != "FINISHED":
        raise RuntimeError(f"Instagram не принял видео по ссылке (статус {st}: {(d or {}).get('status', '')})")
    return cid


def _publish_container(cfg, cid):
    mid = api(cfg, f"{cfg['instagram_user_id']}/media_publish", post=True, creation_id=cid)["id"]
    try:
        link = api(cfg, mid, fields="permalink").get("permalink", "")
    except Exception:
        link = ""
    return mid, link


def publish(cfg, src, info, caption, v=None):
    """Загружает и публикует. Возвращает (media_id, ссылка).
    Сначала — по ссылке с Яндекс.Диска (Instagram скачивает сам), потом прямой загрузкой с облегчённой копией."""
    path, tmp = src, []
    if needs_transcode(info, cfg):
        path = transcode(cfg, src, info)
        tmp.append(path)
    last = None
    try:
        if v is not None and "ypath" in v and cfg.get("yandex_token"):
            hosted = None
            try:
                url, hosted = yandex_link(cfg, v, None if path == src else path)
                return _publish_container(cfg, container_from_url(cfg, url, caption))
            except RuntimeError as e:
                last = e
                log.warning("По ссылке не вышло: %s", str(e)[:200])
            finally:
                drop_tmp(cfg, hosted)
        for n in (1, 2, 3):
            if n == 2:
                path = transcode(cfg, src, info, light=True)
                tmp.append(path)
            try:
                return _publish_container(cfg, upload_once(cfg, path, caption))
            except RuntimeError as e:
                last = e
                log.warning("Попытка %d не удалась: %s", n, str(e)[:200])
                if "190" in str(e)[:30] or "OAuth" in str(e)[:80]:  # ключ не работает — повтор не поможет
                    break
                time.sleep(5 * n)
        raise last
    finally:
        for p in tmp:
            try:
                Path(p).unlink()
            except OSError:
                pass


# ---------- темп и запуск ----------

def hm(s):
    h, m = str(s).split(":")
    return int(h) * 60 + int(m)


def pace(now, st, cfg):
    """(можно ли публиковать сейчас, причина)"""
    mins = now.hour * 60 + now.minute
    a, b = hm(cfg["day_start"]), hm(cfg["day_end"])
    if not a <= mins <= b:
        return False, f"вне окна публикаций ({cfg['day_start']}–{cfg['day_end']})"
    n = max(int(cfg["posts_per_day"]), 1)
    today = now.strftime("%Y-%m-%d")
    cnt = sum(1 for p in st["posted"] if p["ts"][:10] == today)
    if cnt >= n:
        return False, f"сегодня уже выложено {cnt} из {n}"
    gap = (b - a) / n * 0.9
    if st["last_post"]:
        passed = (now - datetime.fromisoformat(st["last_post"])).total_seconds() / 60
        if passed < gap:
            return False, f"рано: прошло {passed:.0f} мин из {gap:.0f}"
    return True, ""


def pick_caption(cfg, st):
    caps = [c for c in (cfg["captions"] or [""])] or [""]
    if len(caps) > 1:
        caps = [c for c in caps if c != st.get("last_caption")] or caps
    c = random.choice(caps)
    st["last_caption"] = c
    parts = [cfg.get("caption_prefix") or "", c, cfg["hashtags"] or ""]
    return "\n\n".join(x.strip() for x in parts if x and x.strip())


def delete_from_disk(cfg, v):
    """Удаляет выложенное видео с Яндекс.Диска навсегда (мимо Корзины). Ошибку только сообщает — повтора видео
    всё равно не будет: оно уже записано в state.json."""
    if "ypath" not in v or not cfg.get("delete_posted"):
        return
    tok = cfg.get("yandex_token")
    if not tok:
        return
    path = cfg["videos_disk_path"].rstrip("/") + "/" + v["ypath"].lstrip("/")
    q = urllib.parse.urlencode({"path": path, "permanently": "true"})
    req = urllib.request.Request(f"https://cloud-api.yandex.net/v1/disk/resources?{q}", method="DELETE",
                                 headers={"Authorization": f"OAuth {tok}"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            log.info("Видео удалено с Яндекс.Диска (%s)", r.status)
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "ignore").replace(tok, "***")[:200]
        log.warning("Не удалось удалить видео с Диска: %s %s", e.code, body)
        notify(cfg, f"не смог удалить с Диска {v['name']}: {e.code} {body}")
    except OSError as e:
        log.warning("Не удалось удалить видео с Диска: %s", e)


def archive(cfg, v, sub):
    """Локальная папка: переносит файл в подпапку posted/skipped. Для Яндекс.Диска ничего не нужно: учёт ведётся в state.json."""
    if "path" not in v or not cfg["move_posted"]:
        return
    path = v["path"]
    try:
        dst = Path(cfg["videos_dir"]) / sub
        dst.mkdir(exist_ok=True)
        target = dst / path.name
        if target.exists():
            target = dst / f"{path.stem}_{int(time.time())}{path.suffix}"
        shutil.move(str(path), str(target))
    except OSError as e:
        log.warning("Не смог переместить файл: %s", e)


def run(cfg, force=False, dry=False):
    st = load_state()
    now = now_local(cfg)
    if not force and not dry:
        ok, why = pace(now, st, cfg)
        if not ok:
            log.info("Пока не публикую: %s", why)
            return
    if not dry and (not cfg["instagram_token"] or not cfg["instagram_user_id"]):
        raise RuntimeError("Не заданы instagram_user_id или instagram_token (секрет BOT_CONFIG)")
    videos = list_videos(cfg, st)
    today = now.strftime("%Y-%m-%d")
    if not videos:
        log.info("В папке нет новых видео")
        if not dry and st["notified"].get("empty") != today:
            st["notified"]["empty"] = today
            save_state(st)
            notify(cfg, "в папке закончились видео, добавьте новые")
        return
    for v in videos[:8]:
        tag = "#" + v["id"][:6]
        src, downloaded = None, False
        try:
            try:
                src, downloaded = fetch(cfg, v)
                info = probe(cfg, src)
            except RuntimeError as e:
                st["failed"][v["id"]] = st["failed"].get(v["id"], 0) + 1
                log.warning("Видео %s не подошло: %s", tag, e)
                save_state(st)
                if st["failed"][v["id"]] >= 3:
                    notify(cfg, f"не получается обработать {v['name']}: {str(e)[:200]}")
                continue
            if not cfg["min_seconds"] <= info["dur"] <= cfg["max_seconds"]:
                why = f"длительность {info['dur']:.0f} с, нужно {cfg['min_seconds']}–{cfg['max_seconds']} с"
                log.info("Пропускаю видео %s: %s", tag, why)
                if not dry:
                    st["skipped"][v["id"]] = why
                    save_state(st)
                    archive(cfg, v, "skipped")
                    notify(cfg, f"пропустил {v['name']} ({why})")
                continue
            caption = pick_caption(cfg, st)
            if dry:
                print(f"Выложил бы: {v['name']} | {info['w']}x{info['h']} {info['v']}/{info['a']} {info['dur']:.0f} с "
                      f"{info['size'] / 1e6:.1f} МБ | подготовка: {'нужна' if needs_transcode(info, cfg) else 'не нужна'}\n"
                      f"Подпись: {caption!r} | Всего новых видео: {len(videos)}")
                return
            log.info("Публикую видео %s (%.0f с)", tag, info["dur"])
            try:
                mid, link = publish(cfg, src, info, caption, v)
            except Exception as e:
                st["failed"][v["id"]] = st["failed"].get(v["id"], 0) + 1
                save_state(st)
                log.error("Не вышло: %s", e)
                notify(cfg, f"не удалось выложить {v['name']}: {str(e)[:300]}")
                return
            ts = now_local(cfg).isoformat(timespec="seconds")
            st["posted"].append({"id": v["id"], "ts": ts})  # имён и ссылок в открытом репозитории не храним
            st["last_post"] = ts
            save_state(st)
            archive(cfg, v, "posted")
            delete_from_disk(cfg, v)
            left = len(videos) - 1
            log.info("Готово (в папке осталось %d)", left)
            if left <= cfg["low_left"] and st["notified"].get("low") != today:
                st["notified"]["low"] = today
                save_state(st)
                notify(cfg, f"в папке осталось {left} видео, пора добавить новые")
            return
        finally:
            if downloaded and src:
                Path(src).unlink(missing_ok=True)


def status(cfg):
    st = load_state()
    now = now_local(cfg)
    today = now.strftime("%Y-%m-%d")
    cnt = sum(1 for p in st["posted"] if p["ts"][:10] == today)
    print(f"Сегодня выложено: {cnt} из {cfg['posts_per_day']}")
    print(f"Всего выложено: {len(st['posted'])}; последнее: {st['last_post'] or 'ещё не было'}")
    try:
        print(f"Новых видео в папке: {len(list_videos(cfg, st))}")
    except RuntimeError as e:
        print(e)
    ok, why = pace(now, st, cfg)
    print("Следующий ролик: " + ("можно прямо сейчас (при ближайшем запуске)" if ok else why))
    if st["failed"]:
        print(f"Видео с ошибками (3 попытки): {sum(1 for v in st['failed'].values() if v >= 3)}")
    if st["skipped"]:
        print(f"Пропущено по длительности: {len(st['skipped'])}")


def check(cfg):
    d = api(cfg, str(cfg["instagram_user_id"]), fields="username,followers_count,media_count")
    print("Аккаунт:", d.get("username"), "| подписчиков:", d.get("followers_count"), "| публикаций:", d.get("media_count"))
    dbg = api(cfg, "debug_token", input_token=cfg["instagram_token"]).get("data", {})
    print("Ключ действителен:", dbg.get("is_valid"), "| тип:", dbg.get("type"),
          "| срок:", "бессрочный" if not dbg.get("expires_at") else datetime.fromtimestamp(dbg["expires_at"]))
    print("Право публикации:", "есть" if "instagram_content_publish" in (dbg.get("scopes") or []) else "НЕТ")
    if cfg["videos_source"] == "yandex":
        n = len(list_videos(cfg, load_state()))
        print(f"Папка Яндекс.Диска читается, новых видео: {n}")
        if cfg.get("delete_posted"):
            tok = cfg.get("yandex_token")
            if not tok:
                print("Удаление выложенных видео: ключа Яндекса нет (секрет YANDEX_TOKEN) — видео будут оставаться в папке")
            else:
                q = urllib.parse.urlencode({"path": cfg["videos_disk_path"], "limit": 0})
                try:
                    req = urllib.request.Request(f"https://cloud-api.yandex.net/v1/disk/resources?{q}",
                                                 headers={"Authorization": f"OAuth {tok}"})
                    with urllib.request.urlopen(req, timeout=60) as r:
                        print("Удаление выложенных видео: ключ Яндекса работает, папка", json.load(r).get("path"))
                except urllib.error.HTTPError as e:
                    print("Удаление выложенных видео: ключ Яндекса НЕ работает,", e.code)


def preview(cfg):
    """Пробный кадр и 8-секундный кусок нового формата из первого видео — на Яндекс.Диск (reels_poster_preview)."""
    st = load_state()
    v = list_videos(cfg, st)[0]
    src, downloaded = fetch(cfg, v)
    try:
        info = dict(probe(cfg, src), dur=8.0)
        out = transcode(cfg, src, info)
        jpg = WORK / "preview.jpg"
        subprocess.run([tool(cfg, "ffmpeg"), "-v", "error", "-y", "-ss", "3", "-i", str(out), "-frames:v", "1",
                        "-q:v", "3", str(jpg)], check=True)
        try:
            _ya(cfg, "PUT", f"{YA_DISK}?" + urllib.parse.urlencode({"path": "disk:/reels_poster_preview"}))
        except RuntimeError as e:
            if "409" not in str(e):
                raise
        for f in (jpg, out):
            name = "preview.jpg" if f == jpg else "preview.mp4"
            up = _ya(cfg, "GET", f"{YA_DISK}/upload?" + urllib.parse.urlencode(
                {"path": f"disk:/reels_poster_preview/{name}", "overwrite": "true"}))
            urllib.request.urlopen(urllib.request.Request(up["href"], data=f.read_bytes(), method="PUT"),
                                   timeout=600).read()
        print("Превью загружено в disk:/reels_poster_preview (preview.jpg, preview.mp4)")
    finally:
        if downloaded:
            Path(src).unlink(missing_ok=True)


def main():
    args = set(sys.argv[1:])
    ci = bool(os.environ.get("GITHUB_ACTIONS"))
    cfg = load_cfg()
    try:
        if "--due" in args:  # для GitHub: стоит ли вообще запускать остальные шаги (ffmpeg, скачивание)
            ok, why = pace(now_local(cfg), load_state(), cfg)
            ok = ok or os.environ.get("MODE", "auto") not in ("", "auto")
            if not cfg["instagram_token"] or not cfg["instagram_user_id"]:
                ok, why = False, "секрет BOT_CONFIG ещё не заполнен — бот ждёт настройки"
            if cfg.get("paused") and os.environ.get("MODE", "auto") in ("", "auto"):
                ok, why = False, "бот на паузе (paused: true в config.yaml)"
            print("due=" + str(ok).lower(), "|", why or "пора")
            if os.environ.get("GITHUB_OUTPUT"):
                with open(os.environ["GITHUB_OUTPUT"], "a") as f:
                    f.write("due=" + str(ok).lower() + "\n")
            return
        if "--status" in args:
            return status(cfg)
        if "--preview" in args:
            return preview(cfg)
        resolve_token(cfg)
        if "--check" in args:
            return check(cfg)
        if not ci:
            if LOCK_FILE.exists() and time.time() - LOCK_FILE.stat().st_mtime < 45 * 60 and "--dry-run" not in args:
                log.info("Другой запуск ещё идёт — выхожу")
                return
            LOCK_FILE.write_text(str(os.getpid()))
        run(cfg, force="--now" in args, dry="--dry-run" in args)
    except Exception as e:
        log.error("Ошибка: %s", e)
        notify(cfg, f"ошибка бота: {str(e)[:300]}")
        sys.exit(0 if ci else 1)  # в GitHub не краснеем, чтобы не сыпались письма: об ошибке сообщит Telegram
    finally:
        try:
            LOCK_FILE.unlink()
        except OSError:
            pass


if __name__ == "__main__":
    main()
