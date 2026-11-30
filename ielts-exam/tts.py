#!/usr/bin/env python3
"""把试卷里的听力录音稿合成为音频（Kokoro-82M，本地运行）。

  .ielts/tts/venv/bin/python tts.py .ielts/exams/<exam_id> [--force]

在工作区根目录运行。依赖：kokoro-onnx（Python 3.10–3.13），模型文件默认在 .ielts/tts/：
  kokoro-v1.0.onnx、voices-v1.0.bin
输出：<exam_dir>/audio/part<N>.wav 和 audio/manifest.json（server.py 据此提供音频）。
"""

import argparse
import json
import os
import sys
import wave
from pathlib import Path

TTS_HOME = Path(os.environ.get("IELTS_HOME") or Path.cwd() / ".ielts").expanduser() / "tts"
# 英音优先；美音补充。雅思听力会混用多种口音。
VOICE_POOL = ["bf_emma", "bm_george", "bf_isabella", "bm_lewis", "bf_alice",
              "am_michael", "af_sarah", "bm_fable", "bf_lily", "am_adam"]
DEFAULT_ANNOUNCER = "bm_daniel"
LINE_GAP = 0.35          # 换人说话的停顿（秒）
SAME_SPEAKER_GAP = 0.15
PREP_SECONDS = 20        # 介绍之后留给考生看题的时间
END_PAUSE = 2.0


def lang_of(voice):
    return "en-gb" if voice.startswith("b") else "en-us"


def assign_voices(part, announcer, available):
    mapping = dict(part.get("voices") or {})
    for speaker, voice in mapping.items():
        if voice not in available:
            raise SystemExit("Part %s 的说话人 %s 用了不存在的音色 %r" % (part.get("no"), speaker, voice))
    used = set(mapping.values()) | {announcer}
    pool = [v for v in VOICE_POOL if v in available and v not in used]
    for line in part["script"]:
        sp = line["speaker"]
        if sp not in mapping:
            if not pool:
                raise SystemExit("说话人太多，音色不够分配，请在 part.voices 里手动指定")
            mapping[sp] = pool.pop(0)
    return mapping


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("exam_dir")
    ap.add_argument("--model", default=str(TTS_HOME / "kokoro-v1.0.onnx"))
    ap.add_argument("--voices", default=str(TTS_HOME / "voices-v1.0.bin"))
    ap.add_argument("--speed", type=float, default=1.0)
    ap.add_argument("--force", action="store_true", help="已有音频也重新合成")
    args = ap.parse_args()

    exam_dir = Path(args.exam_dir).expanduser()
    exam = json.loads((exam_dir / "exam.json").read_text(encoding="utf-8"))
    parts = (exam.get("listening") or {}).get("parts") or []
    if not parts:
        print("这份试卷没有听力部分，不需要合成。")
        return

    for f in (args.model, args.voices):
        if not Path(f).is_file():
            raise SystemExit("找不到模型文件：%s（先按 SKILL.md 安装听力合成）" % f)
    try:
        import numpy as np
        from kokoro_onnx import Kokoro
    except ImportError:
        raise SystemExit("当前 Python 没装 kokoro-onnx，请用 .ielts/tts/venv/bin/python 运行")

    kokoro = Kokoro(args.model, args.voices)
    available = set(kokoro.get_voices())
    announcer = (exam.get("listening") or {}).get("announcer") or DEFAULT_ANNOUNCER
    if announcer not in available:
        raise SystemExit("播报员音色 %r 不存在" % announcer)

    out_dir = exam_dir / "audio"
    out_dir.mkdir(exist_ok=True)
    manifest = {"model": Path(args.model).name, "parts": []}
    sample_rate = 24000

    def speak(text, voice):
        nonlocal sample_rate
        samples, sample_rate = kokoro.create(text, voice=voice, speed=args.speed, lang=lang_of(voice))
        return samples

    def silence(seconds):
        return np.zeros(int(sample_rate * seconds), dtype=np.float32)

    for part in parts:
        no = part["no"]
        path = out_dir / ("part%d.wav" % no)
        voices = assign_voices(part, announcer, available)
        if path.is_file() and not args.force:
            print("Part %s 已有音频，跳过（--force 重新合成）" % no)
            with wave.open(str(path)) as w:
                seconds = w.getnframes() / w.getframerate()
        else:
            chunks = []
            intro = part.get("intro") or "Part %s." % no
            chunks += [speak(intro, announcer), silence(PREP_SECONDS)]
            prev = None
            for i, line in enumerate(part["script"]):
                if i:
                    chunks.append(silence(SAME_SPEAKER_GAP if line["speaker"] == prev else LINE_GAP))
                chunks.append(speak(line["text"], voices[line["speaker"]]))
                prev = line["speaker"]
                sys.stdout.write("\rPart %s：%d/%d 句" % (no, i + 1, len(part["script"])))
                sys.stdout.flush()
            chunks += [silence(1.0), speak("That is the end of part %s." % no, announcer), silence(END_PAUSE)]
            audio = np.concatenate(chunks)
            pcm = (np.clip(audio, -1.0, 1.0) * 32767).astype("<i2")
            with wave.open(str(path), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(sample_rate)
                w.writeframes(pcm.tobytes())
            seconds = len(pcm) / sample_rate
            print("\rPart %s：%.0f 秒 → %s" % (no, seconds, path))
        manifest["parts"].append({"no": no, "file": path.name, "seconds": round(seconds, 1),
                                  "voices": voices, "announcer": announcer})

    (out_dir / "manifest.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2),
                                           encoding="utf-8")
    print("完成：%d 个 Part" % len(manifest["parts"]))


if __name__ == "__main__":
    main()
