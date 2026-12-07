# -*- coding: utf-8 -*-
"""纯逻辑单测：不启动 AstrBot，直接跑。

    python tests/test_core.py

覆盖：上下文缓冲/水位线、时间格式化、两段式渲染、判定结果解析、捕获过滤器、
状态机与闸门、冷场开话题、休眠、读图、场景理解、话题命名、手动模式、
被叫识别、隐私路径抹除、引用框省略、群范围解析、公开默认值。
"""

from __future__ import annotations

import datetime
import sys
import time
from pathlib import Path

import types

# 仓库根就是插件目录（AstrBot 按目录加载插件）。测试里把它映射成
# metadata.yaml 里固定的包名，避免依赖 clone 出来的目录名。
_ROOT = Path(__file__).resolve().parent.parent
_pkg = types.ModuleType("astrbot_plugin_chatterbox")
_pkg.__path__ = [str(_ROOT)]  # 当作包，让 core/ modules/ 能被找到
sys.modules["astrbot_plugin_chatterbox"] = _pkg

from astrbot_plugin_chatterbox.core import decide  # noqa: E402
from astrbot_plugin_chatterbox.core import naming  # noqa: E402
from astrbot_plugin_chatterbox.core.ctx import (  # noqa: E402
    CtxBuffer,
    Msg,
    human_time,
    render,
)
from astrbot_plugin_chatterbox.modules.capture import Capture  # noqa: E402

PASS = 0
FAIL = 0


def check(name: str, cond: bool, detail: str = "") -> None:
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ok   {name}")
    else:
        FAIL += 1
        print(f"  FAIL {name} {detail}")


# ───────── 上下文缓冲 ─────────

def test_buffer() -> None:
    buf = CtxBuffer(maxlen_per_group=10)
    a = buf.add("g1", role="user", name="小明", uid="10001", text="在吗")
    b = buf.add("g1", role="user", name="小红", uid="10002", text="在")
    c = buf.add("g1", role="assistant", name="话匣子", uid="bot", text="我在")

    check("缓冲条数", len(buf.recent("g1", 99)) == 3)
    check("seq 单调递增", a.seq < b.seq < c.seq)
    check("after 排除 bot 自己的消息", [m.text for m in buf.after("g1", a.seq)] == ["在"])
    check("last_seq 取最新", buf.last_seq("g1") == c.seq)
    check("空群不报错", buf.recent("nope", 5) == [] and buf.after("nope", 0) == [])

    # v0.20 M0：场景层字段与按 id 查找
    d = buf.add(
        "g1",
        role="user",
        name="小刚",
        uid="10003",
        text="@小明 在的",
        msg_id="m42",
        at_list=[("10001", "小明")],
        reply_to="m41",
    )
    check("msg_id 落库", d.msg_id == "m42", d.msg_id)
    check("at_list 落库", d.at_list == [("10001", "小明")], repr(d.at_list))
    check("reply_to 落库", d.reply_to == "m41", d.reply_to)
    check("user 默认 is_bot=False", d.is_bot is False)
    check("按 msg_id 找得到", (buf.find("g1", "m42") or d).seq == d.seq)
    check("找不到返回 None", buf.find("g1", "nope") is None)
    check("空 id 返回 None", buf.find("g1", "") is None)
    check("upto_seq 截断到边界", buf.recent("g1", 99, upto_seq=b.seq)[-1].seq == b.seq)
    check("upto_seq 不含更晚消息", all(m.seq <= b.seq for m in buf.recent("g1", 99, upto_seq=b.seq)))
    check("upto_seq=None 取最新", buf.recent("g1", 1)[-1].seq == d.seq)

    botmsg = buf.add("g1", role="assistant", name="话匣子", uid="bot", text="我说的", is_bot=True)
    check("bot 消息打标", botmsg.is_bot is True)

    for i in range(20):
        buf.add("g1", role="user", name="x", uid="1", text=f"m{i}")
    check("环形缓冲不超上限", len(buf.recent("g1", 999)) == 10)

    # 会话历史裁剪（v0.18.0）：0 = 全不要，N = 只留最近 N 条
    from astrbot_plugin_chatterbox.core.ctx import trim_contexts

    hist = [{"role": "user", "content": "a"}, {"role": "assistant", "content": "b"}, {"role": "user", "content": "c"}]
    check("history=0 全丢", trim_contexts(hist, 0) == [])
    check("history 负数也全丢", trim_contexts(hist, -3) == [])
    check("history=2 只留最近两条", trim_contexts(hist, 2) == hist[1:])
    check("条数不足时原样返回", trim_contexts(hist, 9) is hist)
    check("非列表原样返回", trim_contexts("x", 0) == "x")

    # 手动模式优先于休眠时间窗（v0.19.0：/offair 锁定、/onair 与 /lurk 强制醒着）
    from astrbot_plugin_chatterbox.core.presence import should_sleep

    check("没手动过 -> 跟时间窗（窗内睡）", should_sleep("", True) is True)
    check("没手动过 -> 跟时间窗（窗外醒）", should_sleep("", False) is False)
    check("手动 offair -> 窗外也睡", should_sleep("sleep", False) is True)
    check("手动 onair/lurk -> 窗内也醒", should_sleep("awake", True) is False)
    check("未知取值按时间窗处理", should_sleep("xxx", True) is True)

    # v0.24.6：手动 awake 只在当前这段窗口有效，跨进下一次休眠窗口就作废
    from astrbot_plugin_chatterbox.core.presence import entering_sleep_window

    check("窗口翻转：窗外 -> 窗内算进入", entering_sleep_window(False, True) is True)
    check("窗口翻转：一直在窗内不算进入", entering_sleep_window(True, True) is False)
    check("窗口翻转：窗内 -> 窗外不算进入", entering_sleep_window(True, False) is False)
    check("窗口翻转：刚启动（None）不清手动", entering_sleep_window(None, True) is False)

    # 指令识别（v0.19.1）：命令消息不能被当成「被叫到」，否则 /onair 一进来就变「已加时」
    from astrbot_plugin_chatterbox.core.commands import is_plugin_command, strip_wake_prefix

    check("去唤醒前缀", strip_wake_prefix("/onair", ["/"]) == "onair")
    check("没有前缀原样返回", strip_wake_prefix("onair", ["/"]) == "onair")
    check("/onair 算指令", is_plugin_command("/onair", ["/"]))
    check("大小写不敏感", is_plugin_command("/OnAir", ["/"]))
    check("指令带参数也算", is_plugin_command("/onair 123", ["/"]))
    check("普通消息不算指令", not is_plugin_command("/今天天气不错", ["/"]))
    check("空文本不算指令", not is_plugin_command("   ", ["/"]))
    check("没配前缀也能认", is_plugin_command("lurk", []))
    check("多前缀任选其一", is_plugin_command("!offair", ["/", "!"]))

    # 主动接话的上下文引导（v0.19.2）：不要求回应最后一条
    from astrbot_plugin_chatterbox.core.ctx import group_context_block

    pro = group_context_block("【当前话题】\n甲: 白饭呢", proactive=True)
    check("主动接话带「不必回应最后一条」", "不一定" in pro and "最后一条" in pro)
    check("主动接话仍包在 group_context 里", pro.startswith("<group_context>") and pro.endswith("</group_context>"))
    atm = group_context_block("【当前话题】\n甲: 白饭呢", proactive=False)
    check("被 @ 时不加引导", "不一定" not in atm)
    check("空上下文不产生只剩引导的块", "不一定" not in group_context_block("", proactive=True))


# ───────── 时间格式化 ─────────

def test_time() -> None:
    base = datetime.datetime(2026, 11, 9, 15, 0, 0)
    now = base.timestamp()
    cases = [
        (now - 10, "刚刚"),
        (now - 59, "刚刚"),
        (now - 180, "3分钟前"),
        (now - 59 * 60, "59分钟前"),
        (now - 2 * 3600, "2小时前"),
        (now - 4 * 3600, "4小时前"),
        (now - 11 * 3600 - 10, datetime.datetime.fromtimestamp(now - 11 * 3600 - 10).strftime("%H:%M")),
        (
            datetime.datetime(2026, 11, 8, 22, 3).timestamp(),
            "昨天 22:03",
        ),
        (
            datetime.datetime(2026, 11, 6, 15, 20).timestamp(),
            "11-06 15:20",
        ),
    ]
    for ts, want in cases:
        got = human_time(ts, now)
        check(f"时间 {want}", got == want, f"got={got}")
    check("未来时间不炸", human_time(now + 60, now) == "刚刚")


# ───────── 两段式渲染 ─────────

def test_render() -> None:
    now = time.time()
    buf = CtxBuffer()
    for i in range(12):
        buf.add("g", role="user", name=f"人{i}", uid=str(100 + i), text=f"话{i}", ts=now - (12 - i) * 60)
    buf.add("g", role="assistant", name="话匣子", uid="bot", text="我说的", ts=now - 30)
    msgs = buf.recent("g", 99)

    text = render(msgs, recent=5, now=now)
    check("有【更早的背景】段", "【更早的背景】" in text, text[:80])
    check("有【当前话题】段", "【当前话题】" in text)
    check("有分隔线", "────────" in text)
    check("bot 发言标成「自己说过」", "我[自己说过]/刚刚: 我说的" in text, text)
    check("bot 标记不污染群友行", "群友" not in "我[自己说过]/刚刚: 我说的")
    check("带相对时间", "人11(111)/1分钟前: 话11" in text, text)
    check("当前话题只包含最近 5 条", text.split("【当前话题】")[1].count("\n") == 5, text.split("【当前话题】")[1])

    one = render([msgs[-1]], recent=5, now=now)
    check("全在当前话题时不出现背景段", "【更早的背景】" not in one and "【当前话题】" in one, one)

    fat = CtxBuffer(maxlen_per_group=50)
    for i in range(30):
        fat.add("g", role="user", name="x", uid="1", text="啊" * 300, ts=now)
    long_text = render(fat.recent("g", 99), now=now)
    check("超长整体截断", "…（前略）" in long_text, long_text[:40])
    check("单条超长先被截到 200 字", ("啊" * 250) not in long_text)
    check("空列表返回空串", render([]) == "")


# ───────── 判定提示词与解析 ─────────

def test_prompt_and_parse() -> None:
    prompt = decide.build_prompt(
        "",
        bot_names="话匣子",
        messages="小明(1/刚刚): 在吗",
        persona_name="小匣",
        persona_mask="嘴很贫",
    )
    check("提示词含人格名", "人格面具是：小匣" in prompt, prompt[:80])
    check("提示词含人格正文", "嘴很贫" in prompt)
    check("提示词含上下文", "小明(1/刚刚): 在吗" in prompt)

    no_persona = decide.build_prompt("", bot_names="x", messages="m")
    check("无人设时用兜底文案", "普通的群友" in no_persona)

    custom = decide.build_prompt(
        '{"a":1} 看 {messages} 判断', bot_names="x", messages="M1"
    )
    check("自定义提示词里的花括号不炸", '{"a":1}' in custom and "M1" in custom, custom)

    for raw, yes, reason, unparsed in [
        ("REPLY | 他在叫我", True, "他在叫我", False),
        ("SKIP | 他们在互相聊", False, "他们在互相聊", False),
        ("reply|lower case", True, "lower case", False),
        ("SKIP：他们在互相聊", False, "他们在互相聊", False),
        ("", False, "模型空回复", True),
        ("我觉得应该回复吧", False, "我觉得应该回复吧", True),
    ]:
        got = decide._parse(raw)
        check(f"解析 {raw[:16]!r}", got == (yes, reason, unparsed), f"-> {got}")


# ───────── 捕获过滤 ─────────

class FakeEvent:
    def __init__(self, gid="100000001", uid="10001", self_id="999", text="你好", chain=None):
        self._gid, self._uid, self._self, self._text = gid, uid, self_id, text
        self._chain = chain or []

    def get_group_id(self):
        return self._gid

    def get_sender_id(self):
        return self._uid

    def get_self_id(self):
        return self._self

    def get_sender_name(self):
        return "小明"

    def get_message_str(self):
        return self._text

    def get_messages(self):
        return self._chain


def test_capture() -> None:
    buf = CtxBuffer()
    cap = Capture(buf, lambda: ["100000001"])

    check("私聊不收（group_id 为空）", cap.feed(FakeEvent(gid="")) is None)
    check("非目标群不收", cap.feed(FakeEvent(gid="777")) is None)
    check("bot 自己的消息不收", cap.feed(FakeEvent(uid="999")) is None)
    check("指令不收", cap.feed(FakeEvent(text="/help")) is None)
    check("正常群消息收下", cap.feed(FakeEvent()) is not None)
    check("收下后缓冲有 1 条", len(buf.recent("100000001", 99)) == 1)

    class Image:
        pass

    msg = cap.feed(FakeEvent(uid="10002", text="", chain=[Image()]))
    check("纯图片记占位符", msg is not None and msg.text == "[图片]", repr(msg and msg.text))

    # v0.20 M0：@ 全量、引用 id、引用 bot 兜底
    class At:
        def __init__(self, qq, name=""):
            self.qq, self.name = qq, name

    class Reply:
        def __init__(self, mid="", sender=0, nick=""):
            self.id, self.sender_id, self.sender_nickname = mid, sender, nick

    msg = cap.feed(FakeEvent(uid="10002", text="@小明 在的", chain=[At("10001", "小明"), At("all")]))
    check("at_list 收集全部 @", msg.at_list == [("10001", "小明"), ("all", "")], repr(msg and msg.at_list))

    msg = cap.feed(FakeEvent(uid="10002", text="引用回复", chain=[Reply("m123", "10001", "小明")]))
    check("reply_to 取引用 id", msg.reply_to == "m123", repr(msg and msg.reply_to))

    msg = cap.feed(FakeEvent(uid="10002", text="引用 bot", chain=[Reply("", "999", "话匣子")]))
    check("引用 bot 且无 id 时记 bot", msg.reply_to == "bot", repr(msg and msg.reply_to))

    msg = cap.feed(FakeEvent(uid="10002", text="普通消息"))
    check("没有 @/引用时为空", msg.at_list == [] and msg.reply_to == "", repr(msg and (msg.at_list, msg.reply_to)))

    # v0.24.8：区分「@ bot」与「只引用 bot」——上次失效就坏在这一步
    msg = cap.feed(FakeEvent(uid="10002", text="引用你的话", chain=[Reply("m888", "999", "话匣子")]))
    check("引用 bot（带 id）标记 reply_bot", msg.reply_bot and not msg.at_bot, repr(msg and (msg.reply_bot, msg.at_bot)))
    msg = cap.feed(FakeEvent(uid="10002", text="@bot 在吗", chain=[At("999", "话匣子")]))
    check("@bot 标记 at_bot", msg.at_bot and not msg.reply_bot, repr(msg and (msg.reply_bot, msg.at_bot)))
    msg = cap.feed(
        FakeEvent(uid="10002", text="@bot 引用你的话", chain=[Reply("m889", "999", "话匣子"), At("999", "话匣子")])
    )
    check("引用+@ bot 两个标记都为真", msg.reply_bot and msg.at_bot, repr(msg and (msg.reply_bot, msg.at_bot)))
    msg = cap.feed(FakeEvent(uid="10002", text="引用别人的话", chain=[Reply("m890", "10003", "小红")]))
    check("引用别人不算 reply_bot", not msg.reply_bot and not msg.at_bot, repr(msg and (msg.reply_bot, msg.at_bot)))

    # v0.23.1：别的 bot 的报错文本不当聊天
    check(
        "报错文本被拦",
        cap.feed(
            FakeEvent(
                uid="10002",
                text="LLM 响应错误: All chat models failed: APIConnectionError: Connection error.",
            )
        )
        is None,
    )
    check(
        "正常提到错误不拦",
        cap.feed(FakeEvent(uid="10003", text="刚才那个错误提示是啥意思")) is not None,
    )
    check(
        "超长引用报错不拦",
        cap.feed(FakeEvent(uid="10004", text="LLM 响应错误讨论：" + "啊" * 320)) is not None,
    )


def test_flags_and_hint() -> None:
    now = time.time()
    buf = CtxBuffer()
    buf.add("g", role="user", name="小明", uid="1", text="这个怎么弄", ts=now, flag="叫我")
    buf.add("g", role="user", name="小红", uid="2", text="话匣子你在吗", ts=now, flag="提到名字")
    text = render(buf.recent("g", 9), recent=5, now=now)
    check("渲染带触发标记", "[叫我]" in text and "[提到名字]" in text, text)

    check(
        "hint 识别 @",
        decide.build_hint([buf.recent("g", 9)[0]], "话匣子") == "最新这几条里有人 @ 了你。",
        decide.build_hint([buf.recent("g", 9)[0]], "话匣子"),
    )
    check("hint 识别名字", "提到了你的名字" in decide.build_hint([buf.recent("g", 9)[1]], "话匣子"))
    check("无标记时 hint 为空", decide.build_hint([Msg(1, "user", "x", "1", "嗯", now)]) == "")


def test_prompt_v2() -> None:
    p = decide.build_prompt("", bot_names="话匣子", messages="M", persona_mask="嘴贫", hint="有人@了你。")
    check("提示词不再说「不懂就不说」", "不感兴趣" not in p, p[:120])
    check("提示词含 stack_size", "最近 0 条" in p or "（无）" in p)
    check("提示词含通用接话规则", "有人直接问你" in p and "补充有用信息" in p, p[:120])
    check("提示词改成直接问是否参与", "请判断你是否会参与聊天" in p)
    check("判断依据整段已删除", "判断依据" not in p and "你刚说过话不久" not in p)
    check("提示词含输出格式", "REPLY" in p and "SKIP" in p)
    check("提示词带入触发提示", "注意：有人@了你。" in p)
    check("关掉理由后输出规格变简单", "不超过 15 字的理由" not in decide.build_prompt("", bot_names="x", messages="m", require_reason=False))
    check("判定提示词不再自带图片说明", "[图片: …]" not in p)

    # D14：无人格、不同人格下通用规则和输出格式都稳定，默认不含作者身份/风格
    no_persona = decide.build_prompt("", bot_names="机器人", messages="m")
    role_a = decide.build_prompt("", bot_names="机器人", messages="m", persona_name="角色A", persona_mask="冷静")
    role_b = decide.build_prompt("", bot_names="机器人", messages="m", persona_name="角色B", persona_mask="活泼")
    rules = ("有人直接问你", "补充有用信息", "REPLY", "SKIP")
    check("无人格也含通用规则", all(x in no_persona for x in rules), no_persona[:120])
    check("不同人格下规则一致", all(x in role_a and x in role_b for x in rules))
    check("人格只影响表达不覆盖规则", "人格只影响表达" in role_a and "人格只影响表达" in role_b)
    check("默认提示词无作者身份/风格", all(
        x not in role_a for x in ("话匣子", "说话很短", "不超过 40 字")
    ))

    # 场景检查：普通闲聊、可推进的闲聊、别人私密对话都按「相关性 + 补充价值」判断，
    # 不再用「只是闲聊 → SKIP」一刀切（C1）
    plain = decide.build_prompt("", bot_names="机器人", messages="甲: 今天好热\n乙: 是啊")
    useful = decide.build_prompt("", bot_names="机器人", messages="甲: 有人知道这个报错怎么修吗")
    private = decide.build_prompt("", bot_names="机器人", messages="甲: 你晚上吃啥\n乙: 随便")
    check("普通闲聊不再一刀切 SKIP", "只是闲聊" not in plain, plain[:120])
    check("SKIP 条件限定为无关/无价值/打断", "与你无关" in plain and "打断" in plain)
    check("可推进的闲聊保留 REPLY 条件", "补充有用信息" in useful and "报错怎么修" in useful)
    check("别人私密对话仍可判 SKIP", "打断别人的闲聊" in private and "你晚上吃啥" in private)
    check("三种场景输出格式一致", all(
        "REPLY" in p and "SKIP" in p for p in (plain, useful, private)
    ))

    # 判定专用人格（v0.14.0）：填了就只用它，留空/纯空白则跟随会话人格
    name, mask = decide.pick_judge_persona("判定用 200 字", "测试机器人", "完整人格 1362 字")
    check("填了判定人格就用它", (name, mask) == ("判定专用", "判定用 200 字"), f"{name} {mask}")
    check("留空回退会话人格", decide.pick_judge_persona("", "测试机器人", "完整") == ("测试机器人", "完整"))
    check("只有空白也算没填", decide.pick_judge_persona("  \n\t ", "测试机器人", "完整") == ("测试机器人", "完整"))

    # 判定模型存在性校验（C3）：无效 ID 回退会话模型并给出可操作说明
    exists = lambda pid: pid == "有效模型"
    check("配置的模型有效就用它", decide.pick_judge_provider("有效模型", exists, "会话模型") == ("有效模型", ""))
    check("未配置则跟随会话模型", decide.pick_judge_provider("", exists, "会话模型") == ("会话模型", ""))
    check("无效 ID 回退会话模型",
          decide.pick_judge_provider("已删除模型", exists, "会话模型") ==
          ("会话模型", "判定模型 已删除模型 不存在或已失效"))
    check("无效 ID 且无会话模型返回空", decide.pick_judge_provider("已删除模型", exists, "")[0] == "")

    # 活跃态是否引入判定模型（v0.15.0）
    check("概率没过就不管开关", decide.pick_active_action(0.9, 0.5, True) == "skip_prob")
    check("概率刚好等于阈值算没过", decide.pick_active_action(0.5, 0.5, False) == "skip_prob")
    check("概率过了 + 引入模型 -> 判定", decide.pick_active_action(0.1, 0.5, True) == "judge")
    check("概率过了 + 不引入 -> 直接接", decide.pick_active_action(0.1, 0.5, False) == "reply_prob")


def test_retry() -> None:
    import asyncio

    class FakeResp:
        completion_text = "REPLY | 有人在叫我"

    class FakeCtx:
        def __init__(self):
            self.calls = 0

        async def llm_generate(self, **_kw):
            self.calls += 1
            if self.calls == 1:
                raise asyncio.TimeoutError()
            return FakeResp()

    ctx = FakeCtx()
    v = asyncio.run(
        decide.judge(ctx, "p", "", "话匣子", [Msg(1, "user", "x", "1", "在吗", time.time())], timeout=2)
    )
    check("超时后自动重试并成功", v.yes and ctx.calls == 2, f"yes={v.yes} calls={ctx.calls}")

    class DeadCtx:
        async def llm_generate(self, **_kw):
            raise asyncio.TimeoutError()

    v2 = asyncio.run(
        decide.judge(DeadCtx(), "p", "", "话匣子", [Msg(1, "user", "x", "1", "在吗", time.time())], timeout=1)
    )
    check("两次都超时判 SKIP 且标记异常", (not v2.yes) and v2.unparsed and "超时" in v2.reason, v2.reason)


def test_at_detection() -> None:
    """@ 组件的识别：判定模型看不到 @，全靠这里补标记。"""

    class At:
        def __init__(self, qq):
            self.qq = qq

    class Plain:
        pass

    buf = CtxBuffer()
    cap = Capture(buf, lambda: ["100000001"], bot_names=lambda: ["话匣子", "小匣"])

    ev = FakeEvent(uid="10001", text="这个怎么弄", chain=[At("999")])
    msg = cap.feed(ev)
    check("被 @ 时打上「叫我」标记", msg is not None and msg.flag == "叫我", repr(msg and msg.flag))

    ev2 = FakeEvent(uid="10002", text="话匣子在吗", chain=[Plain()])
    msg2 = cap.feed(ev2)
    check("提到名字时打标记", msg2 is not None and msg2.flag == "提到名字", repr(msg2 and msg2.flag))

    ev3 = FakeEvent(uid="10003", text="小匣帮我看下", chain=[At("12345")])
    msg3 = cap.feed(ev3)
    check("外号也能识别", msg3 is not None and msg3.flag == "提到名字", repr(msg3 and msg3.flag))

    ev4 = FakeEvent(uid="10004", text="@别人 你看", chain=[At("12345")])
    msg4 = cap.feed(ev4)
    check("@ 别人不算叫我", msg4 is not None and msg4.flag == "", repr(msg4 and msg4.flag))


def test_presence_and_gate() -> None:
    from astrbot_plugin_chatterbox.core.gate import Gate, gap_blocks
    from astrbot_plugin_chatterbox.core.presence import Presence

    class FakeCfg:
        def __init__(self, **kw):
            self.kw = kw

        def num(self, path, default=0.0):
            return self.kw.get(path, default)

        def integer(self, path, default=0):
            return self.kw.get(path, default)

    cfg = FakeCfg(
        **{
            "state.active_ttl_min": 30.0,
            "state.extend_per_trigger_min": 3.0,
            "state.active_max_min": 120.0,
            "state.extend_cooldown_min": 5.0,
            "gate.gate_window_sec": 300.0,
            "gate.gate_max": 3,
        }
    )
    p = Presence(cfg)
    t = 1_000_000.0

    check("默认潜水", p.state_of("g1") == "dive")
    check("首次触发进活跃", p.on_trigger("g1", t) == "enter" and p.is_active("g1"))
    check("活跃 30 分钟", p.remaining_sec("g1", t) == 1800)
    check("再触发是续期", p.on_trigger("g1", t + 60) == "extend")
    check("续期 +3 分钟", abs(p.remaining_sec("g1", t + 60) - (1800 - 60 + 180)) <= 1)

    p2 = Presence(cfg)
    p2.on_trigger("g2", t)
    check("未到期不回落", p2.refresh("g2", t + 1700) is False)
    check("到期回落", p2.refresh("g2", t + 1801) is True and p2.state_of("g2") == "dive")
    check("回落即冷却", p2.on_trigger("g2", t + 1802) == "cooldown")
    # tick 每秒调一次 refresh，靠「返回值只 True 一次」决定要不要打日志；
    # 幂等性错了就会每秒刷一行（或一行都不打，见 v0.12.2 的 probe 日志顺序修复）
    check("回落只报一次", p2.refresh("g2", t + 1803) is False)
    check("冷却时长按配置 5 分钟", abs(p2.get("g2").cooldown_until - (t + 1801) - 300) <= 1)
    check("冷却期触发不改状态", p2.state_of("g2") == "dive" and p2.get("g2").expires_at == 0.0)

    p3 = Presence(cfg)
    p3.on_trigger("g3", t)
    for i in range(1, 60):
        p3.on_trigger("g3", t + 60 * i)
    check("续期受硬顶限制", p3.remaining_sec("g3", t + 59 * 60) <= 120 * 60)
    check("到顶后不再续期", p3.on_trigger("g3", t + 60 * 60) == "capped")

    # 面板手动进活跃（v0.13.0）：人不看冷却，点了就进；但发言仍由闸门管
    p4 = Presence(cfg)
    p4.on_trigger("g4", t)
    p4.refresh("g4", t + 1801)  # 到期回潜水并进入冷却
    check("冷却期手动也能进活跃", p4.force_active("g4", t + 1802) == "enter")
    check("手动进活跃走默认 TTL 30 分钟", p4.remaining_sec("g4", t + 1802) == 1800)
    check("手动进活跃清掉冷却", p4.get("g4").cooldown_until == 0.0)
    check("已在活跃再点算加时", p4.force_active("g4", t + 1810) == "extend")
    check("加时后还在活跃", p4.remaining_sec("g4", t + 1810) > 1800)
    p4.enter_sleep("g4")
    check(
        "休眠态不给进活跃",
        p4.force_active("g4", t + 1820) == "asleep" and p4.state_of("g4") == "sleep",
    )

    g = Gate(cfg)
    st = p.get("g4")
    st.speak_ts.clear()
    check("空窗口放行", g.allow(st, t) == (True, ""))
    for _ in range(3):
        g.record(st, t)
    ok, why = g.allow(st, t + 1)
    check("超额拦截", ok is False and why == "gate", f"{ok} {why}")
    check("窗口滑过后放行", g.allow(st, t + 301) == (True, ""))

    # 最小间隔：防止 @ 的分段回复和主动接话贴在一起
    check("从没说过 -> 放行", g.gap_ok(0.0, t, 25.0) is True)
    check("刚说过 -> 拦住", g.gap_ok(t - 3, t, 25.0) is False)
    check("隔够 25 秒 -> 放行", g.gap_ok(t - 25, t, 25.0) is True)
    check("间隔为 0 -> 总是放行", g.gap_ok(t - 0.1, t, 0.0) is True)

    # 叫名字（force）不受最小间隔限制：触发阶段已经记过发言配额（U5-2 回归）
    check("force 刚说过也放行", gap_blocks(True, t - 1, t, 25.0) is False)
    check("非 force 刚说过仍拦", gap_blocks(False, t - 1, t, 25.0) is True)
    check("非 force 间隔够放行", gap_blocks(False, t - 25, t, 25.0) is False)


def test_probe() -> None:
    """M4 冷场开话题的状态迁移。"""
    from astrbot_plugin_chatterbox.core.decide import build_probe_prompt
    from astrbot_plugin_chatterbox.core.presence import Presence

    class FakeCfg:
        def __init__(self, **kw):
            self.kw = kw

        def num(self, path, default=0.0):
            return self.kw.get(path, default)

        def integer(self, path, default=0):
            return self.kw.get(path, default)

    cfg = FakeCfg(
        **{
            "state.active_ttl_min": 30.0,
            "state.extend_per_trigger_min": 3.0,
            "state.active_max_min": 120.0,
            "state.extend_cooldown_min": 5.0,
        }
    )
    p = Presence(cfg)
    t = 2_000_000.0
    idle = 600.0
    cd = 900.0

    check("潜水态不能开话题", p.can_probe("p1", t, idle_sec=idle, cooldown_sec=cd, last_user_at=t) == (False, "not_active"))

    p.on_trigger("p1", t)
    check("刚活跃且刚有人说话 -> 不够静默", p.can_probe("p1", t + 60, idle_sec=idle, cooldown_sec=cd, last_user_at=t + 60) == (False, "not_idle"))
    check("静默够久 -> 可开", p.can_probe("p1", t + 700, idle_sec=idle, cooldown_sec=cd, last_user_at=t) == (True, ""))
    check("没有历史发言记录 -> 不贸然开口", p.can_probe("p1", t + 700, idle_sec=idle, cooldown_sec=cd, last_user_at=0) == (False, "no_history"))
    check("活跃快结束 -> 不开口", p.can_probe("p1", t + 1750, idle_sec=idle, cooldown_sec=cd, last_user_at=t) == (False, "active_expiring"))

    p.start_probe("p1", t + 700, 240)
    check("进入 probing", p.is_probing("p1") and p.state_of("p1") == "probing")
    check("probing 也算在场", p.is_active("p1"))
    check("probing 剩余时间按观察窗口算", p.remaining_sec("p1", t + 700) == 240)

    check("冷却内不能再开", p.can_probe("p1", t + 800, idle_sec=idle, cooldown_sec=cd, last_user_at=t + 750)[1] == "not_active")

    # 有人接话 -> 回活跃并续期
    moved = p.tick_probe("p1", t + 800, last_user_at=t + 750)
    check("有人接话回活跃", moved == "answered" and p.state_of("p1") == "active", moved)
    check("接话后续期", p.remaining_sec("p1", t + 800) > 0)

    # 没人接 -> 到点回潜水
    p2 = Presence(cfg)
    p2.on_trigger("p2", t)
    p2.start_probe("p2", t + 700, 240)
    check("窗口内无人理 -> 尚未回落", p2.tick_probe("p2", t + 900, last_user_at=t) == "")
    moved2 = p2.tick_probe("p2", t + 950, last_user_at=t)
    check("到点没人理 -> 回潜水", moved2 == "timeout" and p2.state_of("p2") == "dive", moved2)
    check("回潜水后进入冷却", p2.on_trigger("p2", t + 960) == "cooldown")
    check("探话超时也进冷却", abs(p2.get("p2").cooldown_until - (t + 950) - 300) <= 1)

    # probing 到期也能被 refresh 兜住（tick 顺序不同也不会卡住）
    p3 = Presence(cfg)
    p3.on_trigger("p3", t)
    p3.start_probe("p3", t + 700, 240)
    check("refresh 兜住 probing 到期", p3.refresh("p3", t + 1000) is True and p3.state_of("p3") == "dive")

    tmpl = build_probe_prompt("", "小匣", "嘴贫", [], 8)
    check("开话题提示词含人格", "小匣" in tmpl and "嘴贫" in tmpl)
    check("开话题提示词无空群也成句", "你想自然地起个话头" in tmpl, tmpl[-40:])
    check("开话题提示词按用户要求精简", "不超过 30 字" not in tmpl)
    fallback = build_probe_prompt("", "", "", [], 8)
    check("开话题无人格时用中性兜底", "这个机器人" in fallback and "话匣子" not in fallback and "说话很短" not in fallback, fallback)
    custom = build_probe_prompt('{messages}|{persona_name}|{"x":1}', "名", "", [], 8)
    check("自定义模板花括号不炸", '{"x":1}' in custom and "名" in custom)


def test_sleep() -> None:
    """休眠窗口（含跨午夜）与状态迁移。"""
    from astrbot_plugin_chatterbox.core.presence import Presence, parse_hhmm

    class FakeCfg:
        def __init__(self, **kw):
            self.kw = kw

        def bool(self, path, default=False):
            return self.kw.get(path, default)

        def text(self, path, default=""):
            return self.kw.get(path, default)

        def num(self, path, default=0.0):
            return self.kw.get(path, default)

    def ts(hour: int, minute: int) -> float:
        return datetime.datetime(2026, 11, 10, hour, minute).timestamp()

    base = {
        "state.active_ttl_min": 30.0,
        "state.extend_per_trigger_min": 3.0,
        "state.active_max_min": 120.0,
        "state.extend_cooldown_min": 5.0,
    }

    p = Presence(
        FakeCfg(
            **base,
            **{"sleep.enabled": True, "sleep.start": "00:00", "sleep.end": "08:00"},
        )
    )
    check("23:59 未休眠", p.in_sleep_window(ts(23, 59)) is False)
    check("00:00 进休眠", p.in_sleep_window(ts(0, 0)) is True)
    check("07:59 仍在休眠", p.in_sleep_window(ts(7, 59)) is True)
    check("08:00 结束休眠", p.in_sleep_window(ts(8, 0)) is False)
    check("中午不休眠", p.in_sleep_window(ts(12, 0)) is False)

    # 跨午夜窗口 23:00–07:00
    cross = Presence(
        FakeCfg(
            **base,
            **{"sleep.enabled": True, "sleep.start": "23:00", "sleep.end": "07:00"},
        )
    )
    check("跨午夜 22:59 未休眠", cross.in_sleep_window(ts(22, 59)) is False)
    check("跨午夜 23:00 休眠", cross.in_sleep_window(ts(23, 0)) is True)
    check("跨午夜 03:00 休眠", cross.in_sleep_window(ts(3, 0)) is True)
    check("跨午夜 06:59 休眠", cross.in_sleep_window(ts(6, 59)) is True)
    check("跨午夜 07:00 结束", cross.in_sleep_window(ts(7, 0)) is False)

    off = Presence(
        FakeCfg(
            **base,
            **{"sleep.enabled": False, "sleep.start": "00:00", "sleep.end": "08:00"},
        )
    )
    check("关掉休眠则全天不休眠", off.in_sleep_window(ts(3, 0)) is False)

    check("HH:MM 解析", parse_hhmm("8:05") == 485 and parse_hhmm("00:00") == 0)
    check("非法时间回默认", parse_hhmm("xx", 42) == 42 and parse_hhmm("25:00", 7) == 7)
    check("窗口文案", p.sleep_window_text() == "00:00–08:00", p.sleep_window_text())

    check("进休眠", p.enter_sleep("s1") is True and p.state_of("s1") == "sleep")
    check("休眠不算活跃", p.is_active("s1") is False and p.is_sleeping("s1") is True)
    check(
        "休眠中 @ 不进活跃",
        p.on_trigger("s1", ts(3, 0)) == "cooldown" and p.state_of("s1") == "sleep",
    )
    check("退出休眠回潜水", p.exit_sleep("s1", ts(8, 0)) is True and p.state_of("s1") == "dive")
    check("已在潜水时退出无迁移", p.exit_sleep("s1", ts(8, 1)) is False)


def test_vision() -> None:
    """M5：图片地址捕获、描述注入、缓存。"""
    import tempfile
    from pathlib import Path as _P

    from astrbot_plugin_chatterbox.core.cache import JsonCache, make_key
    from astrbot_plugin_chatterbox.core.ctx import apply_caption

    buf = CtxBuffer()
    cap = Capture(buf, lambda: ["100000001"])

    class Image:
        def __init__(self, url=""):
            self.url = url
            self.file = url

    msg = cap.feed(FakeEvent(uid="10002", text="", chain=[Image("https://cdn/a.jpg")]))
    check("捕获图片地址", msg is not None and msg.images == ["https://cdn/a.jpg"], repr(msg and msg.images))
    check("纯图片正文仍是占位符", msg is not None and msg.text == "[图片]", repr(msg and msg.text))

    apply_caption(msg, "一只蓝色的鱼在吃白米饭")
    check("描述替换占位符", msg.text == "[图片: 一只蓝色的鱼在吃白米饭]", msg.text)
    check("描述写入后清空 images", msg.images == [])

    m2 = buf.add("g", role="user", name="x", uid="1", text="看这个", images=["u"])
    apply_caption(m2, "一张表情包")
    check("带文字的消息追加描述", m2.text == "看这个 [图片: 一张表情包]", m2.text)

    apply_caption(m2, "")
    check("空描述不改写", m2.text == "看这个 [图片: 一张表情包]")

    tmp = _P(tempfile.mkdtemp()) / "c.json"
    c = JsonCache(tmp, ttl_sec=3600, max_items=5)
    check("缓存未命中返回 None", c.get("k") is None)
    c.set("k", "一只鱼")
    check("写入后可读", c.get("k") == "一只鱼")
    c.save()
    check("落盘后可读", JsonCache(tmp, ttl_sec=3600).get("k") == "一只鱼")

    old = JsonCache(tmp, ttl_sec=1)
    old._data["k"]["ts"] = time.time() - 100
    check("过期失效", old.get("k") is None)

    # ── 语音 ──
    from astrbot_plugin_chatterbox.modules.capture import voice_ids

    class Record:
        def __init__(self, url="", file=""):
            self.url = url
            self.file = file

    msg_v = cap.feed(FakeEvent(uid="10003", text="", chain=[Record("https://cdn/a.silk")]))
    check("捕获语音标识", msg_v is not None and msg_v.voices == ["https://cdn/a.silk"], repr(msg_v and msg_v.voices))
    check("纯语音正文是 [语音]", msg_v is not None and msg_v.text == "[语音]", repr(msg_v and msg_v.text))

    apply_caption(msg_v, "今天下午开会", kind="voice")
    check("转写替换占位符", msg_v.text == "[语音: 今天下午开会]", msg_v.text)
    check("转写后清空 voices", msg_v.voices == [])

    m3 = buf.add("g", role="user", name="x", uid="1", text="听这个", voices=["v"], images=["i"])
    apply_caption(m3, "他说晚安", kind="voice")
    check("语音追加到已有文字", m3.text == "听这个 [语音: 他说晚安]", m3.text)
    check("语音只清 voices 不动 images", m3.voices == [] and m3.images == ["i"], f"{m3.voices} {m3.images}")

    check("无 URL 时退回 file", voice_ids(type("E", (), {"get_messages": lambda s: [Record(file="x.amr")]})()) == ["x.amr"])
    check("没有语音返回空", voice_ids(FakeEvent()) == [])
    check("非 Record 不算语音", voice_ids(type("E", (), {"get_messages": lambda s: [Image("u")]})()) == [])

    # ── 合并转发 ──
    from astrbot_plugin_chatterbox.core.ctx import apply_forward
    from astrbot_plugin_chatterbox.core.forward import content_text, parse_forward
    from astrbot_plugin_chatterbox.modules.capture import forward_ids

    class Forward:
        def __init__(self, fid=""):
            self.id = fid

    msg_f = cap.feed(FakeEvent(uid="10004", text="", chain=[Forward("fw-123")]))
    check("捕获转发 id", msg_f is not None and msg_f.forwards == ["fw-123"], repr(msg_f and msg_f.forwards))
    check("纯转发正文是 [合并转发]", msg_f is not None and msg_f.text == "[合并转发]", repr(msg_f and msg_f.text))

    go_cqhttp = {
        "messages": [
            {
                "sender": {"nickname": "小明"},
                "content": [{"type": "text", "data": {"text": "你们看这个"}}],
            },
            {
                "sender": {"nickname": "小红"},
                "content": [{"type": "image", "data": {"file": "a.jpg"}}],
            },
        ]
    }
    out = parse_forward(go_cqhttp)
    check("解析 messages 结构", out.startswith("[转发 2 条]") and "小明: 你们看这个" in out, out[:80])
    check("图片段渲染为 [图片]", "小红: [图片]" in out, out)

    napcat = {
        "data": {
            "messages": [
                {
                    "type": "node",
                    "data": {
                        "sender": {"card": "卡片名"},
                        "content": [{"type": "text", "data": {"text": "嵌套"}}],
                    },
                }
            ]
        }
    }
    out2 = parse_forward(napcat)
    check("解析 data.messages + node 包裹", "卡片名: 嵌套" in out2, out2)

    out3 = parse_forward({"messages": [{"sender": {"nickname": "A"}, "message": "用 message 字段"}]})
    check("兼容 message 字段", "A: 用 message 字段" in out3, out3)

    out4 = parse_forward(
        {"messages": [{"sender": {"nickname": "A"}, "content": "字符串内容"}]}
    )
    check("content 是字符串也能读", "A: 字符串内容" in out4, out4)

    out5 = parse_forward(
        {
            "messages": [
                {
                    "sender": {"nickname": "A"},
                    "content": [
                        {"type": "at", "data": {"qq": "123"}},
                        {"type": "record", "data": {}},
                        {"type": "face", "data": {}},
                    ],
                }
            ]
        }
    )
    check("at/语音/表情段", "A: @123[语音][表情]" in out5, out5)

    many = {"messages": [{"sender": {"nickname": f"u{i}"}, "content": "x"} for i in range(30)]}
    out6 = parse_forward(many, max_items=5)
    check("超过上限只取前 5 条", out6.count(": x") == 5, str(out6.count(": x")))
    check("标注剩余条数", "还有 25 条未展开" in out6, out6[-40:])

    long_one = {"messages": [{"sender": {"nickname": "A"}, "content": "啊" * 200}]}
    out7 = parse_forward(long_one)
    check("单条超长截断", "…" in out7 and len(out7) < 140, f"len={len(out7)}")

    out8 = parse_forward(long_one, max_chars=50)
    check("总字数上限生效", len(out8) <= 51, f"len={len(out8)}")

    check("空 payload 返回空串", parse_forward({}) == "" and parse_forward(None) == "")
    check("全是空内容返回空串", parse_forward({"messages": [{"content": []}]}) == "")
    check("content_text 处理非列表", content_text(None) == "" and content_text("原样") == "原样")

    apply_forward(msg_f, "[转发 2 条]\n小明: hi")
    check("展开替换占位符", msg_f.text.startswith("[转发 2 条]"), msg_f.text[:40])
    check("展开后清空 forwards", msg_f.forwards == [])

    m4 = buf.add("g", role="user", name="x", uid="1", text="看这个", forwards=["f"])
    apply_forward(m4, "[转发 1 条]\nA: hi")
    check("已有文字时换行追加", m4.text == "看这个\n[转发 1 条]\nA: hi", m4.text)

    check("Forward 组件取 id", forward_ids(type("E", (), {"get_messages": lambda s: [Forward("f1")]})()) == ["f1"])
    check("空 id 不算", forward_ids(type("E", (), {"get_messages": lambda s: [Forward("")]})()) == [])
    check("没有转发返回空", forward_ids(FakeEvent()) == [])

    # ── 分段兜底 ──
    from astrbot_plugin_chatterbox.core.segment import has_separator, split_by_words

    check("按反斜杠拆分", split_by_words("甲\\乙\\丙", ["\\"]) == ["甲", "乙", "丙"])
    check("无分隔词返回一段", split_by_words("一整段话", ["\\"]) == ["一整段话"])
    check("空分隔词列表原样返回", split_by_words("abc", []) == ["abc"])
    check("多个分隔词", split_by_words("你好。再见！嗯", ["。", "！"]) == ["你好", "再见", "嗯"])
    check("空文本不崩", split_by_words("", ["\\"]) == [""])
    check("开头就是分隔词", split_by_words("\\开头", ["\\"]) == ["开头"])
    check("长分隔词优先", split_by_words("a。。b", ["。", "。。"]) == ["a", "b"])
    check("连续分隔词不产生空段", split_by_words("a\\\\b", ["\\"]) == ["a", "b"])
    check("has_separator 命中", has_separator("a\\b", ["\\"]))
    check("has_separator 不命中", not has_separator("ab", ["\\"]))

    # ── 开话题的分段计划（v0.16.0，probe 不走管线，得自己拆） ──
    from astrbot_plugin_chatterbox.core.segment import plan_segments

    check("开话题按分段词拆", plan_segments("甲\\乙\\丙", ["\\"], enable=True) == ["甲", "乙", "丙"])
    check("分段开关关掉就不拆", plan_segments("甲\\乙", ["\\"], enable=False) == ["甲\\乙"])
    check("没有分段词不拆", plan_segments("一整段话", ["\\"], enable=True) == ["一整段话"])
    check("超过阈值不拆", plan_segments("甲\\乙", ["\\"], enable=True, limit=2) == ["甲\\乙"])
    check("恰好等于阈值会拆", plan_segments("甲\\乙", ["\\"], enable=True, limit=3) == ["甲", "乙"])
    check("空文本返回空列表", plan_segments("   ", ["\\"], enable=True) == [])

    # ── 发言档案 ──
    from astrbot_plugin_chatterbox.core.trace import Trace, TraceStore, extract_memories

    tpath = _P(tempfile.mkdtemp()) / "trace.json"
    store = TraceStore(tpath, max_items=3)
    check("初始为空", store.items == [])
    store.add(Trace(ts=1, gid="g1", reply="甲"))
    check("归档一条", len(store.items) == 1)
    store.add(Trace(ts=2, gid="g1", reply="乙"))
    store.add(Trace(ts=3, gid="g2", reply="丙"))
    store.add(Trace(ts=4, gid="g2", reply="丁"))
    check("环形只留 3 条", len(store.items) == 3, str(len(store.items)))
    check("丢掉最老的", store.items[0].reply == "乙", store.items[0].reply)
    check("recent 按群过滤", [t.reply for t in store.recent("g1")] == ["乙"])
    check("recent 倒序", [t.reply for t in store.recent()][0] == "丁")
    check("按回复精确匹配", store.find_by_reply("丙", "g2").reply == "丙")
    check("按回复包含匹配", store.find_by_reply("丙丙丙", "g2").reply == "丙")
    check("空文本退化为最近一条", store.find_by_reply("", "g2").reply == "丁")
    check("未知群返回 None", store.find_by_reply("x", "nope") is None)
    store.save()
    reopened = TraceStore(tpath, max_items=10)
    check("落盘后可读回", len(reopened.items) == 3 and reopened.items[-1].reply == "丁")

    block = "<RAG-Faiss-Memory>\n- 他爱吃白饭\n- 他说要减肥\n</RAG-Faiss-Memory>"
    got = extract_memories([block])
    check("提取记忆块", len(got) == 1 and "他爱吃白饭" in got[0], str(got))
    check("无标记返回空", extract_memories(["普通文本"]) == [])
    check("多块分别提取", len(extract_memories([block, block])) == 2)
    check("超过上限截断", len(extract_memories([block] * 5, max_items=3)) == 3)
    check("空输入不崩", extract_memories([]) == [] and extract_memories(None) == [])

    real_block = (
        "<RAG-Faiss-Memory>Historical memories recalled by LivingMemory for the assistant. "
        "记忆 #1 · 重要性 0.34 · 话题 白饭\nParticipants: 小鱼\n小鱼只认白饭 "
        "记忆 #2 · 重要性 0.33 · 话题 记账\nParticipants: 小潜\n账别记他头上"
        "</RAG-Faiss-Memory>"
    )
    real = extract_memories([real_block])
    check("按 记忆#N 切成多条", len(real) == 2, str(len(real)))
    check("丢掉头部说明", "Historical" not in real[0], real[0][:40])
    check("条目以编号开头", real[0].startswith("记忆 #1"), real[0][:20])
    check("key 稳定", make_key("img", "http://a") == make_key("img", "http://a"))
    check("不同输入不同 key", make_key("img", "http://a") != make_key("img", "http://b"))

    # ── 表情包识别 ──
    from astrbot_plugin_chatterbox.modules.capture import image_segments, is_sticker_data

    check("sub_type=1 是表情", is_sticker_data({"sub_type": 1}))
    check("sub_type 字符串也认", is_sticker_data({"sub_type": "1"}))
    check("summary 动画表情", is_sticker_data({"summary": "[动画表情]"}))
    check("普通图片不是表情", not is_sticker_data({"sub_type": 0, "summary": "[图片]"}))
    check("非 dict 不崩", not is_sticker_data(None))

    msg_s = cap.feed(FakeEvent(uid="10005", text="", chain=[]), sticker_only=True)
    check("纯表情记 [表情]", msg_s is not None and msg_s.text == "[表情]", repr(msg_s and msg_s.text))

    class RawEvent(FakeEvent):
        def __init__(self, **kw):
            super().__init__(**kw)
            self.message_obj = type(
                "MO",
                (),
                {
                    "raw_message": {
                        "message": [
                            {"type": "image", "data": {"url": "http://a/1.jpg", "sub_type": 0}},
                            {"type": "image", "data": {"url": "http://a/2.gif", "sub_type": 1}},
                        ]
                    }
                },
            )()

    segs = image_segments(RawEvent())
    check("原始消息段解析出 2 张", len(segs) == 2, str(segs))
    check("第二张识别为表情", segs[1][1] is True and segs[0][1] is False, str(segs))


# ───────── 场景层（M1） ─────────

def test_scene() -> None:
    from astrbot_plugin_chatterbox.core.scene import (
        SceneBuilder,
        is_question,
        render_scene,
    )

    now = time.time()

    check("问句识别：句中含猜", is_question("你猜猜我男的女的"))
    check("问句识别：问号结尾", is_question("吃了吗？"))
    check("问句识别：陈述不误判", not is_question("今天天气不错"))

    # T2：场景 2，隐式配对（auth 用 @，不是引用）
    buf = CtxBuffer(maxlen_per_group=50)
    a = buf.add("g2", role="user", name="A", uid="1", text="你猜猜我男的女的", ts=now - 90, msg_id="m1")
    b = buf.add(
        "g2", role="user", name="B", uid="2", text="女的", ts=now - 30,
        msg_id="m2", at_list=[("1", "A")],
    )
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g2", buf.recent("g2", 25), now=now)
    check("T2 隐式配对成立", scene.reply_pair is not None and scene.reply_pair[1] == a.seq, str(scene.reply_pair))
    check("T2 意图=回答猜测", scene.intent == "回答猜测", scene.intent)
    check("T2 关系指向 A", scene.relations[b.seq].dst_uid == "1", str(scene.relations[b.seq]))
    check("T2 置信度高", scene.relations[b.seq].confidence == "高")

    # T1：场景 1，回答事实
    buf = CtxBuffer(maxlen_per_group=50)
    q = buf.add("g1", role="user", name="A", uid="1", text="你吃饭了吗", ts=now - 80)
    r = buf.add("g1", role="user", name="B", uid="2", text="吃了", ts=now - 20)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g1", buf.recent("g1", 25), now=now)
    check("T1 配对到问句", scene.reply_pair is not None and scene.reply_pair[1] == q.seq, str(scene.reply_pair))
    check("T1 意图=回答事实", scene.intent == "回答事实", scene.intent)

    # T3：多人 @，全部保留、渲染可见
    buf = CtxBuffer(maxlen_per_group=50)
    m = buf.add(
        "g3", role="user", name="A", uid="1", text="都来", ts=now,
        at_list=[("999", "测试机器人"), ("3", "群友乙"), ("4", "群友丙")],
    )
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g3", buf.recent("g3", 25), now=now)
    rel = scene.relations[m.seq]
    check("T3 targets 收齐 3 人", len(rel.targets) == 3, str(rel.targets))
    check("T3 主对象是 bot", rel.dst_uid == "999" and rel.dst_name == "我", str(rel))
    text = render_scene(scene)
    check("T3 渲染含群友乙", "群友乙" in text, text)
    check("T3 渲染含群友丙", "群友丙" in text, text)

    # T4：引用回复
    buf = CtxBuffer(maxlen_per_group=50)
    a = buf.add("g4", role="user", name="A", uid="1", text="我喜欢蓝色", ts=now - 60, msg_id="mm1")
    c = buf.add("g4", role="user", name="C", uid="3", text="我也喜欢", ts=now, reply_to="mm1")
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g4", buf.recent("g4", 25), now=now)
    rel = scene.relations[c.seq]
    check("T4 引用 basis=reply", rel.basis == "reply" and rel.dst_uid == "1", str(rel))
    check("T4 引用配对到原消息", scene.reply_pair is not None and scene.reply_pair[1] == a.seq)

    # 引用 bot（无 id，记 "bot"）
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g5", role="assistant", name="测试机器人", uid="999", text="我觉得是", ts=now - 30, is_bot=True)
    m = buf.add("g5", role="user", name="A", uid="1", text="你说是就是", ts=now, reply_to="bot")
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g5", buf.recent("g5", 25), now=now)
    check("引用 bot 判为回复我", scene.relations[m.seq].dst_name == "我", str(scene.relations[m.seq]))

    # T5：A-B-A
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g6", role="user", name="A", uid="1", text="B 你真菜", ts=now - 50)
    buf.add("g6", role="user", name="B", uid="2", text="?", ts=now - 40, at_list=[("1", "A")])
    last = buf.add("g6", role="user", name="A", uid="1", text="那咋了", ts=now - 35)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g6", buf.recent("g6", 25), now=now)
    rel = scene.relations[last.seq]
    check("T5 A-B-A basis=context", rel.basis == "context" and rel.dst_uid == "2", str(rel))
    check("T5 置信度中", rel.confidence == "中")

    # 低置信度不得判为「在跟我说话」
    buf = CtxBuffer(maxlen_per_group=50)
    m = buf.add("g7", role="user", name="A", uid="1", text="今天好热", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g7", buf.recent("g7", 25), now=now)
    check("低置信度落到群聊", scene.relations[m.seq].dst_name == "群" and scene.relations[m.seq].confidence == "低")

    # 配对收紧：问句来自无关的人、而且已经隔了 5 条 → 不得硬配
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g13", role="user", name="D", uid="4", text="你们电脑怎么翻墙的？", ts=now - 100)
    buf.add("g13", role="user", name="C", uid="3", text="我先吃饭了", ts=now - 80)
    buf.add("g13", role="user", name="C", uid="3", text="锅巴糊了", ts=now - 60)
    buf.add("g13", role="user", name="C", uid="3", text="看好点火", ts=now - 40)
    buf.add("g13", role="user", name="C", uid="3", text="别走开", ts=now - 20)
    b = buf.add("g13", role="user", name="B", uid="2", text="彳亍 看好点 糊了从你锅巴里扣", ts=now - 10)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g13", buf.recent("g13", 25), now=now)
    check("配对收紧：跨话题的旧问句不硬配", scene.reply_pair is None, str(scene.reply_pair))

    # 话题去碎片：只出现一次的词不算话题，重复出现的词才算
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g14", role="user", name="A", uid="1", text="你们电脑怎么翻墙的？", ts=now - 50)
    buf.add("g14", role="user", name="B", uid="2", text="翻墙要收费的", ts=now - 40)
    buf.add("g14", role="user", name="C", uid="3", text="我去睡觉了", ts=now - 30)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g14", buf.recent("g14", 25), now=now)
    names = " ".join(t.name for t in scene.topics)
    check("话题去碎片：单次词不成话题", "睡觉" not in names, names)
    check("话题去碎片：重复词成话题", "翻墙" in names, names)
    topic_tail = render_scene(scene).split("【在聊的话题】")[-1]
    check(
        "话题参与者显示昵称而不是 uid",
        "A" in topic_tail and "1，" not in topic_tail,
        topic_tail,
    )

    # T6：表情包不参与话题
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g8", role="user", name="A", uid="1", text="[表情]", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g8", buf.recent("g8", 25), now=now)
    check("T6 表情不产生话题", scene.topics == [], str(scene.topics))

    # T7：图片描述跟着原消息走，不再单独重复成【媒体】段
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g9", role="user", name="A", uid="1", text="[图片: 蓝发鲸鱼娘站在雨里]", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g9", buf.recent("g9", 25), now=now)
    text = render_scene(scene)
    check("T7 图片描述可见", "蓝发鲸鱼娘" in text, text)
    check("T7 图片描述不重复", text.count("蓝发鲸鱼娘") == 1, text)

    # 时序：折叠的旧消息在前、完整的近消息在后
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g15", role="user", name="A", uid="1", text="第一句", ts=now - 30)
    buf.add("g15", role="user", name="B", uid="2", text="第二句", ts=now - 20)
    buf.add("g15", role="user", name="C", uid="3", text="第三句", ts=now - 10)
    buf.add("g15", role="user", name="D", uid="4", text="第四句", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g15", buf.recent("g15", 25), now=now)
    text = render_scene(scene, flow_full=2)
    check(
        "时序：背景按老→新排列",
        text.index("第一句") < text.index("第二句") < text.index("第三句"),
        text,
    )

    # 昵称本身反复出现（「阿柴」→「小羊/羊崽」）不算话题
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g16", role="user", name="温柔宠溺", uid="9", text="宠溺一下", ts=now - 20)
    buf.add("g16", role="user", name="温柔宠溺", uid="9", text="太宠溺了", ts=now - 10)
    buf.add("g16", role="user", name="温柔宠溺", uid="9", text="就这么宠溺", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g16", buf.recent("g16", 25), now=now)
    names = " ".join(t.name for t in scene.topics)
    check("昵称衍生的词不算话题", "宠溺" not in names, names)

    # @ 对象和昵称相同时不重复渲染箭头
    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g17", role="user", name="B", uid="2", text="@B 在吗", ts=now, at_list=[("2", "B")])
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g17", buf.recent("g17", 25), now=now)
    text = render_scene(scene)
    check("不重复渲染 →昵称", "→B" not in text, text)

    # 折叠行：去掉行首 @昵称(QQ号)，正文能看见；纯文字昵称不动
    from astrbot_plugin_chatterbox.core.scene import strip_leading_ats

    ids = [("100000009", "阿柴")]
    check(
        "折叠去掉行首 @ 令牌",
        strip_leading_ats("@阿柴(100000009) 你这代码", ids) == "你这代码",
    )
    check(
        "手打昵称不误删",
        strip_leading_ats("阿柴你这代码", ids) == "阿柴你这代码",
    )
    check(
        "@ 不在 at_list 不删",
        strip_leading_ats("@路人(999999) 内容", ids) == "@路人(999999) 内容",
    )

    buf = CtxBuffer(maxlen_per_group=50)
    for i in range(6):
        buf.add("g18", role="user", name=f"人{i}", uid=str(i), text="占位句", ts=now - 60 + i)
    buf.add(
        "g18",
        role="user",
        name="阿柴",
        uid="100000009",
        text="@阿柴(100000009) " + "正文内容" * 10,
        ts=now - 30,
        at_list=[("100000009", "阿柴")],
    )
    buf.add("g18", role="user", name="A", uid="1", text="最新一句", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g18", buf.recent("g18", 25), now=now)
    text = render_scene(scene, flow_full=1)
    check("折叠行能看到正文", "正文内容" in text, text)

    # T8：upto_seq 截断（触发之后的新消息不进 flow）
    buf = CtxBuffer(maxlen_per_group=50)
    cur = buf.add("g10", role="user", name="A", uid="1", text="就这", ts=now - 5)
    buf.add("g10", role="user", name="B", uid="2", text="后到的消息", ts=now)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build(
        "g10", buf.recent("g10", 25, upto_seq=cur.seq), now=now
    )
    check("T8 flow 截止当前消息", all(x.seq <= cur.seq for x in scene.flow), str([x.seq for x in scene.flow]))
    check("T8 渲染不含后到消息", "后到的消息" not in render_scene(scene))

    # 渲染长度上限
    buf = CtxBuffer(maxlen_per_group=50)
    for i in range(20):
        buf.add("g11", role="user", name=f"人{i}", uid=str(i), text="很长的消息" * 20, ts=now - 60 + i)
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g11", buf.recent("g11", 25), now=now)
    text = render_scene(scene, max_chars=300)
    check("渲染长度不超过 max_chars", len(text) <= 300, str(len(text)))

    # T11：空缓冲不报错
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g12", [], now=now)
    check("T11 空场景渲染为空", render_scene(scene) == "")

    # T12：话题聚类的三个参数来自配置，不再是写死值
    # 同一个词出现两次才算话题；窗口外的消息不该参与聚类。
    def _topic_buf(gid: str) -> CtxBuffer:
        b = CtxBuffer(maxlen_per_group=50)
        b.add(gid, role="user", name="A", uid="1", text="游戏好玩", ts=now - 200)
        b.add(gid, role="user", name="B", uid="2", text="游戏真香", ts=now - 190)
        b.add(gid, role="user", name="C", uid="3", text="今天天气", ts=now - 60)
        b.add(gid, role="user", name="D", uid="4", text="嗯", ts=now - 50)
        return b

    tb = _topic_buf("g20")
    wide = SceneBuilder(bot_uid="999", find=tb.find).build(
        "g20", tb.recent("g20", 50), now=now, window=50
    )
    check("T12 window 够大时聚出话题", len(wide.topics) == 1, str(wide.topics))
    narrow = SceneBuilder(bot_uid="999", find=tb.find).build(
        "g20", tb.recent("g20", 50), now=now, window=2
    )
    check("T12 window=2 时窗口外消息不参与", narrow.topics == [], str(narrow.topics))

    # max_topics：两个不相干话题，只保留最新的 N 个
    mb = CtxBuffer(maxlen_per_group=50)
    mb.add("g21", role="user", name="A", uid="1", text="游戏好玩", ts=now - 200)
    mb.add("g21", role="user", name="B", uid="2", text="游戏真香", ts=now - 190)
    mb.add("g21", role="user", name="C", uid="3", text="吃饭了吗", ts=now - 40)
    mb.add("g21", role="user", name="D", uid="4", text="吃饭去了", ts=now - 30)
    two = SceneBuilder(bot_uid="999", find=mb.find).build(
        "g21", mb.recent("g21", 50), now=now, window=50, max_topics=3
    )
    check("T12 两个话题都在", len(two.topics) == 2, str([t.name for t in two.topics]))
    one = SceneBuilder(bot_uid="999", find=mb.find).build(
        "g21", mb.recent("g21", 50), now=now, window=50, max_topics=1
    )
    check("T12 max_topics=1 只留最新话题", len(one.topics) == 1, str([t.name for t in one.topics]))

    # idle_end_min：最后一句距今 110 秒，1 分钟算结束、8 分钟还算进行中
    ib = CtxBuffer(maxlen_per_group=50)
    ib.add("g22", role="user", name="A", uid="1", text="游戏好玩", ts=now - 120)
    ib.add("g22", role="user", name="B", uid="2", text="游戏真香", ts=now - 110)
    long_idle = SceneBuilder(bot_uid="999", find=ib.find).build(
        "g22", ib.recent("g22", 50), now=now, window=50, idle_end_min=8.0
    )
    check(
        "T12 idle_end_min=8 时话题进行中",
        long_idle.topics and long_idle.topics[0].status == "进行中",
        str([t.status for t in long_idle.topics]),
    )
    short_idle = SceneBuilder(bot_uid="999", find=ib.find).build(
        "g22", ib.recent("g22", 50), now=now, window=50, idle_end_min=1.0
    )
    check(
        "T12 idle_end_min=1 时话题已结束",
        short_idle.topics and short_idle.topics[0].status == "已结束",
        str([t.status for t in short_idle.topics]),
    )

    # 不传时走兜底默认值，行为与改造前一致
    dflt = SceneBuilder(bot_uid="999", find=tb.find).build("g20", tb.recent("g20", 50), now=now)
    check("T12 不传参数时沿用默认 window", dflt.topics == wide.topics)

    # topic_enabled / sticker_placeholder 也来自配置
    off_topics = SceneBuilder(bot_uid="999", find=tb.find).build(
        "g20", tb.recent("g20", 50), now=now, window=50, topic_enabled=False
    )
    check("T12 topic_enabled=false 不提取话题", off_topics.topics == [], str(off_topics.topics))

    sb = CtxBuffer(maxlen_per_group=50)
    sb.add("g23", role="user", name="A", uid="1", text="[表情]", ts=now - 40)
    sb.add("g23", role="user", name="B", uid="2", text="在吗", ts=now - 20)
    keep = SceneBuilder(bot_uid="999", find=sb.find).build("g23", sb.recent("g23", 25), now=now)
    check("T12 sticker_placeholder=true 表情留在场景里", len(keep.flow) == 2, str(len(keep.flow)))
    drop = SceneBuilder(bot_uid="999", find=sb.find).build(
        "g23", sb.recent("g23", 25), now=now, sticker_placeholder=False
    )
    check("T12 sticker_placeholder=false 纯表情整条不进场景", len(drop.flow) == 1, str(len(drop.flow)))


    # 判定摘要：给 judge 的一行场景提示
    from astrbot_plugin_chatterbox.core.scene import judge_hint

    buf = CtxBuffer(maxlen_per_group=50)
    buf.add("g19", role="user", name="A", uid="1", text="你猜猜我男的女的", ts=now - 10, msg_id="m1")
    buf.add(
        "g19", role="user", name="B", uid="2", text="@A 女的", ts=now,
        at_list=[("1", "A")], msg_id="m2",
    )
    scene = SceneBuilder(bot_uid="999", find=buf.find).build("g19", buf.recent("g19", 25), now=now)
    hint = judge_hint(scene)
    check("判定摘要：带意图", "回答猜测" in hint, hint)
    check("判定摘要：带对象与回应", "A" in hint and "回应" in hint, hint)
    check("判定摘要：不超过 120 字", len(hint) <= 120, hint)
    check("判定摘要：空场景为空", judge_hint(SceneBuilder().build("g0", [], now=now)) == "")

    p = decide.build_prompt(
        "", bot_names="x", messages="m", scene_hint="当前消息：B → A；意图=回答猜测（规则）"
    )
    check("判定提示词注入场景摘要", "当前消息：B → A" in p, p)
    check("判定提示词无占位符残留", "{scene_hint}" not in p, p)
    p2 = decide.build_prompt("", bot_names="x", messages="m")
    check("无摘要时不插入空段", "{scene_hint}" not in p2, p2)


def test_naming() -> None:
    print("\n-- 话题命名 --")
    check("清洗：去引号与句号", naming.clean_name("「大家在聊晚安。」") == "大家在聊晚安")
    check("清洗：去前缀", naming.clean_name("概括：群友在认人") == "群友在认人")
    check("清洗：词块罗列丢弃", naming.clean_name("男/女") == "")
    check(
        "清洗：30 字以内原样保留（不硬切）",
        naming.clean_name("这群人在互相摸头，甲同学和 乙同学 是主角")
        == "这群人在互相摸头，甲同学和 乙同学 是主角",
    )
    check(
        "清洗：多句只留第一句",
        naming.clean_name("大家在互相道晚安准备睡了。顺便解释一下这句话为什么长")
        == "大家在互相道晚安准备睡了",
    )
    check(
        "清洗：整段解释丢弃",
        naming.clean_name(
            "这群人围绕一个非常复杂的话题展开了长时间讨论每个人都说了很多但没有形成结论最后话题自然结束"
        )
        == "",
    )

    raw = '[{"i":0,"name":"大家在猜性别"},{"i":1,"name":"聊谁的锅先糊"}]'
    check(
        "解析：正常数组",
        naming.parse_names(raw, 2) == {0: "大家在猜性别", 1: "聊谁的锅先糊"},
    )
    check(
        "解析：单话题裸文本兜底",
        naming.parse_names("新人在认人，聊端碗排队", 1) == {0: "新人在认人，聊端碗排队"},
    )
    check("解析：坏输出为空", naming.parse_names("我觉得这个话题不好说", 2) == {})
    check("解析：越界序号忽略", naming.parse_names('[{"i":5,"name":"x"}]', 2) == {})

    class _T1:
        tid = "101"
        keywords = ["碗", "排队", "新人"]
        participants = ["a", "b"]

    class _T2:
        tid = "101"
        keywords = ["排队", "碗", "新人", "白饭"]  # 关键词随窗口增长
        participants = ["b", "a"]

    class _T3:
        tid = "202"
        keywords = ["排队", "碗", "新人"]
        participants = ["b", "a"]

    class _T4:  # 没有 tid 的老路径
        keywords = ["碗", "排队", "新人"]
        participants = ["a", "b"]

    k1 = naming.topic_key("g1", _T1())
    check("指纹：同 tid 关键词变化不影响", k1 == naming.topic_key("g1", _T2()))
    check("指纹：跨群不同", k1 != naming.topic_key("g2", _T2()))
    check("指纹：不同 tid 不同", k1 != naming.topic_key("g1", _T3()))
    check(
        "指纹：缺 tid 回退到关键词且稳定",
        naming.topic_key("g1", _T4()) == naming.topic_key("g1", _T4())
        and naming.topic_key("g1", _T4()) != k1,
    )

    import tempfile

    path = Path(tempfile.gettempdir()) / "cb_topic_names_test.json"
    cache = naming.NameCache(path, ttl_sec=10)
    cache.put(k1, "新人在认人", gid="g1")
    check("缓存：命中", cache.get(k1) == "新人在认人")
    check("缓存：过期失效", cache.get(k1, now=time.time() + 11) == "")
    cache.put(k1, "新人在认人", gid="g1")
    cache.save(force=True)
    cache2 = naming.NameCache(path, ttl_sec=10)
    cache2.load()
    check("缓存：落盘回读", cache2.get(k1) == "新人在认人")
    try:
        path.unlink()
    except OSError:
        pass

    budget = naming.NameBudget(per_hour=2)
    check("预算：首次放行", budget.allow("g1"))
    budget.take("g1")
    budget.take("g1")
    check("预算：用完拒绝", not budget.allow("g1"))
    check("预算：别的群不受影响", budget.allow("g2"))
    check("预算：一小时后恢复", budget.allow("g1", now=time.time() + 3601))


def test_manual_modes():
    """known-issues #4：/offair 的手动休眠锁要能活过重载。"""
    import tempfile

    from astrbot_plugin_chatterbox.core.manual import ManualModes

    with tempfile.TemporaryDirectory() as td:
        path = Path(td) / "manual_mode.json"
        modes = ManualModes(path)
        check("手动模式：首次运行没有文件也不报错", len(modes) == 0)

        modes["100000001"] = "sleep"
        check("手动模式：写入后立即生效", modes.get("100000001") == "sleep")
        check("手动模式：写入即落盘", path.exists())
        check("手动模式：重载后休眠锁还在", ManualModes(path).get("100000001") == "sleep")

        modes["100000001"] = "awake"
        check("手动模式：改成唤醒同样落盘", ManualModes(path).get("100000001") == "awake")

        modes["100000002"] = "whatever"
        check("手动模式：非法值不写入", "100000002" not in ManualModes(path))

        modes["100000003"] = "awake"
        dropped = modes.clear()
        check("手动模式：clear 返回被清掉的群", dropped == {"100000001": "awake", "100000003": "awake"} or set(dropped) == {"100000001", "100000003"}, str(dropped))
        check("手动模式：clear 后内存为空", len(modes) == 0)
        check("手动模式：clear 后落盘也空了", len(ManualModes(path)) == 0)
        check("手动模式：空表再 clear 返回空且不报错", modes.clear() == {})

        path.write_text("{坏掉的 json", encoding="utf-8")
        check("手动模式：文件损坏退回空表（退回跟时间窗）", len(ManualModes(path)) == 0)


def test_addressed():
    """v0.24.8：纯引用（没 @ 没叫名字）不算唤醒，避免 bot 之间互相引用刷屏。"""
    from astrbot_plugin_chatterbox.core.addressed import (
        is_pure_quote,
        quote_reply_allowed,
    )

    check(
        "被叫识别：只引用 bot（无 @ 无名字）算纯引用",
        is_pure_quote(reply_bot=True, at_bot=False, name_hit=False),
    )
    check(
        "被叫识别：引用 + @bot 不算纯引用（真人的左滑引用）",
        not is_pure_quote(reply_bot=True, at_bot=True, name_hit=False),
    )
    check(
        "被叫识别：引用 + 叫名字不算纯引用",
        not is_pure_quote(reply_bot=True, at_bot=False, name_hit=True),
    )
    check(
        "被叫识别：只是 @ 没有引用不算纯引用",
        not is_pure_quote(reply_bot=False, at_bot=True, name_hit=False),
    )
    check(
        "被叫识别：普通消息不算纯引用",
        not is_pure_quote(reply_bot=False, at_bot=False, name_hit=False),
    )
    check("被叫识别：开关默认关（纯引用不回）", not quote_reply_allowed(False))
    check("被叫识别：开关打开时纯引用照回", quote_reply_allowed(True))


def test_quote():
    """v0.24.11：生成期间又有人 @ 时省略引用框，避免引用框指向第一个人。"""
    from astrbot_plugin_chatterbox.core.quote import keep_quote

    check("引用框：没有序号信息时照常保留", keep_quote(None, 5))
    check("引用框：本回合没有新触发时保留", keep_quote(7, 7))
    check("引用框：生成期间有人 @（序号变大）→ 省略", not keep_quote(7, 8))
    check("引用框：序号变大很多也省略", not keep_quote(7, 30))
    check("引用框：最新序号更小（异常情况）→ 保留", keep_quote(9, 7))
    check("引用框：脏值不抛错", keep_quote("x", 3) and keep_quote(3, "y"))


def test_privacy():
    """v0.24.9：把送进模型的本地绝对路径（含 Windows 登录名）抹掉。"""
    from astrbot_plugin_chatterbox.core.privacy import (
        MASKED_USER,
        scrub_request,
        scrub_text,
    )

    leaked = (
        "[Image 1: original path "
        r"C:\Users\测试用户\AppData\Local\Temp\media_image_1.jpg"
        "]"
    )
    out = scrub_text(leaked)
    check("隐私：图片提示里的用户名被抹掉", "测试用户" not in out)
    check("隐私：保留图片文件名方便排查", "media_image_1.jpg" in out)
    check("隐私：占位符可辨认", "<本地文件" in out)

    plain = r"看下 C:\Users\测试用户\Desktop\笔记.txt 这个文件"
    plain_out = scrub_text(plain)
    check("隐私：普通文本里的家目录路径也抹掉", "测试用户" not in plain_out)
    check("隐私：抹掉后保留 <用户> 占位", MASKED_USER in plain_out)

    uri = "file:///C:/Users/测试用户/temp/a.png"
    uri_out = scrub_text(uri)
    check("隐私：file:/// 形式也抹掉", "测试用户" not in uri_out)

    untouched = "今天天气不错，明天可能下雨"
    check("隐私：不含路径的文本保持原样", scrub_text(untouched) == untouched)
    check("隐私：空文本安全", scrub_text("") == "")

    check("隐私：幂等（抹两次结果一样）", scrub_text(out) == out)

    class _Part:
        def __init__(self, text):
            self.text = text

    class _Req:
        def __init__(self):
            self.prompt = r"帮我看 C:\Users\测试用户\a.txt"
            self.extra_user_content_parts = [_Part(leaked)]
            self.contexts = [
                {"role": "user", "content": [{"type": "text", "text": leaked}]},
                {"role": "assistant", "content": "好"},
            ]

    req = _Req()
    changed = scrub_request(req)
    blob = repr(req.__dict__)
    check("隐私：scrub_request 报告改动数", changed >= 2)
    check("隐私：prompt 里的用户名被抹掉", "测试用户" not in req.prompt)
    check("隐私：附件提示里的用户名被抹掉", "测试用户" not in req.extra_user_content_parts[0].text)
    check("隐私：会话历史里的用户名被抹掉", "测试用户" not in repr(req.contexts))
    check("隐私：整份请求不再出现用户名", "测试用户" not in blob)

    check("隐私：None 请求安全", scrub_request(None) == 0)


# ───────── 群范围解析 ─────────


def test_resolve_groups() -> None:
    from astrbot_plugin_chatterbox.core.config import resolve_groups

    # 空 groups = 未配置，不在任何群生效（不再有「跟随其他插件」语义）
    check("空 groups 返回空", resolve_groups([], []) == [])
    check("groups 缺省返回空", resolve_groups(None, None) == [])
    # 基本过滤：非数字丢弃、去空白
    check("过滤非数字", resolve_groups(["123", "abc", " 456 ", ""], []) == ["123", "456"])
    # disabled_groups 剔除停用群，非数字停用项忽略
    check(
        "停用群被剔除",
        resolve_groups(["1", "2", "3"], ["2", "abc"]) == ["1", "3"],
    )
    check("全停用返回空", resolve_groups(["1", "2"], ["1", "2"]) == [])
    # 去重保序
    check("重复群号去重保序", resolve_groups(["9", "8", "9"], []) == ["9", "8"])
    # 支持逗号字符串写法（Cfg.items 的 to_list 行为）
    check("逗号字符串也能解析", resolve_groups("111,222", "222") == ["111"])


def test_media_and_group_config() -> None:
    from astrbot_plugin_chatterbox.core.config import (
        Cfg,
        OnceFlag,
        media_enabled,
        save_disabled_groups,
        save_value,
    )

    # 媒体默认值（D3/C1）：配置键缺失时读图/语音必须为关，转发为开
    empty = Cfg({})
    check("缺省不读图", media_enabled(empty, "images") is False)
    check("缺省不读语音", media_enabled(empty, "voice") is False)
    check("缺省读转发", media_enabled(empty, "forward") is True)
    on = Cfg({"context": {"read_images": True, "read_voice": "true"}})
    check("显式开启读图生效", media_enabled(on, "images") is True)
    check("显式开启读语音生效", media_enabled(on, "voice") is True)

    # 一次性告警（C4）：同步/异步路径共用，只放行第一次
    flag = OnceFlag()
    check("一次性告警只放行一次", [flag.take(), flag.take(), flag.take()] == [True, False, False])

    # 每群启停保存（C2）：成功才生效，失败回滚内存值
    class FakeConfig(dict):
        def __init__(self, data, fail=False):
            super().__init__(data)
            self.fail = fail

        def save_config(self):
            if self.fail:
                raise RuntimeError("disk full")

    ok = FakeConfig({"disabled_groups": []})
    check("停用写入配置", save_disabled_groups(ok, "123", False) == ["123"])
    check("重复停用不重复", save_disabled_groups(ok, "123", False) == ["123"])
    check("启用移除配置", save_disabled_groups(ok, "123", True) == [])

    bad = FakeConfig({"disabled_groups": ["456"]}, fail=True)
    raised = False
    try:
        save_disabled_groups(bad, "123", False)
    except RuntimeError:
        raised = True
    check("保存失败抛出", raised)
    check("保存失败回滚内存值", bad["disabled_groups"] == ["456"])

    # 影子模式（D8）：嵌套键写入，失败同样回滚
    sc = FakeConfig({})
    save_value(sc, "debug.shadow_mode", True)
    check("嵌套保存写入", sc["debug"]["shadow_mode"] is True)
    sf = FakeConfig({"debug": {"shadow_mode": True}}, fail=True)
    raised = False
    try:
        save_value(sf, "debug.shadow_mode", False)
    except RuntimeError:
        raised = True
    check("嵌套保存失败抛出", raised)
    check("嵌套保存失败回滚", sf["debug"]["shadow_mode"] is True)


def test_public_defaults() -> None:
    """D6/D7：对外默认值不带作者习惯。"""
    import json

    from astrbot_plugin_chatterbox.core.presence import Presence

    root = Path(__file__).resolve().parent.parent
    schema = json.loads((root / "_conf_schema.json").read_text(encoding="utf-8"))
    check("bot_names 默认留空", schema["decision"]["items"]["bot_names"]["default"] == "")
    check("休眠默认关闭", schema["sleep"]["items"]["enabled"]["default"] is False)

    class FakeCfg:
        def bool(self, path, default=False):
            return default

        def text(self, path, default=""):
            return default

        def num(self, path, default=0.0):
            return default

        def integer(self, path, default=0):
            return default

    check("缺省不启用休眠", Presence(FakeCfg()).sleep_enabled() is False)

    # 名字唤醒是可选的：不配名字时，只有 @ / 引用会触发
    buf = CtxBuffer()
    cap = Capture(buf, lambda: ["100000001"], bot_names=lambda: [])
    msg = cap.feed(FakeEvent(uid="10005", text="话匣子在吗"))
    check("未配置名字不误触发", msg is not None and msg.flag == "", repr(msg and msg.flag))


if __name__ == "__main__":
    print("== 上下文缓冲 ==")
    test_buffer()
    print("== 时间格式化 ==")
    test_time()
    print("== 两段式渲染 ==")
    test_render()
    print("== 提示词与解析 ==")
    test_prompt_and_parse()
    print("== 捕获过滤 ==")
    test_capture()
    print("== 触发标记与提示 ==")
    test_flags_and_hint()
    print("== 新提示词 ==")
    test_prompt_v2()
    print("== 超时重试 ==")
    test_retry()
    print("== @ 识别 ==")
    test_at_detection()
    print("== 状态机与闸门 ==")
    test_presence_and_gate()
    print("== 冷场开话题 ==")
    test_probe()
    print("== 休眠 ==")
    test_sleep()
    print("== 读图 ==")
    test_vision()
    print("== 场景层 ==")
    test_scene()
    print("== 话题命名 ==")
    test_naming()
    print("== 手动模式持久化 ==")
    test_manual_modes()
    print("== 被叫识别（纯引用） ==")
    test_addressed()
    print("== 隐私路径抹除 ==")
    test_privacy()
    print("== 引用框省略（追问合并） ==")
    test_quote()
    print("== 群范围解析 ==")
    test_resolve_groups()
    print("== 媒体默认值与群开关 ==")
    test_media_and_group_config()
    print("== 公开默认值 ==")
    test_public_defaults()
    print(f"\n结果：{PASS} 通过，{FAIL} 失败")
    sys.exit(1 if FAIL else 0)
