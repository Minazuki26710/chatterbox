# -*- coding: utf-8 -*-
"""被叫识别：区分「@ 了 bot」与「只引用了 bot 的消息」。

为什么需要这个模块（v0.24.8）：
AstrBot 的唤醒检查把「引用了 bot 的消息」也算成唤醒（`waking_check/stage.py:148-166`：
链里有 `Reply(sender_id == self_id)` 就置 `is_at_or_wake_command=True`），和真的 @ 无法区分。
别的机器人引用你的话时只会带引用、不带 @，如果照单全收就会两个 bot 互相引用刷屏。
所以这里按消息组件精确判断：只有「引用了 bot、又没 @ bot、也没叫名字」才算纯引用。

纯逻辑，不 import astrbot，可单独单测。
"""

from __future__ import annotations


def is_pure_quote(*, reply_bot: bool, at_bot: bool, name_hit: bool) -> bool:
    """这条消息是不是「纯引用」：只引用了 bot 的消息，没有 @、也没有叫名字。

    参数：
    - reply_bot：消息链里有 `Reply` 且被引用者就是 bot
    - at_bot：消息链里有 `At` 且就是 bot 本人
    - name_hit：正文里出现了 bot 的名字（如机器人昵称）

    真人左滑引用时客户端会同时插入 @，所以不会被判成纯引用；
    别的机器人引用只会带引用段，判成纯引用 → 按配置决定回不回。
    """
    return bool(reply_bot) and not at_bot and not name_hit


def quote_reply_allowed(reply_when_quote: bool) -> bool:
    """纯引用要不要回：只看开关（默认关，避免 bot 之间互相引用刷屏）。"""
    return bool(reply_when_quote)
