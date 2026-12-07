"""引用框的下发判断（v0.24.11）。

背景：AstrBot 核心自带「追问合并」（follow-up steering）。同一个群里，如果上一条
@ 还在生成，第二条 @ 不会另开一个回合，而是被塞进正在生成的那次请求里、重新生成
一次再发出去。但回复仍挂在**第一条**消息的 event 上——插件取到的引用 id 也是第
一条的，于是群里看到的引用框指向第一个人、正文却在回答第二个人。

这里只做一件小事：本回合开始之后，如果本群又出现了更新的触发（@ / 叫名字），说明
这条回复其实并入了后来的问题，就不再插引用框，避免指错人。没有更新触发时行为不变。
"""


def keep_quote(started_seq: int | None, latest_seq: int | None) -> bool:
    """本回合开始后没有新的触发时保留引用；出现过更新触发则省略。

    Args:
        started_seq: 本回合开始时的群触发序号（event 上的 EXTRA_TRIGGER_SEQ）。
        latest_seq: 此刻该群的最新触发序号。

    Returns:
        True 表示可以照常插引用；False 表示应该省略引用框。
    """
    if started_seq is None or latest_seq is None:
        return True
    try:
        return int(latest_seq) <= int(started_seq)
    except (TypeError, ValueError):
        return True
