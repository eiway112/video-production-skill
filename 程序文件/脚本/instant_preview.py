#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
瞬时预览引擎 — 渲染前场景缩略图 + 动画密度分析

设计原则：
  把反馈环从 21 分钟（全量渲染）缩短到 5 秒（Chrome 截图）。
  渲染前即可发现视觉问题（留白过长、布局错乱、场景重叠）。

工作流：
  1. 启动 Chrome headless（--remote-debugging-port）
  2. 加载 HTML 文件（file:// URL）
  3. 对每个场景边界时间点：seek GSAP tl → 截图
  4. 拼接场景缩略图网格（Pillow）
  5. 分析 GSAP 时间戳密度，标注"动画荒漠"
  6. 输出预览报告

用法：
  python instant_preview.py --html index.html --config workflow_promo.json
  python instant_preview.py --html index.html --config workflow_promo.json --output preview.png
  python instant_preview.py --html index.html --config workflow_promo.json --density-only

输出：
  - preview_grid.png: 场景缩略图网格（每场景 2 帧：入场完成 + 结束前）
  - preview_report.txt: 动画密度分析 + 问题标注
"""

import base64
import json
import os
import re
import signal
import subprocess
import sys
import io
import time
import argparse
import tempfile
import shutil
from collections import Counter
from pathlib import Path

# 换包装保活对：持旧防旧包装析构关底层 buffer，持新防本轮新代被下个重绑点顶掉
# 后引用归零（无需 gc.collect 即 finalize）。理由详见 script_interface 内同名表。
# 用例105 锁定。
_streams_prev = (sys.stdout, sys.stderr)
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace', line_buffering=True)
sys.stderr = io.TextIOWrapper(sys.stderr.buffer, encoding='utf-8', errors='replace', line_buffering=True)
_streams_kept = (sys.stdout, sys.stderr)

# Import shared GSAP time resolution utilities (T-block aware)
sys.path.insert(0, str(Path(__file__).parent))
from _gsap_time_utils import parse_t_block, resolve_script_times
from _script_env import ROOT, PREVIEW_TEMP, QUALITY_DIR, resolve_narration_scenes, validate_managed_name
import _gate_status as gs

# Default Chrome path (same as HyperFrames uses)
DEFAULT_CHROME = r"C:\Program Files\Google\Chrome\Application\chrome.exe"


class CDPClient:
    """Minimal Chrome DevTools Protocol client over websocket."""

    def __init__(self, ws_url):
        import websocket
        self.ws = websocket.create_connection(
            ws_url, timeout=30, max_size=20 * 1024 * 1024,
            origin="http://localhost"
        )
        self._msg_id = 0
        self._events = []  # CDP events buffer

    def send(self, method, params=None, timeout=30):
        self._msg_id += 1
        msg = {"id": self._msg_id, "method": method}
        if params:
            msg["params"] = params
        self.ws.send(json.dumps(msg))

        # Wait for response with matching id (skip events)
        deadline = time.time() + timeout
        while time.time() < deadline:
            remaining = max(0.5, deadline - time.time())
            try:
                self.ws.settimeout(remaining)
                data = json.loads(self.ws.recv())
                if data.get("id") == self._msg_id:
                    if "error" in data:
                        raise RuntimeError(f"CDP error: {data['error']}")
                    return data.get("result", {})
                # It's an event, buffer it
                self._events.append(data)
            except Exception as e:
                if time.time() >= deadline:
                    raise TimeoutError(f"CDP {method} timed out after {timeout}s") from e
                continue
        raise TimeoutError(f"CDP {method} timed out after {timeout}s")

    def close(self):
        try:
            self.ws.close()
        except Exception:
            pass


def make_run_scratch(base=None):
    """本轮预览的工作目录＝`<预览临时区>/run_<pid>_<随机>`，父目录按需创建。

    唯一化做在**父目录**一层：Chrome profile 与 preview_captures 都落在它下面，故两支
    并发天然隔离（旧形态两处都是固定名，实测并发时两支全部零截图、其中一支直接报
    "browser is already running"，读数见 操作日志 [2026-10-15] 机制 条）。
    父目录 mkdir 不可省：预览区被上一轮收尾删空后，`mkdtemp(dir=...)` 会直接
    FileNotFoundError——本批首版即因此炸过一次（旧代码靠 os.makedirs 兜着）。
    """
    base = Path(base) if base else PREVIEW_TEMP
    base.mkdir(parents=True, exist_ok=True)
    return Path(tempfile.mkdtemp(prefix=f"run_{os.getpid()}_", dir=str(base)))


def cleanup_run_scratch(preview_temp_dir):
    """收尾只删**本轮**那个工作目录，返回被删路径（无对象时返回 None）。

    刻意不顺手回收其它轮次的 `run_*` 遗留：首版加了这条，并发实测当场把另一支正在用的
    目录删掉（那支日志先印 `Captured: 24 screenshots` 再印 `Capture manifest not found`
    ——截图与 manifest 一起被邻居的收尾清掉）。崩溃遗留因此保留，由 `过程产物/临时产物/`
    的龄期巡检点名（只报不删，属既有覆盖）；要真回收须走 project_cleanup 新增类别。
    同样刻意不再 rmtree 整个预览临时区：`HYPERFRAMES_PREVIEW_TEMP` 被指到某个已有内容的
    目录时，那会连它原有内容一并删掉（AGENTS.md 登记的翻转前置，本批兑现）。
    """
    if not preview_temp_dir:
        print("  Cleaned up: 本轮未创建预览工作目录（无对象可清理，非清理失败）")
        return None
    d = Path(preview_temp_dir)
    try:
        shutil.rmtree(str(d), ignore_errors=True)
        print(f"  Cleaned up: {d}")
    except Exception as cleanup_err:
        print(f"  Warning: could not clean {d}: {cleanup_err}")
    return d


def launch_chrome(chrome_path, port=9222):
    """Launch Chrome headless with remote debugging port.

    Profiles live under _script_env.PREVIEW_TEMP (project-managed temp area), one
    mkdtemp per launch, whole directory removed on cleanup.
    NOTE (2026-10-11): the previous wording here claimed "Chrome cannot handle
    Chinese characters in user-data-dir or screenshot paths". That was an
    unverified assertion, and the repo's own A/B probe disproved it (ASCII group and
    Chinese group both rc=0 with byte-identical PNG). Do not re-add it.
    """
    preview_temp_dir = str(PREVIEW_TEMP)
    os.makedirs(preview_temp_dir, exist_ok=True)
    user_data_dir = tempfile.mkdtemp(prefix="chrome_pv_", dir=preview_temp_dir)
    args = [
        chrome_path,
        "--headless=new",
        f"--remote-debugging-port={port}",
        f"--user-data-dir={user_data_dir}",
        "--window-size=1920,1080",
        "--disable-gpu",
        "--no-sandbox",
        "--remote-allow-origins=*",
        "--disable-web-security",
        "--disable-extensions",
        "--disable-background-networking",
        "--disable-default-apps",
        "--disable-sync",
        "--disable-translate",
        "--mute-audio",
        "--no-first-run",
        "--font-render-hinting=none",
        "--run-all-compositor-stages-before-draw",
        "--disable-features=PaintHolding",
    ]
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    # Wait for Chrome to start listening
    for _ in range(30):
        time.sleep(0.5)
        try:
            import urllib.request
            resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=2)
            if resp.status == 200:
                return proc, user_data_dir
        except Exception:
            continue
    raise RuntimeError("Chrome failed to start within 15 seconds")


def get_ws_url(port=9222):
    """Get websocket URL for the first Chrome tab."""
    import urllib.request
    resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/list", timeout=5)
    tabs = json.loads(resp.read())
    if not tabs:
        # Create a new tab
        resp = urllib.request.urlopen(f"http://127.0.0.1:{port}/json/new", timeout=5)
        tab = json.loads(resp.read())
    else:
        tab = tabs[0]
    return tab["webSocketDebuggerUrl"]


def capture_screenshot(cdp, clip=None):
    """Capture a screenshot and return as PNG bytes."""
    params = {"format": "png", "quality": 85}
    if clip:
        params["clip"] = clip
    result = cdp.send("Page.captureScreenshot", params, timeout=30)
    return base64.b64decode(result["data"])


def seek_and_capture(cdp, time_sec, wait_ms=300, skip_seek=False):
    """Seek GSAP timeline to a specific time and capture screenshot.

    Args:
        skip_seek: If True, skip GSAP seek and capture current frame directly.
    """
    if not skip_seek:
        # Seek the GSAP timeline
        js = f"""
        (function() {{
            if (typeof tl !== 'undefined' && tl && typeof tl.seek === 'function') {{
                tl.seek({time_sec}, false);
                // Force a render tick
                if (typeof gsap !== 'undefined') gsap.ticker.tick();
                return 'seeked';
            }}
            return 'no_timeline';
        }})()
        """
        result = cdp.send("Runtime.evaluate", {"expression": js, "returnByValue": True})
        status = result.get("result", {}).get("value", "unknown")
    else:
        status = "skipped"

    # Wait for DOM to settle
    time.sleep(wait_ms / 1000.0)

    return capture_screenshot(cdp), status


def analyze_animation_density(html_content, scenes, cover_duration=3.0):
    """Analyze GSAP animation density across the timeline.

    Returns list of (time_range, event_count, density_rating) tuples.
    """
    # Extract GSAP time positions from tl.to/tl.fromTo/tl.set calls
    script_match = re.search(r'<script>(.*?)</script>', html_content, re.DOTALL)
    if not script_match:
        return []

    script = script_match.group(1)

    # Parse T-block if present (structured timeline), resolve all timestamps
    t_map = parse_t_block(script)
    time_entries = resolve_script_times(script, t_map)
    gsap_times = [t for t, _ in time_entries]

    if not gsap_times:
        return []

    # Analyze density in 30-second windows
    total_dur = max(gsap_times) if gsap_times else 0
    window_size = 30.0
    results = []

    for start in range(0, int(total_dur) + 1, int(window_size)):
        end = start + window_size
        events = [t for t in gsap_times if start <= t < end]
        count = len(events)
        # Density rating
        if count == 0:
            rating = "DESERT"  # No animation in 30s window
        elif count < 3:
            rating = "SPARSE"  # Very few animations
        elif count < 6:
            rating = "OK"
        else:
            rating = "RICH"
        results.append((start, end, count, rating))

    return results


def check_preview_safety(manifest_entries, temp_dir):
    """字幕安全区预检（prefab 复盘决策一，2026-08-07）。

    复用 visual_boundary_check.measure_content_bottom 对 preview 截图测量
    content_bottom，把布局溢出的判定从“渲染完成后”前移到秒级预览：
    prefab-agent-launch 场景3 溢出 34px 曾消耗一次 37 分钟全量渲染才暴露，
    同类问题必须在预览阶段阻断。

    Args:
        manifest_entries: capture_manifest.json 的 scenes 列表
                          （每项含 sceneId / time / file）。
        temp_dir: preview 截图副本所在目录（preview_{file}）。

    Returns:
        violations: [{scene, content_bottom, overflow_px, time}]，每场景取最差样本。
    """
    from visual_boundary_check import (
        measure_content_bottom, frame_height, subtitle_safety_line)

    worst_per_scene = {}
    safety_line = None
    for entry in manifest_entries:
        dst = Path(temp_dir) / f"preview_{entry['file']}"
        if not dst.exists():
            continue
        bottom = measure_content_bottom(str(dst))
        if safety_line is None:
            # 安全区随画布高度等比缩放，沿用横版数值会误判竖版溢出
            safety_line = subtitle_safety_line(frame_height(str(dst)))
        sid = entry["sceneId"]
        if sid not in worst_per_scene or bottom > worst_per_scene[sid][0]:
            worst_per_scene[sid] = (bottom, entry.get("time", 0))

    if not worst_per_scene:
        print("\n  [Safety Zone Pre-check] 无可用预览截图，跳过")
        return []

    print(f"\n  [Safety Zone Pre-check] safety line y={safety_line}")
    violations = []
    for sid, (bottom, t) in sorted(worst_per_scene.items(), key=lambda kv: str(kv[0])):
        if bottom > safety_line:
            overflow = bottom - safety_line
            print(f"    \u2717 Scene {sid}: content_bottom=y{bottom} "
                  f"OVERFLOW {overflow}px @{t:.0f}s")
            violations.append({"scene": sid, "content_bottom": bottom,
                               "overflow_px": overflow, "time": t})
        else:
            print(f"    \u2713 Scene {sid}: content_bottom=y{bottom} "
                  f"gap={safety_line - bottom}px @{t:.0f}s")
    return violations


def composition_size_confirmed(cs) -> bool:
    """capture_manifest.composition_size 是否已确认（valid=true 且宽高为正数）。"""
    if not isinstance(cs, dict) or cs.get("valid") is not True:
        return False
    w, h = cs.get("width"), cs.get("height")
    return (isinstance(w, (int, float)) and not isinstance(w, bool)
            and isinstance(h, (int, float)) and not isinstance(h, bool)
            and w > 0 and h > 0)


_UNSET = object()


def layout_fullness_lines(section, composition_size=_UNSET, unconfirmed=None):
    """主体区填充率的**描述面**（2026-11-11 复盘批）：只读数、不裁定、不影响退出码。

    存在理由：安全门只裁 `content_bottom <= 安全线`——内容越多越贴线越易 FAIL，
    内容少则永远安全，压力是单向的。于是"少放、居中"成为过门最省力策略，留白在
    门禁全绿下出厂、以交付后投诉的形式到达（同题材两片实测填充率 0.411 对 0.640）。
    本行把"够不够满"在**渲染之前**摆到纸上，供作者与分镜模板审核节点第 7 项对照。

    口径：填充率＝可见内容墨迹的**外接盒**裁到主体区后的面积 ÷ 主体区面积
    （画布宽 × 字幕安全线）。安全线由 `visual_boundary_check.subtitle_safety_line`
    单源给出，本函数与取数侧都不另写数值。取数在 `preview_capture.js`（只回几何盒
    与画布尺寸），分母、裁剪与聚合在此——与 text_fit／bar_overflow 同一分工。
    逐场跨采样取**最大**填充率（与 presence_check 取峰值同纪律：晚揭示的场不得被
    入场中途的读数读成空）。

    为何不用"底沿空占比"（本批第一版口径，已废）：同一批快照字节、同一批时刻的
    三线 A/B 实测该口径**无区分力**——r03／本线／rev02 中位 18%／17%／21%，
    而被投诉的 rev02 与观感合格的 r03 在外接盒面积口径下是 0.411 对 0.640。
    底沿口径会把"内容窄条铺到底"读成满，恰是本批要防的形态。

    不设阈值、不点名合格与否（2026-10-10 常设裁定：不为观感新增门禁）。
    `unconfirmed` 非空（时间轴不可驱动/引用素材缺失）时同样不得输出正常读数。
    """
    head = "  [LAYOUT-FULLNESS] "
    if unconfirmed:
        return [head + f"UNTESTED — {unconfirmed}，"
                "填充率读数不得按未确认采样输出（取数断链不得读成已检查）"]
    if composition_size is not _UNSET and not composition_size_confirmed(composition_size):
        src = composition_size.get("source") if isinstance(composition_size, dict) else None
        return [head + f"UNTESTED — 画布尺寸未确认（source={src!r}），"
                "布局填充读数不得按回落画布输出（取数断链不得读成已检查）"]
    if not isinstance(section, dict):
        return [head + "UNTESTED — 捕获脚本未产出 layout_fill 段"
                "（取数没跑成，不得读成已检查）"]
    nodes = section.get("nodes")
    if not isinstance(nodes, list) or not nodes:
        return [head + "UNTESTED — layout_fill 无逐场读数（status_hint="
                f"{section.get('status_hint')!r}）；取数断链不得读成已检查"]
    try:
        from visual_boundary_check import subtitle_safety_line
    except ImportError as e:
        return [head + f"UNTESTED — 安全线判据模块不可用：{e}（不另写数值兜底）"]

    rows = []
    for nd in nodes:
        if not isinstance(nd, dict):
            continue
        canvas = nd.get("canvas")
        if not isinstance(canvas, dict):
            continue
        w, h = canvas.get("w"), canvas.get("h")
        if not (isinstance(w, (int, float)) and isinstance(h, (int, float))
                and w > 0 and h > 0):
            continue
        body_b = subtitle_safety_line(h)
        denom = w * body_b
        if not denom:
            continue
        best = None
        for rd in nd.get("readings") or []:
            ink = rd.get("ink") if isinstance(rd, dict) else None
            if not isinstance(ink, dict):
                fill = 0.0          # 该采样无可见墨迹＝空，是合法读数不是断链
            else:
                x1, y1 = max(0.0, ink.get("x", 0)), max(0.0, ink.get("y", 0))
                x2 = min(w, ink.get("x", 0) + ink.get("w", 0))
                y2 = min(body_b, ink.get("y", 0) + ink.get("h", 0))
                fill = max(0.0, x2 - x1) * max(0.0, y2 - y1) / denom
            if best is None or fill > best:
                best = fill
        if best is not None:
            rows.append((str(nd.get("key")), best, w, body_b))
    if not rows:
        return [head + "UNTESTED — layout_fill 有段但无一场可算"
                "（画布尺寸缺项或非法，取数断链）"]

    rows.sort(key=lambda r: r[1])
    vals = sorted(r[1] for r in rows)
    med = vals[len(vals) // 2]
    low = "／".join(f"{sid} {v:.0%}" for sid, v, _, _ in rows[:3])
    return [
        head + f"描述面不裁定：主体区 {rows[0][2]}×{rows[0][3]}（安全线同源），"
        f"填充率中位 {med:.0%}；最低三场 {low}",
        "    读法：填充率＝可见内容墨迹外接盒 ÷ 主体区面积，逐场取各采样最大值。"
        "安全门只裁不越线、裁不了够不够满；留白须在这里被看见，而不是交付后被投诉。"
        "居中容器与无余高吸收区是两种常见成因"
        "（见 HyperFrames_HTML模板参考基准.md §2.2）。",
    ]


def choreography_preview_lines(html_path):
    """预览期推进/静止读数（描述面**前移**，2026-11-21 观感决策点前移批；**本面不裁定**）。

    存在理由：卡片点亮节奏与场尾静止的读数此前只在**完工报告**（渲染之后）出现，
    发现"TTS 在讲、画面停住"时全量渲染已付过一次。本行把同一组读数搬进
    preview_report，渲染前可见——决策点前移，不新增门禁。

    口径与文案**单源**住 `choreography_profile.measure()` / `format_line()`：
    本函数只接线，并按 measure 已给出的逐场字段挑推进/信息层两组的最低覆盖与最长空段三场，
    不复制阈值、不自算覆盖率与中位（同 `frame_occupancy`/`layout_fullness` 的取舍）。

    边界：不设阈值、不进 issues、不改退出码（2026-10-10 常设裁定）。
    T 块缺失/HTML 读不回时判 UNTESTED 并点名理由——不得写 OK，也不得静默不出行。
    """
    head = "  [CHOREO-PREVIEW] "
    try:
        import choreography_profile as cp
    except Exception as e:                              # noqa: BLE001
        return [head + f"UNTESTED：编排判据模块不可用（{type(e).__name__}: {e}）"]
    try:
        m = cp.measure(html_path)
    except Exception as e:                              # noqa: BLE001
        return [head + f"UNTESTED：编排面取数异常（{type(e).__name__}: {e}）"]
    if not isinstance(m, dict) or "untested" in m:
        why = m.get("untested") if isinstance(m, dict) else "measure 返回非 dict"
        lines = [head + f"UNTESTED：{why}（不得读成「编排已检查且干净」）"]
        # 主面无读数而常驻锚子面可能仍有数：子面读数照常随行（模块内 format_line 同判据）
        try:
            sub = cp.format_line(m)
        except Exception:                               # noqa: BLE001
            sub = None
        if sub:
            lines.append("    " + sub)
        return lines

    line = cp.format_line(m)
    lines = [head + "描述面不裁定（判据与文案单源＝choreography_profile）：",
             "    " + line]
    per = [s for s in (m.get("per_scene") or []) if isinstance(s, dict)]

    def _bottom(key, reverse=False, unit="{:.3f}"):
        vals = [s for s in per if isinstance(s.get(key), (int, float))]
        vals.sort(key=lambda s: s[key], reverse=reverse)
        return "／".join(f"{s.get('scene')} " + unit.format(float(s[key]))
                         for s in vals[:3])

    low = _bottom("coverage_advance")
    gap = _bottom("advance_gap_max_s", reverse=True, unit="{:.2f}s")
    if low:
        lines.append("    覆盖率最低三场：" + low)
    if gap:
        lines.append("    最长无推进三场：" + gap)
    # 2026-11-22 换尺：整列亚像素位移与装饰循环同样涨推进腿，信息层两榜须并列点名
    info_low = _bottom("coverage_info")
    info_gap = _bottom("info_gap_max_s", reverse=True, unit="{:.2f}s")
    if info_low:
        lines.append("    信息层覆盖最低三场：" + info_low)
    if info_gap:
        lines.append("    最长无信息层变化三场：" + info_gap)
    return lines


def _numeric_scene_ids(items, key="scene_id"):
    """场景条目 → 数字 id 集合（兼容 scene_id 为 3 或 "s3" 两种写法）。"""
    ids = set()
    for it in items or []:
        raw = it.get(key)
        if raw is None:
            continue
        m = re.search(r'\d+', str(raw))
        if m:
            ids.add(int(m.group(0)))
    return ids


def compute_capture_gap(node_scenes, manifest_entries, capture_dir):
    """预览截图覆盖率裁定（2026-09-03）。

    Chrome 渲染进程中途崩溃时 capture manifest 只含部分场景，而脚本此前照旧打印
    [PASS] 且退出码 0——"没查"被读成"查了没问题"，与仓库已登记的
    "无记录既不能证真也不能证伪"同一缺陷形态。此处把覆盖缺口显式化。

    计"可实测"以 png 文件真正在位为准（instant_preview 复制到 temp_dir 的前置条件
    同源），而非 manifest 声明的 sceneId 条数。

    Returns: (gap_ids, covered_count, expected_count)
    """
    expected_ids = _numeric_scene_ids(node_scenes)
    measurable = [e for e in manifest_entries or []
                  if (Path(capture_dir) / e["file"]).exists()]
    captured_ids = _numeric_scene_ids(measurable, "sceneId")
    covered = captured_ids & expected_ids
    return sorted(expected_ids - covered), len(covered), len(expected_ids)


# ── 版面塌陷（每行字数）门禁：取数在 preview_capture.js，裁定在此 ──────────
#
# 存在理由：既有三条判据（字幕安全区预检、视觉边界、画面内容终检）管"越界"与"空场"，
# 没有一条管"字框过窄"。消费者副本一份**已交付**的竖屏片正文塌成每行 3 字的竖排列，
# 从预览到终检全程绿灯（读数见 操作日志.md [2026-10-12] 同名条与用例85 docstring）。
#
# 职责切分：JS 侧只报原始行盒读数（含逐元素跨采样最优值），本模块持有全部阈值与裁定——
# 一条判据不在两层各写一份，且"取数没跑成"由本层显式判 UNTESTED，不得由"没发现问题"短路。
TEXT_FIT_REQUIRED_KEYS = ("min_chars_per_line", "min_lines", "min_chars")
TEXT_FIT_RECORD_NAME = "_text_fit_check.json"


def load_text_fit_rules(rules_path=None):
    """读 config/quality/video_quality_rules.json → text_fit 节，返回 (rules, 归因)。

    fail-closed：缺文件／不可解析／缺节／缺键／值非正数一律返回 (None, 点名断在哪条腿)。
    本门禁**刻意不设默认阈值**：给一个回退常量即把"配置断链"读成"按某个数字查过且干净"。
    （与 `enhance_video_audio.pick_subtitle_palette` 的"读不到即回退深档"不同级——那条只
    换配色、不裁定合格与否；本条是门禁。）
    """
    path = Path(rules_path) if rules_path else QUALITY_DIR / "video_quality_rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"配置文件缺失：{path}"
    except (OSError, ValueError) as e:
        return None, f"配置文件不可解析：{path.name}（{type(e).__name__}: {e}）"
    section = data.get("text_fit") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return None, f"{path.name} 缺 text_fit 节（阈值断链，不得按猜测值裁定）"
    missing = [k for k in TEXT_FIT_REQUIRED_KEYS if k not in section]
    if missing:
        return None, f"{path.name} → text_fit 缺必需键 {missing}"
    rules = {}
    for key in TEXT_FIT_REQUIRED_KEYS:
        raw = section[key]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None, f"{path.name} → text_fit.{key} 不可解析为数值：{raw!r}"
        if not value > 0:
            return None, f"{path.name} → text_fit.{key} 非正数：{raw!r}"
        rules[key] = value
    return rules, None


def adjudicate_text_fit(fit, rules):
    """四态裁定 → (status, 报告行列表, findings)。

    判塌陷需三条**同时**成立（缺一即不判，2026-10-12 三件实测标定）：
      ① 行盒数 ≥ min_lines（收到 2，覆盖"2 行 × 极低字数"形态；旧探针取 3 会漏）
      ② 实测每行字数 < min_chars_per_line
      ③ 盒容量（getBoundingClientRect 宽／font-size，CJK 字宽≈1em）亦 < min_chars_per_line
    第③条是必需的区分项而非加严：短文本落在宽盒里自然折行不是塌陷。实测竖屏卡片标题
    "❸没发现≠没问题"（8 字／2 行＝每行 4 字、盒容 7.4 字）只按②会被判成缺陷，而它排版正常；
    真病灶那两枚的盒容只有 2.0 字（44px 框／22px 字）。

    测量面对象为 0 → NOT_APPLICABLE，不判 PASS：已交付的 13 场横屏件
    已交付的 13 场横屏知识口播件与竖屏骨架在 1920/1080 画布下正文极少折行，实测候选 0 个，
    此时判 PASS 即把"无对象"读成"查过且干净"（A04 同族）。
    """
    label = f"阈值：每行 ≥ {rules['min_chars_per_line']:g} 字" \
            f"／折行 ≥ {rules['min_lines']:g} 行／盒容 < {rules['min_chars_per_line']:g} 字才判塌陷"
    if fit is None:
        return gs.UNTESTED, [f"  [TEXT-FIT] UNTESTED — 捕获脚本未产出 text_fit 段"
                             f"（脚本版本不符或该步未跑），本项无从裁定；{label}"], [], {}
    if not isinstance(fit, dict):
        return (gs.UNTESTED,
                [f"  [TEXT-FIT] UNTESTED — text_fit 段不是对象（实取 "
                 f"{type(fit).__name__}），本项无从裁定；{label}"], [],
                {"reason": "text_fit_not_mapping"})
    hint = fit.get("status_hint")
    if hint:
        why = {"thresholds_not_passed": "调用方未传阈值 " + str(fit.get("missing")),
               "measure_failed": "取数异常 " + str(fit.get("error")),
               "no_time_source": "页面无 S-block／T-block 且 config 无场景窗口，"
                                 "稳态采样时刻无从落位"}.get(hint, str(hint))
        return gs.UNTESTED, [f"  [TEXT-FIT] UNTESTED — {why}；{label}"], [], dict(fit)

    raw_nodes = fit.get("nodes", [])
    if not isinstance(raw_nodes, list):
        # 取数面结构不符（版本不符或被改坏）→ 无从裁定，不得靠异常炸掉整轮预览
        return (gs.UNTESTED,
                [f"  [TEXT-FIT] UNTESTED — text_fit.nodes 不是列表"
                 f"（实取 {type(raw_nodes).__name__}），本项无从裁定；{label}"],
                [], {"reason": "nodes_not_list"})

    def _num(v):
        """读数必须是有限正数；None/字符串/NaN/Inf（JS 侧 Infinity 经 JSON 即 null）一律不算取到。"""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f and f not in (float("inf"), float("-inf")) else None

    nodes, unreadable = [], []
    for n in raw_nodes:
        if not isinstance(n, dict):
            unreadable.append((str(n)[:24], "节点不是对象"))
            continue
        lines_ = _num(n.get("lines"))
        chars_ = _num(n.get("chars"))
        if lines_ is None or chars_ is None:
            # 连"是否够上候选门槛"都无从判定＝同样是取数断链，不得静默把该节点当不存在
            # （若 JS 把 lines 改名，全量节点静默消失会伪装成"测量面无对象"的合法 N/A）
            missing = [k for k in ("lines", "chars") if _num(n.get(k)) is None]
            unreadable.append((str(n.get("key", "?"))[:36], "缺 " + "/".join(missing)))
            continue
        if lines_ >= rules["min_lines"] and chars_ >= rules["min_chars"]:
            cpl_, cap_ = _num(n.get("cpl")), _num(n.get("capacity"))
            if cpl_ is None or cap_ is None:
                # 已过候选门槛却缺核心读数＝取数断链，判未测并点名——
                # 绝不退回"缺即视为达标"的默认值（那会把改名/漏发读成查过且干净）
                missing = [k for k, v in (("cpl", n.get("cpl")),
                                          ("capacity", n.get("capacity"))) if _num(v) is None]
                unreadable.append((str(n.get("key", "?"))[:36], "缺 " + "/".join(missing)))
                continue
            # 数值单独存一对已验证的副本用于比较；原读数按 JS 发来的形态留给报告面
            # （`2` 与 `2.0` 的字面差异属显示面，不得因解析而改动既有报告文案）
            nodes.append(dict(n, _cpl=cpl_, _capacity=cap_))

    findings = [n for n in nodes
                if n["_cpl"] < rules["min_chars_per_line"]
                and n["_capacity"] < rules["min_chars_per_line"]]
    meta = {"time_src": fit.get("time_src"), "samples": fit.get("samples"),
            "measured_nodes": fit.get("measured_nodes"), "candidates": len(nodes),
            "unreadable": len(unreadable)}
    head = (f"  [TEXT-FIT] 时刻源={fit.get('time_src')} 采样 {fit.get('samples')} 次 "
            f"候选节点 {fit.get('measured_nodes')} 个（{label}）")
    if findings:
        lines = [f"  [TEXT-FIT] FAIL — {len(findings)} 个文本节点塌成竖排"] + [head]
        for n in sorted(findings, key=lambda x: x.get("cpl", 0))[:10]:
            lines.append(f"    ✗ {n.get('key')}: 每行 {n.get('cpl')} 字"
                         f"（{n.get('chars')} 字／{n.get('lines')} 行，"
                         f"盒宽 {n.get('box_w')}px／字号 {n.get('font_px')}px＝盒容 "
                         f"{n.get('capacity')} 字）@{n.get('at')}s")
        lines.append("    -> 该框放不下设计下限要求的字数；修向＝加宽容器或缩短文本"
                     "（版面骨架的 min-width:calc(var(--min-cpl)*var(--fs-body)) 即此规则的设计侧实现）")
        return gs.FAIL, lines, findings, meta
    if unreadable:
        # 有节点够上了候选门槛、却没有可用读数＝取数断链。判未测并逐节点点名，
        # 既不得读成 PASS（缺键即视为达标），也不得读成 NOT_APPLICABLE（那是"测量面无对象"）。
        # 位置在 findings 之后、PASS 之前：即便其余节点全部达标，断链面也不被"其余节点"洗白。
        detail = "；".join(f"{k}（{why}）" for k, why in unreadable[:10])
        return (gs.UNTESTED,
                [f"  [TEXT-FIT] UNTESTED — {len(unreadable)} 个候选节点缺核心读数：{detail}"
                 f"（取数面与裁定面字段名不一致，或该值在 JS 侧为 Infinity/NaN）；{label}"],
                [], meta)
    if not nodes:
        return (gs.NOT_APPLICABLE,
                [f"  [TEXT-FIT] NOT_APPLICABLE — 测量面无候选节点"
                 f"（折行 ≥ {rules['min_lines']:g} 行且字符 ≥ {rules['min_chars']:g} 的自持文本节点 0 个），"
                 f"本项不裁定也不计通过"] + [head], [], meta)
    return (gs.PASS,
            [f"  [TEXT-FIT] PASS — {len(nodes)} 个候选节点每行字数均达下限"] + [head], [], meta)


def _write_check_record(record_name, temp_dir, status, findings, meta,
                        report_lines=None, decision=None):
    """裁定文件级留痕的共享实现：落项目 temp 的 `record_name`。

    "检查点跑过"需要正证据而不是由"没有异常记录"反推（与 duration_budget 通过路径
    留痕同判据），故 PASS 亦写盘；每次预览全量覆写本轮结论，读取侧只信当轮文件。
    """
    record = {
        "status": status,
        "at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "findings": findings,
        "thresholds": meta.get("thresholds") or None,
        "time_src": meta.get("time_src"),
        "samples": meta.get("samples"),
        "measured_nodes": meta.get("measured_nodes"),
        "candidates": meta.get("candidates"),
    }
    if report_lines:
        record["report_lines"] = [str(x).strip() for x in report_lines]
    if decision:
        record["decision"] = decision
    # 词级时刻真伪的独立第二数（2026-12-04 复盘 P1）：PASS 轮 findings 为空，若不同步
    # 落盘重放计数，事后只剩一句 PASS、无从知道它比对过对齐记录还是压根没接这条腿。
    if meta.get("anchor_replay") is not None:
        record["anchor_replay"] = meta["anchor_replay"]
    path = Path(temp_dir) / record_name
    path.write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def write_text_fit_record(temp_dir, status, findings, meta, report_lines=None, decision=None):
    """text_fit 裁定留痕（_text_fit_check.json）——语义见 _write_check_record。"""
    return _write_check_record(TEXT_FIT_RECORD_NAME, temp_dir, status, findings, meta,
                               report_lines=report_lines, decision=decision)


# ── 底部对齐容器纵向溢出（柱状图压字）判据：取数在 preview_capture.js，裁定在此 ──────
#
# 存在理由：柱状图画在"底部对齐容器"里（flex 容器，子项贴容器底），柱子写高后
# 整体越过容器顶边、压在前文标题上——2026-10-15 用户在一支交付件上肉眼报"数值柱压住
# 了标题"，而当时六维审计与全部既有预览判据（字幕安全区、视觉边界、text_fit）全绿：
# 它们量"是否越出画布"与"字框是否过窄"，没有一条量"容器内元素是否探出容器顶"。
#
# 与 text_fit 的三处刻意不同（各有存在理由，不得对称化）：
#   ① JS 侧逐容器**跨采样取最坏（max）**——溢出是几何事实，"晚场动画才溢出"用取最优
#      会被稳态前的读数洗白；text_fit 取最优（t=0 会把宽度动画中的元素误判成塌陷）。
#   ② 阈值**不下传取数面**：结构识别（flex + flex-end 容器）无阈值参数，候选表全量
#      回报含未溢出者；text_fit 的阈值决定"哪些节点进入测量面"，故必须下传。
#   ③ tolerance 合法域含 0（零容忍＝最严方向）：text_fit 的"非正数即断链"是因为那边
#      0 会把门禁放宽到永不触发；这边 0 只是"不许任何溢出"，放宽方向是**负值**。
BAR_OVERFLOW_REQUIRED_KEYS = ("tolerance_px",)
BAR_OVERFLOW_RECORD_NAME = "_bar_overflow_check.json"


def load_bar_overflow_rules(rules_path=None):
    """读 config/quality/video_quality_rules.json → bar_overflow 节，返回 (rules, 归因)。

    fail-closed：缺文件／不可解析／缺节／缺键／值不可解析（含 NaN/Inf）／负值一律返回
    (None, 点名断在哪条腿)。**不设默认阈值**：给回退常量即把"配置断链"读成"按某数字查过且干净"。
    """
    path = Path(rules_path) if rules_path else QUALITY_DIR / "video_quality_rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"配置文件缺失：{path}"
    except (OSError, ValueError) as e:
        return None, f"配置文件不可解析：{path.name}（{type(e).__name__}: {e}）"
    section = data.get("bar_overflow") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return None, f"{path.name} 缺 bar_overflow 节（阈值断链，不得按猜测值裁定）"
    missing = [k for k in BAR_OVERFLOW_REQUIRED_KEYS if k not in section]
    if missing:
        return None, f"{path.name} → bar_overflow 缺必需键 {missing}"
    rules = {}
    for key in BAR_OVERFLOW_REQUIRED_KEYS:
        raw = section[key]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None, f"{path.name} → bar_overflow.{key} 不可解析为数值：{raw!r}"
        if not (value >= 0 and value < float("inf")):
            return None, (f"{path.name} → bar_overflow.{key} 非法（须有限非负数，"
                          f"0=零容忍）：{raw!r}")
        rules[key] = value
    return rules, None


def adjudicate_bar_overflow(bar, rules):
    """四态裁定 → (status, 报告行列表, findings, meta)。

    判据：`overflow_px = 内容盒顶边（rect.top + borderTop + paddingTop）− 后代可见元素
    union 顶边`（取数实现见 preview_capture.js measureBarOverflow），findings 边界
    `> tolerance_px`——亚像素舍入属噪声，真病灶实测 14~66px 量级。

    `overflow_px` 为负是**正常态**（内容在容器内），故读数校验"有限数"而非"正数"；
    对象为 0 → NOT_APPLICABLE 不判 PASS（同 text_fit，A04 同族）。
    """
    tol = rules["tolerance_px"]
    label = f"阈值：内容盒顶边 − 后代 union 顶边 > {tol:g}px 判溢出"
    if bar is None:
        return gs.UNTESTED, [f"  [BAR-OVERFLOW] UNTESTED — 捕获脚本未产出 bar_overflow 段"
                             f"（脚本版本不符或该步未跑），本项无从裁定；{label}"], [], {}
    if not isinstance(bar, dict):
        return (gs.UNTESTED,
                [f"  [BAR-OVERFLOW] UNTESTED — bar_overflow 段不是对象（实取 "
                 f"{type(bar).__name__}），本项无从裁定；{label}"], [],
                {"reason": "bar_overflow_not_mapping"})
    hint = bar.get("status_hint")
    if hint:
        why = {"measure_failed": "取数异常 " + str(bar.get("error")),
               "no_time_source": "页面无 S-block／T-block 且 config 无场景窗口，"
                                 "稳态采样时刻无从落位"}.get(hint, str(hint))
        return gs.UNTESTED, [f"  [BAR-OVERFLOW] UNTESTED — {why}；{label}"], [], dict(bar)

    raw_nodes = bar.get("nodes", [])
    if not isinstance(raw_nodes, list):
        return (gs.UNTESTED,
                [f"  [BAR-OVERFLOW] UNTESTED — bar_overflow.nodes 不是列表"
                 f"（实取 {type(raw_nodes).__name__}），本项无从裁定；{label}"],
                [], {"reason": "nodes_not_list"})

    def _num(v):
        """读数必须是有限数；None/字符串/NaN/±Inf（JS 侧经 JSON 即 null）一律不算取到。
        与 text_fit 的 _num 刻意不同：此处**负值合法**（内容在容器内即负溢出）。"""
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f and f not in (float("inf"), float("-inf")) else None

    nodes, unreadable = [], []
    for n in raw_nodes:
        if not isinstance(n, dict):
            unreadable.append((str(n)[:24], "节点不是对象"))
            continue
        ov_ = _num(n.get("overflow_px"))
        if ov_ is None:
            unreadable.append((str(n.get("key", "?"))[:36], "缺 overflow_px"))
            continue
        nodes.append(dict(n, _overflow=ov_))

    findings = [n for n in nodes if n["_overflow"] > tol]
    meta = {"time_src": bar.get("time_src"), "samples": bar.get("samples"),
            "measured_nodes": bar.get("measured_nodes"), "candidates": len(nodes),
            "unreadable": len(unreadable)}
    head = (f"  [BAR-OVERFLOW] 时刻源={bar.get('time_src')} 采样 {bar.get('samples')} 次 "
            f"候选容器 {bar.get('measured_nodes')} 个（{label}）")
    if findings:
        lines = [f"  [BAR-OVERFLOW] FAIL — {len(findings)} 个底部对齐容器内元素探出容器顶"] + [head]
        for n in sorted(findings, key=lambda x: -x["_overflow"])[:10]:
            lines.append(f"    ✗ {n.get('key')}: 溢出 {n.get('overflow_px')}px"
                         f"（内容顶边 y{n.get('content_top')} / 后代顶边 y{n.get('union_top')}，"
                         f"盒高 {n.get('box_h')}px）@{n.get('at')}s")
        lines.append("    -> 容器里的内容整体高过容器＝上沿压到前文；修向＝加高容器／减柱高／"
                     "调纵向分配，勿压在标题上")
        return gs.FAIL, lines, findings, meta
    if unreadable:
        # 有容器进了候选面却没有可用读数＝取数断链。判未测并逐节点点名，
        # 既不得读成 PASS（缺键即视为达标），也不得读成 N/A（那是"测量面无对象"）。
        # 位置在 findings 之后、PASS 之前：其余容器全部达标不得把断链面洗白。
        detail = "；".join(f"{k}（{why}）" for k, why in unreadable[:10])
        return (gs.UNTESTED,
                [f"  [BAR-OVERFLOW] UNTESTED — {len(unreadable)} 个候选容器缺核心读数：{detail}"
                 f"（取数面与裁定面字段名不一致，或该值在 JS 侧为 Infinity/NaN）；{label}"],
                [], meta)
    if not nodes:
        return (gs.NOT_APPLICABLE,
                [f"  [BAR-OVERFLOW] NOT_APPLICABLE — 测量面无候选容器"
                 f"（computed display:flex/inline-flex 且子项底部对齐的容器 0 个），"
                 f"本项不裁定也不计通过"] + [head], [], meta)
    return (gs.PASS,
            [f"  [BAR-OVERFLOW] PASS — {len(nodes)} 个候选容器内容均未探出容器顶"] + [head],
            [], meta)


def write_bar_overflow_record(temp_dir, status, findings, meta, report_lines=None, decision=None):
    """bar_overflow 裁定留痕（_bar_overflow_check.json）——语义见 _write_check_record。"""
    return _write_check_record(BAR_OVERFLOW_RECORD_NAME, temp_dir, status, findings, meta,
                               report_lines=report_lines, decision=decision)


CUE_REVEAL_REQUIRED_KEYS = ("pre_seconds", "post_seconds", "visible_opacity_min")
CUE_REVEAL_RECORD_NAME = "_cue_reveal_sync_check.json"
# 与 `cue_resolve.resolve_cue:170`／`preview_capture.js` 的场窗比较同一档容差：
# 写盘值与重放值都按 round(t,3) 落，逐位相等才成立，0.001 已是宽口径。
CUE_ANCHOR_TOLERANCE_SECONDS = 0.001


def _empty_anchor_facts(manifest_path=None):
    """项目没有 CUE 声明时的空事实：键齐备但**不产裁定**（adjudicate 只在有节点时读它）。"""
    return {"manifest": str(manifest_path) if manifest_path else None, "entries": 0,
            "declared_entries": 0, "declaration_keys": 0,
            "tiers": {}, "value_mismatch": [], "sentence_tier": [],
            "tier_stale": [], "scene_missing": [], "recheck_not_pass": [],
            "declaration_invalid": [], "map_missing_declared": [], "map_extra_keys": [],
            "declaration_conflict": [], "ambiguous": []}


def load_cue_anchor_facts(html_content, manifest_path, cue_resolve_module=None):
    """独立第二数：把写盘 CUE-MAP 的每条时刻与**对齐记录重放值**逐条对撞。

    存在理由（2026-12-04 复盘 P1）：`adjudicate_cue_reveal_sync` 的 `cue_at` 取自
    `window.__cueRevealMap`，即门禁与被测动画读同一个数——写盘值若是设计期按 4.33
    发音字符/秒估的、或换锚后未重写，门禁结构上必然判 PASS，"估算 → 实测"这个切换点
    全仓无独立校验。本函数从 `_timeline_manifest.json` 另取一数，与块内值对撞。

    返回 (facts, None) 或 (None, 归因)——**取不到数不得当成没有缺陷**：
    manifest 不在位／不可解析／块内某场在记录里没有条目，一律以归因带回，调用侧判 UNTESTED。
    取数全程走 `cue_resolve` 公开函数（`parse_cue_map` / `lookup_scene` / `resolve_cue`），
    本模块不复制第二份判据、不另起一套对齐。
    """
    try:
        cr = cue_resolve_module or __import__("cue_resolve")
    except ImportError as e:
        return None, f"cue_resolve 模块取不回（{e}）"
    parsed = cr.parse_cue_map(html_content)
    if not parsed["has_block"]:
        return None, "HTML 没有 CUE-MAP 块，档位与时刻无从重放对撞"
    if parsed["problems"]:
        return None, "CUE-MAP 块解析异常：" + "；".join(parsed["problems"][:3])
    try:
        rec = cr.load_manifest(str(manifest_path))
    except FileNotFoundError:
        return None, f"对齐记录不在位（{manifest_path}），独立第二数无从取数"
    except (OSError, ValueError) as e:
        return None, f"对齐记录不可解析（{type(e).__name__}: {e}）"
    if not rec:
        return None, f"对齐记录没有场景条目（{manifest_path}）"
    decls = cr.scan_cue_declarations(html_content)
    decl_matches = {}
    declared_tokens = []
    declaration_invalid = []
    for d in decls:
        sid, cue = d.get("scene_id"), d.get("cue")
        if not sid or not cue:
            declaration_invalid.append(f"{sid}:{cue}")
            continue
        key = f"{sid}:{cue}"
        declared_tokens.append(key)
        phrase = d.get("match") if d.get("match") is not None else cue
        decl_matches.setdefault(key, set()).add(phrase)
    declared_set = set(declared_tokens)
    written_set = set(parsed["entries"].keys())
    facts = {"manifest": str(manifest_path), "entries": len(parsed["entries"]),
             "declared_entries": len(declared_tokens),
             "declaration_keys": len(declared_set),
             "tiers": {}, "value_mismatch": [], "sentence_tier": [],
             "tier_stale": [], "scene_missing": [], "recheck_not_pass": [],
             "declaration_invalid": declaration_invalid,
             "map_missing_declared": sorted(declared_set - written_set),
             "map_extra_keys": sorted(written_set - declared_set),
             "declaration_conflict": sorted(k for k, ms in decl_matches.items() if len(ms) > 1),
             "ambiguous": []}
    for key, entry in parsed["entries"].items():
        scene = cr.lookup_scene(rec, entry["scene"])
        if scene is None:
            facts["scene_missing"].append(key)
            continue
        matches = decl_matches.get(key)
        if not matches:
            phrase = entry["cue"]
        elif len(matches) == 1:
            phrase = next(iter(matches))
        else:
            facts["recheck_not_pass"].append(
                {"key": key, "status": "UNTESTED",
                 "reason": "同键声明匹配片段冲突，无从重放"})
            continue
        r = cr.resolve_cue(phrase, norm=scene.get("norm"), chars=scene.get("chars"),
                           sentences=scene.get("sentences"))
        tier = r.get("anchor") or "未物化"
        facts["tiers"][tier] = facts["tiers"].get(tier, 0) + 1
        if r["status"] != cr.PASS:
            facts["recheck_not_pass"].append(
                {"key": key, "status": r["status"], "reason": r.get("reason", "")})
        if r.get("t") is not None and abs(float(r["t"]) - float(entry["t"])) \
                > CUE_ANCHOR_TOLERANCE_SECONDS:
            facts["value_mismatch"].append(
                {"key": key, "written": entry["t"], "measured": r["t"],
                 "delta": round(abs(float(r["t"]) - float(entry["t"])), 3)})
        if tier != cr.ANCHOR_CHAR:
            facts["sentence_tier"].append(
                {"key": key, "anchor": tier, "ratio": r.get("matched_ratio"),
                 "evidence": r.get("evidence")})
        if r.get("evidence") == "word_char_ambiguous":
            facts["ambiguous"].append(
                {"key": key, "occurrences": r.get("occurrences"), "t": r.get("t")})
        if entry.get("anchor") and entry["anchor"] != tier:
            facts["tier_stale"].append(
                {"key": key, "written": entry["anchor"], "measured": tier})
    return facts, None


def load_cue_reveal_rules(rules_path=None):
    path = Path(rules_path) if rules_path else QUALITY_DIR / "video_quality_rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"配置文件缺失：{path}"
    except (OSError, ValueError) as e:
        return None, f"配置文件不可解析：{path.name}（{type(e).__name__}: {e}）"
    section = data.get("cue_reveal_sync") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return None, f"{path.name} 缺 cue_reveal_sync 节（阈值断链，不得按猜测值裁定）"
    missing = [k for k in CUE_REVEAL_REQUIRED_KEYS if k not in section]
    if missing:
        return None, f"{path.name} → cue_reveal_sync 缺必需键 {missing}"
    rules = {}
    for key in CUE_REVEAL_REQUIRED_KEYS:
        raw = section[key]
        if isinstance(raw, bool):
            return None, f"{path.name} → cue_reveal_sync.{key} 不得为布尔值：{raw!r}"
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None, f"{path.name} → cue_reveal_sync.{key} 不可解析为数值：{raw!r}"
        if key == "visible_opacity_min":
            valid = 0 < value <= 1
        else:
            valid = 0 < value < float("inf")
        if not valid:
            return None, (f"{path.name} → cue_reveal_sync.{key} 非法：{raw!r}"
                          "（秒数须有限正数，不透明度须在 (0,1]）")
        rules[key] = value
    return rules, None


def adjudicate_cue_reveal_sync(cue, rules, anchor_facts=None):
    import cue_resolve as cr
    label = (f"阈值：CUE 前 {rules['pre_seconds']:g}s／后 {rules['post_seconds']:g}s "
             f"可见线 {rules['visible_opacity_min']:g}")
    if cue is None:
        return gs.UNTESTED, [f"  [CUE-REVEAL] UNTESTED — 捕获脚本未产出 cue_reveal_sync 段；{label}"], [], {}
    if not isinstance(cue, dict):
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — cue_reveal_sync 段不是对象；{label}"], [],
                {"reason": "cue_reveal_not_mapping"})

    def _number(value):
        return (isinstance(value, (int, float)) and not isinstance(value, bool)
                and value == value and value not in (float("inf"), float("-inf")))

    def _readable(node):
        if not isinstance(node, dict):
            return False
        if not all(isinstance(node.get(k), str) for k in
                   ("scene", "cue", "key", "selector", "reason")):
            return False
        if node["key"] != node["scene"] + ":" + node["cue"]:
            return False
        status = node.get("status")
        if status not in {"PASS", "FAIL", "UNTESTED"}:
            return False
        if status == "UNTESTED":
            return True
        action = node.get("action", cr.DEFAULT_CUE_ACTION)
        if action not in cr.CUE_ACTIONS:
            return False
        numeric_fail_reasons = {
            "visible_before_cue", "not_visible_at_cue", "not_present_before_cue",
            "emphasis_not_observed"}
        if status == "PASS" or (status == "FAIL" and node.get("reason") in numeric_fail_reasons):
            numeric_keys = ("cue_at", "pre_at", "post_at", "pre_opacity", "post_opacity",
                            "pre_area", "post_area")
            if not all(_number(node.get(k)) for k in numeric_keys):
                return False
            if not (node["pre_at"] < node["cue_at"] < node["post_at"]):
                return False
            if not (abs(node["pre_at"] - (node["cue_at"] - rules["pre_seconds"])) <= 1e-6
                    and abs(node["post_at"] - (node["cue_at"] + rules["post_seconds"])) <= 1e-6):
                return False
            if not (0 <= node["pre_opacity"] <= 1 and 0 <= node["post_opacity"] <= 1):
                return False
            if node["pre_area"] < 0 or node["post_area"] < 0:
                return False
            for prefix in ("pre", "post"):
                css_visible = node.get(prefix + "_css_visible")
                if not isinstance(css_visible, bool):
                    return False
                expected = (css_visible and node[prefix + "_area"] > 0
                            and node[prefix + "_opacity"] >= rules["visible_opacity_min"])
                if node.get(prefix + "_visible") is not expected:
                    return False
            if status == "PASS":
                if node.get("reason") != "":
                    return False
                if action == "reveal":
                    return (node.get("pre_visible") is False
                            and node.get("post_visible") is True and node["post_area"] > 0)
                if action == "present":
                    return (node.get("pre_visible") is True
                            and node.get("post_visible") is True
                            and node["pre_area"] > 0 and node["post_area"] > 0)
                changed = node.get("changed_props")
                return (node.get("pre_visible") is True
                        and node.get("post_visible") is True
                        and node["pre_area"] > 0 and node["post_area"] > 0
                        and isinstance(changed, list) and len(changed) > 0
                        and all(isinstance(x, str) and x for x in changed))
            reason = node.get("reason")
            if reason == "visible_before_cue":
                return action == "reveal" and node.get("pre_visible") is True
            if reason == "not_present_before_cue":
                return action in {"present", "emphasis"} and node.get("pre_visible") is False
            if reason == "not_visible_at_cue":
                return node.get("post_visible") is False
            changed = node.get("changed_props")
            return (action == "emphasis"
                    and node.get("pre_visible") is True
                    and node.get("post_visible") is True
                    and isinstance(changed, list) and len(changed) == 0)
        if status == "FAIL":
            if node["reason"] == "cue_key_missing":
                return True
            if node["reason"] == "cue_outside_scene":
                numeric_keys = ("cue_at", "scene_start", "scene_end")
                if not all(_number(node.get(k)) for k in numeric_keys):
                    return False
                return (node.get("time_src") in {"S-block", "T-block", "config-scenes"}
                        and node["scene_end"] >= node["scene_start"]
                        and (node["cue_at"] < node["scene_start"] - 0.001
                             or node["cue_at"] > node["scene_end"] + 0.001))
            return False
        return True

    def _runtime_keys_match():
        keys = cue.get("keys")
        nodes = cue.get("nodes")
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            return False
        if not isinstance(nodes, list):
            return False
        node_keys = []
        for node in nodes:
            if not isinstance(node, dict) or not isinstance(node.get("key"), str):
                return False
            node_keys.append(node["key"])
        return Counter(keys) == Counter(node_keys)

    runtime_keys_match = _runtime_keys_match()
    raw_nodes = cue.get("nodes")
    trusted_fails = [node for node in raw_nodes
                     if isinstance(node, dict) and node.get("status") == "FAIL"
                     and _readable(node)] if runtime_keys_match and isinstance(raw_nodes, list) else []
    if cue.get("fatal") == "cue_map_unavailable":
        finding = {"reason": "cue_map_unavailable", "declarations": cue.get("declarations")}
        return (gs.FAIL,
                [f"  [CUE-REVEAL] FAIL — 声明了 data-cue-at，但运行期没有 CUE-MAP；{label}"],
                [finding], dict(cue))
    if cue.get("fatal") == "declaration_count_mismatch":
        finding = {"reason": "declaration_count_mismatch",
                   "expected": cue.get("expected_declarations"),
                   "actual": cue.get("actual_declarations")}
        return (gs.FAIL,
                [f"  [CUE-REVEAL] FAIL — 静态 HTML 声明 {finding['expected']} 条，"
                 f"取数段声明 {finding['actual']} 条；{label}"],
                [finding], dict(cue))
    if cue.get("fatal") == "declaration_identity_mismatch":
        finding = {"reason": "declaration_identity_mismatch",
                   "expected": cue.get("expected_keys"),
                   "actual": cue.get("actual_keys")}
        return (gs.FAIL,
                [f"  [CUE-REVEAL] FAIL — 静态 HTML 与取数段的 (scene_id, cue) "
                 f"身份不一致；期望 {finding['expected']}，实际 {finding['actual']}；{label}"],
                [finding], dict(cue))
    if cue.get("fatal") == "declaration_identity_unreadable":
        if trusted_fails:
            return (gs.FAIL,
                    [f"  [CUE-REVEAL] FAIL — 已测到 {len(trusted_fails)} 个元素未按 CUE 节奏揭示；"
                     f"声明身份列表同时不可读；{label}"],
                    trusted_fails, {"reason": "measured_fail",
                                     "declaration_identity_unreadable": True})
        finding = {"reason": "declaration_identity_unreadable",
                   "actual": cue.get("actual_keys")}
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — 取数段未返回可核对的声明身份列表；{label}"],
                [finding], dict(cue))
    hint = cue.get("status_hint")
    if hint:
        if trusted_fails:
            return (gs.FAIL,
                    [f"  [CUE-REVEAL] FAIL — 已测到 {len(trusted_fails)} 个元素未按 CUE 节奏揭示；"
                     f"取数同时报告 {hint}；{label}"],
                    trusted_fails, {"reason": "measured_fail", "status_hint": hint})
        why = {"thresholds_not_passed": "调用方未传阈值 " + str(cue.get("missing")),
               "declaration_count_mismatch": (
                   f"静态 HTML 声明 {cue.get('expected_declarations')} 条，取数段声明 "
                   f"{cue.get('actual_declarations')} 条"),
               "measure_failed": "取数异常 " + str(cue.get("error")),
               "timeline_unavailable": "页面没有可 seek 的 GSAP 主时间轴"}.get(hint, str(hint))
        return gs.UNTESTED, [f"  [CUE-REVEAL] UNTESTED — {why}；{label}"], [], dict(cue)
    declarations = cue.get("declarations")
    if not isinstance(declarations, int) or isinstance(declarations, bool) or declarations < 0:
        if trusted_fails:
            return (gs.FAIL,
                    [f"  [CUE-REVEAL] FAIL — 已测到 {len(trusted_fails)} 个元素未按 CUE 节奏揭示；"
                     f"声明计数同时不可读；{label}"],
                    trusted_fails, {"reason": "measured_fail", "declarations_unreadable": True})
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — declarations 不是非负整数；{label}"], [],
                {"reason": "declarations_unreadable"})
    raw_nodes = cue.get("nodes")
    if declarations == 0:
        if raw_nodes not in ([], None):
            count = len(raw_nodes) if isinstance(raw_nodes, list) else "非列表"
            return (gs.UNTESTED,
                    [f"  [CUE-REVEAL] UNTESTED — 声明为 0 但带回 {count} 节点；{label}"],
                    [], {"reason": "zero_declarations_with_nodes"})
        return (gs.NOT_APPLICABLE,
                [f"  [CUE-REVEAL] NOT_APPLICABLE — 无 data-cue-at 声明，本项不裁定也不计通过；{label}"],
                [], dict(cue))
    if cue.get("has_cue_map") is False:
        finding = {"reason": "cue_map_unavailable", "declarations": declarations}
        return (gs.FAIL,
                [f"  [CUE-REVEAL] FAIL — 取数段确认运行期没有 CUE-MAP；{label}"],
                [finding], {"reason": "cue_map_unavailable"})
    if trusted_fails:
        lines = [f"  [CUE-REVEAL] FAIL — {len(trusted_fails)} 个元素未按 CUE 节奏揭示"]
        for n in trusted_fails[:10]:
            lines.append(f"    ✗ {n.get('scene')}「{n.get('cue')}」{n.get('selector')}: "
                         f"{n.get('reason') or 'FAIL'} @CUE {n.get('cue_at')}")
        return gs.FAIL, lines, trusted_fails, {"reason": "measured_fail"}
    if cue.get("has_cue_map") is not True:
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — 取数段未确认 CUE-MAP 在位；{label}"], [],
                {"reason": "cue_map_unconfirmed"})
    if cue.get("has_timeline") is not True:
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — 取数段未确认可 seek 的主时间轴；{label}"], [],
                {"reason": "timeline_unconfirmed"})
    if cue.get("time_src") not in {"S-block", "T-block", "config-scenes"}:
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — 场景时刻源缺失或不可信：{cue.get('time_src')!r}；{label}"],
                [], {"reason": "time_source_unconfirmed"})
    if not isinstance(raw_nodes, list):
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — nodes 不是列表；{label}"], [],
                {"reason": "nodes_not_list"})
    if len(raw_nodes) != declarations:
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — 声明 {declarations} 条但取数节点 {len(raw_nodes)} 个，"
                 f"测量面不完整；{label}"], [], {"reason": "node_count_mismatch"})
    if not runtime_keys_match:
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — 取数节点身份与运行期声明键集合不一致；{label}"],
                [], {"reason": "runtime_identity_mismatch"})
    untested, unreadable = [], []
    reason_text = {
        "visible_before_cue": "CUE 前已可见",
        "not_visible_at_cue": "CUE 时仍不可见",
        "not_present_before_cue": "CUE 前尚未在场",
        "emphasis_not_observed": "CUE 前后无可测的视觉变化",
        "unknown_cue_action": "未知的 data-cue-action",
        "cue_key_missing": "CUE-MAP 缺键",
        "cue_outside_scene": "CUE 时刻越出场窗",
        "time_source_unavailable": "场景时间源不可用",
        "no_layout_box": "元素没有布局盒",
        "cue_at_scene_start": "CUE 位于场景首，前帧无从取样",
        "insufficient_pre_window": "CUE 距场首不足完整前窗，不能越场取样",
        "insufficient_post_window": "CUE 距场尾不足完整后窗，不能越场取样",
    }

    for node in raw_nodes:
        if not _readable(node):
            unreadable.append(str(node.get("key", "?")) if isinstance(node, dict) else str(node)[:40])
        elif node["status"] == "UNTESTED":
            untested.append(node)
    meta = {"time_src": cue.get("time_src"), "samples": declarations * 2,
            "measured_nodes": len(raw_nodes), "candidates": declarations,
            "unreadable": len(unreadable)}
    head = (f"  [CUE-REVEAL] 时刻源={cue.get('time_src')} 声明 {declarations} 条，"
            f"取数节点 {len(raw_nodes)} 个（{label}）")
    if untested or unreadable:
        detail = []
        for n in untested[:10]:
            detail.append(f"{n.get('scene')}「{n.get('cue')}」"
                          f"（{reason_text.get(n.get('reason'), n.get('reason'))}）")
        detail.extend(f"不可读节点 {x}" for x in unreadable[:10])
        return (gs.UNTESTED,
                [f"  [CUE-REVEAL] UNTESTED — {len(untested) + len(unreadable)} 个节点无从裁定："
                 + "；".join(detail) + f"；{label}"], [], meta)
    # ── 独立第二数（2026-12-04 复盘 P1-c）───────────────────────────────────
    # 上面的全部判据都建立在 `cue_at` 上，而 `cue_at` 来自页面读的 CUE-MAP——门禁与被测
    # 动画同源，"块里的值是不是对齐实测值"这条链上无一处能答。此处拿对齐记录重放的读数
    # 对撞：**两帧取样全过但值是设计期估的，也不得判通过**。
    # 只在 PASS 位点介入（FAIL/UNTESTED 已由上游分支带回，优先级不变）。
    # `anchor_facts is None` ＝调用方没接这条腿（生产链由 main 传入，用例锁定字面接线，
    # 断线即红）；此时不新增裁定，避免把既有外部调用方整体改判。
    if anchor_facts is not None:
        if anchor_facts.get("unavailable"):
            return (gs.UNTESTED,
                    [f"  [CUE-REVEAL] UNTESTED — 独立第二数取不回："
                     f"{anchor_facts['unavailable']}；取样两帧虽过，值本身未经对齐印证；{label}"],
                    [{"reason": "anchor_facts_unavailable",
                      "detail": anchor_facts["unavailable"]}],
                    {**meta, "anchor_replay": {"unavailable": anchor_facts["unavailable"]}})
        meta["anchor_replay"] = {
            "entries": anchor_facts["entries"],
            "declared": anchor_facts.get("declaration_keys", 0),
            "tiers": anchor_facts["tiers"],
            "value_mismatch": len(anchor_facts["value_mismatch"]),
            "sentence_tier": len(anchor_facts["sentence_tier"]),
            "tier_stale": len(anchor_facts["tier_stale"]),
            "scene_missing": len(anchor_facts["scene_missing"]),
            "recheck_not_pass": len(anchor_facts["recheck_not_pass"]),
            "map_missing_declared": len(anchor_facts.get("map_missing_declared", [])),
            "map_extra_keys": len(anchor_facts.get("map_extra_keys", [])),
            "declaration_conflict": len(anchor_facts.get("declaration_conflict", [])),
            "declaration_invalid": len(anchor_facts.get("declaration_invalid", [])),
            "ambiguous": len(anchor_facts.get("ambiguous", []))}
        gaps = []
        for label_key, bucket in (
                ("写盘值与对齐重放不符", anchor_facts["value_mismatch"]),
                ("锚点已降级句级（揭示早于实际读音）", anchor_facts["sentence_tier"]),
                ("块内档位与重放不符", anchor_facts["tier_stale"]),
                ("该场在对齐记录里没有条目", [{"key": k} for k in anchor_facts["scene_missing"]]),
                ("重放状态非 PASS", anchor_facts["recheck_not_pass"]),
                ("声明键未写入 CUE-MAP",
                 [{"key": k} for k in anchor_facts.get("map_missing_declared", [])]),
                ("CUE-MAP 含未声明多余键",
                 [{"key": k} for k in anchor_facts.get("map_extra_keys", [])]),
                ("同键声明匹配片段冲突",
                 [{"key": k} for k in anchor_facts.get("declaration_conflict", [])]),
                ("声明形式不可归属",
                 [{"key": k} for k in anchor_facts.get("declaration_invalid", [])]),
                ("短语多次出现，证据等级非唯一词级实测", anchor_facts.get("ambiguous", []))):
            if bucket:
                shown = "、".join(
                    f"{x['key']}(写{x.get('written')}/测{x.get('measured', x.get('t', '—'))})"
                    for x in bucket[:4])
                gaps.append(f"{label_key} {len(bucket)} 条：{shown}"
                            + ("…" if len(bucket) > 4 else ""))
        if gaps:
            findings = [{"reason": "anchor_replay_divergence", "detail": g} for g in gaps]
            return (gs.UNTESTED,
                    [f"  [CUE-REVEAL] UNTESTED — 取样通过但对齐重放不闭环，词级时刻真伪"
                     f"无从裁定（{len(gaps)} 类）"] + [f"    · {g}" for g in gaps] + [head],
                    findings, meta)
        head += f" 档位重放 {anchor_facts['entries']} 条逐条闭环"
    return gs.PASS, [f"  [CUE-REVEAL] PASS — {declarations} 个元素均在 CUE 时揭示"] + [head], [], meta


def write_cue_reveal_sync_record(temp_dir, status, findings, meta, report_lines=None, decision=None):
    return _write_check_record(CUE_REVEAL_RECORD_NAME, temp_dir, status, findings, meta,
                               report_lines=report_lines, decision=decision)


# ── 绘制盒压他人文字（运行时几何）判据：取数在 preview_capture.js，裁定在此 ──────────
#
# 存在理由（2026-11-22 使用者逐场裁定）：看片点名的 6 处缺陷里有 3 处是**运行时两两几何**
# 问题——芯片压相邻词、进度线穿过正文、章级标识与首行零间距。既有预览四判据量的是
# 元素**自身**盒（安全区／文字塌陷／柱溢出／密度），静态面 7j 量的是 CSS 声明是否外扩，
# 没有一条量"这个盒此刻到底盖住了谁的字"。
#
# 判据量的是**被盖住的字形枚数**而不是相交面积——这条由实测定，不是偏好：
# 真缺陷 `.kw-chip` 压相邻词的相交只有 186px²，而合法底衬与字的相交动辄上万 px²，
# 面积既不能排序也不能设地板（首版地板 200px² 当场把这枚缺陷筛掉）。
#
# 定档＝**只点名不阻断**（`BOX_OVERLAP_BLOCKS=False`，刻意不进退出码）。落地前普查 13 个
# 对象（12 支已交付／已验收项目＋本仓某支项目的**修前副本**），命中分布：
#   · 修前副本 6 对（最多一对盖住 16/16 枚字）／同项目**修后** 132 组候选 0 对
#     ⇒ 区分力实测成立，不是"永远红"也不是"永远绿"的判据；
#   · 已交付项目 2 支各 2 对有命中：`wall-door-opening-node` 的两处动画容器各盖住
#     `div.fig-cap` 图注 10/10 字（alpha=1）；另一支高隔声隔墙项目的 2 枚 `span.kw-chip`
#     压本场标题各 1 枚字（alpha=0.45）——后者与静态面 7j 在同一支项目上点名的
#     `.kw-chip` 负外扩**同向命中**，两条独立取数面指向同一枚病灶。
# 按 7g/7i/7j 同一条纪律：会在已验收交付上判红的判据不得升为阻断。
# 翻转前置（唯一一条）：上述 4 对经使用者逐条裁定「确为缺陷且修法不牵连其它构图」，
# 届时须同时回答四态给法与会错杀哪些既有交付。
BOX_OVERLAP_REQUIRED_KEYS = ("min_overlap_px", "min_covered_glyphs", "min_marks")
BOX_OVERLAP_RECORD_NAME = "_box_overlap_check.json"
BOX_OVERLAP_BLOCKS = False      # 见上方定档；用例锁住这条边界，不得随手改成 True


def load_box_overlap_rules(rules_path=None):
    """读 config/quality/video_quality_rules.json → box_overlap 节，返回 (rules, 归因)。

    fail-closed 与 bar_overflow 同判据：缺文件／不可解析／缺节／缺键／值不可解析一律
    (None, 点名断在哪条腿)。**不设默认阈值**——三项里任一被兜底成常量，报告面就会把
    "配置没接上"读成"按某个数字查过且干净"。合法域取**正数**：min_overlap_px=0 会把
    一切亚像素贴边纳入候选，min_covered_glyphs=0 则让门禁永不触发，两个方向都不可用。
    """
    path = Path(rules_path) if rules_path else QUALITY_DIR / "video_quality_rules.json"
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None, f"配置文件缺失：{path}"
    except (OSError, ValueError) as e:
        return None, f"配置文件不可解析：{path.name}（{type(e).__name__}: {e}）"
    section = data.get("box_overlap") if isinstance(data, dict) else None
    if not isinstance(section, dict):
        return None, f"{path.name} 缺 box_overlap 节（阈值断链，不得按猜测值裁定）"
    missing = [k for k in BOX_OVERLAP_REQUIRED_KEYS if k not in section]
    if missing:
        return None, f"{path.name} → box_overlap 缺必需键 {missing}"
    rules = {}
    for key in BOX_OVERLAP_REQUIRED_KEYS:
        raw = section[key]
        try:
            value = float(raw)
        except (TypeError, ValueError):
            return None, f"{path.name} → box_overlap.{key} 不可解析为数值：{raw!r}"
        if not (value > 0 and value < float("inf")):
            return None, (f"{path.name} → box_overlap.{key} 非法（须有限正数）：{raw!r}")
        rules[key] = value
    return rules, None


def adjudicate_box_overlap(ovl, rules):
    """四态裁定 → (status, 报告行列表, findings, meta)。

    findings 判据：`covered_glyphs ≥ min_covered_glyphs` **且** `covered_marks ≥ min_marks`。
    `covered_glyphs` 是 JS 侧逐字符 Range 盒 × `elementsFromPoint` 绘制栈序（绘制盒在
    该文字的 run 之上）实测出来的枚数，不是估算。

    未测面（各自点名，均不得读成通过）：
      ① 段缺失／不是对象／status_hint（取数没跑成）；
      ② `has_timeline=false`：页面无全局 `tl` 时 seek 是空操作，各采样点量的是同一帧
         中间态，"每条都在"是伪证据；
      ③ `stack_missing=true` 的行：该浏览器无 `elementsFromPoint`，层叠顺序无从判定。
    对象为 0（一个候选对都没有）判 NOT_APPLICABLE，不判 PASS。
    """
    minG = rules["min_covered_glyphs"]
    minM = rules["min_marks"]
    floor = rules["min_overlap_px"]
    label = (f"阈值：几何相交 ≥ {floor:g}px² 进候选，被盖字形 ≥ {minG:g} 枚"
             f"且在 ≥ {minM:g} 个稳态采样点成立 判缺陷")
    if ovl is None:
        return (gs.UNTESTED,
                [f"  [BOX-OVERLAP] UNTESTED — 捕获脚本未产出 box_overlap 段"
                 f"（脚本版本不符或该步未跑），本项无从裁定；{label}"], [], {})
    if not isinstance(ovl, dict):
        return (gs.UNTESTED,
                [f"  [BOX-OVERLAP] UNTESTED — box_overlap 段不是对象（实取 "
                 f"{type(ovl).__name__}）；{label}"], [], {"reason": "not_mapping"})
    hint = ovl.get("status_hint")
    if hint:
        why = {"measure_failed": "取数异常 " + str(ovl.get("error")),
               "no_time_source": "页面无 S-block／T-block 且 config 无场景窗口，"
                                 "稳态采样时刻无从落位",
               "threshold_not_passed": "调用方未下传取数地板 min_overlap_px"
                                       "（取数侧刻意不设缺省值）"}.get(hint, str(hint))
        return gs.UNTESTED, [f"  [BOX-OVERLAP] UNTESTED — {why}；{label}"], [], dict(ovl)
    if not ovl.get("has_timeline"):
        return (gs.UNTESTED,
                [f"  [BOX-OVERLAP] UNTESTED — 页面无全局 `tl`，seek 为空操作："
                 f"各采样点量到的是同一帧中间态，两两遮挡的复现性无从裁定；{label}"],
                [], {"reason": "no_seek"})

    raw_pairs = ovl.get("pairs", [])
    if not isinstance(raw_pairs, list):
        return (gs.UNTESTED,
                [f"  [BOX-OVERLAP] UNTESTED — box_overlap.pairs 不是列表（实取 "
                 f"{type(raw_pairs).__name__}）；{label}"], [], {"reason": "pairs_not_list"})

    def _num(v):
        try:
            f = float(v)
        except (TypeError, ValueError):
            return None
        return f if f == f and f not in (float("inf"), float("-inf")) else None

    pairs, unreadable, stackblind = [], [], 0
    for n in raw_pairs:
        if not isinstance(n, dict):
            unreadable.append((str(n)[:24], "行不是对象"))
            continue
        g = _num(n.get("covered_glyphs"))
        m = _num(n.get("covered_marks"))
        if g is None or m is None:
            unreadable.append((str(n.get("paint", "?"))[:36], "缺 covered_glyphs/covered_marks"))
            continue
        if n.get("stack_missing"):
            stackblind += 1
        pairs.append(dict(n, _g=g, _m=m))

    findings = [p for p in pairs if p["_g"] >= minG and p["_m"] >= minM]
    meta = {"time_src": ovl.get("time_src"), "samples": ovl.get("samples"),
            "scenes_seen": ovl.get("scenes_seen"), "candidates": len(pairs),
            "distinct_pairs": ovl.get("distinct_pairs"),
            "pe_forced": sum(1 for p in pairs if p.get("paint_pe_none")),
            "stack_blind": stackblind, "unreadable": len(unreadable),
            "thresholds": dict(rules), "blocks": BOX_OVERLAP_BLOCKS}
    head = (f"  [BOX-OVERLAP] 时刻源={ovl.get('time_src')} 采样 {ovl.get('samples')} 次 "
            f"在场场景 {ovl.get('scenes_seen')} 个 候选对 {len(pairs)} 组（{label}）")
    if findings:
        tag = "FAIL" if BOX_OVERLAP_BLOCKS else "FAIL（本项定档＝只点名不阻断，见 AGENTS 门禁表）"
        lines = [f"  [BOX-OVERLAP] {tag} — {len(findings)} 对「绘制盒盖住他人文字」"] + [head]
        for p in sorted(findings, key=lambda x: (-x["_g"], -x["_m"]))[:12]:
            chars = "".join(str(h.get("ch", "")) for h in (p.get("hit_glyphs") or [])[:8])
            lines.append(
                f"    ✗ {p.get('scene')} @{p.get('at_worst', p.get('at_first'))}s "
                f"`{p.get('paint')}` 盖住 `{p.get('ink')}` 的 "
                f"{int(p['_g'])}/{p.get('glyphs')} 枚字形（{chars or '—'}），"
                f"复现 {int(p['_m'])}/{p.get('marks')} 采样点，最大单字 {p.get('worst_glyph_px')}px²")
        lines.append("    -> 修向＝把绘制盒收进自己的盒内（负 left/right 换自身 padding）／"
                     "把常驻线收进内容带外／抬高内容起始线；不要靠调 z-index 把字藏到下面")
        if stackblind:
            lines.append(f"    · 另有 {stackblind} 组无 elementsFromPoint 证据（无从判定层叠顺序）")
        return gs.FAIL, lines, findings, meta
    if unreadable:
        detail = "；".join(f"{k}（{why}）" for k, why in unreadable[:10])
        return (gs.UNTESTED,
                [f"  [BOX-OVERLAP] UNTESTED — {len(unreadable)} 组候选缺核心读数：{detail}"
                 f"（取数面与裁定面字段名不一致）；{label}"], [], meta)
    if stackblind:
        return (gs.UNTESTED,
                [f"  [BOX-OVERLAP] UNTESTED — {stackblind} 组候选所在浏览器取不到绘制栈"
                 f"（elementsFromPoint 不可用），层叠顺序无从裁定；{label}"], [], meta)
    if not pairs:
        return (gs.NOT_APPLICABLE,
                [f"  [BOX-OVERLAP] NOT_APPLICABLE — 测量面无候选对（几何相交 ≥ {floor:g}px² 的"
                 f"「绘制盒 × 他人字形」组合 0 组），本项不裁定也不计通过"] + [head], [], meta)
    pe = meta["pe_forced"]
    return (gs.PASS,
            [f"  [BOX-OVERLAP] PASS — {len(pairs)} 组候选均未把绘制盒压到他人字形上"
             + (f"（其中 {pe} 组的绘制盒声明了 pointer-events:none，"
                f"取数时临时置 auto 后测得，测毕还原）" if pe else "")] + [head],
            [], meta)


def write_box_overlap_record(temp_dir, status, findings, meta, report_lines=None, decision=None):
    """box_overlap 裁定留痕（_box_overlap_check.json）——语义见 _write_check_record。"""
    return _write_check_record(BOX_OVERLAP_RECORD_NAME, temp_dir, status, findings, meta,
                               report_lines=report_lines, decision=decision)


def _thumb_size(png_bytes):
    """按截图实测宽高比选缩略图尺寸（竖版 1080×1920 压成 480×270 会失真到不可用）。"""
    from PIL import Image
    try:
        with Image.open(io.BytesIO(png_bytes)) as img:
            w, h = img.size
    except Exception:
        w, h = 16, 9
    return (270, 480) if h > w else (480, 270)


def generate_grid(screenshots, scene_info, output_path, cols=4):
    """Generate a thumbnail grid from screenshots using Pillow.

    Args:
        screenshots: list of (png_bytes, label) tuples
        scene_info: list of scene dicts for labeling
        output_path: output PNG path
        cols: number of columns in grid
    """
    from PIL import Image, ImageDraw, ImageFont

    thumb_w, thumb_h = _thumb_size(screenshots[0][0]) if screenshots else (480, 270)
    label_h = 36  # label height
    cell_h = thumb_h + label_h
    padding = 10

    n = len(screenshots)
    rows = (n + cols - 1) // cols

    grid_w = cols * (thumb_w + padding) + padding
    grid_h = rows * (cell_h + padding) + padding

    grid = Image.new("RGB", (grid_w, grid_h), (15, 23, 42))  # dark background
    draw = ImageDraw.Draw(grid)

    # Try to load a font, fallback to default
    try:
        font = ImageFont.truetype("arial.ttf", 16)
        font_small = ImageFont.truetype("arial.ttf", 13)
    except Exception:
        font = ImageFont.load_default()
        font_small = font

    for i, (png_bytes, label) in enumerate(screenshots):
        col = i % cols
        row = i // cols
        x = padding + col * (thumb_w + padding)
        y = padding + row * (cell_h + padding)

        # Draw label
        draw.text((x, y), label, fill=(226, 232, 240), font=font)

        # Paste thumbnail
        try:
            with Image.open(io.BytesIO(png_bytes)) as img:
                img = img.resize((thumb_w, thumb_h), Image.LANCZOS)
                grid.paste(img, (x, y + label_h))
        except Exception as e:
            # Draw placeholder
            draw.rectangle([x, y + label_h, x + thumb_w, y + cell_h],
                           fill=(30, 41, 59), outline=(100, 116, 139))
            draw.text((x + 10, y + label_h + 10), f"[Error: {str(e)[:30]}]",
                      fill=(248, 113, 113), font=font_small)

    grid.save(str(output_path), "PNG")
    return grid_w, grid_h


def load_config(config_path):
    """Load pipeline config JSON."""
    with open(config_path, 'r', encoding='utf-8') as f:
        return json.load(f)


def start_http_server(directory, port=8765):
    """Start a simple HTTP server to serve HTML and assets locally.

    Returns (process, base_url).
    """
    import http.server
    import threading

    class QuietHandler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *a, **kw):
            super().__init__(*a, directory=str(directory), **kw)

        def log_message(self, format, *args):
            pass  # Suppress logs

    server = http.server.HTTPServer(("127.0.0.1", port), QuietHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    time.sleep(0.3)  # Let server start
    return server, f"http://127.0.0.1:{port}"


def find_local_gsap():
    """Find a local copy of GSAP library."""
    gsap_candidates = [
        # npm cache (installed by instant_preview engine)
        ROOT / "程序文件" / "运行环境" / "npm_cache" / "gsap-3.14.2.min.js",
        # node_modules from npm install
        ROOT / "过程产物" / "临时产物" / "node_modules" / "gsap" / "dist" / "gsap.min.js",
        # HyperFrames project copies
        ROOT / "程序文件" / "源码" / "hyperframes" / "hospital-partition-wall" / "gsap.min.js",
        ROOT / "程序文件" / "源码" / "hyperframes" / "hotel-partition-wall" / "gsap.min.js",
        ROOT / "程序文件" / "源码" / "hyperframes" / "quickstart-demo" / "gsap.min.js",
    ]
    for path in gsap_candidates:
        if path.exists() and path.stat().st_size > 1000:
            return path
    return None


def patch_html_with_local_gsap(html_path, temp_dir):
    """Create a patched copy of HTML with local GSAP injected.

    Returns the path to the patched HTML file.
    """
    gsap_path = find_local_gsap()
    if not gsap_path:
        print("  WARNING: No local GSAP copy found, will rely on CDN")
        return html_path

    print(f"  Using local GSAP: {gsap_path.name} ({gsap_path.stat().st_size // 1024} KB)")
    gsap_code = gsap_path.read_text(encoding='utf-8')

    html_content = html_path.read_text(encoding='utf-8')
    # Find the CDN script tag and replace with inline GSAP
    cdn_pattern = re.compile(
        r'<script\s+src="https?://cdn[^"]*gsap[^"]*"[^>]*></script>',
        re.IGNORECASE
    )
    patched = cdn_pattern.sub(
        lambda m: f'<script>/* Local GSAP injection */\n{gsap_code}\n</script>',
        html_content,
        count=1
    )

    if patched == html_content:
        print("  WARNING: Could not find GSAP CDN tag to patch")
        return html_path

    # Also remove Google Fonts CDN links (they can block rendering in offline/slow-network envs)
    fonts_pattern = re.compile(
        r'<link[^>]*href="https?://fonts\.(googleapis|gstatic)\.com[^"]*"[^>]*>',
        re.IGNORECASE
    )
    patched = fonts_pattern.sub('<!-- fonts removed for preview -->', patched)
    # Add system font fallback
    if '<style>' in patched:
        patched = patched.replace(
            '<style>',
            '<style>\n/* Preview font fallback */\n'
            'body{font-family:"Microsoft YaHei","Segoe UI",system-ui,sans-serif !important;}\n'
            '.mono{font-family:"Consolas","Courier New",monospace !important;}\n'
        )

    # Write patched HTML to temp directory
    patched_path = temp_dir / html_path.name
    patched_path.write_text(patched, encoding='utf-8')
    print(f"  Patched HTML: {patched_path}")
    return patched_path


def main():
    parser = argparse.ArgumentParser(
        description="Instant Preview Engine — pre-render scene thumbnails + animation density")
    parser.add_argument("--html", required=True, help="Path to index.html")
    parser.add_argument("--config", required=True, help="Path to pipeline config JSON")
    parser.add_argument("--output", default=None,
                        help="Output preview grid path (default: <temp_dir>/preview_grid.png)")
    parser.add_argument("--density-only", action="store_true",
                        help="Only run animation density analysis, skip Chrome screenshots")
    parser.add_argument("--chrome", default=DEFAULT_CHROME,
                        help="Path to Chrome executable")
    parser.add_argument("--port", type=int, default=9222,
                        help="Chrome debugging port (default: 9222)")
    parser.add_argument("--serve-port", type=int, default=8765,
                        help="Local HTTP server port for serving HTML (default: 8765)")
    parser.add_argument("--accept-text-fit-untested", action="store_true",
                        help="版面塌陷判据无从裁定时知情放行（默认阻断；放行必须留痕）")
    parser.add_argument("--text-fit-rules", default=None,
                        help="覆盖 text_fit 阈值文件路径（回归取证用；默认读 "
                             "config/quality/video_quality_rules.json 单一权威源）")
    parser.add_argument("--accept-bar-overflow-untested", action="store_true",
                        help="底部对齐容器溢出判据无从裁定时知情放行（默认阻断；放行必须留痕）")
    parser.add_argument("--bar-overflow-rules", default=None,
                        help="覆盖 bar_overflow 阈值文件路径（回归取证用；默认读 "
                             "config/quality/video_quality_rules.json 单一权威源）")
    parser.add_argument("--accept-cue-reveal-untested", action="store_true",
                        help="CUE 揭示时序判据无从裁定时知情放行（默认阻断；放行必须留痕）")
    parser.add_argument("--cue-reveal-rules", default=None,
                        help="覆盖 cue_reveal_sync 阈值文件路径（回归取证用；默认读 "
                             "config/quality/video_quality_rules.json 单一权威源）")
    # 刻意**没有** --accept-box-overlap-*：本判据定档为只点名不阻断（FAIL 与 UNTESTED 都不
    # 参与退出码），既然不阻断就不存在"放行"这一动作——加一个用不到的开关即假结构。
    parser.add_argument("--box-overlap-rules", default=None,
                        help="覆盖 box_overlap 阈值文件路径（回归取证用；默认读 "
                             "config/quality/video_quality_rules.json 单一权威源）")
    parser.add_argument("--times", default=None,
                        help="额外按绝对秒抽帧（逗号分隔，如 62.5,88）。产出为组合画布全幅 PNG，"
                             "落项目 temp 的 preview_frame_<秒>.png；服务场首/场尾两点盖不到的"
                             "版式核对（浮空箭头、批注压线等）。与 --density-only 互斥")
    args = parser.parse_args()

    html_path = Path(args.html)
    config_path = Path(args.config)

    if not html_path.exists():
        print(f"ERROR: HTML not found: {html_path}")
        return 1
    if not config_path.exists():
        print(f"ERROR: Config not found: {config_path}")
        return 1

    config = load_config(config_path)
    cover_duration = float(config.get("cover_duration", 0))
    # P0-03 指针模式：narration_source 为场景权威源
    try:
        ptr_scenes, ptr_path = resolve_narration_scenes(config, config_path, cover_duration)
    except RuntimeError as e:
        print(f"ERROR: {e}")
        return 1
    if ptr_path is not None:
        config["scenes"] = ptr_scenes
        print(f"  Scene source: narration_source ({ptr_path.name})")
    scenes = config.get("scenes", [])
    video_duration = float(config.get("video_duration", 0))

    # 额外时刻（--times）：只裁"问得出、答得到"。越界时刻会截到封面帧或黑帧，
    # 那种读数最容易被误读成"画面缺失"，故在起跑前 fail-loud，不截了再说。
    extra_times = []
    if args.times is not None:
        if args.density_only:
            print("ERROR: --times 需要截图，与 --density-only 互斥")
            return 1
        for raw in args.times.split(','):
            raw = raw.strip()
            if not raw:
                continue
            try:
                t = float(raw)
            except ValueError:
                print(f"ERROR: --times 含非数字项：{raw!r}")
                return 1
            if t < 0:
                print(f"ERROR: --times 不得为负：{t:g}")
                return 1
            if video_duration > 0 and t >= video_duration:
                print(f"ERROR: --times {t:g}s 超出视频时长 {video_duration:g}s"
                      "（会截到片尾之后，读数不可信）")
                return 1
            extra_times.append(t)
        if not extra_times:
            print("ERROR: --times 解析后为空")
            return 1

    # Determine output paths
    # 受管目录名单段性校验，口径同 pipeline_runner（2026-10-16 回灌批）：
    # 带路径的 temp_subdir 会穿透拼接造出 过程产物/临时产物/过程产物/临时产物/...
    temp_subdir = validate_managed_name(
        config.get("paths", {}).get("temp_subdir"), "temp_subdir",
        source=f"{config_path.name} paths.temp_subdir") or "preview_temp"
    temp_dir = ROOT / "过程产物" / "临时产物" / temp_subdir
    temp_dir.mkdir(parents=True, exist_ok=True)
    output_path = Path(args.output) if args.output else temp_dir / "preview_grid.png"
    report_path = temp_dir / "preview_report.txt"

    print("=" * 60)
    print("INSTANT PREVIEW ENGINE")
    print("=" * 60)
    print(f"  HTML:   {html_path.name}")
    print(f"  Config: {config_path.name}")
    print(f"  Scenes: {len(scenes)}, Duration: {video_duration}s")
    if extra_times:
        print(f"  Extra frames: {', '.join(f'{t:g}s' for t in extra_times)}")
    print()

    # --- Phase 1: Animation Density Analysis (always runs) ---
    print("--- Phase 1: Animation Density Analysis ---")
    html_content = html_path.read_text(encoding='utf-8')
    # CUE-MAP 缺块会静默改变预览读数：`C` 未定义时 cueGlow 直接 return，元素永不亮，
    # 画面看起来像排版缺件。块由 timeline 步写，故"新挂 cue 先预览"这一序错须点名，
    # 不能让人按排版去改两轮（同族：文档已写明两种成因，这里让机算也说得出口径）。
    if 'data-cue-at' in html_content and 'CUE-MAP-START' not in html_content:
        print("  [WARN] 声明了 data-cue-at 但 HTML 无 CUE-MAP 块（timeline 步尚未跑过）："
              "预览期 C 未定义，cue 点亮不会执行——先跑 timeline 再据预览判断画面")
    density = analyze_animation_density(html_content, scenes, cover_duration)

    desert_windows = []
    sparse_windows = []
    for start, end, count, rating in density:
        marker = ""
        if rating == "DESERT":
            marker = " <<< DESERT"
            desert_windows.append((start, end))
        elif rating == "SPARSE":
            marker = " < sparse"
            sparse_windows.append((start, end))
        print(f"  {start:6.0f}s-{end:6.0f}s: {count:>3} events [{rating}]{marker}")

    # --- Phase 2: Chrome Screenshots via puppeteer-core (unless --density-only) ---
    safety_violations = []
    fullness_lines = []
    capture_count = 0
    capture_gap = []
    # Phase 2 整体包在 try/except 里（node 崩/截图复制失败都不得把脚本炸掉）。但"吞掉异常"
    # 不等于"检查跑过了"：旧形态下异常发生后 safety_violations 仍是空表，报告面照样印
    # "[PASS] All scenes stay above subtitle safety line"——把"没跑成"印成"查过且干净"，
    # 与本仓四态纪律相悖。phase2_error 让这一态可见、可阻断。
    phase2_error = None
    safety_untested = None
    # R5 画布尺寸归因（取数在 preview_capture.js → manifest.composition_size，
    # 裁定在此）：缺失/valid=false 一律 UNTESTED，不得按回落视口判 PASS。
    comp_status = None
    comp_line = ""
    # 时间轴驱动/引用素材状态（2026-12-18 A2 修复批）：取数在 preview_capture.js →
    # manifest.timeline_driver / missing_assets，裁定在此；缺失或未确认一律 UNTESTED。
    driver_status = None
    driver_line = ""
    assets_status = None
    assets_line = ""
    if args.density_only:
        comp_status = gs.NOT_APPLICABLE
        comp_line = ("  [COMPOSITION-SIZE] NOT_APPLICABLE — 本次只跑密度分析"
                     "（不启动截图，无 capture_manifest 尺寸声明）")
        driver_status = gs.NOT_APPLICABLE
        driver_line = ("  [TIMELINE-DRIVER] NOT_APPLICABLE — 本次只跑密度分析"
                       "（不启动截图，无 capture_manifest 驱动声明）")
        assets_status = gs.NOT_APPLICABLE
        assets_line = ("  [ASSET-REFS] NOT_APPLICABLE — 本次只跑密度分析"
                       "（不启动截图，无 capture_manifest 素材状态）")
    # 版面塌陷门禁：阈值先读，读不回即整项无从裁定（不得带着猜测值跑取数）
    text_fit_rules, text_fit_rules_reason = load_text_fit_rules(args.text_fit_rules)
    fit_status = None
    fit_lines = []
    fit_findings = []
    fit_meta = {"thresholds": text_fit_rules}
    if text_fit_rules is None:
        fit_status = gs.UNTESTED
        fit_lines = [f"  [TEXT-FIT] UNTESTED — 阈值断链：{text_fit_rules_reason}"]
    elif args.density_only:
        fit_status = gs.NOT_APPLICABLE
        fit_lines = ["  [TEXT-FIT] NOT_APPLICABLE — 本次只跑密度分析"
                     "（--density-only 不启动截图，行盒取数无对象）"]
    # 底部对齐容器溢出门禁：同判据先读阈值，读不回即整项无从裁定
    bar_rules, bar_rules_reason = load_bar_overflow_rules(args.bar_overflow_rules)
    bar_status = None
    bar_lines = []
    bar_findings = []
    bar_meta = {"thresholds": bar_rules}
    if bar_rules is None:
        bar_status = gs.UNTESTED
        bar_lines = [f"  [BAR-OVERFLOW] UNTESTED — 阈值断链：{bar_rules_reason}"]
    elif args.density_only:
        bar_status = gs.NOT_APPLICABLE
        bar_lines = ["  [BAR-OVERFLOW] NOT_APPLICABLE — 本次只跑密度分析"
                     "（--density-only 不启动截图，容器几何取数无对象）"]
    cue_rules, cue_rules_reason = load_cue_reveal_rules(args.cue_reveal_rules)
    cue_status = None
    cue_lines = []
    cue_findings = []
    cue_meta = {"thresholds": cue_rules}
    if cue_rules is None:
        cue_status = gs.UNTESTED
        cue_lines = [f"  [CUE-REVEAL] UNTESTED — 阈值断链：{cue_rules_reason}"]
    elif args.density_only:
        cue_status = gs.NOT_APPLICABLE
        cue_lines = ["  [CUE-REVEAL] NOT_APPLICABLE — 本次只跑密度分析"
                     "（--density-only 不启动浏览器，CUE 时序取数无对象）"]
    # 绘制盒压他人文字：同判据先读阈值。本项定档为只点名不阻断，故不参与退出码，
    # 但阈值断链仍要显式判 UNTESTED 并点名——"没配置"不得读成"查过且干净"，也不得读成"没这项检查"。
    ovl_rules, ovl_rules_reason = load_box_overlap_rules(args.box_overlap_rules)
    ovl_status = None
    ovl_lines = []
    ovl_findings = []
    ovl_meta = {"thresholds": ovl_rules}
    if ovl_rules is None:
        ovl_status = gs.UNTESTED
        ovl_lines = [f"  [BOX-OVERLAP] UNTESTED — 阈值断链：{ovl_rules_reason}"]
    elif args.density_only:
        ovl_status = gs.NOT_APPLICABLE
        ovl_lines = ["  [BOX-OVERLAP] NOT_APPLICABLE — 本次只跑密度分析"
                     "（--density-only 不启动截图，两两几何与绘制栈取数无对象）"]
    if not args.density_only:
        print("\n--- Phase 2: Chrome Screenshots (puppeteer-core) ---")

        if not os.path.exists(args.chrome):
            print(f"ERROR: Chrome not found: {args.chrome}")
            print("  Use --chrome to specify Chrome path, or --density-only to skip screenshots")
            return 1

        # 收尾清理的作用域哨兵：本轮 run 目录尚未创建即失败时，finally 不得炸
        # NameError（那会把"预览没跑成"变成"清理阶段崩了"这一条误导性归因）。
        preview_temp_dir = None

        # Patch HTML with local GSAP to avoid CDN dependency
        patched_html = patch_html_with_local_gsap(html_path, temp_dir)
        html_needs_restore = False
        if patched_html != html_path:
            # Temporarily replace original HTML with patched version
            backup_html = html_path.with_suffix('.html.bak_preview')
            shutil.copy2(str(html_path), str(backup_html))
            shutil.copy2(str(patched_html), str(html_path))
            html_needs_restore = True

        # Capture output directory —— **按运行唯一化**（2026-10-15 面板建议批）。
        # 旧实现直接用 PREVIEW_TEMP 固定名，其下的 chrome_profile 与 preview_captures
        # 也是固定名：两支项目并行跑预览即抢同一个 user-data-dir，Chrome 报
        # "browser is already running"；该失败发生在截图取数之前，容易被读成
        # "画面/契约有问题"（另一条会话实证曾据此去查 CSS 契约，方向整个错掉）。
        preview_temp_dir = str(make_run_scratch())
        capture_dir = Path(preview_temp_dir) / "preview_captures"
        capture_dir.mkdir(parents=True, exist_ok=True)

        # Node.js script path
        capture_script = ROOT / "程序文件" / "脚本" / "preview_capture.js"
        if not capture_script.exists():
            print(f"ERROR: Capture script not found: {capture_script}")
            return 1

        # Set NODE_PATH to find puppeteer-core from HyperFrames
        node_env = os.environ.copy()
        hf_node_modules = os.path.join(
            os.environ.get('APPDATA', ''),
            'npm', 'node_modules', 'hyperframes', 'node_modules'
        )
        if os.path.exists(hf_node_modules):
            existing = node_env.get('NODE_PATH', '')
            node_env['NODE_PATH'] = f"{hf_node_modules};{existing}" if existing else hf_node_modules

        # Fixed Chrome profile dir inside PREVIEW_TEMP (project temp area; the ASCII
        # requirement behind the old D:-root placement was measured and does not hold)
        chrome_user_data = Path(preview_temp_dir) / "chrome_profile"
        chrome_user_data.mkdir(parents=True, exist_ok=True)
        node_env['CHROME_USER_DATA_DIR'] = str(chrome_user_data)

        # preview_capture.js 读的是磁盘上的 config；指针模式下那份 config 有意不含
        # scenes（单一权威源：场景在 narration.json）。给它一份"指针已解析"的快照，
        # 否则它数到 0 个场景、一张图都不截，安全区预检便在没有像素证据的情况下判 PASS。
        node_config = dict(config)
        if ptr_path is not None:
            # 解析器输出的是绝对时间，node 内部还会再 +cover_duration，
            # 故此处平移回它期望的相对语义。
            node_config["scenes"] = [
                {**s,
                 "start": round(float(s["start"]) - cover_duration, 3),
                 "end": round(float(s["end"]) - cover_duration, 3)}
                for s in scenes
            ]
        node_config_path = temp_dir / "preview_config_resolved.json"
        node_config_path.write_text(
            json.dumps(node_config, ensure_ascii=False, indent=2), encoding='utf-8')

        try:
            # Run Node.js capture script
            cmd = [
                'node', str(capture_script),
                str(html_path), str(node_config_path), str(capture_dir)
            ]
            # 阈值由 Python 侧（权威源读者）下传给取数侧当门槛；取数侧刻意不设缺省值，
            # 缺传即显式回吐 thresholds_not_passed，不静默按某个数字跑一趟。
            if text_fit_rules is not None:
                cmd += [f"--fit-min-cpl={text_fit_rules['min_chars_per_line']:g}",
                        f"--fit-min-lines={text_fit_rules['min_lines']:g}",
                        f"--fit-min-chars={text_fit_rules['min_chars']:g}"]
            # 取数地板同样下传（权威源读者在 Python，取数侧无缺省值）：两侧字面不一致
            # 即静默回吐 threshold_not_passed，这一态由 adjudicate 判 UNTESTED 并点名。
            if ovl_rules is not None:
                cmd += [f"--overlap-min-px={ovl_rules['min_overlap_px']:g}"]
            if cue_rules is not None:
                cmd += [f"--cue-pre-seconds={cue_rules['pre_seconds']:g}",
                        f"--cue-post-seconds={cue_rules['post_seconds']:g}",
                        f"--cue-visible-opacity={cue_rules['visible_opacity_min']:g}"]
            # 时刻值随命令行下传（取数在 node、裁定在此）；两侧字面必须一致，
            # 改名而不改对面＝静默不出图（用例87 D12 段锁同一枚字面）
            if extra_times:
                cmd += ["--extra-times=" + ",".join(f"{t:g}" for t in extra_times)]
            print(f"  Running: {' '.join(cmd[:3])} ...")
            result = subprocess.run(
                cmd, capture_output=True, text=True,
                encoding='utf-8', errors='replace',
                env=node_env, timeout=120
            )

            # Print Node.js output
            for line in result.stdout.strip().split('\n'):
                print(f"  {line}")
            if result.stderr.strip():
                for line in result.stderr.strip().split('\n'):
                    print(f"  [stderr] {line}")

            if result.returncode != 0:
                print(f"  Capture script failed with exit code {result.returncode}")
            else:
                # Read manifest and generate grid
                manifest_path = capture_dir / "capture_manifest.json"
                if manifest_path.exists():
                    manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
                    _comp = manifest.get("composition_size")
                    if composition_size_confirmed(_comp):
                        comp_status = gs.PASS
                        comp_line = (f"  [COMPOSITION-SIZE] PASS — 画布尺寸已确认 "
                                     f"{_comp.get('width')}x{_comp.get('height')}"
                                     f"（来源：{_comp.get('source')}）")
                    else:
                        comp_status = gs.UNTESTED
                        _csrc = _comp.get("source") if isinstance(_comp, dict) else None
                        comp_line = ("  [COMPOSITION-SIZE] UNTESTED — capture_manifest."
                                     f"composition_size 缺失或未确认（valid={_comp.get('valid') if isinstance(_comp, dict) else None!r}, "
                                     f"source={_csrc!r}），不得按回落画布判 PASS")
                    print(comp_line)
                    _drv = manifest.get("timeline_driver")
                    if isinstance(_drv, dict) and _drv.get("status") == "ok":
                        driver_status = gs.PASS
                        driver_line = ("  [TIMELINE-DRIVER] PASS — 时间轴可驱动"
                                       f"（via={_drv.get('via')}）")
                    else:
                        driver_status = gs.UNTESTED
                        _dst = _drv.get("status") if isinstance(_drv, dict) else None
                        _derr = _drv.get("error") if isinstance(_drv, dict) else None
                        driver_line = ("  [TIMELINE-DRIVER] UNTESTED — capture_manifest."
                                       f"timeline_driver 缺失或不可驱动（status={_dst!r}"
                                       + (f", error={_derr!r}" if _derr else "")
                                       + "），采样时刻未被 seek，读数不得读成 PASS")
                    print(driver_line)
                    _miss_refs = manifest.get("missing_assets")
                    if isinstance(_miss_refs, list) and not _miss_refs:
                        assets_status = gs.PASS
                        assets_line = "  [ASSET-REFS] PASS — HTML 引用的相对素材均已在位"
                    elif isinstance(_miss_refs, list) and _miss_refs:
                        assets_status = gs.UNTESTED
                        _miss_shown = ", ".join(str(x) for x in _miss_refs[:8])
                        assets_line = ("  [ASSET-REFS] UNTESTED — 引用素材无法定位 "
                                       f"{len(_miss_refs)} 项 -> {_miss_shown}"
                                       + ("…" if len(_miss_refs) > 8 else "")
                                       + "；画面该元素缺失，读数不得读成 PASS")
                    else:
                        assets_status = gs.UNTESTED
                        assets_line = ("  [ASSET-REFS] UNTESTED — capture_manifest."
                                       "missing_assets 缺失或非列表，素材无法定位状态未取到")
                    print(assets_line)
                    import cue_resolve as _cue_resolve
                    static_declarations = _cue_resolve.scan_cue_declarations(html_content)
                    static_cue_count = len(static_declarations)
                    static_keys = [
                        f"{decl.get('scene_id')}:{decl.get('cue')}"
                        for decl in static_declarations
                    ]
                    cue_manifest = manifest.get("cue_reveal_sync")
                    if cue_manifest is None and static_cue_count == 0:
                        manifest["cue_reveal_sync"] = {
                            "declarations": 0, "keys": [], "time_src": "none", "nodes": []}
                    elif isinstance(cue_manifest, dict) \
                            and cue_manifest.get("status_hint") not in {
                                "measure_failed", "thresholds_not_passed"}:
                        runtime_keys = cue_manifest.get("keys")
                        if cue_manifest.get("declarations") != static_cue_count:
                            manifest["cue_reveal_sync"] = {
                                **cue_manifest,
                                "fatal": "declaration_count_mismatch",
                                "expected_declarations": static_cue_count,
                                "actual_declarations": cue_manifest.get("declarations"),
                            }
                        elif not isinstance(runtime_keys, list) \
                                or any(not isinstance(key, str) for key in runtime_keys):
                            manifest["cue_reveal_sync"] = {
                                **cue_manifest,
                                "fatal": "declaration_identity_unreadable",
                                "actual_keys": runtime_keys,
                            }
                        elif Counter(static_keys) != Counter(runtime_keys):
                            manifest["cue_reveal_sync"] = {
                                **cue_manifest,
                                "fatal": "declaration_identity_mismatch",
                                "expected_keys": static_keys,
                                "actual_keys": runtime_keys,
                            }
                    capture_count = len(manifest.get("scenes", []))
                    for err in manifest.get("errors", []):
                        if err.get("sceneId") is None:
                            print(f"    capture error: extra frame "
                                  f"@{err.get('time')}s: {err.get('error')}")
                        else:
                            print(f"    capture error: scene {err.get('sceneId')}: "
                                  f"{err.get('error')}")

                    # 覆盖率裁定：Chrome 渲染进程中途崩溃时 manifest 只含部分场景
                    # （2026-09-03 实测：某商业类项目截到 5/11 后 Target closed），
                    # 脚本此前照样打印 [PASS] 并退出 0——盲区必须成为机器可判的事实。
                    capture_gap, covered_scenes, expected_scenes = compute_capture_gap(
                        node_config.get("scenes", []), manifest.get("scenes", []), capture_dir)
                    print(f"\n  [COVERAGE] 安全区可实测覆盖 {covered_scenes}"
                          f"/{expected_scenes} 场"
                          + (f"，缺: {capture_gap}" if capture_gap else "（完整）"))

                    # 版面塌陷裁定：取数面在 node、判据面在此，两轴各证一件事。
                    # manifest 里没有 text_fit 段属"取数没跑成"，由 adjudicate 判 UNTESTED
                    # （版本不符/该步未跑都会显形在这里，不得读成"查过且干净"）。
                    # 阈值断链时不进入 adjudicate：它自身要读阈值出文案，带 None 进去即
                    # TypeError 把整轮预览炸掉——"已经判完的项"不得再走一遍取数。
                    if text_fit_rules is not None:
                        fit_status, fit_lines, fit_findings, _fit_meta = adjudicate_text_fit(
                            manifest.get("text_fit"), text_fit_rules)
                        fit_meta.update(_fit_meta)
                    for line in fit_lines:
                        print(line)

                    # 底部对齐容器溢出裁定：同 text_fit 的分工（取数在 node、判据在此），
                    # 阈值断链时不进 adjudicate（同上，判完的项不得再走一遍取数）。
                    if bar_rules is not None:
                        bar_status, bar_lines, bar_findings, _bar_meta = adjudicate_bar_overflow(
                            manifest.get("bar_overflow"), bar_rules)
                        bar_meta.update(_bar_meta)
                    for line in bar_lines:
                        print(line)

                    if cue_rules is not None:
                        # 独立第二数的取数点：`_timeline_manifest.json` 与预览记录同目录
                        # （tts 步落盘、timeline 步消费），与
                        # pipeline_runner._step_inputs("preview") 登记的那条必须同路径，
                        # 否则就是 A06"登记面≠真实读取路径"。
                        cue_anchor_facts, cue_anchor_reason = load_cue_anchor_facts(
                            html_content, temp_dir / "_timeline_manifest.json",
                            cue_resolve_module=_cue_resolve)
                        if cue_anchor_facts is None:
                            cue_anchor_facts = {"unavailable": cue_anchor_reason}
                        cue_status, cue_lines, cue_findings, _cue_meta = adjudicate_cue_reveal_sync(
                            manifest.get("cue_reveal_sync"), cue_rules,
                            anchor_facts=cue_anchor_facts)
                        cue_meta.update(_cue_meta)
                    for line in cue_lines:
                        print(line)

                    # 绘制盒压他人文字裁定：同一次 node 调用取回的绘制栈证据，裁定面在此。
                    # 阈值断链时不进 adjudicate（判完的项不得再走一遍取数，同 text_fit/bar）。
                    if ovl_rules is not None:
                        ovl_status, ovl_lines, ovl_findings, _ovl_meta = adjudicate_box_overlap(
                            manifest.get("box_overlap"), ovl_rules)
                        ovl_meta.update(_ovl_meta)
                    for line in ovl_lines:
                        print(line)

                    # 留白描述面（不裁定）：同一次 node 调用取回的几何盒，
                    # 分母与聚合在此。缺段由 layout_fullness_lines 自己点名。
                    fullness_lines = layout_fullness_lines(
                        manifest.get("layout_fill"), manifest.get("composition_size"))
                    if not (driver_status == gs.PASS and assets_status == gs.PASS):
                        _full_why = ("时间轴不可驱动或驱动状态未确认"
                                     if driver_status != gs.PASS
                                     else "引用素材无法定位或状态未确认")
                        fullness_lines = layout_fullness_lines(
                            None, manifest.get("composition_size"),
                            unconfirmed=_full_why)
                    for line in fullness_lines:
                        print(line)

                    screenshots = []
                    for entry in manifest.get("scenes", []):
                        png_path = capture_dir / entry["file"]
                        if png_path.exists():
                            label = f"S{entry['sceneId']} @{entry['time']:.0f}s [{entry['frame']}]"
                            screenshots.append((png_path.read_bytes(), label))

                    if screenshots:
                        print(f"\n  Generating grid: {len(screenshots)} thumbnails...")
                        gw, gh = generate_grid(screenshots, scenes, output_path)
                        size_kb = output_path.stat().st_size / 1024
                        print(f"  Grid saved: {output_path} ({gw}x{gh}, {size_kb:.0f} KB)")

                        # Copy screenshots to project temp dir
                        for entry in manifest.get("scenes", []):
                            src = capture_dir / entry["file"]
                            dst = temp_dir / f"preview_{entry['file']}"
                            if src.exists():
                                shutil.copy2(str(src), str(dst))

                        # 额外时刻帧：本就走组合画布全幅截图（不是网格缩略图），
                        # 落项目 temp 以便交付前肉眼核对；缺失即点名，不得静默少图
                        for entry in manifest.get("custom_frames", []):
                            src = capture_dir / entry["file"]
                            dst = temp_dir / f"preview_frame_{entry['time']:g}.png"
                            if src.exists():
                                shutil.copy2(str(src), str(dst))
                                print(f"  Frame @{entry['time']:g}s → {dst.name}"
                                      f"（{entry.get('width')}x{entry.get('height')} 全幅）")
                            else:
                                print(f"  [WARN] 额外时刻 @{entry['time']:g}s 未产出图片："
                                      f"{entry['file']}")

                        # 安全区预检（prefab 复盘决策一）：溢出在此阻断，
                        # 不把布局问题拖到全量渲染后才暴露。
                        try:
                            safety_violations = check_preview_safety(
                                manifest.get("scenes", []), temp_dir)
                        except ImportError as e:
                            # 判据模块装不上（PIL/numpy 缺失）＝这一项没跑成。旧形态只 print
                            # 一行 skipped，随后 Overall 照旧印 "[PASS] All scenes stay above
                            # subtitle safety line"——把"没跑成"印成"查过且干净"。现点名 UNTESTED。
                            # 刻意不阻断（与 phase2_error 不同档）：消费者环境装不上 PIL 时，
                            # 拦下即等于把"本机缺依赖"报成"成片有缺陷"；此处只撤掉伪 PASS 文案。
                            safety_untested = f"字幕安全区判据模块不可用：{e}"
                            print(f"  [Safety Zone Pre-check] UNTESTED — {safety_untested}"
                                  "（不判 PASS）")
                    else:
                        print("  No screenshots to generate grid from")
                else:
                    print("  Capture manifest not found")

        except subprocess.TimeoutExpired:
            phase2_error = "Capture script timed out after 120s"
            print(f"  ERROR: {phase2_error}")
        except Exception as e:
            phase2_error = f"{type(e).__name__}: {e}"
            print(f"  ERROR during preview capture: {e}")
            import traceback
            traceback.print_exc()
        finally:
            # Restore original HTML if we patched it
            if html_needs_restore:
                backup_html = html_path.with_suffix('.html.bak_preview')
                if backup_html.exists():
                    shutil.copy2(str(backup_html), str(html_path))
                    backup_html.unlink()
                    print("  Original HTML restored")

            # 收尾：只删本轮工作目录（职责与归因见 cleanup_run_scratch）
            cleanup_run_scratch(preview_temp_dir)

    # 取数面未跑成的兜底：捕获脚本超时/非零返回/整体异常时 manifest 从未被读到，
    # 此时该项不得留成"没有结论也没有点名"——补一条 UNTESTED 并点名成因。
    if fit_status is None:
        fit_status = gs.UNTESTED
        fit_lines = ["  [TEXT-FIT] UNTESTED — 捕获脚本未成功返回，text_fit 取数无落盘证据"]
        print(fit_lines[0])
    fit_decision = ("accepted_untested" if fit_status == gs.UNTESTED
                    and args.accept_text_fit_untested else None)
    try:
        fit_record_path = write_text_fit_record(
            temp_dir, fit_status, fit_findings, fit_meta,
            report_lines=fit_lines, decision=fit_decision)
    except OSError as e:
        fit_record_path = None
        print(f"  [TEXT-FIT] 留痕写入失败（不影响裁定，影响追溯）: {e}")

    # 同族兜底：bar_overflow 取数随同一次 node 调用，未跑成时同样补 UNTESTED 并点名。
    if bar_status is None:
        bar_status = gs.UNTESTED
        bar_lines = ["  [BAR-OVERFLOW] UNTESTED — 捕获脚本未成功返回，"
                     "bar_overflow 取数无落盘证据"]
        print(bar_lines[0])
    bar_decision = ("accepted_untested" if bar_status == gs.UNTESTED
                    and args.accept_bar_overflow_untested else None)
    try:
        bar_record_path = write_bar_overflow_record(
            temp_dir, bar_status, bar_findings, bar_meta,
            report_lines=bar_lines, decision=bar_decision)
    except OSError as e:
        bar_record_path = None
        print(f"  [BAR-OVERFLOW] 留痕写入失败（不影响裁定，影响追溯）: {e}")

    if cue_status is None:
        cue_status = gs.UNTESTED
        cue_lines = ["  [CUE-REVEAL] UNTESTED — 捕获脚本未成功返回，cue_reveal_sync 取数无落盘证据"]
        print(cue_lines[0])
    # 独立第二数的留痕面（与裁定面刻意分开）：无 CUE 声明时裁定走 NOT_APPLICABLE，
    # 但重放事实仍须进 `_cue_reveal_sync_check.json`，否则"上盘后无留痕"照旧。
    if "anchor_replay" not in cue_meta:
        cue_meta["anchor_replay"] = _empty_anchor_facts(
            temp_dir / "_timeline_manifest.json")
    cue_decision = ("accepted_untested" if cue_status == gs.UNTESTED
                    and args.accept_cue_reveal_untested else None)
    cue_accept_record_failed = False
    try:
        cue_record_path = write_cue_reveal_sync_record(
            temp_dir, cue_status, cue_findings, cue_meta,
            report_lines=cue_lines, decision=cue_decision)
    except OSError as e:
        cue_record_path = None
        cue_accept_record_failed = bool(cue_decision)
        print(f"  [CUE-REVEAL] 留痕写入失败（不影响裁定，影响追溯）: {e}")

    # 同族兜底：box_overlap 随同一次 node 调用取数，未跑成时补 UNTESTED 并点名。
    if ovl_status is None:
        ovl_status = gs.UNTESTED
        ovl_lines = ["  [BOX-OVERLAP] UNTESTED — 捕获脚本未成功返回，box_overlap 取数无落盘证据"]
        print(ovl_lines[0])
    try:
        ovl_record_path = write_box_overlap_record(
            temp_dir, ovl_status, ovl_findings, ovl_meta, report_lines=ovl_lines)
    except OSError as e:
        ovl_record_path = None
        print(f"  [BOX-OVERLAP] 留痕写入失败（不影响裁定，影响追溯）: {e}")

    if not args.density_only and comp_status is None:
        comp_status = gs.UNTESTED
        comp_line = ("  [COMPOSITION-SIZE] UNTESTED — 捕获脚本未成功返回，"
                     "composition_size 取数无落盘证据")
        print(comp_line)
    if not args.density_only and driver_status is None:
        driver_status = gs.UNTESTED
        driver_line = ("  [TIMELINE-DRIVER] UNTESTED — 捕获脚本未成功返回，"
                       "timeline_driver 取数无落盘证据")
        print(driver_line)
    if not args.density_only and assets_status is None:
        assets_status = gs.UNTESTED
        assets_line = ("  [ASSET-REFS] UNTESTED — 捕获脚本未成功返回，"
                       "missing_assets 取数无落盘证据")
        print(assets_line)

    if not fullness_lines:
        fullness_lines = layout_fullness_lines(None)
        for line in fullness_lines:
            print(line)

    # 编排读数（描述面前移，2026-11-21）：与留白同取舍——渲染前把"点亮节奏/无推进段"
    # 摆到纸上。静态解析 T 块＋tl 语句，不依赖截图，--density-only 下同样产出。
    choreo_lines = choreography_preview_lines(html_path)
    for line in choreo_lines:
        print(line)

    # --- Phase 3: Generate Report ---
    print("\n--- Phase 3: Preview Report ---")
    report_lines = []
    report_lines.append(f"Preview Report: {html_path.name}")
    report_lines.append(f"Video Duration: {video_duration}s, Scenes: {len(scenes)}")
    report_lines.append("")

    # Scene window utilization
    report_lines.append("== Scene Window Utilization ==")
    # Read TTS durations if available
    tts_dir = temp_dir / "tts_44k"
    manifest_path = temp_dir / "tts_manifest.json"
    tts_available = tts_dir.exists() and manifest_path.exists()

    if tts_available:
        manifest = json.loads(manifest_path.read_text(encoding='utf-8'))
        for scene in scenes:
            sid = str(scene["scene_id"])
            entry = manifest.get(sid)
            h = entry.get('hash') if isinstance(entry, dict) else entry
            if h:
                hq_file = tts_dir / f"tts_{h}_hq.wav"
                if hq_file.exists():
                    try:
                        result = subprocess.run(
                            ["ffprobe", "-v", "quiet", "-show_entries", "format=duration",
                             "-of", "json", str(hq_file)],
                            capture_output=True, text=True, encoding='utf-8', errors='replace'
                        )
                        tts_dur = float(json.loads(result.stdout)["format"]["duration"])
                        window = float(scene["end"]) - float(scene["start"])
                        util = tts_dur / window * 100 if window > 0 else 0
                        status = "OK" if util > 85 else ("WARN" if util > 75 else "LOW")
                        report_lines.append(
                            f"  Scene {sid}: TTS={tts_dur:.1f}s / window={window:.1f}s "
                            f"util={util:.0f}% [{status}]"
                        )
                    except Exception:
                        pass
    else:
        report_lines.append("  (TTS data not available — run TTS step first)")

    # Animation density summary
    report_lines.append("")
    report_lines.append("== Animation Density ==")
    for start, end, count, rating in density:
        report_lines.append(f"  {start:.0f}s-{end:.0f}s: {count} events [{rating}]")

    if desert_windows:
        report_lines.append("")
        report_lines.append(f"!! {len(desert_windows)} ANIMATION DESERT(S) DETECTED:")
        for start, end in desert_windows:
            report_lines.append(f"   {start:.0f}s-{end:.0f}s: 30s+ with ZERO animation events")
            report_lines.append("   -> Consider adding continuous animations or reducing scene duration")

    if sparse_windows:
        report_lines.append("")
        report_lines.append(f"! {len(sparse_windows)} sparse window(s):")
        for start, end in sparse_windows:
            report_lines.append(f"   {start:.0f}s-{end:.0f}s: < 3 events in 30s")

    # Text fit（每行字数）——版面塌陷门禁，四态各有一行可读卡点
    report_lines.append("")
    report_lines.append("== Text Fit (每行字数) ==")
    report_lines.extend(fit_lines)
    report_lines.append(f"  状态: {fit_status}"
                        + (f"（已按 --accept-text-fit-untested 放行，留痕 decision="
                           f"{fit_decision}）" if fit_decision else ""))
    if fit_record_path is not None:
        report_lines.append(f"  留痕: {fit_record_path}")

    # Bar overflow（底部对齐容器上探）——柱压字门禁，四态各有一行可读卡点
    report_lines.append("")
    report_lines.append("== Bar Overflow (底部对齐容器上探) ==")
    report_lines.extend(bar_lines)
    report_lines.append(f"  状态: {bar_status}"
                        + (f"（已按 --accept-bar-overflow-untested 放行，留痕 decision="
                           f"{bar_decision}）" if bar_decision else ""))
    if bar_record_path is not None:
        report_lines.append(f"  留痕: {bar_record_path}")

    report_lines.append("")
    report_lines.append("== CUE Reveal Sync (词级点亮与元素揭示时序) ==")
    report_lines.extend(cue_lines)
    report_lines.append(f"  状态: {cue_status}"
                        + (f"（已按 --accept-cue-reveal-untested 放行，留痕 decision="
                           f"{cue_decision}）" if cue_decision else ""))
    if cue_record_path is not None:
        report_lines.append(f"  留痕: {cue_record_path}")

    # Box overlap（绘制盒盖住他人字形：运行时几何判据，定档＝只点名不阻断）
    report_lines.append("")
    report_lines.append("== Box Overlap (绘制盒压他人文字) ==")
    report_lines.extend(ovl_lines)
    report_lines.append(f"  状态: {ovl_status}"
                        f"（本项不阻断、无放行开关；翻转前置与普查读数见 AGENTS 门禁表同名行）")
    if ovl_record_path is not None:
        report_lines.append(f"  留痕: {ovl_record_path}")

    # 画布尺寸归因（R5）：取数回落时本项 UNTESTED，不得按回落视口读成通过
    report_lines.append("")
    report_lines.append("== Composition Size (画布尺寸归因) ==")
    report_lines.append(comp_line)
    report_lines.append(f"  状态: {comp_status}")

    # 时间轴驱动与引用素材（2026-12-18 A2 修复批）：未确认一律 UNTESTED，不读成 PASS
    report_lines.append("")
    report_lines.append("== Timeline Driver & Asset Refs (时间轴驱动/引用素材) ==")
    report_lines.append(driver_line)
    report_lines.append(f"  状态: {driver_status}")
    report_lines.append(assets_line)
    report_lines.append(f"  状态: {assets_status}")

    # Layout fullness（描述面，2026-11-11 复盘批）：留白在渲染前可见，不裁定
    if fullness_lines:
        report_lines.append("")
        report_lines.append("== Layout Fullness (主体区填充率 · 描述面不裁定) ==")
        report_lines.extend(ln.strip() for ln in fullness_lines)

    # Choreography preview（描述面，2026-11-21 观感决策点前移批）：推进覆盖率/
    # 无推进段/cue 锚在渲染前可见；判据与文案单源＝choreography_profile，不裁定
    if choreo_lines:
        report_lines.append("")
        report_lines.append("== Choreography Preview (推进/静止 · 描述面不裁定) ==")
        report_lines.extend(ln.strip() for ln in choreo_lines)

    # Overall assessment
    report_lines.append("")
    report_lines.append("== Overall Assessment ==")
    # 安全区预检结果（prefab 复盘决策一）：溢出是硬阻断，不是建议
    if safety_violations:
        report_lines.append(f"  [FAIL] {len(safety_violations)} scene(s) overflow subtitle safety zone:")
        for v in safety_violations:
            report_lines.append(
                f"         Scene {v['scene']}: content_bottom=y{v['content_bottom']} "
                f"overflow {v['overflow_px']}px @{v['time']:.0f}s")
        report_lines.append("         -> reduce content height / tighten padding-bottom, then re-preview")
    elif not args.density_only:
        if phase2_error:
            report_lines.append(
                f"  [UNTESTED] 字幕安全区本次未跑完（预览阶段异常：{phase2_error}）"
                " —— 不得判 PASS，异常被打印不等于检查通过")
        elif safety_untested:
            report_lines.append(f"  [UNTESTED] 字幕安全区 {safety_untested} —— 不得判 PASS")
        elif capture_gap:
            report_lines.append(
                f"  [FAIL] {len(capture_gap)} 场无预览像素（缺: {capture_gap}），"
                f"安全区预检对这些场无证据 —— 不得判 PASS")
        elif capture_count:
            report_lines.append("  [PASS] All scenes stay above subtitle safety line")
        else:
            report_lines.append(
                "  [FAIL] 未截到任何场景截图，安全区预检无像素证据 —— 不得判 PASS")

    # 版面塌陷四态照常进结论面：N/A 与 UNTESTED 都不得写成通过（四态纪律）
    if fit_status == gs.FAIL:
        report_lines.append(f"  [FAIL] {len(fit_findings)} 个文本节点塌成竖排"
                            "（每行字数低于设计下限，详见 == Text Fit == 节）")
    elif fit_status == gs.UNTESTED:
        report_lines.append("  [UNTESTED] 版面塌陷判据无从裁定"
                            + (f"（decision={fit_decision}，已知情放行）" if fit_decision
                               else "—— 不得读成该项干净"))
    elif fit_status == gs.NOT_APPLICABLE:
        report_lines.append("  [N/A] 版面塌陷判据无测量对象（对象为 0 ≠ 查过且干净）")
    # 容器溢出四态同族处理：N/A 与 UNTESTED 都不得写成通过
    if bar_status == gs.FAIL:
        report_lines.append(f"  [FAIL] {len(bar_findings)} 个底部对齐容器内元素探出容器顶"
                            "（详见 == Bar Overflow == 节）")
    elif bar_status == gs.UNTESTED:
        report_lines.append("  [UNTESTED] 容器溢出判据无从裁定"
                            + (f"（decision={bar_decision}，已知情放行）" if bar_decision
                               else "—— 不得读成该项干净"))
    elif bar_status == gs.NOT_APPLICABLE:
        report_lines.append("  [N/A] 容器溢出判据无测量对象（对象为 0 ≠ 查过且干净）")
    if cue_status == gs.FAIL:
        report_lines.append(f"  [FAIL] {len(cue_findings)} 个元素未按 CUE 节奏揭示"
                            "（详见 == CUE Reveal Sync == 节）")
    elif cue_status == gs.UNTESTED:
        report_lines.append("  [UNTESTED] CUE 揭示时序判据无从裁定"
                            + (f"（decision={cue_decision}，已知情放行）" if cue_decision
                               else "—— 不得读成该项干净"))
    elif cue_status == gs.NOT_APPLICABLE:
        report_lines.append("  [N/A] CUE 揭示时序判据无声明对象（对象为 0 ≠ 查过且干净）")
    if comp_status == gs.UNTESTED:
        report_lines.append("  [UNTESTED] 画布尺寸未确认（composition_size 缺失/无效）"
                            "—— 预览视口可能与画布不符，不得读成 PASS")
    elif comp_status == gs.PASS:
        report_lines.append("  [PASS] 画布尺寸已确认（composition_size valid=true）")
    if driver_status == gs.UNTESTED:
        report_lines.append("  [UNTESTED] 时间轴不可驱动或驱动状态未确认"
                            "（timeline_driver 缺失/非 ok）—— 采样时刻未真正 seek，"
                            "不得读成 PASS")
    elif driver_status == gs.PASS:
        report_lines.append("  [PASS] 时间轴可驱动（timeline_driver status=ok）")
    if assets_status == gs.UNTESTED:
        report_lines.append("  [UNTESTED] 引用素材无法定位或状态未确认"
                            "（missing_assets 非空/缺失）—— 画面元素缺失，"
                            "不得读成 PASS")
    elif assets_status == gs.PASS:
        report_lines.append("  [PASS] 引用素材均在位（missing_assets 为空）")
    total_deserts = len(desert_windows)
    total_sparse = len(sparse_windows)
    if total_deserts == 0 and total_sparse <= 1:
        report_lines.append("  [PASS] Animation density is adequate")
    elif total_deserts <= 2:
        report_lines.append(f"  [WARN] {total_deserts} desert(s), {total_sparse} sparse — review recommended")
    else:
        report_lines.append(f"  [FAIL] {total_deserts} desert(s), {total_sparse} sparse — significant whitespace risk")

    # Write report
    report_text = "\n".join(report_lines)
    report_path.write_text(report_text, encoding='utf-8')
    print(f"  Report saved: {report_path}")

    # Print summary to stdout
    print()
    print(report_text)

    # 安全区溢出 → 非零退出：pipeline_runner.step_preview 视 preview 失败为 FATAL，
    # render 硬门禁随之拒跑，布局问题不再消耗全量渲染。
    if safety_violations:
        print(f"\nPREVIEW FAILED: {len(safety_violations)} scene(s) overflow the subtitle "
              f"safety zone — fix layout before rendering.")
        return 2
    # 版面塌陷与"越界"同档：都是改完画面才能继续的结构缺陷，放进渲染就是白跑一次全量。
    if fit_status == gs.FAIL:
        print(f"\nPREVIEW FAILED: {len(fit_findings)} 个文本节点塌成竖排"
              "（每行字数低于 video_quality_rules.json → text_fit 的设计下限）—— "
              "加宽容器或缩短文本后重跑预览，禁止带此形态进入全量渲染。")
        return 2
    # 容器溢出同档：柱压字是几何事实，改完再渲，不放行。
    if bar_status == gs.FAIL:
        print(f"\nPREVIEW FAILED: {len(bar_findings)} 个底部对齐容器内元素探出容器顶"
              "（阈值见 video_quality_rules.json → bar_overflow）—— "
              "加高容器／调整内容高度后重跑预览，禁止带此形态进入全量渲染。")
        return 2
    if cue_status == gs.FAIL:
        print(f"\nPREVIEW FAILED: {len(cue_findings)} 个元素未按 CUE 节奏揭示"
              "（阈值见 video_quality_rules.json → cue_reveal_sync）—— "
              "把揭示锚改到对应 CUE 时刻，或删除无效/重复初始化后重跑预览。")
        return 2

    # 退出码 2 = 真实溢出；3 = 预检存在盲区（零截图或部分场景未截到）。
    # 两者都不得当作 PASS 放行——盲区里溢出多少张图都不会被看见。
    if not args.density_only and phase2_error:
        print(f"\nPREVIEW FAILED: 预览阶段异常（{phase2_error}）—— 字幕安全区、版面塌陷、"
              "容器溢出与 CUE 揭示时序四项本次没有跑完，异常被打印不等于检查通过。"
              "修好取数链后重跑预览，禁止带着这一盲区进入全量渲染。")
        return 3
    if not args.density_only and capture_count == 0:
        print("\nPREVIEW FAILED: 零截图，字幕安全区未被实测 —— "
              "检查场景发现/Chrome/捕获链路后重跑，禁止带此盲区进入全量渲染。")
        return 3
    if not args.density_only and capture_gap:
        print(f"\nPREVIEW FAILED: {len(capture_gap)} 场未截到预览图（缺: {capture_gap}），"
              "字幕安全区对这些场无证据 —— 常见成因是 Chrome 渲染进程中途崩溃，"
              "重跑预览至覆盖完整后再进入全量渲染。")
        return 3
    # 塌陷判据无从裁定：默认与盲区同档阻断（"没测成"不得读成"没查出问题"）；
    # 知情放行必须走显式开关，且已在 _text_fit_check.json 留 decision=accepted_untested。
    if fit_status == gs.UNTESTED and not args.accept_text_fit_untested:
        print("\nPREVIEW FAILED: 版面塌陷判据无从裁定（阈值断链/取数未跑成）—— "
              "按点名成因修复后重跑；确需带此盲区进入渲染，用 --accept-text-fit-untested "
              "显式放行（会留痕）。")
        return 3
    # 容器溢出同族：放行开关独立（一个开关只覆盖一项，不得互相越界覆盖）。
    if bar_status == gs.UNTESTED and not args.accept_bar_overflow_untested:
        print("\nPREVIEW FAILED: 容器溢出判据无从裁定（阈值断链/取数未跑成）—— "
              "按点名成因修复后重跑；确需带此盲区进入渲染，用 --accept-bar-overflow-untested "
              "显式放行（会留痕）。")
        return 3
    if cue_status == gs.UNTESTED and not args.accept_cue_reveal_untested:
        print("\nPREVIEW FAILED: CUE 揭示时序判据无从裁定（阈值断链/取数未跑成）—— "
              "按点名成因修复后重跑；确需带此盲区进入渲染，用 --accept-cue-reveal-untested "
              "显式放行（会留痕）。")
        return 3
    if cue_accept_record_failed:
        print("\nPREVIEW FAILED: CUE 揭示时序判据已显式放行，但 accepted_untested 留痕写入失败——"
              "没有留痕不得放行，修复写盘后重跑。")
        return 3
    if comp_status == gs.UNTESTED:
        print("\nPREVIEW FAILED: 画布尺寸未确认（capture_manifest.composition_size 缺失或无效）—— "
              "视口与画布可能不符，本预览读数不得作数；修复画布声明或重跑预览。")
        return 3
    if driver_status == gs.UNTESTED:
        print("\nPREVIEW FAILED: 时间轴不可驱动或驱动状态未确认"
              "（capture_manifest.timeline_driver 缺失/非 ok）—— "
              "采样时刻未真正 seek，本预览读数不得作数；修复时间轴驱动后重跑预览。")
        return 3
    if assets_status == gs.UNTESTED:
        print("\nPREVIEW FAILED: 引用素材无法定位或状态未确认"
              "（capture_manifest.missing_assets 非空/缺失）—— "
              "画面元素缺失，本预览读数不得作数；补齐素材或修正引用后重跑预览。")
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
