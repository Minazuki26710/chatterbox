# -*- coding: utf-8 -*-
"""场景层：把「一串群消息」读成「谁在跟谁说话、在聊什么」。

M1 只做规则层，不调模型：
- 关系：引用 > @ > 上下文（A-B-A）> 默认群聊
- 问答配对：先看 reply_to，再看 120 秒内的问句
- 意图：按关键词产出 6 类（陈述/回答事实/回答猜测/反问/吐槽/请求）
- 话题：滑窗关键词 + 参与者，纯本地

为什么不在这里调 LLM：
1. 注入发生在 judge 之后、请求之前，规则层零延迟，超时/预算问题都不存在；
2. @ / 引用 本身带结构化数据，规则就能判准，语义层只补长尾。

纯逻辑，不 import astrbot，可单测。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

from .ctx import Msg, human_time

ME = "我"
GROUP = "群"

# 媒体消息标记：这些条目的正文（图片转述等）折叠时多留一点字
MEDIA_MARKS = ("[图片", "[语音", "[表情]", "[合并转发")

# 问句：结尾词 + 句中词，两个条件任一命中即可。
# 只判结尾会漏「你猜猜我男的女的」这种以「的」收尾的核心案例（v0.2 B2）。
QUESTION_TAILS = ("？", "?", "吗", "呢", "嘛", "么", "是不是")
QUESTION_MARKS = (
    "猜",
    "你觉得",
    "你说是",
    "你说",
    "到底",
    "哪个",
    "多少",
    "为什么",
    "咋",
    "是不是",
    "有没有",
    "如何",
    "要不要",
    "能不能",
)

GUESS_MARKS = ("猜",)
NEG_WORDS = ("乐", "拉", "招笑", "没绷住", "草", "逆天", "魔了", "绷")
ASK_WORDS = ("帮我", "给我", "来一个", "发个", "整一个", "求", "搞一个")

# 关键词提取时直接丢掉的虚词（逐字删）
STOP_CHARS = "你我他她它的了吗呢吧啊呀哦嘛么是在有和就都也还又很太这那哪些个一不"
STOP_BIGRAMS = {
    "这个",
    "那个",
    "什么",
    "怎么",
    "就是",
    "然后",
    "可以",
    "现在",
    "已经",
    "自己",
    "他们",
    "我们",
    "你们",
    "真的",
    "不是",
    "没有",
    "知道",
    "觉得",
    "一个",
    "这样",
    "那样",
}


@dataclass
class Relation:
    """这条消息在跟谁说话。targets 保留全部被 @ 的人，dst 只是主对象。"""

    targets: list[tuple[str, str]] = field(default_factory=list)  # [(uid, name)]
    dst_uid: str = ""
    dst_name: str = GROUP
    basis: str = "default"  # reply | at | context | default
    confidence: str = "低"  # 高 | 中 | 低


@dataclass
class Topic:
    name: str
    name_source: str  # keywords | semantic
    tid: str = ""  # 稳定 id：话题首次出现的消息 seq，窗口滑动不改变
    participants: list[str] = field(default_factory=list)
    keywords: list[str] = field(default_factory=list)
    started_at: float = 0.0
    last_at: float = 0.0
    status: str = "进行中"  # 进行中 | 已结束
    hits: int = 0  # 命中了多少条消息（<2 不算话题）


@dataclass
class Scene:
    gid: str
    current: Msg | None
    flow: list[Msg]
    relations: dict[int, Relation] = field(default_factory=dict)
    reply_pair: tuple[int, int, str] | None = None  # (当前 seq, 被回答 seq, 依据)
    pair_target: Msg | None = None
    intent: str = "陈述"
    intent_source: str = "rule"
    topics: list[Topic] = field(default_factory=list)
    cue: str = "normal"  # at | reply | name | proactive | normal
    shadow: bool = False
    semantic: bool = False
    degraded: bool = False
    elapsed_ms: int = 0


def is_question(text: str) -> bool:
    body = (text or "").strip()
    if not body:
        return False
    if any(body.endswith(t) for t in QUESTION_TAILS):
        return True
    return any(m in body for m in QUESTION_MARKS)


def extract_keywords(text: str, top: int = 4) -> list[str]:
    """提关键词：去掉虚词后取 2-gram；单字段落保留单字。

    不用 jieba：群里话题短、错别字多，分词库收益有限，还会多一个依赖。
    """
    body = (text or "").strip()
    if not body:
        return []
    body = re.sub(r"\[[^\]]*\]", " ", body)  # [图片: …] / [表情] 不参与
    body = re.sub(r"[^\u4e00-\u9fffA-Za-z0-9]+", " ", body)
    body = body.translate({ord(ch): " " for ch in STOP_CHARS})
    counts: dict[str, int] = {}
    for run in body.split():
        if run.isascii():
            # 纯英文/数字整段保留，避免把 cpu 拆成「cp/pu」
            if len(run) >= 2 and run.lower() not in STOP_BIGRAMS:
                counts[run.lower()] = counts.get(run.lower(), 0) + 1
            continue
        if len(run) == 1:
            counts[run] = counts.get(run, 0) + 1
            continue
        for i in range(len(run) - 1):
            word = run[i : i + 2]
            if word in STOP_BIGRAMS:
                continue
            counts[word] = counts.get(word, 0) + 1
    ranked = sorted(counts.items(), key=lambda kv: (-kv[1], -len(kv[0]), kv[0]))
    # 纯数字/字符的 n-gram（时间、进度、比分）不是话题词
    return [
        word
        for word, _ in ranked
        if re.search(r"[\u4e00-\u9fffA-Za-z]", word)
    ][: max(1, top)]


def _similar(a: list[str], b: list[str]) -> float:
    """Jaccard 相似度，用于把关键词归到同一个话题。"""
    sa, sb = set(a), set(b)
    if not sa or not sb:
        return 0.0
    return len(sa & sb) / len(sa | sb)


def _relation(
    msg: Msg,
    *,
    prev: Msg | None,
    prev_rel: Relation | None,
    bot_uid: str,
    find,
) -> Relation:
    targets = list(msg.at_list or [])

    # 1) 引用：最明确的一条通道
    if msg.reply_to:
        if msg.reply_to == "bot":
            return Relation(targets, bot_uid, ME, "reply", "高")
        target = find(msg.reply_to) if find else None
        if target is not None:
            if target.is_bot:
                return Relation(targets, bot_uid or target.uid, ME, "reply", "高")
            return Relation(targets, target.uid, target.name or target.uid, "reply", "高")

    # 2) @：多人时全部保留，主对象取第一个（bot 优先）
    if targets:
        for uid, _name in targets:
            if bot_uid and uid == bot_uid:
                return Relation(targets, bot_uid, ME, "at", "高")
        uid, name = targets[0]
        return Relation(targets, uid, name or uid, "at", "高")

    # 3) A-B-A：上一条在回我，我现在回他
    if (
        prev is not None
        and prev_rel is not None
        and prev_rel.dst_uid
        and prev_rel.dst_uid == msg.uid
        and msg.ts - prev.ts <= 60
    ):
        return Relation([], prev.uid, prev.name or prev.uid, "context", "中")

    return Relation([], "", GROUP, "default", "低")


def _pair(
    current: Msg,
    flow: list[Msg],
    index: int,
    *,
    bot_uid: str,
    find,
    window_sec: float = 120.0,
) -> tuple[tuple[int, int, str] | None, Msg | None]:
    """给当前消息找它在回答哪一句。显式引用优先，其次 120 秒内的问句。"""
    if current.reply_to:
        if current.reply_to == "bot":
            return (current.seq, 0, "reply"), None
        target = find(current.reply_to) if find else None
        if target is not None:
            return (current.seq, target.seq, "reply"), target

    # 隐式：只在「这句话确实像在回答」时配对，宁可不配也不乱配。
    # 四道关：自己不是在提问 / 问句在最近 4 条内 / 问句来自关系对象或上一句说话人 /
    #        短答（≤12 字）可放宽到前 2 条。
    if is_question(current.text):
        return None, None
    body = (current.text or "").strip()
    short = len(body) <= 12
    at_uids = {uid for uid, _ in (current.at_list or [])}
    prev_uid = flow[index - 1].uid if index > 0 else ""
    best: Msg | None = None
    best_score = -99.0
    for back, m in enumerate(reversed(flow[:index]), start=1):
        if back > 4:
            break
        if current.ts - m.ts > window_sec:
            break
        if m.role == "assistant" or m.uid == current.uid:
            continue
        if not is_question(m.text):
            continue
        allowed = m.uid in at_uids or m.uid == prev_uid or (short and back == 1)
        if not allowed:
            continue
        score = (
            (2.0 if m.uid in at_uids else 0.0)
            + (2.0 if m.uid == prev_uid else 0.0)
            - 0.5 * back
        )
        if score > best_score:
            best, best_score = m, score
    if best is not None:
        return (current.seq, best.seq, "context"), best
    return None, None


def _intent(current: Msg, pair: tuple[int, int, str] | None, target: Msg | None) -> str:
    text = (current.text or "").strip()
    if pair is None:
        if any(w in text for w in NEG_WORDS):
            return "吐槽"
        if any(w in text for w in ASK_WORDS):
            return "请求"
        return "陈述"
    if is_question(text):
        return "反问"
    question = (target.text or "") if target is not None else ""
    if any(w in question for w in GUESS_MARKS):
        return "回答猜测"
    return "回答事实"


def _cue_of(rel: Relation | None, *, proactive: bool, flag: str) -> str:
    if proactive:
        return "proactive"
    if rel is None:
        return "normal"
    if rel.basis == "reply":
        return "reply"
    if rel.basis == "at":
        return "at"
    if "提到名字" in (flag or ""):
        return "name"
    return "normal"


def _topic_name(keywords: list[str]) -> str:
    if not keywords:
        return "闲聊"
    if len(keywords) == 1:
        return keywords[0]
    return "/".join(keywords[:2])


def _topics(
    flow: list[Msg],
    *,
    now: float,
    window: int,
    max_topics: int,
    idle_end_min: float,
) -> list[Topic]:
    """滑窗关键词聚类。规则层只给关键词名，抽象名留给语义层。"""
    topics: list[Topic] = []
    idle_sec = max(60.0, idle_end_min * 60.0)
    recent = [m for m in flow if m.role != "assistant" and (m.text or "").strip()][-max(1, window) :]
    # 只有「至少两条不同消息都用过」的词才算话题：只出现一次的多半是语气词或错别字。
    # 同时排除太常见的词（超过窗口的 1/3），那是「什么/就是」这类废话。
    per_msg: list[tuple[Msg, list[str]]] = []
    df: dict[str, int] = {}
    # 昵称本身会反复出现（「小羊崽」→「小羊/羊崽」、「温柔宠溺」→「宠溺/柔宠」），
    # 这种词不是话题。凡是和某个昵称互为子串的词一律丢掉。
    nicknames = [m.name for m in recent if m.name and len(m.name) >= 2]

    def _name_like(k: str) -> bool:
        return any(k in n or (len(n) >= 2 and n in k) for n in nicknames)

    for m in recent:
        body = (m.text or "").strip()
        if body in ("[表情]", "[图片]", "[语音]"):
            continue
        kws = extract_keywords(m.text)
        per_msg.append((m, kws))
        for k in set(kws):
            df[k] = df.get(k, 0) + 1
    cap = max(2, len(per_msg) // 3)
    for m, kws in per_msg:
        kept = [k for k in kws if 2 <= df.get(k, 0) <= cap and not _name_like(k)][:4]
        if not kept:
            continue  # 没有复现词：这句话没在跟别人聊同一个话题
        hit: Topic | None = None
        for t in topics:
            if m.ts - t.last_at > idle_sec:
                continue
            if _similar(t.keywords, kept) >= 0.25:
                hit = t
                break
        if hit is None:
            topics.append(
                Topic(
                    name=_topic_name(kept),
                    name_source="keywords",
                    tid=str(m.seq),
                    participants=[m.uid] if m.uid else [],
                    keywords=kept,
                    started_at=m.ts,
                    last_at=m.ts,
                    hits=1,
                )
            )
        else:
            hit.last_at = m.ts
            hit.hits += 1
            if m.uid and m.uid not in hit.participants:
                hit.participants.append(m.uid)
            for k in kept:
                if k not in hit.keywords:
                    hit.keywords.append(k)
            hit.keywords = hit.keywords[:6]
            hit.name = _topic_name(hit.keywords)
    for t in topics:
        if now - t.last_at > idle_sec:
            t.status = "已结束"
    # 只出现一条消息的「话题」不算话题
    topics = [t for t in topics if t.hits >= 2]
    topics.sort(key=lambda t: t.last_at, reverse=True)
    return topics[: max(1, max_topics)]


class SceneBuilder:
    """把缓冲区消息构建成 Scene。find 传 `CtxBuffer.find` 的绑定方法。"""

    def __init__(self, *, bot_uid: str = "", bot_names=None, find=None):
        self.bot_uid = str(bot_uid or "")
        self._bot_names = bot_names or (lambda: [])
        self._find = find

    def build(
        self,
        gid: str,
        messages: list[Msg],
        *,
        now: float | None = None,
        cue: str = "",
        proactive: bool = False,
        shadow: bool = False,
        bot_uid: str = "",
        window: int | None = None,
        max_topics: int | None = None,
        idle_end_min: float | None = None,
        topic_enabled: bool = True,
        sticker_placeholder: bool = True,
    ) -> Scene:
        started = time.time()
        now = now or started
        flow = [m for m in (messages or []) if (m.text or "").strip()]
        if not sticker_placeholder:
            # 关掉占位后，纯表情消息整条不进场景（文字里带 [表情] 的仍保留）。
            flow = [m for m in flow if (m.text or "").strip() != "[表情]"]
        current = None
        for m in reversed(flow):
            if m.role != "assistant":
                current = m
                break
        if current is None and flow:
            current = flow[-1]

        bot_uid = str(bot_uid or self.bot_uid or "")
        if not bot_uid:
            for m in flow:
                if m.is_bot and m.uid:
                    bot_uid = m.uid
                    break

        relations: dict[int, Relation] = {}
        prev: Msg | None = None
        prev_rel: Relation | None = None
        # find 的签名是 (gid, msg_id)，与 CtxBuffer.find 一致
        find = (lambda mid: self._find(gid, mid)) if self._find else None
        for m in flow:
            rel = _relation(m, prev=prev, prev_rel=prev_rel, bot_uid=bot_uid, find=find)
            relations[m.seq] = rel
            if m.role != "assistant":
                prev, prev_rel = m, rel

        pair, target = (None, None)
        if current is not None:
            index = flow.index(current)
            pair, target = _pair(current, flow, index, bot_uid=bot_uid, find=find)

        rel_cur = relations.get(current.seq) if current is not None else None
        scene = Scene(
            gid=gid,
            current=current,
            flow=flow,
            relations=relations,
            reply_pair=pair,
            pair_target=target,
            intent=_intent(current, pair, target) if current is not None else "陈述",
            cue=cue or (_cue_of(rel_cur, proactive=proactive, flag=current.flag if current else "")),
            shadow=shadow,
            elapsed_ms=int((time.time() - started) * 1000),
        )
        if topic_enabled:
            scene.topics = _topics(
                flow,
                now=now,
                window=20 if window is None else max(1, int(window)),
                max_topics=3 if max_topics is None else max(1, int(max_topics)),
                idle_end_min=8.0 if idle_end_min is None else max(0.0, float(idle_end_min)),
            )
        scene.elapsed_ms = int((time.time() - started) * 1000)
        return scene


def _who(m: Msg) -> str:
    if m.role == "assistant" or m.is_bot:
        return ME
    return f"{m.name}({m.uid})" if m.uid else (m.name or "群友")


def _line(m: Msg, rel: Relation | None, *, now: float, max_text: int) -> str:
    text = (m.text or "").replace("\n", " ").strip()
    if len(text) > max_text:
        text = text[:max_text] + "…"
    tags: list[str] = []
    if rel is not None and rel.basis in ("reply", "at") and rel.targets:
        names = "、".join(name or uid for uid, name in rel.targets)
        tags.append(f"@{names}")
        if rel.dst_name and rel.dst_name not in (GROUP, ME) and rel.dst_name not in names:
            tags.append(f"→{rel.dst_name}")
        elif rel.dst_name == ME:
            tags.append(f"→{ME}")
    elif rel is not None and rel.basis == "reply":
        tags.append(f"→{rel.dst_name}")
    tag = f"[{' '.join(tags)}]" if tags else ""
    return f"{_who(m)}/{human_time(m.ts, now)}{tag}: {text}"


_AT_TOKEN = re.compile(r"^@[^\s@()]{1,30}\((\d{5,12})\)\s*")


def strip_leading_ats(text: str, at_list: list[tuple[str, str]] | None) -> str:
    """去掉正文开头的 `@昵称(QQ号)` 令牌。

    At 组件渲染出来就是 `@昵称(123456)` 这种固定格式。折叠旧消息时总共只给
    60 个字，一个 @ 令牌就能吃掉一半额度，正文还没开始就被截掉了；而 @ 对象
    在行首的 `[@名字]` 里已经标过，正文里这份是重复信息。

    保守起见只认三种同时成立的情况：行首、`@…(纯数字 QQ)` 格式、括号里的
    QQ 号能在该消息的 `at_list` 里对上。手打的昵称、没有括号 QQ 号的 @、
    以及 @ 别人但 at_list 里没有记录的，都原样保留。
    """
    uids = {str(uid) for uid, _ in (at_list or [])}
    if not uids or not text.startswith("@"):
        return text
    out = text
    for _ in range(5):
        matched = _AT_TOKEN.match(out)
        if not matched or matched.group(1) not in uids:
            break
        out = out[matched.end():]
    return out


def render_scene(scene: Scene, *, max_chars: int = 2000, flow_full: int = 10) -> str:
    """渲染成注入正文（不含 `<group_context>` 外壳）。

    预算顺序（先裁最早、再裁最长）：对话流 → 当前消息 → 媒体 → 话题。
    """
    if scene.current is None or not scene.flow:
        return ""
    now = time.time()
    idx = scene.flow.index(scene.current)

    def render_line(m: Msg, full: bool) -> str:
        rel = scene.relations.get(m.seq)
        return _line(m, rel, now=now, max_text=120 if full else 40)

    head: list[str] = ["【当前话题】", render_line(scene.current, True)]
    if scene.pair_target is not None:
        tgt = scene.pair_target
        q = (tgt.text or "").replace("\n", " ").strip()
        if len(q) > 60:
            q = q[:60] + "…"
        head.append(f"  └ 在回答：{_who(tgt)} 的「{q}」（{scene.intent}，{scene.intent_source}）")
    elif scene.reply_pair and scene.reply_pair[2] == "reply":
        head.append(f"  └ 在回答：{ME} 的上一条（{scene.intent}，{scene.intent_source}）")

    older_all = [render_line(m, True) for m in scene.flow[:idx]]
    older_all = [line for line in older_all if line]
    full_n = max(1, int(flow_full))
    cut = max(0, len(older_all) - full_n)

    def _short(m: Msg) -> str:
        # 媒体条目多留一点：图片转述被截在 60 字会只剩「聊天界面，粉色头…」
        limit = 100 if any(k in (m.text or "") for k in MEDIA_MARKS) else 60
        # 折叠行先去掉行首的 @昵称(QQ号)：它能占掉一半额度，正文就看不见了。
        # 关系对象在行首 `[@名字]` 里已经有，正文这份是重复的。
        clean = strip_leading_ats((m.text or "").replace("\n", " ").strip(), m.at_list)
        folded = replace(m, text=clean) if clean != (m.text or "") else m
        line = _line(folded, scene.relations.get(m.seq), now=now, max_text=120)
        return line if len(line) <= limit else line[:limit] + "…"

    # 时间顺序：老消息在前、新消息在后。之前把最近 10 条放前面、更早的接在后面，
    # 模型读到的时序是乱的（「刚刚」后面跟着「2 分钟前」）。
    older_lines = [_short(m) for m in scene.flow[:idx][:cut]] + older_all[cut:]

    topic_lines: list[str] = []
    # 参与者存的是 uid，渲染要显示昵称；同名/改名以窗口内最后一次出现的为准
    name_of = {m.uid: m.name for m in scene.flow if m.uid and m.name}
    for t in scene.topics:
        # 已结束太久的话题不再占位，只保留半小时内的
        if t.status == "已结束" and now - t.last_at > 1800:
            continue
        who = "、".join(name_of.get(u, u) for u in t.participants[:3]) or "群"
        topic_lines.append(
            f"{len(topic_lines) + 1}. {t.name}（{who}，{human_time(t.last_at, now)}，{t.status}）"
        )
        if len(topic_lines) >= 2:
            break

    def assemble(o_lines: list[str], t_lines: list[str]) -> str:
        parts: list[str] = list(head)
        if o_lines:
            parts.append("【更早的背景】")
            parts.extend(o_lines)
        if t_lines:
            parts.append("【在聊的话题】")
            parts.extend(t_lines)
        return "\n".join(parts)

    limit = max(200, int(max_chars))
    text = assemble(older_lines, topic_lines)
    while len(text) > limit and older_lines:
        older_lines.pop(0)
        text = assemble(older_lines, topic_lines)
    if len(text) > limit:
        topic_lines = []
        text = assemble(older_lines, topic_lines)
    if len(text) > limit:
        # 最后手段：把当前消息裁短
        cur = (scene.current.text or "").replace("\n", " ").strip()
        head[1] = f"{_who(scene.current)}/{human_time(scene.current.ts, now)}: {cur[:60]}…"
        text = assemble(older_lines, [])
    return text[:limit]


def judge_hint(scene: Scene, *, max_chars: int = 120) -> str:
    """给判定模型看的一行摘要：谁在回谁、意图、在聊什么。

    判定与注入共用同一套关系结构，但判定只要一句：小模型看长了反而失焦。
    拿不到当前消息就返回空串，调用方拼进提示词时按「无」处理。
    """
    cur = scene.current
    if cur is None:
        return ""
    rel = scene.relations.get(cur.seq)
    to = ""
    if rel is not None and rel.dst_name and rel.dst_name != GROUP:
        to = f" → {rel.dst_name}"
    extra = ""
    pair, target = scene.reply_pair, scene.pair_target
    if pair and target is not None:
        excerpt = (target.text or "").strip().replace("\n", " ")[:24]
        basis = "引用" if pair[2] == "reply" else "回应"
        extra = f"（{basis} {target.name} 的「{excerpt}」）"
    text = f"当前消息：{cur.name}{to}{extra}；意图={scene.intent}（{scene.intent_source}）"
    if scene.topics:
        name_of = {m.uid: m.name for m in scene.flow if m.uid}
        t = scene.topics[0]
        who = "、".join(name_of.get(u, u) for u in t.participants[:3])
        text += f"；在聊：{t.name}" + (f"（{who}）" if who else "")
    return text[:max_chars]


class SceneLog:
    """最近 N 条场景记录，落盘 scene.json（best-effort，不阻塞请求）。"""

    def __init__(self, path: Path, max_items: int = 20, keep_days: int = 7):
        self.path = Path(path)
        self.max_items = max(5, int(max_items))
        self.keep_sec = max(1, int(keep_days)) * 86400
        self.items: list[dict] = []
        self._last_save = 0.0
        self._dirty = 0
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            items = raw.get("items") if isinstance(raw, dict) else raw
            if isinstance(items, list):
                self.items = [x for x in items if isinstance(x, dict)]
        except Exception:  # noqa: BLE001
            self.items = []

    def add(self, record: dict) -> None:
        self.items.append(record)
        cutoff = time.time() - self.keep_sec
        self.items = [
            x for x in self.items if float(x.get("ts") or 0) >= cutoff
        ][-self.max_items :]
        self._dirty += 1
        if self._dirty >= 10 or time.time() - self._last_save > 60:
            self.save()

    def save(self) -> None:
        tmp = self.path.with_suffix(".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp.write_text(
                json.dumps({"items": self.items}, ensure_ascii=False), encoding="utf-8"
            )
            tmp.replace(self.path)
            self._last_save = time.time()
            self._dirty = 0
        except Exception:  # noqa: BLE001
            pass

    def recent(self, limit: int = 5, gid: str = "") -> list[dict]:
        items = self.items
        if gid:
            items = [x for x in items if str(x.get("gid") or "") == gid]
        return list(reversed(items[-max(1, int(limit)) :]))
