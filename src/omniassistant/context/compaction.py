"""Summaries carry a bounded copy of original user constraints across compactions."""

from omniassistant.contracts.messages import Message

HEADINGS = ("用户目标与约束", "关键发现", "已修改文件", "错误与已尝试的方法", "当前进度", "下一步")


def instruction(focus: str) -> Message:
    prompt = (
        "请合并此前摘要和对话，依次输出以下 Markdown 二级标题，每节填写事实或“无”。"
        "保留路径、命令、报错和标识符原文。区分已完成和待做事项。不要调用工具。\n"
        + "\n".join("## " + heading for heading in HEADINGS)
    )
    if focus:
        prompt += "\n用户希望重点保留：" + focus
    return Message("user", prompt)


def make_summary(text: str, prefix: list[Message]) -> Message:
    headers = [line.strip()[3:] for line in text.splitlines() if line.startswith("## ")]
    if headers != list(HEADINGS):
        raise ValueError("Summary headings are missing or out of order.")
    originals = []
    for message in prefix:
        if message.role == "user":
            originals.append(message.provider_state.get("originals", message.content))
    # Same UTF-8 / 3 estimate as the input budget. Keep most recent text.
    quotes = "\n\n".join(originals).encode()[-8192 * 3 :].decode(errors="ignore")
    content = "[会话摘要] 以下是历史背景，修改前请重新读取文件。\n" + text
    if quotes:
        content += "\n\n[用户原话]\n" + quotes
    return Message("user", content, provider_state={"originals": quotes})
