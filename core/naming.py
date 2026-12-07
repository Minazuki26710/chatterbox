# -*- coding: utf-8 -*-
"""话题命名：把规则层的关键词碎片，交给小模型写成一句人话。

为什么单独一层：
- 规则层（core/scene.py）能从 n-gram 里知道「这堆消息反复出现哪几个词」，
  但它拼不出「新人在认人，聊端碗排队」这种概括——那是理解，不是统计。
- 命名是低频动作：同一个话题只命名一次，之后走缓存；失败也只是继续用关键词，
  不影响回复。

为什么不在这里调模型：
本文件只做提示词、清洗、解析、缓存这些纯逻辑，可单测；真正的
`context.llm_generate` 由 main.py 调用，超时与预算也在那里控制。
"""

from __future__ import annotations

import hashlib
import json
import re
import time
from dataclasses import dataclass, field
from pathlib import Path

MAX_NAME_CHARS = 30   # 软目标：提示词按这个写，代码不按字数切
HARD_NAME_CHARS = 40  # 超过这个多半是整段解释，宁可不换名，也不硬切

PROMPT = """下面是一段 QQ 群聊的场景记录，以及我从里面抽出来的几个话题。
请为每个话题写一句话，概括「这群人围绕这个话题在干什么」。

要求：
1. 每个名字 20–30 个汉字最合适，不要超过 40 个汉字；
2. 像人话，说清在干什么，不要只罗列关键词；
3. 不要用「/」分隔词块，不要加引号，不要解释；
4. 只输出 JSON 数组，格式：[{{"i":0,"name":"..."}}]

话题：
{topics}

场景：
{scene}
"""


def build_prompt(scene_text: str, topics: list, *, max_chars: int = 1800) -> str:
    """拼命名提示词。topics 只需要有 name/keywords/participants 三个属性。"""
    lines = []
    for i, t in enumerate(topics):
        kw = "/".join(getattr(t, "keywords", []) or []) or "（无）"
        who = "、".join((getattr(t, "participants", []) or [])[:5]) or "（未知）"
        lines.append(f"{i}. 关键词：{kw}；参与者：{who}")
    return PROMPT.format(topics="\n".join(lines), scene=(scene_text or "")[:max_chars])


def clean_name(raw: str) -> str:
    """把模型输出洗成一句干净的话；不合格返回空串（继续用关键词名）。"""
    text = (raw or "").strip()
    if not text:
        return ""
    text = text.splitlines()[0].strip()
    text = text.strip("「」『』“”\"'`《》<> ")
    text = re.sub(r"^(话题|名字|概括)\s*[:：]\s*", "", text)
    text = text.rstrip("。．.！!？?…~～ ")
    text = re.sub(r"\s+", " ", text).strip()
    if not text:
        return ""
    # 词块罗列：短且带斜杠，说明它还在用关键词拼，不如不要
    if "/" in text and len(text) <= 12:
        return ""
    # 模型偶尔会写成两句（概括 + 解释）：只留第一句，按句末标点断，不按字数切
    first = re.split(r"[。！？!?]", text, maxsplit=1)[0].strip()
    if len(first) >= 8:
        text = first
    # 剩下的如果还是一大段，说明模型没按要求概括，保留关键词名比塞一段解释好
    if len(text) > HARD_NAME_CHARS:
        return ""
    return text


def parse_names(raw: str, count: int) -> dict[int, str]:
    """从模型输出里取 {序号: 名字}。取不到就返回空字典，绝不猜。"""
    if count <= 0:
        return {}
    text = (raw or "").strip()
    if not text:
        return {}
    block = text
    m = re.search(r"\[.*\]", text, re.S)
    if m:
        block = m.group(0)
    try:
        data = json.loads(block)
    except Exception:  # noqa: BLE001
        # 兜底：只有一个话题时，整段当名字（模型经常忘了包 JSON）
        single = clean_name(text)
        return {0: single} if single and count == 1 else {}
    if not isinstance(data, list):
        return {}
    out: dict[int, str] = {}
    for item in data:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("i"))
        except Exception:  # noqa: BLE001
            continue
        if not 0 <= idx < count:
            continue
        name = clean_name(str(item.get("name") or ""))
        if name:
            out[idx] = name
    return out


def topic_key(gid: str, topic) -> str:
    """话题指纹：优先用稳定 id（话题首次出现的 seq），窗口滑动不会变。

    v0.23.0 之前用「关键词排序前三个 + 参与者」，但关键词会随消息不断追加、
    切片又取前三个，同一话题每滑一次窗就换一个指纹，预算被重复命名烧光。
    只有老数据/异常情况下没有 tid 时，才退回旧算法。
    """
    tid = str(getattr(topic, "tid", "") or "")
    if tid:
        raw = f"{gid}|{tid}"
    else:
        kws = sorted({k for k in (getattr(topic, "keywords", []) or []) if k})[:3]
        who = sorted({str(x) for x in (getattr(topic, "participants", []) or [])})[:4]
        raw = f"{gid}|{'/'.join(kws)}|{'/'.join(who)}"
    return hashlib.sha1(raw.encode("utf-8")).hexdigest()[:16]


@dataclass
class NameCache:
    """话题名缓存，落盘成一个小 JSON。失败只影响「名字新旧」，不影响主流程。"""

    path: Path
    ttl_sec: float = 6 * 3600
    max_items: int = 300
    _data: dict[str, dict] = field(default_factory=dict)
    _dirty: int = 0

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                self._data = {k: v for k, v in raw.items() if isinstance(v, dict)}
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            self._data = {}

    def get(self, key: str, *, now: float | None = None) -> str:
        item = self._data.get(key)
        if not item:
            return ""
        ts = float(item.get("ts") or 0)
        if (now or time.time()) - ts > self.ttl_sec:
            self._data.pop(key, None)
            return ""
        return str(item.get("name") or "")

    def put(self, key: str, name: str, *, gid: str = "", now: float | None = None) -> None:
        if not name:
            return
        self._data[key] = {"name": name, "ts": now or time.time(), "gid": gid}
        self._dirty += 1
        if len(self._data) > self.max_items:
            keep = sorted(self._data.items(), key=lambda kv: kv[1].get("ts", 0))[-self.max_items:]
            self._data = dict(keep)

    def save(self, *, force: bool = False) -> None:
        if not force and self._dirty < 5:
            return
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps(self._data, ensure_ascii=False, indent=1), encoding="utf-8"
            )
            tmp.replace(self.path)
            self._dirty = 0
        except Exception:  # noqa: BLE001
            pass


@dataclass
class NameBudget:
    """每群每小时最多调几次命名模型。计数只在内存，重启清零可接受。"""

    per_hour: int = 3
    _hits: dict[str, list[float]] = field(default_factory=dict)

    def allow(self, gid: str, *, now: float | None = None) -> bool:
        if self.per_hour <= 0:
            return False
        now = now or time.time()
        hits = [t for t in self._hits.get(gid, []) if now - t < 3600]
        self._hits[gid] = hits
        return len(hits) < self.per_hour

    def take(self, gid: str, *, now: float | None = None) -> None:
        self._hits.setdefault(gid, []).append(now or time.time())
