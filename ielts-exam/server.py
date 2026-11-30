#!/usr/bin/env python3
"""IELTS 机考练习台的本地服务。只用 Python 标准库（3.9+）。

  python3 server.py serve [--port 8765]   启动服务（只监听 127.0.0.1）
  python3 server.py check <exam_id>       校验 .ielts/exams/<exam_id>/exam.json
  python3 server.py init-db               按 SKILL.md 里的建表语句初始化数据库

在工作区根目录运行。数据目录默认是当前目录下的 .ielts/，可用环境变量 IELTS_HOME 覆盖。
答案只保存在服务端；浏览器拿到的试卷不含答案，交卷后由服务端判分并写入 SQLite。
"""

import argparse
import copy
import json
import os
import re
import sqlite3
import sys
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

APP = "ielts-exam"
HERE = Path(__file__).resolve().parent
IELTS_HOME = Path(os.environ.get("IELTS_HOME") or Path.cwd() / ".ielts").expanduser().resolve()
DB_PATH = IELTS_HOME / "ielts.db"
EXAMS_DIR = IELTS_HOME / "exams"
EXAM_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
SECTIONS = ("listening", "reading", "writing")
OBJECTIVE = ("listening", "reading")

CHOICES = {
    "tfng": ["TRUE", "FALSE", "NOT GIVEN"],
    "ynng": ["YES", "NO", "NOT GIVEN"],
}
GROUP_TYPES = ("tfng", "ynng", "mcq", "mcq_multi", "matching", "completion")

# 答对数 → Band（近似值）。按 (最低答对数, band) 从高到低排列。
BAND_TABLES = {
    "listening": [(39, 9.0), (37, 8.5), (35, 8.0), (32, 7.5), (30, 7.0), (26, 6.5),
                  (23, 6.0), (18, 5.5), (16, 5.0), (13, 4.5), (10, 4.0), (0, 3.5)],
    "reading_academic": [(39, 9.0), (37, 8.5), (35, 8.0), (33, 7.5), (30, 7.0), (27, 6.5),
                         (23, 6.0), (19, 5.5), (15, 5.0), (13, 4.5), (10, 4.0), (0, 3.5)],
    "reading_general": [(40, 9.0), (39, 8.5), (37, 8.0), (36, 7.5), (34, 7.0), (32, 6.5),
                        (30, 6.0), (27, 5.5), (23, 5.0), (19, 4.5), (15, 4.0), (0, 3.5)],
}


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


# ---------------------------------------------------------------- 试卷读取与校验

class ExamError(Exception):
    pass


def exam_dir(exam_id):
    if not EXAM_ID_RE.match(exam_id or ""):
        raise ExamError("exam_id 只能包含字母、数字、- 和 _")
    return EXAMS_DIR / exam_id


def load_exam(exam_id):
    path = exam_dir(exam_id) / "exam.json"
    if not path.is_file():
        raise ExamError("找不到试卷：%s" % path)
    try:
        exam = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as e:
        raise ExamError("exam.json 不是合法 JSON：%s" % e)
    return exam


def iter_groups(exam, section):
    sec = exam.get(section) or {}
    units = sec.get("parts") if section == "listening" else sec.get("passages")
    for unit in units or []:
        for group in unit.get("groups") or []:
            yield unit, group


def group_numbers(group):
    if group.get("type") == "mcq_multi":
        return list(group.get("question_nos") or [])
    return [q.get("no") for q in group.get("questions") or []]


def as_list(answer):
    if answer is None:
        return []
    return answer if isinstance(answer, list) else [answer]


def word_count(text):
    return len([w for w in re.split(r"\s+", text.strip()) if w])


def validate_exam(exam, exam_id):
    """返回 (errors, warnings, summary)。"""
    errors, warnings = [], []
    if exam.get("id") != exam_id:
        errors.append("id 字段（%r）必须和目录名 %r 一致" % (exam.get("id"), exam_id))
    if not exam.get("title"):
        errors.append("缺少 title")
    if exam.get("module", "Academic") not in ("Academic", "General"):
        errors.append("module 只能是 Academic 或 General")
    present = [s for s in SECTIONS if exam.get(s)]
    if not present:
        errors.append("至少要有 listening / reading / writing 中的一个部分")
    summary = {}

    for section in OBJECTIVE:
        if section not in present:
            continue
        sec = exam[section]
        units_key = "parts" if section == "listening" else "passages"
        units = sec.get(units_key) or []
        if not units:
            errors.append("%s.%s 不能为空" % (section, units_key))
        numbers = []
        for unit in units:
            where = "%s 第 %s 部分" % (section, unit.get("no"))
            if section == "listening":
                script = unit.get("script") or []
                if not script:
                    errors.append("%s 缺少 script" % where)
                for line in script:
                    if not line.get("speaker") or not line.get("text"):
                        errors.append("%s 的 script 每行都要有 speaker 和 text" % where)
                        break
                source_text = " ".join(l.get("text", "") for l in script)
            else:
                paras = unit.get("paragraphs") or []
                if not paras:
                    errors.append("%s 缺少 paragraphs" % where)
                source_text = " ".join(p.get("text", "") for p in paras)
            source_norm = normalize(source_text)
            if not unit.get("groups"):
                errors.append("%s 没有题目" % where)
            for group in unit.get("groups") or []:
                gtype = group.get("type")
                if gtype not in GROUP_TYPES:
                    errors.append("%s 有未知题型 %r" % (where, gtype))
                    continue
                if not group.get("instruction"):
                    warnings.append("%s 的 %s 题组缺少 instruction" % (where, gtype))
                nos = group_numbers(group)
                numbers.extend(nos)
                if gtype == "mcq_multi":
                    keys = [o.get("key") for o in group.get("options") or []]
                    ans = as_list(group.get("answer"))
                    if len(ans) != len(nos):
                        errors.append("%s 多选题 %s 的答案个数要等于题号个数" % (where, nos))
                    for a in ans:
                        if a not in keys:
                            errors.append("%s 多选题 %s 的答案 %r 不在选项里" % (where, nos, a))
                    continue
                for q in group.get("questions") or []:
                    qn = "%s Q%s" % (section, q.get("no"))
                    if not q.get("text"):
                        errors.append("%s 缺少 text" % qn)
                    ans = as_list(q.get("answer"))
                    if not ans:
                        errors.append("%s 缺少 answer" % qn)
                        continue
                    if gtype in CHOICES:
                        if len(ans) != 1 or ans[0] not in CHOICES[gtype]:
                            errors.append("%s 的答案必须是 %s 之一" % (qn, "/".join(CHOICES[gtype])))
                    elif gtype == "mcq":
                        keys = [o.get("key") for o in q.get("options") or []]
                        if len(keys) < 2:
                            errors.append("%s 至少要有 2 个选项" % qn)
                        if len(ans) != 1 or ans[0] not in keys:
                            errors.append("%s 的答案 %r 不在选项里" % (qn, ans))
                    elif gtype == "matching":
                        keys = [o.get("key") for o in group.get("options") or []]
                        if len(ans) != 1 or ans[0] not in keys:
                            errors.append("%s 的答案 %r 不在题组 options 里" % (qn, ans))
                    elif gtype == "completion":
                        if "___" not in q.get("text", ""):
                            warnings.append("%s 的 text 里没有 ___ 空位标记" % qn)
                        limit = group.get("word_limit")
                        for variant in ans:
                            if limit and word_count(strip_optional(variant)) > limit:
                                errors.append("%s 的答案 %r 超过 word_limit=%s" % (qn, variant, limit))
                        if not any(normalize(v) and normalize(v) in source_norm
                                   for alt in ans for v in expand_optional(alt)):
                            warnings.append("%s 的答案在原文/录音稿里找不到原词：%r（录音稿里数字写成英文单词时可忽略）" % (qn, ans))
        if None in numbers:
            errors.append("%s 有题目缺少 no" % section)
        nums = [n for n in numbers if isinstance(n, int)]
        if len(nums) != len(set(nums)):
            errors.append("%s 题号有重复" % section)
        elif nums and sorted(nums) != list(range(min(nums), max(nums) + 1)):
            errors.append("%s 题号不连续：%s" % (section, sorted(nums)))
        summary[section] = {"units": len(units), "questions": len(nums)}

    if "writing" in present:
        tasks = exam["writing"].get("tasks") or []
        if not tasks:
            errors.append("writing.tasks 不能为空")
        for t in tasks:
            if t.get("no") not in (1, 2):
                errors.append("writing task 的 no 只能是 1 或 2")
            if not t.get("prompt"):
                errors.append("writing Task %s 缺少 prompt" % t.get("no"))
            chart = t.get("chart")
            if chart:
                if chart.get("type") not in ("bar", "line", "table"):
                    errors.append("Task %s 的 chart.type 只能是 bar / line / table" % t.get("no"))
                cats = chart.get("categories") or []
                for s in chart.get("series") or []:
                    if len(s.get("values") or []) != len(cats):
                        errors.append("Task %s 图表系列 %r 的数值个数和 categories 不一致"
                                      % (t.get("no"), s.get("name")))
        summary["writing"] = {"tasks": len(tasks)}
    return errors, warnings, summary


# ---------------------------------------------------------------- 判分

def normalize(s):
    s = str(s).lower().strip()
    s = s.replace("’", "'").replace("‘", "'").replace("–", "-").replace("—", "-")
    s = re.sub(r"(?<=\d),(?=\d{3}\b)", "", s)
    s = re.sub(r"[\"“”]", "", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip(" .,;:!?")


def expand_optional(answer):
    """'(the) museum' → ['the museum', 'museum']。"""
    m = re.search(r"\(([^()]*)\)", answer)
    if not m:
        return [re.sub(r"\s+", " ", answer).strip()]
    with_part = answer[:m.start()] + m.group(1) + answer[m.end():]
    without = answer[:m.start()] + answer[m.end():]
    return expand_optional(with_part) + expand_optional(without)


def strip_optional(answer):
    return re.sub(r"\([^()]*\)", "", answer)


def grade_section(exam, section, answers):
    module = exam.get("module", "Academic")
    items, correct = [], 0
    for unit, group in iter_groups(exam, section):
        gtype = group["type"]
        if gtype == "mcq_multi":
            nos = group_numbers(group)
            key = [str(a).upper() for a in as_list(group.get("answer"))]
            chosen = [str(c).upper() for c in as_list(answers.get(str(nos[0])))][:len(nos)]
            hits = [c for c in chosen if c in key]
            for i, no in enumerate(nos):
                ok = i < len(hits)
                correct += ok
                items.append({"no": no, "unit": unit.get("no"), "type": gtype,
                              "your": ", ".join(chosen), "answer": key, "ok": ok})
            continue
        limit = group.get("word_limit")
        for q in group.get("questions") or []:
            your = str(answers.get(str(q["no"]), "") or "").strip()
            key = as_list(q.get("answer"))
            note = None
            if gtype == "completion":
                accepted = {normalize(v) for alt in key for v in expand_optional(alt)}
                ok = bool(your) and normalize(your) in accepted
                if ok and limit and word_count(your) > limit:
                    ok, note = False, "超字数"
            else:
                ok = bool(your) and your.upper() in [str(k).upper() for k in key]
            correct += ok
            item = {"no": q["no"], "unit": unit.get("no"), "type": gtype,
                    "your": your, "answer": key, "ok": ok}
            if note:
                item["note"] = note
            items.append(item)
    items.sort(key=lambda x: x["no"])
    total = len(items)
    table = "listening" if section == "listening" else (
        "reading_general" if module == "General" else "reading_academic")
    band, scaled = None, total != 40
    if total >= 10:
        raw = correct if total == 40 else round(correct * 40 / total)
        band = next(b for floor, b in BAND_TABLES[table] if raw >= floor)
    return {"correct": correct, "total": total, "band": band, "scaled": scaled, "items": items}


def grade(exam, payload):
    answers = payload.get("answers") or {}
    result = {"mode": payload.get("mode", "exam"), "elapsed": payload.get("elapsed") or {}}
    for section in OBJECTIVE:
        if exam.get(section):
            result[section] = grade_section(exam, section, answers.get(section) or {})
    if exam.get("writing"):
        texts = answers.get("writing") or {}
        result["writing"] = {"tasks": [
            {"no": t["no"], "words": word_count(str(texts.get(str(t["no"]), ""))),
             "min_words": t.get("min_words", 150 if t["no"] == 1 else 250)}
            for t in exam["writing"].get("tasks") or []]}
    return result


# ---------------------------------------------------------------- 给浏览器的试卷

def audio_manifest(exam_id):
    path = exam_dir(exam_id) / "audio" / "manifest.json"
    if not path.is_file():
        return None
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None
    parts = manifest.get("parts") or []
    if all((exam_dir(exam_id) / "audio" / p.get("file", "")).is_file() for p in parts):
        return manifest
    return None


def public_exam(exam):
    """去掉答案；有合成音频就去掉录音稿，没有就保留录音稿给浏览器朗读兜底。"""
    pub = copy.deepcopy(exam)
    for section in OBJECTIVE:
        for _unit, group in iter_groups(pub, section):
            group.pop("answer", None)
            for q in group.get("questions") or []:
                q.pop("answer", None)
    if pub.get("listening"):
        manifest = audio_manifest(exam["id"])
        if manifest:
            files = {p["no"]: p for p in manifest.get("parts") or []}
            for part in pub["listening"]["parts"]:
                info = files.get(part.get("no"))
                if info:
                    part["audio"] = "/audio/%s/%s" % (exam["id"], info["file"])
                    part["audio_seconds"] = info.get("seconds")
                    part.pop("script", None)
        pub["listening"]["tts"] = "audio" if manifest else "browser"
    return pub


def attempt_row(conn, exam_id):
    row = conn.execute("SELECT * FROM exam_attempts WHERE exam_id = ?", (exam_id,)).fetchone()
    if not row:
        return None
    out = {k: row[k] for k in ("status", "started_at", "submitted_at")}
    if row["result_json"]:
        out["result"] = json.loads(row["result_json"])
    return out


def record_start(exam):
    sections = ",".join(s for s in SECTIONS if exam.get(s))
    with connect() as conn:
        conn.execute(
            "INSERT OR IGNORE INTO exam_attempts (exam_id, title, sections) VALUES (?, ?, ?)",
            (exam["id"], exam.get("title"), sections))
        return attempt_row(conn, exam["id"])


def record_submit(exam, payload):
    result = grade(exam, payload)
    sections = ",".join(s for s in SECTIONS if exam.get(s))
    source = "模考 · %s" % exam.get("title", exam["id"])
    with connect() as conn:
        row = conn.execute("SELECT status FROM exam_attempts WHERE exam_id = ?",
                           (exam["id"],)).fetchone()
        if row and row["status"] != "started":
            return None
        ids = {}
        for section in OBJECTIVE:
            if section in result:
                r = result[section]
                cur = conn.execute(
                    "INSERT INTO %s_records (source, correct, total) VALUES (?, ?, ?)" % section,
                    (source, r["correct"], r["total"]))
                ids[section] = cur.lastrowid
        conn.execute(
            """INSERT INTO exam_attempts (exam_id, title, sections) VALUES (?, ?, ?)
               ON CONFLICT(exam_id) DO NOTHING""",
            (exam["id"], exam.get("title"), sections))
        conn.execute(
            """UPDATE exam_attempts SET status = 'submitted',
                 submitted_at = datetime('now','localtime'),
                 answers_json = ?, result_json = ?,
                 listening_record_id = ?, reading_record_id = ?,
                 listening_band = ?, reading_band = ?
               WHERE exam_id = ?""",
            (json.dumps(payload.get("answers") or {}, ensure_ascii=False),
             json.dumps(result, ensure_ascii=False),
             ids.get("listening"), ids.get("reading"),
             (result.get("listening") or {}).get("band"),
             (result.get("reading") or {}).get("band"),
             exam["id"]))
        return attempt_row(conn, exam["id"])


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    server_version = "ielts-exam/1.0"

    def log_message(self, fmt, *args):
        sys.stderr.write("[ielts-exam] %s\n" % (fmt % args))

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
            if path == "/" or path == "/index.html":
                return self._send(HTTPStatus.OK, self._index(), "text/html; charset=utf-8")
            m = re.match(r"^/exam/([^/]+)/?$", path)
            if m:
                exam_dir(m.group(1))
                html = (HERE / "exam.html").read_bytes()
                return self._send(HTTPStatus.OK, html, "text/html; charset=utf-8")
            m = re.match(r"^/api/exams/([^/]+)$", path)
            if m:
                exam = load_exam(m.group(1))
                with connect() as conn:
                    attempt = attempt_row(conn, exam["id"])
                return self._send(HTTPStatus.OK, {"ok": True, "exam": public_exam(exam),
                                                  "attempt": attempt})
            m = re.match(r"^/audio/([^/]+)/(part\d+\.wav)$", path)
            if m:
                return self._audio(exam_dir(m.group(1)) / "audio" / m.group(2))
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        except ExamError as e:
            return self._error(HTTPStatus.NOT_FOUND, str(e))

    do_HEAD = do_GET

    def do_POST(self):
        if not self._host_ok():
            return self._error(HTTPStatus.FORBIDDEN, "只允许从 127.0.0.1 访问")
        # 要求 JSON：跨站页面发这种请求必须先过 CORS 预检，而本服务不响应预检
        if not (self.headers.get("Content-Type") or "").startswith("application/json"):
            return self._error(HTTPStatus.UNSUPPORTED_MEDIA_TYPE, "需要 application/json")
        m = re.match(r"^/api/exams/([^/]+)/(start|submit)$", self.path)
        if not m:
            return self._error(HTTPStatus.NOT_FOUND, "not found")
        try:
            exam = load_exam(m.group(1))
            length = int(self.headers.get("Content-Length") or 0)
            if length > 2_000_000:
                return self._error(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, "提交内容太大")
            payload = json.loads(self.rfile.read(length) or b"{}")
        except ExamError as e:
            return self._error(HTTPStatus.NOT_FOUND, str(e))
        except (ValueError, json.JSONDecodeError):
            return self._error(HTTPStatus.BAD_REQUEST, "请求不是合法 JSON")
        if m.group(2) == "start":
            return self._send(HTTPStatus.OK, {"ok": True, "attempt": record_start(exam)})
        attempt = record_submit(exam, payload)
        if attempt is None:
            with connect() as conn:
                return self._send(HTTPStatus.CONFLICT, {"ok": False, "error": "这份试卷已经交过卷",
                                                        "attempt": attempt_row(conn, exam["id"])})
        return self._send(HTTPStatus.OK, {"ok": True, "attempt": attempt})

    def _audio(self, path):
        if not path.is_file():
            return self._error(HTTPStatus.NOT_FOUND, "音频不存在")
        size = path.stat().st_size
        start, end = 0, size - 1
        rng = self.headers.get("Range")
        status = HTTPStatus.OK
        m = re.match(r"^bytes=(\d*)-(\d*)$", rng or "")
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

    def _index(self):
        rows = []
        if EXAMS_DIR.is_dir():
            with connect() as conn:
                for d in sorted(EXAMS_DIR.iterdir(), reverse=True):
                    if not (d / "exam.json").is_file() or not EXAM_ID_RE.match(d.name):
                        continue
                    try:
                        title = json.loads((d / "exam.json").read_text(encoding="utf-8")).get("title")
                    except json.JSONDecodeError:
                        title = "(exam.json 无法解析)"
                    att = attempt_row(conn, d.name)
                    status = {"started": "进行中", "submitted": "已交卷", "reviewed": "已批改"}.get(
                        (att or {}).get("status"), "未开始")
                    rows.append('<li><a href="/exam/%s">%s</a> <span>%s · %s</span></li>' % (
                        d.name, esc(title or d.name), esc(d.name), status))
        body = "\n".join(rows) or "<li>还没有试卷。回到 Claude 说「来一套模考」。</li>"
        return ("<!doctype html><meta charset=utf-8><title>IELTS 机考练习台</title>"
                "<style>body{font:16px/1.6 -apple-system,system-ui,sans-serif;max-width:720px;"
                "margin:48px auto;padding:0 16px}li{margin:8px 0}span{color:#888;font-size:13px;"
                "margin-left:8px}</style><h1>IELTS 机考练习台</h1><ul>%s</ul>" % body)


def esc(s):
    return (str(s).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            .replace('"', "&quot;"))


# ---------------------------------------------------------------- CLI

def cmd_check(exam_id):
    try:
        exam = load_exam(exam_id)
    except ExamError as e:
        print("错误：%s" % e)
        return 1
    errors, warnings, summary = validate_exam(exam, exam_id)
    for e in errors:
        print("错误：%s" % e)
    for w in warnings:
        print("提醒：%s" % w)
    parts = []
    names = {"listening": "听力", "reading": "阅读", "writing": "写作"}
    for s, info in summary.items():
        if s == "writing":
            parts.append("写作 %d 篇" % info["tasks"])
        else:
            parts.append("%s %d 部分 %d 题" % (names[s], info["units"], info["questions"]))
    if exam.get("listening"):
        parts.append("听力音频：%s" % ("已合成" if audio_manifest(exam_id) else "未合成（将用浏览器朗读）"))
    print("%s：%s" % ("校验失败" if errors else "校验通过", "；".join(parts)))
    return 1 if errors else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    sub = parser.add_subparsers(dest="cmd")
    serve = sub.add_parser("serve")
    serve.add_argument("--port", type=int, default=8765)
    check = sub.add_parser("check")
    check.add_argument("exam_id")
    sub.add_parser("init-db")
    args = parser.parse_args()

    if args.cmd == "check":
        sys.exit(cmd_check(args.exam_id))
    init_db()
    if args.cmd == "init-db":
        print("数据库已就绪：%s" % DB_PATH)
        return
    port = getattr(args, "port", 8765)
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    print("IELTS 机考练习台：http://127.0.0.1:%d/" % port, flush=True)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
