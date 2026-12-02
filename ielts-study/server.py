#!/usr/bin/env python3
"""IELTS 私人学习站的本地服务。serve / check / init-db 只用 Python 标准库（3.9+）。

  python3 server.py serve [--port 8770]       启动学习站（只监听 127.0.0.1）
  python3 server.py check <material_id>       校验 .ielts/study/<material_id>/material.json
  python3 server.py init-db                   按 SKILL.md 里的建表语句初始化数据库
  .ielts/tts/venv/bin/python server.py audio <material_id> [--force] [--only word] [--say-voice 名字]
                                              合成逐句、逐词、语法例句音频。录音句用 Kokoro；
                                              指定过 macOS 语音后，单词和语法例句改用它
  python3 server.py voices                    列出 macOS 已安装的英语语音

在工作区根目录运行。数据目录默认是当前目录下的 .ielts/，可用环境变量 IELTS_HOME 覆盖。
学习材料由 Claude 按 SKILL.md 的格式写进 .ielts/study/<material_id>/material.json；
单词复习进度和难句 / 语法标记写进 SQLite（study_words、study_marks）。
"""

import argparse
import json
import os
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP = "ielts-study"
HERE = Path(__file__).resolve().parent
IELTS_HOME = Path(os.environ.get("IELTS_HOME") or Path.cwd() / ".ielts").expanduser().resolve()
DB_PATH = IELTS_HOME / "ielts.db"
STUDY_DIR = IELTS_HOME / "study"
TTS_HOME = IELTS_HOME / "tts"
ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
KEY_RE = re.compile(r"^[a-z0-9-]{1,40}$")
AUDIO_RE = re.compile(r"^[a-z0-9-]{1,80}\.wav$")
TIME_FMT = "%Y-%m-%d %H:%M:%S"

VOICES = {"bf_emma", "bf_isabella", "bf_alice", "bf_lily", "bm_george", "bm_lewis", "bm_daniel",
          "bm_fable", "af_sarah", "af_heart", "af_bella", "am_michael", "am_adam"}
DEFAULT_VOICE = "bf_emma"
WORD_VOICE = "bf_emma"
# 单词复习的间隔（天），下标是 box。box 0 = 没学过，box >= MASTERED_BOX 算掌握。
INTERVALS = [0, 1, 2, 4, 7, 15, 30]
MASTERED_BOX = 4
MARK_KINDS = ("sentence", "grammar")
MARK_STATUS = ("hard", "done")


# ---------------------------------------------------------------- 数据库

def load_schema():
    text = (HERE / "SKILL.md").read_text(encoding="utf-8")
    m = re.search(r"^-- schema:begin\n(.*?)^-- schema:end", text, re.S | re.M)
    if not m:
        raise SystemExit("SKILL.md 里找不到 -- schema:begin / -- schema:end")
    return m.group(1)


def ensure_home():
    IELTS_HOME.mkdir(parents=True, exist_ok=True)
    ignore = IELTS_HOME / ".gitignore"
    if not ignore.exists():
        ignore.write_text("*\n", encoding="utf-8")


def connect():
    ensure_home()
    conn = sqlite3.connect(str(DB_PATH), timeout=10)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def init_db():
    with connect() as conn:
        conn.executescript(load_schema())


def now_str(delta_days=0):
    return (datetime.now() + timedelta(days=delta_days)).strftime(TIME_FMT)


# ---------------------------------------------------------------- 材料读取与校验

class MaterialError(Exception):
    pass


def material_dir(material_id):
    if not ID_RE.match(material_id or ""):
        raise MaterialError("material_id 只能包含字母、数字、- 和 _")
    return STUDY_DIR / material_id


def load_material(material_id):
    path = material_dir(material_id) / "material.json"
    if not path.is_file():
        raise MaterialError("找不到学习材料：%s" % path)
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise MaterialError("material.json 不是合法 JSON：%s" % e)


def word_key(word):
    return re.sub(r"\s+", " ", str(word).strip().lower())


def slug(text):
    return re.sub(r"[^a-z0-9]+", "-", str(text).lower()).strip("-")[:60] or "x"


def spoken_word(word):
    # "deliver / delivery" → "deliver, delivery"
    return re.sub(r"\s*/\s*", ", ", str(word).strip())


def sentence_voice(material, sentence):
    voice = sentence.get("voice") or (material.get("voices") or {}).get(sentence.get("speaker"))
    return voice or DEFAULT_VOICE


def audio_jobs(material):
    """(文件名, 朗读文本, Kokoro 音色, 语速, 类别)。服务端和合成命令共用同一套命名。
    类别：sentence = 原文录音句，word = 单词，grammar = 原文以外的语法例句。"""
    jobs = []
    for s in material.get("sentences") or []:
        jobs.append(("s-%s.wav" % s.get("no"), s.get("text", ""), sentence_voice(material, s), 1.0, "sentence"))
    for w in material.get("words") or []:
        jobs.append(("w-%s.wav" % slug(w.get("word", "")), spoken_word(w.get("word", "")), WORD_VOICE, 0.9, "word"))
    for g in material.get("grammar") or []:
        for i, ex in enumerate(g.get("examples") or [], 1):
            if not ex.get("sentence"):
                jobs.append(("g-%s-%d.wav" % (g.get("id"), i), ex.get("en", ""), DEFAULT_VOICE, 0.95, "grammar"))
    return jobs


# ---------------------------------------------------------------- macOS 系统语音

CONFIG_PATH = STUDY_DIR / "config.json"
# say 的语速（词 / 分钟）：单词放慢一点，例句接近自然语速
SAY_RATE = {"word": 150, "grammar": 175}


def load_config():
    try:
        return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def save_config(cfg):
    STUDY_DIR.mkdir(parents=True, exist_ok=True)
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def say_voices():
    """macOS 上已安装的英语语音：[(名字, 地区)]。不是 macOS 时返回空列表。"""
    import subprocess
    try:
        out = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return []
    voices = []
    for line in out.splitlines():
        m = re.match(r"^(.*?)\s+([a-z]{2,3}_[A-Za-z0-9]+)\s+#", line)
        item = (m.group(1).strip(), m.group(2)) if m else None
        if item and item[1].startswith("en_") and item not in voices:
            voices.append(item)
    return voices


def say_to_wav(text, voice, rate, path):
    import subprocess
    subprocess.run(["say", "-v", voice, "-r", str(rate), "--file-format=WAVE",
                    "--data-format=LEI16@24000", "-o", str(path), text], check=True)


def validate_material(m, material_id):
    errors, warnings = [], []

    def err(msg):
        errors.append(msg)

    if not isinstance(m, dict):
        return ["顶层必须是 JSON 对象"], [], {}
    if m.get("id") != material_id:
        err("id 必须和目录名一致：%r ≠ %r" % (m.get("id"), material_id))
    if not str(m.get("title") or "").strip():
        err("缺少 title")
    for speaker, voice in (m.get("voices") or {}).items():
        if voice not in VOICES:
            err("voices 里 %s 的音色 %r 不存在" % (speaker, voice))

    sentences = m.get("sentences")
    nos = set()
    if not isinstance(sentences, list) or not sentences:
        err("sentences 必须是非空数组")
        sentences = []
    for i, s in enumerate(sentences, 1):
        where = "sentences[%d]" % i
        no = s.get("no")
        if not isinstance(no, int) or no < 1:
            err("%s 的 no 必须是正整数" % where)
        elif no in nos:
            err("%s 的 no=%d 重复" % (where, no))
        nos.add(no)
        if not str(s.get("text") or "").strip():
            err("%s 缺少 text" % where)
        if not str(s.get("zh") or "").strip():
            warnings.append("%s 没有中文翻译 zh" % where)
        if s.get("voice") and s["voice"] not in VOICES:
            err("%s 的音色 %r 不存在" % (where, s["voice"]))
    text_by_no = {s.get("no"): str(s.get("text") or "") for s in sentences}
    all_text = " ".join(text_by_no.values()).lower()

    words = m.get("words") or []
    keys = set()
    for i, w in enumerate(words, 1):
        where = "words[%d]" % i
        word = str(w.get("word") or "").strip()
        if not word or not str(w.get("meaning") or "").strip():
            err("%s 必须有 word 和 meaning" % where)
            continue
        k = word_key(word)
        if k in keys:
            err("%s 的单词 %r 重复" % (where, word))
        keys.add(k)
        if "dict" in w and not (isinstance(w["dict"], str) and w["dict"].strip()):
            err("%s 的 dict 必须是非空字符串" % where)
        ref = w.get("sentence")
        if ref is not None and ref not in nos:
            err("%s 引用的 sentence=%r 不存在" % (where, ref))
        elif ref is not None and w.get("example") and \
                w["example"].lower().rstrip(".?!") not in text_by_no[ref].lower():
            warnings.append("%s 的 example 不是第 %s 句里的原话" % (where, ref))
        first = re.split(r"\s*/\s*", word)[0].lower()
        if first.split(" ")[0] not in all_text:
            warnings.append("%s 的 %r 在原文里没出现" % (where, word))

    gids = set()
    for i, g in enumerate(m.get("grammar") or [], 1):
        where = "grammar[%d]" % i
        gid = g.get("id")
        if not isinstance(gid, str) or not KEY_RE.match(gid):
            err("%s 的 id 只能用小写字母、数字和 -" % where)
        elif gid in gids:
            err("%s 的 id %r 重复" % (where, gid))
        gids.add(gid)
        for field in ("title", "explain"):
            if not str(g.get(field) or "").strip():
                err("%s 缺少 %s" % (where, field))
        examples = g.get("examples") or []
        if not examples:
            warnings.append("%s 没有例句" % where)
        for j, ex in enumerate(examples, 1):
            if not str(ex.get("en") or "").strip():
                err("%s.examples[%d] 缺少 en" % (where, j))
            ref = ex.get("sentence")
            if ref is not None and ref not in nos:
                err("%s.examples[%d] 引用的 sentence=%r 不存在" % (where, j, ref))
        for j, p in enumerate(g.get("practice") or [], 1):
            if not str(p.get("q") or "").strip() or not str(p.get("a") or "").strip():
                err("%s.practice[%d] 必须有 q 和 a" % (where, j))

    for i, t in enumerate(m.get("tips") or [], 1):
        if not str(t.get("title") or "").strip() or not str(t.get("body") or "").strip():
            err("tips[%d] 必须有 title 和 body" % i)

    summary = {"sentences": len(sentences), "words": len(words),
               "grammar": len(m.get("grammar") or []), "tips": len(m.get("tips") or [])}
    return errors, warnings, summary


def list_materials():
    """返回 (能用的材料, 校验失败的材料)。失败的会在页面上提示，不会被悄悄忽略。"""
    out, broken = [], []
    if not STUDY_DIR.is_dir():
        return out, broken
    for d in STUDY_DIR.iterdir():
        if not ID_RE.match(d.name) or not (d / "material.json").is_file():
            continue
        try:
            m = load_material(d.name)
            errors = validate_material(m, d.name)[0]
        except MaterialError as e:
            errors = [str(e)]
        if errors:
            broken.append({"id": d.name, "errors": errors[:5]})
            continue
        out.append(m)
    out.sort(key=lambda m: (str(m.get("created_at") or ""), m["id"]), reverse=True)
    return out, broken


def attach_audio(m):
    adir = material_dir(m["id"]) / "audio"
    have = {p.name for p in adir.glob("*.wav")} if adir.is_dir() else set()
    names = {}
    for name, *_ in audio_jobs(m):
        names[name] = name in have
    for s in m.get("sentences") or []:
        name = "s-%s.wav" % s.get("no")
        s["audio"] = name if names.get(name) else None
    for w in m.get("words") or []:
        name = "w-%s.wav" % slug(w.get("word", ""))
        w["audio"] = name if names.get(name) else None
        w["key"] = word_key(w.get("word", ""))
    for g in m.get("grammar") or []:
        for i, ex in enumerate(g.get("examples") or [], 1):
            name = "g-%s-%d.wav" % (g.get("id"), i)
            ex["audio"] = name if names.get(name) else None
    return m


# ---------------------------------------------------------------- 学习进度

def word_state(row):
    if row is None:
        return {"box": 0, "due_at": None, "reviews": 0, "lapses": 0, "status": "new"}
    status = "mastered" if row["box"] >= MASTERED_BOX else "learning"
    return {"box": row["box"], "due_at": row["due_at"], "reviews": row["reviews"],
            "lapses": row["lapses"], "status": status}


def review_word(word, result):
    key = word_key(word)
    if not key or len(key) > 120:
        raise ValueError("单词不合法")
    if result not in ("again", "hard", "good"):
        raise ValueError("result 只能是 again / hard / good")
    with connect() as conn:
        row = conn.execute("SELECT * FROM study_words WHERE word = ?", (key,)).fetchone()
        box = row["box"] if row else 0
        lapses = row["lapses"] if row else 0
        if result == "again":
            box, due = 1, now_str()
            lapses += 1 if row and row["reviews"] else 0
        elif result == "hard":
            box, due = max(1, box), now_str(1)
        else:
            box = min(box + 1, len(INTERVALS) - 1)
            due = now_str(INTERVALS[box])
        conn.execute(
            "INSERT INTO study_words (word, box, due_at, reviews, lapses, updated_at) "
            "VALUES (?, ?, ?, 1, ?, datetime('now','localtime')) "
            "ON CONFLICT(word) DO UPDATE SET box = excluded.box, due_at = excluded.due_at, "
            "reviews = study_words.reviews + 1, lapses = excluded.lapses, "
            "updated_at = excluded.updated_at",
            (key, box, due, lapses))
        row = conn.execute("SELECT * FROM study_words WHERE word = ?", (key,)).fetchone()
    return dict(word_state(row), word=key)


def set_mark(material_id, kind, key, status):
    material_dir(material_id)
    if kind not in MARK_KINDS:
        raise ValueError("kind 只能是 sentence / grammar")
    if not re.match(r"^[A-Za-z0-9_-]{1,40}$", str(key)):
        raise ValueError("key 不合法")
    if status is not None and status not in MARK_STATUS:
        raise ValueError("status 只能是 hard / done / null")
    with connect() as conn:
        if status is None:
            conn.execute("DELETE FROM study_marks WHERE material_id = ? AND kind = ? AND item_key = ?",
                         (material_id, kind, str(key)))
        else:
            conn.execute(
                "INSERT INTO study_marks (material_id, kind, item_key, status) VALUES (?, ?, ?, ?) "
                "ON CONFLICT(material_id, kind, item_key) DO UPDATE SET status = excluded.status, "
                "updated_at = datetime('now','localtime')",
                (material_id, kind, str(key), status))


def library():
    materials, broken = list_materials()
    materials = [attach_audio(m) for m in materials]
    with connect() as conn:
        words = {r["word"]: word_state(r) for r in conn.execute("SELECT * FROM study_words")}
        marks = {}
        for r in conn.execute("SELECT material_id, kind, item_key, status FROM study_marks"):
            marks.setdefault(r["material_id"], {})["%s:%s" % (r["kind"], r["item_key"])] = r["status"]
        profile = conn.execute("SELECT module, target_band, exam_date, listening, reading, writing, "
                               "speaking FROM profile WHERE id = 1").fetchone()
        synonyms = [dict(r) for r in conn.execute(
            "SELECT question_word, passage_word, question_no, review_count FROM synonyms "
            "ORDER BY id DESC LIMIT 200")]
        exams = [dict(r) for r in conn.execute(
            "SELECT exam_id, title, sections, status, started_at, submitted_at, listening_band, "
            "reading_band FROM exam_attempts ORDER BY id DESC LIMIT 5")]
    for m in materials:
        m["marks"] = marks.get(m["id"], {})
    return {"ok": True, "app": APP, "now": now_str(), "mastered_box": MASTERED_BOX,
            "profile": dict(profile) if profile else None, "materials": materials, "broken": broken,
            "word_states": words, "synonyms": synonyms, "exams": exams}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "ielts-study/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[ielts-study] %s\n" % (fmt % args))

    # 只接受本机来源，防 DNS rebinding
    def _host_ok(self):
        host = (self.headers.get("Host") or "").rsplit(":", 1)[0]
        return host in ("127.0.0.1", "localhost", "[::1]")

    def _send(self, status, body, ctype="application/json; charset=utf-8", extra=None):
        data = body if isinstance(body, bytes) else (
            json.dumps(body, ensure_ascii=False).encode("utf-8")
            if not isinstance(body, str) else body.encode("utf-8"))
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def _error(self, status, message):
        self._send(status, {"ok": False, "error": message})

    def do_GET(self):
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "只允许从 127.0.0.1 访问")
        path = self.path.split("?", 1)[0]
        try:
            if path == "/api/ping":
                return self._send(HTTPStatus.OK, {"ok": True, "app": APP})
            if path in ("/", "/index.html"):
                return self._send(HTTPStatus.OK, (HERE / "study.html").read_bytes(),
                                  "text/html; charset=utf-8")
            if path == "/api/library":
                return self._send(HTTPStatus.OK, library())
            m = re.match(r"^/audio/([^/]+)/([^/]+)$", path)
            if m and AUDIO_RE.match(m.group(2)):
                return self._audio(material_dir(m.group(1)) / "audio" / m.group(2))
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        except MaterialError as e:
            return self._error(HTTPStatus.NOT_FOUND, str(e))

    do_HEAD = do_GET

    def do_POST(self):
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "只允许从 127.0.0.1 访问")
        # 要求 JSON：跨站页面发这种请求必须先过 CORS 预检，而本服务不响应预检
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "需要 application/json")
        try:
            length = int(self.headers.get("Content-Length") or 0)
            if length > 100_000:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "提交内容太大")
            payload = json.loads(self.rfile.read(length) or b"{}")
            if not isinstance(payload, dict):
                raise ValueError("请求必须是 JSON 对象")
            if self.path == "/api/review":
                return self._send(HTTPStatus.OK, {"ok": True, "state": review_word(
                    payload.get("word"), payload.get("result"))})
            if self.path == "/api/mark":
                set_mark(payload.get("material_id"), payload.get("kind"), payload.get("key"),
                         payload.get("status"))
                return self._send(HTTPStatus.OK, {"ok": True})
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        except MaterialError as e:
            return self._error(HTTPStatus.NOT_FOUND, str(e))
        except (ValueError, json.JSONDecodeError) as e:
            return self._error(HTTPStatus.BAD_REQUEST, str(e) or "请求不是合法 JSON")

    def _audio(self, path):
        if not path.is_file():
            return self._error(HTTPStatus.NOT_FOUND, "音频不存在")
        size = path.stat().st_size
        start, end = 0, size - 1
        status = HTTPStatus.OK
        m = re.match(r"^bytes=(\d*)-(\d*)$", self.headers.get("Range") or "")
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(HTTPStatus.REQUESTED_RANGE_NOT_SATISFIABLE)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.end_headers()
                return
            status = HTTPStatus.PARTIAL_CONTENT
        with path.open("rb") as f:
            f.seek(start)
            data = f.read(end - start + 1)
        extra = {"Accept-Ranges": "bytes"}
        if status == HTTPStatus.PARTIAL_CONTENT:
            extra["Content-Range"] = "bytes %d-%d/%d" % (start, end, size)
        self._send(status, data, "audio/wav", extra)


# ---------------------------------------------------------------- CLI

def cmd_check(material_id):
    try:
        m = load_material(material_id)
    except MaterialError as e:
        print("错误：%s" % e)
        return 1
    errors, warnings, summary = validate_material(m, material_id)
    for e in errors:
        print("错误：%s" % e)
    for w in warnings:
        print("提醒：%s" % w)
    adir = material_dir(material_id) / "audio"
    jobs = audio_jobs(m) if not errors else []
    have = sum(1 for name, *_ in jobs if (adir / name).is_file())
    print("%s：%d 句、%d 个单词、%d 个语法点、%d 条技巧；音频 %d/%d%s" % (
        "校验失败" if errors else "校验通过", summary.get("sentences", 0), summary.get("words", 0),
        summary.get("grammar", 0), summary.get("tips", 0), have, len(jobs),
        "" if have == len(jobs) else "（缺的用浏览器朗读）"))
    return 1 if errors else 0


def cmd_voices():
    voices = say_voices()
    if not voices:
        print("没找到 macOS 系统语音（不是 macOS，或者 say 命令不可用）。")
        return 1
    current = load_config().get("say_voice")
    for name, locale in voices:
        tag = "  ← 正在使用" if name == current else ""
        print("%-32s %s%s" % (name, locale, tag))
    print("\n名字里带 Premium / Enhanced（高级 / 增强）的音质最好。"
          "下载：系统设置 → 辅助功能 → 朗读内容 → 系统声音 → 管理声音。")
    return 0


def cmd_audio(material_id, force, only, say_voice):
    import wave
    try:
        m = load_material(material_id)
    except MaterialError as e:
        raise SystemExit("错误：%s" % e)
    errors = validate_material(m, material_id)[0]
    if errors:
        raise SystemExit("材料校验失败，先运行 check 修好：\n" + "\n".join(errors))

    cfg = load_config()
    if say_voice:
        names = [n for n, _ in say_voices()]
        if say_voice not in names:
            en_gb = [n for n, loc in say_voices() if loc == "en_GB"]
            raise SystemExit("系统里没有语音 %r。已安装的英式语音：%s\n先在系统设置里下载，"
                             "或运行 server.py voices 查看全部。" % (say_voice, "、".join(en_gb) or "无"))
        if cfg.get("say_voice") != say_voice:
            cfg["say_voice"] = say_voice
            save_config(cfg)
            print("以后单词和语法例句默认用 macOS 语音：%s（记在 %s）" % (say_voice, CONFIG_PATH))
    use_say = cfg.get("say_voice")
    if use_say and use_say not in [n for n, _ in say_voices()]:
        print("提醒：配置里的 macOS 语音 %r 不可用，这次改用 Kokoro。" % use_say)
        use_say = None

    out = material_dir(material_id) / "audio"
    out.mkdir(exist_ok=True)
    jobs = [j for j in audio_jobs(m)
            if (not only or j[4] in only) and (force or not (out / j[0]).is_file())]
    need_kokoro = any(not (use_say and j[4] in SAY_RATE) for j in jobs)
    kokoro = None
    if need_kokoro:
        model, voices = TTS_HOME / "kokoro-v1.0.onnx", TTS_HOME / "voices-v1.0.bin"
        for f in (model, voices):
            if not f.is_file():
                raise SystemExit("找不到模型文件：%s（先按 ielts-exam 的 SKILL.md 安装听力合成）" % f)
        try:
            import numpy as np
            from kokoro_onnx import Kokoro
        except ImportError:
            raise SystemExit("当前 Python 没装 kokoro-onnx，请用 .ielts/tts/venv/bin/python 运行")
        kokoro = Kokoro(str(model), str(voices))

    for i, (name, text, voice, speed, kind) in enumerate(jobs, 1):
        if use_say and kind in SAY_RATE:
            say_to_wav(text, use_say, SAY_RATE[kind], out / name)
        else:
            lang = "en-gb" if voice.startswith("b") else "en-us"
            samples, rate = kokoro.create(text, voice=voice, speed=speed, lang=lang)
            pcm = (np.clip(samples, -1.0, 1.0) * 32767).astype("<i2")
            with wave.open(str(out / name), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(rate)
                w.writeframes(pcm.tobytes())
        sys.stdout.write("\r合成音频 %d/%d" % (i, len(jobs)))
        sys.stdout.flush()
    print("\n完成：新合成 %d 段，共 %d 段%s" % (
        len(jobs), len(audio_jobs(m)), "；单词和语法例句用 macOS 语音 %s" % use_say if use_say else ""))


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")
    serve = sub.add_parser("serve")
    serve.add_argument("--port", type=int, default=8770)
    check = sub.add_parser("check")
    check.add_argument("material_id")
    audio = sub.add_parser("audio")
    audio.add_argument("material_id")
    audio.add_argument("--force", action="store_true", help="已有音频也重新合成")
    audio.add_argument("--only", choices=["sentence", "word", "grammar"], action="append",
                       help="只合成某一类，可重复：录音句 / 单词 / 语法例句")
    audio.add_argument("--say-voice", help="单词和语法例句改用这个 macOS 语音（会记住），如 \"Jamie (Premium)\"")
    sub.add_parser("voices", help="列出 macOS 已安装的英语语音")
    sub.add_parser("init-db")
    args = parser.parse_args()

    if args.cmd == "check":
        sys.exit(cmd_check(args.material_id))
    if args.cmd == "audio":
        return cmd_audio(args.material_id, args.force, set(args.only or []), args.say_voice)
    if args.cmd == "voices":
        sys.exit(cmd_voices())
    init_db()
    if args.cmd == "init-db":
        print("数据库已就绪：%s" % DB_PATH)
        return
    port = getattr(args, "port", 8770)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("IELTS 学习站：http://127.0.0.1:%d/" % port, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
