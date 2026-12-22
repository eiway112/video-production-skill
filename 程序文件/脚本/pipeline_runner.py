#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
统一流水线运行器（HyperFrames + OpenMontage）

工作流意义：一条命令从意图到交付。用户写SDL → 系统编译+渲染+校验 → 交付视频。

根据配置文件中的 engine 字段自动路由到对应引擎：
  - engine=hyperframes: HyperFrames HTML+GSAP 渲染流水线
  - engine=openmontage: OpenMontage Agent-Driven 视频制作流水线

HyperFrames 流水线步骤：
  preflight → tts → timeline → preview → render → verify → visual_check → postprocess
  → delivery → completion_report

OpenMontage 流水线步骤（按 pipeline 类型不同）：
  animated-explainer: preflight → parse_input → generate_script → plan_scenes → generate_assets → compose → publish
  clip-factory:       preflight → analyze_source → select_clips → extract_clips → enhance → compose → publish
  podcast-repurpose:  preflight → transcribe_audio → plan_segments → generate_visuals → compose → publish

用法：
  # 统一入口（推荐）：SDL → 编译 → 全量流水线 → 交付
  python pipeline_runner.py --sdl project.yaml

  # 传统入口：已有 HTML+Config 时直接使用
  python pipeline_runner.py --config hotel_pw_enhance.json
  python pipeline_runner.py --config hotel_pw_enhance.json --quick-fix
  python pipeline_runner.py --config openmontage_demo.json --engine openmontage
  python pipeline_runner.py --config hotel_pw_enhance.json --resume
  python pipeline_runner.py --config hotel_pw_enhance.json --status
"""

import argparse
import atexit
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import io
from datetime import datetime
from typing import Any, Dict
from pathlib import Path
from _gsap_time_utils import parse_scene_map
from pipeline_state_fingerprint import compute_inputs_fingerprint
from _script_env import (ROOT, VENV_PYTHON, DELIVERY_COMMIT_MARKER,
                         DELIVERY_PUBLICATION_MARKER, delivery_candidate_path,
                         delivery_notes_candidates,
                         resolve_delivery_names, revision_base_stem,
                         validate_managed_name)
from script_interface import atomic_write_json
from media_qa_gate import inspect_frame_content
import _gate_status as gs
import completion_audit_contract as audit_contract
import delivery_acceptance as acceptance

# 换包装时必须持住旧流对象，换完后还须持住本次造出的新代：旧 TextIOWrapper 一旦
# 引用归零即 finalize（无需 gc.collect），其析构会关掉共享的底层 buffer，宿主进程
# （import 本模块的测试/工具）之后任何打印都报 "I/O operation on closed file"。
# 只持旧不足以防住自造新代——它没有别的持有者，下个重绑点一顶掉它即引用归零。
# CLI 独立运行时这两个引用无副作用。用例105 锁定。
_std_streams_prev = (sys.stdout, sys.stderr)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace')
_std_streams_kept = (sys.stdout, sys.stderr)


SCRIPTS = ROOT / "程序文件" / "脚本"
# visual_boundary 报告落点由调用方声明（--report-out），合并端复用同一变量。
# 旧实现是两条独立推导——写端按"被测视频的父目录"、读端按 temp，二者仅在 render_raw
# 恰好住在 temp 时相等；--video 是公开 CLI 入口，一旦指向交付槽位复检，报告便落进
# 成果目录且合并端静默扑空＝门禁证据凭空消失（2026-09-21 收口，同 A06
# "登记面＝真实读取路径"族）。
VISUAL_REPORT_NAME = "visual_boundary_report.json"
CONFIG_DIR = ROOT / "程序文件" / "配置" / "config"
HTML_BASE = ROOT / "程序文件" / "源码" / "hyperframes"
OUTPUT_DIR = ROOT / "成果文件" / "视频"
# 交付登记表（git 追踪）：mp4 成片按资产策略不入 git，"已交付"若只能从 temp 里的
# 完工报告反推，则 temp 归档/清理后判据即失效，且交付清单在任何地方都不可核。
# 本文件是交付态的权威登记，由 step_completion_report 成功后写入。
DELIVERY_REGISTRY = ROOT / "成果文件" / "交付登记.json"
TEMP_BASE = ROOT / "过程产物" / "临时产物"
# 增量渲染（scene_patch_render.py）的两个数据面：基线指纹 sidecar 与裁定留痕。
# 名称必须与 scene_patch_render.SIDECAR_NAME / VERDICT_NAME 一致。
SCENE_PATCH_SIDECAR = "scene_fingerprints.json"
SCENE_PATCH_VERDICT = "scene_patch_verdict.json"
SCENE_PATCH_EXIT_FALLBACK = 3
# P0 整改（2026-08-04 prefab 复盘）：子进程输出统一落盘——透明度是复盘得出的
# 第一教训（当时 postprocess 失败无任何日志，排障只能靠状态文件反推）。
LOG_DIR = ROOT / "过程产物" / "日志"

# Step definitions with ordering
STEPS = [
    ("preflight", "静态预检"),
    ("tts", "TTS 预生成"),
    ("timeline", "时间轴调整"),
    ("preview", "瞬时预览（场景缩略图+动画密度）"),
    ("render", "HyperFrames 渲染"),
    ("verify", "渲染后时长验证"),
    ("visual_check", "视觉边界检测"),
    ("postprocess", "音频/字幕后处理"),
    ("delivery", "交付验收与清理审计"),
    ("completion_report", "完工报告"),
]

# Hard gate: which steps MUST have passed before a given step can execute.
# This is the enforcement layer — bypass is not allowed unless --force is set.
# 
# P0-06 整改：完整依赖链确保不遗漏关键校验
# - render 必须依赖 tts（确保有音频产物）
# - render 必须依赖 timeline（确保时间轴已调整）
# - postprocess 必须依赖 visual_check（确保画面边界检查通过）
# - delivery/completion_report 新增（最终交付关卡）
HARD_GATES = {
    "tts":         ["preflight"],                      # TTS 需要场景定义检查通过
    "timeline":    ["tts"],                            # 时间轴调整依赖 TTS 产物存在
    "preview":     ["timeline"],                       # 预览依赖时间轴
    "render":      ["preflight", "tts", "timeline", "preview"],  # 渲染完整依赖链
    "verify":      ["render"],                         # 验证依赖渲染
    "visual_check": ["render"],                        # 视觉检查依赖渲染
    "postprocess": ["verify", "visual_check"],         # 后处理依赖两项检查
    "delivery":    ["postprocess"],                    # 交付依赖后处理完成
    "completion_report": ["delivery"],                 # 完工报告依赖交付完成
}

STEP_NAMES = [s[0] for s in STEPS]

# 指纹登记项中由流水线自己写盘的运行时产物：路径写错即永久空转（见 _fingerprint）。
# 与源文件（narration.json 等）区分——后者按项目形态可缺，缺失属正常。
# timeline_manifest 于 2026-10-16 审计批加入：它由 timeline 步的 enhance 真身写盘
# （_build_timeline_manifest），postprocess 步 step5 又按名读取；实测全仓 49 个 temp
# 中 12 个缺该文件，缺时指纹退化为常量 notfound: 而静默——点名面原先只认两枚名字，
# 新增登记项不会被看见，正与"登记面与生效路径须互相可见"的既有判据相反。
# _compiled_scenes.json 刻意不入本集合：它由编译器按项目形态产出，手写 HTML 项目
# 结构上没有该文件，纳入点名面即给 68 个项目制造长期噪声。
_RUNTIME_ARTIFACT_INPUTS = frozenset({"tts_manifest", "render_raw", "timeline_manifest"})

# 结构化错误码：mark_failed 的 error_code 取值集合。
# 语义分类固定，供完工报告/排障工具按码路由，避免解析自由文本 error。
GATE_BLOCKED = "GATE_BLOCKED"            # 硬门禁拦截（前置步骤未通过）
SUBPROCESS_FAILED = "SUBPROCESS_FAILED"  # 子进程非零退出
OUTPUT_MISSING = "OUTPUT_MISSING"        # 产物文件缺失/为空
VERIFY_FAILED = "VERIFY_FAILED"          # 验证/质检类失败
QUICKFIX_BLOCKED = "QUICKFIX_BLOCKED"    # quick-fix 产物交付拦截
PAUSE_GATE_FAILED = "PAUSE_GATE_FAILED"  # 句内停顿四态裁定 FAIL／UNTESTED 未放行
UNKNOWN = "UNKNOWN"                      # 未分类失败


def _next_revision_name(stem):
    """已交付成片被拦截时的推荐修订名（后缀感知递增）。

    旧实现无条件追加 _修订01：对已叫 X_修订01 的成片建议出 X_修订01_修订01。
    新名 = 末尾 _修订NN 的 NN+1（两位数补零）；无该后缀则 _修订01。
    """
    m = re.search(r"_修订(\d+)$", stem)
    if m:
        return f"{stem[: -len(m.group(0))]}_修订{int(m.group(1)) + 1:02d}"
    return f"{stem}_修订01"


def _format_notes_base_refusal(notes, base_notes):
    """修订轮「同层只有基础名说明」时的写入侧拒绝文案（唯一生成点）。

    读取侧（审计第 6 维）接受基础名候选——它答的是"这一版有没有留痕"；写入侧必须
    精确，因为把本版实测写进另一版文档是不可逆的事实污染，且改完看不出发生过
    （2026-10-26 实证：修订06 的 asr_forced 12/12 落进了描述初版 10 场的说明里）。
    两条合法路径都点名，不代创建、不改名。
    """
    return (f"同层仅有基础名 {Path(base_notes).name}，本版说明须为 {Path(notes).name}；"
            "未写入任何文件。创建或改名成本版说明后单跑 "
            "pipeline_runner.py --step completion_report 即可补写该节（零重渲）")


def _coerce_bool(value, default=True):
    """配置布尔的安全解析：JSON 布尔直接用；字符串 "false"/"0"/"no" 视为 False。

    防御 bool("false") is True 的经典陷阱（手写配置可能把布尔写成字符串）。
    """
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() not in ("false", "0", "no", "off", "")
    return bool(value)


def _cache_age_str(completed_iso):
    """缓存年龄展示：ISO 时间 → '(12.3h ago)'；解析失败/缺失 → '(? ago)'，绝不抛异常。"""
    try:
        done = datetime.fromisoformat(completed_iso)
        hours = (datetime.now() - done).total_seconds() / 3600.0
        return f"({hours:.1f}h ago)"
    except (TypeError, ValueError):
        return "(? ago)"


def _render_content_status(render_raw):
    """返回 render_raw 的四态内容检查结果，抽帧故障不得被缓存掩盖。"""
    try:
        return inspect_frame_content(str(render_raw))
    except Exception as exc:
        return gs.UNTESTED, f"Frame-content check: UNTESTED — {exc}"


class _RenderProgressWatcher:
    """render 阶段旁路进度观察者（P2 优化项3）。

    daemon 线程每 10s 轮询进度并打印心跳。纯只读旁路：任何内部异常静默停止轮询，
    绝不向外抛出、绝不影响渲染子进程与 step_render 返回值。整体可移除。

    进度源降级链（2026-09-25 结构化加固，单一权威源＝渲染子进程自己的 stdout）：
      ① stdout 进度条 'NN%  Capturing frame X/Y' / trace framesCompleted
      ② work-*/captured-frames 帧计数（旧版 HyperFrames 落盘布局）
      ③ render_raw.mp4 文件大小
      ④ 0（"什么都没发生"本身即进度信号）
    只统计本次渲染启动后有更新的目录/文件（mtime 门槛），避免旧渲染残留误报。

    教训（WorkBuddy 竖屏 hotel-partition-promo，2026-09-25）：screenshot 模式下
    HyperFrames 把帧写进事务目录（.render_raw.hf-transaction-*）、encode 完成后才
    原子落盘 render_raw.mp4，于是 ②③ 两条文件系统腿同时失明 → 进度恒 0 → 退化成
    纯耗时模式 → capture 明明已跑到 2760/2760 帧（stdout 进度条 70%）仍在 grace
    360s 被误杀（日志 hotel-partition-promo_resume_render_20260925_155733.log:1186）。
    ① 消费 stdout 后，进度条与 framesCompleted 在 dev 与 WorkBuddy 两个 HyperFrames
    版本上都稳定推进（实测两版 bar 映射逐字一致），看门狗不再依赖落盘布局。
    """

    POLL_INTERVAL = 10  # 秒
    # stdout 进度条百分比 → 阶段映射（dev 与 WorkBuddy 两个 HyperFrames 版本实测一致）：
    # capture 25→70%、Encoding video 75%、Assembling 90%、Render complete 100%。
    # ≥75% 即 capture 已完成、进入有界收尾（实测 2760 帧 encode 17.4s + assemble 0.3s）。
    POST_CAPTURE_PCT = 75
    # 站立放行后的绝对墙钟上限的 documented 默认值（权威值在 render_rules.json，
    # 读不到才用它——上限缺失会让"100% 之后不退出"变成无限等待，不得静默旁路）。
    POST_CAPTURE_TIMEOUT_DEFAULT = 900
    _CAPTURE_FRAME_RE = re.compile(r"Capturing frame\s+(\d+)\s*/\s*(\d+)")
    _TRACE_FRAMES_RE = re.compile(r'"framesCompleted"\s*:\s*(\d+)')
    _BAR_PCT_RE = re.compile(r"(\d{1,3})\s*%")
    _BAR_BLOCK_CHARS = "\u2588\u2591"  # █ ░ —— 进度条独有，避免误匹配其它含 % 的行

    def __init__(self, watch_dirs, render_raw, total_frames=0, watchdog=None):
        self.watch_dirs = [Path(d) for d in watch_dirs]
        self.render_raw = Path(render_raw)
        self.total_frames = total_frames  # <=0 表示时长未知，不显示百分比
        # 卡死看门狗（prefab 复盘决策二，2026-08-07）：阈值来自
        # config/quality/render_rules.json，见 _load_render_rules()。
        self.watchdog = watchdog or {}
        self.stalled = False      # 看门狗判定卡死并杀进程树后置位
        self._proc = None         # attach_process() 注入的渲染子进程
        self._last_progress_val = None
        self._last_progress_ts = time.time()
        self._stop_event = threading.Event()
        self._thread = None
        self._start_time = time.time()
        # stdout 进度（主线程 observe_stdout 写、看门狗线程读；单属性绑定 GIL 原子，
        # 与既有跨线程读 self._proc 同风格，不另加锁）。None=尚未见到任何进度条。
        self._stdout_progress = None  # (pct:int, frames:int) 单调非减
        self._stood_down = False      # capture 完成后看门狗站立放行（见 _check_watchdog）
        self._stood_down_at = None    # 站立放行时刻，绝对上限的时基
        self._stood_down_pct = 0      # 站立放行时的 stdout 百分比（诊断行用）
        # 收尾超时（站立放行后子进程仍不退出）：与 stalled 分开置位，因为两者对
        # "产物能否保留"的裁定相反——stalled 是 capture 未完成即空转（产物不可信），
        # deadline 是 capture 已完成后的收尾不退出（产物可能完整，见 step_render）。
        self.deadline_exceeded = False
        self.post_capture_tail_seconds = None   # 命中时实测的收尾静默秒数（留痕用）
        self.post_capture_limit_seconds = None  # 实际生效的上限值（权威源在配置文件）

    def attach_process(self, proc):
        """_run 的 Popen 成功后调用：看门狗需要进程句柄才能在卡死时杀进程树。"""
        self._proc = proc

    def observe_stdout(self, line):
        """消费渲染子进程的一行 stdout，提取版本无关的权威进度（_run 行循环内调用）。

        HyperFrames 两个版本都打印 'NN%  Capturing frame X/Y' 进度条；较新版本另在
        [Render:trace] JSON 里带 framesCompleted。任一推进即抬高单调进度，使看门狗
        不再依赖 work-*/captured-frames 落盘布局（screenshot+事务目录会让其失明）。
        纯只读旁路：解析异常一律吞掉，绝不干扰渲染子进程。"""
        try:
            frames = None
            m = self._CAPTURE_FRAME_RE.search(line)
            if m:
                frames = int(m.group(1))
            else:
                m = self._TRACE_FRAMES_RE.search(line)
                if m:
                    frames = int(m.group(1))
            pct = None
            # 百分比只认进度条行（含 █/░ 块字符），避免误匹配 coverage 等其它含 % 的行
            if any(c in line for c in self._BAR_BLOCK_CHARS):
                m = self._BAR_PCT_RE.search(line)
                if m:
                    pct = int(m.group(1))
            if pct is None and frames is None:
                return
            cur_pct, cur_frames = self._stdout_progress or (0, 0)
            new = (max(cur_pct, pct or 0), max(cur_frames, frames or 0))
            if new != (cur_pct, cur_frames):
                self._stdout_progress = new
        except Exception:
            pass  # 观察者故障绝不干扰渲染

    def start(self):
        self._start_time = time.time()
        self._last_progress_ts = time.time()
        self._thread = threading.Thread(
            target=self._loop, name="render-progress-watcher", daemon=True)
        self._thread.start()

    def stop(self, timeout=15):
        self._stop_event.set()
        if self._thread is not None:
            self._thread.join(timeout=timeout)

    def _loop(self):
        try:
            while not self._stop_event.wait(self.POLL_INTERVAL):
                self._report()
        except Exception:
            pass  # 静默停止：观察者故障绝不干扰渲染

    def _elapsed_str(self):
        secs = int(time.time() - self._start_time)
        return f"{secs // 60}m{secs % 60:02d}s"

    def _count_frames(self):
        """返回本次渲染活跃 work 目录的帧数；找不到返回 None。"""
        best = None
        for root in self.watch_dirs:
            if not root.is_dir():
                continue
            for cap in root.glob("work-*/captured-frames"):
                if cap.stat().st_mtime < self._start_time:
                    continue  # 旧渲染残留目录，跳过
                n = sum(1 for _ in cap.glob("frame_*.jpg"))
                if best is None or cap.stat().st_mtime > best[0]:
                    best = (cap.stat().st_mtime, n)
        return None if best is None else best[1]

    def _progress_value(self):
        """看门狗进度度量（单调非减）：stdout 进度 → 帧数 → render_raw 大小降级链。
        全部皆无时返回 0——"什么都没发生"本身就是进度（prefab 渲染 #1
        卡 0 帧 12 分钟正是这种形态）。

        stdout 腿优先：复合量 pct*1e7+frames 让百分比跨阶段推进（capture 25→70、
        encode 75、assemble 90、complete 100）且帧计数在 capture 阶段内提供细粒度推进，
        任一前进即视为有进度——这条腿与文件系统布局无关，是 screenshot/事务目录模式下
        唯一不会失明的信号（旧实现只有文件系统两腿，该模式下同时失明致误杀）。"""
        sp = self._stdout_progress
        if sp is not None:
            return sp[0] * 10_000_000 + sp[1]
        frames = self._count_frames()
        if frames is not None:
            return frames
        if (self.render_raw.exists()
                and self.render_raw.stat().st_mtime >= self._start_time):
            return self.render_raw.stat().st_size
        return 0

    def _kill_process_tree(self, pid):
        """杀渲染进程树。独立方法便于回归测试替换。"""
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)],
                               capture_output=True, timeout=30)
            else:
                os.kill(pid, 9)
        except Exception as e:
            print(f"  [WATCHDOG] kill failed: {e}", flush=True)

    def _check_watchdog(self):
        """卡死判定：进度连续 stall_seconds 零增长且总耗时已过 grace_seconds
        → 判定卡死，杀进程树 fail-fast。教训：prefab-agent-launch 渲染 #1
        卡 0%（0/5305 帧）12 分钟无任何诊断，只能干等崩溃。

        后捕获站立放行（2026-09-25）：stdout 进度条一旦到 'Encoding video'(≥75%)，
        说明历史上唯一会卡死的 capture 阶段（prefab #1：0/5305 帧）已完整跑完，
        其后 encode/assemble 是有界收尾（实测 2760 帧 encode 17.4s + assemble 0.3s）
        且 HyperFrames 不再打印增量进度——此时按"进度恒 0"杀进程只会丢弃一个已捕获
        完成的渲染。残留取舍（2026-10-02 更正）：真正的 encode 卡死不再由"零进度"这条
        腿拦截，改由站立放行后的绝对上限 post_capture_timeout_seconds 兜底——渲染命令
        自带的 --protocol-timeout 是渲染器内部协议超时，管不到"渲染器已打印 100% 之后
        进程自身不退出"这一段（外部副本实测静默 311s）；capture 卡死（看门狗设立初衷）
        不受影响，因其百分比恒 ≤70%、永不触发站立放行。"""
        wd = self.watchdog
        if not wd.get("enabled") or self.stalled or self._proc is None:
            return
        now = time.time()
        sp = self._stdout_progress
        if sp is not None and sp[0] >= self.POST_CAPTURE_PCT:
            if not self._stood_down:
                self._stood_down = True
                self._stood_down_at = now
                self._stood_down_pct = sp[0]
                print(f"\n  [WATCHDOG] Capture complete ({sp[0]}%); standing down for "
                      f"bounded encode/assemble phase (no incremental stdout).", flush=True)
            self._check_post_capture_deadline(now, wd)
            return
        val = self._progress_value()
        if val != self._last_progress_val:
            self._last_progress_val = val
            self._last_progress_ts = now
        stall = now - self._last_progress_ts
        total = now - self._start_time
        if stall >= wd.get("stall_seconds", 300) and total >= wd.get("grace_seconds", 360):
            self.stalled = True
            print(f"\n  [WATCHDOG] Render stalled: zero progress for {int(stall)}s "
                  f"(elapsed {self._elapsed_str()}) — killing render process tree "
                  f"(fail-fast). Thresholds: render_rules.json", flush=True)
            try:
                pid = self._proc.pid
            except Exception:
                pid = None
            if pid:
                self._kill_process_tree(pid)

    def _check_post_capture_deadline(self, now, wd):
        """站立放行后的绝对墙钟上限（时基＝站立放行那一刻，与视频时长无关）。

        站立放行把"零进度"这条腿关掉，于是收尾阶段没有任何裁定：子进程若在打印
        100% Render complete 之后不退出，流水线就无限等待。实测该形态真实发生
        （外部 WorkBuddy 副本 build-expert-promo，2026-10-01）：render_raw.mp4 于
        22:41:20 完整落盘（ffprobe 84.72s），子进程静默 311s 后才以 exit 1 结束。
        命中上限即杀进程树并置 deadline_exceeded——**不在此处裁定产物**，交由
        step_render 用既有内容门禁与时长一致性判据决定保留还是失败，避免把
        09-25 修掉的"误杀已完成渲染"以另一形态引回来。"""
        if self.deadline_exceeded or self._stood_down_at is None:
            return
        limit = wd.get("post_capture_timeout_seconds", self.POST_CAPTURE_TIMEOUT_DEFAULT)
        tail = now - self._stood_down_at
        if tail < limit:
            return
        self.deadline_exceeded = True
        self.post_capture_tail_seconds = round(tail, 1)
        self.post_capture_limit_seconds = limit
        print(f"\n  [WATCHDOG] Post-capture deadline exceeded: {int(tail)}s > {int(limit)}s "
              f"since capture completed (stdout {self._stood_down_pct}%) — killing render "
              f"process tree; render_raw completeness decides the verdict. "
              f"Threshold: render_rules.json watchdog.post_capture_timeout_seconds",
              flush=True)
        try:
            pid = self._proc.pid
        except Exception:
            pid = None
        if pid:
            self._kill_process_tree(pid)

    def _report(self):
        elapsed = self._elapsed_str()
        sp = self._stdout_progress
        frames = self._count_frames()
        if sp is not None and (sp[0] > 0 or sp[1] > 0):
            # stdout 进度条优先：screenshot/事务目录模式下 _count_frames 失明，
            # 但子进程自己的进度条仍在推进，是唯一可显示的真实进度。
            bar_pct, bar_frames = sp
            if bar_frames > 0 and self.total_frames > 0:
                cap_pct = min(100, bar_frames * 100 // self.total_frames)
                print(f"  [RENDER] ~{cap_pct}% ({bar_frames}/{self.total_frames} frames, "
                      f"bar {bar_pct}%, elapsed {elapsed})", flush=True)
            else:
                print(f"  [RENDER] {bar_pct}% (bar), elapsed {elapsed}", flush=True)
        elif frames is not None:
            if self.total_frames > 0:
                pct = min(100, frames * 100 // self.total_frames)
                print(f"  [RENDER] ~{pct}% ({frames}/{self.total_frames} frames, "
                      f"elapsed {elapsed})", flush=True)
            else:
                print(f"  [RENDER] {frames} frames captured, elapsed {elapsed}", flush=True)
        elif (self.render_raw.exists()
              and self.render_raw.stat().st_mtime >= self._start_time):
            size_mb = self.render_raw.stat().st_size / 1024 / 1024
            print(f"  [RENDER] elapsed {elapsed} (render_raw.mp4: {size_mb:.1f}MB)", flush=True)
        else:
            print(f"  [RENDER] elapsed {elapsed}", flush=True)
        self._check_watchdog()


def compile_sdl(sdl_path):
    """Compile SDL(YAML) to HTML+config via scene_compiler.

    Returns (config_path: Path, html_project: str) or None on failure.
    """
    try:
        import yaml
    except ImportError:
        print("ERROR: PyYAML not installed. Run: pip install pyyaml")
        return None

    from scene_compiler import compile_sdl as _compile

    with open(sdl_path, 'r', encoding='utf-8') as f:
        sdl_data = yaml.safe_load(f)

    name = sdl_data.get('video', {}).get('name', 'untitled')
    output_dir = HTML_BASE / name

    result = _compile(sdl_data, output_dir)
    if result is None:
        print(f"ERROR: SDL compilation failed: {sdl_path}")
        return None

    html_path, config_path = result
    html_project = output_dir.name
    print(f"\n=== SDL Compiled: {html_project} ===\n")
    return config_path, html_project


class PipelineState:
    """Track pipeline execution state in a JSON file."""

    def __init__(self, state_path):
        self.path = Path(state_path)
        self.data = self._load()

    @staticmethod
    def _atomic_write(path, payload):
        """状态/登记表落盘：临时文件 + os.replace（实现见 script_interface.atomic_write_json）。

        原地 `open(path,'w')` 先截断再写，异常/断电时留下半截文件；交付登记表若被
        截断，读侧会把损坏读成空表，交付物保护门禁静默 fail-open（A10，2026-09-19）。
        """
        atomic_write_json(path, payload)

    def _load(self):
        if self.path.exists():
            try:
                with open(self.path, 'r', encoding='utf-8') as f:
                    return json.load(f)
            except (json.JSONDecodeError, ValueError) as e:
                # Corrupted state file — attempt recovery by extracting
                # the last valid JSON object (multiple writes may have concatenated)
                print(f"  WARNING: State file corrupted ({e}), attempting recovery...")
                raw = self.path.read_text(encoding='utf-8')
                # Split on "}\n{" boundary and try the last segment
                parts = raw.rsplit('}\n{', 1)
                if len(parts) == 2:
                    candidate = '{' + parts[1]
                    try:
                        data = json.loads(candidate)
                        print(f"  RECOVERED: Using last valid state segment")
                        return data
                    except json.JSONDecodeError:
                        pass
                # If recovery fails, start fresh
                print(f"  RECOVERY FAILED: Starting with fresh state")
                return {"steps": {}, "last_run": None}
        # P0（2026-07-29）：状态文件缺失不再完全静默——显式提示从零开始，
        # 避免"看似有历史、实际无状态"的误判（某项目逃逸教训）。
        print(f"  [STATE] No pipeline state file: {self.path} — starting fresh (all steps will run)")
        return {"steps": {}, "last_run": None}

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._atomic_write(self.path, self.data)

    def mark_started(self, step):
        self.data["steps"][step] = {
            "status": "running",
            "started": datetime.now().isoformat(),
            "completed": None,
            "error": None,
        }
        self.data["last_run"] = datetime.now().isoformat()
        self.save()

    def mark_completed(self, step, input_fingerprint=None):
        self.data["steps"][step]["status"] = "passed"
        self.data["steps"][step]["completed"] = datetime.now().isoformat()
        # 缓存中毒防御：记录完成时刻的输入指纹，跳步判定必须凭指纹兑现。
        # 无指纹的旧状态（历史格式）一律不予信任。
        if input_fingerprint:
            self.data["steps"][step]["input_fingerprint"] = input_fingerprint
        self.save()

    def mark_failed(self, step, error="", error_code=None, extra=None):
        self.data["steps"][step]["status"] = "failed"
        self.data["steps"][step]["error"] = error[:200]
        # 结构化错误码：未指定时归为 UNKNOWN；旧 state 缺此字段的读取方均用 .get 兼容
        self.data["steps"][step]["error_code"] = error_code or UNKNOWN
        # P0 整改（2026-08-04 prefab 复盘）：透传附加诊断字段（如 log_path），
        # 完工报告会将其显示在 issues 中，用户不再面对"黑盒失败"。
        if extra:
            for k, v in extra.items():
                self.data["steps"][step][k] = v
        self.save()

    def mark_skipped(self, step, reason=""):
        self.data["steps"][step] = {
            "status": "skipped",
            "started": None,
            "completed": None,
            "error": None,
            "reason": reason,
        }
        self.save()

    def set_verification(self, key, data):
        """记录某项验证/质检的结构化结果（供完工报告追溯）。

        单一权威源：验证明细由对应脚本落盘、此处只做合并，state 是唯一读出口。
        """
        self.data.setdefault("verifications", {})[key] = data
        self.save()

    def expect_verification(self, key):
        """登记"本轮该检查点已执行、必须留下证据"。

        与 set_verification 刻意分写：前者出自执行位点，后者只在证据真读回来时才有，
        两者的差集＝"门禁跑了但证据凭空消失"。
        """
        pending = self.data.setdefault("verifications_expected", [])
        if key not in pending:
            pending.append(key)
            self.save()

    def reset(self, reason=""):
        """清空全部步骤状态（--fresh 真实重跑入口）。

        `render_metrics` 是唯一跨 reset 保留的顶层节：它是累计渲染成本台账，
        预算门禁（`render_budget.max_full_renders`）以 `full_render_attempts` 为
        计数源。旧实现把 self.data 整表换成 4 键新 dict，等于 --fresh 顺带清账——
        "fresh → 重渲 → fresh → 重渲"可无限绕开门禁，而 --fresh 恰是被推荐给
        "怀疑状态不可信"一方的恢复路径（A10，2026-09-19）。其余顶层节
        （verifications/verifications_expected/duration_budget_check/duration_check/
        scene_patch/render_env_check/skill_version/…）属上一轮
        运行的证据，全量重置后即为陈旧，随步骤状态一并作废。
        """
        ledger = self.data.get("render_metrics")
        self.data = {"steps": {}, "last_run": None, "reset_reason": reason,
                     "reset_at": datetime.now().isoformat()}
        if isinstance(ledger, dict) and ledger:
            self.data["render_metrics"] = ledger
            print(f"  [STATE] Ledger carried across reset: full_render_attempts="
                  f"{ledger.get('full_render_attempts', 0)}, "
                  f"total={ledger.get('full_render_total_seconds', 0)}s "
                  f"(render budget keeps counting through --fresh)")
        self.save()

    def is_passed(self, step):
        return self.data.get("steps", {}).get(step, {}).get("status") == "passed"

    def last_failed_step(self):
        for name, info in reversed(list(self.data.get("steps", {}).items())):
            if info.get("status") == "failed":
                return name
        return None

    def print_status(self):
        print("=" * 60)
        print("PIPELINE STATE")
        print("=" * 60)
        if self.data.get("last_run"):
            print(f"  Last run: {self.data['last_run']}")
        print()
        for step_name, step_label in STEPS:
            info = self.data.get("steps", {}).get(step_name, {})
            status = info.get("status", "pending")
            icons = {"passed": "+", "failed": "X", "running": ">", "skipped": "-"}
            icon = icons.get(status, " ")
            line = f"  [{icon}] {step_label}"
            if status == "failed" and info.get("error"):
                line += f"  -- {info['error'][:60]}"
            elif status == "passed" and info.get("completed"):
                line += f"  ({info['completed'][:19]})"
            elif status == "skipped" and info.get("reason"):
                line += f"  ({info['reason']})"
            print(line)
        print()


def _load_audio_sync_rules():
    """Load config/quality/audio_sync_rules.json with default fallback.

    Consumed by step_timeline (shrink defaults) and step7_validate in
    enhance_video_audio.py. Never fails the pipeline on read errors —
    falls back to hard-coded defaults documented in AGENTS.md.
    """
    rules_path = CONFIG_DIR / "quality" / "audio_sync_rules.json"
    defaults = {
        "dead_air": {"max_seconds_per_scene": 3.0, "fail_on_violation": True},
        # 回退值必须与 audio_sync_rules.json 的 documented 值一致（1.5s）。
        # prefab 复盘：此处曾回退 1.0s，与权威配置分叉造成时间轴三连漂移。
        "shrink": {"enabled_by_default": True, "shrink_margin_seconds": 1.5},
        "duration_consistency": {"max_diff_seconds": 1.0},
    }
    if not rules_path.exists():
        return defaults
    try:
        with open(rules_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        for k, v in loaded.items():
            if not k.startswith("$"):
                defaults[k] = v
        return defaults
    except (json.JSONDecodeError, OSError):
        return defaults


def _load_delivery_gate_rules():
    """Load config/quality/delivery_gate_rules.json with default fallback.

    Consumed by PipelineRunner._fresh_guard (--fresh 受限阈值)。读取失败回退
    documented 默认值，绝不让门禁静默旁路。
    """
    rules_path = CONFIG_DIR / "quality" / "delivery_gate_rules.json"
    defaults = {
        "fresh_guard": {"confirm_required_min_duration_seconds": 300},
    }
    if not rules_path.exists():
        return defaults
    try:
        with open(rules_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        for k, v in loaded.items():
            if not k.startswith("$"):
                defaults[k] = v
        return defaults
    except (json.JSONDecodeError, OSError):
        return defaults


def _load_render_rules():
    """Load config/quality/render_rules.json with default fallback.

    Consumed by step_render (渲染卡死看门狗，prefab 复盘决策二)。读取失败
    回退 documented 默认值，绝不让看门狗静默旁路。
    """
    rules_path = CONFIG_DIR / "quality" / "render_rules.json"
    defaults = {
        "watchdog": {"enabled": True, "grace_seconds": 360, "stall_seconds": 300,
                     "post_capture_timeout_seconds": 900},
        "render_budget": {"max_full_renders": 3, "enforcement": "soft"},
    }
    if not rules_path.exists():
        return defaults
    try:
        with open(rules_path, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        for k, v in loaded.items():
            if not k.startswith("$"):
                defaults[k] = v
        return defaults
    except (json.JSONDecodeError, OSError):
        return defaults


class PipelineLock:
    """同项目并发运行守卫（2026-10-02）：一个 temp 目录同一时刻只有一个写者。

    存在理由（外部 WorkBuddy 副本 build-expert-promo，2026-10-01 实证）：两个流水线
    进程共享同一 state 文件时，A10 的原子写只保证"单文件不半截"，不保证跨进程一致——
    后写者整表覆盖，交付后读回来的 started/completed 会来自两个进程，"N 步全过"这种
    读数因此不可复核（实证：verify 只活了 206ms 却与 render/visual_check 挤在同一 17ms
    内完成；render 记 passed 而其子进程日志尾行 exit_code: 1）。

    心跳而非 pid 存活探测：pid 复用会把死锁读成活锁，而 Windows 上 `os.kill(pid, 0)`
    会真的终止对方进程。心跳超期即视为可接管，"活着但卡住"则因心跳仍新被按并发拦下——
    两种形态各得其所，且不需要任何平台相关的进程探测。
    """

    NAME = ".pipeline_runner.lock"
    DEFAULT_INTERVAL = 10.0
    DEFAULT_STALE = 90.0

    def __init__(self, temp_dir, rules=None, config_name="", step_provider=None, pid=None):
        rules = rules or {}
        self.path = Path(temp_dir) / self.NAME
        self.temp_dir = Path(temp_dir)
        cfg = rules.get("state_lock", {}) if isinstance(rules, dict) else {}
        self.interval = float(cfg.get("heartbeat_interval_seconds", self.DEFAULT_INTERVAL))
        self.stale_after = float(cfg.get("stale_after_seconds", self.DEFAULT_STALE))
        self.config_name = config_name
        self._step_provider = step_provider or (lambda: None)
        # 可注入 pid：同进程内造不出"另一个持有者"，回归夹具需要这个缝
        # （与 _kill_process_tree 独立成方法以便替换是同源的取舍）。
        self.pid = int(pid) if pid is not None else os.getpid()
        self.started_at = datetime.now().isoformat(timespec="seconds")
        self._stop = threading.Event()
        self._thread = None

    def _write(self, step=None):
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        atomic_write_json(self.path, {
            "pid": self.pid,
            "config": self.config_name,
            "started_at": self.started_at,
            "heartbeat_at": datetime.now().isoformat(timespec="seconds"),
            "step": step if step is not None else self._step_provider(),
        })

    def holder(self):
        """当前占锁者的心跳信息；无锁/读不回（不存在、半截、缺字段）一律返回 None。

        读不回＝无从裁定对方是否还活着＝按无锁处理（宁可让合法运行起来，也不让一个
        解析不了的锁把项目永久锁死）。
        """
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict) or not data.get("pid") or not data.get("heartbeat_at"):
            return None
        return data

    def _age(self, holder):
        try:
            return (datetime.now()
                    - datetime.fromisoformat(holder["heartbeat_at"])).total_seconds()
        except (TypeError, ValueError):
            return None

    def acquire(self, take_over=False):
        """→ (ok, holder)。ok=False 时 holder 为占锁者信息，调用方须原样点名。"""
        held = self.holder()
        if held and held.get("pid") != self.pid:
            age = self._age(held)
            if age is not None and age < self.stale_after:
                if not take_over:
                    return False, held
                print(f"  [LOCK] --take-over-lock 显式接管：原持有者 pid={held.get('pid')} "
                      f"step={held.get('step')} 心跳距今 {age:.0f}s（<{self.stale_after:.0f}s）"
                      f"仍在新心跳窗口内——两个进程会互相覆盖同一 state 文件，"
                      f"其步时间戳不再构成可复核证据")
            else:
                why = "心跳时间不可解析" if age is None else f"心跳已超期 {age:.0f}s"
                print(f"  [LOCK] 接管陈旧锁：pid={held.get('pid')} {why}"
                      f"（原持有者已终止，非并发运行）")
        self._write()
        self._thread = threading.Thread(target=self._beat, name="pipeline-lock-heartbeat",
                                        daemon=True)
        self._thread.start()
        return True, held

    def _beat(self):
        # 观察者纪律：心跳故障绝不改变流水线裁定——宁可有界陈旧后由下一个运行接管，
        # 也不因写锁失败把一次正常交付判死。但瞬态写失败（Windows 读者竞争）不得
        # 一次即永久停跳：那会让守卫在 stale_after 后静默失效，正是它要防的形态。
        misses = 0
        while not self._stop.wait(self.interval):
            try:
                self._write()
                misses = 0
            except Exception:
                misses += 1
                if misses >= 5:
                    print("  [LOCK] 心跳连续 5 次写失败，停止续写"
                          "（锁将在超期后由下一个运行接管）")
                    return

    def release(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=self.interval + 5)
            self._thread = None
        held = self.holder()
        if held and held.get("pid") == self.pid:
            try:
                self.path.unlink()
            except OSError:
                pass


class PipelineRunner:
    # 放行/模式开关的**类级默认值**：本仓回归套件里有若干用例以 `PipelineRunner.__new__` ＋
    # 手工挂属性构造部分实例（夹具不想吃 __init__ 的 config 解析与目录副作用），因此任何
    # "步骤方法读实例属性"都可能在那些实例上 AttributeError。2026-10-09 云端 gate 首跑即此形态：
    # 新接入的副本门禁在 FAIL 分支读 self.accept_render_env，槽位用例（用例62）的夹具没这个属性，
    # 崩在别人的用例里（本机因渲染器＝钉住版走 PASS 分支而看不见）。默认值放类上＝"没显式放行
    # 就是没放行"，与 __init__ 的默认一致，不改变任何正式调用路径的行为。
    quick_fix = False
    force = False
    shrink = True
    no_scene_patch = False
    confirm_fresh = False
    accept_over_budget = False
    accept_over_render = False
    accept_media_untested = False

    take_over_lock = False
    accept_render_env = False
    accept_text_fit_untested = False
    accept_bar_overflow_untested = False
    accept_cue_reveal_untested = False
    accept_pause_untested = False
    acceptance_mode = acceptance.DEFAULT_ACCEPTANCE_MODE
    acceptance_status = None
    governance_evidence_dir = None
    business_acceptance_file = None

    def __init__(self, config_path, html_project=None, quick_fix=False, force=False, gate_mode="render", shrink=True, fresh=False, no_scene_patch=False, confirm_fresh=False, accept_over_budget=False, accept_over_render=False, accept_media_untested=False, take_over_lock=False, accept_render_env=False, accept_text_fit_untested=False, accept_bar_overflow_untested=False, accept_cue_reveal_untested=False, accept_pause_untested=False, acceptance_mode=None, governance_evidence_dir=None, business_acceptance_file=None):
        self.config_path = Path(config_path)
        if not self.config_path.is_absolute():
            # Search subdirectories (pipelines/, openmontage/, system/) then root
            resolved = None
            for subdir in ("", "pipelines", "openmontage", "system"):
                candidate = CONFIG_DIR / subdir / self.config_path if subdir else CONFIG_DIR / self.config_path
                if candidate.exists():
                    resolved = candidate
                    break
            self.config_path = resolved or (CONFIG_DIR / self.config_path)

        if not self.config_path.exists():
            print(f"ERROR: Config not found: {self.config_path}")
            sys.exit(1)

        with open(self.config_path, 'r', encoding='utf-8') as f:
            self.config = json.load(f)

        self.acceptance_mode = acceptance.resolve_acceptance_mode(
            acceptance_mode, self.config)
        self.governance_evidence_dir = acceptance.resolve_evidence_path(
            governance_evidence_dir if governance_evidence_dir is not None
            else self.config.get("governance_evidence_dir"),
            ROOT,
        )
        self.business_acceptance_file = acceptance.resolve_evidence_path(
            business_acceptance_file if business_acceptance_file is not None
            else self.config.get("business_acceptance_file"),
            ROOT,
        )

        # Resolve paths from config
        paths = self.config.get("paths", {})
        self.html_project = html_project or paths.get("html_project", "")
        if not self.html_project:
            print("ERROR: html_project not specified (via --html or config paths.html_project)")
            sys.exit(1)
        # 受管目录名校验（2026-10-15 消费者侧根因修复，2026-10-16 回灌）：
        # html_project/temp_subdir 必须是单段目录名——带路径的值会穿透
        # TEMP_BASE/temp_subdir 拼出 过程产物/临时产物/过程产物/临时产物/<项目>/
        # 自我嵌套副本。校验单点住 _script_env.validate_managed_name。
        self.html_project = validate_managed_name(
            self.html_project, "html_project",
            source=f"{self.config_path.name} paths.html_project")
        _temp_sub = validate_managed_name(
            paths.get("temp_subdir"), "temp_subdir",
            source=f"{self.config_path.name} paths.temp_subdir")

        self.source_dir = HTML_BASE / self.html_project
        self.html_path = self.source_dir / "index.html"
        self.temp_dir = TEMP_BASE / (_temp_sub or f"{self.html_project}_audio")
        self.tts_dir = self.temp_dir / "tts_44k"
        self.render_raw = self.temp_dir / "render_raw.mp4"
        self.sidecar_path = self.temp_dir / SCENE_PATCH_SIDECAR
        self.patch_verdict_path = self.temp_dir / SCENE_PATCH_VERDICT

        # 与 _delivery_paths 共用同一推导点：空串/缺失同形态回退，
        # 避免 __init__ 与交付校验各算一次（P0 单源，2026-10-24）。
        video_name, _ = resolve_delivery_names(self.config, self.html_project)
        self.output_file = OUTPUT_DIR / video_name

        # P0 类型体系（2026-07-29）：video_type 声明视频类型；tts_enabled=false
        # 表示纯BGM无旁白路径——tts/timeline 走类型化跳过（typed skip），
        # reason 以 "tts_disabled" 开头写入状态文件，与 quick-fix 跳过可区分。
        # 默认 tts_enabled=true，既有配置行为零变化。
        self.video_type = str(self.config.get("video_type", "") or "")
        self.tts_enabled = _coerce_bool(self.config.get("tts_enabled", True))

        self.state = PipelineState(self.temp_dir / "pipeline_state.json")
        self.quick_fix = quick_fix
        self.force = force
        # 时长预算 soft 超限的显式放行开关（wp 批次复盘 P0，见 _budget_gate_ok）
        self.accept_over_budget = accept_over_budget
        # 渲染成本预算 soft 超限的显式放行开关（2026-08-19，见 _render_budget_gate_ok）
        self.accept_over_render = accept_over_render
        # 成片媒体终检 UNTESTED 的显式放行开关（2026-09-18 A04，见 _final_media_qa）
        self.accept_media_untested = accept_media_untested
        # 同项目并发运行守卫的显式接管开关（2026-10-02，见 PipelineLock.acquire）
        self.take_over_lock = take_over_lock
        # 渲染副本判坏时的显式放行开关（2026-10-09，见 _render_env_gate_ok）
        self.accept_render_env = accept_render_env
        # 预览期"文字塌成竖排"判据 UNTESTED 的显式放行开关（2026-10-12，见 step_preview
        # 与 instant_preview.adjudicate_text_fit）——只覆盖"没测成"，测出塌陷（FAIL）永不可放行
        self.accept_text_fit_untested = accept_text_fit_untested
        # 预览期"底部对齐容器纵向溢出"判据 UNTESTED 的显式放行开关（2026-10-15，见
        # step_preview 与 instant_preview.adjudicate_bar_overflow）——与 text_fit 的开关
        # 各管各的面，不互相越界；测出溢出（FAIL）永不可放行
        self.accept_bar_overflow_untested = accept_bar_overflow_untested
        self.accept_cue_reveal_untested = accept_cue_reveal_untested
        self.accept_pause_untested = accept_pause_untested
        self.lock = None
        self.last_log_path = None      # 最近一次 _run 的落盘日志（_fail 透传用）
        self._log_seq = 0
        self._current_step = None      # run() 循环每步前设置，日志命名用
        # --fresh：验证/验收类运行的规定入口。清空旧状态，所有步骤真实重跑，
        # 但保留 HARD_GATES 门禁（区别于 --force 的门禁绕过语义）。
        # P1 整改（prefab 复盘根因2）：高成本重置需 --confirm-fresh 显式确认。
        if fresh:
            self._fresh_guard(confirm_fresh)
            prev = self.state.data.get("last_run")
            self.state.reset(reason=f"--fresh (previous last_run: {prev})")
            print(f"  [FRESH] Pipeline state reset (previous last_run: {prev or 'none'}) — all steps will truly re-run")
        self.gate_mode = gate_mode  # "render" or "audit"
        # --force 绕过留痕（交付审计维度2数据基础，2026-08-19）：门禁被 --force
        # 绕过属于可审计事实，写入 state 供 generate_completion_report --audit
        # 的 gate_integrity 维度裁定；非 force 运行全链成功完成时清除（见 run() 收尾）。
        if self.force:
            self.state.data["forced_run"] = {
                "at": datetime.now().isoformat(),
                "note": "--force bypassed gate cache/HARD_GATES for this run",
            }
            self.state.save()
        # 增量渲染（2026-09-03 触发权内化）：基线齐备（render_raw + sidecar）即自动
        # 尝试场景级增量渲染，PATCH/FULL 由 scene_patch_render 的白名单分类器裁定，
        # 段渲染/拼接/像素自校验任一失败自动降级全量。verify/visual_check/postprocess
        # 三道门禁照常执行。旧实现为 --scene-patch opt-in：跳过零成本且不留痕，
        # 29 份 pipeline_state 实测 scene_patch_attempts 全为 0——能力在位却零投产。
        # --no-scene-patch 为显式退出通道（怀疑增量路径时使用）。
        self.no_scene_patch = no_scene_patch
        # Audio-sync policy: shrink oversized scene windows so TTS drives
        # the timeline. See AGENTS.md → 渲染纪律 → 音画同步.
        self.audio_sync_rules = _load_audio_sync_rules()
        # 渲染纪律：看门狗阈值权威源（config/quality/render_rules.json）。
        self.render_rules = _load_render_rules()
        shrink_default = self.audio_sync_rules.get("shrink", {}).get("enabled_by_default", True)
        # CLI --no-shrink overrides config default; explicit shrink=True/False wins.
        self.shrink = shrink if shrink is not None else shrink_default

    def _next_log_path(self, desc):
        """本次子进程调用的落盘日志路径：过程产物/日志/{config}_{step}_{序号}_{时刻}.log"""
        self._log_seq = getattr(self, "_log_seq", 0) + 1
        step = getattr(self, "_current_step", None) or "pipeline"
        ts = datetime.now().strftime("%Y%m%d_%H%M%S")
        slug = re.sub(r"[^\w\-.]+", "_", desc)[:30].strip("_") or "cmd"
        return LOG_DIR / f"{self.config_path.stem}_{step}_{self._log_seq:02d}_{slug}_{ts}.log"

    def _run(self, cmd, cwd=None, env=None, desc="", attach_watchdog=None):
        """Run subprocess, return exit code.

        P0 整改（2026-08-04 prefab 复盘）：stdout/stderr 合并后同时回显与落盘
        （过程产物/日志/）。教训：prefab 项目 postprocess 失败时 stderr 未落盘，
        排障只能靠状态文件反推。失败时打印日志路径；log_path 经 _fail() 写入
        pipeline_state，完工报告透传给用户。
        """
        print(f"  > {' '.join(str(c) for c in cmd[:6])}{'...' if len(cmd) > 6 else ''}")
        # Ensure child Python processes use UTF-8 I/O (avoid GBK codec errors on Windows)
        run_env = env or os.environ.copy()
        run_env.setdefault('PYTHONIOENCODING', 'utf-8')

        log_path = self._next_log_path(desc)
        self.last_log_path = log_path
        rc = -1
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            with open(log_path, "w", encoding="utf-8", errors="replace") as log:
                log.write(f"$ {' '.join(str(c) for c in cmd)}\n")
                log.write(f"# cwd: {cwd or os.getcwd()}\n")
                log.write(f"# started: {datetime.now().isoformat()}\n")
                log.write("=" * 72 + "\n")
                log.flush()
                proc = subprocess.Popen(
                    cmd, cwd=cwd, env=run_env,
                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                    text=True, encoding='utf-8', errors='replace'
                )
                # 看门狗注入（prefab 复盘决策二）：卡死时杀的是这个进程树。
                if attach_watchdog is not None:
                    attach_watchdog.attach_process(proc)
                completed_normally = False
                try:
                    for line in proc.stdout:
                        print(line, end="", flush=True)
                        log.write(line)
                        # 进度权威源接线：把渲染子进程自己的进度条/trace 行喂给看门狗，
                        # 使其不再依赖 work-*/captured-frames 落盘布局（screenshot 模式失明）。
                        if attach_watchdog is not None:
                            attach_watchdog.observe_stdout(line)
                    rc = proc.wait()
                    completed_normally = True
                finally:
                    # 中断可见性（wp 批次复盘 P1）：尾行必写。教训：
                    # wp-select-basics 22:09 的 TTS 运行被外部中断后只留命令头，
                    # 无尾行无状态记录，排障全靠猜。现在即使 Ctrl-C/异常也写
                    # exit_code: INTERRUPTED，配合启动扫描可定位中断运行。
                    try:
                        if proc.poll() is None:
                            proc.kill()
                    except OSError:
                        pass
                    code = rc if completed_normally else "INTERRUPTED"
                    log.write("=" * 72 + "\n")
                    log.write(f"# finished: {datetime.now().isoformat()}  exit_code: {code}\n")
        except OSError as e:
            print(f"  ERROR: subprocess launch failed: {e}")
            rc = -1

        if rc != 0:
            print(f"  [LOG] Step failed (exit {rc}) — full log: {log_path}")
        return rc

    def _fail(self, step, error, error_code):
        """失败登记统一入口：自动附带最近一次子进程日志路径（若有）。"""
        extra = {}
        log_path = getattr(self, "last_log_path", None)
        if log_path and Path(log_path).exists():
            extra["log_path"] = str(log_path)
        self.state.mark_failed(step, error, error_code=error_code, extra=extra or None)

    def _fresh_guard(self, confirm_fresh):
        """--fresh 受限门禁（P1 整改，2026-08-04 prefab 复盘根因2）。

        教训：15:28 用 --fresh 全量重置替代定点修复，直接导致合格成片被后续
        裸渲染覆盖、3 次 40 分钟级重渲、9 小时失败收尾。现在：长视频或已有
        渲染/交付产物时，必须 --confirm-fresh 显式确认，否则打印破坏清单后
        拒绝执行，并给出低成本替代路径（--resume / --quick-fix / 自动增量渲染）。
        """
        rules = _load_delivery_gate_rules().get("fresh_guard", {})
        min_dur = float(rules.get("confirm_required_min_duration_seconds", 300))
        try:
            dur = float(self.config.get("video_duration", 0) or 0)
        except (TypeError, ValueError):
            dur = 0.0

        long_video = dur >= min_dur
        inventory = []
        if self.render_raw.exists() and self.render_raw.stat().st_size > 0:
            inventory.append(f"  [FILE] {self.render_raw} "
                             f"({self.render_raw.stat().st_size / 1024 / 1024:.1f} MB) — 将被重新渲染覆盖")
        if self.output_file.exists() and self.output_file.stat().st_size > 0:
            inventory.append(f"  [FILE] {self.output_file} — 成果目录现有文件将在后处理成功时被新成片替换")
        if self.tts_dir.exists():
            inventory.append(f"  [DIR ] {self.tts_dir} — TTS 产物将重新生成")
        if self.temp_dir.exists():
            for wd in sorted(self.temp_dir.glob("work-*")):
                inventory.append(f"  [DIR ] {wd} — 渲染中间目录")

        if not long_video and not inventory:
            return  # 无可保护产物且非长视频：放行（测试/新项目常规路径）

        print("  [FRESH-GUARD] --fresh 将全量重置并真实重跑所有步骤（含长时渲染）。受影响产物清单：")
        if inventory:
            for line in inventory:
                print(line)
        else:
            print(f"  (无既有渲染/交付产物，但 {dur:.0f}s 视频的全量重渲染成本极高)")
        if long_video:
            print(f"  [FRESH-GUARD] 长视频判定：video_duration {dur:.0f}s ≥ 阈值 {min_dur:.0f}s")

        if confirm_fresh:
            print("  [FRESH-GUARD] 已提供 --confirm-fresh，继续执行。")
            return

        print("  REFUSED: 高成本重置需要显式确认（prefab 复盘：--fresh 曾被误用于定点修复场景）。")
        print("  低成本替代路径（按优先级）：")
        print("    1. --resume       从最早失效步续跑（指纹缓存跳过未变步骤）")
        print("    2. --quick-fix    仅音画/字幕问题时免重渲染定点修复")
        print("    3. 场景级增量渲染  基线齐备时 render 步自动尝试（无需标志；--no-scene-patch 可退出）")
        print("  确需全量重置：追加 --confirm-fresh 重新运行。")
        sys.exit(1)

    def _run_with_retry(self, cmd, cwd=None, env=None, desc="", retries=1):
        """Run subprocess with auto-retry on transient failure (network/browser)."""
        rc = self._run(cmd, cwd=cwd, env=env, desc=desc)
        for attempt in range(retries):
            if rc == 0:
                break
            print(f"  [RETRY] {desc} failed (attempt {attempt+1}/{retries}), retrying in 3s...")
            time.sleep(3)
            rc = self._run(cmd, cwd=cwd, env=env, desc=f"{desc} (retry)")
        return rc

    def _setup_env(self):
        """Configure environment for HyperFrames rendering."""
        env = os.environ.copy()

        # Ensure Node.js in PATH
        node_path = r"C:\Program Files\nodejs"
        if node_path not in env.get("PATH", ""):
            env["PATH"] = f"{node_path};{env.get('PATH', '')}"

        # Chrome browser
        browser = env.get("HYPERFRAMES_BROWSER_PATH", "")
        if not browser:
            for p in [
                r"C:\Program Files\Google\Chrome\Application\chrome.exe",
                r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
            ]:
                if os.path.exists(p):
                    browser = p
                    break
            if browser:
                env["HYPERFRAMES_BROWSER_PATH"] = browser

        # 2026-08-07 GPU/显示驱动栈病态规避（Todesk 虚拟显示 + Chrome shutdown 内核态挂起）：
        # 现象：渲染卡在 file_server 之后的 GPU 探测（probeHardwareWebGlInfo 的 browser.close() 永不返回，0/5305 帧）；
        # headless-shell 在该环境下还会 0xC0000005 崩溃。
        # 规避：① PRODUCER_HEADLESS_SHELL_PATH 指向 puppeteer 缓存的完整 chrome.exe（自动发现）；
        #       ② 渲染命令追加 --no-browser-gpu 跳过 GPU 探测（software 模式，画质不受影响，截图捕获路径）。
        # 机器重启可清除该病态（昨日同命令成功即证据），届时此规避无副作用，保留即可。
        if not env.get("PRODUCER_HEADLESS_SHELL_PATH"):
            _chrome_cache = Path.home() / ".cache" / "puppeteer" / "chrome"
            if _chrome_cache.exists():
                for _exe in sorted(_chrome_cache.rglob("chrome-win64/chrome.exe"), reverse=True):
                    env["PRODUCER_HEADLESS_SHELL_PATH"] = str(_exe)
                    break

        # FFmpeg + FFprobe (ASCII symlink for Chinese paths)
        ffmpeg_exe = shutil.which("ffmpeg")
        if ffmpeg_exe:
            ffmpeg_dir = str(Path(ffmpeg_exe).parent)
            if any(ord(c) >= 128 for c in ffmpeg_dir):
                link_dir = self.temp_dir / "ffmpeg-bin"
                if not link_dir.exists():
                    link_dir.parent.mkdir(parents=True, exist_ok=True)
                    subprocess.run(
                        ["cmd", "/c", "mklink", "/J", str(link_dir), ffmpeg_dir],
                        capture_output=True, text=True, encoding='utf-8', errors='replace'
                    )
                ffmpeg_exe = str(link_dir / "ffmpeg.exe")
            env["HYPERFRAMES_FFMPEG_PATH"] = ffmpeg_exe
            ffprobe_dir = Path(ffmpeg_exe).parent
            ffprobe_exe = str(ffprobe_dir / "ffprobe.exe")
            if os.path.exists(ffprobe_exe):
                env["HYPERFRAMES_FFPROBE_PATH"] = ffprobe_exe

        # Increase Node.js heap for large compositions (4150+ frames)
        existing_opts = env.get('NODE_OPTIONS', '')
        if '--max-old-space-size' not in existing_opts:
            env['NODE_OPTIONS'] = f'--max-old-space-size=8192 {existing_opts}'.strip()

        # Disable streaming encode to avoid V8 Set size limit on long compositions
        env['PRODUCER_ENABLE_STREAMING_ENCODE'] = 'false'
        # Disable static frame dedup (can cause Set size issues on complex timelines)
        env['HF_STATIC_DEDUP'] = 'false'
        # Ensure child Python processes use UTF-8 I/O
        env['PYTHONIOENCODING'] = 'utf-8'

        self.env = env
        self.browser_path = browser
        self.ffmpeg_path = ffmpeg_exe

        # Validate
        issues = []
        if not browser:
            issues.append("Chrome not found (set HYPERFRAMES_BROWSER_PATH)")
        if not ffmpeg_exe:
            issues.append("ffmpeg not found in PATH")
        if not VENV_PYTHON.exists():
            issues.append(f"venv Python not found: {VENV_PYTHON}")

        if issues:
            for issue in issues:
                print(f"  ERROR: {issue}")
            return False

        print(f"  Browser: {browser}")
        print(f"  FFmpeg:  {ffmpeg_exe}")
        print(f"  Node:    {node_path}")
        return True

    # --- Cache-poisoning defense (跳步判定) ---
    # 教训：2026-07-16 的旧 pipeline_state.json 曾让后续运行跳过多数步骤。
    # 规则：跳步必须同时满足 status=passed AND 输入指纹一致；
    #       无指纹的旧状态一律重跑；命中缓存必须显式打印状态日期。

    def _acceptance_governance_dir(self):
        return (Path(self.governance_evidence_dir)
                if self.governance_evidence_dir else self.temp_dir / "governance")

    def _project_acceptance(self, report_path=None):
        video_path, srt_path = self._delivery_paths()
        report_path = Path(report_path) if report_path else self.temp_dir / "completion_report.json"
        status = acceptance.build_acceptance_status(
            registry_file=DELIVERY_REGISTRY,
            video_file=video_path,
            completion_report=report_path,
            project=self.html_project,
            acceptance_mode=self.acceptance_mode,
            governance_evidence_dir=self._acceptance_governance_dir(),
            business_acceptance_file=self.business_acceptance_file,
        )
        self.acceptance_status = status
        try:
            acceptance.write_acceptance_status(
                self.temp_dir / "acceptance_status.json", status
            )
        except OSError as exc:
            print(f"[ACCEPTANCE] ERROR: 状态写入失败: {exc}")
            return status, False, ["验收状态写入失败"]
        print("[ACCEPTANCE]")
        for line in acceptance.format_status_lines(status):
            print(f"  {line}")
        satisfied, reasons = acceptance.acceptance_satisfied(status)
        return status, satisfied, reasons

    def _refresh_acceptance_on_failure(self):
        try:
            self._project_acceptance()
        except Exception as exc:
            print(f"[ACCEPTANCE] ERROR: 失败出口状态刷新失败: {exc}")

    def _technical_config_input(self):
        if not hasattr(self, "config"):
            return str(self.config_path)
        if not any(key in self.config for key in acceptance.CONFIG_FIELDS):
            return str(self.config_path)
        technical_config = {
            key: value for key, value in self.config.items()
            if key not in acceptance.CONFIG_FIELDS
        }
        payload = json.dumps(technical_config, ensure_ascii=False,
                             sort_keys=True, separators=(",", ":"))
        return "digest:technical-config:" + hashlib.sha256(
            payload.encode("utf-8")
        ).hexdigest()

    def _step_inputs(self, step):
        """每个步骤的输入文件清单（用于指纹计算）。

        质量阈值表与主执行脚本纳入指纹：改阈值/改脚本后对应步骤缓存
        自动失效重跑。克制原则：只登记每步真实消费的配置与脚本，不做全量覆盖。
        """
        narration = self.source_dir / "narration.json"
        # 登记面＝真实读取路径（A06-①，2026-10-16 审计批）：读取方
        # enhance_video_audio.load_config 第2层按 `dirname(config_path)/_compiled_scenes.json`
        # 取数（enhance_video_audio.py:1046-1047），旧登记写的是 source_dir 下的同名文件。
        # 全仓实测：source_dir 形态 1 份（仅 wall-crack-remedy，且其 config 走第3层 inline
        # scenes，该分支根本不执行），读取方形态 0 份——即这项登记在任何真实配置下都退化为
        # 常量 "notfound:<路径>"＝永久零贡献，而真实读取路径无登记。与当年 tts_manifest
        # 指向不存在的 temp/tts_44k/ 是同族，那条已修，本条补齐。
        compiled = Path(self.config_path).parent / "_compiled_scenes.json"
        # 跨步共享的裁定基座（只登记"决定结论"的那两件，不登记写盘/路径类基础设施）：
        # _gate_status 是四态裁定优先级（FAIL>UNTESTED>PASS）的唯一真身，被 preflight/
        # instant_preview/media_qa_gate/visual_boundary_check 等 10 个活件导入；
        # _gsap_time_utils 是 T-block/S-block 的解析真身（AGENTS.md 核心原则#1 点名的
        # 单一权威源读取器），被 adjust_timeline/enhance/instant_preview/preflight 及本
        # 文件的 verify 腿导入。改任一件即令对应步的历史结论失去依据，故按消费者各记一次。
        # 刻意不登记 script_interface（原子写＝落盘机制，不产出裁定）：登记面按
        # "影响该步结论"取，不做全量覆盖。_script_env 自 2026-11-07 起不再豁免——
        # 它持有 DEFAULT_TTS_ENGINE，被 preflight（引擎支持面）与 tts（合成分支）读取，
        # 故按消费者各记一次（键名 script_env）。
        gate_status = SCRIPTS / "_gate_status.py"
        gsap_utils = SCRIPTS / "_gsap_time_utils.py"
        # tts_manifest 落盘位置是 temp 根，不是 temp/tts_44k/：写入方
        # enhance_video_audio._save_tts_manifest、消费方 instant_preview:736 同源。
        # 旧指纹登记指向 tts_44k 下的同名文件——全仓实测该路径 0 个存在
        # （temp 根 31 个、tts_44k 内 0 个，2026-09-18 find 计数），
        # compute_inputs_fingerprint 对不存在路径退化成常量 "notfound:<路径>"，
        # 于是这项输入永久空转、旁白音频换了也不会让 timeline/postprocess 失效
        # （A06-③，2026-09-18 审核）。
        tts_manifest = self.temp_dir / "tts_manifest.json"
        quality_dir = CONFIG_DIR / "quality"
        audio_rules = quality_dir / "audio_sync_rules.json"
        enhance_script = SCRIPTS / "enhance_video_audio.py"
        # 验收模式与治理/业务证据不重跑技术报告；缓存命中仍每次重投影并按模式验收。
        inputs_map = {
            # preflight 的结论同时取决于 gate_mode：audit 模式下 8 类
            # RENDER_CRITICAL_CHECKS 降级为警告（preflight_check.py:60-69/98-100），
            # 同一份 HTML 在 audit 里 passed 绝不等于在 render 里 passed。旧指纹不含
            # gate_mode，故 audit 跑过的结果被严格模式直接复用（A06-②）。
            # 非文件输入用 "mode:" 前缀字面量，与 completion_report 的 "digest:" 同一惯例。
            "preflight":    {"config": self._technical_config_input(), "html": self.html_path,
                             "narration": narration,
                             "asset_signoff_sheet": self.source_dir / "素材确认单.json",
                             "narration_digits_rules": quality_dir / "narration_digits_rules.json",
                             "gate_mode": "mode:" + str(self.gate_mode),
                             # 词级 cue 声明校验的扫描与归一化真身（check_cue_declarations
                             # 只调它、不自写正则）——同 timeline 步那条 cue_resolver，
                             # 一个真身、两个消费者，登记面按各消费者的真实读取路径各记一次。
                             "cue_resolver": SCRIPTS / "cue_resolve.py",
                             "cue_overwrite_scanner": SCRIPTS / "cue_overwrite_scan.js",
                             # 2026-10-13 停顿声明批（A06：登记面＝真实读取路径）。
                             # check_pause_declarations 只调 pause_marks.plan_scene/load_rules，
                             # 其读取链为 audio_sync_rules.pause_declaration（档位权威源）与
                             # narration_prosody_rules.segment_overload（形状阈值引用），
                             # pause_marks 顶部另硬依赖 cue_resolve（归一化同源，取不回即抛）。
                             # 不登记即"改了停顿档位而预检缓存照常命中"——与 preview 批
                             # capture_script 同族。audio_sync_rules 在本步是新增登记项：
                             # 一次性冲击＝存量项目下轮 preflight/tts 判 inputs-changed
                             # （preflight 秒级；tts 按已登记成本判据——temp 缓存在位即全命中、
                             # 零扣费，只做本地校验；不主动重跑，已交付面不受影响）。
                             "pause_rules": audio_rules,
                             "pause_prosody_shape_rules": quality_dir / "narration_prosody_rules.json",
                             "pause_marks_script": SCRIPTS / "pause_marks.py",
                             # check 2b 的扩展名权威源（2026-10-15）：不登记即"改了扩展名
                             # 映射而预检缓存照常命中"＝A06 同族。该文件此前不在任何步
                             # 登记面，本批新增登记 → 存量项目下轮 preflight 判
                             # inputs-changed（秒级静态检查，不级联 TTS/渲染）。
                             "path_ext_rules": quality_dir / "delivery_gate_rules.json",
                             # 2026-10-16 审计批补登（A06：登记面＝真实读取路径）：
                             # 数字红线判据真身 _narration_lint（preflight_check.py:39-40
                             # 用它扫 config 旁白），其阈值文件 narration_digits_rules 早已
                             # 登记而判据本体未登记；T-block 解析真身 _gsap_time_utils
                             # （preflight_check 经它读场景窗口）。不登记即"改了 lint 口径
                             # 而预检缓存照常命中"，与 preview 批那条 capture_script 同族。
                             "narration_lint": SCRIPTS / "_narration_lint.py",
                             "gsap_time_utils": gsap_utils,
                             # 2026-11-07 内容溯源批（A06：登记面＝真实读取路径）：
                             # check_content_facts 读判据文件 + 台账本体。台账路径按
                             # content_facts_rules.json 的 facts_config_key/default_filename
                             # 两键解析；此处的 "content_facts"/"facts.json" 是那两键的镜像，
                             # 改名须同改（用例130 K 段断言二者相等）。不登记即"改了台账
                             # 而预检缓存照常命中"——台账正是最容易只改事实、不改 HTML 的输入。
                             "content_facts_script": SCRIPTS / "content_facts_gate.py",
                             "content_facts_rules": quality_dir / "content_facts_rules.json",
                             # 2026-12-22 机理来源门槛：判据文件经 legacy_mechanism_grandfather_dev_file
                             # 实际读取开发仓专用宽免名单（住 config_dev/，不导出公开仓）。
                             # 不登记即"改了宽免名单而预检缓存照常命中"（A06 同族）。
                             "content_facts_grandfather": (CONFIG_DIR.parent / "config_dev" /
                                                           "content_facts_grandfather.json"),
                             "content_facts_ledger": self.html_path.parent / str(
                                 (getattr(self, "config", {}) or {}).get("content_facts")
                                 or "facts.json"),
                             # 2026-11-07 缺省引擎切换：TTS 引擎缺省值住 _script_env
                             # （DEFAULT_TTS_ENGINE），预检与 tts 两步都读它决定结论
                             # （预检：该引擎支不支持 <speak>/<break>；tts：合成哪条分支）。
                             # 旧注释把 _script_env 归为"路径推导、每次现算"故不登记——
                             # 该前提自本批起不成立，不登记即"改了缺省而两步缓存照常命中"。
                             "script_env": SCRIPTS / "_script_env.py",
                             "script": SCRIPTS / "preflight_check.py"},
            "tts":          {"config": self._technical_config_input(), "narration": narration,
                             "compiled_scenes": compiled,
                             # 停顿声明的同一条真实读取链（生效面）：enhance 的
                             # _scene_pause_plan 在"有声明或自动开"时读 pause_marks
                             # （其裁定经 _forced_align._normalize_chars 定位锚词、
                             # 经 cue_resolve 保归一化同源），档位住 audio_sync_rules，
                             # 形状阈值引用 narration_prosody_rules。无声明项目走短路
                             # 不触碰这些文件——但登记面按"该步可能读取的路径"记，
                             # 不按项目形态条件化（条件登记＝两套口径）。
                             "pause_marks_script": SCRIPTS / "pause_marks.py",
                             "align_normalizer": SCRIPTS / "_forced_align.py",
                             "cue_resolver": SCRIPTS / "cue_resolve.py",
                             # 引擎缺省值（同 preflight 那条）：改缺省即该步产出的音频
                             # 依据变了，缓存不得照常命中。
                             "script_env": SCRIPTS / "_script_env.py",
                             "pause_rules": audio_rules,
                             "pause_prosody_shape_rules": quality_dir / "narration_prosody_rules.json",
                             # 2026-10-16 审计批补登：TTS 产物七层验证的判据真身
                             # （enhance_video_audio.py:1657/1674 按名导入并写 verify 结果）。
                             # 不登记即"改了七层判据而 tts 步缓存照常命中、旧结论继续供数"，
                             # 与 2026-10-12 批 preview_capture.js 那条同族。
                             "tts_verify": SCRIPTS / "verify_tts_product.py",
                             # 2026-11-07 ElevenLabs 接入批：送引擎文本的术语修法真身
                             # （enhancer 的 _pause_engine_text 按名导入 tts_terms.apply，
                             # 规则住 quality/tts_pronunciation.json）。不登记则"改了术语表
                             # 而 tts 步缓存照常命中"——缓存键虽会换，但步骤指纹面先判 CACHED
                             # 就不会重跑该步，与 A06 同族。
                             "tts_terms": SCRIPTS / "tts_terms.py",
                             "tts_pronunciation_rules": quality_dir / "tts_pronunciation.json",
                             # 2026-11-05 用户口播反馈批补登：无标点处多余停顿的判据真身。
                             # 修剪与重映射住在 _build_timeline_manifest（本 enhancer 件、
                             # 即 **tts 步末尾**执行），它按名导入 intra_pause.classify_points；
                             # timeline 那侧登记的是它写出的 manifest（内容变即失效），
                             # 脚本本体不在 timeline 读取面上——登记到不读它的步骤＝制造
                             # "缓存永不命中"的假安全（A06 反面），故记在 tts。
                             "intra_pause_rules": SCRIPTS / "intra_pause.py",
                             "gsap_time_utils": gsap_utils,
                             "script": enhance_script},
            "timeline":     {"config": self._technical_config_input(), "html": self.html_path,
                             "tts_manifest": tts_manifest,
                             # 2026-10-12 词级 cue 批补第三枚：本步现读 `_timeline_manifest.json`
                             # （adjust_timeline.load_cue_time_source，路径按 tts_dir.parent 推导＝
                             # 与 _build_timeline_manifest 的写入处同源）。不登记即"改了 cue 取数
                             # 而该步缓存照常命中"——A06"登记面＝真实读取路径"同族。
                             # 冲击实测（_取证/20261012 隔离副本连跑四轮）：稳态下本步重跑后
                             # html/config/narration 三件字节逐位相同，故不级联 render 的全量渲染。
                             "timeline_manifest": self.temp_dir / "_timeline_manifest.json",
                             # 第四枚，同一判据的另一个方向：真身不止取数、还有裁定。
                             # adjust_timeline 只是驱动者，cue 的定位/归一化/整块改写全住在
                             # cue_resolve.py。不登记即"改了裁定逻辑而该步缓存照常命中"——
                             # 与 preview 批那条 capture_script 同族（取数真身不在登记面＝
                             # 新接入的判据对全部存量项目静默不生效）。
                             "cue_resolver": SCRIPTS / "cue_resolve.py",
                             "cue_overwrite_scanner": SCRIPTS / "cue_overwrite_scan.js",
                             "audio_sync_rules": audio_rules,
                             "gsap_time_utils": gsap_utils,
                             "script": SCRIPTS / "adjust_timeline.py"},
            # preview 实测消费 HTML/config 之外还有 tts_manifest（instant_preview.py:736
            # 按旁白时长决定各场采样时刻）与脚本自身；旧指纹只登记 config+html，
            # 换 TTS 音频后预览缓存照常命中，安全区预检跑的是旧时长（A06-②）。
            # 2026-10-12 补两枚，同一判据（登记面＝真实读取路径）：
            # ① capture_script —— 截图与"每行字数"行盒取数的真身是 preview_capture.js，
            #    instant_preview 只是驱动者。此前它不在登记面：改它字节后预览缓存照常命中，
            #    即新接入的塌陷判据对全部存量项目静默不生效（本批判据若不入登记面＝条文
            #    在生效路径上没有载体，与词级 cue 批那条"须同步补登记"同族）。
            # ② video_quality_rules —— text_fit 阈值就住在这份文件里，改阈值即须重测。
            "preview":      {"config": self._technical_config_input(), "html": self.html_path,
                             "tts_manifest": tts_manifest,
                             # 2026-10-16 审计批补登三条（同一判据：登记面＝真实读取路径）：
                             # ① boundary_module —— instant_preview.py:301 按名导入
                             #    visual_boundary_check 的 measure_content_bottom /
                             #    frame_height / subtitle_safety_line 作安全线取数；2026-09-02
                             #    那次"安全线按实测画布高等比推导"改的正是本件，而预览缓存
                             #    当时不会失效。② narration —— :911 经 resolve_narration_scenes
                             #    读场景窗口（只登记 config 时，改窗口不改旁白的修订对预览免检）。
                             #    ③ gate_status/capture 之外的四态裁定优先级住 _gate_status，
                             #    text_fit/bar_overflow 的 UNTESTED 判定即由它给出。
                             "narration": narration,
                             "boundary_module": SCRIPTS / "visual_boundary_check.py",
                             "gate_status": gate_status,
                             "gsap_time_utils": gsap_utils,
                             "capture_script": SCRIPTS / "preview_capture.js",
                             "cue_resolver": SCRIPTS / "cue_resolve.py",
                             # 2026-12-04 复盘 P1-c：预览的 CUE 判据新增**独立第二数**——
                             # instant_preview.load_cue_anchor_facts 现读
                             # `_timeline_manifest.json` 重放每条 cue 的时刻与档位，与写盘块对撞
                             # （旧形态下门禁与动画读同一个数值，降级/估算值结构上必然判 PASS）。
                             # 该件是运行时产物且在 `_RUNTIME_ARTIFACT_INPUTS` 名单内（缺盘即
                             # [FP-MISS] 点名，不静默零贡献）。不登记即"改了重放判据而预览缓存
                             # 照常命中"＝A06 同族。
                             "timeline_manifest": self.temp_dir / "_timeline_manifest.json",
                             "text_fit_untested": "mode:" + (
                                 "accept" if self.accept_text_fit_untested else "strict"),
                             "bar_overflow_untested": "mode:" + (
                                 "accept" if self.accept_bar_overflow_untested else "strict"),
                             "cue_reveal_untested": "mode:" + (
                                 "accept" if self.accept_cue_reveal_untested else "strict"),
                             "video_quality_rules": quality_dir / "video_quality_rules.json",
                             # 2026-11-21 观感决策点前移批：preview 报告新增
                             # [CHOREO-PREVIEW]，判据与文案真身住 choreography_profile.py；
                             # 不登记即"改了编排口径而预览缓存照常命中"（A06 同族）。
                             "choreography_profile": SCRIPTS / "choreography_profile.py",
                             # 2026-11-26 接入：preview 步新增容器裁切实测（scene_overflow_probe），
                             # 判据真身住该脚本；不登记即"改了裁切量法而预览缓存照常命中"（A06 同族）。
                             "scene_overflow_probe": SCRIPTS / "scene_overflow_probe.py",
                             "script": SCRIPTS / "instant_preview.py"},
            "render":       {"config": self._technical_config_input(), "html": self.html_path,
                             "render_rules": quality_dir / "render_rules.json"},
            "verify":       {"config": self._technical_config_input(), "html": self.html_path,
                             # 2026-10-16 审计批补登：本步的时长一致性取数经
                             # pipeline_runner.py:48 的 parse_scene_map（T-block 解析真身）。
                             "gsap_time_utils": gsap_utils,
                             "render_raw": self.render_raw},
            "visual_check": {"config": self._technical_config_input(), "render_raw": self.render_raw,
                             "gate_status": gate_status,
                             "script": SCRIPTS / "visual_boundary_check.py"},
            "postprocess":  {"config": self._technical_config_input(), "html": self.html_path,
                             "render_raw": self.render_raw, "narration": narration,
                             "tts_manifest": tts_manifest,
                             "audio_sync_rules": audio_rules,
                             "subtitle_term_rules": quality_dir / "subtitle_term_rules.json",
                             "narration_digits_rules": quality_dir / "narration_digits_rules.json",
                             "video_quality_rules": quality_dir / "video_quality_rules.json",
                             # 成片媒体终检（_final_media_qa）真实读取脚本本体与其
                             # 阈值表（audio/video 规则已在上方登记）；quick-fix 与
                             # full 的裁定面不同（视觉检查项 NA vs PASS），入指纹。
                             "media_qa_script": SCRIPTS / "media_qa_gate.py",
                             # 停顿声明批：postprocess 内 step3/5/7 经 _get_tts_hq_path /
                             # _get_tts_hash_from_manifest 走带 scene_id 的缓存键，声明项目
                             # 会实际读取 pause_marks 裁定面（audio_rules 已在上方登记）。
                             "pause_marks_script": SCRIPTS / "pause_marks.py",
                             # 2026-10-16 审计批补登四条（同一判据）：
                             # ① timeline_manifest —— step5 字幕时间戳主路径真读
                             #    _timeline_manifest.json（enhance_video_audio.py:2385 经
                             #    _load_timeline_manifest），此前只登记在 timeline 步。它不是
                             #    本步自产产物，故 A13 那条"自产不登记"的豁免在此不适用。
                             # ② narration_lint —— step5/7 的数字红线取数真身
                             #    （enhance_video_audio.py:42 import scan_srt_file），其阈值
                             #    文件 narration_digits_rules 已登记而本体未登记。
                             # ③ gate_status —— 终检四态裁定优先级；④ gsap_time_utils ——
                             #    停顿/句末时刻取数经它解析 S/T-block。
                             "timeline_manifest": self.temp_dir / "_timeline_manifest.json",
                             "narration_lint": SCRIPTS / "_narration_lint.py",
                             "gate_status": gate_status,
                             "gsap_time_utils": gsap_utils,
                             "mode": "mode:" + ("quick-fix" if self.quick_fix else "full"),
                             # 2026-12-07 A1：本步末端由 enhance 按 `_script_env` 的候选落点
                             # 单源封存候选件（`--stage-candidate`）。改了该单源而本步缓存照
                             # 命中＝候选件写去旧路径、终检与报告量不到它——A06 同族。
                             "script_env": SCRIPTS / "_script_env.py",
                             "script": enhance_script},
            # 2026-12-18 A1 第4批：登记面＝本步真实校验的被测媒体（候选/槽位同内容哈希），
            # 不再锚交付槽位——发布前后指纹不翻，避免下轮因槽位出现而必判 inputs-changed。
            "delivery":     {"config": self._technical_config_input(),
                             "video": self._qualified_media()[0],
                             "srt": self._delivery_paths()[1]},
            # completion_report 消费 state 内容，但不能把 pipeline_state.json 整文件
            # 纳入指纹——本步骤完成时 mark_completed 会写回该文件（自引用回路，
            # 指纹永远漂移、缓存永不可命中）。改用稳定摘要：排除自写与易变字段。
            "completion_report": {"config": self._technical_config_input(),
                             "video": self._delivery_paths()[0],
                             "srt": self._delivery_paths()[1],
                             # 2026-12-07 A1 交付恢复整改：本步在资格成立前真实读取的是
                             # **候选件**（`--video-file` 传的就是它），发布后再写发布登记。
                             # 二者不登记即"换了候选实物/重发布过而该步缓存照命中"（A06 同族）。
                             # 发布后候选被移走 → 该项退化为 notfound，与登记时一致，不产生
                             # 自失效回路（指纹按完成时刻的实物状态记录）。
                             # 刻意**不**进 `_RUNTIME_ARTIFACT_INPUTS`：发布成功后候选件本该
                             # 不在位，点名等于每轮常驻假告警——信号疲劳会淹没真问题。
                             "candidate": self._staged_media(),
                             "publication": self.temp_dir / DELIVERY_PUBLICATION_MARKER,
                             # 候选落点与标记名单源住 _script_env（本步经 delivery_candidate_path
                             # 取候选路径）；不登记即"改了候选落点而该步缓存照命中"。
                             "script_env": SCRIPTS / "_script_env.py",
                             # 登记面补齐（2026-10-13，A06 同族）：本步登记面此前不含
                             # 报告脚本自身，故"改了报告逻辑而该步缓存照常命中"——新增的
                             # data_sources 节对全部存量项目静默不出现。frame_occupancy 是
                             # 该节的判据真身与文案单源，同样必须登记。
                             "script": SCRIPTS / "generate_completion_report.py",
                             "completion_audit_contract": SCRIPTS / "completion_audit_contract.py",
                             "acceptance_module": SCRIPTS / "delivery_acceptance.py",
                             "occupancy_module": SCRIPTS / "frame_occupancy.py",
                             # 2026-11-05 编排面同判据登记：data_sources.choreography 的判据真身
                             # 与文案单源都在本件（generate_completion_report 只接线），
                             # 不登记即"改了编排口径而该步缓存照常命中"——A06 同族第三犯。
                             "choreography_module": SCRIPTS / "choreography_profile.py",
                             # 2026-11-06 转场双曝线同判据登记：data_sources.transition_overlap
                             # 的判据真身与文案单源住本件；不登记即"改了转场口径而该步缓存照常命中"。
                             "transition_module": SCRIPTS / "transition_overlap_census.py",
                             # 2026-10-16 审计批补登两条：本步的"产物-状态一致性"自适应容差
                             # 权威源是 delivery_gate_rules.json（generate_completion_report.py:48
                             # 直读），第 6 维"交付说明同源性"的取数与文案真身是 media_qa_gate.py
                             # （:402 按名导入）。改容差/改审计判据而该步缓存照命中＝交付说明节
                             # 与审计结论按旧口径继续供数。
                             "gate_rules": quality_dir / "delivery_gate_rules.json",
                             "media_qa_script": SCRIPTS / "media_qa_gate.py",
                             "state_digest": "digest:" + self._stable_state_digest()},
        }
        return {k: str(v) for k, v in inputs_map.get(step, {}).items()}

    def _fingerprint(self, step):
        """计算步骤当前输入的联合指纹（步骤完成时记录用）。

        流水线自产物的登记路径若不存在，点名打印。动机：
        compute_inputs_fingerprint 对缺失路径退化为常量 "notfound:<路径>"——即该项
        对指纹零贡献，与"登记了一个从不变化的输入"效果等同。A06-③ 的 tts_manifest
        死路径正以此形态静默空转（无报错、无日志、缓存照命中）。

        打印范围限定为流水线自己写盘的产物（_RUNTIME_ARTIFACT_INPUTS），不含源文件：
        narration.json / 素材确认单.json 按项目形态本就可缺（实测 60 份 config 中
        33 份的项目目录无 narration.json），全量点名会让每次运行都刷常驻警告——
        信号疲劳会淹没真问题。源文件绑定的正确性由回归用例50 逐条锁定。
        """
        inputs = self._step_inputs(step)
        missing = [f"{name}={path}" for name, path in sorted(inputs.items())
                   if name in _RUNTIME_ARTIFACT_INPUTS
                   and not Path(str(path)).exists()]
        if missing:
            print(f"  [FP-MISS] {step}: 登记的运行时产物不存在，对指纹零贡献 — "
                  f"{', '.join(missing)}")
        return compute_inputs_fingerprint(inputs)

    def _stable_state_digest(self):
        """state 内容的稳定摘要（completion_report 指纹专用）。

        排除字段（均由本步骤自身或每次运行必然写入，属自引用来源）：
          - last_run：每次 mark_started 都会更新
          - steps.completion_report：本步骤自身记录（status/completed/input_fingerprint）
          - skill_version.at / skill_version.upstream_age_hours：每轮 run() 起跑由
            _skill_version_stamp() 写入（秒级时间 / 随钟漂），其余稳定字段照常参与摘要
        其余内容（其他步骤的记录等）全部参与摘要——任一上游步骤重跑/状态变化
        都会改变摘要，报告缓存随之失效。
        """
        stable = {k: v for k, v in self.state.data.items() if k != "last_run"}
        stable["steps"] = {k: v for k, v in stable.get("steps", {}).items()
                           if k != "completion_report"}
        _sv = stable.get("skill_version")
        if isinstance(_sv, dict):
            stable["skill_version"] = {k: v for k, v in _sv.items()
                                       if k not in ("at", "upstream_age_hours")}
        blob = json.dumps(stable, ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(blob.encode("utf-8")).hexdigest()

    def _delivery_paths(self):
        """交付物路径解析：`paths.video_name` / `paths.subtitle_name` 为唯一权威源。

        返回 (video_path, srt_path)。2026-10-24 整改：旧实现优先读
        `delivery.output_video`，而渲染/落槽/交付保护读 `paths.video_name`——同一
        成片两个真相源。2026-10-18 的 `_修订01` 因此被终检与交付验收量成了上一版
        基础片（终检 31 起口 vs 新片 27 起口，代码路径与读数双向可核）。
        `delivery.*` 别名不再参与推导；不一致由 preflight check 2c 在渲染前判错。
        """
        video_name, srt_name = resolve_delivery_names(self.config, self.html_project)
        return OUTPUT_DIR / video_name, ROOT / "成果文件" / "字幕" / srt_name

    def _delivery_object_matches_output(self):
        """交付校验对象必须等于本轮渲染产物（同路径不同形态都算同一对象）。

        单一权威源之外的防线：任何未来改动若再次让 `_delivery_paths` 与
        `self.output_file` 分叉，终检/交付/报告三处都会在读取对象前失败，
        而不是安静地量上一版成片。
        """
        video_path, _ = self._delivery_paths()
        try:
            return video_path.resolve() == self.output_file.resolve(), video_path
        except OSError:
            return False, video_path

    @staticmethod
    def _artifact_identity(path):
        """文件身份（path/size/mtime/sha256）：终检结论与交付实物对撞的取数点。"""
        p = Path(path)
        try:
            st = p.stat()
            h = hashlib.sha256()
            with open(p, 'rb') as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b''):
                    h.update(chunk)
            return {"path": str(p.resolve()), "size_bytes": st.st_size,
                    "mtime_epoch": int(st.st_mtime), "sha256": h.hexdigest()}
        except OSError:
            return None

    def _staged_media(self):
        """本轮合格媒体的受管候选位置（与槽位同名；落点单源见 _script_env）。"""
        video_path, _ = self._delivery_paths()
        return delivery_candidate_path(self.temp_dir, video_path.name)

    def _qualified_media(self):
        """本步**实际被测对象** → (path, stage)，stage ∈ candidate / slot / absent。

        存在理由（2026-12-07 A1 交付恢复整改）：`_delivery_paths()` 是 config 声明的
        **交付目标**，不等于**被测位置**。旧形制里两者恒等（后处理一结束就落槽），于是
        其后的终检/审计一旦红，唯一能移除无背书件的动作就是把成片从交付目录搬走——用户
        只能手工搬回。现改为本模块只在候选位封存，被测对象即候选件；槽位只在资格成立后
        才被写入。候选不在位而槽位在位＝上一轮已发布（缓存出口、standalone 跑法），据槽位
        量；两者都不在位即 absent，调用方须 fail-closed，不得对不存在的对象出 PASS。
        """
        staged = self._staged_media()
        if staged.exists():
            return staged, "candidate"
        video_path, _ = self._delivery_paths()
        if video_path.exists():
            return video_path, "slot"
        return staged, "absent"

    def _publication_record(self):
        p = self.temp_dir / DELIVERY_PUBLICATION_MARKER
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else None
        except (OSError, UnicodeError, json.JSONDecodeError):
            return None

    def _publish_delivery_candidate(self):
        """候选 → 交付槽位：资格成立后的唯一发布点，写入者仍是 enhance 的落槽函数。

        三支身份核对（不做"约定不会出错"的假设）：①发布前后字节数逐字相等；②发布前后
        sha256 逐字相等（`os.replace` 同卷改目录项，内容不变——若不等即对象被换过）；
        ③封存时刻与发布时刻分别记录在同一份发布登记里，供"生成侧"与"发布侧"两类检查各
        取所需。任何一支不成立即撤销发布并把件退回候选位，绝不留无背书件占槽。
        """
        candidate = self._staged_media()
        video_path, _ = self._delivery_paths()
        if not candidate.exists():
            return False, None, f"候选件不在位，无从发布：{candidate}"
        # 发布前置两道自证（HARD_GATES 之外再核一次，防"直接调发布"绕过媒体链）：
        # ①postprocess 必须已过——候选件住在 temp，它合格与否只有媒体终检说得清；
        # ②终检红项留痕（state.delivery_candidate.publishable=false）未被清除前不得发布。
        # 这条不是"文档问题可以拦"，而是"真实媒体失败仍阻断发布"的正向表达。
        if not self._gate_satisfied("postprocess"):
            _pp = (self.state.data.get("steps", {}) or {}).get("postprocess", {}) or {}
            return False, None, (f"postprocess 未通过（status={_pp.get('status')}），"
                                 "候选件不得发布——媒体链判据先于交付动作")
        _cand_state = self.state.data.get("delivery_candidate")
        if isinstance(_cand_state, dict) and _cand_state.get("publishable") is False:
            return False, None, (f"候选件带终检红项留痕（{_cand_state.get('reason')}）——"
                                 "修媒体后重跑 postprocess，不得以文档修复名义发布")
        # 已交付保护第三处落点（2026-12-07 A1）：`_delivery_slot_guard` 把守在 render 前置
        # 与 postprocess 写入点，而本函数是**新增的第三次槽位写入时机**。缓存形制下
        # postprocess 命中即不重跑（guard 不被执行），只要 completion_report 的输入变过
        # （例：补交付说明）就会走到这里——此时槽位若正被台账在册，放行等于覆盖已交付成片。
        if video_path.exists() and self._registry_entry(video_path.name):
            return False, None, (f"交付槽位上的同名成片已在台账在册：{video_path.name}——"
                                 "已交付成片不得被本轮发布覆盖（修订请改 config "
                                 "paths.video_name 为 _修订NN，或把旧片移出成果目录）")
        before = self._artifact_identity(candidate)
        if before is None:
            return False, None, f"候选件不可测量（发布前）：{candidate}"
        try:
            import enhance_video_audio as _eva
        except Exception as exc:            # 发布入口不可用＝不能宣称交付
            return False, None, (f"交付槽位唯一写入点不可加载（发布因此被拒，非媒体缺陷）："
                                 f"{type(exc).__name__}: {exc}")
        if not _eva._commit_delivery_slot(candidate, video_path, self.temp_dir, stage="slot"):
            return False, None, "交付槽位写入失败（详见上一行 enhance 输出）"
        after = self._artifact_identity(video_path)
        if after is None:
            self._retract_published_slot(video_path, candidate)
            return False, None, f"发布后实物不可测量：{video_path}"
        identity_ok = (after["sha256"] == before["sha256"]
                       and after["size_bytes"] == before["size_bytes"])
        sealed = {}
        try:
            _m = json.loads((self.temp_dir / DELIVERY_COMMIT_MARKER).read_text(encoding="utf-8"))
            if isinstance(_m, dict):
                sealed = {k: _m.get(k) for k in ("sealed_at", "committed_at", "stage")}
        except (OSError, UnicodeError, json.JSONDecodeError):
            sealed = {}
        publication = {
            "output": str(video_path.resolve()),
            "measured_from": str(candidate.resolve()),
            "bytes_before_publish": before["size_bytes"],
            "bytes_after_publish": after["size_bytes"],
            "sha256_before_publish": before["sha256"],
            "sha256_after_publish": after["sha256"],
            "identity_matched": identity_ok,
            "sealed_at": sealed.get("sealed_at") or sealed.get("committed_at"),
            "published_at": datetime.now().isoformat(timespec="seconds"),
        }
        if not identity_ok:
            self._retract_published_slot(video_path, candidate)
            atomic_write_json(self.temp_dir / DELIVERY_PUBLICATION_MARKER, publication)
            return False, publication, (
                f"发布前后实物身份不符（{before['size_bytes']}B/{before['sha256'][:12]}… → "
                f"{after['size_bytes']}B/{after['sha256'][:12]}…）—— 已撤销发布，件退回候选位")
        atomic_write_json(self.temp_dir / DELIVERY_PUBLICATION_MARKER, publication)
        self.state.data["delivery_published"] = publication
        if isinstance(_cand_state, dict):
            _cand_state.update({"stage": "slot", "publishable": True,
                                "published_at": publication["published_at"]})
            self.state.data["delivery_candidate"] = _cand_state
        print(f"  [PUBLISH] 资格成立，候选件已发布至交付槽位：{video_path.name} "
              f"（封存 {publication['sealed_at']} / 发布 {publication['published_at']}，"
              f"sha256 逐字一致）")
        return True, publication, ""

    def _rebind_report_to_slot(self, report_path, publication):
        """发布后把报告的交付路径改指槽位——只在真实发布与身份核对之后执行。

        改的是**路径归属**，不是结论：报告里 `video_file.sha256` 必须与发布登记的槽位件
        逐字相等才允许改写；不等即拒绝（调用方撤销发布）——那说明报告量的对象与发布件
        不是同一实物，一份对象的 PASS 不得套到另一份对象上。测量来源与发布依据同批写进
        `data_sources.video_file`（measured_from / publication），报告仍可自证"结论从哪份
        实物测来、发布到哪条路径"。不动 mtime、不倒填时间、不放大容差：三腿基准仍是 temp
        登记里的封存时刻。
        """
        p = Path(report_path)
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return False, f"完工报告读不动，无法核对发布身份（{type(exc).__name__}）：{p}"
        if not isinstance(data, dict):
            return False, f"完工报告非对象形态，无从核对：{p}"
        node = ((data.get("data_sources") or {}).get("video_file") or {})
        reported_sha = node.get("sha256")
        want_sha = publication.get("sha256_after_publish")
        if not reported_sha or not want_sha or reported_sha != want_sha:
            return False, (f"报告记录的实物与发布件 sha256 不符（报告 "
                           f"{str(reported_sha)[:12]}… vs 发布 {str(want_sha)[:12]}…）"
                           "—— 拒绝把结论改挂到另一份对象")
        node["measured_from"] = node.get("path")
        node["path"] = publication["output"]
        node["declared_delivery_target"] = publication["output"]
        node["publication"] = {k: publication.get(k) for k in (
            "published_at", "sealed_at", "bytes_before_publish", "bytes_after_publish",
            "sha256_before_publish", "sha256_after_publish", "identity_matched",
            "measured_from")}
        data["data_sources"]["video_file"] = node
        try:
            atomic_write_json(p, data)
        except OSError as exc:
            return False, f"报告交付路径改写未能落盘：{p}（{type(exc).__name__}）"
        return True, ""

    def _retract_published_slot(self, video_path, candidate):
        """撤销本轮发布：把刚发布的件退回候选位（不删、不改字节、不碰已登记交付物）。"""
        try:
            video_path = Path(video_path)
            candidate = Path(candidate)
            if not video_path.exists():
                return False, "槽位件已不在位，无需撤销"
            if self._registry_entry(video_path.name):
                return False, "该件在交付台账在册（本轮发布前既有），不撤销"
            candidate.parent.mkdir(parents=True, exist_ok=True)
            os.replace(video_path, candidate)
            # 发布事实必须随发布一起撤销：留着 delivery_published / publication 登记，
            # 读状态的人看到的是"已发布"，而实物已回到候选位——即本批要消除的那个形态。
            self.state.data.pop("delivery_published", None)
            _pub = self._publication_record()
            if isinstance(_pub, dict):
                _pub["retracted_at"] = datetime.now().isoformat(timespec="seconds")
                _pub["retracted_to"] = str(candidate)
                try:
                    atomic_write_json(self.temp_dir / DELIVERY_PUBLICATION_MARKER, _pub)
                except OSError:
                    pass
            self.state.save()
            print(f"  [PUBLISH] 已撤销发布：{video_path.name} 退回候选位 {candidate}")
            return True, "已退回候选位"
        except OSError as exc:
            print(f"  WARNING: 撤销发布失败（槽位仍持有该件，须人工裁定）：{exc}")
            return False, f"撤销失败：{exc}"

    def _delivery_blocked_steps(self):
        """返回阻断交付的步骤清单（未满足门禁的渲染链步骤）。

        门禁判定走 _gate_satisfied：类型化跳过（tts_enabled=false 声明的
        tts/timeline，reason 以 tts_disabled 开头）是合法路径、不阻断交付；
        quick-fix 跳过（reason='quick-fix mode'）与未通过步骤全部阻断——
        确保 quick-fix 产物不流入交付。
        """
        render_chain = ["preflight", "tts", "timeline", "preview", "render",
                        "verify", "visual_check", "postprocess"]
        blocked = []
        for step in render_chain:
            if self._gate_satisfied(step):
                continue
            rec = self.state.data.get("steps", {}).get(step, {})
            status = rec.get("status", "pending")
            if status == "skipped":
                blocked.append(f"{step} (skipped: {rec.get('reason', 'quick-fix')})")
            else:
                blocked.append(f"{step} (status={status})")
        return blocked

    def _merge_verification_file(self, key, result_path):
        """读取子进程落盘的验证结果 JSON，合并进 state['verifications'][key]。

        进入本函数即代表"该检查点本轮真跑了"，先记 `verifications_expected` 再取文件：
        审计 d2 用 expected − present 的差集判"跑了但证据没落盘"，旧 state 无该键不裁定
        （2026-09-21，只对当轮新交付生效，历史交付结论不回改）。
        缺失/损坏只点名不阻断——裁定权在退出码与各检查点，本函数的职责是把
        "静默空跑的登记面"变成可见证据（同 `[FP-MISS]` 口径）。
        """
        self.state.expect_verification(key)
        p = Path(result_path)
        if not p.exists():
            print(f"  [VERIFY-MISS] {key}: 结果文件未落盘 → 完工报告与审计收不到该门禁 "
                  f"({p})")
            return False
        try:
            with open(p, 'r', encoding='utf-8') as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            print(f"  [VERIFY-MISS] {key}: 结果文件不可解析 ({type(e).__name__}) → "
                  f"该门禁证据视为缺失 ({p})")
            return False
        self.state.set_verification(key, data)
        passed = data.get("passed")
        print(f"  [VERIFY] {key} result merged into pipeline_state (passed={passed})")
        return True

    def _step_dirty_reason(self, step):
        """步骤失效原因的纯判定（无日志副作用），供跳步判定与全链扫描共用。

        返回 None 表示可复用缓存；否则返回失效原因字符串：
          status=<x>     — 未通过/未执行/被失效
          no-fingerprint — 历史状态无指纹，不予信任
          inputs-changed — 输入指纹与完成时刻不一致（上游已变化）
          content-invalid — render_raw 未通过内容检查，缓存不得复用
          delivery-media-missing — postprocess 的候选位与交付槽位均无成片（已归档/被移走）
          technical-evidence-invalid — 完工报告身份或审计证据不可用
        """
        rec = self.state.data.get("steps", {}).get(step, {})
        if rec.get("status") != "passed":
            return f"status={rec.get('status') or 'pending'}"
        old_fp = rec.get("input_fingerprint", "")
        if not old_fp:
            return "no-fingerprint"
        if old_fp != self._fingerprint(step):
            return "inputs-changed"
        if step == "render":
            status, _ = _render_content_status(self.render_raw)
            if status not in (gs.PASS, gs.NOT_APPLICABLE):
                return "content-invalid"
        if step == "postprocess":
            # 在位性哨兵：输入未变不等于产物还在。合法归档/手工移走成片后，
            # 旧缓存仍报 passed，要迟到 completion_report 才暴露。候选位与
            # 交付槽位都无成片即拒绝复用（与 _qualified_media 同一取数口径）。
            if self._qualified_media()[1] == "absent":
                return "delivery-media-missing"
        if step == "completion_report":
            video_path, _ = self._delivery_paths()
            usable, _ = acceptance.technical_evidence_usable(
                report_path=self.temp_dir / "completion_report.json",
                video_file=video_path,
                project=self.html_project,
                root=ROOT,
            )
            if not usable:
                return "technical-evidence-invalid"
        return None

    def _earliest_rerun_step(self):
        """resume 前的全链指纹校验：返回 (最早需重跑步骤, 原因)。

        遍历整条依赖链，任一步骤输入指纹变化即视为失效——因此上游输入
        （如 HTML）被修复后，会自动回退到最早失效步，而非仅从失败步续跑。
        全部命中缓存时返回 (None, None)。
        """
        for step in STEP_NAMES:
            reason = self._step_dirty_reason(step)
            if reason is not None:
                return step, reason
        return None, None

    def _typed_skip_reason(self):
        """类型化跳过的 reason 字符串（落入 pipeline_state.json，可审计）。"""
        return f"tts_disabled(video_type={self.video_type or 'unspecified'})"

    def _gate_satisfied(self, step):
        """门禁判定：passed 满足；类型化跳过（reason 以 tts_disabled 开头）
        也满足——这是配置声明的合法路径，不是 quick-fix 式的门禁绕过。
        quick-fix 跳过（reason='quick-fix mode'）不满足门禁，语义不变。"""
        rec = self.state.data.get("steps", {}).get(step, {})
        if rec.get("status") == "passed":
            return True
        return (rec.get("status") == "skipped"
                and str(rec.get("reason", "")).startswith("tts_disabled"))

    def _prereq_stale_reason(self, step):
        """--step 起跑的前置步有效性判定：None 表示该前置结论仍对应当前输入。

        _gate_satisfied 只看 status，而历史 passed 可能属于已经变过的输入
        （A06-①，2026-09-18 审核）：改完 HTML 直接 --step render 时，"preflight
        曾通过"仍成立，于是那条本应校验新 HTML 的门禁被静默复用成免检。
        --resume 路径有 _earliest_rerun_step 做全链指纹扫描，显式 --step 路径此前
        没有等价校验。判定与 _step_dirty_reason 同源，不另立第二套指纹口径。
        类型化跳过（status=skipped）无指纹语义，交由 _gate_satisfied 裁定。
        """
        if not self._gate_satisfied(step):
            return "not-passed"
        rec = self.state.data.get("steps", {}).get(step, {})
        if rec.get("status") != "passed":
            return None
        return self._step_dirty_reason(step)

    def _can_skip(self, step):
        """指纹校验的跳步判定。命中缓存时打印状态日期，保证旧状态可见。"""
        if self.force:
            return False
        reason = self._step_dirty_reason(step)
        rec = self.state.data.get("steps", {}).get(step, {})
        completed = (rec.get("completed") or "?")[:19]
        if reason == "no-fingerprint":
            print(f"  [STALE] Step passed at {completed} but has no input fingerprint — not trusted, re-running")
            return False
        if reason == "inputs-changed":
            print(f"  [CHANGED] Inputs changed since {completed} (fingerprint mismatch) — re-running")
            return False
        if reason == "content-invalid":
            status, message = _render_content_status(self.render_raw)
            print(f"  [STALE] Render cache rejected ({status}): {message} — re-running")
            return False
        if reason == "delivery-media-missing":
            print("  [STALE] Postprocess cache rejected: 候选位与交付槽位均无成片"
                  "（已被归档或移走）— re-running")
            return False
        if reason == "technical-evidence-invalid":
            video_path, _ = self._delivery_paths()
            _usable, reasons = acceptance.technical_evidence_usable(
                report_path=self.temp_dir / "completion_report.json",
                video_file=video_path,
                project=self.html_project,
                root=ROOT,
            )
            print("  [STALE] Completion report evidence rejected: "
                  + "; ".join(reasons) + " — re-running")
            return False
        if reason is not None:
            return False
        old_fp = rec.get("input_fingerprint", "")
        # 键名与 mark_completed 写入端一致（"completed"），缓存年龄仅作展示
        age = _cache_age_str(rec.get("completed"))
        print(f"  [CACHED] Step passed at {completed}, input fingerprint verified ({old_fp[:12]}...) — skipping {age}")
        return True

    # --- Pipeline Steps ---

    def step_preflight(self):
        if self.quick_fix:
            self.state.mark_skipped("preflight", "quick-fix mode")
            return True
        if self._can_skip("preflight"):
            return True

        self.state.mark_started("preflight")
        config_name = self.config_path.name
        rc = self._run(
            [str(VENV_PYTHON), "preflight_check.py",
             "--config", config_name, "--html", self.html_project,
             "--mode", self.gate_mode],
            cwd=str(SCRIPTS),
            desc="preflight check"
        )
        if rc != 0:
            self._fail("preflight", "Static validation failed", VERIFY_FAILED)
            return False

        # Photo preprocessing: auto-crop if photo-crop-spec.json exists
        crop_spec = self.source_dir / "photo-crop-spec.json"
        if crop_spec.exists():
            print("  Photo crop spec found, preprocessing...")
            rc2 = self._run(
                [str(VENV_PYTHON), "preprocess_photos.py",
                 "--project", self.html_project, "--execute", "--update-html"],
                cwd=str(SCRIPTS),
                desc="photo preprocessing"
            )
            if rc2 != 0:
                self._fail("preflight", "Photo preprocessing failed", SUBPROCESS_FAILED)
                return False

        self.state.mark_completed("preflight", self._fingerprint("preflight"))
        return True

    def step_tts(self):
        if not self.tts_enabled:
            reason = self._typed_skip_reason()
            self.state.mark_skipped("tts", reason)
            print(f"  [TYPE-SKIP] tts_enabled=false — TTS generation skipped ({reason})")
            return True
        if self.quick_fix:
            self.state.mark_skipped("tts", "quick-fix mode")
            return True
        if self._can_skip("tts"):
            return True

        self.state.mark_started("tts")
        rc = self._run_with_retry(
            [str(VENV_PYTHON), "enhance_video_audio.py",
             "--config", str(self.config_path), "--tts-only"],
            cwd=str(SCRIPTS),
            desc="TTS generation"
        )
        # 合并 TTS 产物验证结果（step1 落盘）→ pipeline_state，供完工报告追溯
        self._merge_verification_file("tts_product", self.temp_dir / "tts_verify_result.json")
        if rc == 0:
            self.state.mark_completed("tts", self._fingerprint("tts"))
            return True
        self._fail("tts", "TTS generation failed", SUBPROCESS_FAILED)
        return False

    def step_timeline(self):
        if not self.tts_enabled:
            # 无 TTS 基准时"时间轴向 TTS 收敛"不适用——HTML S-block 即权威时长
            reason = self._typed_skip_reason()
            self.state.mark_skipped("timeline", reason)
            print(f"  [TYPE-SKIP] tts_enabled=false — timeline adjustment skipped ({reason})")
            return True
        if self.quick_fix:
            self.state.mark_skipped("timeline", "quick-fix mode")
            return True
        if self._can_skip("timeline"):
            return True

        # Check if bak exists (required by adjust_timeline.py)
        # Use .html.bak extension (not .bak.html) to avoid HyperFrames
        # lint detecting it as a second composition root.
        bak_html = self.html_path.parent / (self.html_path.name + '.bak')
        if not bak_html.exists():
            print("  Creating backup for timeline adjustment...")
            shutil.copy2(self.html_path, bak_html)

        self.state.mark_started("timeline")

        # Delete stale BGM (video duration may change)
        bgm_file = self.temp_dir / "bgm.wav"
        if bgm_file.exists():
            bgm_file.unlink()
            print("  Deleted stale BGM (will regenerate)")

        cmd = [str(VENV_PYTHON), "adjust_timeline.py",
               "--html", self.html_project,
               "--config", str(self.config_path),
               "--tts-dir", str(self.tts_dir)]
        if self.shrink:
            margin = self.audio_sync_rules.get("shrink", {}).get("shrink_margin_seconds", 1.0)
            cmd.extend(["--shrink", "--shrink-margin", str(margin)])
            print(f"  Auto-shrink enabled (margin {margin}s) — scene windows will collapse to TTS + margin")
        rc = self._run(
            cmd,
            cwd=str(SCRIPTS),
            desc="timeline adjustment"
        )
        if rc == 0:
            # Reload config from disk — adjust_timeline.py may have updated video_duration
            with open(self.config_path, 'r', encoding='utf-8') as f:
                self.config = json.load(f)
            new_dur = self.config.get('video_duration', '?')
            print(f"  Config reloaded: video_duration = {new_dur}s")
            self._record_timeline_run(new_dur)
            # 时长预算门禁（wp 批次复盘 P0）：渲染前的最后拦截点
            if not self._budget_gate_ok():
                return False
            # 句内停顿裁定（四态，渲染前拦截）：改一处停顿在此只付该场 TTS 重合成
            if not self._pause_audit_face():
                return False
            self.state.mark_completed("timeline", self._fingerprint("timeline"))
            return True
        self._fail("timeline", "Timeline adjustment failed", SUBPROCESS_FAILED)
        return False

    def _pause_audit_face(self):
        """渲染前的句内停顿裁定（2026-11-06 机制批：描述面 → 四态门禁）。

        为什么这一面从"只报不拦"翻成拦（与 2026-10-10「不为观感新增代码门禁」常设裁定
        表面上相反，实则不同类）：那条裁定针对的是**没有跨项目一致业务语义的量**
        （画面占用，实测方向与"健康/病灶"相反）。本面量的是"静音时长"这一物理量，
        且波形侧已有强制面（`enhance_video_audio._enforce_punctuation_pauses`）声明
        要把低于下限的位点补齐——于是本裁定的真命题是**强制面有没有把它声明要治的
        位点治好**，属机制正确性，不属审美。
        反面证据是跨项目读数而非单片症状：描述面在位两年、六支项目 43 个低于可听阈的
        位点逐条点名过，其中一支的 run 日志第 169 行就在渲染前印出用户后来点名的两处
        ——没有任何出口接手，读数最终变成"全绿但听着赶"。

        四态（FAIL > UNTESTED > PASS，与 `_gate_status` 同一词汇）：
          FAIL          实测时刻（两侧字符 matched=1）的低于下限位点仍在——强制面开着
                        却没治好，或项目显式关掉而位点仍在；作者须改写或显式声明，
                        `--accept-pause-untested` **救不了** FAIL。
          UNTESTED      位点时刻是插值（拒动刀）、该场未走 asr_forced、或取数断链——
                        无从裁定，默认阻断，`--accept-pause-untested` 放行并留痕。
          PASS          位点全部达标。
          NOT_APPLICABLE tts_enabled=false 的纯 BGM 项目（无旁白即无停顿对象）。
        """
        if not self.tts_enabled:
            print("  [PAUSE-GATE] 不适用：tts_enabled=false（无旁白即无停顿对象）")
            self.state.data["pause_gate"] = {"at": datetime.now().isoformat(),
                                             "verdict": "NOT_APPLICABLE"}
            return True
        try:
            import narration_pause_precheck as npp
            from cue_resolve import normalize_scene_id
            audit = npp.run_project_audit(
                self.html_project, manifest_path=self.temp_dir / "_timeline_manifest.json")
        except Exception as e:
            print(f"  [PAUSE-AUDIT] 无从审计：{e}")
            print("    这不等于「停顿已核过」——需该项目先跑过 TTS 对齐（timeline 步之前完成）")
            self.state.data["pause_audit"] = {"at": datetime.now().isoformat(),
                                              "adjudicated": False, "reason": str(e)[:200]}
            return self._pause_gate_verdict(
                "UNTESTED", [], [], [f"取数断链：{str(e)[:160]}"], audit=None)
        s = audit["summary"]
        try:
            with open(self.temp_dir / "_pause_audit.json", "w", encoding="utf-8") as f:
                json.dump({"at": datetime.now().isoformat(), **audit}, f,
                          ensure_ascii=False, indent=2)
        except OSError as e:
            print(f"  [PAUSE-AUDIT] 读数落盘失败（照常打印）：{e}")
        self.state.data["pause_audit"] = {"at": datetime.now().isoformat(),
                                          "adjudicated": True, **s}
        print(f"  [PAUSE-AUDIT] 描述面（不裁定）：标点位点 {s['punct_points_measured']} 个"
              f"｜连读桶 <{s['absolute_floor_seconds']:g}s 共 {s['absolute_hits']} 条"
              f"｜急促桶 <{s['relative_ratio']:g}×同场同类中位 且 <{s['relative_ceiling_seconds']:g}s"
              f" 共 {s['relative_hits']} 条"
              f"｜cohort 样本<2 未裁定 {s['relative_unmeasurable'] if s['relative_unmeasurable'] is not None else '无从计数'} 个")
        for r in audit["rushed"][:5]:
            print(f"    · {r['note']}")
        if len(audit["rushed"]) > 5:
            print(f"    · …其余 {len(audit['rushed']) - 5} 条见 _pause_audit.json")
        # 第三桶（2026-11-05）：前两桶量"该停没停"，这一桶量"不该停却停了"。
        # 处置方向与前者相反（加标点只会更糟），故必须单独成行、不能并进上面那条汇总。
        _intra = s.get("intra") or {}
        if _intra:
            _th = _intra.get("threshold_seconds")
            print(f"  [PAUSE-AUDIT] 第三桶｜无标点处出现可听停顿（阈 ≥{_th if _th is not None else '?'}s）："
                  f"确认静音谷 {_intra['hits']} 处｜未经能量确认 {_intra['unconfirmed']} 处"
                  f"｜非谷（ASR 词尾早收）{_intra['not_valley']} 处"
                  f"｜插值/样本<2 未裁定 {_intra['unmeasurable']} 个")
            for q in (_intra.get("points") or [])[:5]:
                _tag = {True: "真静音谷", False: "非谷", None: "未经能量确认"}[q["energy"]]
                print(f"    · s{normalize_scene_id(q['scene_id'])} 无标点处实测 {q['gap']:.2f}s"
                      f"『…{q['ctx']}…』〔{_tag}〕")
            for b in (_intra.get("broken") or [])[:3]:
                print(f"    · 第三桶取数断链：{b}")
            if _intra["hits"]:
                # 开关状态取自 enhance 的单一解析出口，不在这里重读 config——
                # 两处各自 `cfg.get(...)` 就会出现"报告说没开、执行侧却开着"的分叉。
                _on, _stamp, _why = False, "", ""
                try:
                    import enhance_video_audio as _eva
                    _on, _rules_i, _stamp, _why = _eva._intra_trim_state()
                except Exception as e:
                    print(f"    修剪面开关状态取不回（{type(e).__name__}）："
                          "按未启用呈报，不得由『取不回』读成『已启用』")
                if not _on:
                    print("    修剪面未启用，以上位点**不会被自动处理**："
                          "改写不可预期（韵律由整段上下文决定，理由与实测住 intra_pause.py"
                          " docstring「为什么裁定权在波形层」），"
                          "需要机器代处理须在 config 显式声明 intra_pause_trim.enabled: true")
                else:
                    print(f"    修剪面已启用（波形代次 {_stamp}·开关归因 {_why}）："
                          "本审计读的是 manifest 里的对齐采样，修剪量逐场见同文件 "
                          "scenes[].pause_trimmed 与渲染日志 [TRIM] 行")
        _comp = s.get("pause_composition") or {}
        if _comp.get("points_measured"):
            # 归因纪律（2026-11-07）：波形只能证明"这里有一段样本精确为 0 的静音"，
            # 不能证明是谁插的——引擎的 SSML `<break>` 与流水线补零字节同形。故本行
            # 只说"精确零"，生产者分两处给出：声明数（引擎侧的记录）与账本量
            # （流水线本轮的记录）。两者都可能缺席，缺席时报"未记账"而不是按 0 计。
            _zs = _comp.get("zero_silence_total_seconds", 0)
            _decl = _comp.get("declared_positions", 0)
            _bk = _comp.get("pipeline_booked_total_seconds", 0)
            _bk_n = _comp.get("pipeline_booked_scenes", 0)
            _bk_txt = (f"流水线本轮账本 {_bk:.2f}s（{_bk_n} 场）" if _bk_n
                       else "流水线本轮无补零记账（缓存轮次不写账，不能读成没补过）")
            if _zs > 0:
                print(f"  [PAUSE-AUDIT] 精停构成｜标点 {_comp['points_measured']} 位："
                      f"其中 {_comp['short_pause']} 处生效间隙 "
                      f"<{_comp['dead_floor_seconds']:g}s；"
                      f"样本精确为 0 的静音 {_zs:.2f}s，其中 {_decl} 位有 pause_marks 声明"
                      f"（＝引擎 break）；{_bk_txt}")
                print("    （精确零只是「人工插入」的痕迹，引擎 break 与补零同形——"
                      "本行不把整段归给流水线）")
                for _q in sorted([r for r in _comp["rows"] if r["zero_silence"] > 0],
                                 key=lambda x: -x["zero_silence"])[:3]:
                    _who = "引擎break" if _q.get("declared") else "未声明"
                    print(f"    · s{normalize_scene_id(_q['scene_id'])}『…{_q['ctx']}…』"
                          f"交付 {_q['asr_gap']:.2f}s ＝ 带噪 {_q['signal_gap']:.2f}s "
                          f"＋ 精确零 {_q['zero_silence']:.2f}s〔{_who}〕")
            else:
                print(f"  [PAUSE-AUDIT] 精停构成｜标点 {_comp['points_measured']} 位："
                      f"无样本精确为 0 的静音；{_bk_txt}")
            for _b in (_comp.get("declaration_broken") or [])[:3]:
                print(f"    · 声明定位断链（该位点按「无声明」计，可能把引擎停顿读成补零）：{_b}")
        elif _comp.get("unmeasured"):
            print(f"  [PAUSE-AUDIT] 停顿构成｜无从计数："
                  f"{'、'.join(_comp['unmeasured'][:6])}"
                  + ("…" if len(_comp["unmeasured"]) > 6 else "")
                  + "——不得由『没量到』读成『没补过』")
        _pro = s.get("prosody") or {}
        if _pro.get("summary_line"):
            print(f"  [PAUSE-AUDIT] 语义层级｜{_pro['summary_line']}")
            for _b in (_pro.get("beat_candidates") or [])[:3]:
                print(f"    · s{normalize_scene_id(_b['scene_id'])}『…{_b['ctx']}…』分句逗号 "
                      f"{_b['gap']:.2f}s → 可声明 {_b['ms']}ms"
                      f"（SSML，实测约 +0.7s，引擎生成的真停顿）")
            for _e in (_pro.get("enum_slow") or [])[:2]:
                print(f"    · s{normalize_scene_id(_e['scene_id'])}『…{_e['ctx']}…』顿号 "
                      f"{_e['gap']:.2f}s 偏长：列举被拉开，修法是改写（合并项/换逗号），"
                      f"不是剪波形")
        if audit["skipped"]:
            print(f"    音频面未量（逐场点名）：{'、'.join(audit['skipped'])}")
        if audit["rushed"]:
            print("    渲染前改此处只付该场 TTS 重合成；渲完再改要付一次全量渲染。")
            print("    取候选声明：python narration_pause_precheck.py --project "
                  f"{self.html_project} --emit-declarations")
        return self._pause_gate_verdict(
            None, audit.get("absolute_rows") or [], audit.get("skipped") or [],
            [], audit=audit)

    def _pause_gate_verdict(self, verdict, absolute_rows, skipped, broken, audit=None):
        """把停顿复核读数裁成四态并落 state／退出码（判据见 `_pause_audit_face` docstring）。

        `verdict` 传入非 None 时＝调用方已裁定（取数断链路径），本函数只负责落盘与放行；
        为 None 时按读数自算。绝对阈命中按 `measured` 分桶：**实测时刻**且执行侧
        **没有拒插记录**的命中判 FAIL（强制面的对象就在它声明要治的位点上）；
        **插值时刻**判 UNTESTED（执行侧按纪律拒动刀，不是漏治）；**实测时刻但执行侧
        落了拒插记录**的判 UNTESTED（2026-11-08）——闸门量到切点是说话声，插进去即
        在语音里开洞，那正是用户点名的"额外杂音"，故"没补"是裁定结果而非漏治。
        三桶不得合并——合并会把"没能力补"报成"没补好"，反过来也一样。

        拒插集合只认执行侧落盘的 `manifest.pause_intra.declined_idx`（经审计面
        `summary.insert_declined` 传上来），**不得由"该点没被补"反推**：反推会把
        "这一轮根本没跑强制面"洗成"主动拒插"，而前者必须继续判 FAIL。
        旧 manifest 无该键的场单独计数（`declined_scenes_without_record`），不按 0 条拒插读。
        """
        declined_info = (((audit or {}).get("summary") or {}).get("insert_declined") or {})
        declined = set()
        for p in declined_info.get("points") or []:
            try:
                declined.add((str(p.get("scene_id")), int(p.get("index"))))
            except (TypeError, ValueError):
                continue
        measured_hits = [r for r in absolute_rows if r.get("measured")]
        interp_hits = [r for r in absolute_rows if not r.get("measured")]

        def _point_key(r):
            if r.get("index") is None:
                return None
            return (str(r.get("scene_id")), int(r["index"]))

        declined_hits = [r for r in measured_hits if _point_key(r) in declined]
        unfixed_hits = [r for r in measured_hits if _point_key(r) not in declined]
        if verdict is None:
            if unfixed_hits:
                verdict = "FAIL"
            elif declined_hits or interp_hits or skipped or broken:
                verdict = "UNTESTED"
            else:
                verdict = "PASS"
        record = {"at": datetime.now().isoformat(), "verdict": verdict,
                  "absolute_hits": len(absolute_rows),
                  "measured_hits": len(unfixed_hits),
                  "declined_hits": len(declined_hits),
                  "declined_scenes_without_record": int(
                      declined_info.get("scenes_without_record") or 0),
                  "interpolated_hits": len(interp_hits),
                  "scenes_unaudited": len(skipped), "broken": list(broken)[:3]}
        if declined_hits:
            record["declined_ctx"] = [
                f"s{r.get('scene_id')}『…{r.get('ctx', '')}…』" for r in declined_hits[:6]]
        if audit is not None:
            record["floor_seconds"] = (audit.get("summary") or {}).get("absolute_floor_seconds")
        self.state.data["pause_gate"] = record
        if verdict == "PASS":
            print(f"  [PAUSE-GATE] PASS｜标点位点全部 ≥ 下限（实测 {record['absolute_hits']} 处命中已清零）")
            return True
        if verdict == "NOT_APPLICABLE":
            return True
        if declined_hits:
            # 执行侧逐条落了拒插读数（切点量到语音）：这既不是"跑干净了"也不是"漏治"，
            # 必须在放行行里点名，否则读数一放行就只剩"已放行"三个字。
            print(f"  [PAUSE-GATE] 拒插位点 {len(declined_hits)} 处：执行侧量到切点是说话声，"
                  "插入即在语音里开洞（＝成片里的断口/杂音），故按未测归因：")
            for _line in record.get("declined_ctx") or []:
                print(f"    · {_line}")
            if len(declined_hits) > len(record.get("declined_ctx") or []):
                print(f"    · …其余 {len(declined_hits) - len(record['declined_ctx'])} 处见 _pause_audit.json")
            if record["declined_scenes_without_record"]:
                print(f"    另 {record['declined_scenes_without_record']} 场的 manifest 无拒插记录"
                      "（旧记录）——那部分不按拒插读")
        if verdict == "UNTESTED" and self.accept_pause_untested:
            record["decision"] = "untested_accepted"
            record["accept_flag"] = "--accept-pause-untested"
            print(f"  [PAUSE-GATE] UNTESTED 已放行（--accept-pause-untested）："
                  f"插值位点 {record['interpolated_hits']}、拒插位点 {record['declined_hits']}、"
                  f"未量场 {record['scenes_unaudited']}"
                  f"——放行只覆盖未测面，FAIL 永不可放行")
            return True
        why = {"FAIL": "实测时刻的低于下限位点仍在——句内停顿强制面没把它治好"
                       f"（{record['measured_hits']} 处，逐条见 _pause_audit.json）",
               "UNTESTED": f"无从裁定：插值时刻 {record['interpolated_hits']} 处"
                           f"／拒插 {record['declined_hits']} 处"
                           f"／未走 asr_forced 的场 {record['scenes_unaudited']} 个"
                           f"／取数断链 {len(broken)} 条"}[verdict]
        print(f"  [PAUSE-GATE] {verdict}：{why}")
        if verdict == "UNTESTED":
            print("    确需按未测放行：--accept-pause-untested（留痕 state.pause_gate.decision）")
        else:
            print("    修法：改写该处旁白，或按 --emit-declarations 的候选写 pause_marks 声明；"
                  "本面不接受放行开关（FAIL 永不可放行）")
        self._fail("timeline", f"句内停顿裁定 {verdict}", PAUSE_GATE_FAILED)
        return False

    def _record_timeline_run(self, new_dur):
        """时间轴运行历史登记 + 非收敛漂移告警（P1 整改，prefab 复盘根因3）。

        教训：prefab 项目总时长三连漂移 618.9→621.7→623.8s（margin 参数分叉 +
        人工干预），每次漂移触发 30-40 分钟级全量重渲染。现连续两次时间轴结果
        相差 >0.5s 即显式告警，提醒先确认参数权威源与变更来源再继续。
        历史落在 pipeline_state.timeline_runs，完工报告可追溯。
        """
        try:
            new_dur = float(new_dur)
        except (TypeError, ValueError):
            return
        history = self.state.data.setdefault("timeline_runs", [])
        if history:
            try:
                prev_dur = float(history[-1].get("duration", 0))
            except (TypeError, ValueError):
                prev_dur = 0.0
            if prev_dur > 0:
                delta = new_dur - prev_dur
                if abs(delta) > 0.5:
                    print(f"  [DRIFT-WARNING] 时间轴不收敛：{prev_dur:.1f}s → {new_dur:.1f}s ({delta:+.1f}s)")
                    print("    每次漂移都会触发下游 render 全量重渲（30-40分钟级成本）。")
                    print("    请确认：shrink-margin 是否来自同一权威源（audio_sync_rules.json）、")
                    print("    narration/HTML 是否确有变更、config 是否被手工修改过。")
        history.append({"at": datetime.now().isoformat(), "duration": round(new_dur, 1)})
        self.state.save()

    def _budget_gate_ok(self):
        """时长预算门禁（2026-08-05 wp 批次复盘 P0）。

        教训：wp 批次 2/4 视频超 240s 预算（253.0s/248.9s），因预算约束未进入
        门禁声明面，完工报告盖章 VALIDATED 13/13 后才被人工发现，各付出一次
        约 25 分钟全链返工。现在：config 声明 duration_budget（{seconds,
        enforcement: soft|hard}）即启用；未声明 = 门禁不生效（零副作用）。
        检查点设在 timeline 步末尾——权威时长刚确定、渲染尚未开始，拦截成本<1s，
        挽回的是单次 ~13 分钟渲染 + 交付后返工。
        soft（默认）：超限阻断，需 --accept-over-budget 显式放行并在 state 留痕
        （超预算≠不合格，处置是业务决策）；hard：超限直接 FAIL。
        参数语义权威源：audio_sync_rules.duration_budget。

        留痕分工：`budget_decision` 只在**显式放行**时写入（决策事实，一条）；
        `duration_budget_check` 记录**检查点是否真的评估过**及其结论（within_budget /
        not_adjudicated / over_budget_accepted），使门禁可证真。放行分支两键同轮
        写入（2026-09-21 Lint② 补写后不再互斥：前者答"谁放行了"，后者答"门禁跑过
        且结论为何"）。未声明预算与 quick_fix 保持零副作用。
        """
        if self.quick_fix:
            return True
        spec = self.config.get("duration_budget") or {}
        try:
            budget = float(spec.get("seconds", 0) or 0)
        except (TypeError, ValueError):
            budget = 0.0
        if budget <= 0:
            return True
        try:
            actual = float(self.config.get("video_duration", 0) or 0)
        except (TypeError, ValueError):
            actual = 0.0
        enforcement = str(spec.get("enforcement", "soft")).lower()
        # 通过路径同样留痕：否则"state 无记录"既不能证真也不能证伪（2026-09-01 盘查）
        if actual <= 0:
            self._record_budget_check("not_adjudicated", 0.0, budget, enforcement)
            print(f"  [BUDGET] 无法裁定：config video_duration 缺失或为 0，"
                  f"未与预算 {budget:.0f}s 比较 [enforcement={enforcement}]")
            return True
        if actual <= budget:
            self._record_budget_check("within_budget", actual, budget, enforcement)
            print(f"  [BUDGET] OK: actual {actual:.1f}s ≤ budget {budget:.0f}s "
                  f"[enforcement={enforcement}]")
            return True

        over = actual - budget
        msg = (f"Duration budget exceeded: actual {actual:.1f}s > "
               f"budget {budget:.0f}s (+{over:.1f}s)")
        if enforcement == "hard":
            print(f"  ERROR: {msg} [enforcement=hard]")
            print("  定点修复指引：从最长场景精简旁白后重跑流水线（tts/timeline 自动重算）。")
            self.state.mark_failed("timeline", msg, error_code=VERIFY_FAILED)
            return False
        if self.accept_over_budget:
            self.state.data["budget_decision"] = {
                "decision": "accepted",
                "actual_seconds": round(actual, 1),
                "budget_seconds": budget,
                "at": datetime.now().isoformat(),
            }
            # Lint②（2026-09-21）：放行分支同样完成了评估动作，结论键必须留痕——
            # 与 _duration_consistency_ok"全出口单点留痕"同口径，改注释即反向豁免。
            # 不另起 save()：_record_budget_check 落盘时连带 budget_decision 一并写入。
            self._record_budget_check("over_budget_accepted", actual, budget, enforcement)
            print(f"  [BUDGET] {msg} — --accept-over-budget 显式放行，决策已记录")
            return True
        print(f"  BLOCKED: {msg} [enforcement=soft]")
        print("  超预算≠不合格，请做显式决策：")
        print("    1. 接受当前时长 → 追加 --accept-over-budget 重跑（上游步骤命中缓存）")
        print("    2. 精简至预算内 → 修改旁白后正常重跑")
        self.state.mark_failed("timeline", msg, error_code=VERIFY_FAILED)
        return False

    def _record_budget_check(self, decision, actual, budget, enforcement):
        """时长预算检查点的执行留痕（使"门禁跑过"成为可核证据，而非仅凭无记录反推）"""
        self.state.data["duration_budget_check"] = {
            "decision": decision,
            "actual_seconds": round(actual, 1) if actual > 0 else None,
            "budget_seconds": budget,
            "enforcement": enforcement,
            "at": datetime.now().isoformat(),
        }
        self.state.save()

    def _render_metrics(self) -> Dict[str, Any]:
        """渲染成本度量节（render_metrics）的读写入口，度量先行（2026-08-19）。

        字段：full_render_attempts（全量渲染尝试次数，含失败/中断）、
        full_render_total_seconds（累计成功+失败的全量渲染墙钟耗时）、
        scene_patch_attempts / scene_patch_hits、watchdog_kills。
        数据同时服务预算门禁判定与完工报告成本透出；真实基线校准阈值靠它积累。
        A4 增补自动执行区间分账（仍住同一节，不另立成本台账）：
        phase_totals_seconds 累计 external_render/pre_measurement/state_and_backup/
        recovery_wait；last_render_phases_seconds 为最近一次全量渲染序列分项；
        last_pre_measurement 记录前置三工具的耗时/复用/取数计数。
        """
        metrics = self.state.data.get("render_metrics")
        if not isinstance(metrics, dict):
            metrics = {
                "full_render_attempts": 0,
                "full_render_total_seconds": 0.0,
                "delivery_round_attempts": 0,
                "scene_patch_attempts": 0,
                "scene_patch_hits": 0,
                "watchdog_kills": 0,
            }
            self.state.data["render_metrics"] = metrics
        metrics.setdefault("phase_totals_seconds", {
            "external_render": 0.0, "pre_measurement": 0.0,
            "state_and_backup": 0.0, "recovery_wait": 0.0})
        metrics.setdefault("last_render_phases_seconds", {
            "external_render": 0.0, "pre_measurement": 0.0,
            "state_and_backup": 0.0, "recovery_wait": 0.0})
        return metrics

    def _record_render_phase(self, phase: str, seconds: float, detail=None) -> None:
        """把自动执行区间耗时记入既有 render_metrics（累计 + 最近一次分项）。"""
        metrics = self._render_metrics()
        if not isinstance(metrics, dict):
            return
        totals = metrics.get("phase_totals_seconds")
        if not isinstance(totals, dict):
            totals = {}
        totals[phase] = round(float(totals.get(phase, 0.0)) + max(0.0, float(seconds)), 3)
        metrics["phase_totals_seconds"] = totals
        last = metrics.get("last_render_phases_seconds")
        if not isinstance(last, dict):
            last = {"external_render": 0.0, "pre_measurement": 0.0,
                    "state_and_backup": 0.0, "recovery_wait": 0.0}
        last[phase] = round(float(last.get(phase, 0.0)) + max(0.0, float(seconds)), 3)
        metrics["last_render_phases_seconds"] = last
        if isinstance(detail, dict):
            pre = metrics.get("last_pre_measurement")
            if not isinstance(pre, dict):
                pre = {}
            pre.update(detail)
            metrics["last_pre_measurement"] = pre
        try:
            self.state.save()
        except Exception:  # noqa: BLE001
            pass

    def _observation_identity(self, kind: str) -> Dict[str, Any]:
        """观察证据输入身份（HTML/时间/素材/画布/判据/浏览器驱动）；取数失败即不可复用。"""
        try:
            import content_vacuum_precheck as cv
            return cv.observation_identity(kind, self.source_dir / "index.html")
        except Exception as e:  # noqa: BLE001
            return {"digest": "identity-error:%s" % type(e).__name__,
                    "error": str(e)[:120]}

    @staticmethod
    def _identity_matches(entry, ident) -> bool:
        if not isinstance(entry, dict) or not isinstance(ident, dict):
            return False
        prev = entry.get("identity")
        return (isinstance(prev, dict)
                and prev.get("digest") == ident.get("digest")
                and isinstance(ident.get("digest"), str)
                and not str(ident.get("digest")).startswith("identity-error:"))

    _RENDER_PORT_RETRY_MAX = 1
    _RENDER_PORT_RETRY_WAIT_SECONDS = 1.0
    _ERR_UNSAFE_PORT_RE = re.compile(r"net::ERR_UNSAFE_PORT(?:\s+at\s+https?://[^\s\"']+)?")

    def _classify_render_failure(self, log_path) -> Dict[str, Any]:
        """渲染失败分类：端口未开始工作 / 中途浏览器退出 / 内容失败 / 其他。

        ERR_UNSAFE_PORT 且页面未开始工作（page.goto failed / navigationFailures≥1 且无
        中途退出/内容失败证据）才归端口类；同一错误多行打印去重后只记一次尝试。
        日志不可读一律 unknown（不套用端口恢复）。
        """
        text = ""
        try:
            if log_path and Path(log_path).is_file():
                text = Path(log_path).read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if not text:
            return {"category": "unknown", "reason": "log-unavailable",
                    "error_signatures": [], "error_lines_count": 0,
                    "attempts_counted": 1}
        sigs = []
        uniq_lines = []
        for line in text.splitlines():
            if "ERR_UNSAFE_PORT" not in line:
                continue
            norm = re.sub(r"\s+", " ", line.strip())[:300]
            if norm not in uniq_lines:
                uniq_lines.append(norm)
        for m in self._ERR_UNSAFE_PORT_RE.findall(text):
            norm = re.sub(r"\s+", " ", m.strip())
            if norm not in sigs:
                sigs.append(norm)
        page_not_started = bool(
            "ERR_UNSAFE_PORT" in text
            and re.search(r"page\.goto failed|\"navigationFailures\"\s*:\s*[1-9]|"
                          r"Failed:\s*net::ERR_UNSAFE_PORT", text))
        mid_exit = bool(re.search(
            r"Target closed|Session closed|browser has disconnected|Protocol error|"
            r"Navigating frame was detached|TargetCloseError|browser process exited",
            text, re.I))
        content_fail = bool(re.search(
            r"CONTENT INVALID|blank frames|content gate|Empty video|empty frames",
            text, re.I))
        base = {"error_signatures": sigs, "error_lines_count": len(uniq_lines),
                "attempts_counted": 1}
        if "ERR_UNSAFE_PORT" in text and page_not_started and not mid_exit and not content_fail:
            return {"category": "unsafe_port_page_not_started",
                    "reason": "err-unsafe-port-page-not-started", **base}
        if mid_exit:
            return {"category": "browser_exit_mid_render",
                    "reason": "browser-exit-mid-render", **base}
        if content_fail:
            return {"category": "content_failure", "reason": "content-failure", **base}
        return {"category": "other", "reason": "unclassified", **base}

    def _scene_patch_route(self):
        """增量渲染触发裁定 → (attempt, verdict, reason)。

        2026-09-03 触发权内化：不再由 CLI opt-in 决定是否尝试。两条路径：
          ATTEMPT — 基线齐备（render_raw + scene_fingerprints.json），交白名单
                    分类器裁定 PATCH/FULL，失败自动降级全量；
          SKIPPED — --no-scene-patch 显式退出，或基线不齐（首渲/基线被清理）。
        SKIPPED 同样打印并写 state：旧实现跳过时零输出零留痕，于是"能力在位却
        零投产"在 29 份 pipeline_state 里表现为无记录，既不能证真也不能证伪。
        """
        if getattr(self, "no_scene_patch", False):
            return False, "SKIPPED", "opt-out(--no-scene-patch)"
        missing = [p.name for p in (self.render_raw, self.sidecar_path) if not p.exists()]
        if missing:
            return False, "SKIPPED", f"no-baseline({'+'.join(missing)})"
        return True, "ATTEMPT", "baseline-present"

    def _read_patch_verdict(self):
        """读取分类器写盘的裁定（scene_patch_verdict.json）。

        以文件为数据源而非解析 stdout：调用前已删除旧文件，故在场即本次产物。
        读不到（脚本早退/写盘失败）返回 None，调用方退回退出码语义。
        """
        try:
            with open(self.patch_verdict_path, "r", encoding="utf-8") as f:
                rec = json.load(f)
            return rec if isinstance(rec, dict) else None
        except (OSError, json.JSONDecodeError):
            return None

    def _record_deadline_salvage(self, rc, watcher):
        """收尾超时杀进程后保留产物的留痕（只登记事实，不裁定成片可用性）。

        没有这条留痕，"非零退出的渲染被接受"就只剩控制台一行，交付后（日志不入
        git）无从追溯——与 2026-09-01 修 duration_budget 通过路径留痕同族。
        `decided_by` 点名真正裁定产物去留的判据，防止把本方法读成"放行"。
        """
        self.state.data["render_deadline_salvage"] = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "child_exit_code": rc,
            "post_capture_tail_seconds": watcher.post_capture_tail_seconds,
            "post_capture_limit_seconds": watcher.post_capture_limit_seconds,
            "stdout_pct_at_stand_down": watcher._stood_down_pct,
            "artifact_bytes": (self.render_raw.stat().st_size
                               if self.render_raw.exists() else None),
            "decided_by": "media_qa_gate.inspect_frame_content (render step) + step_verify duration consistency",
        }
        self.state.save()

    def _record_scene_patch(self, verdict, reason, outcome=None):
        """裁定留痕：state.scene_patch（本次）+ render_metrics 计数（累计）。

        计数口径：attempts 仅在真实调用分类器时自增——SKIPPED 不计入，否则
        "基线不齐"会把命中率稀释成无意义数字；hits 为 PATCH 成功落地次数。
        FULL 不是失败：变更落在白名单外（改样式/改时间轴/改旁白）时全量渲染
        才是正确裁定，故留痕的目的是让裁定分布可解释，而非追求命中率。
        """
        metrics = self._render_metrics()
        record = {
            "at": datetime.now().isoformat(timespec="seconds"),
            "verdict": verdict,
            "reason": reason,
            "outcome": outcome,
            "attempts": int(metrics.get("scene_patch_attempts", 0)),
            "hits": int(metrics.get("scene_patch_hits", 0)),
        }
        self.state.data["scene_patch"] = record
        self.state.save()
        return record

    def _pre_render_duration_consistent(self) -> bool:
        """渲染前时长一致性预检（2026-08-23 复盘 🟢）。

        教训：run2 的 adjust_timeline 把 HTML 静默回退基线（160.6→150s）后判定
        "零调整"，HTML 与 config 永久分叉，渲染后时长验证才发现，浪费 45 分钟
        全量渲染。渲染预算门禁是最后防线而非预防线——本预检 O(1) 完成，在昂贵
        渲染启动前拦截分叉。检查项：HTML data-duration == config video_duration；
        --force 绕过（语义同 HARD_GATES）。

        容差唯一权威源 `audio_sync_rules.json → duration_consistency.
        pre_render_max_diff_seconds`（2026-11-17：从脚本字面量 0.1 收进配置，
        与 adjust_timeline 零调整分支的收敛阈 zero_adjust_resync_seconds 同节
        分键——两侧收敛面不同，0.1 是渲染前放行线、0.05 是 timeline 写回触发线）。
        fail-closed：规则取不回即阻断并点名，不得由"配置断链"读成放行——
        无从裁定的分叉与真实分叉在渲染代价上等价。
        """
        if self.force:
            return True
        try:
            html_text = (self.source_dir / "index.html").read_text(encoding="utf-8")
        except OSError:
            return True  # HTML 缺失由 preflight 覆盖，此处不重复裁定
        m = re.search(r'data-duration="([\d.]+)"', html_text)
        if not m:
            return True
        try:
            html_dur = float(m.group(1))
            cfg_dur = float(self.config.get("video_duration") or 0)
        except (TypeError, ValueError):
            return True
        tol = None
        try:
            tol = float(self.audio_sync_rules["duration_consistency"]
                        ["pre_render_max_diff_seconds"])
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            msg = (f"Pre-render duration tolerance unreadable: {exc} — "
                   f"expected audio_sync_rules.json duration_consistency."
                   f"pre_render_max_diff_seconds")
            self.state.mark_failed("render", msg, error_code=VERIFY_FAILED)
            print(f"  BLOCKED: 渲染前时长容差取不回（audio_sync_rules.json → "
                  f"duration_consistency.pre_render_max_diff_seconds 缺键或非法）")
            print("  无从裁定的分叉与真实分叉在渲染代价上等价——修复配置后 --resume。")
            return False
        if cfg_dur > 0 and abs(html_dur - cfg_dur) >= tol:
            msg = (f"Pre-render duration divergence: HTML data-duration={html_dur}s vs "
                   f"config video_duration={cfg_dur}s — blocked before expensive render")
            self.state.mark_failed("render", msg, error_code=VERIFY_FAILED)
            print(f"  BLOCKED: HTML 总时长 ({html_dur}s) ≠ config video_duration ({cfg_dur}s)")
            print("  渲染是终点验证手段不是调试工具——分叉的时间轴不值得一次全量渲染。")
            print("  恢复：--resume 重跑 timeline 步——其零调整守卫会把 data-duration")
            print("  自洽重写为本轮权威值（与 config 同源同一舍入点），两侧收敛后渲染照常。")
            print("  （旧指令「删 index.html.bak/.hash 重跑」已废弃：重跑只会再写出")
            print("  同样两个值，循环无解——2026-11-17 生产实证。）")
            return False
        return True

    def _record_render_env_check(self, entry: Dict[str, Any]) -> None:
        """渲染副本实测检查点的唯一写盘点（三态：ok / not_adjudicated / blocked|accepted）。

        与 `_record_duration_check`/`_record_budget_check` 同族——通过路径也留痕，使"这个检查点
        跑过且结论为何"成为 state 里的正证据，而不是由"查不到记录"反推（该反推分不清
        "跑过且干净"与"没跑成"，2026-09-01 与 2026-09-21 两次同族修复即为此）。
        """
        entry.setdefault("at", datetime.now().isoformat(timespec="seconds"))
        self.state.data["render_env_check"] = entry
        self.state.save()

    def _render_env_gate_ok(self) -> bool:
        """渲染副本实测门禁（2026-10-09，据消费侧两份致命日志；判据住 render_env_sentinel.py）。

        存在理由：宿主重置托管 Node 目录后，`npx hyperframes` 解析到的那份副本可能整包缺原生
        依赖——`dist/cli.js` 静态 import esbuild，import 期即崩，而版本号照印。一手证据（消费侧
        10-09）：`ERR_MODULE_NOT_FOUND: Cannot find package 'esbuild' …`、`Could not load the
        "sharp" module using the win32-x64 runtime`，两次均在 3s 内 exit 1。此前本仓看见该形态的
        唯一时刻是渲染子进程退出之后——一次 30-40 分钟白跑；哨兵脚本虽在位，却没有任何常驻消费者
        （2026-10-09 现读：`render_env_sentinel` 在 pipeline_runner/preflight_check/
        enhance_video_audio 内命中 0 处，条文属"记得跑"式约束）。

        位点选 step_render 起跑前而非 preflight_check：render 步指纹登记面＝config＋html＋
        render_rules.json，**不含 pipeline_runner.py 自身**，故本接线零指纹冲击；而 preflight
        的指纹登记了脚本自身，接入即触发全仓预检重跑（代价更高，且默认模式那句 FAIL 说的是
        "别升 0.8.x"，照字面接会误拦正常交付——本门禁只消费 `--check-render-env` 模式的裁定）。

        阻断范围：只由 FAIL 阻断（副本坏＝渲染必炸，修复动作明确＝重装钉住版）。UNTESTED 属
        取数未成（npx／npm／node 有一条不通），按四态纪律点名不阻断——把"没测成"当成"不合格"
        会把离线与异机环境一律拦死，那不在本判据射程内。空壳原生二进制（advisory 腿）同样不阻断：
        本仓全局 0.7.52 即带空壳 esbuild，同一副本 10-07 22:03 完成过全量渲染出片。
        """
        detail: Dict[str, Any] = {"source": "render_env_sentinel --check-render-env"}
        try:
            import render_env_sentinel as res
        except (ImportError, OSError) as e:
            print(f"  [RENDER-ENV] 未测：哨兵模块取不回（{type(e).__name__}: {e}）——不阻断，点名即可")
            detail.update({"decision": "not_adjudicated", "reason": f"import:{e}"})
            self._record_render_env_check(detail)
            return True
        try:
            # copy_cwd＝渲染命令将来用的那个目录（下方 step_render 的 _run(cwd=self.source_dir)）。
            # npx 的解析结果随 cwd 变，不传就成了"在流水线的工作目录问、在 HTML 项目目录渲染"，
            # 两份副本可能不同名——那正是本判据要抓的形态，不能由取数面自己造出来。
            result = res.evaluate(check_render_env=True, copy_cwd=str(self.source_dir))
        except (RuntimeError, ValueError, OSError) as e:
            # 阈值权威源断链（缺节缺键）按未测处理：判据读不回时不得由流水线自带的第二份
            # 默认值裁定，那等于把配置断链读成"阈值恰好等于旧值"（A06 同族）。
            print(f"  [RENDER-ENV] 未测：哨兵阈值源不可用（{e}）——不阻断")
            detail.update({"decision": "not_adjudicated", "reason": f"rules:{e}"})
            self._record_render_env_check(detail)
            return True

        legs = {o["name"]: o for o in result["outcomes"]}
        deciding = [o for o in result["outcomes"] if o.get("adjudicates", True)]
        entry_leg = legs.get("render_copy_entry_loadable") or {}
        detail.update({
            "verdict": result["verdict"],
            "resolved_version": entry_leg.get("version"),
            "probe_cwd": entry_leg.get("probe_cwd"),
            "pinned_version": result["rules"]["pinned_version"],
            "leg_status": {o["name"]: o["status"] for o in deciding},
            "hollow_native_packages": list(
                (legs.get("render_copy_native_binaries") or {}).get("hollow") or []),
            "copy_source_mismatch": bool(
                (legs.get("render_copy_native_deps") or {}).get("copy_source_mismatch")),
        })
        for o in deciding:
            print(f"  [RENDER-ENV] {o['name']}: {o['status']} — {o['reason']}")
        hollow = detail["hollow_native_packages"]
        if hollow:
            print(f"  [RENDER-ENV] advisory 空壳原生包：{', '.join(hollow)}"
                  f"（不影响 render 的 import 面，影响调用它的子命令）")
        if detail["copy_source_mismatch"]:
            print("  [RENDER-ENV] 注：原生依赖腿取的是 npm root -g 那份，与渲染解析到的那份"
                  "不同名——两非同一副本，该腿读数只描述前者")

        if result["verdict"] != gs.FAIL:
            detail["decision"] = "ok" if result["verdict"] == gs.PASS else "not_adjudicated"
            self._record_render_env_check(detail)
            if detail["decision"] == "ok":
                print(f"  [RENDER-ENV] OK：渲染副本可用（{detail['resolved_version']}"
                      f"＝pinned），开始渲染")
            else:
                print(f"  [RENDER-ENV] 裁定随 {result['verdict']}：本判据对本次渲染无从裁定，"
                      f"照常继续（不得读成已验证）")
            return True

        msg = (f"Render copy unusable: {entry_leg.get('reason') or result['verdict']} "
               f"(resolved={detail['resolved_version']}, pinned={detail['pinned_version']})")
        if self.force:
            print(f"  WARNING: {msg} — bypassed via --force")
            detail["decision"] = "bypassed_via_force"
            self._record_render_env_check(detail)
            return True
        if self.accept_render_env:
            prev = self.state.data.get("render_env_check") or {}
            if (isinstance(prev, dict) and prev.get("decision") == "accepted"
                    and prev.get("resolved_version") == detail.get("resolved_version")):
                return True   # 同一副本本轮已放行（--resume 复用结论），不重复留痕
            detail.update({"decision": "accepted", "reason": "explicit --accept-render-env"})
            self._record_render_env_check(detail)
            print(f"  [RENDER-ENV] {msg} — --accept-render-env 显式放行，决策已记录")
            return True
        detail["decision"] = "blocked"
        self._record_render_env_check(detail)
        print(f"  BLOCKED: {msg} [verdict=FAIL]")
        print(f"  渲染副本的入口加载不了，跑满全量渲染也只会得到一次失败退出。处置：")
        print(f"    1. 在 `npm root -g` 指向的那份上重装钉住版 → "
              f"npm install -g hyperframes@{detail['pinned_version']}")
        print("    2. 崩的是 import 期（ERR_MODULE_NOT_FOUND／原生模块抛错）时，先确认宿主"
              "托管 Node 目录未被重置，再重装")
        print("    3. 明知副本有问题仍要继续 → 追加 --accept-render-env（决策留痕）")
        self.state.mark_failed("render", msg, error_code=GATE_BLOCKED)
        return False

    def _render_budget_gate_ok(self) -> bool:
        """渲染成本预算门禁（2026-08-19，P1 渲染成本治理）。

        检查点设在全量渲染启动前——**单个交付轮内**全量渲染尝试次数达到
        render_rules.render_budget.max_full_renders 后拦截。2026-10-24 客观口径
        修正：旧实现按项目累计计数，长寿命项目在第 6 轮修订时必然撞线，5 次
        `--accept-over-render` 全仓实测全是这种"正常修订"，放行已不再表示异常。
        现改为按轮计数（completion_report VALIDATED 后归零）；累计值仍写
        render_metrics.full_render_attempts，只作成本台账、不参与拦截。
        prefab 批次复盘"3 次 40 分钟级重渲 + 9 小时失败收尾"——同一轮第 3 次
        之后问题已不是渲染能解决的，必须停下来定点诊断。
        soft（默认）：阻断，需 --accept-over-render 显式放行并留痕
        state.render_budget_decision；hard：直接 FAIL。
        参数语义权威源：render_rules.render_budget。scene-patch/quick-fix 不计入。
        """
        budget = self.render_rules.get("render_budget")
        if not isinstance(budget, dict):
            return True
        max_renders = budget.get("max_full_renders")
        if not isinstance(max_renders, int) or max_renders < 1:
            return True
        _metrics = self._render_metrics()
        attempts = int(_metrics.get("delivery_round_attempts", 0))
        cumulative = int(_metrics.get("full_render_attempts", 0))
        if attempts < max_renders:
            return True

        enforcement = str(budget.get("enforcement", "soft")).strip().lower()
        msg = (f"Render budget exhausted: {attempts}/{max_renders} full-render attempts "
               f"this delivery round (cumulative {cumulative}, "
               f"{_metrics.get('full_render_total_seconds', 0) / 60:.0f} min accumulated)")
        if self.force:
            print(f"  WARNING: {msg} — bypassed via --force (留痕 forced_run)")
            return True
        if enforcement == "hard":
            self.state.mark_failed("render", f"{msg} [enforcement=hard]",
                                   error_code=VERIFY_FAILED)
            return False
        decision = self.state.data.get("render_budget_decision")
        if self.accept_over_render and isinstance(decision, dict) \
                and decision.get("accepted") and decision.get("attempts") == attempts:
            return True
        if self.accept_over_render:
            self.state.data["render_budget_decision"] = {
                "accepted": True,
                "attempts": attempts,
                "cumulative_attempts": cumulative,
                "reason": "explicit --accept-over-render",
                "at": datetime.now().isoformat(),
            }
            self.state.save()
            print(f"  [BUDGET] {msg} — --accept-over-render 显式放行，决策已记录")
            return True
        print(f"  BLOCKED: {msg} [enforcement=soft]")
        print("  渲染次数超限通常意味着问题不在渲染本身——先定点诊断再决定：")
        print("    1. 诊断既往失败（日志见 过程产物/日志/，state 含 log_path）")
        print("    2. 确需继续 → 追加 --accept-over-render 重跑（决策留痕）")
        print("    3. 局部修订 → 优先 --quick-fix（不计入预算）；场景 div 内容级修订由增量渲染自动承接（同样不计入预算）")
        self.state.mark_failed("render", msg, error_code=VERIFY_FAILED)
        return False

    def _record_vacuum_precheck(self, entry: Dict[str, Any]) -> None:
        """空窗预判留痕唯一写盘点（PASS/UNTESTED/BLOCKED 三态均写）。

        与 `_record_duration_check`/`_record_budget_check` 同族：通过路径也留痕，
        使"这个检查点跑过且结论为何"成为 state 里的正证据，而不是由"查不到记录"
        反推——后者分不清"跑过且干净"与"没跑成"。
        """
        entry.setdefault("at", datetime.now().isoformat(timespec="seconds"))
        if getattr(self, "last_log_path", None):
            entry.setdefault("log_path", str(self.last_log_path))
        self.state.data["vacuum_precheck"] = entry
        self.state.save()

    def _vacuum_precheck_ok(self) -> bool:
        """全量渲染前空窗预判（2026-10-21 审计批，把判据接进生效路径）。

        存在理由（真实交付实证）：`content_vacuum_precheck.py` 的预判值与渲后
        `visual_boundary_check` 实测逐档吻合（build-expert-overview s7：预判
        0.311→0.522 vs 成片 27%→52%，±1%），但此前它只是手动入口、不在流水线里，
        于是同一形态白付两次全量渲染（1016s + 572s = 26.5 分钟）。本方法把已有
        判据前移到全量渲染启动前，不是新增一条观感门禁——渲后的 CONTENT VACUUM
        本来就是 FAIL 阻断，前移只省一次注定失败的渲染。

        三态归属（四态纪律）：
          PASS(0)      → 放行，留痕 decision=passed；
          UNTESTED(2)  → 放行并点名，留痕 decision=not_adjudicated——预判器取数未成
                         （无 Chrome、T 块无从推导等）不得读成"画面有问题"，也不得
                         读成"查过且干净"；
          FAIL(1)      → 阻断并 `_fail`，留痕 decision=blocked。预判器必要不充分
                         （曾与渲后门禁在 s13 上分叉），故给出 `--force` 知情放行出口，
                         与既有门禁的放行语义一致。

        位点：全量渲染分支内、渲染预算门禁之后、备份 render_raw 之前。PATCH 分支
        不跑它：PATCH 只改场景内容且有自己的像素自校验，渲后 visual_check 仍兜底；
        把预判加到 PATCH 上会让每次小改动多付 40s 且收益未经验证。

        指纹面：本判据**刻意不登记**进 render 步输入。它是拦截器，不改变渲染产物；
        改预判逻辑后，下一轮需要全量渲染时自然会用新判据，已通过的缓存无需作废。
        （这与"判据文件影响该步结论就必须登记"不同：登记面问的是产物内容是否可能
        不同，本判据只决定要不要启动渲染。）
        """
        detail: Dict[str, Any] = {"source": "content_vacuum_precheck.py"}
        ident = self._observation_identity("vacuum_precheck")
        detail["identity"] = ident
        if self.force:
            detail.update({"decision": "bypassed_via_force"})
            self._record_vacuum_precheck(detail)
            print("  [VACUUM-PRECHECK] bypassed via --force")
            return True
        script = SCRIPTS / "content_vacuum_precheck.py"
        html = self.source_dir / "index.html"
        if not script.exists() or not html.exists():
            detail.update({"decision": "not_adjudicated",
                           "reason": "script-or-html-missing"})
            self._record_vacuum_precheck(detail)
            print("  [VACUUM-PRECHECK] UNTESTED — 脚本或 HTML 不在位，本判据未执行（不阻断）")
            return True
        prev = self.state.data.get("vacuum_precheck")
        if (self._identity_matches(prev, ident)
                and prev.get("decision") in ("passed", "blocked")
                and ((prev.get("decision") == "passed" and prev.get("exit_code") == 0)
                     or (prev.get("decision") == "blocked" and prev.get("exit_code") == 1))):
            reused = dict(prev)
            reused["identity"] = ident
            reused["reused"] = True
            reused["reused_at"] = datetime.now().isoformat(timespec="seconds")
            self._record_vacuum_precheck(reused)
            if reused["decision"] == "passed":
                print("  [VACUUM-PRECHECK] REUSE — 输入身份一致，复用既有可信判定"
                      "（未重跑取数）")
                return True
            msg = ("Content vacuum precheck failed before full render — a scene's main "
                   "content enters too late (same criterion as visual_boundary_check "
                   "CONTENT VACUUM). Full render skipped; fix the scene or use --force.")
            self.state.mark_failed("render", msg, error_code=VERIFY_FAILED)
            print("  BLOCKED: 空窗预判未通过（复用既有阻断判定，未重跑取数）——"
                  "渲后 visual_boundary_check 也会判 FAIL，本次全量渲染已省下。")
            return False

        stats_path = None
        tdir = getattr(self, "temp_dir", None)
        if tdir:
            try:
                Path(tdir).mkdir(parents=True, exist_ok=True)
                stats_path = Path(tdir) / "_cvp_precheck_stats.json"
            except OSError:
                stats_path = None
        if stats_path is not None:
            try:
                stats_path.unlink()
            except OSError:
                pass
        cmd = [str(VENV_PYTHON), str(script), str(html)]
        if stats_path is not None:
            cmd += ["--stats-json", str(stats_path)]
        rc = self._run(
            cmd,
            cwd=str(SCRIPTS), env=self.env, desc="content vacuum precheck"
        )
        if stats_path is not None and stats_path.is_file():
            try:
                st = json.loads(stats_path.read_text(encoding="utf-8"))
                detail.update({"browser_launches": st.get("browser_launches"),
                               "samples": st.get("samples"),
                               "session_mode": st.get("session_mode")})
            except (OSError, json.JSONDecodeError):
                pass
        detail["exit_code"] = rc
        if rc == 0:
            detail["decision"] = "passed"
            self._record_vacuum_precheck(detail)
            print("  [VACUUM-PRECHECK] PASS — 无场景预判为空窗，继续渲染")
            return True
        if rc == 2 or rc < 0:
            detail.update({"decision": "not_adjudicated",
                           "reason": "precheck-untested-or-launch-failed"})
            self._record_vacuum_precheck(detail)
            print("  [VACUUM-PRECHECK] UNTESTED — 预判取数未成（原因见上），"
                  "不阻断；不得读成已验证")
            return True

        detail["decision"] = "blocked"
        self._record_vacuum_precheck(detail)
        msg = ("Content vacuum precheck failed before full render — a scene's main "
               "content enters too late (same criterion as visual_boundary_check "
               "CONTENT VACUUM). Full render skipped; fix the scene or use --force.")
        self.state.mark_failed("render", msg, error_code=VERIFY_FAILED)
        print("  BLOCKED: 空窗预判未通过——渲后 visual_boundary_check 也会判 FAIL，"
              "本次全量渲染已省下。")
        print("  预判器必要不充分；若已人工确认画面无空窗，可追加 --force 放行并留痕。")
        return False

    def _record_presence(self, entry: Dict[str, Any]) -> None:
        """在场读数留痕唯一写盘点（PASS/UNTESTED/N/A 与点名态均写）。"""
        entry.setdefault("at", datetime.now().isoformat(timespec="seconds"))
        self.state.data["presence_check"] = entry
        self.state.save()

    def _presence_note(self) -> None:
        """全量渲染前跑一次内容在场观测，只点名不阻断。

        为何不是门禁（实测而非取舍声明，全文见 `presence_check.py` 模块 docstring）：
        全仓 49 支可测项目里 3 支各判出 1 处死块，其中 `build-expert-overview` 已有 3 次
        登记交付。一条会当场判红既有验收通过交付的判据不能升为阻断；升格前置只有一条，
        写在那个脚本里，不在这里复述。

        指纹面：刻意不进 render 步输入——它不改渲染产物，登记进去会让"改判据文案"
        这种操作作废一次全量渲染缓存（与 `_vacuum_precheck_ok` 同一理由）。
        """
        detail: Dict[str, Any] = {"source": "presence_check.py"}
        ident = self._observation_identity("presence")
        detail["identity"] = ident
        script = SCRIPTS / "presence_check.py"
        html = self.source_dir / "index.html"
        if not script.exists() or not html.exists():
            detail.update({"verdict": "UNTESTED", "reason": "script-or-html-missing"})
            self._record_presence(detail)
            print("  [PRESENCE] UNTESTED — 脚本或 HTML 不在位，本读数未执行（不得读成已验证）")
            return
        prev = self.state.data.get("presence_check")
        if (self._identity_matches(prev, ident)
                and prev.get("verdict") in (gs.PASS, gs.NOT_APPLICABLE)
                and isinstance(prev.get("lines"), list)):
            reused = dict(prev)
            reused["identity"] = ident
            reused["reused"] = True
            reused["reused_at"] = datetime.now().isoformat(timespec="seconds")
            self._record_presence(reused)
            print("  [PRESENCE] REUSE — 输入身份一致，复用既有读数（未重跑取数）")
            for line in reused["lines"]:
                print("  " + str(line))
            return
        import presence_check as pc
        try:
            r = subprocess.run(
                [str(VENV_PYTHON), str(script), str(html), "--json"],
                cwd=str(SCRIPTS), env=self.env, capture_output=True,
                text=True, encoding="utf-8", errors="replace", timeout=300)
            data = json.loads(r.stdout[r.stdout.index("{"):])
        except Exception as e:  # noqa: BLE001
            detail.update({"verdict": "UNTESTED",
                           "reason": "launch-or-parse-failed: %s" % str(e)[:80]})
            self._record_presence(detail)
            print("  [PRESENCE] UNTESTED — 取数断链：%s（不阻断，不得读成已验证）"
                  % str(e)[:80])
            return
        detail.update({"verdict": data.get("status"),
                       "dead_blocks": data.get("dead_blocks", 0),
                       "absent": data.get("absent", 0),
                       "total": data.get("total", 0),
                       "untested": data.get("untested", []),
                       "blocks": [x.get("samples_blocks") for x in data.get("scenes", [])
                                  if x.get("dead_blocks")]})
        detail["lines"] = pc.format_lines(data)
        detail["browser_launches"] = data.get("browser_launches")
        detail["sample_points"] = data.get("sample_points")
        self._record_presence(detail)
        for line in detail["lines"]:
            print("  " + line)

    def _record_vacuum_head(self, entry: Dict[str, Any]) -> None:
        """场头读数留痕唯一写盘点（OBSERVED/UNTESTED 均写，与 _record_presence 同族）。"""
        entry.setdefault("at", datetime.now().isoformat(timespec="seconds"))
        self.state.data["vacuum_head_check"] = entry
        self.state.save()

    def _vacuum_head_note(self) -> None:
        """全量渲染前跑一次场头低占用观测，只读数不阻断（2026-11-11 复盘批）。

        存在理由：深色底片"场头只有标题、正文 stagger 未起"在裸片上即黑场，终检
        no_black_frame_with_subtitle 会 FAIL，但那是约 20 分钟渲染之后；既有两条
        零渲染腿（主模式两点取样 / --boundaries 的"占用恰为 0"）都看不见该形态
        （实测帧占用 0.0149 非 0）。本面把场头 0~4s 占用前移到渲染前供作者对照入场锚。

        为何不是门禁：占用量无跨项目一致语义（深色底与浅色底在同一 pix_th 下不可比），
        与 frame_occupancy / choreography_profile 同档；升格前置沿用 2026-10-10 常设裁定。

        指纹面：刻意不进 render 步输入——它不改渲染产物（与 _vacuum_precheck_ok 同理）。
        """
        import content_vacuum_precheck as cv
        detail: Dict[str, Any] = {"source": "content_vacuum_precheck.py --heads"}
        ident = self._observation_identity("vacuum_heads")
        detail["identity"] = ident
        script = SCRIPTS / "content_vacuum_precheck.py"
        html = self.source_dir / "index.html"
        if not script.exists() or not html.exists():
            detail.update({"verdict": "UNTESTED", "reason": "script-or-html-missing"})
            self._record_vacuum_head(detail)
            print("  [VACUUM-HEAD] UNTESTED — 脚本或 HTML 不在位，本读数未执行（不得读成已验证）")
            return
        prev = self.state.data.get("vacuum_head_check")
        if (self._identity_matches(prev, ident)
                and prev.get("verdict") == "OBSERVED"
                and isinstance(prev.get("data"), dict)
                and prev["data"].get("status") == "OBSERVED"):
            reused = dict(prev)
            reused["identity"] = ident
            reused["reused"] = True
            reused["reused_at"] = datetime.now().isoformat(timespec="seconds")
            self._record_vacuum_head(reused)
            print("  [VACUUM-HEAD] REUSE — 输入身份一致，复用既有读数（未重跑场头采样）")
            for line in cv.format_head_lines(reused["data"]):
                print("  " + line)
            return
        r = None
        # 超时上限与 content_vacuum_precheck.SESSION_CAPTURE_TIMEOUT 单源（900s）：
        # 13 场 × 9 帧 = 117 个场头采样点（单会话内多时刻；旧逐帧路径为 117 次启动），
        # 实测空闲约 1 分钟、与另一条线的全量渲染并发时超过 300s（旧上限在此判
        # UNTESTED，读数白丢）。
        try:
            r = subprocess.run(
                [str(VENV_PYTHON), str(script), str(html), "--heads", "--json"],
                cwd=str(SCRIPTS), env=self.env, capture_output=True,
                text=True, encoding="utf-8", errors="replace",
                timeout=cv.SESSION_CAPTURE_TIMEOUT)
            data = json.loads(r.stdout[r.stdout.index("{"):])
        except subprocess.TimeoutExpired:
            detail.update({"verdict": "UNTESTED",
                           "reason": "head-probe-timeout: 场头采样超过 900s 未返回"
                                     "（机器并发负载下截图变慢；本读数未执行）"})
            self._record_vacuum_head(detail)
            print("  [VACUUM-HEAD] UNTESTED — %s（不阻断，不得读成已验证）"
                  % detail["reason"])
            return
        except Exception as e:  # noqa: BLE001
            # 断链原因须点名断在哪条腿：只报解析异常会把真实 stderr 顶替掉
            tail = ((r.stderr or "").strip().splitlines() or [""])[-1][:120] if r else ""
            detail.update({"verdict": "UNTESTED",
                           "reason": "launch-or-parse-failed: %s | rc=%s | %s"
                                     % (str(e)[:60], getattr(r, "returncode", "n/a"), tail)})
            self._record_vacuum_head(detail)
            print("  [VACUUM-HEAD] UNTESTED — 取数断链：%s（不阻断，不得读成已验证）"
                  % detail["reason"])
            return
        detail.update({"verdict": data.get("status"),
                       "min_cov_median": data.get("min_cov_median"),
                       "lowest": data.get("lowest", []),
                       "latest_rise": data.get("latest_rise", []),
                       "untested": data.get("untested", [])})
        detail["data"] = data
        detail["browser_launches"] = data.get("browser_launches")
        detail["samples"] = data.get("samples")
        detail["session_mode"] = data.get("session_mode")
        if data.get("reason"):
            detail["reason"] = data["reason"]
        self._record_vacuum_head(detail)
        for line in cv.format_head_lines(data):
            print("  " + line)

    # ── 技能版本身份（2026-10-10 根因批）────────────────────────────────
    # 存在理由：本仓所有对齐判据（--drift / 发布回执 / 双端点 ls-remote）都住在开发仓，
    # 消费者侧一个都没有——"我用的是哪一版技能"在消费者侧从未被定义，因此"落后"不可见，
    # 同步只能靠记性。实测形态：WorkBuddy 克隆的 `rev-list --left-right --count
    # HEAD...origin/main` 报 0/0，看着像已同步，而它的 origin/main 是**上次 fetch 留下的
    # 陈旧缓存**（真实落后 2 个提交）。只读本地缓存的落后计数会把"没去取真值"读成
    # "已确认一致"，正是本仓 A04 四态契约要防的形态。故读数必须同时给出缓存年龄，
    # 年龄超阈值即判 UNTESTED，不得由 0 推出"最新"。
    # 面：信息面，**永不阻断**（离线/无网/zip 安装都是合法终态）；不得接进任何交付判据。
    def _probe_skill_version(self, runner=None, stale_after_hours=None):
        """返回 {verdict, local_head, local_date, upstream, behind, upstream_age_hours, reason}。

        verdict 四态：PASS＝与已取回的 upstream 逐位一致且缓存新鲜；FAIL＝确认落后 N 提交；
        UNTESTED＝无 upstream／取数断链／缓存年龄超阈；NOT_APPLICABLE＝非 git 安装（zip 下载）。
        """
        import os
        # 四态词汇单源＝模块级 `import _gate_status as gs`（本文件 :53），不另取副本。
        rules = _load_delivery_gate_rules().get("skill_version") or {}
        if stale_after_hours is None:
            stale_after_hours = rules.get("upstream_stale_after_hours")
        if not isinstance(stale_after_hours, (int, float)) or stale_after_hours <= 0:
            return {"verdict": gs.UNTESTED, "reason":
                    "阈值断链：delivery_gate_rules.json → skill_version."
                    "upstream_stale_after_hours 缺失或非法", "behind": None}
        run = runner or subprocess.run
        repo = str(SCRIPTS.parent.parent)

        def git(*args):
            try:
                r = run(["git", "-C", repo, *args], capture_output=True, text=True,
                        encoding="utf-8", errors="replace", timeout=10)
                return (r.stdout or "").strip(), (r.returncode or 0)
            except Exception as e:                      # 无 git / 超时 / 平台差异
                return f"__ERR__{e}", -1

        head, rc = git("rev-parse", "--short", "HEAD")
        if rc != 0 or head.startswith("__ERR__"):
            return {"verdict": gs.NOT_APPLICABLE,
                    "reason": "非 git 安装面（zip 下载或复制目录），版本身份无从按提交读取",
                    "behind": None}
        local_date, _ = git("log", "-1", "--format=%ad", "--date=short")
        # 身份必须落在"这份技能自己那份仓"上：zip 解到某个上层 git 仓的目录树里时，
        # rev-parse 会顺着目录上溯、报出那个**无关仓**的 HEAD 与 upstream，于是把别人的
        # 提交印成本技能的版本，甚至给出一个自信的 PASS——虚假置信比无读数更糟。
        top, rc = git("rev-parse", "--show-toplevel")
        if rc == 0 and not top.startswith("__ERR__"):
            if os.path.normcase(os.path.realpath(top)) != os.path.normcase(os.path.realpath(repo)):
                return {"verdict": gs.NOT_APPLICABLE, "local_head": head,
                        "reason": f"该目录被上层 git 仓覆盖（toplevel={top}），"
                                  f"读数属那个仓而非本技能安装面", "behind": None}
        up, rc = git("rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
        if rc != 0 or up.startswith("__ERR__"):
            return {"verdict": gs.UNTESTED, "local_head": head,
                    "reason": "未配置 upstream 跟踪分支，落后与否无从裁定", "behind": None}
        behind_s, rc = git("rev-list", "--count", "HEAD..@{u}")
        if rc != 0 or not str(behind_s).isdigit():
            return {"verdict": gs.UNTESTED, "local_head": head, "upstream": up,
                    "reason": f"落后计数取不回：{behind_s[:60]!r}", "behind": None}
        behind = int(behind_s)
        # 缓存年龄：FETCH_HEAD 的 mtime 是"上次向远端取数"的时刻；没有它就用 ref 文件 mtime。
        age = None
        for probe in (".git/FETCH_HEAD",):
            p = os.path.join(repo, *probe.split("/"))
            try:
                age = (time.time() - os.path.getmtime(p)) / 3600.0
                break
            except OSError:
                age = None
        if age is None:
            return {"verdict": gs.UNTESTED, "local_head": head, "upstream": up,
                    "behind": behind,
                    "reason": "upstream 缓存年龄取不回——0 落后可能只是没去取真值",
                    "upstream_age_hours": None}
        out = {"local_head": head, "local_date": local_date, "upstream": up,
               "behind": behind, "upstream_age_hours": round(age, 1)}
        if age > stale_after_hours:
            out["verdict"] = gs.UNTESTED
            out["reason"] = (f"upstream 缓存已 {age:.0f}h（阈值 {stale_after_hours:g}h）未更新，"
                             f"落后读数 {behind} 不作数——先 git fetch 再判")
        else:
            out["verdict"] = gs.PASS if behind == 0 else gs.FAIL
            out["reason"] = ("与已取回的 upstream 一致" if behind == 0
                             else f"确认落后 {behind} 个提交：git pull --ff-only")
        return out

    def _skill_version_stamp(self):
        try:
            info = self._probe_skill_version()
        except Exception as e:                          # 信息面不得把流水线带崩
            info = {"verdict": "UNTESTED", "reason": f"探针异常：{e}", "behind": None}
        self.state.data["skill_version"] = dict(info, at=datetime.now().isoformat(timespec="seconds"))
        self.state.save()
        print(f"  [VERSION] {info.get('verdict')} — 本地 {info.get('local_head', '?')}"
              + (f"（{info.get('local_date')}）" if info.get('local_date') else "")
              + (f" | upstream {info.get('upstream')} 落后 {info.get('behind')}"
                 f" | 缓存年龄 {info.get('upstream_age_hours')}h"
                 if info.get('behind') is not None else "")
              + f" | {info.get('reason', '')}")
        return info

    def _warn_previous_interrupted_runs(self):
        """启动扫描：历史日志缺尾行（疑似外部中断）时显式告警。

        教训（wp 批次复盘 P1）：wp-select-basics 22:09 的 TTS 运行被外部中断，
        日志只有命令头、pipeline_state 无任何失败记录，运行历史不可见。
        现在按 config 名前缀扫描日志尾部，缺 '# finished:' 即告警（只告警不阻断）。
        """
        if not LOG_DIR.exists():
            return
        prefix = self.config_path.stem + "_"
        for f in sorted(LOG_DIR.glob(f"{prefix}*.log")):
            try:
                with open(f, "rb") as fh:
                    fh.seek(0, os.SEEK_END)
                    size = fh.tell()
                    fh.seek(max(0, size - 512))
                    tail = fh.read().decode("utf-8", errors="replace")
            except OSError:
                continue
            if "# finished:" not in tail:
                print(f"  [WARN] 历史日志缺少尾行（该次运行疑似被外部中断）：{f.name}")
                print("         若怀疑状态不可信，用 --fresh 全链重跑（长视频需 --confirm-fresh）。")

    def step_preview(self):
        """Instant preview: scene thumbnails + animation density analysis."""
        if self.quick_fix:
            self.state.mark_skipped("preview", "quick-fix mode")
            return True
        if self._can_skip("preview"):
            return True

        self.state.mark_started("preview")

        # Set NODE_PATH for puppeteer-core
        node_env = self.env.copy()
        hf_node_modules = os.path.join(
            os.environ.get('APPDATA', ''),
            'npm', 'node_modules', 'hyperframes', 'node_modules'
        )
        if os.path.exists(hf_node_modules):
            existing = node_env.get('NODE_PATH', '')
            node_env['NODE_PATH'] = f"{hf_node_modules};{existing}" if existing else hf_node_modules

        rc = self._run_with_retry(
            [str(VENV_PYTHON), "instant_preview.py",
             "--html", str(self.html_path),
             "--config", str(self.config_path)]
            + (["--accept-text-fit-untested"] if self.accept_text_fit_untested else [])
            + (["--accept-bar-overflow-untested"] if self.accept_bar_overflow_untested else [])
            + (["--accept-cue-reveal-untested"] if self.accept_cue_reveal_untested else []),
            cwd=str(SCRIPTS),
            env=node_env,
            desc="instant preview"
        )
        if rc == 0:
            ovf_json = self.temp_dir / "_scene_overflow_check.json"
            probe_rc = self._run_with_retry(
                [str(VENV_PYTHON), "scene_overflow_probe.py", str(self.html_path),
                 "--json-out", str(ovf_json)],
                cwd=str(SCRIPTS),
                env=self.env,
                desc="scene overflow probe"
            )
            ovf_json_exists = ovf_json.is_file()
            # 进程退 0 但证据文件不在盘＝取数链断裂，不得把 PASS 写进 state。
            ovf_rc = 2 if probe_rc == 0 and not ovf_json_exists else probe_rc
            self.state.data["scene_overflow_check"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "exit_code": ovf_rc,
                "probe_exit_code": probe_rc,
                "verdict": {0: "PASS", 1: "FAIL", 2: "UNTESTED"}.get(ovf_rc, "UNKNOWN"),
                "json_path": str(ovf_json) if ovf_json_exists else None,
                "json_exists": ovf_json_exists,
            }
            self.state.save()
            if ovf_rc != 0:
                # 2026-11-26 普查 85 个存量项目 17 个有裁切读数：会判红既有交付的
                # 判据不得升阻断。此处只把"渲染前已看见"变成机器留痕，修复由作者按
                # 预览报告处理；UNTESTED 同样点名，不得读成无裁切。
                evidence = str(ovf_json) if ovf_json_exists else "结果 JSON 未落盘"
                print(f"  [SCENE-OVERLAP-WARN] 容器裁切实测 exit={ovf_rc}"
                      f"（{self.state.data['scene_overflow_check']['verdict']}）："
                      f"渲染前须按 {evidence} 复核，本项不阻断既有存量形态")
            self.state.mark_completed("preview", self._fingerprint("preview"))
            return True
        # Preview failure is FATAL — visual issues must be resolved before render.
        # This is the hard gate: do not waste 10+ minutes on a full render
        # when static preview has already detected structural problems.
        self._fail("preview", "Instant preview failed — fix visual issues before rendering",
                   VERIFY_FAILED)
        return False

    def step_render(self):
        if self.quick_fix:
            self.state.mark_skipped("render", "quick-fix mode")
            return True
        if self._can_skip("render"):
            # Check render_raw.mp4 exists
            if self.render_raw.exists():
                return True
            print("  render_raw.mp4 missing, re-rendering...")

        # ── HARD GATE: preflight + preview must have passed ──
        # This is the most expensive step (~11 min + post-processing).
        # Refusing to proceed without verified static checks.
        if not self.force:
            for prereq in HARD_GATES.get("render", []):
                if not self._gate_satisfied(prereq):
                    label = dict(STEPS).get(prereq, prereq)
                    print(f"  BLOCKED: Step '{prereq}' ({label}) has not passed.")
                    print(f"  RENDER REFUSED. Run preflight and preview first.")
                    print(f"  To override: use --force (not recommended)")
                    self.state.mark_failed("render", f"Hard gate: {prereq} not passed",
                                           error_code=GATE_BLOCKED)
                    return False

        self.temp_dir.mkdir(parents=True, exist_ok=True)

        # ── 交付物保护（P0 整改，prefab 复盘根因2）：渲染前拦截，绝不让 30-40 分钟
        #    渲染白跑后才发现要覆盖已交付成片（AGENTS.md：已交付文件不得覆盖）──
        if not self._delivery_slot_guard("render"):
            return False

        # ── 成果槽位无背书残留告警（2026-08-31 复盘）：槽位里有成片
        #    但没有任何交付背书时，按定义"不是交付物"，上面的保护门禁会放过——而人
        #    在成果目录里看到它就会当成已交付成片取用。本次 150s 旧基线正是以此形态
        #    占了规范交付名 9 天。不阻断（覆盖残留是合法诉求），只点名实测值 + 留痕。──
        if (self.output_file.exists() and self.output_file.stat().st_size > 0
                and not self._output_was_delivered()):
            _measured = self._probe_duration(self.output_file)
            try:
                _declared = float(self.config.get("video_duration", 0) or 0)
            except (TypeError, ValueError):
                _declared = 0.0
            if _measured is None or _declared <= 0:
                _verdict = ""
                _detail = (f"实测 {_measured if _measured is not None else '未知'}s"
                           f" / config 声明 {_declared or '未声明'}s（数值不可比，不做裁定）")
            else:
                _tol = float(self.audio_sync_rules.get("duration_consistency", {})
                             .get("max_diff_seconds", 1.0))
                _diff = abs(_measured - _declared)
                _verdict = "不一致" if _diff > _tol else "一致"
                _detail = (f"实测 {_measured:.1f}s vs config 声明 {_declared:.1f}s"
                           f"（差 {_diff:.1f}s，阈值 {_tol:.1f}s）→ 与当前声明{_verdict}")
            print(f"  [ORPHAN-SLOT] 成果槽位已存在文件，但无交付背书（既无登记表条目，"
                  f"也无 VALIDATED 完工报告）：{self.output_file.name}")
            print(f"    {_detail}")
            print("    本次运行若后处理成功，该文件会被新成片替换（旧文件由后处理备份进"
                  " temp 的 .prev.mp4）。若它其实是一份交付物（交付证据曾被清理/归档"
                  "导致判据失效），请先移出成果目录或改用修订后缀，再继续。")
            self.state.data["orphan_slot_warning"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "file": self.output_file.name,
                "measured_seconds": _measured,
                "declared_seconds": _declared or None,
                "verdict": _verdict or None,
            }
            self.state.save()

        self.state.mark_started("render")
        self.state.data.pop("render_retry", None)

        # ── 渲染前时长一致性预检（2026-08-23 复盘 🟢）：
        #    O(1) 拦截 HTML/config 时长分叉，防 timeline 静默回退直达全量渲染
        #    （见 _pre_render_duration_consistent，45 分钟渲染浪费事故）──
        if not self._pre_render_duration_consistent():
            return False

        # ── 渲染副本实测门禁（2026-10-09，据消费侧两份致命日志）：
        #    副本入口在 import 期即崩时，跑满全量渲染只会得到一次失败退出。O(秒) 拦在
        #    场景级增量路由之前（PATCH 段渲染同样经 npx 解析那份副本，不例外）。
        #    只由 FAIL 阻断，UNTESTED 点名放行——见 _render_env_gate_ok 的裁定归属。──
        if not self._render_env_gate_ok():
            return False

        # ── 场景级增量渲染（2026-09-03 起默认尝试，--no-scene-patch 退出）：
        #    基线齐备即交白名单分类器裁定；判 PATCH 则段渲染+拼接产出 render_raw，
        #    白名单外变更/段渲染/拼接/像素自校验任一失败 → exit 3 → 降级 FULL ──
        patched = False
        attempt, verdict, reason = self._scene_patch_route()
        outcome = None
        if attempt:
            _metrics = self._render_metrics()
            _metrics["scene_patch_attempts"] = int(_metrics.get("scene_patch_attempts", 0)) + 1
            self.state.save()
            # 裁定留痕以文件为数据源：先删旧文件，在场即本次产物
            try:
                self.patch_verdict_path.unlink(missing_ok=True)
            except OSError:
                pass
            print("  [SCENE-PATCH] Baseline present — trying scene-level incremental render...")
            rc = self._run(
                [str(VENV_PYTHON), "scene_patch_render.py",
                 "--config", str(self.config_path), "--mode", "patch"],
                cwd=str(SCRIPTS), env=self.env, desc="scene patch render"
            )
            rec = self._read_patch_verdict() or {}
            if rc == 0:
                patched = True
                verdict = rec.get("verdict") or "PATCH"
                reason = rec.get("reason") or reason
                outcome = rec.get("outcome") or "applied"
                if verdict == "PATCH":
                    _metrics = self._render_metrics()
                    _metrics["scene_patch_hits"] = int(_metrics.get("scene_patch_hits", 0)) + 1
                    self.state.save()
                    print(f"  [SCENE-PATCH] Patch applied — full render skipped "
                          f"(changed: {', '.join(rec.get('changed_scenes') or [])}"
                          f"{'; time witness: ' + str(rec['time_witness']) if rec.get('time_witness') else ''})")
                else:
                    # REUSE（2026-10-21 审计批）：场景内容逐字未变、render_raw 在位且比
                    # render_rules 新。不计入 scene_patch_hits——它不是"增量渲染命中"，
                    # 而是"本次无需渲染"；hits 的语义保持"段渲染+拼接真的跑过"。
                    print("  [REUSE] No scene content change — render_raw.mp4 reused, "
                          "no render (hits counter unchanged)")
            else:
                verdict = "FULL"
                reason = rec.get("reason") or (
                    "classifier-fallback" if rc == SCENE_PATCH_EXIT_FALLBACK
                    else f"patch-failed(rc={rc})")
                outcome = rec.get("outcome") or f"rc={rc}"
                print(f"  [SCENE-PATCH] Falling back to FULL render (rc={rc}, reason={reason})")
        else:
            print(f"  [SCENE-PATCH] Not attempted — {reason}")
        self._record_scene_patch(verdict, reason, outcome)

        if not patched:
            # ── 渲染成本预算门禁（P1，2026-08-19）：全量渲染启动前拦截，
            #    超预算需 --accept-over-render 显式放行（见 _render_budget_gate_ok）──
            if not self._render_budget_gate_ok():
                return False
            _metrics = self._render_metrics()
            if isinstance(_metrics, dict):
                _metrics["last_render_phases_seconds"] = {
                    "external_render": 0.0, "pre_measurement": 0.0,
                    "state_and_backup": 0.0, "recovery_wait": 0.0}
                _metrics["last_pre_measurement"] = {}
                try:
                    self.state.save()
                except Exception:  # noqa: BLE001
                    pass
            _pm_t0 = time.monotonic()
            # ── 空窗预判（2026-10-21 审计批）：把渲后 CONTENT VACUUM 判据前移，
            #    避免"注定失败的渲染"白付一次全量。三态与放行出口见方法 docstring。
            if not self._vacuum_precheck_ok():
                self._record_render_phase("pre_measurement", time.monotonic() - _pm_t0)
                return False
            _pm_t1 = time.monotonic()
            # ── 内容在场读数（2026-11-06 架构收口①）：死块点名，永不阻断。
            #    空窗预判量"点亮行占比"，本读数量"该出现的内容到底有没有出现过"——
            #    _修订01 六维审计与终检全绿却 60 处内容不存在，缺的正是这一位点。
            self._presence_note()
            _pm_t2 = time.monotonic()
            # ── 场头低占用读数（2026-11-11 复盘批）：深色底"场头只有标题"＝终检
            #    黑场-字幕重叠的同一形态，前移到渲染前；只读数不阻断。
            self._vacuum_head_note()
            _pm_t3 = time.monotonic()
            _pre_detail = {
                "vacuum_precheck_seconds": round(_pm_t1 - _pm_t0, 3),
                "presence_check_seconds": round(_pm_t2 - _pm_t1, 3),
                "vacuum_head_seconds": round(_pm_t3 - _pm_t2, 3),
            }
            for _key, _skey in (("vacuum_precheck", "vacuum_precheck"),
                                ("presence_check", "presence_check"),
                                ("vacuum_head", "vacuum_head_check")):
                _ent = self.state.data.get(_skey)
                if isinstance(_ent, dict):
                    _reused = bool(_ent.get("reused"))
                    _pre_detail[_key + "_reused"] = _reused
                    if _ent.get("browser_launches") is not None:
                        _pre_detail[_key + "_browser_launches"] = (
                            0 if _reused else _ent.get("browser_launches"))
                    for _cnt in ("samples", "sample_points"):
                        if _ent.get(_cnt) is not None:
                            _pre_detail[_key + "_" + _cnt] = (
                                0 if _reused else _ent.get(_cnt))
                    if _ent.get("session_mode") is not None:
                        _pre_detail[_key + "_session_mode"] = _ent.get("session_mode")
            self._record_render_phase("pre_measurement", _pm_t3 - _pm_t0, detail=_pre_detail)
            _sb_t0 = time.monotonic()
            # ── 渲染中断恢复（P1 整改，prefab 复盘根因5）：全量重渲前备份上一版
            #    render_raw——prefab 两次渲染中止于 87%/53% 后毫无恢复路径，只能
            #    从零再来。备份在手：新渲染失败/中断时可回退基线走 --quick-fix。
            if self.render_raw.exists() and self.render_raw.stat().st_size > 0:
                prev_backup = self.render_raw.with_name("render_raw.prev.mp4")
                shutil.copy2(self.render_raw, prev_backup)
                print(f"  Previous render backed up: {prev_backup.name} "
                      f"({prev_backup.stat().st_size / 1024 / 1024:.1f} MB)")
            print("  Rendering HyperFrames (this takes ~11 minutes)...")
            self._record_render_phase("state_and_backup", time.monotonic() - _sb_t0)
            _attempt = 0
            _first_failure = None
            _retry_records = []
            rc = 0
            watcher = None
            while True:
                _attempt += 1
                # 旁路进度观察者（P2 优化项3）：CLI 无原生进度参数（--json 仅限 --batch），
                # 只读轮询帧数目录打印心跳。总帧数 = video_duration × 25fps（与渲染命令 --fps 一致）。
                # hyperframes 的 work-*/captured-frames 实测生成在 temp_dir（render_raw 同级），
                # 兼顾 source_dir 兕底。观察者失败不影响渲染判定，整体可移除。
                try:
                    _total_frames = int(round(float(self.config.get("video_duration", 0)) * 25))
                except (TypeError, ValueError):
                    _total_frames = 0
                watcher = _RenderProgressWatcher(
                    [self.temp_dir, self.source_dir], self.render_raw, _total_frames,
                    watchdog=self.render_rules.get("watchdog", {}))
                # 成本度量：尝试次数在启动前计入（含失败/中断），耗时含 compile+probe
                _metrics = self._render_metrics()
                _metrics["full_render_attempts"] = int(_metrics.get("full_render_attempts", 0)) + 1
                _metrics["delivery_round_attempts"] = int(_metrics.get("delivery_round_attempts", 0)) + 1
                self.state.save()
                _render_t0 = time.monotonic()
                watcher.start()
                try:
                    render_cmd = ["npx.cmd", "hyperframes", "render", "-o", str(self.render_raw), "--workers", "1", "--fps", "25", "--low-memory-mode", "--protocol-timeout", "600000"]
                    # 2026-08-07 GPU 栈病态规避：software 模式跳过探测浏览器（见 _setup_env 注释）
                    if self.env.get("PRODUCER_HEADLESS_SHELL_PATH"):
                        render_cmd.append("--no-browser-gpu")
                    rc = self._run(
                        render_cmd,
                        cwd=str(self.source_dir),
                        env=self.env,
                        desc="HyperFrames render",
                        attach_watchdog=watcher
                    )
                finally:
                    watcher.stop()
                _attempt_seconds = time.monotonic() - _render_t0
                _metrics = self._render_metrics()
                _metrics["full_render_total_seconds"] = round(
                    float(_metrics.get("full_render_total_seconds", 0.0))
                    + _attempt_seconds, 1)
                self._record_render_phase("external_render", _attempt_seconds)
                if watcher.stalled:
                    _metrics = self._render_metrics()
                    _metrics["watchdog_kills"] = int(_metrics.get("watchdog_kills", 0)) + 1
                    self.state.save()
                if watcher.deadline_exceeded:
                    # 与 watchdog_kills 分开计数：前者＝capture 未完成即空转（产物不可信），
                    # 后者＝收尾不退出（产物可能完整）。混记会让"误杀已完成渲染"的信号失真。
                    _metrics = self._render_metrics()
                    _metrics["watchdog_deadline_kills"] = int(
                        _metrics.get("watchdog_deadline_kills", 0)) + 1
                    self.state.save()
                if rc == 0:
                    break
                classification = self._classify_render_failure(
                    getattr(self, "last_log_path", None))
                if _first_failure is None:
                    _first_failure = {
                        "attempt": _attempt, "exit_code": rc,
                        "log_path": str(getattr(self, "last_log_path", "") or ""),
                        **classification,
                    }
                if (classification.get("category") == "unsafe_port_page_not_started"
                        and _attempt <= self._RENDER_PORT_RETRY_MAX
                        and not watcher.stalled and not watcher.deadline_exceeded):
                    wait_s = float(self._RENDER_PORT_RETRY_WAIT_SECONDS)
                    print("  [RENDER-RETRY] 渲染入口端口失败（net::ERR_UNSAFE_PORT 且页面未开始工作）："
                          f"原失败已保留（attempt {_attempt}，rc={rc}）；"
                          f"{wait_s:g}s 后只重试渲染入口一次（不重做已有效观察）")
                    if wait_s > 0:
                        time.sleep(wait_s)
                    self._record_render_phase("recovery_wait", wait_s)
                    _retry_records.append({
                        "attempt": _attempt + 1,
                        "trigger": classification.get("reason"),
                        "wait_seconds": wait_s,
                    })
                    continue
                break
            if _first_failure is not None:
                self.state.data["render_retry"] = {
                    "at": datetime.now().isoformat(timespec="seconds"),
                    "category": _first_failure.get("category"),
                    "original_failure": _first_failure,
                    "max_retries": self._RENDER_PORT_RETRY_MAX,
                    "retries_attempted": len(_retry_records),
                    "recovered": rc == 0,
                    "final_exit_code": rc,
                    "records": _retry_records,
                    "renderer_port_control": ("unsupported: hyperframes render file "
                                               "server binds port=0 (no CLI/env control)"),
                }
                self.state.save()
            if rc != 0 and watcher.deadline_exceeded and self.render_raw.exists():
                # 收尾超时是本页自己杀的：子进程已打印 100% 却不退出，产物已在盘上。
                # 此时因"我们让它退出"而丢弃整次渲染＝把 09-25 修掉的误杀以另一形态
                # 引回来。故只留痕、不在此裁定，保留的产物交给既有内容门禁与
                # step_verify 的时长一致性判据（它们才是"成片能不能用"的权威源）。
                self._record_deadline_salvage(rc, watcher)
                print(f"  [WATCHDOG] render_raw.mp4 present ({self.render_raw.stat().st_size} B) "
                      f"after the post-capture kill — kept; content gate and step_verify "
                      f"duration consistency still decide the verdict.")
            elif rc != 0:
                # P1 整改（prefab 复盘）：渲染中断/失败不再等于归零——
                # render_raw.prev.mp4（若有）保留了上一版可用渲染，给出定点恢复路径
                hint = ""
                prev = self.render_raw.with_name("render_raw.prev.mp4")
                if prev.exists() and prev.stat().st_size > 0:
                    hint = (f" — previous render preserved at {prev.name}; "
                            f"if timeline unchanged, restore it + align config + --quick-fix "
                            f"instead of a full re-render")
                if watcher.stalled:
                    wd = self.render_rules.get("watchdog", {})
                    reason = ("Render stalled — watchdog killed the process tree (fail-fast); "
                              f"thresholds stall={wd.get('stall_seconds')}s/"
                              f"grace={wd.get('grace_seconds')}s (render_rules.json)")
                elif watcher.deadline_exceeded:
                    reason = ("Render never exited after capture completed — killed at the "
                              f"post-capture deadline "
                              f"(tail={watcher.post_capture_tail_seconds}s > "
                              f"limit={watcher.post_capture_limit_seconds}s) and no usable "
                              "render_raw.mp4 was left behind "
                              "(render_rules.json watchdog.post_capture_timeout_seconds)")
                else:
                    reason = "HyperFrames render failed"
                self._fail("render", f"{reason}{hint}", SUBPROCESS_FAILED)
                return False

        if not self.render_raw.exists():
            self._fail("render", "render_raw.mp4 not created", OUTPUT_MISSING)
            return False

        content_status, content_message = _render_content_status(self.render_raw)
        if content_status not in (gs.PASS, gs.NOT_APPLICABLE):
            self._fail("render", content_message, VERIFY_FAILED)
            return False

        size_mb = self.render_raw.stat().st_size / 1024 / 1024
        print(f"  Rendered: {self.render_raw} ({size_mb:.1f} MB)")
        # 交付槽位不在此写入（2026-09-03 结构性修复）：render 产物只落 temp，
        # 成果文件/视频/{name}.mp4 由 postprocess 的混音与烧字幕在成功路径上写。
        # 旧实现这里 copy2(render_raw → 槽位)，一旦 postprocess 失败（如 BGM 未
        # 落盘），无声裸片就留在交付目录冒充成片——2026-09-02 一批 4 条即此
        # 形态，且 [ORPHAN-SLOT] 告警在 postprocess 之后才跑，拦不住。
        # enhance_video_audio.get_paths 现直接以 render_raw.mp4 为输入源；槽位旧
        # 文件的物理保护由 step3 的 {stem}.prev.mp4（落 temp）承担。
        print(f"  Delivery slot untouched: {self.output_file.name} "
              f"is written only by postprocess")

        # 场景指纹 sidecar：下一次渲染自动尝试增量渲染时的比对基线（尽力而为，
        # 失败不阻塞交付；patch 成功路径已在脚本内部自行刷新 sidecar）
        if not patched:
            rc_sc = self._run(
                [str(VENV_PYTHON), "scene_patch_render.py",
                 "--config", str(self.config_path), "--mode", "sidecar"],
                cwd=str(SCRIPTS), env=self.env, desc="scene fingerprints sidecar"
            )
            if rc_sc != 0:
                print("  WARNING: sidecar write failed (scene-patch baseline unavailable)")

        self.state.mark_completed("render", self._fingerprint("render"))
        return True

    def step_verify(self):
        if self.quick_fix:
            self.state.mark_skipped("verify", "quick-fix mode")
            return True
        if self._can_skip("verify"):
            return True

        self.state.mark_started("verify")

        # ffprobe duration check
        probe_result = subprocess.run(
            ["ffprobe", "-v", "quiet", "-show_format", "-of", "json", str(self.render_raw)],
            capture_output=True, text=True, encoding='utf-8', errors='replace'
        )
        try:
            probe_data = json.loads(probe_result.stdout)
            rendered_dur = float(probe_data["format"]["duration"])
        except (json.JSONDecodeError, KeyError):
            self.state.mark_failed("verify", "ffprobe returned invalid data",
                                   error_code=VERIFY_FAILED)
            return False

        # Read expected duration: prefer S-block (authoritative), fall back to config JSON
        expected_dur = 0
        dur_source = "config"
        s_map = {}
        if self.html_path and self.html_path.exists():
            html_content = self.html_path.read_text(encoding='utf-8')
            script_match = re.search(r'<script>(.*?)</script>', html_content, re.DOTALL)
            if script_match:
                s_map = parse_scene_map(script_match.group(1))
                if s_map:
                    expected_dur = s_map['duration']
                    dur_source = "S-block"
        if not expected_dur:
            expected_dur = self.config.get("video_duration", 0)

        diff = abs(rendered_dur - expected_dur)

        print(f"  Rendered: {rendered_dur:.1f}s  Expected: {expected_dur:.1f}s ({dur_source})  Diff: {diff:.1f}s")

        if diff > 5.0:
            self.state.mark_failed(
                "verify",
                f"Duration mismatch: {rendered_dur:.1f}s vs {expected_dur:.1f}s ({dur_source}, diff {diff:.1f}s > 5s)",
                error_code=VERIFY_FAILED
            )
            print("  ERROR: Duration mismatch exceeds 5s. Investigate GSAP timeline.")
            # Scene-by-scene diagnostic: help locate which scene has the drift
            if s_map and s_map.get('scenes'):
                print("\n  Scene breakdown (S-block):")
                for i, sc in enumerate(s_map['scenes']):
                    label = f"cover" if sc.get('cover') else f"scene{i}" if not sc.get('cover') else ""
                    if sc.get('cover'):
                        label = "cover"
                    else:
                        # Count only content scenes
                        content_idx = sum(1 for s in s_map['scenes'][:i] if not s.get('cover'))
                        label = f"scene{content_idx + 1}"
                    print(f"    {label:10s}  {sc['start']:6.1f}s - {sc['end']:6.1f}s  (dur={sc['dur']:.1f}s, type={sc.get('type','?')})")
                print(f"  Total declared: {s_map['duration']:.1f}s  Rendered: {rendered_dur:.1f}s  Gap: {rendered_dur - s_map['duration']:+.1f}s")
            return False
        elif diff > 2.0:
            print("  WARNING: Duration drift detected. Proceeding but review recommended.")
            if s_map and s_map.get('scenes'):
                print("  Scene breakdown (S-block):")
                for i, sc in enumerate(s_map['scenes']):
                    if sc.get('cover'):
                        label = "cover"
                    else:
                        content_idx = sum(1 for s in s_map['scenes'][:i] if not s.get('cover'))
                        label = f"scene{content_idx + 1}"
                    print(f"    {label:10s}  {sc['start']:6.1f}s - {sc['end']:6.1f}s  (dur={sc['dur']:.1f}s)")

        self.state.mark_completed("verify", self._fingerprint("verify"))
        return True

    def step_visual_check(self):
        """Pixel-level content boundary check against subtitle safety zone.

        Extracts frames from render_raw.mp4 at each scene's midpoint and 70%,
        measures the lowest content pixel, fails if any scene overflows y=920.
        """
        if self.quick_fix:
            self.state.mark_skipped("visual_check", "quick-fix mode")
            return True
        if self._can_skip("visual_check"):
            return True

        self.state.mark_started("visual_check")

        visual_report = self.temp_dir / VISUAL_REPORT_NAME
        cmd = [
            str(VENV_PYTHON), "visual_boundary_check.py",
            "--video", str(self.render_raw),
            "--config", str(self.config_path),
            "--report-out", str(visual_report),
        ]

        rc = self._run(cmd, cwd=str(SCRIPTS), desc="visual boundary check")
        # 四态报告入 state：未测/合法不适用与"通过"分开留痕，追溯时不靠控制台
        self._merge_verification_file("visual_boundary", visual_report)
        if rc == 0:
            self.state.mark_completed("visual_check", self._fingerprint("visual_check"))
            return True
        if rc == 2:
            # 抽帧/测量未完成：无违规 ≠ 已检查，不得放行到烧字幕
            self._fail("visual_check",
                       "Visual check incomplete: frame extraction/measurement failed "
                       "(UNTESTED is not a pass) — see visual_boundary_report.json",
                       VERIFY_FAILED)
            return False
        self._fail("visual_check", "Content overflows subtitle safety zone", VERIFY_FAILED)
        return False

    REGISTRY_OK = "ok"
    REGISTRY_MISSING = "missing"
    REGISTRY_CORRUPT = "corrupt"

    @staticmethod
    def _registry_empty():
        return {
            "$description": "已交付成片登记表——本仓唯一版本化的交付台账（mp4 成片不入 git）。"
                            "由 pipeline_runner 完工报告成功后自动写入，禁止手工编辑；"
                            "删除条目不会删除成片，但会让交付物保护门禁失去该成片的交付依据。"
                            "覆盖边界：本表自 2026-08-31 起登记，此前历史成片不入表，"
                            "其交付判据回退至 VALIDATED 完工报告。",
            "deliveries": [],
        }

    @classmethod
    def _registry_load(cls, registry_path=None):
        """→ (data, status)，status ∈ ok / missing / corrupt。

        "缺失"与"读不动"必须可区分：登记表是本仓唯一版本化交付台账，损坏时按空表
        返回会让 `_output_was_delivered` 把所有已交付成片读成未登记，交付物保护
        门禁静默 fail-open（A10，2026-09-19）。
        """
        path = Path(registry_path) if registry_path else DELIVERY_REGISTRY
        if not path.exists():
            return cls._registry_empty(), cls.REGISTRY_MISSING
        try:
            with open(path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            return cls._registry_empty(), cls.REGISTRY_CORRUPT
        if not isinstance(data, dict) or not isinstance(data.get("deliveries"), list):
            return cls._registry_empty(), cls.REGISTRY_CORRUPT
        return data, cls.REGISTRY_OK

    @classmethod
    def _registry_read(cls, registry_path=None):
        """读取交付登记表；文件缺失/损坏时返回空登记表（登记缺失不致命，由调用方裁定）。"""
        return cls._registry_load(registry_path)[0]

    def _registry_entry(self, video_name, registry_path=None):
        """按成片文件名查交付登记条目；未登记或已退役返回 None。

        retired 条目表示该成片已被后续修订取代（或实物已清理），不再作为
        "当前交付"的依据——否则重渲同名基础片会被一条指向空槽位的旧记录拦住。
        """
        for entry in self._registry_read(registry_path).get("deliveries", []):
            if (isinstance(entry, dict) and entry.get("video") == video_name
                    and not entry.get("retired")):
                return entry
        return None

    def _record_delivery(self, video_path, srt_path, report_status):
        """交付登记：完工报告裁定后把成片实测值登记入 git 追踪的交付台账。

        落点在 completion_report 之后而非 delivery 步——"已交付"的成立以完工报告
        裁定为准，delivery 步通过但报告 FAILED 的产物不该获得交付身份。
        登记值一律来自实测（ffprobe 时长 + 文件字节数），不写任何自述结论。
        """
        entry = {
            "video": Path(video_path).name,
            "subtitle": Path(srt_path).name if srt_path else None,
            "project": self.html_project,
            "config": Path(self.config_path).name,
            "duration_seconds": self._probe_duration(video_path),
            "bytes": Path(video_path).stat().st_size if Path(video_path).exists() else None,
            "sha256": (hashlib.sha256(Path(video_path).read_bytes()).hexdigest()
                       if Path(video_path).exists() else None),
            "report_status": report_status,
            "source": "pipeline",
            "delivered_at": datetime.now().isoformat(timespec="seconds"),
        }
        data, status = self._registry_load()
        if status == self.REGISTRY_CORRUPT:
            # 读成空表再写回 = 用本轮 1 条覆盖整本台账。git 里有上一版可恢复，
            # 但就地覆盖会让恢复动作从"git checkout"变成"记得去翻历史"。
            raise RuntimeError(
                f"{DELIVERY_REGISTRY.name} 无法解析，拒绝在损坏表上追加登记"
                "（先 git checkout 恢复该文件再重跑）")
        prior = next((e for e in data["deliveries"]
                      if isinstance(e, dict)
                      and e.get("video") == entry["video"]
                      and e.get("project") == self.html_project
                      and not e.get("retired")), None)
        same_artifact = bool(
            prior
            and entry["bytes"] is not None
            and prior.get("bytes") == entry["bytes"]
            and isinstance(prior.get("sha256"), str)
            and prior["sha256"].lower() == entry["sha256"]
        )
        if same_artifact:
            try:
                datetime.fromisoformat(prior.get("delivered_at"))
            except (TypeError, ValueError):
                pass
            else:
                entry["delivered_at"] = prior["delivered_at"]
        # 同项目同名成片按登记时间保留最新一条；跨项目同名不得互相删除。
        deliveries = [e for e in data["deliveries"]
                      if not (isinstance(e, dict)
                              and e.get("project") == entry["project"]
                              and e.get("video") == entry["video"])]
        deliveries.append(entry)
        deliveries.sort(key=lambda e: str(e.get("delivered_at") or ""))
        data["deliveries"] = deliveries
        DELIVERY_REGISTRY.parent.mkdir(parents=True, exist_ok=True)
        PipelineState._atomic_write(DELIVERY_REGISTRY, data)
        return entry

    def _output_was_delivered(self):
        """判定 output_file 是否为上一轮成功交付的成片（交付物保护依据）。

        判据优先级：①交付登记表命中（权威、git 追踪）；②登记表损坏时按"已交付"
        裁定（fail-closed：无法证明未交付时不得放行覆盖，可用 --force 越过）；
        ③temp_dir/completion_report.json 状态为 VALIDATED* 且报告引用的视频与当前
        目标同名——作为登记表启用前的历史回退。
        prefab 复盘：上午已交付的合格成片被下午的裸渲染直接覆盖丢失——交付态必须
        可识别、可拦截。
        """
        _, _reg_status = self._registry_load()
        if _reg_status == self.REGISTRY_CORRUPT:
            self.state.data["delivery_registry_unreadable"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "path": str(DELIVERY_REGISTRY),
                "decision": "treated_as_delivered_fail_closed",
            }
            self.state.save()
            print(f"  WARNING: 交付登记表无法解析（{DELIVERY_REGISTRY.name}），无法证明目标未交付 → "
                  "按已交付拦截覆盖。恢复路径：git checkout 该文件，或确认要覆盖时用 --force。")
            return True
        if self._registry_entry(self.output_file.name) is not None:
            return True
        report_path = self.temp_dir / "completion_report.json"
        if not report_path.exists():
            return False
        try:
            with open(report_path, "r", encoding="utf-8") as f:
                rep = json.load(f)
        except (json.JSONDecodeError, OSError):
            return False
        if not str(rep.get("status", "")).startswith("VALIDATED"):
            return False
        rep_video = str(rep.get("data_sources", {}).get("video_file", {}).get("path", "") or "")
        # 报告未记录路径（旧格式）→ 保守视为已交付；记录了则必须同名才拦截
        return (not rep_video) or Path(rep_video).name == self.output_file.name

    def _delivery_slot_guard(self, step_name):
        """交付槽位保护（AGENTS.md：已交付文件不得覆盖）。放行返回 True。

        2026-09-03 结构性修复后，槽位的真实写入点在 postprocess 内部，render 步
        不再往 成果文件/视频/ 复制任何东西；2026-09-20 时序修复后该写入点收归
        enhance_video_audio._commit_delivery_slot()（全部下游门禁通过后的单次
        原子落槽）。两处都要拦：
        render 前置为省成本（别让 30-40 分钟渲染白跑），postprocess 前置为写入点
        把关——quick-fix 模式整段跳过 render，只靠 render 前置的话，quick-fix 会
        直接把已交付成片换掉。
        """
        if not (self.output_file.exists() and self.output_file.stat().st_size > 0):
            return True
        if self.force or not self._output_was_delivered():
            return True
        if self.state.data.get("steps", {}).get(step_name, {}).get("status") != "running":
            self.state.mark_started(step_name)
        print(f"  BLOCKED: 交付目标已是上一轮成功交付的成片：{self.output_file}")
        print("  AGENTS.md 交付纪律：已交付文件不得覆盖，需修订时加后缀。")
        print(f"  处理：config paths.video_name 改为 '{_next_revision_name(self.output_file.stem)}.mp4' 后重跑；")
        print("        若同时声明了 delivery.output_video / delivery.video，须改为同一路径——"
              "交付校验只认 paths.video_name（preflight check 2c 会核对）")
        print("        或将旧成片移出成果目录；紧急情况用 --force 越过（不推荐）。")
        self.state.mark_failed(
            step_name,
            f"Output {self.output_file.name} is a delivered artifact — use revision suffix",
            error_code=VERIFY_FAILED)
        return False

    def _probe_duration(self, path):
        """ffprobe 实测媒体时长；失败返回 None（调用方决定是否放行）。"""
        try:
            r = subprocess.run(
                ["ffprobe", "-v", "quiet", "-show_format", "-of", "json", str(path)],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=30)
            return float(json.loads(r.stdout)["format"]["duration"])
        except (OSError, ValueError, KeyError, json.JSONDecodeError, subprocess.TimeoutExpired):
            return None

    def _duration_consistency_ok(self):
        """config↔渲染产物时长一致性早失败门禁（P1 整改，prefab 复盘根因4）。

        教训：config 617.8s vs render_raw 621.72s 的漂移拖到 enhance step3 混音
        门禁（±1.0s）才暴露，白白消耗一轮 TTS/BGM 再生成 + 后续 40 分钟重渲染。
        现在在 runner 阶段早拒并给出定点修复指引。权威阈值：
        audio_sync_rules.duration_consistency.max_diff_seconds。
        quick-fix 与全量两种模式的后处理输入都是 temp/render_raw.mp4（enhance 的
        get_paths 如此解析），故检查对象同为它；仅在 render_raw 缺失（手工把视频
        放进成果目录后单独调用）时回退检查槽位文件。

        三条"放行但不裁定"的分支（产物缺失 / ffprobe 不可用 / config 无时长）与
        通过、漂移一并写 state.duration_check —— 旧实现通过路径只 print，日志不入
        git，交付后"检查点跑过"只能由"state 无记录"反推，而该反推分不清"跑过且干净"
        和"没跑成"（与 2026-09-01 修 duration_budget 同族判据，2026-09-20 Lint 登记）。
        """
        target = self.render_raw if self.render_raw.exists() else self.output_file
        max_diff = float(self.audio_sync_rules.get("duration_consistency", {})
                         .get("max_diff_seconds", 1.0))
        try:
            expected = float(self.config.get("video_duration", 0) or 0)
        except (TypeError, ValueError):
            expected = 0.0
        if not target.exists():
            # 产物缺失由后续步骤拦截，此处不重复报错；但"无从裁定"要留下正面证据
            self._record_duration_check("not_adjudicated", expected, None,
                                        None, max_diff, target, "artifact_missing")
            return True
        actual = self._probe_duration(target)
        if actual is None:
            # ffprobe 不可用时不阻断，交由 enhance 内部门禁判定
            self._record_duration_check("not_adjudicated", expected, None,
                                        None, max_diff, target, "ffprobe_unavailable")
            return True
        if expected <= 0:
            self._record_duration_check("not_adjudicated", expected, actual,
                                        None, max_diff, target, "config_duration_missing")
            return True
        diff = abs(actual - expected)
        if diff <= max_diff:
            self._record_duration_check("consistent", expected, actual,
                                        diff, max_diff, target)
            print(f"  Duration consistency OK: config {expected:.1f}s vs actual {actual:.1f}s (diff {diff:.2f}s)")
            return True
        msg = (f"Duration drift: config {expected:.1f}s vs actual {actual:.1f}s "
               f"(diff {diff:.1f}s > {max_diff:.1f}s)")
        self._record_duration_check("drift", expected, actual, diff, max_diff, target)
        print(f"  ERROR: {msg}")
        print("  定点修复指引（勿直接全量重渲）：")
        print("    1. 时间轴确需变化 → 重跑 pipeline_runner（timeline 步骤会同步 config）后渲染")
        print(f"    2. 渲染产物正确 → 手工对齐 config.video_duration={actual:.1f} 后 --quick-fix")
        self.state.mark_failed("postprocess", msg, error_code=VERIFY_FAILED)
        return False

    def _record_duration_check(self, decision, expected, actual, diff, max_diff,
                               target, reason=None):
        """时长一致性检查点的执行留痕（三态：consistent / not_adjudicated / drift）。

        与 `_record_budget_check` 同族：使"检查点跑过"成为 state 里的正证据。
        `reason` 只在 not_adjudicated 时出现，用于区分三个无从裁定的取数断点。
        """
        entry = {
            "decision": decision,
            "config_seconds": round(expected, 1) if expected > 0 else None,
            "actual_seconds": round(actual, 1) if actual is not None else None,
            "diff_seconds": round(diff, 2) if diff is not None else None,
            "max_diff_seconds": max_diff,
            "measured_target": target.name,
            "at": datetime.now().isoformat(),
        }
        if reason:
            entry["reason"] = reason
        self.state.data["duration_check"] = entry
        self.state.save()

    def _subtitle_source_note_line(self):
        """终检实测的字幕时间戳来源分布 → 交付说明可直接引用的一行（无记录返回 None）。

        为什么由这里喊：过程产物/ 整目录不入 git，temp 下的终检结果与 postprocess
        日志都不是版本化交付面；占比若只留日志行，交付后仍要人去翻日志才能回答
        "这一版字幕走的是主路径还是降级链"（2026-09-19 普查的取证成本即此）。
        文案生成点在 media_qa_gate.format_subtitle_source_line，与终检报告行同源。
        """
        facts = ((self.state.data.get("verifications", {})
                  .get("media_qa_final") or {})
                 .get("media_facts") or {}).get("subtitle_timestamp_source")
        if not facts:
            return None
        from media_qa_gate import format_subtitle_source_line
        return format_subtitle_source_line(facts)

    def _sync_subtitle_source_section(self) -> str:
        """把终检实测的字幕时间戳来源写进项目已有的交付说明 md（方案 B，2026-09-19）。

        为什么由流水线写：该节数字的唯一来源是终检 media_facts，而 temp/ 与日志不入
        git——靠提示让人粘贴，交付后"这一版走主路径还是降级链"又回到无从追溯。
        md 不存在时**不创建**：本节是交付说明的一节，不是交付说明本身，创建属人工
        收尾（模板 templates_07 照常提示）。同层只有基础名说明时**不改写**它（写入
        侧精确、读取侧宽容，见 _format_notes_base_refusal）。返回一句状态供调用点
        打印，幂等由 splice 的"无变化不落盘"保证。
        """
        from media_qa_gate import (delivery_notes_path,
                                   format_subtitle_source_section,
                                   splice_subtitle_source_section)
        from script_interface import atomic_write_text

        line = self._subtitle_source_note_line()
        notes = delivery_notes_path(self.output_file)
        if not line:
            return f"跳过（终检未记录来源分布）: {notes.name}"
        if not notes.exists():
            # 同层候选链与审计第 6 维共用，避免写读两端各推一条路径。但**候选链
            # 不是写入目标**：基础名说明属上一版/首版的文档，把本版实测写进去等于
            # 在别人的文档上改数字——故命中基础名时只做两件事：内容已一致就道明
            # "它就是本节"（幂等，不写盘），不一致就拒绝并点名两条合法路径
            # （2026-10-26 生产实证，见 _format_notes_base_refusal）。
            existing = [c for c in delivery_notes_candidates(self.output_file)
                        if c.exists()]
            if existing:
                base = existing[0]
                try:
                    _, would_change = splice_subtitle_source_section(
                        base.read_text(encoding='utf-8'),
                        format_subtitle_source_section(line))
                except OSError:
                    # 读不回不得猜成"已最新"：按可能不一致处理，走拒绝分支
                    would_change = True
                if not would_change:
                    return f"已是最新: {base.name}（基础名说明，未写入）"
                return ("跳过（本版说明未建，基础名说明不改写）: "
                        f"{_format_notes_base_refusal(notes, base)}")
            # 归因分岔：同层若有其它 交付说明_*.md，那是**名字不对**而非**没建**——
            # 旧文案一律报"尚未创建"，人据此会去补建或重跑全链，真实修法只是改名。
            from media_qa_gate import (find_mismatched_delivery_notes,
                                       format_notes_name_mismatch)
            cands = find_mismatched_delivery_notes(
                notes, video_name=self.output_file.name, project_name=self.html_project)
            if cands:
                return f"跳过（交付说明名称不符）: {format_notes_name_mismatch(notes, cands)}"
            return f"跳过（交付说明尚未创建）: {notes.name}"
        new_text, changed = splice_subtitle_source_section(
            notes.read_text(encoding='utf-8'), format_subtitle_source_section(line))
        if not changed:
            return f"已是最新: {notes.name}"
        atomic_write_text(notes, new_text)
        return f"已写入: {notes}"

    def step_postprocess(self):
        if self._can_skip("postprocess"):
            return True

        self.state.mark_started("postprocess")

        # ── 交付槽位写入点把关（2026-09-03 结构性修复）：本步是 成果文件/视频/
        #    {name}.mp4 的唯一写入者（enhance step3 混音 / step6 烧字幕）。
        #    quick-fix 模式整段跳过 render，render 前置的已交付保护不会执行，
        #    故同一判据在写入点再把关一次。──
        if not self._delivery_slot_guard("postprocess"):
            return False
        # 槽位目录必须在 enhance 的 rename 之前存在（原先由 render 步的复制动作创建）
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

        # ── 早失败检查：长耗时后处理启动前先验证时长一致性（prefab 复盘根因4）──
        if not self._duration_consistency_ok():
            return False

        cmd = [str(VENV_PYTHON), "enhance_video_audio.py", "--config", str(self.config_path)]
        if self.quick_fix:
            cmd.append("--quick-fix")
        # 2026-12-07 A1 交付恢复整改：本步只把合格媒体封存到受管候选位置，不写交付槽位。
        # 槽位写入点仍是 enhance 的 `_commit_delivery_slot()`（唯一写入者），只是调用时机
        # 移到本 runner 的 completion_report 末端——资格（必需终检 + 交付说明 + 报告审计）
        # 成立之后。旧形制"先落槽再裁定"使纯文档类红项也要把成片搬出交付目录，用户只能
        # 手工搬回并重跑媒体（2026-12-07 接手简报 §4/§11.3 实证的那次恢复）。
        cmd.append("--stage-candidate")

        rc = self._run(cmd, cwd=str(SCRIPTS), desc="audio/subtitle post-processing")
        # 合并媒体质检结果（step7 落盘）→ pipeline_state，供完工报告追溯
        self._merge_verification_file("media_quality", self.temp_dir / "media_quality_result.json")
        if rc == 0:
            # A04（2026-09-18 审核）：成片落槽后、步骤判完成前，过独立媒体终检。
            # media_qa_gate 的全部物理检查（项名清单以该模块 docstring 为权威源）
            # 此前只被自身 CLI 与回归调用，默认生产链从未挂载——成片可以在从未被
            # 可播放性/死区/黑场/对齐度审过的情况下进交付。
            if not self._final_media_qa():
                return False
            self.state.mark_completed("postprocess", self._fingerprint("postprocess"))
            return True
        self._fail("postprocess", "Post-processing failed", SUBPROCESS_FAILED)
        return False

    def _final_media_qa(self):
        """成片媒体终检（postprocess 末端，2026-09-18 A04）。

        裁定经 media_qa_gate.adjudicate()：任一 FAIL 阻断；UNTESTED（扫描
        环境失败/样本不足）不是通过，须 --accept-media-untested 显式知情放行
        并留痕 state.media_qa_untested_decision（对齐 --accept-over-budget 惯例）。
        NOT_APPLICABLE 为声明性豁免（纯 BGM 无字幕、BGM 遮蔽起口、quick-fix
        跳视觉检查），不计违规也不计通过。quick-fix 下物理测量照常执行。
        结果落 temp/media_qa_final_result.json 并合并进 state.verifications
        ["media_qa_final"]，完工报告据此把未测计入 issues。
        """
        from media_qa_gate import MediaQAGate, adjudicate

        # 终检量的是**实际被测对象**（2026-12-07 A1）：候选在位量候选，否则量已发布的槽位。
        # 交付目标仍由 _delivery_paths() 单源持有，下面的路径一致性对撞照常执行——被测位置
        # 可以不同，交付真相只能有一个。
        video_path, _qa_stage = self._qualified_media()
        srt_path = self._delivery_paths()[1]
        if _qa_stage == "absent":
            self._fail("postprocess",
                       f"后处理未产出可终检的实物（候选与槽位都不在位）：{video_path}",
                       VERIFY_FAILED)
            return False
        _matches, _ = self._delivery_object_matches_output()
        if not _matches:
            self._fail("postprocess",
                       f"交付校验对象与本轮产物不一致：{video_path} != {self.output_file}"
                       "（交付路径单源被破坏，拒绝在错误对象上跑终检）",
                       VERIFY_FAILED)
            return False
        if self.quick_fix:
            visual = "not_applicable"
        else:
            visual = (self.state.data.get("steps", {})
                      .get("visual_check", {}).get("status") == "passed")
        qa = MediaQAGate()
        try:
            _passed, result = qa.validate(
                str(video_path),
                str(srt_path) if self.tts_enabled else None,
                visual_check_passed=visual,
                config_path=str(self.config_path),
                subtitle_source_path=str(self.temp_dir / "_subtitle_timestamp_source.json"))
        except Exception as e:
            self._fail("postprocess", f"Final media QA errored: {e}", VERIFY_FAILED)
            return False

        result["checked_at"] = datetime.now().isoformat()
        # 结论绑定被测对象：旧片 PASS 不得被读成新片 PASS（2026-10-18 实证）。
        # 身份取数住 runner（media_qa_gate 字节不动，postprocess 指纹零冲击）。
        result["measured_artifact"] = self._artifact_identity(video_path)
        result["mode"] = "quick-fix" if self.quick_fix else "full"
        out_path = self.temp_dir / "media_qa_final_result.json"
        try:
            with open(out_path, "w", encoding="utf-8") as f:
                json.dump(result, f, ensure_ascii=False, indent=2, default=str)
        except OSError as e:
            print(f"  WARNING: media_qa_final_result.json 写入失败: {e}")
        self._merge_verification_file("media_qa_final", out_path)

        counts = result.get("status_counts", {})
        print(f"  [MEDIA-QA] verdict={result['verdict']} "
              f"(PASS={counts.get('PASS', 0)}, FAIL={counts.get('FAIL', 0)}, "
              f"UNTESTED={counts.get('UNTESTED', 0)}, "
              f"NOT_APPLICABLE={counts.get('NOT_APPLICABLE', 0)}, "
              f"total={result.get('total_checks')})")
        allowed, reason = adjudicate(result,
                                     accept_untested=self.accept_media_untested)
        if result.get("verdict") == "UNTESTED" and self.accept_media_untested:
            self.state.data["media_qa_untested_decision"] = {
                "decision": "accepted_untested",
                "reason": reason,
                "untested": result.get("untested", []),
                "at": datetime.now().isoformat(),
            }
            self.state.save()
        if not allowed:
            if _qa_stage == "candidate":
                # 候选件不住在交付目录，"无背书件占槽"这一暴露形态由结构消除（不是靠搬走）。
                # 此处只留痕不搬家：搬进 _failed_qa 会让下一轮补齐资料后无件可发布，等于把
                # "补文件即交付"的恢复场景换成一次重渲——那正是本批要消除的人工动作。
                self.state.data["delivery_candidate"] = {
                    "path": str(video_path), "stage": "candidate",
                    "verdict": result.get("verdict"), "qa_identity": result.get("measured_artifact"),
                    "reason": reason, "at": datetime.now().isoformat(timespec="seconds"),
                    "publishable": False,
                }
                self.state.save()
                print(f"  [CANDIDATE] 终检未过，候选件保留在 temp 但**不可发布**：{video_path.name}")
            else:
                self._quarantine_failed_slot(video_path, result)
            self._fail("postprocess", reason, VERIFY_FAILED)
            return False
        # 终检通过即改写候选留痕：上一轮的 publishable=False 必须被本轮实测覆盖，否则
        # 修好媒体的合法恢复轮会被自己的旧红项锁死（恢复链断在门禁自己手上）。
        self.state.data["delivery_candidate"] = {
            "path": str(video_path),
            "stage": _qa_stage,
            "verdict": result.get("verdict"),
            "qa_identity": result.get("measured_artifact"),
            "publishable": True,
            "at": datetime.now().isoformat(timespec="seconds"),
        }
        self.state.save()
        if reason:
            print(f"  [MEDIA-QA] {reason}")
        return True

    def _quarantine_failed_slot(self, video_path, result, extra=None):
        """终检 FAIL 时把**无交付背书**的槽位成片移入 temp 隔离区（2026-11-11 复盘批）。

        存在理由（三次实证）：`enhance_video_audio` 在其内部门禁通过后即落槽，而本
        runner 的 20 项终检在其后跑；终检 FAIL 时槽位已持有该片且无登记背书
        （r03 `_修订03` 19:29 与 20:25 各一次）。`[ORPHAN-SLOT]` 告警排在 postprocess
        之后，postprocess 一失败即永不运行 ⇒ 该形态此前没有任何位点处置，用户会在
        成果目录里把 FAIL 片误认成已交付。本方法只移动、不删除：隔离区在 temp 内、
        附 manifest 记录来源与实测值，可还原。

        三条边界：①已登记交付的成片一律不动（交付物保护优先于止损）；②登记表
        **读不动**（corrupt）时不动——空表回退会把已交付读成无背书（A10 同族）；
        missing（从未登记）则可隔离；③只在裁定为 FAIL 时动，UNTESTED 未放行不动
        （"没测成"不等于"片坏了"）；移动失败只告警，不改变终检裁定。

        指纹面：本方法住 pipeline_runner（不在任何步骤指纹面）⇒ 零缓存冲击。

        处置力度（2026-12-04 复盘 P3 裁定，勿读成"命名类不再隔离"）：隔离保护的是
        **"槽位件必须有登记背书"**，不是"这片子坏了"。命名类红项（缺交付说明 md）消除前，
        槽位件同样无背书，与 2026-09-02 那批无音频裸片占槽是同一暴露形态 ⇒ **物理力度不因
        判据类别分档**；分档的是**读数**——`extra["class"]` 把"命名类（补文件即可，不需重渲）"
        与"成片本体有缺陷（须重做）"写进留痕，让读状态的人一眼看见代价差一个数量级。
        """
        path = Path(video_path)
        if not path.exists() or result.get("verdict") != "FAIL":
            return
        _data, status = self._registry_load()
        if status == self.REGISTRY_CORRUPT:
            print("  [SLOT-QUARANTINE] 跳过 — 交付登记表读不动，"
                  "不得把已交付读成无背书（不移动）")
            return
        if self._registry_entry(path.name):
            return
        dest_dir = self.temp_dir / "_failed_qa"
        try:
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest = dest_dir / path.name
            if dest.exists():
                dest = dest_dir / (path.stem + "_"
                                   + datetime.now().strftime("%H%M%S") + path.suffix)
            size = path.stat().st_size
            shutil.move(str(path), str(dest))
        except OSError as e:
            print(f"  [SLOT-QUARANTINE] 移动失败（不改变终检裁定）: {e}")
            return
        entry = {"from": str(path), "to": str(dest),
                 "bytes": size,
                 "verdict": result.get("verdict"),
                 "errors": result.get("errors", []),
                 "at": datetime.now().isoformat(timespec="seconds")}
        if isinstance(extra, dict):
            entry.update(extra)
        manifest = dest_dir / "_quarantine_manifest.json"
        try:
            prior = json.loads(manifest.read_text(encoding="utf-8")) \
                if manifest.exists() else []
            if not isinstance(prior, list):
                prior = []
            prior.append(entry)
            manifest.write_text(json.dumps(prior, ensure_ascii=False, indent=1),
                                encoding="utf-8")
        except OSError as e:
            print(f"  [SLOT-QUARANTINE] manifest 写入失败（不影响隔离）: {e}")
        self.state.data["slot_quarantine"] = entry
        self.state.save()
        print(f"  [SLOT-QUARANTINE] 终检 FAIL 且无交付背书 → 已移入隔离区 {dest}"
              "（只移动不删除，还原见 _quarantine_manifest.json）")

    def _quarantine_manifest_path(self):
        return self.temp_dir / "_failed_qa" / "_quarantine_manifest.json"

    @staticmethod
    def _file_sha256(path):
        return hashlib.sha256(Path(path).read_bytes()).hexdigest()

    def _reconcile_slot_quarantine(self):
        """隔离留痕 ↔ 槽位实物 ↔ 交付台账 三方对账，并核销陈旧 FAIL 留痕。

        存在理由（2026-12-04 声学数据篇复盘 P3，全部一手实测）：18:54:01 成片被移入
        `_failed_qa/` → ~18:55 红项根因（缺交付说明 md）消除 → 18:55:47 新一轮完工报告
        六维全绿 → 18:55:56 台账登记 VALIDATED 且 sha256 与槽位件逐字一致。成片实际已回到
        槽位（mtime 仍是 18:53:30 ⇒ 移回而非重渲），而 `pipeline_state.json` 仍记
        `slot_quarantine.verdict = FAIL`、manifest 仍声称实物在隔离区。**同一份 state 里
        并存"已交付"与"被隔离"两个互斥事实**，即单一权威源被破坏；`slot_quarantine` 的
        消费者只有"读状态的人或智能体"（`generate_completion_report` /
        `delivery_acceptance` / `media_qa_gate` 一律不读该键），所以误导的是人不是机器链。
        回槽动作在流水线之外（槽位唯一写入者 `enhance_video_audio._commit_delivery_slot`
        当轮没跑，postprocess 未重跑），工具此前对此一无所知。

        射程边界（勿读成门禁）：本方法**只核销留痕，不搬文件、不阻断**。阻断面仍是
        媒体终检与交付对象身份绑定；无背书件占槽仍由 `[ORPHAN-SLOT]` 只告警。
        核销只在**三方都自证一致**时发生：实物在槽位 ＋ 隔离区该件已不在 ＋ 台账在册条目的
        `sha256` 与实测逐字相等。任何一条不满足即点名并保持原留痕——"对不上账"不得读成"没账"，
        更不得读成"已解除"。

        返回 `(verdict, notes)`，verdict ∈ `_gate_status` 四态（裁定序 FAIL > UNTESTED > PASS）。
        """
        manifest = self._quarantine_manifest_path()
        state_entry = self.state.data.get("slot_quarantine")
        if not manifest.exists():
            if isinstance(state_entry, dict):
                return gs.UNTESTED, [
                    f"state 记有隔离留痕（verdict={state_entry.get('verdict')}）但 manifest "
                    f"不在盘：{manifest} —— 无从核对，不得读成已解除"]
            return gs.NOT_APPLICABLE, ["从未隔离（manifest 不在盘，state 无 slot_quarantine）"]
        try:
            entries = json.loads(manifest.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            return gs.UNTESTED, [
                f"manifest 读不动（{type(exc).__name__}）：{manifest} —— 对不上账不等于没账"]
        if not isinstance(entries, list):
            return gs.UNTESTED, [
                f"manifest 非列表形态（{type(entries).__name__}）：{manifest}"]
        entries = [e for e in entries if isinstance(e, dict)]
        # 留痕形制归一：已核销的记录，其**当前态**必须写在 `verdict` 上。旧形态只追加
        # `released` 块而 `verdict` 停在 FAIL——读状态的人/智能体第一眼看的就是 verdict，
        # 于是"已交付 VALIDATED"与"被隔离 FAIL"仍并存，即本批要治的那个形态本身。
        # 原判据类别移入 `quarantine_verdict` 保留历史，不丢证据。
        normalized = False
        for e in entries:
            if e.get("released") and e.get("verdict") != "RELEASED":
                e["quarantine_verdict"] = e.get("verdict")
                e["verdict"] = "RELEASED"
                normalized = True
        if normalized:
            try:
                atomic_write_json(manifest, entries)
            except OSError as exc:
                return gs.UNTESTED, [
                    f"留痕形制归一未能落盘（{type(exc).__name__}）：{manifest}"]
        unresolved = [e for e in entries if not e.get("released")]
        if not unresolved:
            # manifest 已全部核销、state 仍停在 FAIL：陈旧投影按 manifest 回写
            latest = entries[-1] if entries else None
            if isinstance(latest, dict) and latest != state_entry:
                self.state.data["slot_quarantine"] = latest
                self.state.save()
                return gs.PASS, [
                    f"manifest 无未解除记录，state 的 {state_entry.get('verdict') if isinstance(state_entry, dict) else '空'}"
                    " 留痕已按 manifest 回写（陈旧投影不再与已交付并存）"]
            return gs.NOT_APPLICABLE, ["无未解除的隔离记录"]

        notes = []
        verdicts = []
        changed = False
        for e in unresolved:
            slot = Path(str(e.get("from") or ""))
            held = Path(str(e.get("to") or ""))
            at = e.get("at", "时间未知")
            if not str(e.get("from")) or not str(e.get("to")):
                verdicts.append(gs.UNTESTED)
                notes.append(f"隔离记录缺 from/to（at={at}）——实物落点无从核对")
                continue
            if slot.exists() and held.exists():
                verdicts.append(gs.FAIL)
                notes.append(
                    f"槽位与隔离区两侧并存同一成片（at={at}）："
                    f"{slot.stat().st_size}B 在槽 / {held.stat().st_size}B 在隔离区 "
                    "—— 两份不猜哪份真，须人裁定")
                continue
            if not slot.exists() and not held.exists():
                verdicts.append(gs.FAIL)
                notes.append(f"隔离记录指向的两个落点都无实物（at={at}）：{slot} ／ {held} "
                             "—— 既未回槽也不在隔离区")
                continue
            if not slot.exists():
                verdicts.append(gs.NOT_APPLICABLE)
                notes.append(f"仍在隔离区（at={at}）：{held.name} —— 留痕与实物一致，无需核销")
                continue
            try:
                sha = self._file_sha256(slot)
                size = slot.stat().st_size
            except OSError as exc:
                verdicts.append(gs.UNTESTED)
                notes.append(f"回槽件取不到 sha256（{type(exc).__name__}）：{slot} —— 不核销")
                continue
            reg = self._registry_entry(slot.name)
            if reg is None:
                verdicts.append(gs.FAIL)
                notes.append(
                    f"实物已回槽但台账无在册条目（at={at}）：{slot.name} {size}B "
                    "—— 无背书件占槽即 [ORPHAN-SLOT] 原形态，不得核销")
                continue
            if not reg.get("sha256") or reg.get("sha256") != sha:
                verdicts.append(gs.FAIL)
                notes.append(
                    f"回槽件与台账 sha256 不符（at={at}）：实测 {str(sha)[:12]}… vs 台账 "
                    f"{str(reg.get('sha256'))[:12]}… —— 身份失配不得读成已解除")
                continue
            e["quarantine_verdict"] = e.get("verdict")
            e["verdict"] = "RELEASED"
            e["released"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "by": "pipeline_runner._reconcile_slot_quarantine",
                "sha256": sha,
                "bytes": size,
                "bytes_declared_at_quarantine": e.get("bytes"),
                "registry_delivered_at": reg.get("delivered_at"),
            }
            changed = True
            verdicts.append(gs.PASS)
            notes.append(f"已核销：{slot.name} 实物回槽且与台账 sha256 逐字一致"
                         f"（隔离于 {at}；回槽动作在流水线之外，本记录只核销留痕）")

        overall = (gs.FAIL if gs.FAIL in verdicts
                   else gs.UNTESTED if gs.UNTESTED in verdicts
                   else gs.PASS if gs.PASS in verdicts else gs.NOT_APPLICABLE)
        if changed:
            try:
                atomic_write_json(manifest, entries)
            except OSError as exc:
                return gs.UNTESTED, notes + [
                    f"核销未能落盘（{type(exc).__name__}）：{manifest} —— manifest 仍称实物在隔离区"]
        latest = entries[-1] if entries else None
        if isinstance(latest, dict) and latest != state_entry:
            self.state.data["slot_quarantine"] = latest
            self.state.save()
        return overall, notes

    def release_quarantine(self):
        """CLI `--release-quarantine`：把对账作为可显式触发的动作暴露出来。

        存在理由：本轮作者是在 96 秒窗口里手工把成片 `mv` 回槽位的（流水线内没有任何
        解除入口），于是"实物在槽、留痕说在隔离区"的矛盾被永久留在 state 里。**补自动回写
        不成立**（回槽执行人与动作均未证，且槽位写入权按常设裁定只属成功链末端），
        本入口做的是"解除留痕"而非"解除隔离"——文件一律不动。
        退出码：PASS/NOT_APPLICABLE → 0，FAIL → 1，UNTESTED → 2（本仓 2 专表未测）。
        """
        print("[SLOT-RECONCILE] 隔离留痕 ↔ 槽位实物 ↔ 交付台账 三方对账（只核销留痕，不搬文件）")
        lock = PipelineLock(self.temp_dir, rules=_load_delivery_gate_rules(),
                            config_name=self.config_path.name,
                            step_provider=lambda: "release_quarantine")
        acquired, held = lock.acquire()
        if not acquired:
            print(f"BLOCKED: 核销未执行，项目锁由 pid={held.get('pid')} "
                  f"step={held.get('step')} 持有；请待该运行结束后重试")
            return 1
        try:
            self.state = PipelineState(self.temp_dir / "pipeline_state.json")
            verdict, notes = self._reconcile_slot_quarantine()
            for n in notes:
                print(f"  [{verdict}] {n}")
            print(f"[SLOT-RECONCILE] verdict={verdict}")
            return {gs.PASS: 0, gs.NOT_APPLICABLE: 0, gs.FAIL: 1}.get(verdict, 2)
        finally:
            lock.release()


    def step_delivery(self):
        """交付验收与清理审计（最终交付关卡）。

        1. quick-fix/门禁拦截：渲染链任一步骤未满足 _gate_satisfied → 拒收
           （类型化跳过 tts_disabled 是配置声明的合法路径，不拦截）；
        2. 成果文件校验：视频存在且非零；tts_enabled=false 的纯BGM项目豁免字幕；
        3. 清理审计：列出待清理中间产物（默认 dry-run，不实际删除）。

        注意：delivery 是最终交付关卡，quick-fix 产物必须被拦截；因此不设
        quick-fix 跳过分支，且门禁检查先于缓存判定（防止被缓存命中绕过）。
        """
        # ── 门禁 1：quick-fix / 前置步骤拦截（先于缓存判定）──
        blocked = self._delivery_blocked_steps()
        if blocked:
            self.state.mark_started("delivery")
            print("  BLOCKED: 以下前置步骤被跳过或未通过，禁止交付：")
            for b in blocked:
                print(f"    X {b}")
            print("  quick-fix 产物不得流入交付。请运行完整流水线（不带 --quick-fix）后再交付。")
            self.state.mark_failed("delivery", f"Delivery blocked: {len(blocked)} step(s) skipped/not-passed",
                                   error_code=QUICKFIX_BLOCKED)
            return False

        # 门禁通过后方可考虑缓存复用
        if self._can_skip("delivery"):
            return True

        self.state.mark_started("delivery")

        # ── 门禁 2：成果文件存在且非零（纯BGM项目豁免字幕）──
        video_path, srt_path = self._delivery_paths()
        _matches, _ = self._delivery_object_matches_output()
        if not _matches:
            self.state.mark_failed(
                "delivery",
                f"Delivery object mismatch: {video_path} != {self.output_file}",
                error_code=OUTPUT_MISSING)
            print(f"  BLOCKED: 交付校验对象与本轮产物不一致：{video_path} != {self.output_file}")
            return False
        # 校验对象是**实际被测媒体**（2026-12-18 A1 第4批）：A1 后槽位只在资格成立后由
        # completion_report 发布，delivery 跑在发布之前、槽位为空；与 _final_media_qa 同源
        # 改量候选/已发布槽位，absent 由下面的在位检查 fail-closed。
        # 交付目标仍由 _delivery_paths() 单源持有，上面的路径一致性对撞照常执行。
        checked_video, _video_stage = self._qualified_media()
        checks = [("视频", checked_video)]
        if self.tts_enabled:
            checks.append(("字幕", srt_path))
        else:
            print(f"  [TYPE-SKIP] tts_enabled=false — 纯BGM项目豁免字幕交付要求 ({self._typed_skip_reason()})")
        missing = []
        for label, p in checks:
            if not p.exists():
                missing.append(f"{label}不存在: {p}")
            elif p.stat().st_size == 0:
                missing.append(f"{label}为空文件: {p}")
        if missing:
            print("  BLOCKED: 成果文件校验失败：")
            for m in missing:
                print(f"    X {m}")
            self.state.mark_failed("delivery", f"Delivery artifacts invalid: {'; '.join(missing)}",
                                   error_code=OUTPUT_MISSING)
            return False

        print(f"  成果视频: {checked_video} ({checked_video.stat().st_size / 1024 / 1024:.1f} MB)")
        if self.tts_enabled:
            print(f"  成果字幕: {srt_path} ({srt_path.stat().st_size} bytes)")

        # ── 清理审计（dry-run）：列出待清理中间产物，不实际删除 ──
        # 破坏性清理必须由用户显式执行 project_cleanup.py --execute（AGENTS.md 破坏性操作审核）
        print("  清理审计（dry-run，仅列出，不删除）：")
        cleanup_targets = [self.render_raw, self.tts_dir]
        if self.temp_dir.exists():
            cleanup_targets.extend(sorted(self.temp_dir.glob("work-*")))
        listed = 0
        for t in cleanup_targets:
            if t.exists():
                listed += 1
                kind = "DIR " if t.is_dir() else "FILE"
                print(f"    [{kind}] {t}")
        if listed == 0:
            print("    (无待清理中间产物)")
        else:
            print(f"  共 {listed} 项待清理。执行清理请运行：project_cleanup.py --execute")

        self.state.mark_completed("delivery", self._fingerprint("delivery"))
        return True

    def _clear_stale_force_marker(self):
        run_started = getattr(self, "_run_started_at", None)
        marker = self.state.data.get("forced_run")
        if (
            self.force
            or self.quick_fix
            or not run_started
            or not isinstance(marker, dict)
            or self.state.data.get("lock_takeover")
        ):
            return
        try:
            started = datetime.fromisoformat(run_started)
            marked = datetime.fromisoformat(marker.get("at", ""))
        except (TypeError, ValueError):
            return

        def comparable(value):
            parsed = datetime.fromisoformat(value)
            if parsed.tzinfo is not None and started.tzinfo is None:
                return parsed.astimezone().replace(tzinfo=None)
            if parsed.tzinfo is None and started.tzinfo is not None:
                return parsed.replace(tzinfo=started.tzinfo)
            return parsed

        # 单步/缓存续跑不能把历史 --force 事实洗掉；只有前置步骤均在本轮
        # 非 force 全链中真实执行且指纹仍有效，审计才可不再引用该旧标记。
        for step, _label in STEPS[:STEP_NAMES.index("completion_report")]:
            rec = self.state.data.get("steps", {}).get(step, {})
            if rec.get("status") == "passed":
                try:
                    if comparable(rec["started"]) < started:
                        return
                    if rec.get("input_fingerprint") != self._fingerprint(step):
                        return
                except (KeyError, TypeError, ValueError):
                    return
            elif not (
                step == "tts"
                and not self.tts_enabled
                and rec.get("status") == "skipped"
            ):
                return
        if comparable(marker["at"]) < started:
            del self.state.data["forced_run"]
            self.state.save()
            print("  [AUDIT] stale forced_run marker cleared before audit")

    # 隔离留痕里单条证据的字符上限（判据对象＝"读一次误报的成本"，非观感）。
    QUARANTINE_EVIDENCE_MAX = 240

    @classmethod
    def _brief_evidence(cls, value, report_path):
        """把审计证据压成可一眼读完的片段，全文留在完工报告里（唯一权威源）。"""
        text = str(value)
        if len(text) <= cls.QUARANTINE_EVIDENCE_MAX:
            return text
        return (f"{text[:cls.QUARANTINE_EVIDENCE_MAX]}…（证据全文 {len(text)} 字符，"
                f"见 {Path(report_path).name}）")

    def _quarantine_failed_completion_report(self, video_path, report_path,
                                             reasons=None, staged=False):
        """报告红项的留痕（2026-12-07 A1 起分两种落点）。

        `staged=True`＝被测对象还在受管候选位、交付槽位从未被本轮写过：此时**不搬文件**，
        只写 state 留痕。候选位不住在成果目录，"无背书件占槽"这一暴露形态由结构消除；
        把候选搬进 `_failed_qa/` 反而让下一轮补齐资料后无件可发布，等于把"补一份说明即可
        交付"换成一次重渲——那正是本批要消除的人工动作。2026-12-04 P3 那条"物理力度不因
        判据类别分档"裁的是**槽位件**必须有登记背书，与候选位不是同一威胁面，故不构成
        违反；分档保留在**读数**上（classification/class 仍写进留痕）。

        `staged=False`（槽位已有实物：standalone 跑法或历史轮产物）逐字沿用旧处置。
        """
        if reasons is None:
            usable, technical_reasons = acceptance.technical_evidence_usable(
                report_path=report_path,
                video_file=video_path,
                project=self.html_project,
                root=ROOT,
            )
            if usable:
                return
            errors = list(technical_reasons)
        else:
            errors = list(reasons)
        try:
            data = json.loads(Path(report_path).read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError):
            data = None
        failing_dims = []
        if isinstance(data, dict):
            summary = data.get("validation_summary")
            failed = summary.get("failed_checks") if isinstance(summary, dict) else None
            if data.get("status") == "FAILED":
                errors.append("completion_report status FAILED")
            if type(failed) is int and failed > 0:
                errors.append(f"completion_report failed_checks={failed}")
            audit = data.get("audit")
            if isinstance(audit, dict) and audit.get("passed") is False:
                errors.append("六维技术审计未通过")
                dimensions = audit.get("dimensions")
                if isinstance(dimensions, dict):
                    failing_dims = [name for name, item in dimensions.items()
                                    if isinstance(item, dict) and item.get("passed") is False]
                    # 证据截断（2026-12-04 复盘 P3）：旧写法把失败维的 evidence 整段拼进
                    # errors，第 6 维那条实测 3295 字符（内容＝`成果文件/交付说明_*.md`
                    # 全量枚举，现读 113 个命中，串长随项目数**线性增长**）。同一事实的
                    # 权威源是完工报告文件本身；这里只留够定位的片段＋指针，不复制整段。
                    errors.extend(
                        f"{name}: {self._brief_evidence(item.get('evidence', 'failed'), report_path)}"
                        for name, item in dimensions.items()
                        if isinstance(item, dict) and item.get("passed") is False
                    )
        classification = None
        if failing_dims:
            classification = {
                "class": ("delivery_notes"
                          if all(d == audit_contract.DELIVERY_NOTES_CONSISTENCY
                                 for d in failing_dims) else "film"),
                "failing_dimensions": sorted(failing_dims),
            }
        if staged:
            # 不搬文件，只把红项归因写进 state：读状态的人看见的是"资格未成立"，
            # 不是"片子被隔离"。publishable 由媒体终检单独持有，报告侧红项不改它
            # （否则"补一份说明"这一合法恢复会被自己的留痕永久锁住）。
            _prev = self.state.data.get("delivery_candidate")
            _rec = _prev if isinstance(_prev, dict) else {"path": str(video_path)}
            _rec.update({"stage": "candidate", "publishable": _prev.get("publishable")
                         if isinstance(_prev, dict) else True,
                         "report_verdict": "FAIL",
                         "report_errors": [str(e)[:160] for e in errors[:6]],
                         "classification": classification,
                         "at": datetime.now().isoformat(timespec="seconds")})
            self.state.data["delivery_candidate"] = _rec
            self.state.save()
            print(f"  [CANDIDATE] 资格未成立（class={(classification or {}).get('class', '未分类')}），"
                  f"候选件留在受管位、**未发布也未搬走**：{Path(video_path).name} —— "
                  "补齐资料后单跑 --step completion_report 即可走完发布与登记（零重渲、零人工搬片）")
            return
        self._quarantine_failed_slot(
            video_path, {"verdict": "FAIL", "errors": errors}, extra=classification
        )

    def _merge_final_state(self):
        """收尾状态归并（首次登记／缓存出口／恢复轮三条路径共用，2026-12-07 A1）。

        存在理由：旧实现只在 completion_report 的成功分支跑一次对账，且排在交付登记
        **之前**——首次交付时台账必无条目，对账只能落"实物已回槽但台账无在册条目……不得
        核销"分支；登记之后没有任何位点再归并，于是同一份 state 同时留着 VALIDATED 与
        `slot_quarantine.verdict=FAIL`（2026-12-04 复盘 P3 的形态）。缓存出口更是三条
        都不跑，矛盾状态被缓存永久保留。本方法把"对账 + 陈旧投影回写"收敛为一个可重复
        调用的收尾动作：只重试必要收尾，不重做媒体、不重复搬移、不覆盖旧交付，也不绕过
        PipelineLock（持锁由 run/CLI 入口负责）。
        """
        try:
            verdict, notes = self._reconcile_slot_quarantine()
        except OSError as exc:                   # 对账自身取数失败不得伪装成"没问题"
            verdict, notes = gs.UNTESTED, [f"对账取数异常：{type(exc).__name__}: {exc}"]
        if verdict != gs.NOT_APPLICABLE:
            for note in notes:
                print(f"  [SLOT-RECONCILE] {verdict} {note}")
        return verdict, notes

    def step_completion_report(self):
        """资格成立后才发布：审计同一候选成立 → 发布 → 身份复验 → 登记 → 状态归并。

        2026-12-07 A1 交付恢复整改重排（原问题与实证住接手简报 §4/§11.3）。旧形制是
        "后处理落槽 → 终检/审计 → 红项即把成片搬进 `_failed_qa/`"，于是**缺一份交付说明
        md 也要人工搬回合格视频并重跑媒体**；且对账排在登记之前，首次交付必然对不上账。
        现：
          · 后处理只封存候选（enhance `--stage-candidate`），本步量的是**同一被测候选件**；
          · 必需终检、交付说明检查、六维审计全部针对该候选成立后，才由 `enhance
            ._commit_delivery_slot()`（槽位唯一写入者）发布到 config 声明的交付目标；
          · 发布前后核对同一实物（字节 + sha256 逐字相等），随后才把报告的交付路径改挂到
            槽位，并保留 `measured_from` 与 `publication`（测量来源与发布依据）；
          · 登记/收尾失败即撤销本轮发布，槽位不留无背书件；
          · 缓存出口同样执行状态归并，不再把矛盾留痕冻结在缓存里。
        """
        if self._can_skip("completion_report"):
            self._merge_final_state()
            _status, satisfied, reasons = self._project_acceptance()
            if not satisfied:
                for reason in reasons:
                    print(f"  BLOCKED: {reason}")
                return False
            return True

        self.state.mark_started("completion_report")

        video_path, srt_path = self._delivery_paths()      # config 声明的交付目标
        measured, stage = self._qualified_media()          # 实际被测位置
        report_out = self.temp_dir / "completion_report.json"
        if report_out.exists():
            archived = report_out.with_name(
                "completion_report.prev-"
                + datetime.now().strftime("%Y%m%dT%H%M%S%f") + ".json"
            )
            os.replace(report_out, archived)
            print(f"  [REPORT] 旧完工报告已隔离: {archived}")
        _matches, _ = self._delivery_object_matches_output()
        if not _matches:
            self._project_acceptance()
            self._fail("completion_report",
                       f"交付校验对象与本轮产物不一致：{video_path} != {self.output_file}"
                       "（拒绝在错误对象上生成完工报告/登记交付）",
                       VERIFY_FAILED)
            return False
        if stage == "absent":
            self._project_acceptance()
            self._fail("completion_report",
                       f"无合格媒体可出具交付报告：候选 {measured} 与槽位 {video_path} 均不在位"
                       "——先跑 postprocess 封存候选，不得对不存在的对象出 PASS",
                       VERIFY_FAILED)
            return False
        if stage == "candidate":
            print(f"  [CANDIDATE] 被测对象为受管候选件（交付槽位尚未写入）：{measured}")
        self._clear_stale_force_marker()
        try:
            print(f"  [DELIVERY-NOTES] {self._sync_subtitle_source_section()}")
        except OSError as e:
            print(f"  WARNING: 交付说明节写入失败（--audit 一致性维会判 FAIL）: {e}")
        cmd = [str(VENV_PYTHON), "generate_completion_report.py",
               "--project-name", self.html_project,
               "--video-file", str(measured),
               # 被测位置与交付目标分列（2026-12-07 A1）：命名/台账类判据按目标推导，
               # 测量按被测件。不传 target 时报告逐字沿用旧行为（standalone 跑法）。
               "--delivery-target", str(video_path),
               "--state-file", str(self.state.path),
               "--output-file", str(report_out),
               "--audit", "--config-file", str(self.config_path)]
        if self.tts_enabled:
            cmd.extend(["--subtitle-file", str(srt_path)])
        rc = self._run(cmd, cwd=str(SCRIPTS), desc="completion report")
        _staged = stage == "candidate"
        if rc != 0:
            self._quarantine_failed_completion_report(
                measured, report_out, ["完工报告命令失败"], staged=_staged
            )
            self._project_acceptance()
            self._fail("completion_report", "Completion report validation/audit FAILED (see report)",
                       VERIFY_FAILED)
            return False
        print(f"  完工报告已生成: {report_out}")
        try:
            with open(report_out, "r", encoding="utf-8") as f:
                report_data = json.load(f)
        except (json.JSONDecodeError, OSError, UnicodeError):
            report_data = {}
        rep_status = report_data.get("status", "") if isinstance(report_data, dict) else ""
        if rep_status not in acceptance.REPORT_PASS_STATES:
            self._quarantine_failed_completion_report(measured, report_out, staged=_staged)
            self._project_acceptance()
            self._fail("completion_report",
                       f"完工报告状态无法授予交付身份：{rep_status!r}",
                       VERIFY_FAILED)
            return False
        usable, technical_reasons = acceptance.technical_evidence_usable(
            report_path=report_out,
            video_file=measured,
            project=self.html_project,
            root=ROOT,
        )
        if not usable:
            self._quarantine_failed_completion_report(
                measured, report_out, technical_reasons, staged=_staged
            )
            self._project_acceptance()
            self._fail("completion_report",
                       "完工报告技术证据不可用：" + "; ".join(technical_reasons),
                       VERIFY_FAILED)
            return False
        # ── 资格成立：此刻才允许正式发布 ──
        published_now = False
        if stage == "candidate":
            ok, publication, why = self._publish_delivery_candidate()
            if not ok:
                self._project_acceptance()
                self._fail("completion_report",
                           f"资格成立但发布未成功，本轮不产生交付：{why}",
                           VERIFY_FAILED)
                return False
            published_now = True
            video_path = Path(publication["output"])
            rebound, rebind_why = self._rebind_report_to_slot(report_out, publication)
            if not rebound:
                self._retract_published_slot(video_path, self._staged_media())
                self._project_acceptance()
                self._fail("completion_report",
                           f"发布后交付路径复验未过（已撤销发布，槽位不留无背书件）：{rebind_why}",
                           VERIFY_FAILED)
                return False
            usable, technical_reasons = acceptance.technical_evidence_usable(
                report_path=report_out,
                video_file=video_path,
                project=self.html_project,
                root=ROOT,
            )
            if not usable:
                self._retract_published_slot(video_path, self._staged_media())
                self._project_acceptance()
                self._fail("completion_report",
                           "发布后技术证据复核未过（已撤销发布）：" + "; ".join(technical_reasons),
                           VERIFY_FAILED)
                return False
        try:
            entry = self._record_delivery(video_path,
                                          srt_path if srt_path.exists() else None,
                                          rep_status)
        except (OSError, RuntimeError) as exc:
            if published_now:
                self._retract_published_slot(video_path, self._staged_media())
                print("  [PUBLISH] 台账未写成的本轮发布已撤销（槽位不留无背书件）")
            self._project_acceptance()
            self._fail("completion_report",
                       f"交付登记写入失败，拒绝宣称本轮已交付：{exc}",
                       VERIFY_FAILED)
            return False
        print(f"  [REGISTRY] 交付登记已写入 {DELIVERY_REGISTRY.name}: "
              f"{entry['video']} "
              f"({entry['duration_seconds']}s, {entry['bytes']} bytes)")
        # 状态归并放在登记**之后**（2026-12-07 A1）：首次交付的台账条目是本轮写出来的，
        # 对账早于登记就必然读成"无在册条目"，把 VALIDATED 与隔离留痕并存的状态留住。
        self._merge_final_state()
        _metrics = self._render_metrics()
        if int(_metrics.get("delivery_round_attempts", 0) or 0) != 0:
            _metrics["delivery_round_attempts"] = 0
            _metrics["round_reset_at"] = datetime.now().isoformat()
            _metrics["round_reset_reason"] = "validated_delivery"
            self.state.save()
        _status, satisfied, reasons = self._project_acceptance()
        self.state.mark_completed("completion_report", self._fingerprint("completion_report"))
        if not satisfied:
            for reason in reasons:
                print(f"  BLOCKED: {reason}")
            return False
        return True

    def run(self, start_from=None):
        """Execute the pipeline."""
        print("=" * 60)
        mode = "QUICK-FIX" if self.quick_fix else "FULL"
        print(f"PIPELINE [{mode}]: {self.html_project}")
        print("=" * 60)
        print(f"  Config:   {self.config_path.name}")
        print(f"  Source:   {self.source_dir}")
        print(f"  Output:   {self.output_file}")
        print(f"  Temp:     {self.temp_dir}")
        print(f"  Gate:     {self.gate_mode} ({'warn-only' if self.gate_mode == 'audit' else 'hard-block'})")
        print()

        # ── 并发守卫（2026-10-02，外部副本 10-01 实证）：同项目两个进程共享同一 temp
        #    时，A10 的原子写只保证"单文件不半截"，后写者仍以整表覆盖 state——步时间戳
        #    会混合两个进程，"N 步门禁全过"因此不再构成可复核证据。起跑即裁定：未过则
        #    不写 state、不跑任何步骤（阈值 delivery_gate_rules.json → state_lock）。──
        self.lock = PipelineLock(self.temp_dir, rules=_load_delivery_gate_rules(),
                                 config_name=self.config_path.name,
                                 step_provider=lambda: self._current_step)
        acquired, held = self.lock.acquire(take_over=self.take_over_lock)
        if not acquired:
            age = self.lock._age(held)
            print("BLOCKED: 同一项目已有流水线在跑，两个进程会互相覆盖同一份 "
                  f"{self.temp_dir.name}/pipeline_state.json")
            print(f"  持有者: pid={held.get('pid')} config={held.get('config')} "
                  f"step={held.get('step')} 起跑于 {held.get('started_at')}")
            print(f"  最近心跳: {held.get('heartbeat_at')}"
                  + (f"（距今 {age:.0f}s < {self.lock.stale_after:.0f}s，判为仍在运行）"
                     if age is not None else ""))
            print("  等它跑完再起跑；确需并行 → 追加 --take-over-lock（留痕 state.lock_takeover，"
                  "代价是本轮 state 的步时间戳不再构成可复核证据）")
            # 锁冲突时 temp 归另一进程所有，不能刷新本项目的验收快照。
            sys.exit(1)
        if held and self.take_over_lock:
            self.state.data["lock_takeover"] = {
                "at": datetime.now().isoformat(timespec="seconds"),
                "previous_pid": held.get("pid"),
                "previous_step": held.get("step"),
                "previous_heartbeat_at": held.get("heartbeat_at"),
                "reason": "explicit --take-over-lock",
            }
            self.state.save()
        atexit.register(self.lock.release)
        self._run_started_at = datetime.now().isoformat()

        # 中断可见性：上次运行若被外部中断（日志缺尾行），在此显式告警
        self._warn_previous_interrupted_runs()

        # 技能版本身份（信息面，不阻断）：让"落后"在消费者侧第一次成为可见读数。
        self._skill_version_stamp()

        # ── Hard gate prerequisite check when --step is used ──
        # Prevent jumping to render/postprocess without prerequisite steps passing.
        if start_from and not self.force and not self.quick_fix:
            required = HARD_GATES.get(start_from, [])
            prereqs = [(s, self._prereq_stale_reason(s)) for s in required]
            missing = [s for s, r in prereqs if r == "not-passed"]
            stale = [(s, r) for s, r in prereqs if r is not None and r != "not-passed"]
            if missing or stale:
                print(f"BLOCKED: Cannot start from '{start_from}'")
                for m in missing:
                    label = dict(STEPS).get(m, m)
                    print(f"  Missing prerequisite: {m} ({label})")
                for s, r in stale:
                    label = dict(STEPS).get(s, s)
                    rec = self.state.data.get("steps", {}).get(s, {})
                    completed = (rec.get("completed") or "?")[:19]
                    print(f"  Stale prerequisite: {s} ({label}) — {r} since {completed}"
                          f"，该结论已不对应当前输入")
                print(f"\nRun prerequisites first (drop --step to let --resume roll back"
                      f" to the earliest stale step), or use --force to override.")
                self._refresh_acceptance_on_failure()
                sys.exit(1)

        # Setup environment
        print("--- Environment Setup ---")
        if not self._setup_env():
            self._refresh_acceptance_on_failure()
            sys.exit(1)
        print()

        # Auto-derive step functions from STEPS + method naming convention.
        # Single source of truth: adding a step to STEPS requires a matching
        # step_{name}() method — no separate dict to maintain.
        step_funcs = {}
        for step_name, _ in STEPS:
            func = getattr(self, f"step_{step_name}", None)
            if func is None:
                print(f"FATAL: Missing step method: step_{step_name}()")
                self._refresh_acceptance_on_failure()
                sys.exit(1)
            step_funcs[step_name] = func

        start_idx = 0
        if start_from and start_from in STEP_NAMES:
            start_idx = STEP_NAMES.index(start_from)
        elif not self.quick_fix and not self.force:
            # 全链指纹校验：从最早失效步开始（上游输入变化会自动回退，
            # 而非仅从上次失败步续跑。未变化的上游步骤仍会命中缓存快速跳过）
            dirty_step, reason = self._earliest_rerun_step()
            if dirty_step and dirty_step in STEP_NAMES:
                start_idx = STEP_NAMES.index(dirty_step)
                if start_idx > 0:
                    print(f"Resuming from earliest stale/failed step: {dirty_step} ({reason})")
                    print()

        # Execute steps
        for i, (step_name, step_label) in enumerate(STEPS):
            if i < start_idx:
                continue

            print(f"--- Step {i+1}/{len(STEPS)}: {step_label} ---")
            self._current_step = step_name  # 子进程日志命名用
            func = step_funcs[step_name]
            ok = func()
            if not ok:
                print(f"\nPIPELINE FAILED at: {step_label}")
                print(f"Fix the issue and re-run with --resume or --quick-fix")
                self._refresh_acceptance_on_failure()
                sys.exit(1)
            print()

        # Success
        print("=" * 60)
        print("PIPELINE TECHNICAL COMPLETE")
        print("=" * 60)
        print(f"  Video:    {self.output_file}")
        self.acceptance_status, satisfied, reasons = self._project_acceptance()
        if not satisfied:
            print("\nPIPELINE TECHNICAL ACCEPTANCE FAILED")
            for reason in reasons:
                print(f"  BLOCKED: {reason}")
            sys.exit(1)
        for line in acceptance.format_status_lines(self.acceptance_status):
            print(f"  {line}")

        # Move .noaudio backup out of output dir
        backup_name = self.output_file.stem + ".noaudio.mp4"
        backup_path = self.output_file.parent / backup_name
        if backup_path.exists():
            dest = self.temp_dir / "render_noaudio_backup.mp4"
            shutil.move(str(backup_path), str(dest))
            print(f"  Backup moved to temp: {dest.name}")

        self.state.print_status()

        # Delivery notes reminder
        video_name = self.output_file.stem
        from media_qa_gate import delivery_notes_path
        notes_path = delivery_notes_path(self.output_file)
        if not notes_path.exists():
            print("-" * 60)
            print("REMINDER: Create delivery notes")
            print(f"  Template: AI视频制作工作流模板/templates_07_交付说明模板.md")
            print(f"  Output:   成果文件/交付说明_{video_name}.md")
            src_line = self._subtitle_source_note_line()
            if src_line:
                print(f"  必填「字幕时间戳来源」一节（终检实测，直接粘贴）: {src_line}")
            print("-" * 60)


def main():
    parser = argparse.ArgumentParser(
        description="HyperFrames unified pipeline runner",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # 统一入口（推荐）：SDL → 编译 → 全量流水线 → 交付
  python pipeline_runner.py --sdl project.yaml

  # 传统入口：已有 HTML+Config 时直接使用
  python pipeline_runner.py --config hotel_pw_enhance.json
  python pipeline_runner.py --config hotel_pw_enhance.json --quick-fix
  python pipeline_runner.py --config hotel_pw_enhance.json --resume
  python pipeline_runner.py --config hotel_pw_enhance.json --step render
  python pipeline_runner.py --config hotel_pw_enhance.json --status
        """
    )
    parser.add_argument("--config", default=None,
                        help="Config JSON file (e.g. hotel_pw_enhance.json)")
    parser.add_argument("--sdl", default=None, metavar="YAML",
                        help="SDL file (YAML) — auto-compiles to HTML+config, then runs full pipeline. "
                             "This is the ONE-COMMAND entry: intent → delivery.")
    parser.add_argument("--html", default=None,
                        help="HTML project folder (overrides config paths.html_project)")
    parser.add_argument("--quick-fix", action="store_true",
                        help="Skip Steps 0-1, re-run only post-processing")
    parser.add_argument("--resume", action="store_true",
                        help="Resume from last failed step")
    parser.add_argument("--step", choices=STEP_NAMES,
                        help="Run from a specific step")
    parser.add_argument("--status", action="store_true",
                        help="Show current pipeline state and exit")
    parser.add_argument("--release-quarantine", action="store_true",
                        help="隔离留痕三方对账（隔离区 manifest ↔ 槽位实物 ↔ 交付台账），"
                             "核对一致即核销陈旧 FAIL 留痕并退出；**只改留痕，绝不搬文件**。"
                             "退出码 0=已核销/无对象，1=对不上账（两份并存、无背书占槽、"
                             "sha256 失配），2=无从核对")
    parser.add_argument("--force", action="store_true",
                        help="Re-run all steps AND bypass hard gates (emergency use). "
                             "For clean verification runs use --fresh instead.")
    parser.add_argument("--take-over-lock", action="store_true",
                        help="Explicitly take over a project lock held by another running "
                             "pipeline_runner. Default behaviour is BLOCKED: two processes "
                             "sharing one temp dir overwrite pipeline_state.json as a whole "
                             "table, so its step timestamps stop being auditable. Records "
                             "state.lock_takeover when used.")
    parser.add_argument("--fresh", action="store_true",
                        help="Reset pipeline state and truly re-run every step, keeping "
                             "hard gates enforced. REQUIRED for verification/acceptance runs "
                             "(cache-poisoning defense: never trust a stale pipeline_state.json). "
                             "For long videos (>=300s) or when render/delivery artifacts exist, "
                             "--confirm-fresh is additionally required (prefab postmortem: a "
                             "misused --fresh caused 9h of wasted re-renders).")
    parser.add_argument("--confirm-fresh", action="store_true",
                        help="Explicit confirmation for a high-cost --fresh reset. Prints the "
                             "destruction inventory and proceeds. Without it, --fresh is refused "
                             "when existing artifacts or long renders would be destroyed, with "
                             "low-cost alternatives suggested (--resume/--quick-fix/auto "
                             "scene-patch).")
    parser.add_argument("--gate-mode", choices=["audit", "render"],
                        default="render",
                        help="Preflight gate mode: 'audit' (warn-only) or 'render' (hard-block). "
                             "Default: render")
    parser.add_argument("--acceptance-mode", choices=acceptance.ACCEPTANCE_MODES,
                        help="Execution mode: production keeps technical gates only; "
                             "engineering also requires governance evidence.")
    parser.add_argument("--governance-evidence-dir",
                        help="Directory containing project-scoped workspace_health.json, "
                             "independent_review.json and governance_checks.json.")
    parser.add_argument("--business-acceptance-file",
                        help="Explicit user acceptance evidence JSON; absence stays "
                             "PENDING_USER and never blocks technical delivery.")
    parser.add_argument("--engine", choices=["hyperframes", "openmontage"],
                        default=None,
                        help="Pipeline engine (auto-detected from config if omitted)")
    parser.add_argument("--no-scene-patch", action="store_true",
                        help="Opt OUT of scene-level incremental render. Since 2026-09-03 the "
                             "render step always attempts it when a baseline exists "
                             "(render_raw.mp4 + scene_fingerprints.json); the whitelist "
                             "classifier decides PATCH vs FULL and any failure falls back to a "
                             "full render. Use this flag when you suspect the incremental path "
                             "itself and want a guaranteed full render.")
    parser.add_argument("--scene-patch", action="store_true",
                        help="DEPRECATED / no-op: incremental render is now the default "
                             "behaviour. Kept so documented invocations do not fail; use "
                             "--no-scene-patch to disable.")
    parser.add_argument("--no-shrink", action="store_true",
                        help="Disable auto-shrink of oversized scene windows. "
                             "By default, timeline adjustment collapses windows so TTS drives timing "
                             "(prevents audio dead-air between scenes). Use only when the storyboard "
                             "intentionally requires silent breathing space in specific scenes.")
    parser.add_argument("--accept-over-budget", action="store_true",
                        help="Explicitly accept a video that exceeds its declared duration_budget "
                             "(soft enforcement). The decision is recorded in "
                             "pipeline_state.budget_decision for audit. Without this flag an "
                             "over-budget timeline is blocked before the expensive render step.")
    parser.add_argument("--accept-over-render", action="store_true",
                        help="Explicitly accept exceeding the render_budget (render_rules.json, "
                             "soft enforcement). The decision is recorded in "
                             "pipeline_state.render_budget_decision for audit. Without this flag "
                             "a full render is blocked once full-render attempts reach the limit — "
                             "diagnose first; scene-patch/quick-fix are never budgeted.")
    parser.add_argument("--accept-render-env", dest="accept_render_env", action="store_true",
                        help="Explicitly proceed when the render copy itself fails "
                             "render_env_sentinel --check-render-env (entry cannot load, or the "
                             "resolved copy is not the pinned version). The decision is recorded "
                             "in pipeline_state.render_env_check. Only a FAIL verdict blocks; "
                             "UNTESTED never blocks. Repair instead of accepting: "
                             "npm install -g hyperframes@<pinned_version>.")
    parser.add_argument("--accept-media-untested", action="store_true",
                        help="Explicitly accept a final video whose media QA gate could not "
                             "complete some checks (verdict UNTESTED — scan tool failure or too "
                             "few speech onsets). UNTESTED is never read as passed: without "
                             "this flag postprocess fails; with it the decision is recorded in "
                             "pipeline_state.media_qa_untested_decision for audit. Media QA "
                             "FAIL (a measured violation) is never accepted by this flag.")
    parser.add_argument("--accept-text-fit-untested", dest="accept_text_fit_untested",
                        action="store_true",
                        help="Explicitly proceed when the preview-stage text-fit gate "
                             "(每行字数塌陷) could not complete its measurement "
                             "(UNTESTED — thresholds unreadable or capture step did not run). "
                             "UNTESTED is never read as passed: without this flag the preview "
                             "step fails; the decision is recorded in "
                             "temp/_text_fit_check.json. A measured collapse (FAIL) is never "
                             "accepted by this flag.")
    parser.add_argument("--accept-bar-overflow-untested", dest="accept_bar_overflow_untested",
                        action="store_true",
                        help="Explicitly proceed when the preview-stage bottom-aligned bar "
                             "overflow gate (柱压字) could not complete its measurement "
                             "(UNTESTED — threshold unreadable or capture step did not run). "
                             "UNTESTED is never read as passed: without this flag the preview "
                             "step fails; the decision is recorded in "
                             "temp/_bar_overflow_check.json. A measured overflow (FAIL) is "
                             "never accepted by this flag. This flag does NOT cover the "
                             "text-fit gate — that gate has its own "
                             "--accept-text-fit-untested.")

    parser.add_argument("--accept-cue-reveal-untested", dest="accept_cue_reveal_untested",
                        action="store_true",
                        help="Explicitly proceed when the preview-stage CUE reveal timing gate "
                             "could not complete its measurement (UNTESTED). The decision is "
                             "recorded in temp/_cue_reveal_sync_check.json; if that record cannot "
                             "be written the preview still fails. A measured timing violation "
                             "(FAIL) is never accepted by this flag.")

    parser.add_argument("--accept-pause-untested", dest="accept_pause_untested",
                        action="store_true",
                        help="Explicitly proceed when the pre-render intra-sentence pause "
                             "gate cannot adjudicate (UNTESTED — the point's timestamp is "
                             "interpolated rather than ASR-measured, the scene did not go "
                             "through asr_forced alignment, or the audit's data source is "
                             "broken). UNTESTED is never read as passed: without this flag "
                             "the timeline step fails and the decision is recorded in "
                             "pipeline_state.pause_gate. A measured sub-floor pause (FAIL) "
                             "is NEVER accepted by this flag — fix it by rewriting the "
                             "phrase or declaring pause_marks.")

    args = parser.parse_args()
    if args.release_quarantine:
        conflicts = [flag for flag, value in (
            ("--force", args.force), ("--fresh", args.fresh),
            ("--take-over-lock", args.take_over_lock), ("--sdl", args.sdl),
            ("--status", args.status), ("--resume", args.resume),
            ("--step", args.step), ("--quick-fix", args.quick_fix),
        ) if value]
        if conflicts:
            parser.error("--release-quarantine 不能与 " + ", ".join(conflicts) + " 同用")

    # ── SDL 统一入口：意图 → 编译 → 流水线 → 交付 ──
    if args.sdl:
        sdl_path = Path(args.sdl)
        if not sdl_path.exists():
            print(f"ERROR: SDL file not found: {sdl_path}")
            sys.exit(1)
        result = compile_sdl(sdl_path)
        if result is None:
            sys.exit(1)
        args.config = str(result[0])
        if not args.html:
            args.html = result[1]

    if not args.config:
        parser.error("Either --config or --sdl is required")

    # Config path resolution is engine-independent: the openmontage branch below
    # consumes config_path too, so it must not live inside the auto-detect branch
    # (显式 --engine openmontage 曾因此 UnboundLocalError，2026-09-18 审核 A11)。
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = CONFIG_DIR / config_path

    # Auto-detect engine from config
    engine = args.engine
    if not engine:
        if config_path.exists():
            with open(config_path, 'r', encoding='utf-8') as f:
                cfg = json.load(f)
            engine = cfg.get("engine", "hyperframes")
        else:
            engine = "hyperframes"

    if args.release_quarantine and engine != "hyperframes":
        parser.error("--release-quarantine 仅支持 hyperframes 项目")

    # Route to OpenMontage runner if engine is openmontage
    if engine == "openmontage":
        explicit_acceptance = (args.acceptance_mode is not None
                               or args.governance_evidence_dir is not None
                               or args.business_acceptance_file is not None)
        config_acceptance = False
        if config_path.exists():
            try:
                openmontage_config = json.loads(config_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                openmontage_config = {}
            if isinstance(openmontage_config, dict):
                config_acceptance = any(
                    key in openmontage_config for key in acceptance.CONFIG_FIELDS
                )
        if explicit_acceptance or config_acceptance:
            print("[ACCEPTANCE] ERROR: OpenMontage 尚不支持四轴验收模式或证据参数",
                  file=sys.stderr)
            sys.exit(2)
        from openmontage_runner import OpenMontageRunner
        runner = OpenMontageRunner(
            config_path=str(config_path),
            force=args.force,
        )
        if args.status:
            runner.state.print_status()
            return
        start_from = args.step
        if args.resume and not start_from:
            last_fail = runner.state.last_failed_step()
            if last_fail:
                start_from = last_fail
                print(f"Resuming from: {last_fail}")
        success = runner.run(start_from=start_from)
        sys.exit(0 if success else 1)

    if args.scene_patch:
        print("[NOTICE] --scene-patch 已失效：增量渲染自 2026-09-03 起为默认行为"
              "（基线齐备即自动尝试，分类器裁定 PATCH/FULL）。如需强制全量渲染请用 --no-scene-patch。")

    try:
        runner = PipelineRunner(
            config_path=args.config,
            html_project=args.html,
            quick_fix=args.quick_fix,
            force=args.force,
            gate_mode=args.gate_mode,
            shrink=(not args.no_shrink),
            fresh=args.fresh,
            no_scene_patch=args.no_scene_patch,
            confirm_fresh=args.confirm_fresh,
            accept_over_budget=args.accept_over_budget,
            accept_over_render=args.accept_over_render,
            accept_media_untested=args.accept_media_untested,
            take_over_lock=args.take_over_lock,
            accept_render_env=args.accept_render_env,
            accept_text_fit_untested=args.accept_text_fit_untested,
            accept_bar_overflow_untested=args.accept_bar_overflow_untested,
            accept_cue_reveal_untested=args.accept_cue_reveal_untested,
            accept_pause_untested=args.accept_pause_untested,
            acceptance_mode=args.acceptance_mode,
            governance_evidence_dir=args.governance_evidence_dir,
            business_acceptance_file=args.business_acceptance_file,
        )
    except acceptance.AcceptanceInputError as exc:
        print(f"[ACCEPTANCE] ERROR: {exc}", file=sys.stderr)
        sys.exit(2)

    if args.status:
        runner.state.print_status()
        return

    if args.release_quarantine:
        sys.exit(runner.release_quarantine())

    start_from = None
    if args.step:
        start_from = args.step
    elif args.resume:
        # resume 前先做全链指纹校验，自动回退到最早失效步（而非仅上次失败步）
        dirty_step, reason = runner._earliest_rerun_step()
        if dirty_step:
            start_from = dirty_step
            print(f"Resume: full-chain fingerprint scan -> earliest step needing rerun = "
                  f"{dirty_step} ({reason})")
        else:
            print("Resume: all steps cache-valid, nothing to rerun.")

    runner.run(start_from=start_from)


if __name__ == "__main__":
    main()
