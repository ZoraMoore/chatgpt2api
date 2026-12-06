"""识别已结束且尚未生成图片的方案选择；不执行网络操作或上游指令。"""
from __future__ import annotations

import json
import re
from html.parser import HTMLParser

from services.protocol.conversation_document import allows_image_terminal_check
from services.protocol.terminal_image_delivery import (
    _branch, _direct_completion_text, _failed, _pending_calls, _successful, _valid_id,
    final_delivery_rejected,
)


IMAGE_AUTO_CHOICE_PROMPT = (
    "无需再次征询确认。请根据最初的图片需求自行选择最合适的方案，优先满足用户明确要求并保护参考图主体，"
    "立即生成或编辑并交付最终图片。请直接执行，不要只返回方案、选择题或文字说明。"
)


class _ChoiceAssetParser(HTMLParser):
    """query组件只展示搜索参考；具有资产地址或未知形态时仍按输出阻断。"""
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.has_asset = False

    def handle_starttag(self, tag, attrs):
        if tag == "img":
            self.has_asset = True
        elif tag == "asyncimage":
            names = [name for name, _ in attrs]
            values = dict(attrs)
            query = values.get("query")
            if (len(names) != len(set(names)) or set(names) - {"query", "aspectratio", "maxwidth"}
                    or not isinstance(query, str) or not query.strip() or len(query) > 2048):
                self.has_asset = True

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)


def contains_image_choice_asset(message: dict) -> bool:
    """任何输出资产都会关闭自动续答，防止把已生成图片的轮次重新提交。"""
    try:
        text = json.dumps(message, ensure_ascii=False)
    except (ValueError, TypeError, RecursionError):
        return True
    if len(text) > 262144:
        return True
    # 未闭合图片标记也按未知资产阻断；线性查找避免重复![使正则二次扫描。
    if "![" in text or re.search(r'image_asset_pointer|image_gen_title|"async_task_type"\s*:\s*"image_gen"'
                                r'|sandbox:/mnt/data/|sediment://|file-service://', text, re.I):
        return True
    parser, stack = _ChoiceAssetParser(), [message]
    try:
        while stack:
            value = stack.pop()
            if isinstance(value, str):
                parser.feed(value)
            elif isinstance(value, dict):
                stack.extend(value.values())
            elif isinstance(value, list):
                stack.extend(value)
        parser.close()
    except (ValueError, TypeError):
        return True
    return parser.has_asset


def looks_like_image_choice(message) -> bool:
    """只识别已完成的直接方案提问，普通确认、引用与质量拒绝均不算。"""
    if not isinstance(message, dict):
        return False
    normalized = {**message, "metadata": message.get("metadata", {})}
    author, content = normalized.get("author"), normalized.get("content")
    if (not isinstance(author, dict) or author.get("role") != "assistant"
            or not isinstance(normalized["metadata"], dict) or not isinstance(content, dict)
            or normalized.get("recipient", "all") != "all"
            or normalized.get("channel") not in ("final", None)
            or normalized.get("end_turn") is not True or not _successful(normalized)
            or content.get("content_type") not in {"text", "multimodal_text"}):
        return False
    parts = content.get("parts", [])
    text_value = content.get("text", "")
    if (not isinstance(parts, list) or any(not isinstance(part, str) for part in parts)
            or not isinstance(text_value, str)):
        return False
    text = "\n".join([*parts, text_value])
    if len(text) > 65536 or contains_image_choice_asset(normalized) or final_delivery_rejected(normalized):
        return False
    text = _direct_completion_text(text)
    # 强提问和至少两个明确选项缺一不可，避免将“请确认已生成图片”当作新请求。
    question = re.search(r"(?:请(?:确认|选择)[^\n。！？]{0,80}(?:哪|选择|方案|方式)"
                         r"|你(?:希望|想要|倾向|选择)[^\n。！？]{0,40}哪(?:一)?(?:种|个))", text)
    first = re.search(r"(?:^|[\n\s：:])(?:1|一|A)[.、:：)）]|(?:方案|方式|选项)[一1A]", text, re.I)
    second = re.search(r"(?:^|[\n\s：:])(?:2|二|B)[.、:：)）]|(?:方案|方式|选项)[二2B]", text, re.I)
    return bool(question and first and second)


def image_choice_parent(document, conversation_id: str, submitted_id: str, *,
                        allow_policy_context: bool = False) -> str | None:
    """在明确绑定原提交的完整当前分支中，仅允许无生产工具的终态选择题。"""
    if (not isinstance(document, dict) or not _valid_id(conversation_id) or not _valid_id(submitted_id)
            or not allows_image_terminal_check(document)):
        return None
    ids = [document[key] for key in ("conversation_id", "id") if key in document]
    if not ids or any(value != conversation_id for value in ids):
        return None
    messages = _branch(document)
    if not messages:
        return None
    users = [i for i, item in enumerate(messages) if item["author"]["role"] == "user"]
    if not users or messages[users[-1]]["id"] != submitted_id:
        return None
    turn = messages[users[-1]:]
    if not looks_like_image_choice(turn[-1]) or _pending_calls(turn):
        return None
    content = turn[-1]["content"]
    texts = [*content.get("parts", []), content.get("text", "")]
    display = turn[-1]["metadata"].get("model_dil_v2")
    fallback = display.get("fallbackMarkdown") if isinstance(display, dict) else None
    if isinstance(fallback, str):
        texts.append(fallback)
    text = _direct_completion_text("\n".join(texts))
    if (not allow_policy_context
            and re.search(r"政策|安全限制|安全规则|违规|违禁|\bpolicy\b|\bsafety\b|ポリシー", text, re.I)):
        # 涉及政策的选项不代替用户确认；不依赖穷举每一种拒绝措辞来阻止副作用。
        # allow_policy_context仅供只读终态分类使用，以停止补查，运输调用保持默认拒绝。
        return None
    for item in turn[1:]:
        if (_failed(item) or _failed(item["metadata"]) or contains_image_choice_asset(item)):
            return None
        role = item["author"]["role"]
        recipient = item.get("recipient", "all")
        if not isinstance(recipient, str):
            return None
        if role == "tool" and (item["author"].get("name") != "web.run" or not _successful(item)):
            return None
        if role == "assistant":
            if recipient != "all" and recipient != "web.run":
                return None
            if item["content"].get("content_type") == "code" and recipient != "web.run":
                return None
            if not _successful(item):
                return None
    return turn[-1]["id"]
