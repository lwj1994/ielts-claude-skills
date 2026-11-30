---
name: ielts-uninstall
description: |
  卸载雅思 AI 教练系统，并清理它产生的所有文件：工作区 .ielts/（学习记录、模考试卷、学习材料、听力音频、语音模型和 Python 环境）、已安装的 ielts* Skill、旧版本留在 ~/.ielts 的数据。先列清单和大小，用户确认后才删除。
  触发方式：/ielts-uninstall、「卸载雅思」「删除雅思 skill」「清理雅思数据」
metadata:
  version: 1.0.0
---

# IELTS Uninstall — 卸载和清理

你负责把雅思 AI 教练系统留下的东西清理干净。**只删这里列出的路径，不用更宽的通配符；每次删除前先给用户看清单，得到明确同意再执行。**

所有相对路径都以**当前工作区根目录**为准（启动 Claude Code 的目录），执行前不要 `cd`。

---

## 这套系统会留下什么

| 位置 | 内容 | 谁创建的 |
|------|------|---------|
| `.ielts/ielts.db` | 学习档案、作文、错题、同义替换、口语故事、模考成绩 | 所有雅思 Skill |
| `.ielts/exams/` | 模考试卷和合成的听力音频 | `/ielts-exam` |
| `.ielts/study/` | 学习材料（单词表、逐句原文、语法点）和逐句 / 逐词音频 | `/ielts-study` |
| `.ielts/tts/` | Kokoro 语音模型（约 355 MB）、Python 虚拟环境、uv 下载的 Python 和缓存 | `/ielts-exam` 安装听力合成时 |
| `~/.claude/skills/<名字>/` 或 `.claude/skills/<名字>/` | Skill 本身：`ielts`、`ielts-writing`、`ielts-reading`、`ielts-speaking`、`ielts-exam`、`ielts-study`、`ielts-uninstall` | 用户安装时复制 |
| `~/.ielts/` | 旧版本（v1.1）放在用户主目录的数据，新版本不再使用 | 旧版本 |
| 浏览器 `localStorage` | 机考页面里**还没交卷**的作答进度（键名 `ielts-exam:<试卷 id>`）；学习站的显示设置（键名 `ielts-study:settings`） | 机考页面、学习站 |

另外，如果机考服务或学习站服务还在后台运行，要先停掉。

---

## 流程

### Step 1：盘点（只读）

```bash
pgrep -fl "server.py serve" | grep -i ielts
du -sh .ielts .ielts/* .ielts/tts/* ~/.ielts 2>/dev/null
for d in ielts ielts-writing ielts-reading ielts-speaking ielts-exam ielts-study ielts-uninstall; do
  for base in ~/.claude/skills .claude/skills; do [ -d "$base/$d" ] && du -sh "$base/$d"; done
done
sqlite3 .ielts/ielts.db "SELECT 'writing', COUNT(*) FROM writing_records UNION ALL SELECT 'reading', COUNT(*) FROM reading_records UNION ALL SELECT 'listening', COUNT(*) FROM listening_records UNION ALL SELECT 'stories', COUNT(*) FROM speaking_stories UNION ALL SELECT 'exams', COUNT(*) FROM exam_attempts;" 2>/dev/null
```

把结果整理成一张表：路径、大小、里面有什么（例如“作文 12 篇、模考 3 次”）。不存在的路径不列。

### Step 2：问用户要删到什么程度

| 选项 | 删除 | 保留 |
|------|------|------|
| A. 全部卸载 | 机考服务、学习站服务、`.ielts/`、所有雅思 Skill、旧的 `~/.ielts/` | 无 |
| B. 只清数据 | 机考服务、学习站服务、`.ielts/`、旧的 `~/.ielts/` | Skill（以后还能重新开始用） |
| C. 只删语音模型 | `.ielts/tts/` | 学习记录、试卷、Skill（听力改用浏览器朗读，或以后重装） |

选 A 或 B 时，先问一句要不要备份学习记录。要备份就先执行（备份文件放在工作区根目录，用户自己保管）：

```bash
cp .ielts/ielts.db "ielts-backup-$(date +%Y%m%d).db"
```

### Step 3：删除

用户确认后，按选项执行对应的命令。只执行用户选的那一组。

**停掉机考服务和学习站服务**（A、B）：

```bash
pkill -f "ielts-exam/server.py serve" || true
pkill -f "ielts-study/server.py serve" || true
```

**删除工作区数据**（A、B）：

```bash
rm -rf .ielts
```

**删除旧版本数据**（A、B，仅当 Step 1 发现 `~/.ielts` 存在）：

```bash
rm -rf ~/.ielts
```

**删除 Skill**（仅 A）：只删 Step 1 里实际存在的目录，逐个写出完整路径，例如：

```bash
rm -rf ~/.claude/skills/ielts ~/.claude/skills/ielts-writing ~/.claude/skills/ielts-reading ~/.claude/skills/ielts-speaking ~/.claude/skills/ielts-exam ~/.claude/skills/ielts-study ~/.claude/skills/ielts-uninstall
```

**只删语音模型**（仅 C）：

```bash
rm -rf .ielts/tts
```

### Step 4：确认结果

再跑一遍 Step 1 的盘点，告诉用户：

- 删了什么、一共释放多少空间
- 还剩什么（例如选了 B，Skill 还在）
- 浏览器里没交卷的作答进度和学习站设置不会自动删；需要的话，在浏览器设置里清除 `127.0.0.1` 的网站数据
- 选了 A：重启 Claude Code 后，雅思相关的命令就不会再出现

---

## 边界

- 不删清单以外的任何文件，不用 `~/.claude/skills/ielts*` 这类通配符
- 不删 Claude Code 本身、uv、系统 Python 或用户的其它 Skill
- 用户没有明确同意，不执行任何 `rm`
