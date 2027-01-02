#!/usr/bin/env python3
"""Configure the desktop worker without putting a secret in shell history."""
import getpass
import os
import subprocess
import tempfile
from pathlib import Path


def dialog(script):
    return subprocess.run(
        ["/usr/bin/osascript", "-e", "activate", "-e", script],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
    )


def configure():
    path = Path.home() / ".config/milkbird/deepseek.env"
    if Path("/usr/bin/osascript").exists():
        form = dialog(
            'text returned of (display dialog "请粘贴 DeepSeek API Key。密钥只保存在本机。'
            '\n\n保存后单击奶鸟即可试麦克风。语音在本机转写，对话文字和模拟房源将发给 DeepSeek。" '
            'with title "奶鸟 · 配置 DeepSeek" default answer "" with hidden answer '
            'buttons {"取消", "保存"} default button "保存" cancel button "取消")'
        )
        if form.returncode:
            return
        key = form.stdout.strip()
    else:
        key = getpass.getpass("输入 DeepSeek API Key（隐藏输入，直接回车取消） ").strip()
    if not key:
        return
    if not key.isascii() or not key.isprintable() or " " in key:
        if Path("/usr/bin/osascript").exists():
            dialog('display alert "Key 含有空格或无效字符，配置未更改。请重新运行配置程序。"')
        raise SystemExit("Key 中含有无效字符，配置未更改。")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lines = path.read_text().splitlines() if path.exists() else []
    lines = [line for line in lines if line.partition("=")[0].strip() != "DEEPSEEK_API_KEY"]
    lines.append("DEEPSEEK_API_KEY=" + key)
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as tmp:
        tmp.write("\n".join(lines) + "\n")
    os.replace(tmp.name, path)
    if Path("/usr/bin/osascript").exists():
        dialog('display dialog "已保存。单击桌面上的奶鸟，看到「在听」后就可以说话。" with title "奶鸟" buttons {"好"} default button "好" giving up after 6')
    else:
        print("已保存到本机。奶鸟会在下一轮对话读取。")


if __name__ == "__main__":
    configure()
