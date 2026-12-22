#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""
Pre-render validation gate.

Run BEFORE every HyperFrames render to catch errors early.
Prevents the most expensive mistake: running a full render only to discover
a problem that could have been caught in 2 seconds with static checks.

Checks:
  1. JSON config syntax validation
  2. HTML image reference integrity (all src= paths resolve to actual files)
  3. GSAP timestamp bounds (all time values within data-duration range)
  4. Config-HTML synchronization (scene boundaries, duration)
  5. .bak file consistency (backup exists and is valid)

Usage:
  python preflight_check.py --config config/hotel_pw_enhance.json --html hotel-partition-wall
"""

import argparse
import json
import re
import sys
from datetime import datetime
from pathlib import Path

# Fix GBK encoding issue in PowerShell
if sys.stdout.encoding != 'utf-8':
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')

# Import shared GSAP time resolution utilities
sys.path.insert(0, str(Path(__file__).parent))
import _script_env
from _gsap_time_utils import parse_t_block as _parse_t_block
from _gsap_time_utils import resolve_script_times as _resolve_script_times
from _gsap_time_utils import parse_scene_map as _parse_scene_map
from _narration_lint import scan_config_narrations as _lint_scan_config
from _narration_lint import format_findings as _lint_format_findings

# Import script interface
import time
from script_interface import Config, Result, Logger, EXIT_CODE

# Unified validation framework — shared primitives for common rules
# (file existence / JSON structure / size range / backup pairing).
# Rule catalog: 程序文件/配置/validation_rules.yaml
import unified_validator as uv


# ── Gate Mode Definitions ──
# audit:  Check / ClosePreview / CloseExecute — warnings only, never block
# render: SampleQA / FinalRender — errors block, same structured log
GATE_MODES = ("audit", "render")

# Checks whose failures are DOWNGRADED to warnings in audit mode.
# These are "production quality" issues — critical for new renders,
# irrelevant for already-delivered projects.
RENDER_CRITICAL_CHECKS = {
    "placeholder",        # check 10: placeholder images / empty src / data URI
    "subtitle_safe",      # check 11: missing subtitle-safe div
    "image_integrity",    # check 3:  image NOT FOUND / empty src
    "scene_visibility",   # check 7:  black frame (opacity:0 w/o GSAP)
    # check 7b: 元素级同款。scene_visibility 只量 #sceneN，且**契约型 HTML 下整体
    # return 跳过**（本仓项目全部带 data-scene-*，故那条对现网项目是空转的）。
    # 2026-10-13 复盘：6 处容器带 .rv 而入场的 tween 只打其子元素 → 父层 opacity
    # 恒 0、整块子树从未出现在成片里，终检 20 项与审计 6 维全绿未拦。
    "element_reveal",
    # check 7c: 章级常驻条结构闭环（cl/cf 配对 · tag 自报归属 · 点亮锚 · 选择器可解析）。
    # 手写 HTML 四个环节各自独立书写，任一处漏改即成片观感与结构不符——实证
    # building-perf-craft 曾缺第 6 章刻度（tag 有 06 无 cf6）。
    "chapter_bar",
    # check 7d: 画面文本中文语境夹半角标点（半角引号为主要形态）。字幕侧有 SRT
    # 口径而画面文本无；手写 HTML 正文是唯一载体（实证七域系列 _修订01 三处，
    # 字幕侧扫描 0 命中）。
    "text_punct",
    # check 4b: GSAP 主时间轴未注册进 window.__timelines。渲染器只驱动注册表
    # （全局 tl 变量它不认），缺注册即每帧取 t=0；预览与空窗预判的 seek 腿读的恰是
    # 全局 tl，故两条都看不见——只有全量渲完 + 码率门禁才暴露（一次 13 分钟级白渲）。
    "timeline_registry",
    "scene_contract",     # check 0:  contract declaration mismatch
    "cue_declaration",    # check 0b: data-cue-at 词在该场旁白里定位不到（接线断，永不亮）
    "design_rules",       # check 8:  independent timeline, missing opacity:0
    "narration_digits",   # check 13: Chinese numerals for quantitative values in narration
    # check 13b: 停顿声明（pause_marks）在 TTS 之前复核——越界档位/锚词落不到/
    # 引擎不支持这些形态若留到 TTS 步炸，已是白扣一轮账号余额（缓存被清后）。
    # 判据本体住 pause_marks.plan_scene，预检与生效路径同一裁定源。
    "pause_declaration",
    "asset_signoff",      # check 14:  屏显/旁白与位点1 素材确认单分叉
    # check 13c（2026-11-07 借鉴批）：内容事实台账。本仓门禁全量在技术正确性面，
    # 没有一条问"这句话凭什么这么说"——旁白数字无出处、引文在快照里查不到、
    # 弱来源标 T1，这些形态此前全绿出厂。声明了台账即硬判；未声明记未测不阻断。
    "content_facts",
    # check 7e: 插入/删除/重排场景时三处独立书写的东西须一起改——隐藏声明、
    # 进/退转场语句、z-index 层序。实证：插一场只改了 T 块与 div，新场缺 CSS 节
    # （t=0 常驻）、旧场退场锚没前移（新场永不退场）、z-index 没重排（层序错位），
    # 三处里只有"窗口重叠"会被既有检查抓到。
    "scene_insert",
    # check 7i（2026-11-21 选择器误写批）：字符串字面量里的场景根写成 "#sN"（元素 id
    # 实为 "sceneN"）→ JS 选择器解析到空集，动画对空元素执行。静态面只证元素在场
    # （7h 三形态全绿）、预览全绿，而成片零联动（本项目 chip 宽 0、HUD 数值不动）。
    # 落地前全仓 82 份 index.html 严格判据 0 命中＝无错杀对象。
    "scene_root_selector",
    # check 7g（2026-11-12 demo 批）：场景根 fromTo 的 from 段非零 opacity 且无离屏
    # 偏移、未关 immediateRender → t=0 即不透明盖住低层场景。预览/presence 都量不到
    # 兄弟场景遮挡，只有全量渲完才暴露（一次白渲实证）。落地当轮全仓 0 命中＝无错杀。
    "transition_occlusion",
    # check 7k（2026-12-20 横屏修订 01 复盘）：同目标先隐藏入场（fromTo opacity<=0.05
    # 或 growLayer），后段再写默认 immediateRender 的 fromTo 且 from opacity∈(0,1)，
    # 构建期会把初态设成该值覆盖 opacity:0 → 说明行/卡片早于主体露出、顺序错乱。
    # 落地当轮全仓 94 份 index.html 仅命中某已交付横屏修订项目 26 处
    # （真实缺陷）；其余项目与骨架 0 命中。存量项目 audit 模式降 warning 不阻断。
    "reveal_pulse",
}


ROOT = _script_env.ROOT
HTML_BASE = ROOT / "程序文件" / "源码" / "hyperframes"
CONFIG_BASE = ROOT / "程序文件" / "配置" / "config"


class PreflightResult:
    def __init__(self, mode="render"):
        self.mode = mode
        self.errors = []
        self.warnings = []
        self._log_entries = []  # structured log for JSON output
        # 判据自报计数：使"跑过且判了几处"成为正证据，而非由测试侧另算一遍
        # （第二个取数面会与判据漂移，本仓 A06 同族）。由各 check_* 自行登记。
        self.counts = {}
        # 内容画像（wp 批次复盘：退出纪律首次执行）：text_only 纯文字视频
        # 本就无图片素材/设计产物，相关 4 条 WARN 属预期而非异常，降为 INFO，
        # 消除常驻警告噪音（信号疲劳会淹没真问题）。config 声明 content_profile。
        self.content_profile = ""

    def _log(self, level, check_id, msg):
        self._log_entries.append({
            "level": level,
            "check_id": check_id,
            "message": msg,
            "timestamp": datetime.now().isoformat(timespec='seconds'),
        })

    def error(self, msg, check_id="unknown"):
        """Record an error. In audit mode, render-critical errors become warnings."""
        if self.mode == "audit" and check_id in RENDER_CRITICAL_CHECKS:
            self.warnings.append(msg)
            self._log("WARN_AUDIT", check_id, msg)
            print(f"  ⚠ AUDIT-WARN: {msg}")
        else:
            self.errors.append(msg)
            self._log("ERROR", check_id, msg)
            print(f"  ✗ ERROR: {msg}")

    def warn(self, msg, check_id="unknown", profile_exempt=False):
        # profile_exempt：该警告对 text_only 画像属预期，降为 INFO 不计入 warnings
        if profile_exempt and self.content_profile == "text_only":
            self.info(f"{msg} (text_only 画像预期内，降级)", check_id)
            return
        self.warnings.append(msg)
        self._log("WARN", check_id, msg)
        print(f"  ⚠ WARN: {msg}")

    def info(self, msg, check_id="unknown"):
        """仅记录不告警：供画像降级的预期内提示使用，不计入 warnings 总数。"""
        self._log("INFO", check_id, msg)
        print(f"  · INFO: {msg}")

    def ok(self, msg, check_id="unknown"):
        self._log("OK", check_id, msg)
        print(f"  ✓ {msg}")

    @property
    def passed(self):
        return len(self.errors) == 0

    def write_log(self, log_path: Path, config_name: str = "", html_project: str = ""):
        """Write structured JSON audit/render log."""
        log_data = {
            "gate_mode": self.mode,
            "config": config_name,
            "html_project": html_project,
            "timestamp": datetime.now().isoformat(timespec='seconds'),
            "result": "PASS" if self.passed else "FAIL",
            "error_count": len(self.errors),
            "warning_count": len(self.warnings),
            "entries": self._log_entries,
        }
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with open(log_path, 'w', encoding='utf-8') as f:
            json.dump(log_data, f, ensure_ascii=False, indent=2)
        print(f"\n  Log written: {log_path}")


def check_production_readiness(project_dir: Path, cfg: dict, r: PreflightResult):
    """Upstream gate: verify design artifacts exist before production proceeds.

    This is the FIRST check — it catches the most expensive class of errors:
    starting production without proper design preparation.

    Checks:
    - Project HTML directory exists
    - Photo registry exists when photos/ directory is present
    - Design artifacts declared in config are verified on disk
    - Asset scan evidence exists (inventory JSON)
    """
    print("\n[1/12] Production Readiness (Upstream Gate)")

    # 1. Project directory
    if not uv.check_path_exists(project_dir).ok:
        r.error(f"Project directory not found: {project_dir}")
        return

    html_file = project_dir / "index.html"
    if not uv.check_path_exists(html_file).ok:
        r.error(f"index.html not found in project directory")
        return
    r.ok(f"Project directory: {project_dir.name}")

    # 2. Photo registry — HARD requirement when photos/ exists
    photos_dir = project_dir / "photos"
    registry_file = project_dir / "photo-registry.json"
    if photos_dir.exists() and any(photos_dir.iterdir()):
        photo_count = len([f for f in photos_dir.iterdir() if f.is_file()])
        if registry_file.exists():
            reg_outcome = uv.check_json_file(registry_file)
            if reg_outcome.ok:
                reg = reg_outcome.data["content"]
                r.ok(f"Photo registry: {registry_file.name} "
                     f"({len(reg.get('source_photos', []))} source photos, "
                     f"{photo_count} project photos)")
            else:
                r.error("Photo registry exists but is invalid (JSON parse error)")
        else:
            r.error(
                f"photos/ has {photo_count} images but NO photo-registry.json — "
                f"run generate_photo_registry.py before production"
            )
    else:
        r.ok("No photos/ directory (photo registry not required)")

    # 3. Design artifacts from config
    # 决策三（prefab 复盘，2026-08-07）：设计产物是强制上游环节——
    # 无分镜设计就直接生产，内容必然沦为旧素材拼凑（prefab-agent-launch
    # 实证）。缺失/失效一律阻断，最小达标路径见下方 error 文案。
    design = cfg.get('design_artifacts', {})
    if design:
        for artifact_type, artifact_path in design.items():
            p = Path(artifact_path)
            if not p.is_absolute():
                # Resolve relative to project root
                p = ROOT / p
            if p.exists():
                r.ok(f"Design artifact '{artifact_type}': {p.name}")
            else:
                # 声明了但指向不存在的文件 = 失效指针，硬报错禁止静默放行
                r.error(
                    f"Declared design artifact '{artifact_type}' not found: "
                    f"{artifact_path} — fix the pointer or remove the declaration"
                )
    else:
        # Auto-detect common design artifacts in project directory
        auto_found = []
        for pattern in ["beat_table*", "storyboard*", "*分镜*", "*beat*",
                        "narration.design.json"]:
            matches = list(project_dir.glob(pattern))
            auto_found.extend(matches)
        # 去重：同一文件可能命中多个模式（如 storyboard_分镜设计.md 首跑实证）
        auto_found = list(dict.fromkeys(auto_found))

        if auto_found:
            for f in auto_found:
                r.ok(f"Design artifact (auto-detected): {f.name}")
        else:
            r.error(
                "No design artifacts found — production blocked. "
                "Minimum requirement: place storyboard_<name>.md (分镜设计) or "
                "narration.design.json in the project directory, or declare "
                "'design_artifacts' in config. Template: AI视频制作工作流模板/"
                "分镜设计模板_AI导演模式.md"
            )

    # 4. Asset scan evidence
    inventory_file = project_dir / "asset_inventory.json"
    if uv.check_path_exists(inventory_file).ok:
        r.ok(f"Asset inventory: {inventory_file.name}")
    else:
        # Non-blocking: asset scan is recommended but not mandatory
        r.warn(
            "No asset_inventory.json — run asset_scanner.py --project "
            f"{project_dir.name} --json to generate",
            profile_exempt=True
        )


def check_json_config(config_path: Path, r: PreflightResult):
    """Validate JSON config file syntax and structure."""
    print("\n[2/12] JSON Config Validation")

    if not uv.check_path_exists(config_path).ok:
        r.error(f"Config file not found: {config_path}")
        return None

    cfg_outcome = uv.check_json_file(config_path)
    if cfg_outcome.ok:
        cfg = cfg_outcome.data["content"]
        r.ok(f"JSON syntax valid: {config_path.name}")
    else:
        r.error(f"JSON syntax error in {config_path.name}: {cfg_outcome.data['error']}")
        return None

    # Required fields (rule: config_required_fields)
    if 'video_duration' not in cfg:
        r.error("Missing 'video_duration' field")
    else:
        r.ok(f"video_duration = {cfg['video_duration']}")

    # 场景源：narration_source 指针优先（P0-03 单一权威源）。解析顺序与
    # enhance_video_audio.load_config 一致：绝对路径 → HTML 项目目录 → 配置目录。
    # 声明了指针即以指针为权威：解析失败直接报错，禁止静默回退内嵌 scenes。
    if 'narration_source' in cfg:
        raw_source = str(cfg['narration_source'])
        candidates = []
        if Path(raw_source).is_absolute():
            candidates.append(Path(raw_source))
        else:
            html_project = (cfg.get('paths') or {}).get('html_project', '')
            if html_project:
                candidates.append(HTML_BASE / html_project / raw_source)
            candidates.append(config_path.parent / raw_source)
        source_path = next((c for c in candidates if c.is_file()), None)
        if source_path is None:
            tried = '; '.join(str(c) for c in candidates)
            r.error(f"narration_source='{raw_source}' declared but not found (tried: {tried})")
        else:
            src_outcome = uv.check_json_file(source_path)
            if not src_outcome.ok:
                r.error(f"narration_source JSON syntax error: {source_path.name}: {src_outcome.data['error']}")
            elif not src_outcome.data['content'].get('scenes'):
                r.error(f"narration_source has no valid 'scenes': {source_path.name}")
            else:
                cfg['scenes'] = src_outcome.data['content']['scenes']
                r.ok(f"narration_source resolved: {source_path.name} ({len(cfg['scenes'])} scenes)")

    if 'scenes' not in cfg:
        # 指针分支失败时已记录具体错误，避免重复报 Missing 'scenes'
        if 'narration_source' not in cfg:
            r.error("Missing 'scenes' field")
    else:
        scenes = cfg['scenes']
        r.ok(f"{len(scenes)} scenes defined")

        # Scene boundaries + continuity (rule: scene_bounds_valid)
        for issue in uv.check_scene_bounds(cfg).data["issues"]:
            if issue["kind"] == "missing_bounds":
                r.error(f"Scene {issue['scene_id']}: missing 'start' or 'end'")
            elif issue["kind"] == "inverted":
                r.error(f"Scene {issue['scene_id']}: end ({issue['end']}) <= start ({issue['start']})")
            elif issue["kind"] == "gap":
                r.error(
                    f"Scene gap: scene {issue['prev_id']} ends at {issue['prev_end']}, "
                    f"scene {issue['curr_id']} starts at {issue['curr_start']} "
                    f"(delta={issue['curr_start'] - issue['prev_end']:.1f}s)"
                )

    # 单一权威源（AGENTS.md §1）：config 不得内嵌场景/时间轴数据。
    # 该节无任何语义消费者：主链的场景/时间轴一律来自 narration.json + HTML T-block；
    # 唯一按数据读取它的 preflight_simple.py（不在流水线内）已于 2026-10-16 作为零引用
    # 死件删除；scene_patch_render.py:123
    # 只是把它并入 config 哈希（"渲染相关配置变更"的代理，不解读其内容）。
    # 2026-08-22 曾因它与 narration/HTML 分叉而误导 verify 报错定位。
    # 空节不判（历史脚手架脚本 fix_project_structures.py 会写空壳）。
    stale_timeline = cfg.get('timeline') or {}
    if stale_timeline.get('t_block') or stale_timeline.get('scene_metadata'):
        r.error(
            "config declares a non-empty 'timeline' block — scene/timeline authority "
            "is narration.json + HTML T-block; no script reads this block as data and "
            "it drifts silently. Delete the 'timeline' key (AGENTS.md §1 单一权威源)"
        )

    # Check .bak exists (rule: config_backup_pair)
    pair = uv.check_backup_pair(config_path, validate="json")
    bak_path = pair.data["bak_path"]
    if pair.data["state"] == "valid":
        r.ok(f"Backup config valid: {bak_path.name}")
    elif pair.data["state"] == "invalid":
        r.warn(f"Backup config has syntax error: {bak_path.name}")
    else:
        r.warn(f"No backup config found: {bak_path.name}")

    return cfg


def _load_path_field_extensions():
    """扩展名权威映射（唯一源 delivery_gate_rules.json → path_field_extensions）。

    返回 (mapping, error)：任何"读不到/读不懂/节残缺"形态都把 error 填上，由调用方
    判 ERROR 并点名断在哪条腿——不得由取数断链短路成一个干净的通过。
    """
    path = CONFIG_BASE / "quality" / "delivery_gate_rules.json"
    if not path.exists():
        return None, f"权威源缺失: {path}"
    try:
        rules = json.loads(path.read_text(encoding='utf-8')).get("path_field_extensions")
    except (json.JSONDecodeError, OSError) as e:
        return None, f"权威源不可读（{type(e).__name__}）: {path}"
    if not isinstance(rules, dict):
        return None, "权威源缺 path_field_extensions 节"
    mapping = {k: v for k, v in rules.items()
               if not k.startswith("$") and k != "description"}
    bad = sorted(k for k, v in mapping.items()
                 if not isinstance(v, str) or not v.startswith("."))
    if not mapping:
        return None, "path_field_extensions 节内无字段声明"
    if bad:
        return None, f"节内值形态非法（须为以 . 开头的扩展名）: {bad}"
    return mapping, None


def _dig_field(cfg, dotted):
    """按点号路径取值；返回 (值, 该路径是否存在)。"""
    cur = cfg
    for part in dotted.split('.'):
        if not isinstance(cur, dict) or part not in cur:
            return None, False
        cur = cur[part]
    return cur, True


def check_config_path_fields(cfg, r: PreflightResult):
    """CRITICAL: config 路径字段的扩展名须等于权威源声明值（check 2b）。

    存在理由（另一条会话实证）：更新 config 的脚本把 paths.video_name 写成 .srt，
    两支成片遂以 .srt 名落进 成果文件/视频/ 并在后处理步失败——该键此前无任何校验。
    字段缺位或值为空一律不判（它们按 config 形态是可选的，缺字段属项目形态而非违规）；
    只在字段在场且非空时比对结尾扩展名。
    """
    print("\n[2b/12] Config Path Field Extensions")
    check_id = "path_ext"
    mapping, err = _load_path_field_extensions()
    if err:
        r.error(f"扩展名权威源无从读取，本项未核对（{err}）", check_id)
        return
    if not cfg:
        r.error("config 未加载，路径字段扩展名无从核对（取数断链不得读成通过）", check_id)
        return

    checked = 0
    bad_fields = []
    for dotted, want in sorted(mapping.items()):
        value, present = _dig_field(cfg, dotted)
        if not present or value is None or (isinstance(value, str) and not value.strip()):
            continue
        checked += 1
        if not str(value).lower().endswith(want.lower()):
            bad_fields.append(dotted)
            r.error(f"{dotted} 扩展名应为 {want}，实为 {value!r}"
                    " — 错名产物会以该扩展名落进成果目录并在后处理步失败", check_id)
    r.counts[check_id] = {"checked": checked, "declared": len(mapping),
                          "violations": len(bad_fields)}
    if not checked:
        r.info("本 config 未声明任何受校验的路径字段（NOT_APPLICABLE，非通过）", check_id)
    elif not bad_fields:
        # 有违规时不再印通过行：判红与"全部一致"同屏出现即把违规洗白成也通过
        r.ok(f"{checked}/{len(mapping)} 个路径字段扩展名与权威源一致", check_id)


def check_delivery_key_consistency(cfg, r: PreflightResult):
    """CRITICAL: 交付名别名须与单一权威源一致（check 2c，2026-10-24）。

    存在理由（真实交付实证）：config 同时声明 `paths.video_name` 与
    `delivery.output_video` 时，渲染/落槽读前者、终检/交付验收/完工报告读后者。
    2026-10-18 的 `_修订01` 只改了前者，后处理终检与交付验收实际量的是上一版
    基础片（终检 31 起口 vs 新片 27 起口，双向可核）。本检查在渲染前把这类
    分叉点名告警（只报不拦：推导已只读 paths.*，陈旧别名是卫生问题而非正确性
    风险）；`delivery.*` 别名与权威源同路径时照常放行。
    """
    print("\n[2c/12] Delivery Key Consistency")
    check_id = "delivery_key_consistency"
    if not cfg:
        r.error("config 未加载，交付键一致性无从核对（取数断链不得读成通过）", check_id)
        return
    paths = cfg.get("paths") or {}
    html_project = str(paths.get("html_project") or "").strip()
    if not html_project:
        r.info("config 未声明 paths.html_project，交付名无从推导（NOT_APPLICABLE，非通过）",
               check_id)
        return
    try:
        conflicts, video_name, subtitle_name = _script_env.delivery_name_conflicts(
            cfg, html_project, _script_env.ROOT)
    except Exception as e:                                  # noqa: BLE001
        r.error(f"交付键一致性核对失败：{e}", check_id)
        return
    for key, value, want in conflicts:
        # 只告警不阻断：交付推导已只认 paths.video_name / paths.subtitle_name，
        # 遗留别名不再被任何消费者读取，因此不会再把校验引到旧片；这里点名
        # 只是让配置保持单一权威源，避免下一个人误以为它仍生效。
        r.warn(f"{key}={value!r} 已不参与交付推导（当前权威值 {want}）——"
               "遗留别名，请删除或改为同名；本项只告警，不改写裁定方向",
               check_id)
    video_stem = Path(video_name).stem
    subtitle_stem = Path(subtitle_name).stem
    if "_修订" in video_stem and _script_env.revision_base_stem(subtitle_stem) == subtitle_stem:
        r.warn("视频为修订名而字幕沿用基础名：修订轮会覆盖该 srt，历史版本仅存于 "
               "git 历史；审计接受此惯例，如需独立保留请在 paths.subtitle_name 加 _修订NN",
               check_id)
    r.counts[check_id] = {"conflicts": len(conflicts),
                          "video": video_name, "subtitle": subtitle_name}
    if not conflicts:
        r.ok(f"交付名与单一权威源一致：video={video_name}, subtitle={subtitle_name}",
             check_id)


def check_html_images(html_path: Path, r: PreflightResult):
    """Validate all image references in HTML resolve to actual files."""
    print("\n[3/12] HTML Image Reference Check")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}")
        return

    content = html_path.read_text(encoding='utf-8')
    html_dir = html_path.parent

    # Find all src= attributes pointing to images
    src_pattern = re.compile(r'src="([^"]+\.(jpg|jpeg|png|gif|webp|svg))"', re.IGNORECASE)
    matches = src_pattern.findall(content)

    if not matches:
        r.warn("No image references found in HTML", profile_exempt=True)
        return

    found = 0
    for src, ext in matches:
        img_path = html_dir / src
        # rule: image_min_size (<10KB suspected placeholder)
        size_check = uv.check_file_size_range(img_path, min_bytes=10 * 1024)
        if size_check.data["exists"]:
            if size_check.data["too_small"]:
                size_kb = size_check.data["size_bytes"] / 1024
                r.warn(f"Image suspiciously small: {src} ({size_kb:.0f}KB) — may be placeholder")
            found += 1
        else:
            r.error(f"Image NOT FOUND: {src} (expected at {img_path})", check_id="image_integrity")

    if found > 0:
        r.ok(f"{found}/{len(matches)} images verified on disk")


def check_gsap_timing(html_path: Path, r: PreflightResult):
    """Extract all GSAP time values and verify they're within data-duration."""
    print("\n[4/12] GSAP Timestamp Bounds Check")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}")
        return

    content = html_path.read_text(encoding='utf-8')

    # Extract duration — prefer S-block (authoritative), fall back to data-duration
    script_match = re.search(r'<script>(.*?)</script>', content, re.DOTALL)
    s_map = {}
    if script_match:
        s_map = _parse_scene_map(script_match.group(1))

    if s_map:
        duration = s_map['duration']
        r.ok(f"Duration from S-block: {duration}s (authoritative)")
    else:
        dur_match = re.search(r'data-duration="(\d+(?:\.\d+)?)"', content)
        if not dur_match:
            r.error("Cannot find data-duration attribute or S-block")
            return
        duration = float(dur_match.group(1))
        r.ok(f"Duration from data-duration: {duration}s (legacy)")

    # script_match already extracted above for S-block parsing
    if not script_match:
        r.warn("No <script> section found")
        return

    script = script_match.group(1)

    # Parse T-block if present (structured timeline)
    t_map = _parse_t_block(script)
    if t_map:
        r.ok(f"T-block found: {len(t_map)} scene entries (structured timeline)")

    # Extract all time values — resolves both numeric literals and T-block expressions
    time_entries = _resolve_script_times(script, t_map)
    times = [t for t, _ in time_entries]

    if not times:
        r.warn("No GSAP time values found")
        return

    max_time = max(times)
    min_time = min(times)
    out_of_bounds = [t for t in times if t > duration + 0.5]

    r.ok(f"GSAP time range: {min_time:.1f}s - {max_time:.1f}s ({len(times)} time values)")

    if out_of_bounds:
        unique_oob = sorted(set(out_of_bounds))
        r.error(
            f"{len(out_of_bounds)} timestamps exceed data-duration ({duration}s): "
            f"{[f'{t:.1f}' for t in unique_oob[:10]]}"
        )
    else:
        r.ok(f"All {len(times)} timestamps within bounds")

    # Check transition comments vs actual times
    transition_comments = re.findall(r'TRANSITION\s+(\d+)->(\d+):\s*T=(\d+\.?\d*)s', script)
    for from_s, to_s, expected_t in transition_comments:
        expected = float(expected_t)
        # Find the actual transition time near this comment
        # Look for tl.to("#sceneN", ... }, TIME) patterns
        scene_pattern = rf'tl\.to\("#scene{from_s}".*?\}},\s*(\d+\.?\d*)\s*\)'
        actual_match = re.search(scene_pattern, script)
        if actual_match:
            actual = float(actual_match.group(1))
            if abs(actual - expected) > 1.0:
                r.warn(
                    f"Transition {from_s}->{to_s}: comment says T={expected}s, "
                    f"actual tl.to at {actual}s (delta={actual-expected:.1f}s)"
                )


# 渲染器只驱动 window.__timelines 注册表里的时间轴，**全局 tl 变量它不认**
# （hyperframes runtime：注册表为空/根 id 无匹配键时打印
#  "Root timeline not bound — render will freeze at t=0"）。缺注册时渲染器不报错、
#  每帧取 t=0，于是要等一次全量渲染跑完再由后处理码率门禁暴露。预览与空窗预判
#  都看不见这一形态：它们的 seek 腿读的是全局 tl（本仓 69/69 项目都有该变量）。
#
# 两种注册写法在现网并存（2026-10-15 普查：方括号 56 份、点号 12 份），取数面
#  必须同时覆盖——只 grep 方括号字面即把 12 份合法项目判红（取数口径窄于事实）。
_TIMELINE_REGISTRY_PATTERNS = (
    re.compile(r'''window\.__timelines\[\s*["']([^"']+)["']\s*\]\s*='''),
    re.compile(r'window\.__timelines\.([A-Za-z_$][\w$]*)\s*='),
)


def _inline_scripts(content: str):
    """内联 <script> 段（外链 script 标签无正文，不参与注册语句扫描）。"""
    return re.findall(r'<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>', content, re.DOTALL)


def timeline_registry_keys(body: str):
    """注册表键名（按出现顺序去重）——本判据与探针回退腿共用的唯一取数处。"""
    keys = []
    for pat in _TIMELINE_REGISTRY_PATTERNS:
        for m in pat.finditer(body):
            if m.group(1) not in keys:
                keys.append(m.group(1))
    return keys


def check_timeline_registration(html_path: Path, r: PreflightResult):
    """CRITICAL: GSAP 主时间轴必须注册进 window.__timelines（渲染器的唯一驱动源）。"""
    print("\n[4b/12] Timeline Registry Binding Check")
    check_id = "timeline_registry"
    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id)
        return

    content = html_path.read_text(encoding='utf-8', errors='replace')
    scripts = _inline_scripts(content)
    if not scripts:
        # 取数断链：没有内联脚本＝无从判断有没有注册，不得读成"没有注册问题"
        r.error("找不到内联 <script> 段，时间轴注册无从核对（取数断链不得读成通过）",
                check_id)
        return
    body = "\n".join(scripts)

    keys = timeline_registry_keys(body)
    has_ctor = re.search(r'\bgsap\.timeline\s*\(', body) is not None
    mentions_registry = 'window.__timelines' in body
    r.counts[check_id] = {
        "registered_keys": len(keys),
        "has_timeline_ctor": has_ctor,
        "mentions_registry": mentions_registry,
    }

    if not keys:
        if has_ctor or mentions_registry:
            # 含 mentions_registry：识别到注册表字样却取不到键名＝形态超出静态识别能力。
            # 按 check_cue_declarations 的既有取舍判 ERROR——预检是阻断位点，"无从核对"
            # 降为 WARN 即把"接线断了"读成"接线没问题"，后果是白付一次全量渲染。
            r.error(
                "GSAP 时间轴未注册进 window.__timelines"
                + ("（识别到该字样的赋值但取不到键名，静态无法核对注册形态）"
                   if mentions_registry else "（有 gsap.timeline 构造、无注册语句）")
                + " — 渲染器只驱动注册表，缺注册将全程冻结在 t=0",
                check_id)
        else:
            r.info("未发现 GSAP 时间轴构造，本项不适用（NOT_APPLICABLE，非通过）",
                   check_id)
        return

    root_ids = re.findall(r'data-root="true"[^>]*?data-composition-id="([^"]+)"'
                          r'|data-composition-id="([^"]+)"[^>]*?data-root="true"',
                          content)
    root_id = next((a or b for a, b in root_ids), None)

    # 根声明了合成 id 却不在注册表里＝渲染器找不到主时间轴（与"整表为空"同一后果）。
    # 键数多少不改变这条，故判在单键回退之前。现网 69/69 根元素无该属性，零误杀。
    if root_id and root_id not in keys:
        r.error(f"根 data-composition-id=\"{root_id}\" 不在注册键 {keys} 中"
                " — 渲染器找不到主时间轴，将冻结在 t=0", check_id)
        return

    if len(keys) == 1:
        r.ok(f"主时间轴已注册：window.__timelines[\"{keys[0]}\"]", check_id)
        return

    # 多键：渲染器按"根 data-composition-id 匹配键，无该属性时取注册表第一个"回退。
    # 插入序是运行时事实，静态扫描无法确证哪个键落在第一位，故只否证不确证。
    if root_id:
        r.ok(f"{len(keys)} 个注册键，根 data-composition-id=\"{root_id}\" 在表中", check_id)
    else:
        r.warn(f"{len(keys)} 个注册键且根元素无 data-composition-id：渲染器按插入序"
               f"取第一个（键名 {keys}），静态无从裁定驱动哪条 —— 请人工确认主时间轴在首",
               check_id)


def check_config_html_sync(cfg: dict, html_path: Path, r: PreflightResult):
    """Verify config and HTML scene metadata are consistent."""
    print("\n[5/12] Config-HTML Synchronization")

    if cfg is None:
        r.warn("Skipping (config not loaded)")
        return

    content = html_path.read_text(encoding='utf-8')

    # Parse S-block if available (authoritative source)
    script_match = re.search(r'<script>(.*?)</script>', content, re.DOTALL)
    s_map = {}
    if script_match:
        s_map = _parse_scene_map(script_match.group(1))

    # Duration check — S-block > data-duration > config
    if s_map:
        html_dur = s_map['duration']
        cfg_dur = cfg.get('video_duration', 0)
        if cfg_dur and abs(html_dur - cfg_dur) > 0.5:
            r.error(f"Duration mismatch: S-block={html_dur}s, config={cfg_dur}s (config stale — re-run adjust_timeline)")
        else:
            r.ok(f"Duration aligned: S-block={html_dur}s, config={cfg_dur}s")
    else:
        dur_match = re.search(r'data-duration="(\d+(?:\.\d+)?)"', content)
        html_dur = float(dur_match.group(1)) if dur_match else None
        cfg_dur = cfg.get('video_duration', 0)
        if html_dur and cfg_dur:
            diff = abs(html_dur - cfg_dur)
            if diff > 5.0:
                r.error(f"Duration mismatch: HTML={html_dur}s, config={cfg_dur}s (diff={diff:.1f}s)")
            elif diff > 1.0:
                r.warn(f"Duration drift: HTML={html_dur}s, config={cfg_dur}s (diff={diff:.1f}s)")
            else:
                r.ok(f"Duration aligned: HTML={html_dur}s, config={cfg_dur}s")

    # Cover duration check
    if s_map:
        cover_dur = s_map.get('cover_duration', 0)
        cfg_cover = cfg.get('cover_duration', 0)
        if cfg_cover and abs(cover_dur - cfg_cover) > 0.01:
            r.error(f"Cover duration mismatch: S-block={cover_dur}s, config={cfg_cover}s")
        else:
            r.ok(f"Cover duration: {cover_dur}s")
    else:
        cover_match = re.search(r'data-cover-duration="(\d+(?:\.\d+)?)"', content)
        if cover_match:
            cover_dur = float(cover_match.group(1))
            cfg_cover = cfg.get('cover_duration', 0)
            if cfg_cover and abs(cover_dur - cfg_cover) > 0.01:
                r.error(f"Cover duration mismatch: HTML={cover_dur}, config={cfg_cover}")
            else:
                r.ok(f"Cover duration: {cover_dur}s")


def check_bak_consistency(html_path: Path, r: PreflightResult):
    """Verify .bak backup file exists and is structurally valid."""
    print("\n[6/12] Backup File Consistency")

    bak_path = html_path.with_name('index.html.bak')
    # rule: html_backup_pair
    if not uv.check_path_exists(bak_path).ok:
        r.warn("No index.html.bak found — adjust_timeline.py requires this backup")
        return

    bak_content = bak_path.read_text(encoding='utf-8')
    html_content = html_path.read_text(encoding='utf-8')

    # Check .bak has data-duration
    bak_dur_match = re.search(r'data-duration="(\d+(?:\.\d+)?)"', bak_content)
    if bak_dur_match:
        r.ok(f"Backup data-duration = {bak_dur_match.group(1)}s")
    else:
        r.error("Backup missing data-duration attribute")

    # Check .bak has GSAP script
    if '<script>' in bak_content and 'gsap.timeline' in bak_content:
        r.ok("Backup contains GSAP timeline")
    else:
        r.error("Backup missing GSAP timeline script")

    # Check .bak has same number of scenes
    bak_scenes = len(re.findall(r'id="scene\d+"', bak_content))
    html_scenes = len(re.findall(r'id="scene\d+"', html_content))
    if bak_scenes != html_scenes:
        r.warn(f"Scene count differs: backup={bak_scenes}, current={html_scenes}")
    else:
        r.ok(f"Scene count consistent: {html_scenes} scenes")

    # Check .bak has same images
    bak_imgs = set(re.findall(r'src="([^"]+\.(jpg|png))"', bak_content))
    html_imgs = set(re.findall(r'src="([^"]+\.(jpg|png))"', html_content))
    bak_img_names = {name for name, _ in bak_imgs}
    html_img_names = {name for name, _ in html_imgs}

    if bak_img_names != html_img_names:
        only_bak = bak_img_names - html_img_names
        only_html = html_img_names - bak_img_names
        if only_bak:
            r.warn(f"Images only in backup: {only_bak}")
        if only_html:
            r.warn(f"Images only in current: {only_html}")
    else:
        r.ok(f"Image references consistent: {len(html_img_names)} images")


def _scene_hidden_state(content: str, attrs: str, scene_id) -> tuple:
    """解析场景初始隐藏状态：(inline opacity:0, CSS opacity:0, CSS visibility:hidden)。"""
    css_match = re.search(rf'#scene{scene_id}\s*{{([^}}]*)}}', content)
    inline_opacity_zero = bool(re.search(r'opacity\s*:\s*0(?![.\d])', attrs))
    css_opacity_zero = False
    css_visibility_hidden = False
    if css_match:
        css = css_match.group(1)
        css_opacity_zero = bool(re.search(r'opacity\s*:\s*0(?![.\d])', css))
        css_visibility_hidden = bool(re.search(r'visibility\s*:\s*hidden', css))
    return inline_opacity_zero, css_opacity_zero, css_visibility_hidden


def _cue_unconsumed_keys(html_text: str):
    """CUE-MAP 键中"声明了但没有消费迹象"的部分 → (keys, has_wrapper, has_map)。

    这是**只报不拦**的观测面（2026-10-21 审计批），不是门禁。存在理由：
    `data-cue-at` 能证明"键算出来了"，不能证明"画面真的读了它"——repo-mesh 的
    `s1:治理件为零` 写了 7 个键、脚本只引用 6 个，该 cue 跨三次交付都是死声明，
    而预检/终检/审计全绿。这类缺陷只能靠人读脚本才发现。

    取数口径刻意取宽，宁漏不误报：
      · **包装消费按结构判，不按函数名判**：CUE-MAP 变量被**非字面量**下标读取
        （`C[key]`／`C[s+':'+w]`）即说明键在运行期拼接，静态无法逐键判定——
        有包装就不再逐键报。旧实现钉死 `cue(`／`cueGlow(` 两个名字，于是
        某交付片的 `cueHi(sel,key,…)`（内部 `C[key]`）认不出来，
        42 个**活声明**被报成死声明并建议"删除声明比留着更清楚"——照做即删掉
        正在生效的词级 cue。名字是开放集合，结构不是（2026-11-11 复盘批）。
      · 变量名从块内 `var X = {` 取，不硬编码 `C`（写入侧单源在 `cue_resolve`）。
      · 没有 CUE-MAP 块（首次项目，timeline 尚未写入）时无从判定，返回空。
    """
    m = re.search(r'CUE-MAP-START([\s\S]*?)CUE-MAP-END', html_text)
    if not m:
        return [], False, False
    block = m.group(1)
    keys = re.findall(r'"([^"]+)"\s*:', block)
    vm = re.search(r'(?:var|let|const)\s+([A-Za-z_$][\w$]*)\s*=\s*\{', block)
    esc = re.escape(vm.group(1) if vm else 'C')
    has_wrapper = bool(re.search(r'\b' + esc + r'\[\s*(?![\'"])', html_text))
    if has_wrapper:
        return [], True, True
    literal = set(re.findall(esc + r'\[\s*["\']([^"\']+)["\']\s*\]', html_text))
    return [k for k in keys if k not in literal], False, True


def check_cue_declarations(html_path: Path, cfg: dict, r: PreflightResult):
    """[Cue] 词级 cue 声明的结构校验（2026-10-12 词级 cue 批）。

    这条**不是观感门禁**，是接线正确性判据：声明的词若不在该场旁白的发音字符流里，
    对应元素永远不会亮——"少一个动画"在成片上只能靠人眼事后发现，属渲染前必须拦下的
    形态（与 `bgm_source`／`narration_source` 的"指针找不到即报错、禁止静默回退"同判据）。

    本函数只裁预检面能裁的那一半：声明有无归属、词是否出现在**该场旁白**里，
    以及 CUE-MAP 是否会被后续脚本或条件块中的全局初始化清空。绝对时刻要等 ASR 字符流存在才能算，
    归 timeline 步的 `cue_resolve.resolve_and_apply` 裁定；元素揭示与 CUE 的运行时先后
    归预览期 `cue_reveal_sync` 裁定（同一链、同一扫描函数）。

    fail-closed 三向：旁白面整体读不回 / 该场无旁白文本 / 词不在旁白里，一律 ERROR。
    方向按 brief §2.3 记为偏离原案（原案写 UNTESTED）：预检是渲染前的阻断位点，
    "无从核对"若降为 WARN，即等于把"接线断了"读成"接线没问题"，与本仓
    A04 四态在阻断位点的用法（`visual_boundary_check` 未测即退出码 2）一致。
    """
    print("\n[0b] Word-level cue declarations (data-cue-at)")

    try:
        import cue_resolve as _cr
    except ImportError as _e:            # 取数身拿不到即点名，不得静默跳过本校验
        r.error(f"cue 声明校验未执行：cue_resolve 模块取不回（{_e}）",
                check_id="cue_declaration")
        return

    if not html_path.exists():
        r.warn(f"HTML 缺失（{html_path}），cue 声明面无从扫描——本项未执行",
               check_id="cue_declaration")
        return

    html_content = html_path.read_text(encoding='utf-8')
    decls = _cr.scan_cue_declarations(html_content)
    if not decls:
        # 无声明是合法常态（本项目不走词级动画），记 OK 留正证据而非"无记录"
        r.ok("无词级 cue 声明（0 条）", check_id="cue_declaration")
        return

    overwrite_problems = _cr.find_cue_map_overwrites(html_content)
    for problem in overwrite_problems:
        r.error(problem, check_id="cue_declaration")
    if overwrite_problems:
        return

    # 旁白面：narration_source 已由 check_json_config 解析进 cfg['scenes']（单一权威源），
    # 此处只读该已解析面，不再自行解析指针——两处解析即两套口径。
    nar_by_scene = {}
    for s in (cfg or {}).get("scenes") or []:
        if not isinstance(s, dict):
            continue
        key = _cr.normalize_scene_id(s.get("scene_id"))
        if not key:
            continue
        text = s.get("narration") or ""
        nar_by_scene[key] = "".join(text) if isinstance(text, list) else str(text)

    if not nar_by_scene:
        r.error(f"{len(decls)} 条 cue 声明在位，但旁白面（config／narration_source 的 scenes）"
                "读不回，词能否定位无从核对——属取数断链，不得按『没有缺陷』放行",
                check_id="cue_declaration")
        return

    problems = 0
    for d in decls:
        if d["scene_id"] is None:
            r.error(_cr.format_declaration_error(d), check_id="cue_declaration")
            problems += 1
            continue
        action = d.get("action")
        if action not in (None, "") and action not in _cr.CUE_ACTIONS:
            r.error(f"场景 {d['scene_id']} 的 cue 声明「{d['cue']}」的 data-cue-action"
                    f"「{action}」不在支持集合 {list(_cr.CUE_ACTIONS)}",
                    check_id="cue_declaration")
            problems += 1
            continue
        cue_norm = _cr.normalize(d["cue"])
        if not cue_norm:
            r.error(f"场景 {d['scene_id']} 的 cue 声明「{d['cue']}」归一化后没有发音字符，"
                    "无从在任何字符流里定位", check_id="cue_declaration")
            problems += 1
            continue
        match_phrase = d.get("match")
        if match_phrase is not None and not _cr.normalize(match_phrase):
            r.error(f"场景 {d['scene_id']} 的 cue 声明「{d['cue']}」的 data-cue-match"
                    " 归一化后没有发音字符，无从在任何字符流里定位",
                    check_id="cue_declaration")
            problems += 1
            continue
        match_norm = (_cr.normalize(match_phrase) if match_phrase is not None else cue_norm)
        nar_norm = _cr.normalize(nar_by_scene.get(_cr.normalize_scene_id(d["scene_id"]), ""))
        if not nar_norm:
            r.error(f"场景 {d['scene_id']} 声明了 cue「{d['cue']}」，但该场在旁白源里没有文本"
                    "（cover 场本就无旁白），词无从定位", check_id="cue_declaration")
            problems += 1
            continue
        if match_norm not in nar_norm:
            shown = (f"匹配片段「{match_phrase}」" if match_phrase is not None
                     and match_phrase != d["cue"] else "")
            r.error(f"场景 {d['scene_id']} 的 cue 声明「{d['cue']}」{shown}不在该场旁白里——"
                    "这条 cue 永远不会亮（改成旁白中的实际词，或删除该声明；注意旁白按规范用"
                    "阿拉伯数字，「三大支柱」对不上「3 大支柱」）", check_id="cue_declaration")
            problems += 1

    if problems == 0:
        r.ok(f"cue 声明全部可定位：{len(decls)} 条", check_id="cue_declaration")
        # 消费面只报不拦（2026-10-21 审计批）：声明可定位 ≠ 画面读了它。
        # 读不到 CUE-MAP（首次项目）时不报——timeline 尚未写入，无从判定。
        try:
            _unconsumed, _wrapper, _has_map = _cue_unconsumed_keys(html_content)
        except OSError:
            _unconsumed, _wrapper, _has_map = [], False, False
        if _has_map and not _wrapper and _unconsumed:
            r.warn(f"cue 消费面：CUE-MAP 有 {len(_unconsumed)} 个键在脚本里没有字面引用"
                   f"（也没有按变量下标读该 map 的包装函数）-> "
                   + ", ".join(_unconsumed[:6])
                   + ("…" if len(_unconsumed) > 6 else "")
                   + "。只报不拦；若该 cue 本就不需要动画，删除声明比留着更清楚",
                   check_id="cue_declaration")


def check_scene_contracts(html_path: Path, r: PreflightResult):
    """[Contract] Validate structural declarations on scene divs.

    Scene contract mechanism: each scene div declares its structural properties
    via data-* attributes. This check verifies declarations match reality, replacing
    fragile regex guessing with deterministic declaration validation.

    Contract attributes:
      data-scene-entry="cover|gsap|static"  — how this scene becomes visible
      data-scene-entry-at="SECONDS"         — GSAP timeline position (gsap only)
      data-scene-subtitle-safe="true|false"  — whether scene has subtitle-safe zone
      data-scene-assets="file1.png,file2.png" — image assets referenced in scene

    Scenes WITHOUT contract attributes are skipped (legacy fallback to regex checks).
    """
    print("\n[0] Scene Contract Validation")

    if not html_path.exists():
        r.warn("HTML file not found — skipping contract check")
        return

    content = html_path.read_text(encoding='utf-8')

    # Extract GSAP script block for verification
    script_match = re.search(r'<script>(.*?)</script>', content, re.DOTALL)
    script = script_match.group(1) if script_match else ""

    # Find all scene divs with their full opening tag
    # Match: <div id="sceneN" class="scene" ...>  (may have data-* attrs)
    scene_pattern = re.compile(
        r'<div\s+id="(scene(\d+))"\s+class="scene"([^>]*)>',
        re.DOTALL
    )
    scenes = scene_pattern.findall(content)
    if not scenes:
        # Try alternate pattern: id before class or style
        scene_pattern2 = re.compile(
            r'<div\s+id="(scene(\d+))"([^>]*)class="scene"',
            re.DOTALL
        )
        scenes = scene_pattern2.findall(content)

    if not scenes:
        r.warn("No scene divs found — cannot validate contracts")
        return

    contracted = []   # scenes with contract attributes
    legacy = []       # scenes without contracts

    for full_id, num_str, attrs in scenes:
        scene_id = int(num_str)
        sel = f"#scene{scene_id}"

        # Check if this scene has any data-scene-* attribute
        has_contract = bool(re.search(r'data-scene-', attrs))
        if not has_contract:
            legacy.append(scene_id)
            continue

        contracted.append(scene_id)

        # --- Validate data-scene-entry ---
        entry_match = re.search(r'data-scene-entry="([^"]*)"', attrs)
        if entry_match:
            entry_type = entry_match.group(1).strip()

            if entry_type == "cover":
                # Cover must be scene0, visible by default
                if scene_id != 0:
                    r.error(
                        f"Scene {scene_id}: contract says entry='cover' but only scene0 can be cover",
                        check_id="scene_contract"
                    )
                # Verify GSAP has a fade-out for cover
                if not re.search(
                    rf'tl\.to\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*opacity\s*:\s*0',
                    script
                ):
                    r.warn(
                        f"Scene {scene_id}: contract says entry='cover' but no GSAP fade-out found"
                    )

            elif entry_type == "gsap":
                # GSAP entry: must start hidden and have GSAP make it visible
                # Check CSS or inline style for opacity:0 or visibility:hidden
                inline_opacity_zero, css_opacity_zero, css_visibility_hidden = \
                    _scene_hidden_state(content, attrs, scene_id)

                starts_hidden = inline_opacity_zero or css_opacity_zero or css_visibility_hidden
                if not starts_hidden:
                    r.error(
                        f"Scene {scene_id}: contract says entry='gsap' but scene does NOT start hidden "
                        f"(no opacity:0 or visibility:hidden found)",
                        check_id="scene_contract"
                    )

                # Check GSAP makes it visible (opacity or visibility)
                gsap_visible = False

                # Opacity-based entrance patterns (4 patterns matching visibility check)
                gsap_patterns = [
                    rf'tl\.to\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                    rf'tl\.fromTo\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                    rf'tl\.fromTo\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*opacity\s*:\s*0[^,]*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                    rf'tl\.set\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                ]
                for pat in gsap_patterns:
                    if re.search(pat, script):
                        gsap_visible = True
                        break

                # Visibility-based entrance patterns (if opacity patterns not found)
                if not gsap_visible:
                    vis_patterns = [
                        rf'tl\.to\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*visibility\s*:\s*["\']visible["\']',
                        rf'tl\.set\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*visibility\s*:\s*["\']visible["\']',
                        rf'tl\.fromTo\s*\(\s*["\']{re.escape(sel)}["\']\s*,\s*{{[^}}]*}}\s*,\s*{{[^}}]*visibility\s*:\s*["\']visible["\']',
                    ]
                    for pat in vis_patterns:
                        if re.search(pat, script):
                            gsap_visible = True
                            break

                if not gsap_visible:
                    r.error(
                        f"Scene {scene_id}: contract says entry='gsap' but no GSAP animation "
                        f"sets opacity > 0 or visibility: visible",
                        check_id="scene_contract"
                    )

                # Validate entry-at timing if declared
                entry_at_match = re.search(r'data-scene-entry-at="([^"]*)"', attrs)
                if entry_at_match and gsap_visible:
                    declared_time = float(entry_at_match.group(1))
                    # Find actual GSAP time position for this scene's opacity animation
                    time_match = re.search(
                        rf'tl\.(?:to|fromTo|set)\s*\(\s*["\']{re.escape(sel)}["\'][^)]*,\s*([\d.]+)\s*\)',
                        script
                    )
                    if time_match:
                        actual_time = float(time_match.group(1))
                        if abs(declared_time - actual_time) > 0.5:
                            r.error(
                                f"Scene {scene_id}: contract says entry-at='{declared_time}s' "
                                f"but GSAP timeline position is {actual_time}s (delta > 0.5s)",
                                check_id="scene_contract"
                            )

            elif entry_type == "static":
                # Static: should be visible by default (no opacity:0, no visibility:hidden)
                inline_opacity_zero, css_opacity_zero, css_visibility_hidden = \
                    _scene_hidden_state(content, attrs, scene_id)
                if inline_opacity_zero or css_opacity_zero:
                    r.error(
                        f"Scene {scene_id}: contract says entry='static' but scene has opacity:0",
                        check_id="scene_contract"
                    )
                if css_visibility_hidden:
                    r.error(
                        f"Scene {scene_id}: contract says entry='static' but scene has visibility:hidden",
                        check_id="scene_contract"
                    )

            else:
                r.warn(
                    f"Scene {scene_id}: unknown entry type '{entry_type}' "
                    f"(expected: cover|gsap|static)"
                )

        # --- Validate data-scene-subtitle-safe ---
        safe_match = re.search(r'data-scene-subtitle-safe="([^"]*)"', attrs)
        if safe_match:
            declared_safe = safe_match.group(1).strip().lower() == "true"
            # Check if subtitle-safe div actually exists inside this scene
            # Find scene content between this scene div and the next scene div
            scene_start = content.find(f'<div id="scene{scene_id}"')
            next_scene = content.find('<div id="scene', scene_start + 1)
            if next_scene == -1:
                next_scene = len(content)
            scene_html = content[scene_start:next_scene]

            has_safe_div = 'class="subtitle-safe"' in scene_html or 'subtitle-safe' in scene_html
            if declared_safe and not has_safe_div:
                r.error(
                    f"Scene {scene_id}: contract says subtitle-safe='true' "
                    f"but no .subtitle-safe div found in scene HTML",
                    check_id="scene_contract"
                )
            elif not declared_safe and has_safe_div:
                r.warn(
                    f"Scene {scene_id}: has .subtitle-safe div but contract says "
                    f"subtitle-safe='false' — update contract declaration"
                )

        # --- Validate data-scene-assets ---
        assets_match = re.search(r'data-scene-assets="([^"]*)"', attrs)
        if assets_match:
            assets_str = assets_match.group(1).strip()
            if assets_str:
                declared_assets = [a.strip() for a in assets_str.split(',') if a.strip()]
                for asset in declared_assets:
                    # Find scene HTML and check if the asset is referenced
                    scene_start = content.find(f'<div id="scene{scene_id}"')
                    next_scene = content.find('<div id="scene', scene_start + 1)
                    if next_scene == -1:
                        next_scene = len(content)
                    scene_html = content[scene_start:next_scene]

                    if asset not in scene_html:
                        r.warn(
                            f"Scene {scene_id}: contract declares asset '{asset}' "
                            f"but it is not referenced in scene HTML"
                        )

    # Summary
    if contracted:
        r.ok(f"Contract validation: {len(contracted)} scene(s) validated via declarations")
    if legacy:
        r.warn(
            f"{len(legacy)} scene(s) without contract attributes "
            f"(scene {', '.join(str(s) for s in legacy)}) — "
            f"falling back to regex guessing. Add data-scene-* attributes to eliminate guesswork."
        )
    if not contracted and not legacy:
        r.warn("No scenes found for contract validation")


def check_scene_visibility(html_path: Path, r: PreflightResult):
    """CRITICAL: Verify every scene becomes visible during the timeline.

    This catches the most devastating class of bugs: scenes with CSS opacity:0
    that never receive a GSAP animation to make them visible. Without this
    check, preflight passes but the rendered video is all black.

    Checks:
    - Each scene with CSS opacity:0 must have a GSAP animation setting opacity > 0
    - Each scene with CSS visibility:hidden must have a GSAP animation setting visibility:visible
    - Scene 0 (cover) should be visible by default
    """
    print("\n[7/12] Scene Visibility (Black Frame Prevention)")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}")
        return

    content = html_path.read_text(encoding='utf-8')

    # Extract the GSAP script block
    script_match = re.search(r'<script>(.*?)</script>', content, re.DOTALL)
    if not script_match:
        r.warn("No <script> block — cannot verify scene visibility")
        return
    script = script_match.group(1)

    # Find all scene IDs in HTML and identify contracted scenes
    scene_ids = sorted(set(int(m) for m in re.findall(r'id="scene(\d+)"', content)))
    contracted_ids = set()
    for sid in scene_ids:
        # Check if this scene div has data-scene-* attributes (already validated by contract check)
        scene_tag_match = re.search(rf'<div\s+id="scene{sid}"[^>]*data-scene-', content)
        if not scene_tag_match:
            scene_tag_match = re.search(rf'<div\s+id="scene{sid}"[^>]*class="scene"[^>]*data-scene-', content)
        if scene_tag_match:
            contracted_ids.add(sid)

    if contracted_ids:
        legacy_ids = [s for s in scene_ids if s not in contracted_ids]
        if not legacy_ids:
            # 措辞纪律（2026-10-13）：本条对契约型场景**没有做任何裁定**，不得写成
            # "validated via contracts"——契约检查只核属性在位，不核揭示路径。
            # 真实裁定位点是 check_element_reveal（元素级，含场景根）。
            r.ok(f"All {len(scene_ids)} scenes are contract-type — this regex check "
                 f"does not adjudicate them; element-level reveal coverage is decided "
                 f"by check_element_reveal")
            return
        # Some contracted, some legacy — only check legacy scenes below
        scene_ids = legacy_ids
    if not scene_ids:
        r.warn("No scene IDs found in HTML")
        return

    invisible_scenes = []
    visible_scenes = []

    for scene_id in scene_ids:
        sel = f"#scene{scene_id}"

        # Check CSS initial state
        css_match = re.search(rf'#scene{scene_id}\s*{{([^}}]*)}}', content)
        css_opacity_zero = False
        css_visibility_hidden = False
        if css_match:
            css = css_match.group(1)
            if re.search(r'opacity\s*:\s*0(?![.\d])', css):
                css_opacity_zero = True
            if re.search(r'visibility\s*:\s*hidden', css):
                css_visibility_hidden = True

        # Scene 0 (cover) should NOT have opacity:0
        if scene_id == 0 and css_opacity_zero:
            r.error("Scene 0 (cover) has opacity:0 — cover must be visible by default")
            continue

        if not css_opacity_zero and not css_visibility_hidden:
            visible_scenes.append(scene_id)
            continue

        # Scene starts invisible — check if GSAP makes it visible
        gsap_makes_visible = False

        if css_opacity_zero:
            # Look for tl.to("#sceneN", { ... opacity: 1 ... }, TIME)
            # or tl.fromTo("#sceneN", {...}, { ... opacity: 1 ... }, TIME)
            # or tl.set("#sceneN", { ... opacity: 1 ... })
            patterns = [
                rf'tl\.to\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                rf'tl\.fromTo\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                rf'tl\.fromTo\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*}}\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
                rf'tl\.set\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*opacity\s*:\s*([1-9]\d*\.?\d*|0\.\d+)',
            ]
            for pat in patterns:
                if re.search(pat, script):
                    gsap_makes_visible = True
                    break

        if css_visibility_hidden and not gsap_makes_visible:
            # Look for visibility: "visible" in GSAP
            vis_patterns = [
                rf'tl\.to\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*visibility\s*:\s*["\']visible["\']',
                rf'tl\.set\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*visibility\s*:\s*["\']visible["\']',
                rf'tl\.fromTo\s*\(\s*["\']#{re.escape(sel[1:])}["\']\s*,\s*{{[^}}]*}}\s*,\s*{{[^}}]*visibility\s*:\s*["\']visible["\']',
            ]
            for pat in vis_patterns:
                if re.search(pat, script):
                    gsap_makes_visible = True
                    break

        if gsap_makes_visible:
            visible_scenes.append(scene_id)
        else:
            invisible_scenes.append(scene_id)

    if invisible_scenes:
        for sid in invisible_scenes:
            r.error(
                f"Scene {sid} has CSS opacity:0 but NO GSAP animation to make it visible — "
                f"this scene will be BLACK in the rendered video",
                check_id="scene_visibility"
            )
    else:
        r.ok(f"All {len(scene_ids)} scenes verified visible (CSS opacity:0 matched by GSAP entrance)")

    if visible_scenes and not invisible_scenes:
        r.ok(f"Scene visibility: {len(visible_scenes)} scenes have visible initial state or GSAP entrance")


def _gsap_stmt_block(text, brace_at):
    """返回从 brace_at 起的 `{...}` 内部文本；括号不配平返回 None（该语句不采信）。"""
    depth = 0
    i = brace_at
    n = len(text)
    while i < n:
        ch = text[i]
        if ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                return text[brace_at + 1:i]
        elif ch in "\"'":
            quote = ch
            i += 1
            while i < n and text[i] != quote:
                i += 1
        i += 1
    return None


_GSAP_STMT_RE = re.compile(
    r"\b[A-Za-z_$][\w$.]*\.(fromTo|from|to|set)\(\s*(['\"])([^'\"]+)\2\s*,")


def _gsap_reveal_index(scripts):
    """按**语句**给选择器分箱，返回 (揭示选择器, from 选择器, 已归类选择器)。

    存在理由：check_element_reveal 的取数面按设计取宽（凡像选择器的字符串字面量全纳入），
    宽取数只能否证"没有任何揭示"，不能确证"这条 tween 会揭示"。形态③问的恰是后者
    ——命中的那条 tween 到底能不能把元素抬起来——所以必须把取数面收窄到语句级。
    收窄带来的假阳风险由第三条返回值兜住：宽取数里**归不进任何语句**的选择器（自定义
    转场封装、forEach 回调、动态拼接）对相应元素投否决票，宁漏判不错杀。

    揭示判据：to/set 的 vars、fromTo 的**第二个** vars 里出现 opacity 非零或 clearProps。
    from 恒不列入揭示——它的终值就是元素自然值，CSS 写 0 即停在 0。

    第三条返回值是**出现次数** Counter 而非集合：同一枚选择器字面量可以既出现在 `tl.from`
    里、又出现在本函数认不出的封装调用里（用例92 O8 夹具即此形态）。按集合比会把后一次
    引用抹掉，"这条引用我归不进语句"的否决票当场丢失，判据就从"宁漏判不错杀"翻成错杀。
    vars 块解析不出来（括号不配平）同样**不计数**——解析失败等于这条语句我没读懂，
    读懂的部分才配得上"已归类"。
    """
    reveal, froms, stmt_counts = set(), set(), {}
    for m in _GSAP_STMT_RE.finditer(scripts):
        kind, sel = m.group(1), m.group(3)
        brace = scripts.find("{", m.end())
        if brace < 0:
            continue
        first = _gsap_stmt_block(scripts, brace)
        if first is None:
            continue
        stmt_counts[sel] = stmt_counts.get(sel, 0) + 1
        if kind == "fromTo":
            second_at = scripts.find("{", brace + len(first) + 2)
            second = _gsap_stmt_block(scripts, second_at) if second_at >= 0 else None
            if second is None:
                continue
            body = second
        elif kind == "from":
            froms.add(sel)
            continue
        else:
            body = first
        if (re.search(r"opacity\s*:\s*(?:[1-9]|0\.\d)", body)
                or re.search(r"visibility\s*:\s*visible", body)
                or "clearProps" in body):
            reveal.add(sel)
    return reveal, froms, stmt_counts


def _collect_hidden_selectors(styles_text):
    """从 `<style>` 文本取**初始隐藏**与**已设回可见**的选择器集合（单源）。

    抽出来的理由：check 7b（元素未揭示）与 check 7j（元素提前在场）问的是同一件事
    的两面——"这个元素在 CSS 里是不是 0"。两处各写一份正则即两份真相，改一面
    忘另一面就会让两条判据对同一份 HTML 给出矛盾前提（本仓 A06/单源收敛同族）。

    返回 `(hidden_classes, hidden_ids, restored_ids)`。
    """
    styles = re.sub(r'/\*.*?\*/', '', styles_text, flags=re.DOTALL)  # 注释里的 { } 会让规则切分错位
    hidden_classes, hidden_ids, restored_ids = set(), set(), set()
    for sel_list, body in re.findall(r'([^{}]+)\{([^{}]*)\}', styles):
        hidden = (re.search(r'opacity\s*:\s*0(?![.\d])', body)
                  or re.search(r'visibility\s*:\s*hidden', body))
        shown = (re.search(r'opacity\s*:\s*(?:[1-9]|0\.\d)', body)
                 or re.search(r'visibility\s*:\s*visible', body))
        for one in (s.strip() for s in sel_list.split(',')):
            m = re.fullmatch(r'\.([A-Za-z_][\w-]*)', one)
            if m:
                if hidden:
                    hidden_classes.add(m.group(1))
                continue
            m = re.fullmatch(r'#([A-Za-z_][\w-]*)', one)
            if not m:
                continue
            if hidden:
                hidden_ids.add(m.group(1))
            elif shown:
                restored_ids.add(m.group(1))
    return hidden_classes, hidden_ids, restored_ids


def _js_function_bodies(script_text):
    """扫出 `function NAME(a, b…){ … }` 的 (name, 形参列表, 函数体, 体起点, 体终点)。

    后两个是**偏移**：调用方要靠它们判断"某条 `fromTo(sel, …)` 位于哪个函数体内"，
    从而区分"这个变量目标已被某个带字面调用点的封装覆盖"与"没人解析得到它"。
    只按**花括号配平**取体，不解析 JS：本判据要问的是"体里有没有一条 fromTo 把它的
    第一个形参当目标、且 from 段把 opacity 抬到非零"，那是字面结构问题。配平失败
    （体被注释里的孤立花括号打断）时该函数**不返回**＝该条腿对这份 HTML 取不到数，
    由调用方计入 `unresolved` 点名，不得当成"没有这种写法"。
    """
    out = []
    for m in re.finditer(r'function\s+([A-Za-z_$][\w$]*)\s*\(([^)]*)\)\s*\{', script_text):
        i, depth, end = m.end(), 1, None
        while i < len(script_text):
            ch = script_text[i]
            if ch == '{':
                depth += 1
            elif ch == '}':
                depth -= 1
                if depth == 0:
                    end = i
                    break
            i += 1
        if end is None:
            continue
        params = [p.strip() for p in m.group(2).split(',') if p.strip()]
        out.append((m.group(1), params, script_text[m.end():end], m.end(), end))
    return out


def check_layout_geometry(html_path: Path, r: PreflightResult):
    """check 7j：抬起态与覆盖盒的两条零渲染几何判据（2026-11-22 使用者逐场裁定换来）。

    存在理由：使用者看片点名的四处里，有两条是**静态可判**的，而此前没有任何机算腿
    覆盖，预览四判据（安全区／文字塌陷／柱溢出／密度）与三把尺全部看不见它们：

      **腿 A「提前在场」**——给 CSS 里已声明初始隐藏（`opacity:0`）的元素写
      `tl.fromTo(el, {opacity:1}, …)` 当"保持呼吸"。GSAP `fromTo` 的 from 段受
      `immediateRender` 默认值支配，在**建表时刻**即写入行内样式，于是该元素从第 0 帧
      就在场；若同元素另有揭示腿，其位移仍停在 from 值而透明度已被抬起＝半入场态。
      实测某支项目 s5 的"定期扫"卡因此在旁白还没走到该段时就出现在画面右侧，
      使用者判为"破坏内容出现次序的优先级而显得突兀"。
      与 7b 形态③ 是**镜像**：那条问"该在的没在"，本条问"不该在的提前在"。
      与 7g 的分工：7g 只裁**场景根** fromTo，元素级不在其判据对象内。

      **腿 B「覆盖盒外扩」**——`position:absolute` 且 `left` 与 `right` **同为负值**
      的装饰/高亮盒，必然向父盒两侧各侵占若干像素。实测某支项目 `.kw-chip`
      （left/right:-6px）左沿压进相邻词末字 6px、右沿越过本盒压住句号，
      使用者判为"突出关键词后与相邻文字重叠"。合法写法是**由自身 padding 让出呼吸位**，
      不是把盒推出去。

    取数面必须含**辅助函数**：真实缺陷形态是 `breathe("#s5-sweep", …)` 调一个体内写
    `tl.fromTo(sel,{opacity:1},…)` 的封装——只扫字面 `tl.fromTo("…")` 会**一个对象都取不到**
    （A06 同族：判据在位而取数面没有该形态的对象）。故本条同时解析
    `function NAME(sel, …)` 体，再把 `NAME("字面选择器", …)` 的调用点纳入。

    边界（不得读宽）：
      - 只看 from 段的 opacity 非零；`to`/`fromTo` 的 to 段把 opacity 抬到 1 是合法揭示，不入判。
      - 元素若被某条 CSS 规则设回可见（`_collect_hidden_selectors` 的 restored 面），不判。
      - 选择器解析不到 DOM 元素、辅助函数体配平失败、或 `fromTo` 首参是变量
        （`tl.fromTo(el, …)`／封装形参且无字面调用点）→ 分别计入 `unresolved` 与
        `unreachable_targets`，两者合成**覆盖面自报行**（`r.info`，不计 WARN、不阻断），
        且此时**不印**"无缺陷"通过行。口径由来自全仓普查：83 份里 **33 份**含变量目标
        （合计 152 处，多为 `forEach(el => tl.fromTo(el, …))` 这类结构上无法静态归因的写法）。
        记成 WARN 会让四成项目白报一行、信号疲劳淹没真病灶；但从输出面删掉它就是把
        "我没对象"读成"已核对"（A06 同族）——故降档为 INFO 而**不撤**。
      - 本条不判两两盒相交（那需要布局引擎），运行时几何自检的落点是
        `instant_preview` 的取数腿，属另一批。

    **定档＝WARN 不阻断（2026-11-22 落地前全仓普查现读，83 份 index.html）**：
      元素级提前在场 **1** 处（`vertical-style-pilot` 的 `#stars`，类 `.stars`）、
      覆盖盒外扩 **1** 处（一支高隔声隔墙项目的 `.kw-chip`）。两处都在
      **已交付/已验收**项目上，按 7g/7i 同一条纪律（严格判据须 0 命中才升 ERROR），
      有错杀对象即定 WARN。
      普查首读曾报 **64 处**——那是本函数自己的取数面缺陷：场景根排除只认
      `data-scene-id`，而手写 HTML 常只有 `id="sceneN"`，于是 12 支项目的**场景根揭示**
      被整片计入（场景根归 7g，且 `fromTo('#sceneN',{opacity:1}…)` 在那里是合法写法）。
      补 `id="sceneN"` 回落口径后同一普查降到上述 2 处。
      **升为 ERROR 的翻转前置（唯一一条）**：这 2 处经使用者逐条裁定"确为缺陷且
      修法不牵连其它场"；届时须同时回答四态给法与会错杀哪些既有交付。
    """
    print("\n[7j/14] Layout Geometry (early presence via from-state / absolute box overhang)")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="layout_geometry")
        return

    content = html_path.read_text(encoding='utf-8')
    styles_raw = "".join(re.findall(r'<style[^>]*>(.*?)</style>', content, re.DOTALL))
    scripts = "".join(re.findall(r'<script[^>]*>(.*?)</script>', content, re.DOTALL))
    hidden_classes, hidden_ids, restored_ids = _collect_hidden_selectors(styles_raw)

    counts = {"hidden_selectors": len(hidden_classes) + len(hidden_ids),
              "early_present": 0, "overhang_rules": 0, "unresolved": 0,
              "from_to_literals": 0, "from_to_via_helper": 0, "helpers": 0}

    # ── 腿 B：absolute 且左右同为负值 ──
    overhang = []
    for sel_list, body in re.findall(r'([^{}]+)\{([^{}]*)\}',
                                     re.sub(r'/\*.*?\*/', '', styles_raw, flags=re.DOTALL)):
        compact = body.replace(' ', '').replace('\n', '')
        if 'position:absolute' not in compact:
            continue
        if re.search(r'left\s*:\s*-', body) and re.search(r'right\s*:\s*-', body):
            overhang.append(" / ".join(s.strip() for s in sel_list.split(',')))
    counts["overhang_rules"] = len(overhang)
    for sel in overhang:
        r.warn(f"覆盖盒向父盒两侧外扩：`{sel}` 同时声明负值 left 与 right —— "
                f"它侵占的是**相邻内容**的像素（实测某支项目 .kw-chip 左沿压进相邻词末字 6px）。"
                f"呼吸位应由该元素自身 padding 让出，芯片收在盒内",
                check_id="layout_geometry")

    # ── 腿 A：from 段把 opacity 抬到非零的目标 ──
    def _from_visible(block):
        return bool(re.search(r'opacity\s*:\s*(?:0\.\d*[1-9]|[1-9](?:\.\d*)?)', block))

    # 元素树：把选择器末段解析成**真实元素**再问它是否初始隐藏。
    # 只按 CSS 选择器字面比对会整条落空——本仓的隐藏声明几乎都写在**类**上
    # （`.rv{opacity:0}`），而 GSAP 目标写的是 **id**（`#s5-sweep`）。首版即此误：
    # 在缺陷件字节上 early_present 恒 0，摘掉判据也不红＝取数面没有对象（A06 同族）。
    from html.parser import HTMLParser

    class _Coll(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.by_id = {}
            self.scene_roots = set()

        def handle_starttag(self, tag, attrs):
            d = dict(attrs or [])
            cls = set((d.get("class") or "").split())
            if d.get("id"):
                self.by_id[d["id"]] = cls
                # 场景根两形制都要认（与 transition_overlap_census 同口径）：
                # `data-scene-id` 权威，手写 HTML 常只有 `id="sceneN"`。首版只认前者，
                # 于是普查 83 份里 64 处命中**几乎全是场景根**——本条要裁的是元素级，
                # 场景根的 from 段遮挡归 7g，重复置位会把合法揭示写法判成缺陷。
                if d.get("data-scene-id") or re.fullmatch(r'scene\d+', d["id"]):
                    self.scene_roots.add(d["id"])

    coll = _Coll()
    coll.feed(content)

    def _hidden_hit(sel):
        """选择器**末段**解析到真实元素后，该元素是否处于 CSS 初始隐藏态。"""
        last = sel.split()[-1] if sel.split() else ""
        m = re.match(r'#([A-Za-z_][\w-]*)', last)
        if m:
            name = m.group(1)
            if name in coll.scene_roots:
                return None                      # 场景根由 7g 裁，本条不重复置位
            if name in restored_ids:
                return None
            if name in hidden_ids:
                return f"#{name}"
            hit = coll.by_id.get(name, set()) & hidden_classes
            return f"#{name}(类 .{sorted(hit)[0]})" if hit else None
        m = re.fullmatch(r'\.([A-Za-z_][\w-]*)', last)
        if m and m.group(1) in hidden_classes:
            return f".{m.group(1)}"
        return None

    hits, unresolved, unreachable_targets = [], 0, 0

    for m in re.finditer(r'fromTo\(\s*[\'"]([^\'"]+)[\'"]\s*,\s*\{([^}]*)\}', scripts):
        counts["from_to_literals"] += 1
        if _from_visible(m.group(2)):
            hit = _hidden_hit(m.group(1))
            if hit:
                hits.append((m.group(1), hit, "直接语句"))
            elif not m.group(1).startswith('#'):
                unresolved += 1

    # 首参**不是字符串字面量**的直接语句（`tl.fromTo(SELVAR,{opacity:1},…)`）：
    # 静态面解析不出目标元素，本判据对它没有对象。不计数就会被"扫描 fromTo 字面 N 条"
    # 的通过行读成"都核对过了"（A06 同族：取数面没有对象 ≠ 没有这种写法）。
    var_targets = [(m.group(1), m.start()) for m in
                   re.finditer(r'fromTo\(\s*([A-Za-z_$][\w$]*)\s*,', scripts)]

    helper_names = set()
    helper_param = {}          # (name, 体起点, 体终点) -> 第一个形参名
    for name, params, body, b0, b1 in _js_function_bodies(scripts):
        counts["helpers"] += 1
        if not params:
            continue
        fm = re.search(r'fromTo\(\s*' + re.escape(params[0]) + r'\s*,\s*\{([^}]*)\}', body)
        if fm and _from_visible(fm.group(1)):
            helper_names.add(name)
            helper_param[(name, b0, b1)] = params[0]
    calls_by_helper = {}
    for name in helper_names:
        for cm in re.finditer(r'\b' + re.escape(name) + r'\(\s*[\'"]([^\'"]+)[\'"]', scripts):
            counts["from_to_via_helper"] += 1
            calls_by_helper[name] = calls_by_helper.get(name, 0) + 1
            hit = _hidden_hit(cm.group(1))
            if hit:
                hits.append((cm.group(1), hit, f"经辅助函数 `{name}()`"))
            elif not cm.group(1).startswith('#'):
                unresolved += 1

    # 变量目标归属：位于某个**已解析到字面调用点**的辅助函数体内、且正是它的首参
    # → 上面的调用点循环已覆盖它，不重复计；其余（顶层变量、或该 helper 零字面调用点）
    # → `unreachable_targets` 点名。
    for ident, pos in var_targets:
        owner = next((k for k, v in helper_param.items()
                      if v == ident and k[1] <= pos < k[2]), None)
        if owner and calls_by_helper.get(owner[0]):
            continue
        unreachable_targets += 1
    counts["unreachable_targets"] = unreachable_targets

    counts["early_present"] = len(hits)
    counts["unresolved"] = unresolved
    for sel, hit, how in hits:
        r.warn(f"初始隐藏元素 `{hit}`（选择器 `{sel}`，{how}）被一条 **from 段 opacity 非零**的 "
                f"`fromTo` 命中——GSAP `immediateRender` 默认在**建表时刻**就写入 from 值，"
                f"该元素从第 0 帧即在画面里，早于其揭示锚。保持呼吸/明暗一律改用 `tl.to()`"
                f"（to 不在建表写值），且呼吸锚须晚于本场揭示锚",
                check_id="layout_geometry")

    blind = unresolved + unreachable_targets
    if hits or overhang:
        pass                                   # 病灶已逐条 WARN，覆盖面另计（见下）
    if blind:
        # 走 INFO 而非 WARN：全仓 83 份普查有 **33 份**含变量目标 fromTo（合计 152 处，
        # 多为 `forEach(el => tl.fromTo(el, …))` 这类结构上无法静态归因的写法）。把它记成
        # WARN 会让 40% 的项目白报一行，信号疲劳淹没真病灶——`PreflightResult.info` 的
        # 存在理由正是这条（画像降级同源）。但它**不得**因此从输出面消失：同一轮
        # "无缺陷"通过行在此缺席，覆盖面自报行把"没对象"与"没病灶"分开。
        r.info(f"覆盖面自报：{unresolved} 处 fromTo 目标选择器不在初始隐藏集合、"
               f"{unreachable_targets} 处首参是变量（静态面无对象可归因）——"
               f"病灶点名只覆盖已解析的部分，本行不得读成「已核对」",
               check_id="layout_geometry")
    elif not (hits or overhang):
        r.ok(f"抬起态与覆盖盒无缺陷（扫描 fromTo 字面 {counts['from_to_literals']} 条／"
             f"经辅助函数 {counts['from_to_via_helper']} 条／函数 {counts['helpers']} 个／"
             f"absolute 规则外扩 0）", check_id="layout_geometry")
    r.counts["layout_geometry"] = counts


def check_element_reveal(html_path: Path, r: PreflightResult):
    """CRITICAL (元素级): 初始隐藏的元素必须有入场语句**命中它自己**。

    与 check_scene_visibility 的分工：那条量整场 `#sceneN`，且在场景带
    `data-scene-*` 契约时整体跳过 —— 本仓现网项目全部是契约型 HTML，故它对
    现网是空转的。本条量**元素级**，专抓 2026-10-13 复盘的形态：

      CSS `.rv{opacity:0}` 挂在**容器**上，入场 tween 写成 `#容器 .chip`
      → 父层 opacity 恒 0，子元素再亮也不显示，整块内容在成片里永久不可见。

    判据（零阈值，不依赖像素/采样，故不存在"标定"问题）。**阻断形态①与形态③**：

      ① 元素 N 初始隐藏、无 tween 命中 N、但 N 的**后代**被 tween 命中 → ERROR
      ② 元素 N 初始隐藏、N 与其后代都没有 tween 命中 → WARN（不阻断）
      ③ 元素 N 初始隐藏、命中它的**只有** `from()`（无任何 to/fromTo/set 把它的
         opacity 抬到非零）→ ERROR。from 的终值＝元素自然值，CSS 写 0 即永远停在 0，
         "有入场语句"在这里是假象。2026-11-06 `_修订01` 实证：60 处初始隐藏元素全部
         不可见、成片像素面中位 0.055，而六维审计与终检全绿——门禁不量"内容是否在场"。

    为何只阻断①：它问的是**结构关系**（容器出现在选择器的祖先段、却从未作为末段被命中），
    与"认得哪个 GSAP API"无关；取数面按第 2 步说明取宽，宽取数只会让判据漏判、不会错杀。
    ②由"什么都没找到"这一否定证据支撑，而本仓揭示路径是开放集合（`forEach(el => …)`、
    自定义转场封装、动态拼接选择器），把"我没找到"读成"不存在"即 A06 同族误杀 ——
    全仓 64 份 index.html 首次普查因该形态误报 10 份，故它只报不拦。
    ③问的是肯定证据（这条 tween 确实揭示不了它），故取数面**必须**收窄到语句级
    （`_gsap_reveal_index`）；收窄的假阳风险由"宽取数里归不进任何语句的选择器"投否决票兜住。
    误杀面实测（2026-11-06 全仓 79 份 index.html）：1660 处初始隐藏元素 × 328 个
    from+opacity 选择器，交集 **0**；同一判据在本项目修复前的字节上命中 59 处——
    区分力与零误杀同时成立，故升为 ERROR。

    两条限定（不是排除）：
      · **场景根（带 data-scene-id）一并参与**。曾把它排除、理由是"整场可见性归
        check_scene_visibility"，而该条在场景带契约属性时整体 return 跳过 —— 两条判据
        互相指认，现网契约 HTML 的场景根实际无人裁定（判据自报计数：64 份 index.html 合计 380 处）。2026-10-13 普查实测
        该洞当前 0 个犯事对象（380 处全部被 GSAP 直接命中），故本条接上它**不误杀任何存量项目**，
        只将"两处分工各让一步"的真空洞关闭；
      · 元素 id 另有 CSS 规则把它设回可见（`.sc{opacity:0}` + `#scene0{opacity:1}`）时
        不算隐藏 —— 按特异度，id 规则压过类规则。

    取数断链按 ERROR 处理（预检是阻断位点，"无从核对"降为 WARN 即把接线断了读成
    接线没问题）：声明了隐藏类却一个 GSAP 目标都提不出来 → 点名并判错。

    边界：选择器按**后代**语义匹配（`A B` 允许 B 的任意层级祖先为 A），不支持
    `>` 直接子代 —— 出现即按后代近似，本仓 HTML 无该形态。
    """
    print("\n[7b/12] Element Reveal (hidden container vs child-only entrance)")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="element_reveal")
        return

    content = html_path.read_text(encoding='utf-8')

    # ── 1. 初始隐藏的选择器：从 <style> 里取声明了 opacity:0 / visibility:hidden 的规则 ──
    styles = "".join(re.findall(r'<style[^>]*>(.*?)</style>', content, re.DOTALL))
    hidden_classes, hidden_ids, restored_ids = _collect_hidden_selectors(styles)

    if not hidden_classes and not hidden_ids:
        r.counts["element_reveal"] = {"hidden": 0, "scene_root_hidden": 0,
                                      "blocked_container": 0, "no_entrance": 0,
                                      "from_only": 0, "reveal_statements": 0,
                                      "unclassified_selectors": 0}
        r.ok("无初始隐藏元素（CSS 未声明 opacity:0 / visibility:hidden 的类或 id 规则）",
             check_id="element_reveal")
        return

    # ── 2. "被引用过的选择器"集合 ──
    # 取数面刻意取**宽**：凡脚本里长得像 CSS 选择器的字符串字面量全部纳入，而不是只认
    # 我认识的 GSAP API。收窄会把"我没认出来"读成"没有揭示"（普查实测两类：
    # `gsap.utils.toArray("X").forEach(el => …)` 与自定义转场封装 `pushH("#scene0","#scene1",t)`）。
    # 宽取数只让判据**漏判**，不让它错杀 —— 而本判据的区分力不来自"认得哪个 API"，
    # 来自结构：容器只在 `#容器 子元素` 这类选择器的**祖先段**出现、从未作为**末段**被命中，
    # 即"入场只打子元素"。这一区分与取数面宽窄无关。
    scripts = "".join(re.findall(r'<script[^>]*>(.*?)</script>', content, re.DOTALL))
    selectors = re.findall(
        r'[\'"]([#.][A-Za-z_][\w-]*(?:\s+[#.>]?[A-Za-z_][\w-]*)*)[\'"]', scripts)
    selectors = [s for s in selectors
                 if not re.fullmatch(r'#[0-9a-fA-F]{3,8}', s)]          # 排除 #rrggbb
    if not selectors:
        r.counts["element_reveal"] = {"acquisition_broken": True,
                                      "hidden": -1, "scene_root_hidden": -1,
                                      "blocked_container": -1, "no_entrance": -1,
                                      "from_only": -1, "reveal_statements": -1,
                                      "unclassified_selectors": -1}
        r.error(f"CSS 声明了 {len(hidden_classes | hidden_ids)} 个初始隐藏选择器，"
                f"但脚本里一个 GSAP 目标都取不到 —— 本判据无从核对，按缺陷处理",
                check_id="element_reveal")
        return
    seg_lists = [s.split() for s in selectors]

    # ── 3. 轻量 DOM（html.parser：注释与 <script>/<style> 内容不进元素树） ──
    from html.parser import HTMLParser

    class _N:
        __slots__ = ("tag", "id", "classes", "parent", "children", "text", "scene_root")

        def __init__(self, tag, attrs, parent):
            self.tag, self.parent, self.children = tag, parent, []
            d = dict(attrs or [])
            self.id = d.get("id")
            self.classes = set((d.get("class") or "").split())
            # 场景根标记：本判据**也裁场景根**（2026-10-13 起；此前排除的理由是
            # "整场归 check_scene_visibility"，而那条对契约型 HTML 整体跳过 → 两处互指空转）。
            # 该标记现仅用于计数透出（r.counts["element_reveal"]["scene_root_hidden"]）。
            self.scene_root = "data-scene-id" in d
            self.text = ""

    class _P(HTMLParser):
        VOID = {"img", "br", "hr", "input", "meta", "link", "source", "area",
                "base", "col", "embed", "param", "track", "wbr"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.root = _N("#root", [], None)
            self.cur = self.root
            self.nodes = []
            self._skip = 0

        def handle_starttag(self, tag, attrs):
            if tag in ("script", "style"):
                self._skip += 1
            n = _N(tag, attrs, self.cur)
            self.cur.children.append(n)
            self.nodes.append(n)
            if tag not in self.VOID:
                self.cur = n

        def handle_endtag(self, tag):
            if tag in ("script", "style") and self._skip:
                self._skip -= 1
            node = self.cur
            while node is not None and node.tag != tag:
                node = node.parent
            if node is not None and node.parent is not None:
                self.cur = node.parent

        def handle_data(self, data):
            if data.strip():
                self.cur.text += data.strip()

    p = _P()
    p.feed(content)
    nodes = p.nodes

    def _seg_match(seg, node):
        for tok in re.findall(r'[#.]?[A-Za-z_][\w-]*', seg):
            if tok[0] == '#':
                if node.id != tok[1:]:
                    return False
            elif tok[0] == '.':
                if tok[1:] not in node.classes:
                    return False
            elif node.tag != tok:
                return False
        return True

    def _matches(segs, node):
        if not _seg_match(segs[-1], node):
            return False
        i = len(segs) - 2
        anc = node.parent
        while i >= 0:
            if anc is None:
                return False
            if _seg_match(segs[i], anc):
                i -= 1
            anc = anc.parent
        return True

    def _hidden(node):
        if node.id in restored_ids:
            return False                                   # id 规则按特异度设回可见
        return bool(node.classes & hidden_classes) or node.id in hidden_ids

    hidden_nodes = [n for n in nodes if _hidden(n)]
    if not hidden_nodes:
        r.counts["element_reveal"] = {"hidden": 0, "scene_root_hidden": 0,
                                      "blocked_container": 0, "no_entrance": 0,
                                      "from_only": 0, "reveal_statements": 0,
                                      "unclassified_selectors": 0}
        r.ok(f"CSS 声明了隐藏选择器，但无元素受它约束（{len(nodes)} 个元素）",
             check_id="element_reveal")
        return

    hit = [any(_matches(sl, n) for sl in seg_lists) for n in hidden_nodes]
    blocked_container, no_entrance = [], []
    for idx, n in enumerate(hidden_nodes):
        if hit[idx]:
            continue
        if any(_matches(sl, d) for sl in seg_lists for d in _descendants(n)):
            blocked_container.append(n)
        else:
            no_entrance.append(n)

    def _label(n):
        cls = "." + ".".join(sorted(n.classes)) if n.classes else ""
        return f"#{n.id}{cls}" if n.id else f"<{n.tag}{cls}>"

    # 形态③：命中它的**只有** tl.from()。from 的终值＝元素自然值，CSS 里写死 0 就永远
    # 停在 0——2026-11-06 _修订01 即此形态（60 处初始隐藏元素全部不可见，成片像素面中位
    # 0.055，而六维审计与终检全绿：门禁不量"内容是否在场"）。该形态在形态①的盲区里，
    # 因为元素**确实被** tween 命中了（hit 为真），只是命中的那条揭示不了它。
    reveal_sels, from_sels, stmt_counts = _gsap_reveal_index(scripts)
    wide_counts = {}
    for _s in selectors:
        wide_counts[_s] = wide_counts.get(_s, 0) + 1
    unclassified = [s for s, c in wide_counts.items() if c > stmt_counts.get(s, 0)]
    from_only = [
        n for n in hidden_nodes
        if any(_matches(s.split(), n) for s in from_sels)
        and not any(_matches(s.split(), n) for s in reveal_sels)
        and not any(_matches(s.split(), n) for s in unclassified)
    ]
    for n in from_only[:12]:
        r.error(
            f"{_label(n)} 初始隐藏（CSS opacity:0/visibility:hidden），而命中它的只有 tl.from(...) "
            f"—— from 的终值就是元素的自然值 0，等于从未出现。修法：改写成 "
            f"tl.fromTo(同一选择器, {{起始态}}, {{opacity: 1, …, duration: …}}, 时刻)，"
            f"或摘掉该元素上的初始隐藏类",
            check_id="element_reveal")
    if len(from_only) > 12:
        r.error(f"另有 {len(from_only) - 12} 处同形态（只有 from() 命中的初始隐藏元素）未逐条点名",
                check_id="element_reveal")

    for n in blocked_container:
        r.error(
            f"{_label(n)} 初始隐藏（opacity:0/visibility:hidden）却无任何入场语句命中它自己，"
            f"而 GSAP 打的是它的**子元素** —— 父层恒不可见，整块子树在成片里永不出现。"
            f"修法：把隐藏类从容器移到叶子上，或给容器补一条父级 tween",
            check_id="element_reveal")
    for n in no_entrance[:12]:
        r.warn(
            f"{_label(n)} 初始隐藏、未找到命中它自身或其后代的 GSAP 目标"
            f"（不阻断：入场写法是开放集合，本判据只否证不确证）",
            check_id="element_reveal")
    if len(no_entrance) > 12:
        r.warn(f"另有 {len(no_entrance) - 12} 处同形态未逐条点名（同类计数见上）",
               check_id="element_reveal")

    r.counts["element_reveal"] = {
        "hidden": len(hidden_nodes),
        "scene_root_hidden": sum(1 for n in hidden_nodes if n.scene_root),
        "blocked_container": len(blocked_container),
        "no_entrance": len(no_entrance),
        "from_only": len(from_only),
        "reveal_statements": len(reveal_sels),
        "unclassified_selectors": len(unclassified),
    }
    if not blocked_container and not from_only:
        r.ok(f"{len(hidden_nodes)} 处初始隐藏元素无「容器隐藏·入场只打子元素」与"
             f"「只有 from() 命中」两种形态"
             f"（{len(no_entrance)} 处未找到 GSAP 目标，仅告警不阻断）",
             check_id="element_reveal")


def _descendants(node):
    out = []
    stack = list(node.children)
    while stack:
        cur = stack.pop()
        out.append(cur)
        stack.extend(cur.children)
    return out


def check_chapter_bar(html_path: Path, r: PreflightResult):
    """CRITICAL (结构级): 章级常驻条（#clN 章名格 / #cfN 刻度格）与场景自报归属闭环。

    2026-10-15 面板建议接入。存在理由：章级常驻条由手写 HTML 承载、编译器不产出
    （它是常设观感默认而非必填项，无条的项目属正常），条上格子、场景自报归属、
    GSAP 切换语句三个环节各自独立书写，任一处漏改即成片观感与结构不符——
    实证 building-perf-craft 曾缺第 6 章刻度（tag 有 06 无 cf6）。
    与最接近的 check_element_reveal 的分工：那条管"整体不可见"，本条管"结构性错位"。

    四腿判据（零渲染、零像素）：
      L1 配对：id="clN" 集合 == id="cfN" 集合（两向差集各点名）
      L2 闭环：sN-tag 文本行首 `NN ·` → 存在 clNN；且 clNN 的全部点亮语句锚
               == 该章**首个**带 NN 场景的 T 键（craft 修复形态证明锚点是章首场，
               同章多场取最小场景号；锚收束场会把切章点推后一整段）
      L3 点亮：每个 clN/cfN 必须有含 opacity:1（或 autoAlpha:1）的语句，锚 `T.sX`
               须为 T 块已有键、第三参缺锚判错 —— "有 DOM 无语句" = 条上死格子，
               该章永不点亮
      L4 选择器：脚本中 `#clN`／`#cfN` 若带后代标签，该后代必须真实存在于对应
               DOM 子树；id 已在填充元素自身时再写 `#cfN i` 会空跑，必须点名

    取数纪律：
      · DOM 面 html.parser（注释与 script/style 内容不进元素树），tag 文本取子树拼接；
      · 脚本面**先剥 /* */ 与 // 注释再按 `;` 切语句**——注释里的 "#clN" 字面不得
        凭空造出一条点亮语句（cue 声明接入时实测踩过该形态），一行多语句（craft
        :686 形态）靠 `;` 切分区分，单语句多引用（数组形态）按 findall 全取；
      · 点亮锚强制 `T.sX`：数值锚（第三参直接写秒数）在 adjust_timeline 改时间后
        不随动、切章点必漂移，属违规而非另一种合法写法。

    适用域与四态：
      · 无 #clN/#cfN → 不适用（印 ok 并计数 0），不判红；
      · sN-tag 行首无 `NN ·` 前缀（英文标签、"GATE 0 · 立项"等）→ 腿 2 无对象，
        不判红（tag 是作者侧自报，非必填）；clN 无对应 tag 不判（无缺陷证据，
        不为假设造分支）；
      · 有 cl/cf 条但 T 块取不到（`var T = {...}` 形态未命中）→ ERROR 一次点名：
        预检是阻断位点，"锚无从核对"不得静默跳过（A06 同族）。

    check_id: chapter_bar（render 模式阻断；audit 模式降 warning）。
    """
    print("\n[7c/12] Chapter Bar (cl/cf pairing, tag closure, lit anchors)")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="chapter_bar")
        return

    content = html_path.read_text(encoding='utf-8')

    # ── 1. DOM 面：id 集合 + 每元素直接文本（tag 文本取子树拼接） ──
    from html.parser import HTMLParser

    class _N:
        __slots__ = ("tag", "id", "parent", "children", "text")

        def __init__(self, tag, attrs, parent):
            self.tag, self.parent, self.children = tag, parent, []
            self.id = dict(attrs or []).get("id")
            self.text = ""

    class _P(HTMLParser):
        VOID = {"img", "br", "hr", "input", "meta", "link", "source", "area",
                "base", "col", "embed", "param", "track", "wbr"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.root = _N("#root", [], None)
            self.cur = self.root
            self.nodes = []

        def handle_starttag(self, tag, attrs):
            n = _N(tag, attrs, self.cur)
            self.cur.children.append(n)
            self.nodes.append(n)
            if tag not in self.VOID:
                self.cur = n

        def handle_endtag(self, tag):
            node = self.cur
            while node is not None and node.tag != tag:
                node = node.parent
            if node is not None and node.parent is not None:
                self.cur = node.parent

        def handle_data(self, data):
            if data.strip():
                self.cur.text += data.strip()

    p = _P()
    p.feed(content)

    all_ids = {n.id for n in p.nodes if n.id}
    cl_ids = sorted(int(i[2:]) for i in all_ids if re.fullmatch(r"cl\d+", i))
    cf_ids = sorted(int(i[2:]) for i in all_ids if re.fullmatch(r"cf\d+", i))
    if not cl_ids and not cf_ids:
        r.counts["chapter_bar"] = {"cl": 0, "cf": 0, "tagged_chapters": 0,
                                   "lit_ids": 0, "violations": 0}
        r.ok("无章级常驻条（#clN/#cfN 均未声明，本检查不适用）", check_id="chapter_bar")
        return

    tag_chapter = {}   # 章号 → 该章最小场景号（章首场）
    for n in p.nodes:
        m = re.fullmatch(r"s(\d+)-tag", n.id or "")
        if not m:
            continue
        t = n.text + "".join(d.text for d in _descendants(n))
        cm = re.match(r'^\s*(\d{1,2})\s*·', t)
        if cm:
            scene_no, chap = int(m.group(1)), int(cm.group(1))
            tag_chapter[chap] = min(tag_chapter.get(chap, scene_no), scene_no)

    # ── 2. 脚本面：剥注释 → 按 ; 切语句 → 引用 + opacity:1 + T.sX 锚 ──
    scripts = "".join(re.findall(r'<script[^>]*>(.*?)</script>', content, re.DOTALL))
    scripts = re.sub(r'/\*.*?\*/', '', scripts, flags=re.DOTALL)
    scripts = re.sub(r'//[^\n]*', '', scripts)

    tm = re.search(r'var\s+T\s*=\s*\{([^}]*)\}', scripts, re.DOTALL)
    t_keys = {int(k) for k in re.findall(r'\bs(\d+)\s*:', tm.group(1))} if tm else None

    lit = {}   # ("cl"|"cf", N) → [锚场号或 None, ...]
    for stmt in scripts.split(";"):
        refs = re.findall(r'["\']#(cl|cf)(\d+)["\']', stmt)
        if not refs:
            continue
        if not re.search(r'(?:opacity|autoAlpha)\s*:\s*1(?:\.0+)?(?![.\d])', stmt):
            continue
        am = re.search(r'\bT\.s(\d+)\b', stmt)
        anchor = int(am.group(1)) if am else None
        for kind, num in refs:
            lit.setdefault((kind, int(num)), []).append(anchor)

    selector_misses = set()
    for stmt in scripts.split(";"):
        for m in re.finditer(r'["\']#(cl|cf)(\d+)(?:\s+([A-Za-z][\w-]*))?["\']', stmt):
            target = f"{m.group(1)}{m.group(2)}"
            desc = m.group(3)
            if not desc:
                continue
            node = next((n for n in p.nodes if n.id == target), None)
            if node is None or not any(d.tag == desc for d in _descendants(node)):
                selector_misses.add(f"#{target} {desc}")

    # ── 3. 四腿裁定 ──
    viol = []
    for n in sorted(set(cl_ids) - set(cf_ids)):
        viol.append(f"L1 cl{n} 无配对 cf{n}（章名格有、刻度格缺）")
    for n in sorted(set(cf_ids) - set(cl_ids)):
        viol.append(f"L1 cf{n} 无配对 cl{n}（刻度格有、章名格缺）")

    for chap in sorted(tag_chapter):
        if chap not in cl_ids:
            viol.append(f"L2 第 {chap} 章自报（首场 s{tag_chapter[chap]}）但无 cl{chap} 章名格")
            continue
        for a in lit.get(("cl", chap), []):
            if a is not None and a != tag_chapter[chap]:
                viol.append(f"L2 cl{chap} 点亮锚 T.s{a} != 章首场 "
                            f"T.s{tag_chapter[chap]}（切章点须落在章首场）")

    for kind, nums in (("cl", cl_ids), ("cf", cf_ids)):
        for n in nums:
            anchors = lit.get((kind, n), [])
            if not anchors:
                viol.append(f"L3 {kind}{n} 有 DOM 无点亮语句（opacity:1）"
                            f"——条上死格子，该章永不点亮")
                continue
            for a in anchors:
                if a is None:
                    viol.append(f"L3 {kind}{n} 点亮语句缺 T 锚点（第三参不是 T.sX）")
                elif t_keys is not None and a not in t_keys:
                    viol.append(f"L3 {kind}{n} 锚 T.s{a} 不在 T 块（键：{sorted(t_keys)}）")

    for selector in sorted(selector_misses):
        viol.append(f"L4 章级条选择器 {selector} 无 DOM 目标（动画会空跑）")

    if t_keys is None:
        viol.append("T 块取不到（var T = {...} 形态未命中）"
                    "——章级条锚无从核对，按缺陷处理")

    r.counts["chapter_bar"] = {
        "cl": len(cl_ids), "cf": len(cf_ids),
        "tagged_chapters": len(tag_chapter), "lit_ids": len(lit),
        "violations": len(viol),
    }
    for v in viol:
        r.error(f"章级条结构：{v}", check_id="chapter_bar")
    if not viol:
        r.ok(f"章级条结构闭环：{len(cl_ids)} 章名格 / {len(cf_ids)} 刻度格配对，"
             f"{len(tag_chapter)} 章自报归属，{len(lit)} 个格子有有效点亮锚",
             check_id="chapter_bar")


# 画面文本半角标点判据（check_text_punctuation）的主表与邻接语境集。
# 主表＝八字句读标点；参考表（() % ~ - +）刻意不入判据——中文技术文本有合法
# 用法（f(x) / 95% / 5~10 / ISO 9001-2015 / C++），全仓普查 79 处命中全为合法形态。
TEXT_PUNCT_CHARS = ".,;:!?\"'"
TEXT_PUNCT_FULLWIDTH = {",": "，", ".": "。", ";": "；", ":": "：", "!": "！",
                        "?": "？", '"': "“”", "'": "‘’"}
# 邻接语境＝中文语境的标点/全角字符区：CJK 汉字 + 中式标点（U+3000-303F）
# + 全角区（U+FF00-FFEF）。全角区不可省：`。"` 段尾闭合形态里引号右邻是
# 非汉字的全角字符，纯汉字集实测漏判 5 处（2026-10-15 探针扩集取证）。
TEXT_PUNCT_CJK_CTX = re.compile(
    r"[\u3000-\u303f\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\uff00-\uffef]")


def check_transition_occlusion(html_path: Path, r: PreflightResult):
    """CRITICAL (结构级): 场景根 fromTo 的 from 段带非零 opacity 且无离屏偏移、
    又未声明 immediateRender:false → 该场景在 t=0 即不透明，按 z-index 盖住全部低层场景。

    存在理由（2026-11-12 demo 展示片批，一次白渲换来）：GSAP `fromTo` 的
    immediateRender 默认为真，from 段在**建表时刻**即生效。缩放穿越型转场
    （from 只有 scale/opacity、无 x/y 离屏量）会让最高 z 的场景从第 0 帧就以
    缩放后的不透明矩形盖住全场——预览安全区/文字塌陷/柱溢出量的是元素自身盒，
    presence 量的是元素自身 opacity，**都量不到兄弟场景遮挡**，只有全量渲完才暴露。
    实证：9 场片预览网格 s1–s7 内容只剩左右边缘，中部被 1920×0.85 的 scene8 背景盖住。

    判据（零渲染）：剥注释后按 `;` 切语句，取 `tl.fromTo("<场景根选择器>", {from}, {to}, …)`；
    from 段含非零 opacity/autoAlpha ∧ from 段无 |x|≥1920/|y|≥1080 离屏量 ∧
    to 段无 immediateRender:false → ERROR 点名。三条豁免各对应一种合法写法：
    离屏推移（from 在屏外）、显式关立即渲染、from 本身透明（淡入）。
    变量选择器解析不到场景根 → 不入判（不猜）。

    L2（2026-11-12 同日第二次白渲换来，L1 的镜像形态）：to 段声明了
    immediateRender:false ∧ from 段带非零 opacity ∧ **to 段没有 opacity/autoAlpha**
    ∧ 全脚本没有对该场景根的 `tl.set(…, opacity:1…)` → ERROR。成因：HyperFrames
    运行时在 tween 活跃窗之外恢复元素基样式，而 immediateRender:false 使 from 段
    不进基快照 ⇒ 揭示只活在转场那 0.7s 里，窗一过场景回到 CSS opacity:0。
    实证：同一份 HTML 在纯 Chrome `tl.seek(40)` 下 scene3 计算 opacity=1（预览/空窗/
    presence 三条零渲染腿全绿），渲染产物 s2–s8 覆盖率 0%、源片码率 138kbps 被终检
    码率门禁拦下；to 段补 opacity:1 后 1fps png-sequence 探针同刻内容在场。
    豁免＝另写 tl.set 揭示（set 的终值进基快照，s1 即此写法且渲染正常）。
    定档依据：落地当轮全仓 448 条场景根 fromTo 中本形态命中恰为病灶 7 条、其余 79 份
    项目 0 命中，无错杀对象，故与 L1 同档 ERROR。

    定档依据：落地当轮全仓 80 份 index.html 真危险形态 **0 命中**（含已交付项目），
    无错杀对象，故升 ERROR 并入 RENDER_CRITICAL_CHECKS；若未来存量出现命中，
    按 presence_check 同纪律降档并留翻转前置，不得静默放宽。

    check_id: transition_occlusion。
    """
    print("\n[7g/12] Transition occlusion (scene-root fromTo immediateRender / reveal persistence)")
    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="transition_occlusion")
        return
    content = html_path.read_text(encoding='utf-8')
    scripts = "".join(re.findall(r'<script[^>]*>(.*?)</script>', content, re.DOTALL))
    scripts = re.sub(r'/\*.*?\*/|//[^\n]*', '', scripts, flags=re.DOTALL)
    pat = re.compile(r'tl\.fromTo\(\s*["\'](#scene\d+|#s\d+)["\']\s*,\s*\{([^}]*)\}\s*,\s*\{([^}]*)\}',
                     re.DOTALL)
    zero = re.compile(r'(?:opacity|autoAlpha)\s*:\s*(?!0(?:\.0+)?\s*(?:[,}]|$))[\d.]+')
    n_root, violations, n_l2 = 0, 0, 0
    set_reveal = set(re.findall(
        r'tl\.set\(\s*["\'](#scene\d+|#s\d+)["\']\s*,\s*\{[^}]*?(?:opacity|autoAlpha)\s*:\s*1(?:\.0+)?\s*[,}]',
        scripts))
    for stmt in scripts.split(";"):
        m = pat.search(stmt)
        if not m:
            continue
        n_root += 1
        fv, tv = m.group(2), m.group(3)
        if not zero.search(fv):
            continue
        ir_off = 'immediateRender:false' in tv.replace(' ', '')
        if not ir_off:
            if re.search(r'\b[xy]\s*:\s*-?(?:1920|1080)\b', fv):
                continue
            violations += 1
            r.error(f"转场遮挡：{m.group(1)} 的 fromTo from 段带非零 opacity 且无离屏偏移、"
                    f"未声明 immediateRender:false —— 该场景 t=0 即不透明并按 z-index 盖住低层场景；"
                    f"修法：to 段加 immediateRender:false，或 from 段加离屏 x/y",
                    check_id="transition_occlusion")
            continue
        if re.search(r'(?:opacity|autoAlpha)\s*:', tv) or m.group(1) in set_reveal:
            continue
        n_l2 += 1
        violations += 1
        r.error(f"揭示不持久：{m.group(1)} 的 fromTo 声明 immediateRender:false 但 opacity 只在 from 段 ——"
                f"运行时在 tween 窗外恢复基样式，场景滑入后回到 CSS opacity:0（预览 seek 看不见此形态）；"
                f"修法：to 段补 opacity:1，或另写 tl.set({m.group(1)}, {{opacity:1}}, 锚)",
                check_id="transition_occlusion")
    r.counts["transition_occlusion"] = {"scene_root_fromto": n_root, "violations": violations,
                                        "reveal_not_persistent": n_l2}
    if n_root == 0:
        r.ok("无场景根 fromTo 转场（本检查不适用）", check_id="transition_occlusion")
    elif violations == 0:
        r.ok(f"场景根 fromTo {n_root} 条均无 t=0 遮挡与揭示不持久形态", check_id="transition_occlusion")


def check_reveal_pulse(html_path: Path, r: PreflightResult):
    """CRITICAL (结构级): 入场隐藏态是否被后段默认 immediateRender 的脉冲 fromTo 覆盖。

    存在理由（2026-12-20 横屏修订 01 复盘）：GSAP `fromTo` 默认 `immediateRender:true`，
    构建期就把 from 初态写进元素。同目标先有隐藏入场（`tl.fromTo` 的 from
    opacity<=0.05，或骨架隐藏原语 `growLayer` 的 opacity:0），后段又写默认
    immediateRender 的脉冲 `fromTo({opacity:0.7}, …)`，构建期会把初态设成 0.7，
    覆盖 reveal 的 opacity:0，导致说明行/卡片早于主体露出、顺序错乱。
    预览采样只量「词/场窗对应时刻的可见性」，量不到构建期初态被后写 tween 改写；
    只有逐帧看片才暴露，故由静态预检拦在渲染前（判据本体单源住 `reveal_pulse.py`，
    骨架目录 `check_reveal_pulse.py` 只是薄壳委托同一模块）。

    判据与豁免见 `reveal_pulse.scan` docstring：显式 `immediateRender:false` 不报；
    from 段无 opacity 或 opacity 不在 (0,1) 不报；变量选择器不猜。
    无 `tl.fromTo`／`growLayer` 语句时记「本检查不适用」并非通过。

    定档依据：落地当轮全仓 94 份项目 index.html 命中仅
    某已交付横屏修订项目 26 处（真实缺陷、不重渲），其余 93 份项目与骨架 0 命中，无误杀存量；沿用
    transition_occlusion 纪律定 ERROR 并登记进 RENDER_CRITICAL_CHECKS——
    audit 模式只降 warning，存量审计不被阻断，render 模式对泄漏 HTML 硬阻断。

    check_id: reveal_pulse。
    """
    print("\n[7k/12] Reveal pulse leak (hidden reveal overridden by immediateRender fromTo)")
    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="reveal_pulse")
        return
    try:
        import reveal_pulse as _rp
    except ImportError as _e:
        r.error(f"入场脉冲泄漏检查未执行：reveal_pulse 模块取不回（{_e}）",
                check_id="reveal_pulse")
        return
    content = html_path.read_text(encoding="utf-8")
    report = _rp.scan(content)
    leaks = report["leaks"]
    stats = report["stats"]
    r.counts["reveal_pulse"] = {**stats, "violations": len(leaks)}
    for it in leaks:
        r.error(
            f"入场脉冲泄漏：{it['selector']} 在 L{it['first_line']} 已隐藏入场，"
            f"L{it['line']} 又以 from opacity:{it['from_opacity']} 起默认 immediateRender "
            f"的 tl.fromTo——构建期会覆盖 opacity:0，元素早于主体露出；"
            f"修法：脉冲改用 tl.to／softPulse，或显式 immediateRender:false",
            check_id="reveal_pulse")
    if leaks:
        return
    if stats["fromto_calls"] == 0 and stats["grow_layer_calls"] == 0:
        r.ok("无 tl.fromTo／growLayer 语句（本检查不适用）", check_id="reveal_pulse")
        return
    r.ok(
        f"入场脉冲扫描 {stats['fromto_calls']} 条 fromTo / "
        f"{stats['grow_layer_calls']} 条 growLayer，隐藏目标 "
        f"{stats['hidden_targets']} 个，无泄漏",
        check_id="reveal_pulse")


def check_text_punctuation(html_path: Path, r: PreflightResult):
    """CRITICAL (文本级): 画面文本中文语境夹半角标点（半角引号为主要形态）。

    2026-10-15 面板建议接入。存在理由：字幕侧有 SRT 口径而没有"画面文本"口径，
    手写 HTML 正文里的中文引号用半角双引号（"…"）在成片上显示为英文式直引号——
    实证七域系列 _修订01 交付自查抓到三处，而字幕侧扫描 0 命中（病灶只存在于
    HTML 正文）。半角逗号/句号/问号后接中文同属该形态。

    判据（主表 8 字符 , . ; : ! ? " '）：
      · 该字符**左邻或右邻**命中中文语境集（CJK 汉字 + 中式标点 U+3000-303F
        + 全角区 U+FF00-FFEF）即判违规；
      · `.` 例外：右邻为 ASCII 字母/数字即跳过（扩展名/域名/版本号/小数——
        首轮普查 4 处 `.` 全部为该形态：`01_工作规矩.md` / `v1.2` / `3.5倍`，
        无例外即 4 处误杀）；
      · 参考表（() % ~ - +）刻意不入判据（见上方常量注释）。

    取数纪律（与 _取证/20261015/text_punct_probe.py 同一口径，探针为标定件）：
      · 文本段取 html.parser 的 data（convert_charrefs=True）——注释不进 data、
        属性值（aria-label/alt）不进 data、script/style/title 整体跳过；
      · data 保留原文不 strip：strip 会破坏段边缘字符的邻接关系；
      · **跨元素边界不判**（`<b>中文</b>"…"` 里引号左邻是标签边界而非汉字）——
        保守方向是漏判而非误杀。伪元素 content（CSS 生成文本）与属性值同属
        已知漏判面，翻转条件＝出现真实病灶落在该类载体上再扩取数面（扩面须
        同步探针与回归用例）。

    适用域与四态：
      · 文件缺失 → ERROR（预检是阻断位点，"无从核对"不得静默跳过，A06 同族）；
      · 无文本段 → 不适用（印 ok 并计数 0）——空/纯脚本 HTML 无对象，不判红；
      · 违规逐条 ERROR 并带 ±14 字上下文片段与全角替换提示；干净印 ok 行
        （通过路径给出正证据，非由"无错误"反推）。

    check_id: text_punct（render 模式阻断；audit 模式降 warning）。
    """
    print("\n[7d/12] Text Punctuation (ASCII punct in CJK screen text)")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="text_punct")
        return

    content = html_path.read_text(encoding='utf-8', errors='replace')

    from html.parser import HTMLParser

    class _TextScanner(HTMLParser):
        SKIP = {"script", "style", "title"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.skip = 0
            self.texts = []

        def handle_starttag(self, tag, attrs):
            if tag in self.SKIP:
                self.skip += 1

        def handle_endtag(self, tag):
            if tag in self.SKIP and self.skip:
                self.skip -= 1

        def handle_data(self, data):
            if not self.skip and data.strip():
                self.texts.append(data)

    scanner = _TextScanner()
    scanner.feed(content)

    findings = []
    for seg_no, seg in enumerate(scanner.texts):
        for i, ch in enumerate(seg):
            if ch not in TEXT_PUNCT_CHARS:
                continue
            left = seg[i - 1] if i > 0 else ""
            right = seg[i + 1] if i + 1 < len(seg) else ""
            if not (TEXT_PUNCT_CJK_CTX.match(left) or TEXT_PUNCT_CJK_CTX.match(right)):
                continue
            if ch == "." and right and right.isascii() and right.isalnum():
                continue
            ctx = seg[max(0, i - 14):i] + f"【{ch}】" + seg[i + 1:i + 15]
            ctx = re.sub(r'\s+', ' ', ctx)
            findings.append(
                f"第 {seg_no + 1} 文本段：…{ctx}…（{ch} → {TEXT_PUNCT_FULLWIDTH[ch]}）")

    r.counts["text_punct"] = {"texts": len(scanner.texts),
                              "violations": len(findings)}
    for f in findings:
        r.error(f"画面文本半角标点：{f}", check_id="text_punct")
    if not findings:
        if not scanner.texts:
            r.ok("画面文本无文本段（本检查不适用）", check_id="text_punct")
        else:
            r.ok(f"画面文本无中文夹半角标点（扫描 {len(scanner.texts)} 文本段）",
                 check_id="text_punct")


def check_incremental_eligibility(html_path: Path, cfg: dict, r: PreflightResult):
    """WARN (成本预告，不拦): 手写 HTML 的 T 块若不可信，本项目**每轮**都要全量渲染。

    存在理由（2026-11-06 竖屏复盘 M2，两支竖屏项目实测）：同一条判据
    `scene_patch_render.extract_scene_times` 原先只在 render 步的增量分类器里跑，
    返回 `baseline-time-source-untrusted(T-block-not-monotonic)` 后静默降级全量。
    门洞节点项目因此 attempts/hits 长期停在 1/0，每轮多付一次全量渲染（实测约
    5.5 分钟机时），而作者在起跑前**没有任何位点知道这件事**——它既不是质量缺陷，
    也不在任何报告面上显形，只表现为"修订比预期慢"。

    判据不复制第二份：直调分类器的单源函数，读它返回的 reason 原文。
    只 WARN 不拦：T 块形态本身合法（全量渲染照常成功、门禁照常过），拦下来会把
    "可交付"变成"不可交付"，属误杀；本条的收益是成本，不是质量。
    """
    cid = "incremental_eligibility"
    try:
        import scene_patch_render as _spr
    except Exception as e:
        r.warn(f"增量资格无从核对：分类器模块取不回（{e}）——不得据此读成"
               f"「已检查且可走增量」", check_id=cid)
        return
    try:
        html = html_path.read_text(encoding='utf-8', errors='replace')
    except OSError as e:
        r.warn(f"增量资格无从核对：HTML 读不回（{e}）", check_id=cid)
        return
    times, reason = _spr.extract_scene_times(html, cfg)
    if times is None:
        r.warn(f"本项目每轮都将走全量渲染（增量资格未取得）：{reason}。"
               f"修法见 scene_patch_render.extract_scene_times 的对应分支——"
               f"常见两条：T 块各场起点须单调递增；有封面时 root data-cover-duration "
               f"须等于首个 T 起点（容差 0.05s）", check_id=cid)
    else:
        r.ok(f"时间源可信，修订轮具备增量渲染资格（{len(times)} 场有 T 条目）",
             check_id=cid)


def check_scene_insert(html_path: Path, r: PreflightResult):
    """CRITICAL (结构级): 新增/删除/重排场景时，三处独立书写的东西必须一起改。

    存在理由（2026-10-26 效率批 2②；一轮里四处真实踩点、其中三处此前无任何门禁）：
    把新场插进现有序列时，改号只改了 T 块与 div，三处配套结构没跟上——

      ① 新场没有隐藏声明（项目里其余场都有 `#sceneN{…opacity:0}`）→ 场景从 t=0 起
         常驻画面并与其它场叠加；
      ② 旧场的退场语句仍锚在**更后**的边界（原 `#scene8` 退场锚 `T.s10`）→ 插进来的
         新场既没有自己的转场语句、也没有任何语句退出它，于是它永不退场；
      ③ z-index 序号没随场序重排（原 `#scene10` 仍是 `z-index:9`）→ 层序与场序错位，
         错位不报错，只会让整场被压在别的场下面。

    三腿判据（零渲染、零像素、零阈值）：
      L1 隐藏声明：非封面、且不是"封面遮挡位"（z-index 最低的非封面场——封面在位时它
         本就不可见）的每个场景 div，须有隐藏声明：`#sceneN` CSS 节 / 该 div 内联 style /
         它某个 class 规则，三者之一含 opacity:0、visibility:hidden 或 display:none。
      L2a 转场锚（两条子腿）：① 悬垂——引用 `#sceneN` 的语句锚 `T.sM` 而 T 块里没有 sM
         （改号/删场的残留）；② 晚锚且正位退场缺位——该场的语句锚在更后的边界 M > N+1、
         却没有任何语句锚在紧跟的 N+1。只判这两条：晚锚本身是合法补刀形态（存量实证
         `#scene9` 在 `T.s11` 再压一次 opacity:0，正位退场 `T.s10` 同时在场）。
      L2b 孤立场：非封面、非末场场景若**一条转场语句都没有**，而邻场有 → 新场没写进/退。
      L3 层序：声明了 z-index 的非封面场景，其值须等于场序号（`#scene10` → 10）。

    取数纪律：
      · 脚本面先剥 `/* */` 与行首 `//` 注释再按 `;`/换行切语句——注释里的 `#sceneN`
        不得凭空造出一条转场语句（cue 声明与 chapter_bar 两处都踩过该形态）；
      · T 块取不到 → 只把 L2 两腿判不适用并计数（遗留项目用数值锚，全仓 24 份 index.html
        即此形态），L1/L3 不依赖 T 块照常裁定；
      · 无 `id="sceneN"` 场景 div → 整体不适用（不同标记形态的项目不在本判据射程内）。

    存量探针（2026-10-26，全仓 72 份 index.html）：L2a/L2b/L3 零命中；L1 命中 1 份
    （某未发布草稿的 `#scene2` 在 z-index:2 上无隐藏声明、其 `.sc` 带不透底渐变 →
    封面退场后压在 `#scene1` 之上）。该件是未发布草稿，属判据抓到的真实缺陷，本批不改它。

    check_id: scene_insert（render 模式阻断；audit 模式降 warning）。
    """
    print("\n[7e/12] Scene Insert (hidden declaration, transition anchors, z-index order)")

    if not html_path.exists():
        r.error(f"HTML file not found: {html_path}", check_id="scene_insert")
        return

    content = html_path.read_text(encoding='utf-8')

    # ── 1. 场景 div：class 与内联 style ──
    divs = {}
    for m in re.finditer(r'<div\b([^>]*?)>', content):
        attrs = m.group(1)
        sid_m = re.search(r'id="scene(\d+)"', attrs)
        if not sid_m:
            continue
        cls = re.search(r'class="([^"]*)"', attrs)
        sty = re.search(r'style="([^"]*)"', attrs)
        divs[int(sid_m.group(1))] = (set((cls.group(1) if cls else "").split()),
                                     sty.group(1) if sty else "")
    if not divs:
        r.counts["scene_insert"] = {"scenes": 0, "l1": 0, "l2a": 0, "l2b": 0, "l3": 0}
        r.ok("无 `id=\"sceneN\"` 场景 div（不同标记形态的项目不在本判据射程内）",
             check_id="scene_insert")
        return

    # ── 2. CSS 面：`#sceneN` 节与 class 规则（注释先剥，`{ }` 在注释里会切错规则）──
    styles = "".join(re.findall(r'<style[^>]*>(.*?)</style>', content, re.DOTALL))
    styles = re.sub(r'/\*.*?\*/', '', styles, flags=re.DOTALL)
    id_rule, class_rule = {}, {}
    for sel_list, body in re.findall(r'([^{}]+)\{([^{}]*)\}', styles):
        for one in (s.strip() for s in sel_list.split(',')):
            m = re.fullmatch(r'#scene(\d+)', one)
            if m:
                k = int(m.group(1))
                id_rule[k] = id_rule.get(k, "") + ";" + body
                continue
            m = re.fullmatch(r'\.([A-Za-z_][\w-]*)', one)
            if m:
                class_rule[m.group(1)] = class_rule.get(m.group(1), "") + ";" + body

    HIDE = re.compile(r'opacity\s*:\s*0(?![.\d])|visibility\s*:\s*hidden'
                      r'|display\s*:\s*none')

    def _hidden(n):
        cls, sty = divs[n]
        if HIDE.search(id_rule.get(n, "")) or HIDE.search(sty):
            return True
        return any(HIDE.search(class_rule.get(c, "")) for c in cls)

    def _z(n):
        m = re.search(r'z-index\s*:\s*(-?\d+)', id_rule.get(n, "") + ";" + divs[n][1])
        return int(m.group(1)) if m else None

    cover = min(divs)
    others = sorted(n for n in divs if n != cover)
    zs = {n: _z(n) for n in divs}

    # 封面遮挡位：z-index 最低的非封面场。封面在其上且不透底，故它 t=0 时本就不可见。
    shadowed = None
    if others and zs[cover] is not None:
        cand = [n for n in others if zs[n] is not None]
        if cand:
            low = min(cand, key=lambda n: zs[n])
            if zs[cover] > zs[low]:
                shadowed = low

    # ── L1 隐藏声明 ──
    l1 = [n for n in others if n != shadowed and not _hidden(n)]
    for n in l1:
        r.error(
            f"#scene{n} 没有任何隐藏声明（`#scene{n}` CSS 节 / 该 div 内联 style / "
            f"class 规则三处都没有 opacity:0 或 visibility:hidden）——该场从 t=0 起常驻画面、"
            f"与其它场叠加。插入新场时最容易漏掉这一节",
            check_id="scene_insert")

    # ── 3. 脚本面：剥注释后按语句切 ──
    scripts = "".join(re.findall(r'<script[^>]*>(.*?)</script>', content, re.DOTALL))
    t_map = _parse_t_block(scripts)
    scripts = re.sub(r'/\*.*?\*/', '', scripts, flags=re.DOTALL)
    scripts = re.sub(r'^\s*//.*$', '', scripts, flags=re.M)
    stmts = [s for s in re.split(r'[;\n]', scripts) if s.strip()]

    def _refs(n):
        pat = re.compile(r'["\']#scene%d(?!\d)' % n)
        return [s for s in stmts if pat.search(s)]

    scene_keys = sorted(set(divs) | set(t_map))

    # ── L2a 转场锚（悬垂 / 晚锚且正位退场缺位）──
    # 晚锚本身不判错：存量两种写法并存——合法补刀（正位退场也在，再在更后边界压一次
    # opacity:0）与真实缺陷（旧场退场仍锚更后边界，新场插进序列后无人退出它）。
    l2a = []
    if t_map:
        for n in scene_keys:
            anchors = set()
            for s in _refs(n):
                anchors.update(int(x) for x in re.findall(r'T\.s(\d+)', s))
            for j in sorted(anchors):
                if j == 0:
                    continue          # T.s0＝封面边界（初始化位点），存量里常不声明该键
                if j not in t_map:
                    l2a.append((n, j, "悬垂：T 块里没有这一键（改号或删场的残留）"))
            late = sorted(j for j in anchors if j > n + 1 and j in t_map)
            if late and (n + 1) not in anchors:
                l2a.append((n, late[-1],
                            f"非紧邻边界且正位退场缺位（没锚在 T.s{n + 1}）"))
        for n, j, why in l2a:
            r.error(
                f"引用 #scene{n} 的转场语句锚在 T.s{j}——{why}。"
                f"该场边界应为 T.s{n}（进场）或 T.s{n + 1}（退场）",
                check_id="scene_insert")

    # ── L2b 孤立场 ──
    l2b = []
    if t_map:
        order = sorted(t_map)
        for n in order[1:-1]:
            if _refs(n):
                continue
            nb = [k for k in (n - 1, n + 1) if _refs(k)]
            if nb:
                l2b.append((n, nb))
        for n, nb in l2b:
            r.error(
                f"#scene{n} 没有任何转场语句（进/退两条都没有），而邻场 {nb} 有——"
                f"新场插进序列后没接上转场范式，它会从插入的那一刻起一直留在画面上",
                check_id="scene_insert")

    # ── L3 层序 ──
    l3 = [(n, zs[n]) for n in others if zs[n] is not None and zs[n] != n]
    for n, z in l3:
        r.error(
            f"#scene{n} 的 z-index 是 {z}，与场序 {n} 不一致——重排场景后层序没跟着改；"
            f"层序错位不报错，只会让整场被压在其它场下面",
            check_id="scene_insert")

    r.counts["scene_insert"] = {"scenes": len(divs), "l1": len(l1), "l2a": len(l2a),
                                "l2b": len(l2b), "l3": len(l3)}
    if not t_map:
        r.info("T 块取不到（`var T = {...}`）→ L2 两腿不适用：本件用数值锚或其它写法，"
               "转场锚无可核对；L1/L3 已照常裁定", check_id="scene_insert")
    if not (l1 or l2a or l2b or l3):
        r.ok(f"{len(divs)} 个场景三腿一致（隐藏声明 {len(others) - len(l1)}/"
             f"{len(others)}、转场锚{len(l2a)}处异常、孤立场{len(l2b)}处、层序{len(l3)}处）",
             check_id="scene_insert")


VISUAL_FORMS = ("cover", "cards", "flow", "stack", "cycle", "bars",
                "counters", "split", "text")


def check_visual_form(html_path: Path, cfg: dict, config_path, r: PreflightResult):
    """[7f] 承载形态声明闭环（**只 WARN 不阻断**，2026-11-11 复盘批）。

    存在理由（两次同一反馈，不是审美偏好）：2026-10-17 与 2026-11-11 用户先后点名
    "画面缺乏流程图等结构化表达"。第一次整改只写了形态库文档（HTML 基准 §4.8），
    未改默认骨架、未加填写位、未加声明-产出对撞，24 天后原样复发：复发片 11 个内容场
    8 场是卡片阵列，分镜声明的"循环图/计数器跳数"在 HTML 里分别是卡片与静态数字。
    本检查把**声明**（narration.json 逐场 `visual_form`，单一权威源）与**自报**
    （场景 div `data-form`）对撞，缺任一侧或两侧不一致即点名；并给出卡片阵列场占比。

    刻意 WARN 而非 ERROR：形态属观感取向（2026-10-10 常设裁定不为观感新增门禁），
    且存量项目无该字段，ERROR 会当场判红全部既有交付。占比只描述不裁定——
    与 frame_occupancy／choreography_profile 同一取舍。
    """
    print("\n[7f] Visual form declaration (narration visual_form ↔ data-form)")
    try:
        content = html_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        r.warn(f"承载形态核对取数断链：HTML 读不回（{e}）——不得读成已核对",
               check_id="visual_form")
        return
    try:
        import cue_resolve as _cr
    except ImportError as e:
        r.warn(f"承载形态核对取数断链：cue_resolve 模块取不回（{e}）——场景 id 归一无单源，"
               f"不得读成已核对", check_id="visual_form")
        return
    echoed, is_cover = {}, set()
    for m in re.finditer(r'<div\b([^>]*?)>', content):
        attrs = m.group(1)
        sid = re.search(r'data-scene-id="(s\d+)"', attrs)
        if not sid:
            continue
        key = _cr.normalize_scene_id(sid.group(1))
        fm = re.search(r'data-form="([^"]*)"', attrs)
        echoed[key] = fm.group(1) if fm else None
        if re.search(r'data-scene-entry="cover"', attrs):
            is_cover.add(key)
    try:
        scenes, _src = _script_env.resolve_narration_scenes(cfg or {}, config_path)
    except RuntimeError as e:
        r.warn(f"承载形态核对取数断链：narration 指针解析失败（{str(e)[:120]}）",
               check_id="visual_form")
        scenes = None
    declared = {}
    if scenes:
        for s in scenes:
            declared[_cr.normalize_scene_id(s.get("scene_id"))] = s.get("visual_form")
    if scenes is None and not echoed:
        r.warn("承载形态核对取数断链：narration 与 HTML 两侧都取不到——不得读成已核对",
               check_id="visual_form")
        return

    problems, census = [], {}
    # narration 的 scene_id 可以是数字（0 基或 1 基），HTML 写 sN——两侧都归一后才对得上
    def _order(k):
        return (0, int(k)) if k.isdigit() else (1, k)

    for sid in sorted(set(declared) | set(echoed), key=_order):
        label = f"s{sid}" if sid else "<无 scene_id>"
        d, e = declared.get(sid), echoed.get(sid)
        if sid in is_cover or d == "cover" or e == "cover":
            continue
        if d is None and e is None:
            problems.append(f"{label} 两侧都未声明承载形态（分镜阶段须先答\"这场画的是什么形\"）")
            continue
        elif d is None:
            problems.append(f"{label} HTML 自报 {e} 但 narration 无 visual_form（声明面缺位）")
        elif e is None:
            problems.append(f"{label} narration 声明 {d} 但场景 div 无 data-form（产出面未自报）")
        elif d != e:
            problems.append(f"{label} 声明 {d} ≠ 自报 {e}（分镜写的形与画出来的形不一致）")
        for v in (d, e):
            if v is not None and v not in VISUAL_FORMS:
                problems.append(f"{label} 形态名 {v} 不在合法集 {VISUAL_FORMS}")
        census[e or d] = census.get(e or d, 0) + 1
    for p in problems:
        r.warn(p, check_id="visual_form")
    n_content = sum(census.values())
    n_cards = census.get("cards", 0)
    share = round(n_cards / n_content, 3) if n_content else None
    r.counts["visual_form"] = {"scenes": n_content, "cards": n_cards,
                               "cards_share": share, "distribution": census,
                               "problems": len(problems)}
    dist = "／".join(f"{k}×{v}" for k, v in sorted(census.items())) or "无"
    if problems:
        print(f"  [WARN] {len(problems)} 处形态声明缺口；分布 {dist}；卡片阵列占比 {share}")
    else:
        r.ok(f"形态声明闭环：{n_content} 场，分布 {dist}，卡片阵列占比 {share}"
             f"（描述面，不裁定；占比高≠不合格，但须能在分镜审核时说出理由）",
             check_id="visual_form")


EMPHASIS_FORMS = ("chip", "callout", "hud")
# 契约元素（class 名单一权威源；骨架住 HTML 基准 §4.9，本处只认这三组）：
#   chip    → .kw-chip（关键词文本可取其自身或父元素）
#   callout → .callout 内含 .co-txt（引线可另用 SVG .leader，不强制）
#   hud     → .param-hud 内含 .hud-val[data-drive="<同场元素 id>"]
_EMPHASIS_CONTRACT = {"chip": ("kw-chip",), "callout": ("callout", "co-txt"),
                      "hud": ("param-hud", "hud-val")}


def _emphasis_list(value):
    """声明/自报归一：list/tuple/str → 去空白、小写、保序去重。

    非法名保留原样（不丢弃）——否则"写了拼错的形态名"会被静默洗成"没写"。
    """
    if value is None:
        return []
    items = value if isinstance(value, (list, tuple)) else str(value).split(",")
    out = []
    for x in items:
        x = str(x).strip().lower()
        if x and x not in out:
            out.append(x)
    return out


def _emphasis_scene_dom(content, norm_scene_id):
    """把 HTML 解析成场景子树：{归一 id: {node, echo, cover}}。

    只为本检查服务：契约元素须落在**该场子树内**，故必须真解析结构，不能按
    整份文本 grep——同名字符串出现在别的场里时，文本面判据会把"放错场"洗成通过。
    """
    from html.parser import HTMLParser

    class _N:
        __slots__ = ("tag", "attrs", "parent", "children", "text")

        def __init__(self, tag, attrs, parent):
            self.tag = tag
            self.attrs = attrs
            self.parent = parent
            self.children = []
            self.text = ""

    class _P(HTMLParser):
        VOID = {"img", "br", "hr", "input", "meta", "link", "source", "area",
                "base", "col", "embed", "param", "track", "wbr"}

        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.root = _N("#root", {}, None)
            self.cur = self.root
            self.nodes = []

        def handle_starttag(self, tag, attrs):
            n = _N(tag, {k: (v or "") for k, v in attrs}, self.cur)
            self.cur.children.append(n)
            self.nodes.append(n)
            if tag not in self.VOID:
                self.cur = n

        def handle_endtag(self, tag):
            node = self.cur
            while node is not None and node.tag != tag:
                node = node.parent
            if node is not None and node.parent is not None:
                self.cur = node.parent

        def handle_data(self, data):
            if data.strip():
                self.cur.text += data.strip()

    p = _P()
    p.feed(content)
    out = {}
    for n in p.nodes:
        if n.tag != "div" or "data-scene-id" not in n.attrs:
            continue
        key = norm_scene_id(n.attrs.get("data-scene-id"))
        out[key] = {"node": n,
                    "echo": _emphasis_list(n.attrs.get("data-emphasis")),
                    "cover": n.attrs.get("data-scene-entry") == "cover"}
    return out


def check_emphasis_forms(html_path: Path, cfg: dict, config_path, r: PreflightResult):
    """[7h] 强调形态验收（2026-11-21 借鉴批；**只 WARN 不阻断**）。

    存在理由：第三支参考片（参数化科普）的三件廉价写法——关键词白芯片高亮、
    图形引线标注、参数 HUD 数值联动——若不配验收位点，落进文档后与"没写"等价
    （2026-10-17 → 11-11 承载形态的教训：文档在位、逐场表无填写位、声明与产出
    无对撞，24 天后原样复发）。本检查把**声明**（narration.json 逐场
    `emphasis_forms`）与**自报**（场景 div `data-emphasis`）对撞，并核对契约元素
    真的落在**该场子树**里；chip 的关键词须出现在本场旁白（口画一致），hud 的
    数值须用 `data-drive` 指明它驱动的同场元素。

    刻意 WARN 而非 ERROR：形态属观感取向（2026-10-10 常设裁定不为观感新增门禁），
    且三形态本就是可选项、未声明合法。**边界**：静态面只证"形态在场、绑定指向
    在场"，不证"联动真的在动"——后者由作者在预览期核对（多点截图里 HUD 数值应变化）。
    """
    print("\n[7h] Emphasis forms (narration emphasis_forms ↔ data-emphasis ↔ 契约元素)")
    try:
        content = html_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        r.warn(f"强调形态核对取数断链：HTML 读不回（{e}）——不得读成已核对",
               check_id="emphasis_form")
        return
    try:
        import cue_resolve as _cr
    except ImportError as e:
        r.warn(f"强调形态核对取数断链：cue_resolve 模块取不回（{e}）——场景 id 归一无单源，"
               f"不得读成已核对", check_id="emphasis_form")
        return
    try:
        dom = _emphasis_scene_dom(content, _cr.normalize_scene_id)
    except Exception as e:                              # noqa: BLE001
        r.warn(f"强调形态核对取数断链：DOM 解析异常（{type(e).__name__}: {str(e)[:80]}）"
               f"——不得读成已核对", check_id="emphasis_form")
        return
    try:
        scenes, _src = _script_env.resolve_narration_scenes(cfg or {}, config_path)
    except RuntimeError as e:
        r.warn(f"强调形态核对取数断链：narration 指针解析失败（{str(e)[:120]}）"
               f"——声明面无从核对", check_id="emphasis_form")
        scenes = None
    declared, narr_by_id = {}, {}
    if scenes:
        for s in scenes:
            key = _cr.normalize_scene_id(s.get("scene_id"))
            declared[key] = _emphasis_list(s.get("emphasis_forms"))
            narr_by_id[key] = str(s.get("narration") or "")
    if scenes is None and not dom:
        r.warn("强调形态核对取数断链：narration 与 HTML 两侧都取不到——不得读成已核对",
               check_id="emphasis_form")
        return

    def _order(k):
        return (0, int(k)) if str(k).isdigit() else (1, str(k))

    def _cls(n):
        return (n.attrs.get("class") or "").split()

    def _desc(node):
        stack = list(node.children)
        while stack:
            n = stack.pop()
            yield n
            stack.extend(n.children)

    problems, census, n_decl = [], {}, 0
    for sid in sorted(set(declared) | set(dom), key=_order):
        info = dom.get(sid)
        label = f"s{sid}" if sid else "<无 scene_id>"
        if info and info["cover"]:
            continue
        d = declared.get(sid) or []
        e = info["echo"] if info else []
        narr = re.sub(r"\s+", "", narr_by_id.get(sid, ""))
        if not d and not e:
            continue
        if d:
            n_decl += 1
        for form in sorted(set(d) | set(e)):
            if form not in EMPHASIS_FORMS:
                problems.append(f"{label} 强调形态名 {form} 不在合法集 {EMPHASIS_FORMS}")
                continue
            census[form] = census.get(form, 0) + 1
        if scenes is not None:
            if d and not e:
                problems.append(f"{label} narration 声明 {d} 但场景 div 无 data-emphasis"
                                f"（产出面未自报）")
            elif e and not d:
                problems.append(f"{label} HTML 自报 {e} 但 narration 无 emphasis_forms"
                                f"（声明面缺位）")
            elif set(d) != set(e):
                problems.append(f"{label} 声明 {d} ≠ 自报 {e}"
                                f"（分镜写的强调形态与画出来的不一致）")
        if info is None:
            problems.append(f"{label} 有声明但 HTML 里找不到该场 div（产出面缺场）")
            continue
        node = info["node"]
        ids_in_scene = {node.attrs.get("id")} if node.attrs.get("id") else set()
        ids_in_scene |= {n.attrs.get("id") for n in _desc(node) if n.attrs.get("id")}
        forms_here = [f for f in sorted(set(d) | set(e)) if f in EMPHASIS_FORMS]
        if "chip" in forms_here:
            chips = [n for n in _desc(node) if "kw-chip" in _cls(n)]
            if not chips:
                problems.append(f"{label} 声明 chip 但场景内无 .kw-chip（形态未落到产出）")
            for c in chips:
                txt = (c.text or (c.parent.text if c.parent else "") or "").strip()
                if not txt:
                    problems.append(f"{label} .kw-chip 未带关键词文本（芯片无对象）")
                elif narr and re.sub(r"\s+", "", txt) not in narr:
                    problems.append(f"{label} 关键词「{txt}」不在本场旁白里（口画不一致）")
        if "callout" in forms_here:
            cos = [n for n in _desc(node) if "callout" in _cls(n)]
            if not cos:
                problems.append(f"{label} 声明 callout 但场景内无 .callout（形态未落到产出）")
            elif not any("co-txt" in _cls(m) for c in cos for m in _desc(c)):
                problems.append(f"{label} .callout 缺 .co-txt（标注无文字）")
        if "hud" in forms_here:
            huds = [n for n in _desc(node) if "param-hud" in _cls(n)]
            vals = [v for h in huds for v in _desc(h) if "hud-val" in _cls(v)]
            if not huds:
                problems.append(f"{label} 声明 hud 但场景内无 .param-hud（形态未落到产出）")
            elif not vals:
                problems.append(f"{label} .param-hud 缺 .hud-val（无数值读出）")
            for v in vals:
                drive = (v.attrs.get("data-drive") or "").strip()
                if not drive:
                    problems.append(f"{label} .hud-val 无 data-drive"
                                    f"（数值未声明它驱动的图形元素，联动无从核对）")
                elif drive not in ids_in_scene:
                    problems.append(f"{label} .hud-val 的 data-drive=\"{drive}\" 不在本场"
                                    f"（驱动目标须与数值同场）")

    n_scenes = sum(1 for k in dom if not dom[k]["cover"])
    r.counts["emphasis_form"] = {"scenes": n_scenes, "declared_scenes": n_decl,
                                 "declared_available": scenes is not None,
                                 "forms": census, "problems": len(problems)}
    dist = "／".join(f"{k}×{v}" for k, v in sorted(census.items())) or "无"
    if problems:
        for p in problems:
            r.warn(p, check_id="emphasis_form")
        print(f"  [WARN] {len(problems)} 处强调形态缺口；分布 {dist}")
    elif scenes is None:
        # 声明面取数断链：只核对了自报面与契约元素，不得写成 OK（A06 同族）
        print(f"  [INFO] 声明面取数断链，仅核对自报面；分布 {dist}——不得读成已核对")
    else:
        r.ok(f"强调形态核对：{n_decl} 场声明、分布 {dist}"
             f"（三形态可选；静态面只证形态在场与绑定指向，不证联动真的在动）",
             check_id="emphasis_form")


# check 7i 取数面：字符串字面量里的 `#sN`，且其后紧跟空白或组合符（场景根/后代用法）。
# 紧邻引号/短横等的形态（prodEntry("#s1")、`#s1-tag`）不是场景根选择器，lookahead 天然排除。
_SCENE_ROOT_SELECTOR_RE = re.compile(r"""["'`](#s\d+)(?=[\s>+~])""")
# 模板/变量形态（`#s${n} .x`）静态不可解析：只计数并点名，不阻断。
_SCENE_ROOT_TEMPLATE_RE = re.compile(r"#s(?:\{|\$\{)")


def check_scene_root_selectors(html_path: Path, r: PreflightResult):
    """[7i] 场景根选择器解析（2026-11-21 选择器误写批；ERROR，入 RENDER_CRITICAL_CHECKS）。

    存在理由（本项目实证）：三形态静态门禁（7h）全绿、预览全绿，但作者把场景根写成
    "#sN"（元素 id 实为 "sceneN"）——chip 宽 0、HUD 数值与条形不动，成片零联动。
    静态面只证元素在场，证不了选择器能解析。本检查抽出字符串字面量里 `#sN` + 空白/
    组合符的用法，逐条要求解析到页面元素 id（html.parser 收集的 id 集合）。

    边界：只判静态可解析性。`#sN` 紧邻引号（前缀参数）不是选择器，不判；模板/变量
    形态计 unparsed 不阻断；一条都没抽到时打印扫描数 0 并写明不适用，**不得读成通过**。
    """
    print("\n[7i/12] Scene-root selector resolution (\"#sN …\" ↔ 页面元素 id)")
    from html.parser import HTMLParser

    try:
        raw = html_path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        r.error(f"场景根选择器核对取数断链：HTML 读不回（{e}）——预检是阻断位点，"
                f"不得静默降级", check_id="scene_root_selector")
        return

    # 剥 HTML 注释但保留行号（整块替换为等量换行）：注释里的示例选择器不是代码
    content = re.sub(r"<!--.*?-->",
                     lambda m: "\n" * m.group(0).count("\n"),
                     raw, flags=re.DOTALL)

    class _Ids(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.ids = set()

        def handle_starttag(self, tag, attrs):
            for k, v in attrs:
                if k == "id" and v and v.strip():
                    self.ids.add(v.strip())

    try:
        p = _Ids()
        p.feed(content)
        p.close()
        ids = p.ids
    except Exception as e:                              # noqa: BLE001
        r.error(f"场景根选择器核对取数断链：DOM 解析异常"
                f"（{type(e).__name__}: {str(e)[:80]}）——预检是阻断位点，不得静默降级",
                check_id="scene_root_selector")
        return

    def _line(pos):
        return content.count("\n", 0, pos) + 1

    selectors = list(_SCENE_ROOT_SELECTOR_RE.finditer(content))
    templates = list(_SCENE_ROOT_TEMPLATE_RE.finditer(content))
    unresolved = []
    for m in selectors:
        if m.group(1)[1:] in ids:
            continue
        unresolved.append((m.group(1), _line(m.start())))

    r.counts["scene_root_selector"] = {
        "selectors": len(selectors),
        "resolved": len(selectors) - len(unresolved),
        "unresolved": len(unresolved),
        "unparsed": len(templates),
        "applicable": bool(selectors),
    }
    for sid, line in unresolved:
        r.error(f"{sid} 选择器在页面无对应 id（{html_path.name}:{line}）——JS 选择器"
                f"解析不到，动画/联动会对空元素执行（静态在场 ≠ 可解析）",
                check_id="scene_root_selector")
    if templates:
        where = "、".join(f"行{_line(m.start())}" for m in templates[:5])
        r.info(f"场景根选择器 {len(templates)} 处为模板/变量形态（{where}）"
               f"——静态不可解析，计入未解析数、不阻断", check_id="scene_root_selector")
    if not selectors:
        if templates:
            print(f"  [INFO] 抽出 0 条可静态解析的场景根选择器（模板/变量形态 "
                  f"{len(templates)} 处）——无从核对，不得读成通过")
        else:
            print("  [INFO] 扫描数 0：本检查无对象（页面无 \"#sN …\" 选择器字面量）"
                  "——不适用，不得读成通过")
        return
    if unresolved:
        print(f"  [FAIL] 抽出 {len(selectors)} 条场景根选择器，"
              f"{len(unresolved)} 条解析不到")
    else:
        r.ok(f"场景根选择器核对：抽出 {len(selectors)} 条、全部解析到页面元素 id"
             f"（模板形态 {len(templates)} 处未计入）", check_id="scene_root_selector")


def check_design_rules(html_path: Path, r: PreflightResult):
    """Check for known design anti-patterns that cause visual quality issues."""
    print("\n[8/12] Design Rules")
    content = html_path.read_text(encoding='utf-8')

    # Rule 1: Independent gsap.timeline() — seek-and-capture mode ignores it
    indep = re.findall(r'var\s+(?!tl\b)\w+\s*=\s*gsap\.timeline\(\)', content)
    if indep:
        r.error(f"Independent gsap.timeline() found ({len(indep)}) — "
                f"seek-and-capture mode ignores it, must merge into main tl",
                check_id="design_rules")

    # Rule 2: scene1+ must have opacity:0 initial value (prevents overlap)
    for i in range(1, 20):
        m = re.search(rf'#scene{i}\{{([^}}]*)\}}', content)
        if m:
            css = m.group(1)
            if not re.search(r'opacity:\s*0(?![.\d])', css):
                r.error(f"#scene{i} missing opacity:0 — may overlap with previous scene",
                        check_id="design_rules")

    # Rule 3: <img> max-height < 500px — diagram likely unreadable
    for m in re.finditer(r'<img[^>]*max-height:\s*(\d+)px', content):
        h = int(m.group(1))
        if h < 500:
            r.warn(f"<img> max-height={h}px < 500 — may be unreadable, consider HTML/CSS")

    # Rule 4: .sc padding too large — causes excessive whitespace
    sc = re.search(r'\.sc\{[^}]*padding:\s*(\d+)px\s+(\d+)px', content)
    if sc:
        top, side = int(sc.group(1)), int(sc.group(2))
        if top > 60 or side > 130:
            r.warn(f".sc padding too large (top={top}px, side={side}px) — may cause excessive whitespace")


def check_animation_density(html_path: Path, cfg: dict, r: PreflightResult):
    """Adaptive animation density check — flag 'animation deserts' before they waste a render.

    Thresholds adapt to video characteristics:
      - Short videos (<120s): max desert 20s, min density 2 events/10s
      - Medium videos (120-300s): max desert 30s, min density 1.5 events/10s
      - Long videos (>300s): max desert 40s, min density 1 event/10s

    This prevents the most common quality failure: long stretches of static content.
    """
    print("\n[9/12] Animation Density (Adaptive)")
    content = html_path.read_text(encoding='utf-8')

    # Extract video duration
    video_dur = cfg.get('video_duration', 0)
    if video_dur <= 0:
        dur_match = re.search(r'data-duration="(\d+(?:\.\d+)?)"', content)
        if dur_match:
            video_dur = float(dur_match.group(1))
    if video_dur <= 0:
        r.warn("Cannot determine video duration — skipping density check")
        return

    # Extract all GSAP timestamps from the main timeline script
    script_match = re.search(r'<script>(.*?)</script>', content, re.DOTALL)
    if not script_match:
        r.warn("No <script> block found — cannot analyze animation density")
        return

    script = script_match.group(1)

    # Parse T-block if present (structured timeline)
    t_map = _parse_t_block(script)

    # Extract all GSAP timestamps — resolves both numeric literals and T-block expressions
    time_entries = _resolve_script_times(script, t_map)
    timestamps = sorted(set(t for t, _ in time_entries))

    if len(timestamps) < 3:
        r.warn(f"Only {len(timestamps)} animation timestamps found — video may lack motion")
        return

    # Determine adaptive thresholds
    scene_count = len(cfg.get('scenes', []))
    if video_dur > 300:
        max_desert = 40  # seconds
        min_density = 1.0  # events per 10s
    elif video_dur > 120:
        max_desert = 30
        min_density = 1.5
    else:
        max_desert = 20
        min_density = 2.0

    # Calculate animation deserts (gaps between consecutive timestamps)
    deserts = []
    for i in range(len(timestamps) - 1):
        gap = timestamps[i + 1] - timestamps[i]
        if gap > max_desert:
            deserts.append((timestamps[i], timestamps[i + 1], gap))

    # Calculate overall density
    actual_density = len(timestamps) / (video_dur / 10)
    overall_density = round(actual_density, 1)

    if deserts:
        for start, end, gap in deserts:
            # Map timestamp to scene for helpful error message
            scene_label = f"t={start:.0f}s-{end:.0f}s"
            r.warn(
                f"Animation desert: {scene_label} ({gap:.0f}s gap, "
                f"threshold={max_desert}s) — add motion events or sub-scenes"
            )
    else:
        r.ok(f"No animation deserts (max gap < {max_desert}s)")

    if overall_density < min_density:
        r.warn(
            f"Low animation density: {overall_density} events/10s "
            f"(min={min_density}, {len(timestamps)} events over {video_dur:.0f}s)"
        )
    else:
        r.ok(f"Animation density: {overall_density} events/10s ({len(timestamps)} events)")

    print(f"  Adaptive thresholds: max_desert={max_desert}s, min_density={min_density}/10s "
          f"(video={video_dur:.0f}s, {scene_count} scenes)")


def check_placeholder_images(html_path: Path, r: PreflightResult):
    """Detect placeholder content that should have been replaced with real assets.

    Catches:
    - [Image], [图片], [Photo] bracket placeholders
    - placeholder/lorem ipsum text
    - empty src="" attributes
    - data URI images (base64 placeholders)
    """
    print("\n[10/12] Placeholder Detection")
    content = html_path.read_text(encoding='utf-8')

    # Track if any placeholders found
    found_any = False

    # Bracket placeholders in text content
    bracket_patterns = [
        (r'\[Image\]', '[Image] placeholder'),
        (r'\[image\]', '[image] placeholder'),
        (r'\[\u56fe\u7247\]', '[图片] placeholder'),  # [图片]
        (r'\[Photo\]', '[Photo] placeholder'),
        (r'\[photo\]', '[photo] placeholder'),
        (r'\[INSERT', '[INSERT...] placeholder'),
        (r'\[TODO', '[TODO...] placeholder'),
    ]
    for pat, label in bracket_patterns:
        matches = re.findall(pat, content)
        if matches:
            r.error(f"{label} found ({len(matches)} occurrence(s)) — replace with real content", check_id="placeholder")
            found_any = True

    # Empty src attributes
    empty_src = re.findall(r'src="\s*"', content)
    if empty_src:
        r.error(f"Empty src=\"\" found ({len(empty_src)} occurrence(s)) — must reference real files", check_id="placeholder")
        found_any = True

    # data: URI images (base64 placeholders)
    data_uris = re.findall(r'src="data:image/', content)
    if data_uris:
        r.error(f"data: URI images found ({len(data_uris)}) — use real image files, not inline base64", check_id="placeholder")
        found_any = True

    # Placeholder text patterns
    placeholder_text = re.findall(r'lorem ipsum|placeholder|TODO:|FIXME:', content, re.IGNORECASE)
    if placeholder_text:
        r.error(f"Placeholder text found ({len(placeholder_text)} occurrence(s)): "
                f"{placeholder_text[:5]}", check_id="placeholder")
        found_any = True

    if not found_any:
        r.ok("No placeholder content detected")


def check_image_clarity(html_path: Path, r: PreflightResult):
    """Check critical images have reasonable file sizes (proxy for clarity).
    
    Critical images (decision tree, curves, matrices) must be large enough
    to contain readable detail (> 100KB) and not excessively large (< 5MB).
    """
    critical_images = {
        'S6_decision_tree.png': (100000, 5000000),  # min, max bytes
        'S4_stress_strain_curve.png': (80000, 3000000),
        'S4_cost_performance_matrix.png': (80000, 3000000)
    }
    materials_dir = html_path.parent / "assets" / "materials"
    
    checked_any = False
    for img_name, (min_size, max_size) in critical_images.items():
        img_path = materials_dir / img_name
        # rule: critical_image_size
        size_check = uv.check_file_size_range(img_path, min_bytes=min_size, max_bytes=max_size)
        if size_check.data["exists"]:
            checked_any = True
            size = size_check.data["size_bytes"]
            if size_check.data["too_small"]:
                r.error(f"Image likely too small/unclear: {img_name} ({size//1000}KB, expected >{min_size//1000}KB)", 
                       check_id="image_clarity")
            elif size_check.data["too_large"]:
                r.warn(f"Image quite large: {img_name} ({size//1000}KB, limit ~{max_size//1024//1024}MB)", 
                         check_id="image_clarity")
            else:
                r.ok(f"Image {img_name}: {size//1000}KB (acceptable)")
        # Note: Don't error if image missing - that's caught by check_image_refs
    
    if not checked_any:
        r.warn("No critical images found to check clarity", check_id="image_clarity",
               profile_exempt=True)


def check_subtitle_safe_zone(html_path: Path, r: PreflightResult):
    """Verify subtitle safety zone is properly configured in every scene.

    Each scene <div id="sceneN"> must contain:
    - A <div class="subtitle-safe"> element
    - The .sc container must have overflow:hidden (physical barrier)

    The --safe-zone-height CSS variable must be defined and referenced.
    """
    print("\n[11/12] Subtitle Safety Zone")
    content = html_path.read_text(encoding='utf-8')

    # Check --safe-zone-height CSS variable exists
    safe_var = re.search(r'--safe-zone-height\s*:\s*(\d+)px', content)
    if safe_var:
        safe_height = int(safe_var.group(1))
        r.ok(f"--safe-zone-height = {safe_height}px")
    else:
        r.warn("--safe-zone-height CSS variable not found — recommended for unified safe zone management")

    # Find all scene IDs
    scene_ids = sorted(set(int(m) for m in re.findall(r'id="scene(\d+)"', content)))
    if not scene_ids:
        r.warn("No scene IDs found — skipping safe zone check")
        return

    missing_safe_div = []
    for sid in scene_ids:
        # Extract scene block (from <div id="sceneN" to next scene or end)
        scene_match = re.search(
            rf'<div\s+id="scene{sid}"[^>]*>(.*?)(?=<div\s+id="scene\d+"|$)',
            content, re.DOTALL
        )
        if scene_match:
            scene_block = scene_match.group(1)
            if 'subtitle-safe' not in scene_block:
                missing_safe_div.append(sid)

    if missing_safe_div:
        r.error(
            f"Scenes {missing_safe_div} missing <div class=\"subtitle-safe\"> — "
            f"subtitles will overlap with scene content",
            check_id="subtitle_safe"
        )
    else:
        r.ok(f"All {len(scene_ids)} scenes have subtitle-safe div")

    # Check .sc has overflow:hidden
    sc_overflow = re.search(r'\.sc\s*\{[^}]*overflow\s*:\s*hidden', content)
    if sc_overflow:
        r.ok(".sc has overflow:hidden (physical barrier active)")
    else:
        r.warn(".sc missing overflow:hidden — content may spill into subtitle area")


def check_narration_digits(cfg: dict, r: PreflightResult):
    """Enforce AGENTS.md 数字规范: narration must use Arabic digits for
    quantitative values. Chinese numerals only allowed in idioms / ordinals
    (whitelist maintained in config/quality/narration_digits_rules.json).

    Runs on the parsed config dict — before render, before TTS. Any hit fails
    the render-mode gate; audit mode downgrades to a warning.
    """
    print("\n[13/14] Narration Digit Normalization (Arabic digits for quantities)")
    if not cfg:
        r.warn("Skipped — no config loaded", check_id="narration_digits")
        return

    findings = _lint_scan_config(cfg)
    if not findings:
        r.ok("All narration uses Arabic digits for quantitative values",
             check_id="narration_digits")
        return

    for f in findings:
        r.error(
            f"{f.scope}: 命中 “{f.matched}” — 上下文 “…{f.context}…” — {f.suggestion}",
            check_id="narration_digits",
        )


def check_pause_declarations(cfg: dict, r: PreflightResult):
    """[13b] 停顿声明复核（2026-10-13 停顿可控性接入批）。

    位点价值＝在花钱之前判：本检查跑在 TTS 步之前，而声明越界 / 锚词定位不到 /
    引擎不支持 这些形态在 TTS 步炸即是白扣一轮账号余额（缓存被清后）。
    判据本体不住这里——**与生效路径同一个裁定源** `pause_marks.plan_scene`，
    预检只是把它对每场的抛错形态翻译成 check_id="pause_declaration" 的
    ERROR/WARN 面（两处各写一套阈值即 A06 同族的第二判据面，禁止）。

    旁白面读 cfg['scenes']（narration_source 已由 check_json_config 解析进该面，
    与 cue_declaration 同一处置——两处解析即两套口径）。

    引擎名与开关的读取在本函数内镜像 enhance 的口径（顶层 + audio 对象覆盖）：
    in-process 导入 enhance_video_audio 会把脚本级模块初始化拉进预检，代价大于
    这十几行镜像；等价性由用例95 的双向夹具锁定（同一组值两路读结果必须相同），
    与 check_json_config 镜像 narration_source 解析顺序、以用例18 锁定同判据。
    """
    print("\n[13b/15] Pause declarations (pause_marks → CosyVoice <break>)")
    if not cfg:
        r.warn("Skipped — no config loaded", check_id="pause_declaration")
        return

    try:
        import pause_marks as _pm
    except (ImportError, RuntimeError) as e:   # pause_marks 顶部取不回 cue_resolve 即 RuntimeError
        r.error(f"停顿声明复核未执行：pause_marks 模块取不回（{e}）——"
                "锚词定位与归一化不得另起一套口径，本项无从核对即 ERROR",
                check_id="pause_declaration")
        return

    scenes = [s for s in (cfg.get("scenes") or []) if isinstance(s, dict)]
    decl_map = {str(s.get("scene_id")): s.get("pause_marks")
                for s in scenes if s.get("pause_marks")}

    # —— 开关与引擎（镜像 enhance 口径，见 docstring 限定）——
    def _as_bool(v, default):
        if v is None:
            return default
        if isinstance(v, bool):
            return v
        if isinstance(v, str):
            return v.strip().lower() not in ("false", "0", "no", "off", "")
        return bool(v)

    auto_raw = cfg.get("pause_auto_enabled")
    if auto_raw is None and isinstance(cfg.get("audio"), dict):
        auto_raw = cfg["audio"].get("pause_auto_enabled")
    auto_on = _as_bool(auto_raw, False)

    # 缺省值从 _script_env 取（与 enhance_video_audio 同一权威源）：此处若各写一份
    # 字面量，改缺省时漏改这一处，预检就会对"引擎支不支持 <break>"给出相反结论。
    engine = str(cfg.get("tts_engine", _script_env.DEFAULT_TTS_ENGINE)
                 or _script_env.DEFAULT_TTS_ENGINE).lower()
    if isinstance(cfg.get("audio"), dict) and 'engine' in cfg["audio"]:
        engine = str(cfg["audio"]["engine"]).lower()

    tts_on = _as_bool(cfg.get("tts_enabled"), True)
    if isinstance(cfg.get("audio"), dict):
        tts_on = _as_bool(cfg["audio"].get("tts_enabled", cfg.get("tts_enabled")), True)

    n_decl = sum(len(v) for v in decl_map.values())
    if not decl_map and not auto_on:
        # 无声明是合法常态（本机制缺省关闭），记 OK 留正证据而非"无记录"
        r.ok(f"无停顿声明，自动插缺省关闭（扫过 {len(scenes)} 场）",
             check_id="pause_declaration")
        return

    # 规则文件只在有人点名停顿时才读——存量项目不因规则断链被本项误伤
    # （enhance 侧 _scene_pause_plan 的短路条件与此逐字对齐）。
    try:
        rules = _pm.load_rules()
    except _pm.PausePlanError as e:
        r.error(str(e), check_id="pause_declaration")
        return

    problems = 0
    supported = engine in rules["engines"]
    if auto_on and not supported and not decl_map:
        # 自动开着但引擎不支持：plan_scene 对"无声明+不支持引擎"返回恒等计划，
        # 机器一声不响——作者以为开了自动补停顿，实际零动作。WARN 不 ERROR：
        # 该组合无破坏性（与声明在场即 ERROR 相对）。
        r.warn(f"pause_auto_enabled=true 但引擎 {engine!r} 不在支持清单 "
               f"{rules['engines']!r}——本机制对本项目零动作，不构成缺陷但作者应知情",
               check_id="pause_declaration")

    for s in scenes:
        sid = str(s.get("scene_id"))
        text = s.get("narration") or ""
        if isinstance(text, list):
            text = "".join(text)
        decls = decl_map.get(sid) or []
        if not decls and not auto_on:
            continue
        if not tts_on and decls:
            r.error(f"场 {sid}: tts_enabled=false 但声明了 {len(decls)} 处停顿——"
                    "无 TTS 则停顿永不发生，声明在此项目形态下是假的控制面。"
                    "请删除声明或恢复旁白。", check_id="pause_declaration")
            problems += 1
            continue
        # 尖括号两形态判据（有包裹→整调用 400；无包裹→被当文字念出且门禁读不出）。
        # will_wrap 取"将被包裹"的保守归因：声明在场或自动开启即可能进 SSML 分支。
        try:
            _pm.check_angle_brackets(text, will_wrap=bool(decls) or (auto_on and supported))
        except _pm.PausePlanError as e:
            r.error(f"场 {sid}: {e}", check_id="pause_declaration")
            problems += 1
            continue
        try:
            plan = _pm.plan_scene(
                text, decls, rules, engine=engine,
                enabled=bool(auto_on and supported),
                auto_decls=_pm.auto_candidates(text, rules) if auto_on else None)
        except _pm.PausePlanError as e:
            r.error(f"场 {sid}: {e}", check_id="pause_declaration")
            problems += 1
            continue
        for note in plan.get("notes") or []:
            r.warn(f"场 {sid}: {note}", check_id="pause_declaration")

    if problems == 0 and n_decl:
        r.ok(f"停顿声明全部可执行：{n_decl} 条（{len(decl_map)} 场），"
             f"引擎 {engine!r} 在支持清单内；自动插{'开' if auto_on else '关'}",
             check_id="pause_declaration")
    elif problems == 0:
        r.ok(f"无作者声明；自动插开（引擎 {engine!r}），形状候选按规则可执行",
             check_id="pause_declaration")


def _div_block(content: str, open_tag: str) -> str:
    """返回从 open_tag 起、按 &lt;div&gt;/&lt;/div&gt; 配平闭合的整段 HTML（找不到返回 ""）。

    嵌套子 div（如 .tags 内的 .tag）会让 `.*?</div>` 非贪婪匹配在第一个子元素处截断，
    凡需读取"容器 + 全部子元素"的判据都必须走这里。
    """
    start = content.find(open_tag)
    if start < 0:
        return ""
    depth, pos = 0, start
    while pos < len(content):
        nxt_open = content.find("<div", pos)
        nxt_close = content.find("</div>", pos)
        if nxt_close < 0:
            return ""
        if 0 <= nxt_open < nxt_close:
            depth += 1
            pos = nxt_open + 4
        else:
            depth -= 1
            pos = nxt_close + 6
            if depth == 0:
                return content[start:pos]
    return ""


def _num_tokens(text: str) -> set:
    """屏显/溯源文本中的阿拉伯数字串（含小数）。"""
    return set(re.findall(r'\d+(?:\.\d+)?', text or ""))


def _quant_tokens(text: str) -> set:
    """需要溯源的数字：剔除公历日期（"9 月 1 日"/"3 号"属日历引用而非量化指标）。"""
    t = re.sub(r'\d+(?:\.\d+)?\s*(?=[月日号])', '', text or "")
    return _num_tokens(t)


def check_content_facts(project_dir: Path, cfg: dict, r: PreflightResult):
    """[13c] 内容事实台账（内容溯源面，2026-11-07 借鉴批）。

    存在理由：本仓门禁全量在技术正确性面（指纹、四态、交付槽位、媒体终检），
    没有一条问"这句话凭什么这么说"。旁白里的参数、结论只要字幕不溢出、时长不超
    预算，就没有任何机算面能发现它无出处。

    判据本体住 `content_facts_gate`（借鉴 vibe-knowledge 的 check.py 33 条中
    可机算的部分：快照哈希、引文逐字命中、来源等级、数字挂事实、状态有说明；
    可选 visual_bindings 与项目 HTML 逐行对撞），
    本函数只做三件事：定位台账、把四态翻成预检面、把读数印出来——阈值一律不在
    此处重写（两处各写一套即 A06 同族）。

    声明面：config 顶层 `content_facts`（相对项目目录）；未声明回 `facts.json`。
    两者都不在位 → INFO 跳过（**不阻断**），且必须印出"未测"字样——不得让
    "没声明"读成"检查通过"。
    """
    print("\n[13c] Content facts ledger (旁白事实台账 — 内容溯源面)")
    if not cfg:
        r.warn("Skipped — no config loaded", check_id="content_facts")
        return
    try:
        import content_facts_gate as _cf_gate
    except Exception as e:
        r.error(f"事实台账门禁模块取不回：{e}——不可判为通过",
                check_id="content_facts")
        return
    try:
        rules = _cf_gate.load_rules()
    except _cf_gate.RulesBroken as e:
        r.error(f"事实台账判据断链：{e}", check_id="content_facts")
        return

    declared = cfg.get(rules.get("facts_config_key") or "content_facts")
    if declared:
        facts_path = Path(str(declared))
        if not facts_path.is_absolute():
            facts_path = project_dir / facts_path
    else:
        facts_path = project_dir / str(rules.get("default_filename") or "facts.json")

    scenes = [(str(s.get("scene_id")), str(s.get("narration") or ""))
              for s in (cfg.get("scenes") or []) if isinstance(s, dict)]
    res = _cf_gate.check(facts_path, scenes, rules, html_path=project_dir / "index.html",
                         project_name=project_dir.name)
    counts = res["counts"]
    gsmod = _cf_gate.gs

    if res["status"] == gsmod.NOT_APPLICABLE:
        r.info(f"未声明事实台账（{facts_path.name} 不在位）——本项未测，"
               "不得读成已检查且干净", check_id="content_facts")
        return
    if res["status"] == gsmod.UNTESTED:
        for u in res["untested"]:
            r.error(f"未测：{u}", check_id="content_facts")
        return
    for v in res["violations"]:
        r.error(v, check_id="content_facts")
    if res["status"] == gsmod.PASS:
        visual = (f"／画面绑定 {counts['visual_rows_verified']}/{counts['visual_rows']} 行"
                  if counts.get("visual_bindings") else "")
        mech = (f"／机制来源受检 {counts['mechanism_checked']} 条"
                f"（存量宽免 {counts['mechanism_grandfathered']}）"
                if counts.get("mechanism_checked") or counts.get("mechanism_grandfathered") else "")
        r.ok(f"事实台账自洽：来源 {counts['sources']}／事实 {counts['facts']}／"
             f"快照哈希 {counts['snapshots_verified']}／引文命中 {counts['quotes_verified']}／"
             f"旁白数字 {counts['numbers_sourced']}/{counts['numbers_in_narration']} 有出处"
             f"{mech}{visual}",
             check_id="content_facts")


def check_alignment_model_cache(cfg: dict, r: PreflightResult):
    """ASR 强制对齐模型缓存预检 —— **只告警，绝不阻断**。

    为什么值得在渲染前喊一声：HF_HUB_OFFLINE=1 下缓存缺位时 load_align_model 返回
    None，_build_timeline_manifest 会把**整项目**句级时间戳落到 punct-gap 一级降级链，
    当轮只有一行 WARN 且终检照常通过（2026-09-18 那版交付即在交付后普查时才归因）。
    降级本身是离线环境的合法路径、成片并非不合格，所以这里不 error()——拦渲染等于
    把设计内链路判成缺陷；但让操作者在数十分钟渲染**之前**就知道本轮走哪条链，
    交付侧的机器裁定见 media_qa_gate.subtitle_timestamp_source。
    """
    print("\nAlignment Model Cache (faster-whisper 强制对齐可用性预检)")
    if str(cfg.get("tts_enabled", "true")).strip().lower() in ("false", "0", "no"):
        r.info("tts_enabled=false（纯 BGM 无旁白）— 不涉句级对齐，跳过",
               check_id="align_model_cache")
        return
    try:
        from _forced_align import align_model_cache_ready, MODEL_REPO_ID
    except ImportError as e:
        r.warn(f"无法导入 _forced_align 探测模型缓存: {e}", check_id="align_model_cache")
        return
    ready, detail = align_model_cache_ready()
    if ready:
        r.ok(f"强制对齐模型缓存就位（{MODEL_REPO_ID}）", check_id="align_model_cache")
    else:
        r.warn(f"强制对齐模型缓存缺失（{MODEL_REPO_ID}：{detail}）→ 本轮 TTS 步骤的 "
               f"load_align_model 必失败，整项目字幕时间戳将走 punct-gap 一级降级链"
               f"（设计内合法路径，不阻断渲染；成片终检 subtitle_timestamp_source 会判 "
               f"UNTESTED，需 --accept-media-untested 知情放行并留痕）",
               check_id="align_model_cache")


def check_asset_signoff(project_dir: Path, cfg: dict, html_path: Path, r: PreflightResult):
    """位点1（素材/文案人工签认单）消费门禁。

    判据源是项目目录下的 `素材确认单.json`：人工在位点1 逐场确认的图片选用、屏显文案、
    量化标签与数据溯源。该文件一旦存在即视为权威——屏显与旁白必须与它逐字一致，
    否则签认失效（"确认过的东西"和"最终播出的东西"分叉）。

    触发设计：无该文件的项目记 INFO 跳过（不是所有项目都走位点1），不做 opt-in 开关、
    不硬编码项目名单——存在即强制，与 narration_source 指针同一判据形态。

    核验面：
      1 场景覆盖：确认单场景 == HTML 场景（cover scene0 除外）
      2 素材：选用素材 display_target == data-scene-assets 且逐个在盘
      3 旁白：narration_source 解析出的 narration == 确认单「旁白文案」（逐字）
      4 类型：确认单「场景类型」== HTML S-block 同场 type
      5 溯源：屏显数字（量化标签 + 画面文案）逐个可在本场「数据点」中找到；公历日期豁免
      6 屏显文本：卡片名称行/标签 pill、hero 标题与行条、stats 数字、收尾品牌带
        —— 按元素在位与否自适应（模板无关），在位即逐字比对
    """
    print("\n[14/14] Asset sign-off (素材确认单) — 位点1 签认一致性")
    sheet_path = project_dir / "素材确认单.json"
    if not sheet_path.exists():
        r.info("无 素材确认单.json — 该项目未走位点1 签认，跳过", check_id="asset_signoff")
        return
    if not html_path.exists():
        r.error(f"素材确认单在位但 HTML 缺失：{html_path}", check_id="asset_signoff")
        return

    try:
        sheet = json.loads(sheet_path.read_text(encoding='utf-8'))
    except (json.JSONDecodeError, ValueError) as e:
        r.error(f"素材确认单.json 解析失败: {e}", check_id="asset_signoff")
        return
    scenes = sheet.get("场景")
    if not isinstance(scenes, list) or not scenes:
        r.error("素材确认单.json 无有效 '场景' 列表", check_id="asset_signoff")
        return

    content = html_path.read_text(encoding='utf-8')
    nar_scenes = {}
    if cfg and cfg.get("scenes"):
        nar_scenes = {s.get("scene_id"): s for s in cfg["scenes"]}

    sblock = {}
    smap = _parse_scene_map(content)
    for s in smap.get("scenes", []):
        try:
            sblock[int(str(s["id"]).lstrip("s"))] = s
        except (KeyError, ValueError):
            continue

    errs_before = len(r.errors)
    html_ids = sorted(int(m) for m in re.findall(r'id="scene(\d+)"', content))
    html_content_ids = [i for i in html_ids if i != 0]
    sheet_ids = [sc.get("scene_id") for sc in scenes]
    if sorted(sheet_ids) != html_content_ids:
        r.error(f"确认单场景 {sorted(sheet_ids)} != HTML 非 cover 场景 {html_content_ids}",
                check_id="asset_signoff")
    declared_count = sheet.get("场景数")
    if declared_count is not None and int(declared_count) != len(scenes):
        r.error(f"确认单「场景数」{declared_count} != 实际场景条目 {len(scenes)}",
                check_id="asset_signoff")

    REQUIRED = ("scene_id", "场景类型", "画面文案", "量化标签", "旁白文案", "选用素材", "数据点")
    checked_text = 0
    for sc in scenes:
        sid = sc.get("scene_id")
        where = f"s{sid}"
        for k in REQUIRED:
            if k not in sc:
                r.error(f"{where}: 确认单缺必填字段「{k}」", check_id="asset_signoff")
        if any(k not in sc for k in REQUIRED):
            continue

        open_m = re.search(rf'<div id="scene{sid}" class="scene"[^>]*>', content)
        if not open_m:
            r.error(f"{where}: 确认单场景在 HTML 中不存在", check_id="asset_signoff")
            continue
        open_tag = open_m.group(0)
        blk = _div_block(content, open_tag)

        # --- 2 素材 ---
        picks = sc["选用素材"]
        if not picks:
            r.error(f"{where}: 确认单无选用素材", check_id="asset_signoff")
            bases = []
        else:
            bases = [str(p.get("display_target", "")).split("/")[-1] for p in picks]
        am = re.search(r'data-scene-assets="([^"]*)"', open_tag)
        declared = [a.strip() for a in am.group(1).split(",")] if am and am.group(1).strip() else []
        if declared != bases:
            r.error(f"{where}: data-scene-assets {declared} != 确认单选用素材 {bases}",
                    check_id="asset_signoff")
        for b in bases:
            if not b:
                r.error(f"{where}: 选用素材缺 display_target", check_id="asset_signoff")
            elif not (project_dir / "assets" / b).exists():
                r.error(f"{where}: 选用素材未落盘 assets/{b}", check_id="asset_signoff")
            elif b not in blk:
                r.error(f"{where}: assets/{b} 已声明但场景 HTML 未引用", check_id="asset_signoff")

        # --- 3 旁白 ---
        if nar_scenes:
            ns = nar_scenes.get(sid)
            if ns is None:
                r.error(f"{where}: 确认单场景在 narration_source 中缺失", check_id="asset_signoff")
            elif (ns.get("narration") or "") != sc["旁白文案"]:
                r.error(f"{where}: 旁白源与确认单「旁白文案」不一致", check_id="asset_signoff")

        # --- 4 场景类型 ---
        stype = sc["场景类型"]
        if sblock and sid in sblock and sblock[sid].get("type") != stype:
            r.error(f"{where}: 确认单场景类型 {stype} != S-block type {sblock[sid].get('type')}",
                    check_id="asset_signoff")

        # --- 5 数字溯源 ---
        dp_tokens = set()
        for e in sc["数据点"]:
            dp_tokens |= _num_tokens(str(e.get("数值", "")))
        for src_label, src_text in (
            [("量化标签[%d]" % i, t) for i, t in enumerate(sc["量化标签"])]
            + [("画面文案", sc["画面文案"])]
        ):
            for tok in sorted(_quant_tokens(src_text) - dp_tokens):
                r.error(f"{where}: 屏显数字 {tok}（{src_label}）在本场「数据点」中无溯源",
                        check_id="asset_signoff")

        # --- 6 屏显文本（元素在位才比对）---
        tags = sc["量化标签"]
        if stype == "card":
            mn = re.search(rf'<div class="ab name" id="s{sid}name"[^>]*>([^<]*)</div>', content)
            if mn:
                checked_text += 1
                if mn.group(1) != sc["画面文案"]:
                    r.error(f"{where}: 名称行 {mn.group(1)!r} != 确认单画面文案 {sc['画面文案']!r}",
                            check_id="asset_signoff")
            mt = re.search(rf'<div class="ab tags" id="s{sid}tags"', content)
            if mt:
                checked_text += 1
                shown = re.findall(rf'<div class="tag" id="s{sid}t\d+">([^<]*)</div>',
                                   _div_block(content, mt.group(0)))
                if shown != tags:
                    r.error(f"{where}: 标签 pill {shown} != 确认单量化标签 {tags}",
                            check_id="asset_signoff")
        elif stype == "hero":
            m1 = re.search(rf'id="h{sid}l1"[^>]*>([^<]*)</div>', content)
            m2 = re.search(rf'id="h{sid}l2"[^>]*>([^<]*)</div>', content)
            if m1:
                checked_text += 1
                title = m1.group(1) + ("，" + m2.group(1) if m2 else "")
                if title != sc["画面文案"]:
                    r.error(f"{where}: hero 标题 {title!r} != 确认单画面文案 {sc['画面文案']!r}",
                            check_id="asset_signoff")
            rows = re.findall(rf'id="h{sid}s\d"[^>]*><div class="vbar"[^>]*></div><div>([^<]*)</div>',
                              content)
            if rows:
                checked_text += 1
                if rows != tags:
                    r.error(f"{where}: hero 行条 {rows} != 确认单量化标签 {tags}",
                            check_id="asset_signoff")
        elif stype == "stats":
            for t in tags:
                for tok in sorted(_quant_tokens(t)):
                    if tok not in blk:
                        r.error(f"{where}: stats 标签数字 {tok}（{t}）未出现在场景 HTML",
                                check_id="asset_signoff")
        elif stype == "closing":
            ml = re.search(rf'<img id="s{sid}logo" src="assets/([^"]+)"', content)
            if ml:
                checked_text += 1
                if bases and ml.group(1) != bases[0]:
                    r.error(f"{where}: 品牌带 {ml.group(1)} != 确认单选用素材 {bases[0]}",
                            check_id="asset_signoff")

    if len(r.errors) == errs_before:
        r.ok(f"素材确认单一致性通过：{len(scenes)} 场（素材/旁白/类型/数字溯源"
             f"{' + 屏显文本 ' + str(checked_text) + ' 处' if checked_text else ''}）",
             check_id="asset_signoff")


def check_output_dir_cleanliness(output_dir: Path, r: PreflightResult):
    """Verify the output/delivery directory does not contain technical process files.

    Forbidden in delivery directory:
    - work-* directories (render workspaces)
    - render*.mp4 (raw render files)
    - *raw*.mp4 (unprocessed files)
    - *_v0N.mp4 (versioned test files)
    - *.noaudio.mp4 (backup files)
    """
    print("\n[12/12] Output Directory Cleanliness")

    if not output_dir.exists():
        r.ok(f"Output directory does not exist yet: {output_dir}")
        return

    tech_patterns = [
        (r'^work-', 'Render workspace directory'),
        (r'_render[_\.]', 'Raw render file'),
        (r'_raw[_\.]', 'Unprocessed render file'),
        (r'_v\d{2}[_\.]', 'Versioned test file (v01/v02...)'),
        (r'\.noaudio\.', 'No-audio backup file'),
        (r'_test[_\.]', 'Test file'),
    ]

    violations = []
    for item in output_dir.iterdir():
        name = item.name
        for pat, label in tech_patterns:
            if re.search(pat, name, re.IGNORECASE):
                violations.append((name, label))
                break

    if violations:
        for name, label in violations:
            r.error(f"Delivery directory contains '{label}': {name}")
    else:
        file_count = len(list(output_dir.iterdir()))
        r.ok(f"Delivery directory clean ({file_count} file(s))")


LOG_DIR = ROOT / "过程产物" / "临时产物"


def summarize_history_logs(html_project: str, current_mode: str):
    """Read recent preflight logs for this project and print a history summary.

    This is the mechanism that prevents 'logs exist but nobody reads them'.
    Every preflight run automatically surfaces recent history — the executor
    (human or AI) sees it whether they want to or not.
    """
    if not LOG_DIR.exists():
        return

    # Find logs for this project — 取数面同时覆盖两处：旧版散落在临时产物根目录的
    # preflight_*.json，与新版 _取证/YYYYMMDD/ 日期子目录下的产物（产生侧已迁移，
    # 消费侧同步迁移以免历史断链；A06：登记面=真实读取路径）。子目录名读自单一
    # 权威源配置，与 project_cleanup 共用。只在 _取证 内递归，不遍历 *_audio/ 项目目录。
    forensic_root = LOG_DIR / _script_env.load_forensic_rules()["forensic_subdir"]
    candidates = list(LOG_DIR.glob("preflight_*.json"))
    if forensic_root.is_dir():
        candidates += list(forensic_root.rglob("preflight_*.json"))

    # Find logs for this project
    project_logs = []
    for f in sorted(candidates, key=lambda p: p.name, reverse=True):
        try:
            data = json.loads(f.read_text(encoding='utf-8'))
            if data.get('html_project') == html_project:
                project_logs.append((f, data))
        except (json.JSONDecodeError, ValueError):
            continue

    if not project_logs:
        return

    print("\n" + "-" * 60)
    print("HISTORY SUMMARY (recent preflight logs)")
    print("-" * 60)

    # Show up to 3 most recent logs
    shown = 0
    latest_warnings = []
    for log_path, data in project_logs[:3]:
        mode = data.get('gate_mode', '?')
        result = data.get('result', '?')
        ts = data.get('timestamp', '?')
        errs = data.get('error_count', 0)
        warns = data.get('warning_count', 0)
        icon = '✓' if result == 'PASS' else '✗'
        print(f"  {icon} [{mode.upper()}] {ts}  errors={errs}  warnings={warns}")
        print(f"    Log: {log_path.name}")

        # Collect warnings from the most recent log for context
        if shown == 0:
            for entry in data.get('entries', []):
                if entry.get('level') in ('WARN', 'WARN_AUDIT', 'ERROR'):
                    latest_warnings.append(entry)
        shown += 1

    # Print unresolved issues from the most recent log
    if latest_warnings:
        print(f"\n  Latest run flagged {len(latest_warnings)} issue(s):")
        for w in latest_warnings[:10]:
            level = w.get('level', '?')
            msg = w.get('message', '')
            # Highlight render-critical issues
            is_critical = w.get('check_id', '') in RENDER_CRITICAL_CHECKS
            marker = '🔴' if (is_critical and level == 'ERROR') else '⚠️'
            print(f"    {marker} [{level}] {msg[:80]}")

        if current_mode == "render":
            critical = [w for w in latest_warnings
                        if w.get('check_id', '') in RENDER_CRITICAL_CHECKS]
            if critical:
                print(f"\n  ⚡ {len(critical)} render-critical issue(s) from history — "
                      f"will HARD-BLOCK in render mode")
    else:
        print("  No warnings or errors in recent history.")

    print("-" * 60)


_PROJECT_IDENTITY_CHECK = "project_identity"


def _find_config_file(config_arg: str):
    for subdir in ("", "pipelines", "openmontage", "system"):
        candidate = CONFIG_BASE / subdir / config_arg if subdir else CONFIG_BASE / config_arg
        if candidate.exists():
            return candidate
    return None


def _configs_declaring_html_project(html_project: str):
    hits = []
    if not CONFIG_BASE.is_dir():
        return hits
    for p in sorted(CONFIG_BASE.rglob("*.json")):
        if p.name.endswith(".bak.json") or p.name.endswith(".hash"):
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        paths = data.get("paths") if isinstance(data, dict) else None
        declared = paths.get("html_project") if isinstance(paths, dict) else None
        if isinstance(declared, str) and declared.strip() == html_project:
            hits.append(p)
    return hits


def _resolve_project_identity(args, r):
    """F6 项目身份前置解析 → (config_path, html_project)；失败记恰一条 ERROR 返回 None。"""
    if args.config:
        config_path = _find_config_file(args.config)
        if config_path is None:
            r.error(f"Config file not found: {CONFIG_BASE / args.config}"
                    "（不回落到任何默认配置）", check_id=_PROJECT_IDENTITY_CHECK)
            return None
    else:
        config_path = None

    declared_html = None
    if config_path is not None:
        try:
            with open(config_path, "r", encoding="utf-8") as f:
                cfg = json.load(f)
        except (OSError, ValueError) as e:
            r.error(f"Config unreadable: {config_path}（{e}）——项目身份无从确认",
                    check_id=_PROJECT_IDENTITY_CHECK)
            return None
        paths = cfg.get("paths") if isinstance(cfg, dict) else None
        declared = paths.get("html_project") if isinstance(paths, dict) else None
        if isinstance(declared, str) and declared.strip():
            declared_html = declared.strip()

    if config_path is not None and args.html:
        if declared_html is None:
            r.error(f"配置未声明 paths.html_project，无法确认项目身份："
                    f"config={config_path}, --html={args.html}",
                    check_id=_PROJECT_IDENTITY_CHECK)
            return None
        if declared_html != args.html:
            r.error(f"项目身份冲突：--html={args.html} 与 config 声明的 "
                    f"paths.html_project={declared_html} 不一致（config={config_path}）",
                    check_id=_PROJECT_IDENTITY_CHECK)
            return None
        return config_path, args.html

    if config_path is not None:
        if declared_html is None:
            r.error(f"配置未声明 paths.html_project，无法唯一确定项目：config={config_path}"
                    "（须显式传 --html）", check_id=_PROJECT_IDENTITY_CHECK)
            return None
        return config_path, declared_html

    if args.html:
        hits = _configs_declaring_html_project(args.html)
        if not hits:
            r.error(f"--html={args.html} 找不到声明该 paths.html_project 的 config；"
                    "请显式传 --config", check_id=_PROJECT_IDENTITY_CHECK)
            return None
        if len(hits) > 1:
            r.error(f"--html={args.html} 匹配到 {len(hits)} 份 config（歧义）："
                    + ", ".join(str(h) for h in hits) + "；请显式传 --config 指定",
                    check_id=_PROJECT_IDENTITY_CHECK)
            return None
        return hits[0], args.html

    r.error("未指定 --config 或 --html，无法确定项目身份（不回落到任何默认业务项目）",
            check_id=_PROJECT_IDENTITY_CHECK)
    return None


def main():
    parser = argparse.ArgumentParser(description="Pre-render validation gate")
    parser.add_argument("--config", default=None, help="Config file name (e.g. hotel_pw_enhance.json)")
    parser.add_argument("--html", default=None, help="HTML project folder name (e.g. hotel-partition-wall)")
    parser.add_argument("--mode", choices=GATE_MODES, default="render",
                        help="Gate mode: 'audit' (warn-only, for Check/Close) or "
                             "'render' (hard-block, for SampleQA/FinalRender). Default: render")
    args = parser.parse_args()

    # 受管目录名校验（2026-10-15 消费者侧根因修复，2026-10-16 回灌）：--html 带路径
    # 会穿透 HTML_BASE 拼接读到嵌套/错误位置，口径同 pipeline_runner
    args.html = _script_env.validate_managed_name(
        args.html, "--html", source="preflight_check") or args.html

    # F6 项目身份前置解析：在运行任何 check_* 之前唯一确定 (config, html)。
    # 找不到 / 歧义 / 冲突即单条错误 exit 4，不回落任何默认业务项目。
    r = PreflightResult(mode=args.mode)
    _identity = _resolve_project_identity(args, r)
    if _identity is None:
        _now = datetime.now()
        _forensic_sub = _script_env.load_forensic_rules()["forensic_subdir"]
        _log_dir = _script_env.TEMP_BASE / _forensic_sub / _now.strftime('%Y%m%d')
        _log_path = _log_dir / f"preflight_{args.mode}_{_now.strftime('%Y%m%d_%H%M%S')}.json"
        r.write_log(_log_path,
                    config_name=(Path(args.config).name if args.config else ""),
                    html_project=args.html or "")
        print(f"RESULT: FAIL ({len(r.errors)} error(s), {len(r.warnings)} warning(s))")
        print("\nErrors:")
        for _e in r.errors:
            print(f"  ✗ {_e}")
        print("\nDO NOT RENDER. Fix the errors above first.")
        result = Result.failure(
            code=EXIT_CODE.GATE_FAILURE,
            message=f"Preflight check failed ({len(r.errors)} errors)",
            data={"log_file": str(_log_path), "mode": args.mode,
                  "errors_count": len(r.errors),
                  "warnings_count": len(r.warnings),
                  "errors": r.errors[:5]})
        result.print_to_stdout()
        sys.exit(result.code)

    config_path, _resolved_html = _identity
    args.html = _resolved_html
    html_path = HTML_BASE / args.html / "index.html"

    print("=" * 60)
    print(f"PRE-RENDER VALIDATION GATE  [mode: {args.mode.upper()}]")
    print("=" * 60)
    print(f"HTML:   {html_path}")
    print(f"Config: {config_path}")
    print(f"Mode:   {args.mode} ({'warnings only' if args.mode == 'audit' else 'hard-block on render-critical'})")

    # Surface historical context — every run sees recent history
    summarize_history_logs(args.html or "", args.mode)

    # Pre-load config for production readiness check (formal validation in check_json_config)
    pre_cfg = {}
    if config_path.exists():
        try:
            with open(config_path, 'r', encoding='utf-8') as f:
                pre_cfg = json.load(f)
        except (json.JSONDecodeError, ValueError):
            pass
    # 内容画像：text_only 时素材类 WARN 降级为 INFO（消除常驻噪音）
    r.content_profile = str(pre_cfg.get("content_profile", "") or "")

    # Resolve project directory for production readiness
    html_project_name = args.html or pre_cfg.get('paths', {}).get('html_project', '')
    project_dir = HTML_BASE / html_project_name if html_project_name else html_path.parent

    # Resolve output directory for cleanliness check
    output_dir = ROOT / "成果文件" / "视频"

    # Run all checks — production readiness FIRST (upstream gate)
    check_production_readiness(project_dir, pre_cfg, r)
    cfg = check_json_config(config_path, r)
    check_config_path_fields(cfg, r)
    check_delivery_key_consistency(cfg, r)
    check_html_images(html_path, r)
    check_gsap_timing(html_path, r)
    check_timeline_registration(html_path, r)
    check_config_html_sync(cfg, html_path, r)
    check_bak_consistency(html_path, r)
    check_scene_contracts(html_path, r)
    check_cue_declarations(html_path, cfg or pre_cfg, r)
    check_scene_visibility(html_path, r)
    check_element_reveal(html_path, r)
    check_chapter_bar(html_path, r)
    check_text_punctuation(html_path, r)
    check_scene_insert(html_path, r)
    check_transition_occlusion(html_path, r)
    check_reveal_pulse(html_path, r)
    check_visual_form(html_path, cfg or pre_cfg, config_path, r)
    check_emphasis_forms(html_path, cfg or pre_cfg, config_path, r)
    check_scene_root_selectors(html_path, r)
    check_layout_geometry(html_path, r)
    check_incremental_eligibility(html_path, cfg or pre_cfg, r)
    check_design_rules(html_path, r)
    check_animation_density(html_path, cfg or pre_cfg, r)
    check_placeholder_images(html_path, r)
    check_image_clarity(html_path, r)  # NEW: Check critical images for clarity
    check_subtitle_safe_zone(html_path, r)
    check_narration_digits(cfg or pre_cfg, r)
    check_pause_declarations(cfg or pre_cfg, r)
    check_content_facts(project_dir, cfg or pre_cfg, r)
    check_alignment_model_cache(cfg or pre_cfg, r)
    check_asset_signoff(project_dir, cfg or pre_cfg, html_path, r)
    check_output_dir_cleanliness(output_dir, r)

    # Structured log — 取证产物落点：_取证/YYYYMMDD/ 日期子目录（产生侧消因，
    # 使『散落在临时产物根目录』不再发生）。子目录名读自单一权威源配置，
    # 与 project_cleanup 共用同一份约定（_script_env.load_forensic_rules）。
    _now = datetime.now()
    forensic_sub = _script_env.load_forensic_rules()["forensic_subdir"]
    log_dir = _script_env.TEMP_BASE / forensic_sub / _now.strftime('%Y%m%d')
    log_path = log_dir / f"preflight_{args.mode}_{_now.strftime('%Y%m%d_%H%M%S')}.json"
    r.write_log(log_path, config_name=config_path.name, html_project=args.html or "")

    # Summary
    print("\n" + "=" * 60)
    if r.passed:
        print(f"RESULT: PASS ({len(r.warnings)} warning(s))")
        if r.warnings:
            print("Warnings:")
            for w in r.warnings:
                print(f"  ⚠ {w}")
        if args.mode == "audit":
            print("\nAudit mode: no hard blocks. Review warnings above.")
        else:
            print("\nSafe to proceed with render.")
        
        # 规范化输出：Result Object
        result = Result.success(
            data={
                "log_file": str(log_path),
                "mode": args.mode,
                "errors_count": len(r.errors),
                "warnings_count": len(r.warnings)
            },
            message=f"Preflight check passed ({args.mode} mode)"
        )
        result.print_to_stdout()
        sys.exit(result.code)
    else:
        print(f"RESULT: FAIL ({len(r.errors)} error(s), {len(r.warnings)} warning(s))")
        print("\nErrors:")
        for e in r.errors:
            print(f"  ✗ {e}")
        if r.warnings:
            print("Warnings:")
            for w in r.warnings:
                print(f"  ⚠ {w}")
        print("\nDO NOT RENDER. Fix the errors above first.")
        
        # 规范化输出：Result Object（失败情况）
        result = Result.failure(
            code=EXIT_CODE.GATE_FAILURE,
            message=f"Preflight check failed ({len(r.errors)} errors)",
            data={
                "log_file": str(log_path),
                "mode": args.mode,
                "errors_count": len(r.errors),
                "warnings_count": len(r.warnings),
                "errors": r.errors[:5]  # 返回前5个错误
            }
        )
        result.print_to_stdout()
        sys.exit(result.code)


if __name__ == "__main__":
    main()
