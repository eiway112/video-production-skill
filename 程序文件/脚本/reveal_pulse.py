# -*- coding: utf-8 -*-
"""入场脉冲泄漏静态扫描（单源：预检 check_reveal_pulse 与骨架目录自查脚本共用）。

存在理由（2026-12-20 横屏修订 01 复盘）：GSAP `fromTo` 默认 `immediateRender:true`，
构建期就会把 from 初态写进元素。若某目标先以隐藏态入场（`tl.fromTo` 的 from
`opacity<=0.05`，或骨架隐藏原语 `growLayer(...)` 的 opacity:0），后段又用默认
immediateRender 的 `tl.fromTo(el, {opacity:0.7}, …)` 做提示脉冲，则构建期会把初态
改成 0.7，覆盖先前的 opacity:0，导致说明行/卡片早于主体露出、入场顺序错乱。

判据（零渲染）：逐 `<script>` 按文档顺序收集 `tl.fromTo(<字面选择器>, {from}, {to}, …)`
与 `growLayer(<字面选择器>, …)`；某选择器首次隐藏（opacity<=0.05 或 growLayer）之后，
若再出现 from 段 `opacity∈(0,1)` 且 from/to 均未显式 `immediateRender:false` 的
`tl.fromTo`，即记为泄漏并带选择器与行号。显式 `immediateRender:false` 不报；
from 段无 opacity 或 opacity∈{0,1} 不报；变量选择器不猜。

退出码（CLI）：0 = 未发现泄漏；1 = 存在泄漏；2 = 入参/读取失败。
"""
import re
import sys
from pathlib import Path

CALL_RE = re.compile(
    r"tl\.fromTo\(\s*(['\"])(?P<sel>[^'\"]+)\1\s*,\s*"
    r"(?P<from>\{[^{}]*\})\s*,\s*(?P<to>\{[^{}]*\})\s*,",
    re.S,
)
OPACITY_RE = re.compile(r"opacity\s*:\s*([0-9]*\.?[0-9]+)")
IMMEDIATE_FALSE_RE = re.compile(r"immediateRender\s*:\s*false")
GROW_LAYER_RE = re.compile(r"growLayer\(\s*(['\"])(?P<sel>[^'\"]+)\1\s*,")
HIDDEN_OPACITY_MAX = 0.05


def compact(obj: str) -> str:
    return re.sub(r"\s+", " ", obj).strip()


def scan(html: str) -> dict:
    """扫描 HTML 文本，返回 {"leaks": [...], "stats": {...}}。

    leaks 每项含 selector / line / first_line / from_opacity / from；
    stats 记录 fromto_calls / grow_layer_calls / scripts / hidden_targets，
    供门禁自报"跑过且判了几处"（不得把无对象读成通过，也不得静默放行）。
    """
    leaks = []
    stats = {"fromto_calls": 0, "grow_layer_calls": 0, "scripts": 0,
             "hidden_targets": 0}

    def line_of(pos: int) -> int:
        return html.count("\n", 0, pos) + 1

    for script in re.finditer(r"<script\b[^>]*>(.*?)</script>", html, re.S | re.I):
        stats["scripts"] += 1
        body_start = script.start(1)
        body = script.group(1)
        events = []
        for m in CALL_RE.finditer(body):
            events.append((m.start(), "fromto", m))
        for m in GROW_LAYER_RE.finditer(body):
            events.append((m.start(), "growlayer", m))
        events.sort(key=lambda x: x[0])
        first_hidden = {}
        for offset, kind, m in events:
            sel = m.group("sel")
            pos = body_start + offset
            ln = line_of(pos)
            if kind == "growlayer":
                stats["grow_layer_calls"] += 1
                if sel not in first_hidden:
                    first_hidden[sel] = (ln, 0.0)
                continue
            stats["fromto_calls"] += 1
            frm = m.group("from")
            to = m.group("to")
            om = OPACITY_RE.search(frm)
            if not om:
                continue
            op = float(om.group(1))
            no_immediate = bool(IMMEDIATE_FALSE_RE.search(frm)
                                or IMMEDIATE_FALSE_RE.search(to))
            if sel not in first_hidden:
                if op <= HIDDEN_OPACITY_MAX:
                    first_hidden[sel] = (ln, op)
                continue
            first_ln, _ = first_hidden[sel]
            if no_immediate:
                continue
            if 0.0 < op < 1.0:
                leaks.append({
                    "selector": sel,
                    "line": ln,
                    "first_line": first_ln,
                    "from_opacity": op,
                    "from": compact(frm),
                })
        stats["hidden_targets"] += len(first_hidden)
    return {"leaks": leaks, "stats": stats}


def format_leak_line(it: dict) -> str:
    return (
        f"L{it['line']}  {it['selector']}  首次隐藏 L{it['first_line']} → "
        f"后续 fromTo 从 opacity:{it['from_opacity']} 起（缺 immediateRender:false）"
    )


def main(argv) -> int:
    if len(argv) != 2:
        print("用法: python check_reveal_pulse.py <项目 index.html>")
        return 2
    p = Path(argv[1])
    if not p.is_file():
        print(f"文件不存在: {p}")
        return 2
    try:
        html = p.read_text(encoding="utf-8")
    except OSError as e:
        print(f"读取失败: {p}（{e}）")
        return 2
    report = scan(html)
    leaks = report["leaks"]
    if not leaks:
        print(f"PASS — 未发现入场隐藏态被脉冲 fromTo 覆盖（{p.name}）")
        return 0
    print(f"FAIL — 发现 {len(leaks)} 处入场初态被脉冲 fromTo 覆盖（{p.name}）：")
    for it in leaks:
        print("  " + format_leak_line(it))
    print("修法：脉冲改用 tl.to（或骨架 softPulse），或显式 immediateRender:false；"
          "只动 scale/box-shadow，不碰 reveal 占用的 opacity。")
    return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
