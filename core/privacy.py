"""把本地绝对路径从送进模型的文本里抹掉。

AstrBot 核心会给每张图配一条提示文本（`astrbot/core/utils/image_input.py:183`）：

    [Image 1: original path C:\\Users\\<用户名>\\...\\temp\\media_image_xxx.jpg]

这条文本会原样进入请求、并写进会话历史（`conversation_events.payload`）。
Windows 的用户目录名就是本机登录名，于是模型能从上下文里直接读到真名，
在群里说出来就是隐私泄露（实测中模型会直接念出路径里的登录名）。

这里做两件事，默认都开：

1. `original path <绝对路径>` → `original path <本地文件 文件名>`（保留文件名，丢掉目录）
2. 任何 `C:\\Users\\<名字>\\...` / `file:///C:/Users/<名字>/...` → `.../Users/<用户>/...`

只改送进模型的那份文本，不动磁盘上的文件，也不改 AstrBot 本体。
"""

from __future__ import annotations

import os
import re

# `original path C:\Users\x\temp\a.jpg` / `original path /tmp/a.png;`
_ORIGINAL_PATH_RE = re.compile(r"(original\s+path\s+)([^\s;\]\[]+)")
# C:\Users\<名字>\... 或 C:/Users/xxx/...；`{1,4}` 兼容正文里被写成 `C:\\Users\\名字` 的双反斜杠
_WIN_USER_RE = re.compile(
    r"([A-Za-z]:[\\/]{1,4}Users[\\/]{1,4})([^\\/\s;\]\)]+)", re.IGNORECASE
)
# file:///C:/Users/<名字>/...
_FILE_URI_USER_RE = re.compile(
    r"(file:///[A-Za-z]:/Users/)([^/\s;\]\)]+)", re.IGNORECASE
)

MASKED_USER = "<用户>"


def _file_label(path: str) -> str:
    """把绝对路径压成「<本地文件 文件名>」，失败时退成通用占位。"""
    raw = (path or "").split("?", 1)[0].split("#", 1)[0]
    name = os.path.basename(raw.replace("\\", "/").rstrip("/"))
    return f"<本地文件 {name}>" if name else "<本地文件>"


def _replace_original_path(m: "re.Match[str]") -> str:
    """`original path <路径>` → `original path <本地文件 名字>`；已是占位符时不动。"""
    path = m.group(2)
    if path.startswith("<"):
        return m.group(0)
    return m.group(1) + _file_label(path)


def scrub_text(text: str, *, mask_user: bool = True) -> str:
    """返回抹掉本地路径后的文本；不含路径时原样返回。"""
    if not text:
        return text
    out = _ORIGINAL_PATH_RE.sub(_replace_original_path, text)
    if mask_user:
        out = _WIN_USER_RE.sub(r"\1" + MASKED_USER, out)
        out = _FILE_URI_USER_RE.sub(r"\1" + MASKED_USER, out)
    return out


def _scrub_part(part, mask_user: bool) -> int:
    """就地清理一个 content part（dict 或带 text 属性的对象），返回改动条数。"""
    changed = 0
    text = getattr(part, "text", None)
    if isinstance(part, dict):
        text = part.get("text")
        if isinstance(part.get("image_url"), dict):
            url = part["image_url"].get("url")
            if isinstance(url, str) and _WIN_USER_RE.search(url):
                part["image_url"]["url"] = scrub_text(url, mask_user=mask_user)
                changed += 1
    if isinstance(text, str) and text:
        new = scrub_text(text, mask_user=mask_user)
        if new != text:
            if isinstance(part, dict):
                part["text"] = new
            else:
                try:
                    part.text = new
                except Exception:  # noqa: BLE001
                    return changed
            changed += 1
    return changed


def scrub_content(content, mask_user: bool = True) -> int:
    """递归清理一条消息的 content（list[part] / str / dict）。"""
    changed = 0
    if isinstance(content, str):
        new = scrub_text(content, mask_user=mask_user)
        return 0 if new == content else 1
    if isinstance(content, list):
        for item in content:
            if isinstance(item, (dict,)) or hasattr(item, "text"):
                changed += _scrub_part(item, mask_user)
            elif isinstance(item, str):
                changed += 0 if scrub_text(item, mask_user=mask_user) == item else 1
            else:
                changed += scrub_content(item, mask_user)
        return changed
    if isinstance(content, dict):
        if "content" in content:
            changed += scrub_content(content["content"], mask_user)
        if "text" in content:
            changed += _scrub_part(content, mask_user)
        return changed
    if hasattr(content, "content"):
        changed += scrub_content(content.content, mask_user)
    return changed


def scrub_request(req, *, mask_user: bool = True) -> int:
    """清理一次 ProviderRequest：prompt / 附件提示 / 会话历史。返回改动条数。"""
    if req is None:
        return 0
    changed = 0
    prompt = getattr(req, "prompt", None)
    if isinstance(prompt, str) and prompt:
        new = scrub_text(prompt, mask_user=mask_user)
        if new != prompt:
            req.prompt = new
            changed += 1
    for part in getattr(req, "extra_user_content_parts", None) or []:
        changed += _scrub_part(part, mask_user)
    for ctx in getattr(req, "contexts", None) or []:
        changed += scrub_content(ctx, mask_user)
    return changed


def install_image_label_scrub(log=None, *, mask_user: bool = True) -> str:
    """把核心 builder 里的 `prepare_request_images` 包一层，调用完再抹一遍路径。

    为什么不能只靠 `on_llm_request`：核心在 hook 之后还会**再调一次**
    `prepare_request_images`（注释原文「Hooks may add images」），它会丢掉旧标签、
    用缓存里的 `original_path` 重新生成 `[Image 1: original path C:\\Users\\…]`，
    于是 hook 里抹好的那份又被覆盖（2026-12-04 实测，payload 里仍有真名）。
    包住这个函数后，无论核心调几次、由谁调，出来的请求都已脱敏。

    返回一行状态字符串，写进日志便于确认到底装没装上。
    """
    try:
        from astrbot.core.astr_agent_runtime.main_agent import builder as _builder
    except Exception as exc:  # noqa: BLE001
        return f"skip（导入 builder 失败：{exc!r}）"
    orig = getattr(_builder, "prepare_request_images", None)
    if orig is None:
        return "skip（builder 里没有 prepare_request_images）"
    if getattr(orig, "__chatterbox_scrub__", False):
        return "ok（已安装，跳过重复包装）"

    async def _wrapped(req, *args, **kwargs):
        result = await orig(req, *args, **kwargs)
        try:
            n = scrub_request(req, mask_user=mask_user)
            if n and log is not None:
                log.debug(f"[话匣子] 图片路径脱敏：抹掉 {n} 处（builder 后置）")
        except Exception:  # noqa: BLE001
            pass
        return result

    _wrapped.__chatterbox_scrub__ = True
    _wrapped.__wrapped__ = orig
    _builder.prepare_request_images = _wrapped
    return "ok（已包住 builder.prepare_request_images）"
