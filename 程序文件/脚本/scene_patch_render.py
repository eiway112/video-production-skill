#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
场景级增量渲染（scene patch render）。

职责（与 pipeline_runner.py 的 render 步骤配合，三道门禁照常执行）：
  1. sidecar  — 全量渲染成功后提取场景指纹，写 temp_dir/scene_fingerprints.json
  2. classify — 白名单制变更分类：仅"≤50% 场景的 div 内容变化，其余全部不变"才允许 PATCH
  3. patch    — 变更场景经 wrapper timeline 时间平移的临时 composition 分段渲染，
                与基线 render_raw 按帧号精确拼接，统一参数重编码，像素级自校验，
                任一环节失败 → exit 3（调用方自动降级 FULL 全量渲染）

关键机制结论（2026-02 小样验证）：
  - HyperFrames root data-start 是"父时间轴放置起点"，不 seek GSAP 时间轴，
    直接用于分段渲染会得到全黑帧 → 必须走 wrapper 路线；
  - wrapper：注入脚本将 window.__timelines.main 替换为
    gsap.timeline().add(main.tweenFromTo(SEG_START, SEG_END)) 并预先 main.seek(SEG_START)
    重建段起点累积状态（set/from/visibility 全部正确重现，已抽帧验证）。

Exit codes: 0 成功；3 需降级 FULL（原因已打印）；1 参数/环境错误。

用法：
  python scene_patch_render.py --config scene-patch-test.json --mode sidecar
  python scene_patch_render.py --config scene-patch-test.json --mode classify
  python scene_patch_render.py --config scene-patch-test.json --mode patch
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
import io
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from _gsap_time_utils import parse_t_block
from _script_env import ROOT, validate_managed_name

# 换包装保活对：持旧防旧包装析构关底层 buffer，持新防本轮新代被下个重绑点顶掉
# 后引用归零（无需 gc.collect 即 finalize）。理由详见 script_interface 内同名表。
# 用例105 锁定。
_streams_prev = (sys.stdout, sys.stderr)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
_streams_kept = (sys.stdout, sys.stderr)

CONFIG_DIR = ROOT / "程序文件" / "配置" / "config"
HTML_BASE = ROOT / "程序文件" / "源码" / "hyperframes"
TEMP_BASE = ROOT / "过程产物" / "临时产物"

SIDECAR_NAME = "scene_fingerprints.json"
VERDICT_NAME = "scene_patch_verdict.json"
SIDECAR_VERSION = 1
EXIT_FALLBACK = 3

# 像素自校验阈值（0-255 平均绝对差）：
# 未变场景帧只允许重编码噪声；拼接点边界帧允许略宽（编码器边界块效应）
DIFF_UNCHANGED_MAX = 3.0
DIFF_JUNCTION_MAX = 8.0


def _sha256(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _file_sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ── HTML 结构提取 ──

def extract_scene_blocks(html):
    """按 DOM 顺序提取全部 data-scene-id div 块（含嵌套平衡）。

    返回 [(scene_id, block_text, start_offset, end_offset), ...]
    """
    blocks = []
    for m in re.finditer(r'<div\b[^>]*\bdata-scene-id="([^"]+)"[^>]*>', html):
        scene_id = m.group(1)
        depth = 1
        pos = m.end()
        for tag in re.finditer(r'<div\b[^>]*>|</div>', html[m.end():]):
            depth += 1 if tag.group(0).startswith('<div') else -1
            if depth == 0:
                pos = m.end() + tag.end()
                break
        else:
            raise ValueError(f"unbalanced div for scene {scene_id}")
        blocks.append((scene_id, html[m.start():pos], m.start(), pos))
    return blocks


def extract_root_attrs(html):
    """composition root（data-composition-id 所在 div）的属性字典。"""
    m = re.search(r'<div\b[^>]*\bdata-composition-id="[^"]*"[^>]*>', html)
    if not m:
        return {}
    return dict(re.findall(r'\bdata-([\w-]+)="([^"]*)"', m.group(0)))


# ── 脚本变更的归属解析（2026-10-26 效率批 3） ──
#
# 病灶：白名单要求"脚本/时间轴/旁白全等"，而卡片点亮时刻按定义住在 <script> 里 ⇒
# 每一轮节奏/观感修订都判 FULL（一支已交付项目实测 attempts 5 / hits 0，
# 原因逐字 html-outside-scenes-changed）。本批把"变了哪些场景"从"script 字节变没变"
# 改为"改动的语句瞄准哪些场景的元素"，逐语句裁定。
#
# 判据是**结构**而非文本相似度。一条语句要能归给某场，须同时满足：
#   ① 语句里至少有一个静态选择器（GSAP 目标字面量 / querySelector* 实参 /
#      形如 "#id"、".cls" 的字面量），且每个都能在 DOM 里解析到**场景内**的元素；
#   ② 这些元素不得在场景 div 之外另有实例（#chapter 这类常驻标识 → 无从归属）；
#   ③ 语句带显式时间位（to/from/set 的第 3 参、fromTo 的第 4 参），且锚里的
#      `T.<场>` 必须落在①解出的场景集合内——`tl.to("#scene7", …, T.s8)` 这类
#      跨窗口语句因此判 FULL（元素属 s7，被改的帧却在 s8 的窗口里）。
# 任一条不满足即**点名**退回全量，不得由"没解析到"读成"无影响"。
#
# 刻意不做的三件事：
#   - 不做数据流分析：变量目标（`tl.to(el, …)`）单独出现时判 FULL；只有同一条语句
#     里另有静态选择器、且 T 锚落在该选择器的场景集合内才放行（IIFE 形态
#     `querySelectorAll(".s2-drops span").forEach(el => tl.fromTo(el, …, T.s2+…))`
#     即此类）。共享 helper 的函数体通常没有静态选择器 → 仍判 FULL（硬约束）。
#   - 不按时间位反推受影响窗口：窗口外的尾段（转场重叠、repeat:-1 动画）与既有
#     "场景 div 内容改动"同族、既有实现同口径，属设计边界而非本批新增。
#   - 不 bump SIDECAR_VERSION：旧 sidecar 缺 script_attribution 时，只要脚本变了
#     即判 FULL（＝修复前行为），下一次全量渲染写入新键后生效。存量项目零额外重渲。

_GSAP_CALL_RE = re.compile(r'\.(to|from|fromTo|set)\s*\(')
_SELECTOR_CALL_RE = re.compile(
    r'(?:document\s*\.\s*querySelectorAll|document\s*\.\s*querySelector|'
    r'document\s*\.\s*getElementById|gsap\s*\.\s*utils\s*\.\s*toArray)'
    r'\s*\(\s*(["\'])(.*?)\1')
_QUOTED_RE = re.compile(r'"((?:[^"\\]|\\.)*)"|\'((?:[^\'\\]|\\.)*)\'')
_HEX_COLOR_RE = re.compile(r'^#[0-9a-fA-F]{3,8}$')
_IDENT_RE = re.compile(r'([#.])([A-Za-z0-9_-]+)')
_T_REF_RE = re.compile(r'\bT\s*(?:\.\s*([A-Za-z_]\w*)|\[\s*["\']([A-Za-z_]\w*)["\']\s*\])')
_CUE_AT_SCENE_RE = re.compile(r'\bcueAt\s*\(\s*(["\'])([^"\']+)\1\s*,')


def strip_js_comments(src):
    """去 `//` 与 `/* */` 注释（字符串字面量内的斜杠不算注释）。"""
    out, i, n, state = [], 0, len(src), None
    while i < n:
        c = src[i]
        if state is None:
            if c in "'\"`":
                state = c
                out.append(c)
                i += 1
            elif c == "/" and i + 1 < n and src[i + 1] == "/":
                while i < n and src[i] != "\n":
                    i += 1
            elif c == "/" and i + 1 < n and src[i + 1] == "*":
                i += 2
                while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                    i += 1
                i += 2
            else:
                out.append(c)
                i += 1
        else:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if c == state:
                state = None
            i += 1
    return "".join(out)


def _canonical_js_text(src):
    """去注释并归一字符串外空白，但保留字符串/模板原文与换行（ASI 安全）。"""
    out, i, n, state = [], 0, len(src), None
    pending_space = False
    while i < n:
        c = src[i]
        if state is not None:
            out.append(c)
            if c == "\\" and i + 1 < n:
                out.append(src[i + 1])
                i += 2
                continue
            if c == state:
                state = None
            i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "/":
            while i < n and src[i] not in "\r\n":
                i += 1
            continue
        if c == "/" and i + 1 < n and src[i + 1] == "*":
            i += 2
            while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                i += 1
            i += 2
            pending_space = True
            continue
        if c in "\r\n":
            while i < n and src[i] in " \t\r\n\f\v":
                i += 1
            pending_space = False
            if out and out[-1] != "\n":
                out.append("\n")
            continue
        if c in " \t\f\v":
            pending_space = True
            i += 1
            continue
        if c in "'\"`":
            if pending_space and out and out[-1] not in "\n ":
                out.append(" ")
            pending_space = False
            state = c
            out.append(c)
            i += 1
            continue
        if pending_space:
            if out and out[-1] not in "\n ":
                out.append(" ")
            pending_space = False
        out.append(c)
        i += 1
    return "".join(out).strip()


def _norm_js(text):
    return re.sub(r"\s+", " ", text).strip()


def split_js_statements(src):
    """按顶层 `;` 与收尾 `}` 切语句（字符串与括号深度内不切）。

    IIFE/函数体因此是一个整体：其内部对变量的动画调用与常量数组不会各自成句，
    归属判定在整句面上做（见模块注释"刻意不做数据流分析"）。
    """
    stmts, buf, i, n, state, depth = [], [], 0, len(src), None, 0
    while i < n:
        c = src[i]
        if state is not None:
            buf.append(c)
            if c == "\\" and i + 1 < n:
                buf.append(src[i + 1])
                i += 2
                continue
            if c == state:
                state = None
            i += 1
            continue
        if c in "'\"`":
            state = c
            buf.append(c)
        elif c in "([{":
            depth += 1
            buf.append(c)
        elif c in ")]}":
            depth -= 1
            buf.append(c)
            if c == "}" and depth == 0:
                st = _norm_js("".join(buf))
                if st:
                    stmts.append(st)
                buf = []
        elif c == ";" and depth == 0:
            st = _norm_js("".join(buf))
            if st:
                stmts.append(st)
            buf = []
        else:
            buf.append(c)
        i += 1
    tail = _norm_js("".join(buf))
    if tail:
        stmts.append(tail)
    return stmts


def _match_paren(text, open_idx):
    """返回与 text[open_idx]=='(' 配对的 ')' 下标；配不上返 None。"""
    state, depth = None, 0
    i = open_idx
    while i < len(text):
        c = text[i]
        if state is not None:
            if c == "\\":
                i += 2
                continue
            if c == state:
                state = None
        elif c in "'\"`":
            state = c
        elif c == "(":
            depth += 1
        elif c == ")":
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return None


def _split_args(text):
    """按顶层逗号切实参。"""
    args, buf, state, depth = [], [], None, 0
    for c in text:
        if state is not None:
            buf.append(c)
            if c == state:
                state = None
            continue
        if c in "'\"`":
            state = c
            buf.append(c)
        elif c in "([{":
            depth += 1
            buf.append(c)
        elif c in ")]}":
            depth -= 1
            buf.append(c)
        elif c == "," and depth == 0:
            args.append("".join(buf).strip())
            buf = []
        else:
            buf.append(c)
    tail = "".join(buf).strip()
    if tail:
        args.append(tail)
    return args


def _gsap_calls(stmt):
    """语句内的 GSAP 调用：[{name, args}]，跨行链式调用按各自实参表分开。"""
    calls = []
    for m in _GSAP_CALL_RE.finditer(stmt):
        open_idx = stmt.index("(", m.end() - 1)
        end = _match_paren(stmt, open_idx)
        if end is None:
            continue
        calls.append({"name": m.group(1), "args": _split_args(stmt[open_idx + 1:end])})
    return calls


def _quoted_head(arg):
    """实参若整体是一个字符串字面量则返回其内容，否则 None。"""
    m = re.fullmatch(r'\s*(["\'])(.*?)\1\s*', arg, re.S)
    return m.group(2) if m else None


def outside_elements_text(html):
    """场景 div 之外、且去掉 style/script 内容的元素面（判"常驻元素"用）。"""
    residual = html
    for _, text, _, _ in reversed(extract_scene_blocks(html)):
        residual = residual.replace(text, "", 1)
    residual = re.sub(r'<style\b[^>]*>[\s\S]*?</style>', "", residual)
    residual = re.sub(r'<script\b[^>]*>[\s\S]*?</script>', "", residual)
    return residual


def _element_marker(kind, token):
    if kind == "#":
        return re.compile(r'\bid\s*=\s*["\']' + re.escape(token) + r'["\']')
    return re.compile(r'\bclass\s*=\s*["\'][^"\']*(?<![\w-])'
                      + re.escape(token) + r'(?![\w-])[^"\']*["\']')


def resolve_selector(selector, blocks, outside):
    """选择器 → 场景 id 集合。

    返回 (scenes, cause)：cause 非 None 时 scenes 无意义。语义是"该选择器只可能命中
    这些场景里的元素"——逗号分隔的各编译单元先各自把 #id/.class 记号取交集，再取
    并集；任一单元有记号在场景外另有实例、或解析不到，即点名退回全量。
    """
    parts = [p for p in selector.split(",") if p.strip()]
    if not parts:
        return set(), f"selector-without-id-or-class({selector.strip()[:40]})"
    union = set()
    for part in parts:
        marks = _IDENT_RE.findall(part)
        if not marks:
            return set(), f"selector-without-id-or-class({selector.strip()[:40]})"
        scenes = None
        for kind, token in marks:
            marker = _element_marker(kind, token)
            inside = {sid for sid, text, _, _ in blocks if marker.search(text)}
            if marker.search(outside):
                return set(), f"selector-outside-scenes({selector.strip()[:40]})"
            if not inside:
                return set(), f"selector-unresolved({selector.strip()[:40]})"
            scenes = inside if scenes is None else (scenes & inside)
        if not scenes:
            return set(), f"selector-split-across-scenes({selector.strip()[:40]})"
        union |= scenes
    return union, None


def _statement_selectors(stmt):
    """语句内的静态选择器：GSAP 目标字面量 ＋ querySelector* 实参 ＋ #/. 字面量。"""
    sels = []
    for call in _gsap_calls(stmt):
        if call["args"]:
            head = _quoted_head(call["args"][0])
            if head:
                sels.append(head)
    for m in _SELECTOR_CALL_RE.finditer(stmt):
        sels.append("#" + m.group(2) if "getElementById" in m.group(0) else m.group(2))
    for m in _QUOTED_RE.finditer(stmt):
        val = (m.group(1) if m.group(1) is not None else m.group(2) or "").strip()
        if val[:1] in ("#", ".") and not _HEX_COLOR_RE.match(val):
            sels.append(val)
    return sels


def attribute_statement(stmt, blocks, outside):
    """单条语句 → (目标场景集合, cause)。cause 非 None 即"无从归属"。"""
    sels = _statement_selectors(stmt)
    if not sels:
        return set(), f"no-static-target(:{stmt[:70]})"

    targets = set()
    for sel in sels:
        scenes, cause = resolve_selector(sel, blocks, outside)
        if cause:
            return set(), cause
        targets |= scenes

    for call in _gsap_calls(stmt):
        need = 4 if call["name"] == "fromTo" else 3
        if len(call["args"]) < need:
            return set(), f"append-position(:{stmt[:70]})"

    anchors = {("T", a or b) for a, b in _T_REF_RE.findall(stmt)}
    for m in _CUE_AT_SCENE_RE.finditer(stmt):
        anchors.add(("cueAt", m.group(2).strip()))
    if not anchors:
        return set(), f"no-time-anchor(:{stmt[:70]})"
    stray = sorted({s for _, s in anchors} - targets)
    if stray:
        kinds = {s: set() for s in stray}
        for kind, s in anchors:
            if s in kinds:
                kinds[s].add(kind)
        labels = []
        for s in stray:
            for kind in sorted(kinds[s]):
                labels.append(("T." + s) if kind == "T" else ("cueAt:" + s))
        return set(), (f"anchor-outside-target({', '.join(labels)}"
                       f"∉{','.join(sorted(targets))})")
    return targets, None


def _raw_script_text(html):
    return "\n".join(re.findall(r'<script(?:\s[^>]*)?>([\s\S]*?)</script>', html))


def _all_script_text(html):
    return strip_js_comments(_raw_script_text(html))


def script_attribution_map(html):
    """每条脚本语句的归属结论（写 sidecar，供下一轮 classify 对撞）。

    键＝归一化语句文本的 sha256 前 16 位；值＝{"scenes": [...]} 或
    {"err": cause, "sample": 语句前 80 字}。缺该键的旧 sidecar 由 classify 判
    FULL（修复前行为）。
    """
    blocks = extract_scene_blocks(html)
    outside = outside_elements_text(html)
    out = {}
    for stmt in split_js_statements(_all_script_text(html)):
        key = _sha256(stmt)[:16]
        if key in out:
            continue
        scenes, cause = attribute_statement(stmt, blocks, outside)
        out[key] = ({"err": cause, "sample": stmt[:80]} if cause
                    else {"scenes": sorted(scenes)})
    return out


def diff_script_attribution(base_map, cur_map):
    """脚本差分 → (归属场景集合, cause)。

    两边的键是同一套归一化语句哈希；值是该语句在**当轮 DOM** 上的归属结论。
    新增语句用当前结论，被删语句用 sidecar 里当轮的结论（旧 DOM 上的结论，
    不能拿新 DOM 重判）。
    """
    added = [rec for k, rec in cur_map.items() if k not in base_map]
    removed = [rec for k, rec in base_map.items() if k not in cur_map]
    if not added and not removed:
        return set(), "script-format-or-order-changed"

    scenes = set()
    for label, recs in (("added", added), ("removed", removed)):
        for rec in recs:
            if rec.get("err"):
                return set(), (f"script-{label}-unattributable({rec['err']}"
                               f" @{rec.get('sample', '')[:60]})")
            scenes |= set(rec.get("scenes") or [])
    return scenes, None


def outside_scene_hash(html):
    """场景外、且**不含 <script> 内容**的残余哈希（脚本体已被独立归属）。

    2026-10-26 效率批 3：`residual_hash` 把 `<script>` 正文也算进"场景外残余"，
    于是任何脚本改动在抵达脚本归属腿之前就被 `html-outside-scenes-changed` 全量
    否决（本项目 5 次尝试的 reason 逐字即此）。本键把脚本体挖空后再哈希，
    只保留"结构与场景外元素"这一层；标签本身（含 `src` 属性）保留在面内，故换库
    或改 src 仍判 FULL。

    旧 sidecar 没有本键 → classify 退回 `residual_hash` 的整份口径（＝修复前行为），
    下一次全量渲染写入本键后生效。两个键并存不是双源：`residual_hash` 是粗粒度
    "场景外有没有变"，本键只用于解释该差异是否可由脚本改动承担。
    """
    residual = html
    for _, text, _, _ in reversed(extract_scene_blocks(html)):
        residual = residual.replace(text, "", 1)
    residual = re.sub(r'(<script\b[^>]*>)[\s\S]*?(</script>)', r'\1\2', residual)
    return _sha256(residual)


def extract_fingerprints(html, config, narration_path):
    """场景指纹 + 白名单外全部内容的指纹。"""
    blocks = extract_scene_blocks(html)
    scene_hashes = {sid: _sha256(text) for sid, text, _, _ in blocks}
    scene_order = [sid for sid, _, _, _ in blocks]

    # 白名单外残余：场景块挖空后的整份 HTML（覆盖 style/script/head/结构等一切）
    residual = html
    for sid, text, _, _ in reversed(blocks):
        residual = residual.replace(text, f"<!--scene:{sid}-->", 1)
    residual_hash = _sha256(residual)

    style_hash = _sha256("\n".join(re.findall(r'<style[^>]*>([\s\S]*?)</style>', html)))
    script_hash = _sha256(
        "\n".join(re.findall(r'<script(?:\s[^>]*)?>([\s\S]*?)</script>', html))
        + "|" + "|".join(re.findall(r'<script\b[^>]*\bsrc="([^"]*)"', html)))
    script_code_hash = _sha256(_canonical_js_text(_raw_script_text(html)))

    cfg_render = {k: config.get(k) for k in
                  ("video_duration", "fps", "resolution", "cover_duration", "timeline")}
    config_hash = _sha256(json.dumps(cfg_render, ensure_ascii=False, sort_keys=True))

    narration_hash = _file_sha256(narration_path) if narration_path.exists() else ""

    return {
        "scene_order": scene_order,
        "scene_hashes": scene_hashes,
        "residual_hash": residual_hash,
        "outside_scene_hash": outside_scene_hash(html),
        "style_hash": style_hash,
        "script_hash": script_hash,
        "script_code_hash": script_code_hash,
        "config_hash": config_hash,
        "narration_hash": narration_hash,
        "script_attribution": script_attribution_map(html),
    }


def _scene_index(scene_id):
    """'s13' → 13；非 sN 形态返回 None（T-block 的键形态由 _gsap_time_utils 决定）。"""
    m = re.fullmatch(r"s(\d+)", str(scene_id))
    return int(m.group(1)) if m else None


def _scene_entry_attr(block_text):
    m = re.search(r'\bdata-scene-entry="([^"]*)"', block_text)
    return m.group(1).strip() if m else ""


def split_cover_head(blocks, t_map):
    """把"在 T-block 里有时间条目的场景"与"封面 head"分开裁定。

    返回 (mapped, head_id, err)；mapped = [(scene_id, t_key), ...] 按 DOM 顺序，
    head_id 为可排除的封面 div 的 id（无封面 head 时为 None）。

    存在理由（2026-10-11，用例82）：封面 div 按模板契约存在
    （preflight_check 的 data-scene-entry="cover|gsap|static"，且只有 scene0
    可为 cover），其时间位由 root data-cover-duration 承载、**不进 T-block**。
    旧实现按"div 数 == T 键数"裁定信任，于是"一切手写 HTML 项目恒有
    T 数 = div 数 − 1"→ scene-count-mismatch → sidecar scene_times=None
    → classify 永久 FULL → 场景级增量渲染对手写项目整体失效（实证：某 313s
    科普片改一场后 --resume 落盘
    baseline-time-source-untrusted(scene-count-mismatch(T=13, div=14))，
    按全量渲染计费）。

    排除判据取"**该 div 在 T-block 里没有条目**"，不取"该 div 标了 cover"：
    编译型/哨兵型项目的 T 块含 s0: 0.0，那份封面自带时间条目、照常参与分段
    渲染；按 entry 一律排除会把已经可用的路径改坏（过度修正）。

    可排除的 head 须同时满足：全场唯一、位于 DOM 首位、entry 声明为 cover、
    且时长与首个 T 起点吻合（吻合判据在调用处，需要 root 属性）。任一不满足
    即返回 err → 分类器退回全量渲染，**下限＝修复前的行为**。
    """
    mapped, unmapped = [], []
    for sid, text, _, _ in blocks:
        n = _scene_index(sid)
        if n is not None and n in t_map:
            mapped.append((sid, n))
        else:
            unmapped.append((sid, _scene_entry_attr(text)))

    if len(unmapped) > 1:
        return [], None, ("scenes-without-T-entry("
                          + ",".join(sid for sid, _ in unmapped) + ")")
    if unmapped:
        sid, entry = unmapped[0]
        if blocks[0][0] != sid:
            return [], None, f"cover-head-not-first({sid})"
        if entry != "cover":
            return [], None, f"scene-without-T-entry({sid}: entry={entry or '-'})"

    # T 键须逐个落到某个 div 上。旧实现按**位置**配对（sorted(t_map) 对 DOM 顺序），
    # 数量恰好相等而编号错位时窗口会静默配到别的场景上，段渲染 seek 错时间；
    # 按 id 绑定后该形态点名退回全量。
    extra = sorted(set(t_map) - {n for _, n in mapped})
    if extra:
        return [], None, "T-keys-without-scene-div(" + ",".join(str(x) for x in extra) + ")"

    return mapped, (unmapped[0][0] if unmapped else None), None


def extract_scene_times(html, config):
    """T-block + root data-duration → 各场景 [start,end)。

    返回 (times, err)：times = [{"id","start","end"}, ...]；数据矛盾时 err 说明原因。
    times 只含"有 T 条目"的场景；封面 head 不进 times（其帧段由 _plan_segments
    作为 keep 段原样保留基线），故调用方需另算 head 的 id 集合。
    """
    script_all = "\n".join(re.findall(r'<script(?:\s[^>]*)?>([\s\S]*?)</script>', html))
    t_map = parse_t_block(script_all)
    if not t_map:
        return None, "no-T-block"

    root = extract_root_attrs(html)
    try:
        duration = float(root.get("duration", 0))
    except ValueError:
        return None, "bad-data-duration"
    if duration <= 0:
        return None, "no-data-duration"

    blocks = extract_scene_blocks(html)
    mapped, head_id, err = split_cover_head(blocks, t_map)
    if err:
        return None, err

    starts = [t_map[n] for _, n in mapped]
    if starts != sorted(starts):
        return None, "T-block-not-monotonic"
    if head_id is None:
        # 无封面 head：时间轴必须从 0 起（既有判据逐字不变——已可用的项目形态
        # 不因本批放宽）。
        if starts[0] != 0.0:
            return None, "T-block-not-monotonic"
    else:
        # head 段的唯一见证：root data-cover-duration 声明的封面长度必须等于首个
        # T 起点，否则 [0, starts[0]) 这段里"是封面"这一前提未被证实，keep 段
        # 保留的就是来路不明的帧。容差沿用本函数既有的 0.05s（S-block end 与
        # config video_duration 两处交叉校验同口径），非新增阈值。
        declared = root.get("cover-duration")
        try:
            declared_seconds = float(declared)
        except (TypeError, ValueError):
            return None, (f"cover-head-duration-undeclared({head_id}: "
                          f'data-cover-duration="{declared}")')
        if abs(starts[0] - declared_seconds) > 0.05:
            return None, (f"cover-head({head_id}) first-T-start({starts[0]}) "
                          f"!= data-cover-duration({declared_seconds})")

    # 时长见证（2026-09-03 R8 重构）：S-block 数值 end 只是见证之一，不是唯一见证。
    # 旧实现把"脚本里没有 end: 字面量"一律判不可信 → 现行手写风格（T-block +
    # root data-duration，不写 S-block end）的基线永久降级 FULL，增量渲染零投产
    # （某酒店案例项目基线实测 scene_times_error=S-block-end-unverifiable）。
    # 重构后：end 字面量**在场即必须自洽**（脏数据仍强制降级，R8 语义保留）；
    # 缺席改由三重见证承接 —— ①root data-duration ②config video_duration 交叉校验
    # ③classify 帧网格 total_frames == round(duration*fps)（取自基线成片实测）。
    ends = [float(v) for v in re.findall(r'\bend:\s*([\d.]+)', script_all)]
    if ends and abs(max(ends) - duration) > 0.05:
        return None, f"S-block-end({max(ends)}) != data-duration({duration})"

    # config 时间源交叉校验
    cfg_dur = float(config.get("video_duration", 0))
    if abs(cfg_dur - duration) > 0.05:
        return None, f"config video_duration({cfg_dur}) != data-duration({duration})"

    # 帧网格可段渲染守卫：每个场景窗口至少占 1 帧，否则段渲染 expect_frames=0
    try:
        fps = float(config.get("fps", 25)) or 25.0
    except (TypeError, ValueError):
        fps = 25.0

    times = []
    for i, (sid, _) in enumerate(mapped):
        end = starts[i + 1] if i + 1 < len(starts) else duration
        if round(end * fps) - round(starts[i] * fps) < 1:
            return None, f"scene-window-sub-frame({sid}: {starts[i]}-{end} @ {fps}fps)"
        times.append({"id": sid, "start": starts[i], "end": end})
    return times, None


def scene_time_witness(html):
    """时长见证级别，写入 sidecar 供 classify 留痕。

    s-block-end        — 脚本含数值 end 字面量（并与 data-duration 自洽）
    duration-cross-check — end 字面量缺席，靠 data-duration + config + 帧网格见证
    """
    script_all = "\n".join(re.findall(r'<script(?:\s[^>]*)?>([\s\S]*?)</script>', html))
    return "s-block-end" if re.search(r'\bend:\s*[\d.]+', script_all) else "duration-cross-check"


# ── ffmpeg / ffprobe ──

def _ffmpeg():
    return os.environ.get("HYPERFRAMES_FFMPEG_PATH") or shutil.which("ffmpeg") or "ffmpeg"


def _ffprobe():
    return os.environ.get("HYPERFRAMES_FFPROBE_PATH") or shutil.which("ffprobe") or "ffprobe"


def _segment_timeout_seconds():
    """段渲染硬超时（秒）：复用 render_rules.json watchdog 的 grace + stall。

    该文件自述为"参数语义权威源，禁止任何脚本另设分叉默认值"，故此处读取而非
    自定义；仅在文件不可读时退回其文档化默认值（360 + 300）。超时的语义是
    "降级全量渲染"，不是"判定失败交付"，因此取宽于段长的上界是安全方向。
    """
    rules = ROOT / "程序文件" / "配置" / "config" / "quality" / "render_rules.json"
    try:
        wd = json.loads(rules.read_text(encoding="utf-8")).get("watchdog", {})
        return float(wd.get("grace_seconds", 360)) + float(wd.get("stall_seconds", 300))
    except (OSError, json.JSONDecodeError, TypeError, ValueError):
        return 660.0


def _kill_tree(pid):
    """杀渲染进程树，与 pipeline_runner._RenderProgressWatcher._kill 同法。"""
    try:
        if os.name == "nt":
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                           capture_output=True, timeout=30)
        else:
            os.kill(pid, 9)
    except Exception as e:
        print(f"  [SCENE-PATCH] kill failed: {e}")


def probe_video(path):
    """返回 {frames, fps, width, height, has_audio} 或 None。"""
    r = subprocess.run(
        [_ffprobe(), "-v", "error", "-count_frames", "-show_entries",
         "stream=codec_type,nb_read_frames,r_frame_rate,width,height", "-of", "json", str(path)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    try:
        data = json.loads(r.stdout)
    except json.JSONDecodeError:
        return None
    info, has_audio = None, False
    for st in data.get("streams", []):
        if st.get("codec_type") == "video" and info is None:
            num, den = st.get("r_frame_rate", "0/1").split("/")
            info = {"frames": int(st.get("nb_read_frames", 0)),
                    "fps": float(num) / float(den) if float(den) else 0,
                    "width": st.get("width"), "height": st.get("height")}
        elif st.get("codec_type") == "audio":
            has_audio = True
    if info:
        info["has_audio"] = has_audio
    return info


def extract_frame(video, frame_idx, fps, out_png):
    t = frame_idx / fps
    r = subprocess.run(
        [_ffmpeg(), "-y", "-v", "error", "-ss", f"{t:.6f}", "-i", str(video),
         "-frames:v", "1", str(out_png)],
        capture_output=True, text=True, encoding="utf-8", errors="replace")
    return r.returncode == 0 and Path(out_png).exists()


def mean_abs_diff(png_a, png_b):
    from PIL import Image, ImageChops
    with Image.open(png_a) as a, Image.open(png_b) as b:
        diff = ImageChops.difference(a.convert("RGB"), b.convert("RGB"))
        hist = diff.histogram()
        total, count = 0, 0
        for ch in range(3):
            for v, n in enumerate(hist[ch * 256:(ch + 1) * 256]):
                total += v * n
                count += n
        return total / count if count else 255.0


# ── PatchRenderer ──

class PatchRenderer:
    def __init__(self, config_path):
        self.config_path = Path(config_path)
        if not self.config_path.is_absolute():
            for subdir in ("", "pipelines", "openmontage", "system"):
                cand = (CONFIG_DIR / subdir / self.config_path) if subdir else (CONFIG_DIR / self.config_path)
                if cand.exists():
                    self.config_path = cand
                    break
        if not self.config_path.exists():
            print(f"ERROR: config not found: {self.config_path}")
            sys.exit(1)
        with open(self.config_path, "r", encoding="utf-8") as f:
            self.config = json.load(f)

        paths = self.config.get("paths", {})
        # 受管目录名单段性校验，口径同 pipeline_runner（2026-10-16 回灌批）
        self.html_project = validate_managed_name(
            paths.get("html_project", ""), "html_project",
            source=f"{self.config_path.name} paths.html_project") or ""
        _temp_sub = validate_managed_name(
            paths.get("temp_subdir"), "temp_subdir",
            source=f"{self.config_path.name} paths.temp_subdir")
        self.source_dir = HTML_BASE / self.html_project
        self.html_path = self.source_dir / "index.html"
        self.temp_dir = TEMP_BASE / (_temp_sub or f"{self.html_project}_audio")
        self.render_raw = self.temp_dir / "render_raw.mp4"
        self.sidecar_path = self.temp_dir / SIDECAR_NAME
        self.verdict_path = self.temp_dir / VERDICT_NAME
        self.fps = int(self.config.get("fps", 25))

    # ── sidecar ──

    def write_sidecar(self):
        if not self.render_raw.exists():
            print(f"ERROR: render_raw missing: {self.render_raw}")
            return 1
        html = self.html_path.read_text(encoding="utf-8")
        fp = extract_fingerprints(html, self.config, self.source_dir / "narration.json")
        times, err = extract_scene_times(html, self.config)
        info = probe_video(self.render_raw)
        if info is None:
            print("ERROR: ffprobe failed on render_raw")
            return 1
        sidecar = {
            "version": SIDECAR_VERSION,
            "created": datetime.now().isoformat(),
            "fps": self.fps,
            "width": info["width"], "height": info["height"],
            "total_frames": info["frames"],
            "has_audio": info["has_audio"],
            "scene_times": times,          # None 表示时间源不可信（classify 时强制 FULL）
            "scene_times_error": err,
            "scene_times_witness": scene_time_witness(html) if times else None,
            **fp,
        }
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        with open(self.sidecar_path, "w", encoding="utf-8") as f:
            json.dump(sidecar, f, ensure_ascii=False, indent=2)
        print(f"  Sidecar written: {self.sidecar_path.name} "
              f"({len(fp['scene_order'])} scenes, {info['frames']} frames"
              f"{', WARN time-source: ' + err if err else ''})")
        return 0

    # ── classify ──

    def classify(self):
        """返回 (verdict, changed_scene_ids, reason, ctx)。

        verdict ∈ {"PATCH","FULL","REUSE"}。REUSE 是 2026-10-21 审计批新增：当
        style/script/config-render-fields/narration/scene_hashes 全部相等时，渲染
        结果不存在变化理由——旧实现返回 FULL 白付一次全量（实测 building-perf-color
        改 video_name 一个键，场景内容逐字未变，仍重渲 867.7s）。REUSE 的实际去留
        由 patch() 再按 render_raw 在位性与 render_rules 新旧裁定，见 _reuse_allowed。
        """
        def full(reason):
            return "FULL", [], reason, {}

        if not self.sidecar_path.exists():
            return full("no-sidecar-baseline")
        if not self.render_raw.exists():
            return full("no-render_raw-baseline")
        with open(self.sidecar_path, "r", encoding="utf-8") as f:
            base = json.load(f)
        if base.get("version") != SIDECAR_VERSION:
            return full("sidecar-version-mismatch")
        if base.get("scene_times") is None:
            return full(f"baseline-time-source-untrusted({base.get('scene_times_error')})")
        if base.get("has_audio"):
            return full("baseline-has-audio-stream")
        if base.get("fps") != self.fps:
            return full("fps-changed")

        html = self.html_path.read_text(encoding="utf-8")
        cur = extract_fingerprints(html, self.config, self.source_dir / "narration.json")
        times, err = extract_scene_times(html, self.config)
        if err:
            return full(f"time-source-untrusted({err})")

        if cur["scene_order"] != base.get("scene_order"):
            return full("scene-structure-changed")
        # 场景外残余：旧 sidecar 只有含脚本正文的粗粒度哈希，一差即全量（修复前
        # 行为）；新 sidecar 另有"脚本正文已摘出"的细粒度键，用于判断差异是否
        # 只由脚本体承担（能承担的交给下面的语句归属腿）。
        if cur["residual_hash"] != base.get("residual_hash"):
            if ("outside_scene_hash" not in base
                    or cur["outside_scene_hash"] != base["outside_scene_hash"]):
                return full("html-outside-scenes-changed")
        # 白名单外一律全量：style/config时间字段/narration
        for key, label in (("style_hash", "style"),
                           ("config_hash", "config-render-fields"),
                           ("narration_hash", "narration")):
            if cur[key] != base.get(key):
                return full(f"{label}-changed")
        if times != base.get("scene_times"):
            return full("scene-timing-changed")

        # 脚本变更：按"改动语句瞄准哪些场景的元素"归属，不再按字节全等否决
        # （2026-10-26 效率批 3）。任一改动语句无从归属即点名退回全量。
        script_scenes = set()
        if cur["script_hash"] != base.get("script_hash"):
            base_code = base.get("script_code_hash")
            code_unchanged = (isinstance(base_code, str) and bool(base_code)
                               and cur.get("script_code_hash") == base_code)
            if not code_unchanged:
                base_map = base.get("script_attribution")
                if not isinstance(base_map, dict):
                    return full("sidecar-no-script-attribution")
                script_scenes, script_err = diff_script_attribution(
                    base_map, cur["script_attribution"])
                if script_err:
                    return full(script_err)

        # 帧网格：总帧数必须与时长×fps吻合（拼接前提）。
        # 2026-10-21 审计批：容差由 0 放宽到 1 帧。ffprobe 的 nb_frames 与
        # round(duration*fps) 在 0.5 帧边界上本来就会差 1（实测 parts-atlas
        # 5593 vs 5592、intro 8016 vs 8015、craft 9053 vs 9052），旧判据把这三个
        # 活跃项目的增量资格永久打死。拼接侧同样按 ±1 复核，且像素自校验与
        # duration_consistency（1.0s 容差）仍兜底，1 帧差异不会静默变成错片。
        duration = times[-1]["end"]
        frame_grid_delta = int(base.get("total_frames") or 0) - round(duration * self.fps)
        if abs(frame_grid_delta) > 1:
            return full(f"frame-grid-mismatch(frames={base.get('total_frames')}, "
                        f"dur*fps={duration * self.fps})")

        div_changed = {sid for sid in cur["scene_order"]
                       if cur["scene_hashes"][sid] != base["scene_hashes"].get(sid)}
        changed = [sid for sid in cur["scene_order"] if sid in (div_changed | script_scenes)]
        if not changed:
            # 场景内容逐字未变：渲染结果没有变化理由。旧实现返回 FULL，使
            # "只改 config 元数据/HTML 注释"也白付一次全量（2026-10-21 审计批）。
            return "REUSE", [], "no-scene-content-change", {
                "frame_grid_delta": frame_grid_delta}
        # 封面 head 不参与段渲染：它没有 T 条目，wrapper 又必须剥掉 root 的
        # data-cover-duration（否则段长与封面长度叠加），seek 不出这一段。
        # 因此"改的是封面"只能全量——不否决的话，拼接产物会静默保留旧封面，
        # 而 sidecar 刷新后把它记成"这次修订已生效"，属假交付形态。
        head_ids = [sid for sid in cur["scene_order"]
                    if sid not in {t["id"] for t in times}]
        changed_head = [sid for sid in head_ids if sid in changed]
        if changed_head:
            if all(sid in script_scenes and sid not in div_changed for sid in changed_head):
                return full("cover-head-animation-changed(" + ",".join(changed_head) + ")")
            return full("cover-head-changed(" + ",".join(changed_head) + ")")
        if len(changed) * 2 > len(cur["scene_order"]):
            return full(f"too-many-scenes-changed({len(changed)}/{len(cur['scene_order'])})")

        ctx = {"base": base, "times": times, "html": html, "head_ids": head_ids,
               "witness": base.get("scene_times_witness") or "s-block-end",
               "script_scenes": sorted(script_scenes)}
        return "PATCH", changed, "", ctx

    # ── patch（段渲染 + 拼接 + 自校验） ──

    def _plan_segments(self, times, changed, head_ids=()):
        """帧号对齐的分段计划。返回 [(kind, start_f, end_f, scene_ids)]，kind∈{keep,render}

        封面 head（times[0].start > 0 的那段）必须显式成为首个 keep 段：否则计划
        只覆盖 [首 T 起点, 末窗] ，拼接产物少了封面帧数，frame-count 判据必然不等
        → 每次 PATCH 都白渲一遍段再降级。head 帧来自基线 trim，不做二次渲染。
        """
        bounds = [round(t["start"] * self.fps) for t in times] + \
                 [round(times[-1]["end"] * self.fps)]
        segs = []
        if bounds[0] > 0:
            segs.append(("keep", 0, bounds[0], list(head_ids) or ["cover-head"]))
        for i, t in enumerate(times):
            kind = "render" if t["id"] in changed else "keep"
            if segs and segs[-1][0] == kind:
                segs[-1] = (kind, segs[-1][1], bounds[i + 1], segs[-1][3] + [t["id"]])
            else:
                segs.append((kind, bounds[i], bounds[i + 1], [t["id"]]))
        return segs

    def _make_wrapper(self, html, seg_start_f, seg_end_f, idx):
        """生成 wrapper 临时 composition：root duration 改段长 + 时间平移注入脚本。"""
        seg_start = seg_start_f / self.fps
        seg_len = (seg_end_f - seg_start_f) / self.fps
        root_m = re.search(r'<div\b[^>]*\bdata-composition-id="[^"]*"[^>]*>', html)
        root_tag = root_m.group(0)
        new_tag = re.sub(r'\bdata-duration="[^"]*"', f'data-duration="{seg_len}"', root_tag)
        new_tag = re.sub(r'\s*\bdata-cover-duration="[^"]*"', '', new_tag)
        wrapped = html.replace(root_tag, new_tag, 1)
        inject = f"""
<script>
/* scene-patch wrapper: 原时间轴 [{seg_start}, {seg_start + seg_len}) 平移到本地 [0, {seg_len}) */
(function () {{
  var SEG_START = {seg_start}, SEG_END = {seg_start + seg_len};
  var main = window.__timelines && window.__timelines.main;
  if (!main) return;
  try {{ main.pause(); }} catch (e) {{}}
  var seg = gsap.timeline({{ paused: true }});
  seg.add(main.tweenFromTo(SEG_START, SEG_END, {{ ease: "none" }}), 0);
  main.seek(SEG_START, false); /* 预热：重建段起点前全部累积状态 */
  window.__timelines.main = seg;
  seg.play();
}})();
</script>
</body>"""
        wrapped = wrapped.replace("</body>", inject, 1)
        wrapper_path = self.source_dir / f"_patch_seg_{idx}.html"
        wrapper_path.write_text(wrapped, encoding="utf-8")
        return wrapper_path

    def _render_segment(self, wrapper_path, out_mp4, expect_frames):
        cmd = ["npx.cmd", "hyperframes", "render",
               "-c", wrapper_path.name, "-o", str(out_mp4),
               "--fps", str(self.fps), "--workers", "1",
               "--low-memory-mode", "--protocol-timeout", "600000"]
        # 与 pipeline_runner 全量渲染同条件的 GPU 栈病态规避（2026-08-07）：
        # 缺此条时段渲染会独走 GPU 探测路径，在该环境下可永不返回。
        if os.environ.get("PRODUCER_HEADLESS_SHELL_PATH"):
            cmd.append("--no-browser-gpu")
        limit = _segment_timeout_seconds()
        print(f"  > {' '.join(cmd[:6])}... (hard timeout {limit:.0f}s)")
        proc = subprocess.Popen(cmd, cwd=str(self.source_dir))
        try:
            rc = proc.wait(timeout=limit)
        except subprocess.TimeoutExpired:
            _kill_tree(proc.pid)
            print(f"  SEGMENT RENDER TIMEOUT > {limit:.0f}s — process tree killed; "
                  f"falling back to FULL")
            return False
        if rc != 0 or not out_mp4.exists():
            print(f"  SEGMENT RENDER FAILED (rc={rc})")
            return False
        info = probe_video(out_mp4)
        if not info or info["frames"] != expect_frames:
            print(f"  SEGMENT FRAME MISMATCH: got {info and info['frames']}, expect {expect_frames}")
            return False
        return True

    def _stitch(self, segs, seg_files, out_mp4):
        """基线未变段（按帧号 trim）+ 新渲染段 concat，统一参数重编码。"""
        inputs = [_x for f in seg_files.values() for _x in ("-i", str(f))]
        input_idx = {k: i + 1 for i, k in enumerate(seg_files)}  # 0 = baseline
        parts, labels = [], []
        for n, (kind, sf, ef, ids) in enumerate(segs):
            lab = f"[v{n}]"
            if kind == "keep":
                parts.append(f"[0:v]trim=start_frame={sf}:end_frame={ef},setpts=PTS-STARTPTS{lab}")
            else:
                parts.append(f"[{input_idx[n]}:v]setpts=PTS-STARTPTS{lab}")
            labels.append(lab)
        fc = ";".join(parts) + f";{''.join(labels)}concat=n={len(segs)}:v=1:a=0[out]"
        cmd = [_ffmpeg(), "-y", "-v", "error", "-i", str(self.render_raw), *inputs,
               "-filter_complex", fc, "-map", "[out]", "-r", str(self.fps),
               "-c:v", "libx264", "-preset", "medium", "-crf", "18",
               "-pix_fmt", "yuv420p", str(out_mp4)]
        r = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
        if r.returncode != 0:
            print(f"  STITCH FAILED: {r.stderr[-500:]}")
            return False
        return True

    def _self_check(self, patched, segs, times, changed, shots_dir):
        """未变场景抽帧 diff≈0；拼接点未变侧边界帧 diff<阈值。失败返回 False。"""
        shots_dir.mkdir(parents=True, exist_ok=True)
        checks = []  # (frame_idx, max_diff, label)
        for t in times:
            if t["id"] in changed:
                continue
            mid = (round(t["start"] * self.fps) + round(t["end"] * self.fps)) // 2
            checks.append((mid, DIFF_UNCHANGED_MAX, f"unchanged-scene-{t['id']}-mid"))
        for n in range(1, len(segs)):
            junction = segs[n][1]
            if segs[n - 1][0] == "keep":
                checks.append((junction - 1, DIFF_JUNCTION_MAX, f"junction-{junction}-left"))
            if segs[n][0] == "keep":
                checks.append((junction, DIFF_JUNCTION_MAX, f"junction-{junction}-right"))
        ok = True
        for frame_idx, limit, label in checks:
            a = shots_dir / f"{label}_base.png"
            b = shots_dir / f"{label}_patch.png"
            if not (extract_frame(self.render_raw, frame_idx, self.fps, a)
                    and extract_frame(patched, frame_idx, self.fps, b)):
                print(f"  SELF-CHECK EXTRACT FAILED: {label}")
                ok = False
                continue
            d = mean_abs_diff(a, b)
            status = "OK" if d <= limit else "FAIL"
            print(f"  [{status}] {label}: frame {frame_idx} diff={d:.2f} (limit {limit})")
            if d > limit:
                ok = False
        return ok

    def _record_verdict(self, verdict, reason, changed, outcome, witness, t0,
                        frame_grid_delta=None):
        """裁定留痕（数据而非仅 stdout）：供 pipeline_runner 写入 state 与完工报告。

        2026-09-03：增量渲染长期零投产的原因之一是"没用上"只体现在 stdout，
        state 里没有任何字段能证明分类器跑过、为何降级。写盘失败不改变返回值——
        留痕是观测面，不得反过来影响渲染判定。

        `frame_grid_delta`（2026-10-21）：基线 total_frames 与 round(duration*fps)
        的差。±1 属可接受取整，写进留痕使下一次复核能区分"容差内放行"与
        "判据被放宽到无对象"。缺键不写 null——旧 verdict 文件没有该字段是历史态。
        """
        rec = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "verdict": verdict,
            "reason": reason,
            "changed_scenes": changed,
            "time_witness": witness,
            "outcome": outcome,
            "elapsed_seconds": round(time.time() - t0, 1),
        }
        if frame_grid_delta is not None:
            rec["frame_grid_delta"] = frame_grid_delta
        try:
            self.temp_dir.mkdir(parents=True, exist_ok=True)
            with open(self.verdict_path, "w", encoding="utf-8") as f:
                json.dump(rec, f, ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"  WARNING: verdict record failed: {e}")
        return rec

    def _reuse_allowed(self):
        """REUSE 的最后两道在位性裁定 → (ok, reason)。

        前置条件（classify 已证）：场景内容与其他分类哈希全部相等。此处只补两件
        classify 看不见的事：

        ① `render_raw.mp4` 必须在位——否则"复用"没有对象；
        ② `render_rules.json` 不能比 render_raw 更新——它是渲染器行为的输入，却不在
           classify 的哈希面里。用 mtime 而不是内容哈希：内容哈希需要把规则文件纳入
           sidecar（旧 sidecar 缺该键会一律不可复用），而 mtime 是 O(1)、且误差方向
           安全（被 touch 过的规则文件只会让本项目退回全量，不会让旧产物冒充分新）。

        刻意不在这里跑抽帧内容门禁：调用方 step_render 在 patched=True 后照常执行
        `_render_content_status`，空片仍会被拦下（复用不等于放行）。
        """
        if not self.render_raw.exists() or self.render_raw.stat().st_size <= 0:
            return False, "no-render-raw"
        rules = CONFIG_DIR / "quality" / "render_rules.json"
        try:
            if rules.exists() and rules.stat().st_mtime > self.render_raw.stat().st_mtime:
                return False, "render-rules-changed"
        except OSError:
            return False, "render-rules-unreadable"
        return True, ""

    def patch(self):
        t0 = time.time()
        verdict, changed, reason, ctx = self.classify()
        if verdict == "REUSE":
            ok, why = self._reuse_allowed()
            if not ok:
                print(f"  CLASSIFY: FULL ({why})")
                self._record_verdict("FULL", why, changed, "fallback-full", None, t0)
                return EXIT_FALLBACK
            print("  CLASSIFY: REUSE — no scene content change; render_raw is in place "
                  "and newer than render_rules")
            self._record_verdict("REUSE", reason, changed, "reused", None, t0,
                                 frame_grid_delta=ctx.get("frame_grid_delta"))
            return 0
        if verdict != "PATCH":
            print(f"  CLASSIFY: FULL ({reason})")
            self._record_verdict(verdict, reason, changed, "fallback-full", None, t0)
            return EXIT_FALLBACK
        times = ctx["times"]
        witness = ctx.get("witness")
        print(f"  CLASSIFY: PATCH — changed scenes: {', '.join(changed)} "
              f"(time witness: {witness})")
        rc, outcome = self._patch_execute(ctx, changed, times)
        self._record_verdict(verdict, reason, changed, outcome, witness, t0)
        return rc

    def _patch_execute(self, ctx, changed, times):
        """段渲染 + 拼接 + 自校验。返回 (rc, outcome)。"""
        # wrapper 落在项目源码目录：上次段渲染被超时杀掉时 finally 不会执行，
        # 残留的 _patch_seg_*.html 会让 hyperframes lint 报 multiple_root_compositions，
        # 干扰后续全量渲染。开工前先清掉同前缀残留（只认这一个前缀）。
        for stale in self.source_dir.glob("_patch_seg_*.html"):
            try:
                stale.unlink()
                print(f"  Removed stale wrapper: {stale.name}")
            except OSError:
                pass

        segs = self._plan_segments(times, changed, ctx.get("head_ids", ()))
        for kind, sf, ef, ids in segs:
            print(f"    [{kind}] frames {sf}-{ef} ({(ef - sf) / self.fps:.1f}s) {'+'.join(ids)}")

        patch_dir = self.temp_dir / "scene_patch"
        patch_dir.mkdir(parents=True, exist_ok=True)
        seg_files, wrappers = {}, []
        try:
            for n, (kind, sf, ef, ids) in enumerate(segs):
                if kind != "render":
                    continue
                wrapper = self._make_wrapper(ctx["html"], sf, ef, n)
                wrappers.append(wrapper)
                out = patch_dir / f"seg_{n}.mp4"
                if not self._render_segment(wrapper, out, ef - sf):
                    return EXIT_FALLBACK, "segment-render-failed"
                seg_files[n] = out

            patched = patch_dir / "render_patched.mp4"
            if not self._stitch(segs, seg_files, patched):
                return EXIT_FALLBACK, "stitch-failed"

            info = probe_video(patched)
            base_frames = ctx["base"]["total_frames"]
            # 与 classify 的帧网格容差同源：ffprobe nb_frames 与
            # round(duration*fps) 在 0.5 帧边界可差 1，拼接产物按段边界求和
            # 得到的正是后者。差 1 帧（40ms）由像素自校验与
            # duration_consistency（1.0s）兜底；差 >1 仍判拼接失败。
            delta = (info["frames"] - base_frames) if info else None
            if not info or delta is None or abs(delta) > 1:
                print(f"  FRAME COUNT MISMATCH: patched={info and info['frames']}, "
                      f"baseline={base_frames}")
                return EXIT_FALLBACK, "frame-count-mismatch"
            print(f"  Frame count verified: {info['frames']} (baseline {base_frames}, "
                  f"delta {delta:+d})")

            if not self._self_check(patched, segs, times, changed, patch_dir / "shots"):
                print("  SELF-CHECK FAILED — falling back to FULL")
                return EXIT_FALLBACK, "self-check-failed"

            os.replace(patched, self.render_raw)
            print(f"  render_raw.mp4 replaced (patched)")
            if self.write_sidecar() != 0:
                return EXIT_FALLBACK, "sidecar-refresh-failed"
            return 0, "applied"
        finally:
            for w in wrappers:
                try:
                    w.unlink()
                except OSError:
                    pass


def main():
    parser = argparse.ArgumentParser(description="Scene-level incremental render")
    parser.add_argument("--config", required=True)
    parser.add_argument("--mode", choices=["sidecar", "classify", "patch"], required=True)
    args = parser.parse_args()

    pr = PatchRenderer(args.config)
    if args.mode == "sidecar":
        sys.exit(pr.write_sidecar())
    if args.mode == "classify":
        t0 = time.time()
        verdict, changed, reason, ctx = pr.classify()
        pr._record_verdict(verdict, reason, changed, "classify-only",
                           ctx.get("witness"), t0,
                           frame_grid_delta=ctx.get("frame_grid_delta"))
        print(json.dumps({"verdict": verdict, "changed": changed, "reason": reason,
                          "time_witness": ctx.get("witness"),
                          "frame_grid_delta": ctx.get("frame_grid_delta")},
                         ensure_ascii=False))
        # REUSE 与 PATCH 都表示"本轮无需全量"；FULL 才返回 EXIT_FALLBACK。
        sys.exit(0 if verdict in ("PATCH", "REUSE") else EXIT_FALLBACK)
    sys.exit(pr.patch())


if __name__ == "__main__":
    main()
