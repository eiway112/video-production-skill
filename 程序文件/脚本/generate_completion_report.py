#!/usr/bin/env python3
# -*- coding: utf-8 -*-

import sys
import time
from script_interface import Result, EXIT_CODE
import _gate_status as gs
import completion_audit_contract as audit_contract
# -*- coding: utf-8 -*-
"""
数据驱动的项目完工报告生成器（P0-08 整改）

功能：
  从真实执行数据生成完工报告
  不允许任何硬编码的"PASS"或"COMPLETED"
  
  数据源（按优先级）：
  1. pipeline_state.json （流水线执行状态）
  2. ffprobe 输出 （视频元数据）
  3. 字幕解析结果 （字幕统计）
  4. 文件系统 （文件大小、修改时间）
  
用法：
  python generate_completion_report.py \
      --project-name "项目名称" \
      --video-file "output.mp4" \
      --subtitle-file "output.srt" \
      --state-file "pipeline_state.json" \
      --output-file "completion_report.json"
"""

import json
import re
import subprocess
import hashlib
from pathlib import Path
from datetime import datetime, timezone
from typing import Dict, Any, Optional
import sys
import io

from _script_env import (DELIVERY_COMMIT_MARKER, delivery_notes_candidates,
                         resolve_delivery_notes, revision_base_stem,
                         subtitle_stem_candidates)

# 持住旧流对象，理由同 pipeline_runner（旧包装引用归零即 finalize，会关掉底层
# buffer）；另须持住本次造出的新代——它没有别的持有者，下个重绑点一顶掉它即
# 引用归零。用例105 锁定。
_stdout_prev = sys.stdout
sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding='utf-8', errors='replace')
_stdout_kept = sys.stdout

# 交付门禁自适应参数表（单一权威源：config/quality/delivery_gate_rules.json）
_DELIVERY_RULES_PATH = (
    Path(__file__).resolve().parent.parent / "配置" / "config" / "quality" / "delivery_gate_rules.json"
)
# documented 默认值与配置文件保持一致；读取失败回退并告警，绝不让门禁静默旁路
_DELIVERY_RULE_DEFAULTS = {
    "product_consistency": {
        "mtime_tolerance_base_seconds": 10.0,
        "mtime_tolerance_ratio_of_duration": 0.05,
        "mtime_tolerance_max_seconds": 120.0,
    },
    "audit": {
        "prohibited_terms": ["final", "v01", "render", "raw", "tmp", "draft"],
        "require_srt_same_stem": True,
    }
}


def _load_delivery_rules() -> Dict[str, Any]:
    """加载交付门禁规则；失败回退 documented 默认值（打印告警，不抛异常）。"""
    try:
        with open(_DELIVERY_RULES_PATH, "r", encoding="utf-8") as f:
            loaded = json.load(f)
        merged = json.loads(json.dumps(_DELIVERY_RULE_DEFAULTS))
        for key, val in loaded.items():
            if not key.startswith("$") and isinstance(val, dict):
                merged.setdefault(key, {}).update(val)
        return merged
    except (OSError, json.JSONDecodeError) as e:
        print(f"  WARNING: delivery_gate_rules.json unreadable ({e}) — "
              f"falling back to built-in defaults", file=sys.stderr)
        return json.loads(json.dumps(_DELIVERY_RULE_DEFAULTS))


# 标记名单源住 _script_env（2026-12-07 收敛）：与 enhance/pipeline_runner 同名同源。


def evaluate_product_state_consistency(video_path, pp_started, pp_completed,
                                       commit_marker, tolerance_s, clock_epsilon_s=2.0):
    """"产物-状态一致性"三腿裁定（2026-10-02 拆腿）。→ (consistent, detail)

    旧判据把一件事塞进一个式子：`abs(成片 mtime − postprocess 完成时刻) ≤ 自适应容差`。
    而落槽之后父进程还要跑终检（抽帧 + ASR 对齐）才 mark_completed，这段耗时与成片新旧
    无关却被算进偏差——本仓 20 份已交付报告实测偏差全为负、最大 -20.0s，
    最差一支 136s 片的 -16.193s 对容差 16.8s 只剩 0.6s 余量；外部副本同型误拒已
    发生（110s 片、偏差 40s、容差 15.5s）。基准住错对象，不是阈值太紧，故不放宽阈值。

    拆成三件各自可证伪的事（有落槽登记时）：
      in_run_window    落槽动作必须落在本轮 postprocess 的 started..completed 区间内
                       ——区间包含，与终检耗时无关（这一条取代旧判据，消除误拒）
      not_rewritten    成片 mtime 不得晚于落槽动作（+时钟抖动余量）——防"落槽后被外部改写"
      not_stale        落槽动作 − 成片 mtime 不得超过自适应容差——防陈旧产物被改名冒充
                       （`os.replace` 保留源文件 mtime，故这条腿只在有登记时才成立；
                       旧判据的 abs() 把这条与"改写"混为一谈）
    无登记（手工交付/历史项目/旧流程）时**逐字退回**旧判据，并在 detail 里点名回退原因
    ——退回的是既有行为，不是"放行"；三腿任一无从裁定即判不一致（四态纪律）。
    """
    detail = {
        "postprocess_started": pp_started,
        "postprocess_completed": pp_completed,
        "tolerance_s": tolerance_s,
        "tolerance_basis_duration_s": None,
        "clock_epsilon_s": clock_epsilon_s,
        "legs": {},
    }
    try:
        _st = video_path.stat()
    except OSError as e:
        detail["check_basis"] = "untested"
        detail["untested_reason"] = f"成片不可测量: {e}"
        for k in ("in_run_window", "not_rewritten", "not_stale"):
            detail["legs"][k] = {"passed": None, "reason": "成片不可测量"}
        return False, detail

    mtime = _st.st_mtime
    detail["video_mtime"] = datetime.fromtimestamp(mtime).isoformat()

    marker_ok = isinstance(commit_marker, dict) and "_unreadable" not in commit_marker
    marker_reason = None
    if commit_marker is None:
        marker_reason = "temp 下无落槽登记（手工交付/历史项目/旧流程）"
    elif not marker_ok:
        marker_reason = f"落槽登记不可解析: {commit_marker.get('_unreadable')}"
    elif commit_marker.get("output") != video_path.name:
        marker_reason = (f"登记对象与本片不符（登记 {commit_marker.get('output')} ≠ "
                         f"{video_path.name}）")
    elif commit_marker.get("bytes") != _st.st_size:
        marker_reason = (f"登记字节数与本片不符（登记 {commit_marker.get('bytes')} ≠ "
                         f"{_st.st_size}）→ 成片在登记之后被动过")

    def _leg(name, passed, **extra):
        rec = {"passed": passed}
        rec.update(extra)
        detail["legs"][name] = rec
        return passed

    if marker_reason is not None:      # 缺位/不可解析/名称或字节不绑定，一律退回旧判据
        detail["check_basis"] = "postprocess_completed_fallback"
        detail["fallback_reason"] = marker_reason
        if not pp_completed:
            for k in ("in_run_window", "not_rewritten", "not_stale"):
                _leg(k, None, reason="无落槽登记且无 postprocess 完成时刻，无从裁定")
            detail["untested_reason"] = marker_reason
            return False, detail
        try:
            _pp_ts = datetime.fromisoformat(pp_completed).timestamp()
        except ValueError:
            for k in ("in_run_window", "not_rewritten", "not_stale"):
                _leg(k, None, reason="postprocess 完成时刻不可解析")
            detail["untested_reason"] = "postprocess.completed 不可解析"
            return False, detail
        # 旧判据逐字保留（绝对差 + 自适应容差），并把它标成单腿，避免读成三腿已过
        lag = mtime - _pp_ts
        consistent = abs(lag) <= tolerance_s
        detail["video_mtime_minus_completed_s"] = round(lag, 3)
        _leg("legacy_abs_deviation", consistent,
             deviation_seconds=round(lag, 3),
             reason=("回退判据：mtime 与 postprocess 完成时刻的绝对差在自适应容差内"
                     if consistent else
                     "回退判据：mtime 与 postprocess 完成时刻的绝对差超容差"))
        detail["basis"] = ("回退基准（无落槽登记）：成片 mtime 与 postprocess 完成时刻的绝对差"
                           "不得超过自适应容差（base 10s + 5% × 视频时长，封顶 120s，参数见"
                           " config/quality/delivery_gate_rules.json）")
        return consistent, detail

    detail["check_basis"] = "delivery_commit_marker"
    detail["commit_marker"] = {k: commit_marker.get(k)
                               for k in ("output", "bytes", "stage", "committed_at",
                                         "sealed_at", "artifact_mtime")}
    # 基准取**封存动作**时刻（2026-12-07 A1 交付恢复整改）。理由：发布现在发生在完工报告
    # 阶段（资格成立后），必然晚于 postprocess 区间；若三腿沿用发布时刻，任何"补资料后再
    # 发布"的正常恢复场景都会被 in_run_window 判成"登记属另一轮运行"——那是判据绑错对象，
    # 不是片子有问题。不放大容差、不改 mtime、不倒填时间：committed_at 仍是真实动作时刻，
    # 只是"哪个动作"由 stage 说清（candidate=封存 / slot=发布）。无 sealed_at 的旧登记与
    # 直写槽位跑法逐字退回 committed_at，行为不变。
    _basis_key = "sealed_at" if commit_marker.get("sealed_at") else "committed_at"
    detail["commit_basis_field"] = _basis_key
    try:
        committed_ts = datetime.fromisoformat(commit_marker[_basis_key]).timestamp()
    except (KeyError, TypeError, ValueError):
        for k in ("in_run_window", "not_rewritten", "not_stale"):
            _leg(k, None, reason=f"登记里的 {_basis_key} 不可解析")
        detail["untested_reason"] = f"落槽登记的 {_basis_key} 不可解析"
        return False, detail

    detail["commit_minus_mtime_s"] = round(committed_ts - mtime, 3)

    if pp_started and pp_completed:
        try:
            _s = datetime.fromisoformat(pp_started).timestamp()
            _e = datetime.fromisoformat(pp_completed).timestamp()
            l1 = _s - clock_epsilon_s <= committed_ts <= _e + clock_epsilon_s
            _leg("in_run_window", l1,
                 reason=("落槽动作在本轮 postprocess 区间内" if l1 else
                         "落槽动作不在本轮 postprocess 区间内 → 登记属另一轮运行"))
        except ValueError:
            _leg("in_run_window", None, reason="postprocess 起止时刻不可解析")
    elif pp_completed:
        try:
            _e = datetime.fromisoformat(pp_completed).timestamp()
            _upper_ok = committed_ts <= _e + clock_epsilon_s
            _leg("in_run_window", _upper_ok,
                 reason=("落槽动作不晚于 postprocess 完成时刻（区间下界缺失）" if _upper_ok else
                         "落槽晚于 postprocess 完成时刻"),
                 note="state 无 postprocess.started，区间下界缺失，仅裁定不晚于完成时刻")
        except ValueError:
            _leg("in_run_window", None, reason="postprocess 完成时刻不可解析")
    else:
        _leg("in_run_window", None, reason="state 无 postprocess 起止时刻，归属无从裁定")

    _rewrite_ok = mtime <= committed_ts + clock_epsilon_s
    _leg("not_rewritten", _rewrite_ok,
         reason=("成片 mtime 不晚于落槽动作" if _rewrite_ok else
                 "成片 mtime 晚于落槽动作 → 落槽之后被外部改写"))
    _stale = committed_ts - mtime
    _stale_ok = _stale <= tolerance_s
    _leg("not_stale", _stale_ok,
         seconds_earlier=round(_stale, 3),
         reason=(f"落槽动作与成片 mtime 的时间差 {_stale:.1f}s 未超过容差 {tolerance_s}s"
                 if _stale_ok else
                 f"落槽的字节比落槽动作早 {_stale:.1f}s（>容差 {tolerance_s}s）"
                 "→ 陈旧产物被改名冒充，不是本轮产出"))

    verdicts = [v.get("passed") for v in detail["legs"].values()]
    consistent = all(v is True for v in verdicts)
    detail["basis"] = ("基准＝封存/落槽动作时刻（由交付槽位唯一写入点登记，有 sealed_at 时取封存）。"
                       "三腿分别裁定：动作落在本轮 postprocess 区间内（与终检耗时无关）／成片 mtime "
                       "不晚于该动作／该动作与写盘的间隔不超自适应容差。成片 mtime 未被改写以迎合"
                       "基准——它仍是独立测量值。发布时刻（如有）另记于 publication，不参与本三腿。")
    return consistent, detail


def _adaptive_mtime_tolerance(video_duration_s: float) -> float:
    """产物 mtime 容差随视频时长自适应缩放（P0 整改，2026-08-04 prefab 复盘）。

    教训：固定 ±10s 容差误判拒收了 618.9s 长视频的合格成片（实测偏差 -12.7s），
    触发后续 9 小时连环重渲。容差 = base + ratio × 时长，封顶 max：
    短视频保持严格（137s → ~17s），长视频按比例放宽（618.9s → ~41s），
    封顶 120s 保证"隔天陈旧产物"量级的偏移仍会被拒收。
    """
    pc = _load_delivery_rules().get("product_consistency", {})
    base = float(pc.get("mtime_tolerance_base_seconds", 10.0))
    ratio = float(pc.get("mtime_tolerance_ratio_of_duration", 0.05))
    cap = float(pc.get("mtime_tolerance_max_seconds", 120.0))
    dur = max(0.0, float(video_duration_s or 0.0))
    return min(cap, base + ratio * dur)


def run_delivery_audit(report: Dict[str, Any],
                       video_file: str,
                       subtitle_file: Optional[str],
                       state_file: Optional[str],
                       config_file: str,
                       delivery_target: Optional[str] = None) -> Dict[str, Any]:
    """交付审计（agent-wiki 角色分离落地：模型不得给自己打分）。

    背景：SKILL.md 旧版"自评量表"由执行者自评 5 维度，属 Generator 自证。
    六维键集合以 completion_audit_contract.AUDIT_DIMENSIONS 为唯一契约；
    全部维度由真实数据推导，治具裁定，退出码说话。

    参数 config_file 为项目流水线配置（审计模式下必填，供 prohibited_terms 与
    narration_source 解析）。`delivery_target`（2026-12-07 A1）＝config 声明的交付路径：
    **命名类判据按交付目标推导，测量类判据按实际被测对象取数**——资格成立前被测对象住在
    候选位，若拿候选位推名字，交付说明维会去点一个业务上不存在的路径。缺省（未传）＝沿用
    video_file，standalone 跑法行为逐字不变。返回 {"dimensions": {...}, "passed": bool}。
    """
    import hashlib

    validation = report.get("validation", {})
    audit_rules = _load_delivery_rules().get("audit", {})
    dims: Dict[str, Dict[str, Any]] = {}

    # ── 维度1：端到端真实性 ──
    step_checks = {k: v for k, v in validation.items()
                   if k.startswith("step_") and k.endswith("_passed")}
    d1 = (bool(step_checks) and all(step_checks.values())
          and validation.get("has_video_stream", False)
          and validation.get("has_audio_stream", False))
    dims[audit_contract.END_TO_END_AUTHENTICITY] = {
        "passed": d1,
        "evidence": f"{sum(step_checks.values())}/{len(step_checks)} steps passed, "
                    f"video_stream={validation.get('has_video_stream')}, "
                    f"audio_stream={validation.get('has_audio_stream')}",
    }

    # ── 维度2：门禁完整性 ──
    d2_reasons = []
    verif_checks = {k: v for k, v in validation.items()
                    if k.startswith("verification_") and k.endswith("_passed")}
    if not verif_checks:
        d2_reasons.append("verifications not recorded in state (gate evidence missing)")
    elif not all(verif_checks.values()):
        d2_reasons.append(f"{sum(1 for v in verif_checks.values() if not v)} verification(s) failed")
    # 未测＝门禁没跑完＝门禁不完整，不得因"无错误"记为通过（2026-09-18 审核根因一）
    untested_by_verif = {
        k[len("verification_"):-len("_untested")]: v
        for k, v in validation.items()
        if k.startswith("verification_") and k.endswith("_untested") and v
    }
    if untested_by_verif:
        d2_reasons.append(
            "verification(s) incomplete (UNTESTED is not a pass): "
            + ", ".join(f"{k}={n}" for k, n in sorted(untested_by_verif.items())))
    forced_run = None
    state_data: Dict[str, Any] = {}
    if state_file and Path(state_file).exists():
        try:
            with open(state_file, 'r', encoding='utf-8') as f:
                state_data = json.load(f)
        except (OSError, json.JSONDecodeError):
            state_data = {}
        forced_run = state_data.get("forced_run")
    if forced_run:
        d2_reasons.append(f"--force bypass recorded at {forced_run.get('at', '?')}")
    # 证据缺失裁定（2026-09-21）：runner 在每个门禁执行位点先记 verifications_expected，
    # 只有结果真读回来才写 verifications——差集即"门禁跑了但证据凭空消失"（合并端旧实现
    # 对缺失/损坏静默 return，d2 又只查"整节为空或有 False"，缺一个键会被读成 N 项通过）。
    # 无该键的旧 state 不裁定：本判据只对当轮新交付生效，历史交付的复审结论不回改。
    expected = state_data.get("verifications_expected")
    if isinstance(expected, list) and expected:
        present = {k[len("verification_"):-len("_passed")]
                   for k in validation
                   if k.startswith("verification_") and k.endswith("_passed")}
        absent = sorted(set(expected) - present)
        if absent:
            d2_reasons.append(
                "verification(s) ran but left no evidence (gate evidence missing): "
                + ", ".join(absent))
    # 终检身份绑定（2026-10-24）：结论必须属于被交付的那支成片。旧记录无身份
    # 时不做追溯裁定（历史结论不回改）；有记录且不符即门禁不完整。
    if validation.get("media_qa_artifact_matches_delivered") is False:
        d2_reasons.append(
            "final media QA measured a different artifact than the delivered video")
    dims[audit_contract.GATE_INTEGRITY] = {
        "passed": not d2_reasons,
        "evidence": "; ".join(d2_reasons) if d2_reasons
                    else f"{len(verif_checks)} verifications passed, no --force trace",
    }

    # ── 维度3：交付合规 ──
    d3_reasons = []
    cfg: Dict[str, Any] = {}
    try:
        with open(config_file, 'r', encoding='utf-8') as f:
            cfg = json.load(f)
    except (OSError, json.JSONDecodeError) as e:
        d3_reasons.append(f"config unreadable: {e}")
    prohibited = (cfg.get("delivery") or {}).get(
        "prohibited_terms", audit_rules.get("prohibited_terms", []))
    delivered = [Path(video_file).stem]
    if subtitle_file:
        delivered.append(Path(subtitle_file).stem)
    for stem in delivered:
        low = stem.lower()
        hits = [t for t in prohibited if str(t).lower() in low]
        if hits:
            d3_reasons.append(f"prohibited term(s) {hits} in '{stem}'")
    srt_note = "no prohibited terms, srt/mp4 same stem"
    # 与 pipeline_runner / media_qa_gate 同一类型化字幕豁免：tts_enabled 显式 false 时
    # 字幕整组不适用、管线不传 --subtitle-file；此处仅豁免字幕同基名腿，禁用词检查照常。
    _tts_val = cfg.get("tts_enabled", True)
    if isinstance(_tts_val, str):
        _tts_on = _tts_val.strip().lower() not in ("false", "0", "no", "off", "")
    elif _tts_val is None:
        _tts_on = True
    else:
        _tts_on = bool(_tts_val)
    if audit_rules.get("require_srt_same_stem", True):
        if not _tts_on:
            srt_note += "；tts_enabled=false 纯 BGM 类型化字幕豁免（字幕同基名项不适用）"
        elif not subtitle_file:
            d3_reasons.append("subtitle file not provided — cannot confirm same-stem delivery")
        else:
            video_stem = Path(video_file).stem
            srt_stem = Path(subtitle_file).stem
            allowed = subtitle_stem_candidates(video_stem)
            if srt_stem not in allowed:
                d3_reasons.append(
                    f"srt stem '{srt_stem}' != mp4 stem '{video_stem}' "
                    f"(allowed: {', '.join(allowed)})")
            elif srt_stem != video_stem:
                # 修订轮允许沿用基础字幕（既有 2 支交付如此）；在证据面点名，
                # 不静默当成"逐字同名"。
                srt_note = (f"no prohibited terms, srt shares base stem "
                            f"'{srt_stem}' for revision")
    dims[audit_contract.DELIVERY_COMPLIANCE] = {
        "passed": not d3_reasons,
        "evidence": "; ".join(d3_reasons) if d3_reasons else srt_note,
    }

    # ── 维度4：分镜忠实度（narration 指针闭环可追溯）──
    d4_reasons = []
    narration_evidence = "narration_source not declared (inline scenes in config)"
    if 'narration_source' in cfg:
        try:
            # 复用 _script_env 的权威解析（P0-03 指针闭环：失效指针硬报错）
            sys.path.insert(0, str(Path(__file__).resolve().parent))
            from _script_env import resolve_narration_scenes
            scenes, source_path = resolve_narration_scenes(
                cfg, config_file, float(cfg.get("cover_duration", 0) or 0))
            digest = hashlib.sha256(
                Path(source_path).read_bytes()).hexdigest()[:16]
            narration_evidence = (f"{Path(source_path).name}: "
                                  f"{len(scenes)} content scenes, sha256={digest}")
        except Exception as e:
            d4_reasons.append(f"narration_source broken at audit time: {e}")
    dims[audit_contract.STORYBOARD_FIDELITY] = {
        "passed": not d4_reasons,
        "evidence": "; ".join(d4_reasons) if d4_reasons else narration_evidence,
    }
    report["data_sources"]["narration_authority"] = narration_evidence

    # ── 维度5：收尾完成度 ──
    d5_reasons = []
    if report.get("status") not in audit_contract.REPORT_PASS_STATES:
        d5_reasons.append(
            "report status is "
            f"{report.get('status')}, not one of {audit_contract.REPORT_PASS_STATES}"
        )
    video_src = report.get("data_sources", {}).get("video_file", {})
    if not video_src.get("ffprobe_available"):
        d5_reasons.append("ffprobe metadata unavailable — duration not measured")
    if "product_state_consistent" not in validation:
        d5_reasons.append("product-state consistency check not executed")
    elif not validation["product_state_consistent"]:
        d5_reasons.append("product-state consistency check failed")
    dims[audit_contract.COMPLETION_INTEGRITY] = {
        "passed": not d5_reasons,
        "evidence": "; ".join(d5_reasons) if d5_reasons
                    else (f"status {report.get('status')}, ffprobe measured, "
                          "mtime consistency passed"),
    }

    # ── 维度6：交付说明一致性（字幕时间戳来源节，方案 B，2026-09-19）──
    # 只裁定"实测过且报告里有分布"的交付：无 facts（纯 BGM、或终检早于 A13 落盘面）
    # 时本节无从要求，记为不适用而非通过——存量 16 份交付说明因此不会被新维误杀。
    d6_reasons = []
    d6_applicable = True
    facts = report.get("data_sources", {}).get("subtitle_timestamp_source")
    notes = None
    if not facts:
        d6_applicable = False
        d6_evidence = ("no subtitle_timestamp_source facts in report "
                       "(纯 BGM 或终检未记录该事实) — 本节不适用")
    else:
        from media_qa_gate import (delivery_notes_path, extract_subtitle_source_section,
                                   find_mismatched_delivery_notes,
                                   format_notes_name_mismatch, format_subtitle_source_line)
        # 命名按交付目标推导（2026-12-07 A1）：资格成立前被测件住在 temp 候选位，其
        # parents[1] 不是 `成果文件/`，照被测路径推会去点一个业务上不存在的说明文件。
        # 候选件与槽位件同名（_script_env.delivery_candidate_dir 刻意保持），故 stem 口径不变。
        _notes_base = str(delivery_target or video_file)
        notes = delivery_notes_path(_notes_base)
        resolved = resolve_delivery_notes(_notes_base)
        notes_note = ""
        if resolved is None:
            # 归因分岔同 pipeline_runner 的打印面：错名 ≠ 未建，判红文案须给出改名这条路
            cands = find_mismatched_delivery_notes(
                notes, video_name=Path(delivery_target or video_file).name,
                project_name=report.get("project_name"))
            if cands:
                d6_reasons.append(f"未按推导名创建（应为 {notes.name}）："
                                  f"{format_notes_name_mismatch(notes, cands)}")
            else:
                d6_reasons.append(f"交付说明未创建: {notes}")
        else:
            if resolved.name != notes.name:
                notes_note = "（修订沿用基础说明）"
            notes = resolved
            section = extract_subtitle_source_section(notes.read_text(encoding='utf-8'))
            expected = format_subtitle_source_line(facts)
            if section is None:
                d6_reasons.append(f"交付说明缺「字幕时间戳来源」一节: {notes.name}")
            elif expected not in section:
                d6_reasons.append(
                    f"本节与完工报告实测不一致，应为: {expected}")
        d6_evidence = (f"notes={notes.name}{notes_note}, 与完工报告 data_sources."
                       f"subtitle_timestamp_source 同源")
    dims[audit_contract.DELIVERY_NOTES_CONSISTENCY] = {
        "passed": not d6_reasons,
        "applicable": d6_applicable,
        "evidence": "; ".join(d6_reasons) if d6_reasons else d6_evidence,
    }

    passed = all(d["passed"] for d in dims.values())
    return {"dimensions": dims, "passed": passed,
            "basis": (f"agent-wiki 角色分离：{len(audit_contract.AUDIT_DIMENSIONS)} "
                  "维度全部由真实数据推导，治具裁定，禁止自证")}


def _frame_occupancy_face(video_path):
    """完工报告侧的**取数接线**：判据真身与文案都不在本文件里（单源住 frame_occupancy）。

    三种"取不到"各自点名，且一律不影响 verdict/status——本面是描述面：
      · 模块取不回（未随导出/路径变了）→ untested 点名模块名
      · 依赖缺失（numpy/ffmpeg）→ 由 measure 自己返回 untested 归因
      · 成片不在位 → 不进入本函数（外层 else 分支已拦）
    """
    try:
        import frame_occupancy as _fo
    except Exception as e:                              # noqa: BLE001
        return {"untested": f"frame_occupancy 模块取不回（{type(e).__name__}）"}
    return _fo.measure(str(video_path))


def _fo_format(m):
    try:
        import frame_occupancy as _fo
    except Exception:                                   # noqa: BLE001
        # 独立标记，不复用 format_line 的前缀字面量：语义本来就不同——
        # "接线断了（模块取不回）"不等于"跑过了但取不到数（untested）"。
        # 复用同一前缀即把第二个文案源写进报告（用例93 D2 抓到的正是这个）。
        return "[FRAME-OCCUPANCY-DISCONNECTED] 文案生成点取不回（frame_occupancy 不可导入）"
    return _fo.format_line(m)


def _choreography_face(project_name):
    """编排面（描述面）的**取数接线**：判据真身与文案都不在本文件里（单源住 choreography_profile）。

    与 frame_occupancy 的分工：那面量产出（成片像素），本面量声明（HTML 动效时间并集），
    且本面**不需要成片**——所以它在"成片不在位"的外层分支**之外**调用，
    否则纯 BGM／无视频产物那一轮会把一个只依赖 HTML 的面一起吞掉（那是取数断链，不是无缺陷）。
    HTML 落点由 `--project-name`（＝流水线传入的 paths.html_project）单点推导；
    项目名缺位或 HTML 不在位一律由 measure 自己返回 untested 并点名，不影响 status/verdict。
    """
    try:
        import choreography_profile as _ch
    except Exception as e:                              # noqa: BLE001
        return {"untested": f"choreography_profile 模块取不回（{type(e).__name__}）"}
    if not project_name:
        return {"untested": "未传 --project-name，无从定位 HTML 项目目录（paths.html_project）"}
    try:
        from _script_env import HTML_BASE
        html = Path(HTML_BASE) / str(project_name) / "index.html"
    except Exception as e:                              # noqa: BLE001
        return {"untested": f"HTML_BASE 取不回（{type(e).__name__}）"}
    return _ch.measure(str(html))


def _ch_format(m):
    try:
        import choreography_profile as _ch
    except Exception:                                   # noqa: BLE001
        # 同 _fo_format：接线断了与跑过但取不到数是两件事，不得共用同一前缀字面量。
        return "[CHOREOGRAPHY-DISCONNECTED] 文案生成点取不回（choreography_profile 不可导入）"
    return _ch.format_line(m)


def _transition_face(project_name):
    """转场面（描述面）的**取数接线**：判据真身与文案单源住 transition_overlap_census。

    与 choreography 同判据：只依赖 HTML，故放在"成片不在位"分支之外。
    """
    try:
        import transition_overlap_census as _tr
    except Exception as e:                              # noqa: BLE001
        return {"untested": f"transition_overlap_census 模块取不回（{type(e).__name__}）"}
    if not project_name:
        return {"untested": "未传 --project-name，无从定位 HTML 项目目录（paths.html_project）"}
    try:
        from _script_env import HTML_BASE
        html = Path(HTML_BASE) / str(project_name) / "index.html"
    except Exception as e:                              # noqa: BLE001
        return {"untested": f"HTML_BASE 取不回（{type(e).__name__}）"}
    return _tr.measure(str(html))


def _tr_format(m):
    try:
        import transition_overlap_census as _tr
    except Exception:                                   # noqa: BLE001
        # 独立前缀：接线断了 ≠ 跑过但取不到数（同 _fo_format／_ch_format 的理由）。
        return "[TRANSITION-DISCONNECTED] 文案生成点取不回（transition_overlap_census 不可导入）"
    return _tr.format_line(m)


def ffprobe_get_metadata(video_path: str) -> Dict[str, Any]:
    """使用 ffprobe 获取视频元数据"""
    try:
        result = subprocess.run(
            [
                'ffprobe',
                '-v', 'error',
                '-show_format', '-show_streams',
                '-of', 'json',
                video_path
            ],
            capture_output=True,
            text=True,
            encoding='utf-8',
            errors='replace',
            timeout=10
        )
        if result.returncode == 0:
            return json.loads(result.stdout)
    except Exception:
        pass
    return {}

def parse_srt_basic(srt_path: str) -> Dict[str, Any]:
    """基本的 SRT 字幕统计"""
    try:
        with open(srt_path, 'r', encoding='utf-8-sig') as f:
            content = f.read()
        
        lines = content.split('\n')
        entry_count = len([l for l in lines if l.strip().isdigit()])
        
        # 提取时间范围
        import re
        times = re.findall(r'(\d+):(\d+):(\d+),(\d+)\s+-->\s+(\d+):(\d+):(\d+),(\d+)',
                          content)
        
        if times:
            # 最后一个条目的结束时间
            last_time = times[-1]
            last_end_ms = (int(last_time[4]) * 3600 +
                          int(last_time[5]) * 60 +
                          int(last_time[6])) * 1000 + int(last_time[7])
            last_end_s = last_end_ms / 1000.0
        else:
            last_end_s = 0.0
        
        return {
            'entry_count': entry_count,
            'lines': len(lines),
            'last_end_time_s': last_end_s,
            'format_valid': entry_count > 0
        }
    except Exception as e:
        return {'error': str(e), 'format_valid': False}

def _file_identity(path) -> Optional[Dict[str, Any]]:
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


def adjudicate_media_qa_artifact(qa_artifact, video_path) -> Optional[Dict[str, Any]]:
    """终检结论的身份绑定：记录 → 交付实物同字节才算同一支片。

    返回 None 表示旧记录没有身份字段（无从追溯，历史结论不回改）；返回 dict 时
    `match` 是裁定结论。调用方负责把 False 计入 issues/gate_integrity。
    """
    if not isinstance(qa_artifact, dict) or not qa_artifact:
        return None
    delivered = _file_identity(video_path)
    match = bool(
        delivered
        and qa_artifact.get("sha256") == delivered.get("sha256")
        and qa_artifact.get("size_bytes") == delivered.get("size_bytes"))
    return {"recorded": qa_artifact, "delivered": delivered, "match": match}


def reconcile_delivery_registry(registry_path, current_video_path=None) -> Dict[str, Any]:
    """交付台账对账：条目 → 实物在位；retired 豁免；当前交付条目字节须一致。

    只报不删：历史条目缺失不翻转本次交付结论（可能是用户主动清理），但必须在
    报告里可见；当前交付条目若已登记而字节不符，说明台账与实物分叉，判红。
    """
    p = Path(registry_path)
    if not p.exists():
        return {"error": "registry missing", "entries": 0}
    try:
        data = json.loads(p.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as e:
        return {"error": f"registry unreadable: {e}", "entries": 0}
    deliveries = data.get("deliveries") if isinstance(data, dict) else None
    if not isinstance(deliveries, list):
        return {"error": "registry has no deliveries list", "entries": 0}
    video_dir = p.parent / "视频"
    missing, retired = [], []
    unmarked = 0
    for entry in deliveries:
        if not isinstance(entry, dict):
            continue
        name = entry.get("video") or ""
        if entry.get("retired"):
            retired.append(name)
            continue
        if not (video_dir / name).is_file():
            missing.append(name)
        if not entry.get("source"):
            unmarked += 1
    current = None
    if current_video_path:
        cur_name = Path(current_video_path).name
        entry = next((e for e in deliveries
                      if isinstance(e, dict) and e.get("video") == cur_name
                      and not e.get("retired")), None)
        if entry is None:
            current = {"registered": False}
        else:
            f = video_dir / cur_name
            actual = f.stat().st_size if f.is_file() else None
            current = {"registered": True,
                       "bytes_match": entry.get("bytes") == actual,
                       "entry_bytes": entry.get("bytes"),
                       "actual_bytes": actual}
    return {"entries": len(deliveries), "missing_artifacts": missing,
            "retired": retired, "unmarked_source": unmarked, "current": current}


def generate_report(
    project_name: str,
    video_file: str,
    subtitle_file: Optional[str] = None,
    state_file: Optional[str] = None,
    audit: bool = False,
    config_file: Optional[str] = None,
    delivery_target: Optional[str] = None
) -> Dict[str, Any]:
    """生成数据驱动的完工报告
    
    参数：
      project_name: 项目名称
      video_file: 视频文件路径（**实际被测位置**，2026-12-07 起可为 temp 候选件）
      subtitle_file: 字幕文件路径
      state_file: pipeline_state.json 路径
      audit: True 时追加交付审计（6 维度治具裁定，见 run_delivery_audit）
      config_file: 项目流水线配置路径（audit=True 时必填）
      delivery_target: config 声明的交付路径。命名/台账类判据按它推导，测量类判据
        始终按 video_file 取数——一份对象的 PASS 不得套到另一份对象上，反之命名判据也
        不得去点一个业务上不存在的落点。缺省＝沿用 video_file（standalone 跑法不变）。
    
    返回：
      完工报告字典
    """
    
    report = {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "project_name": project_name,
        "status": "UNKNOWN",
        "issues": [],
        "data_sources": {},
        "validation": {}
    }
    
    video_path = Path(video_file)
    all_valid = True
    
    # 数据源1：视频文件
    if not video_path.exists():
        report["issues"].append(f"Video file not found: {video_file}")
        all_valid = False
    else:
        video_metadata = ffprobe_get_metadata(str(video_path))
        report["data_sources"]["video_file"] = {
            "path": str(video_path),
            "size_bytes": video_path.stat().st_size,
            "size_mb": video_path.stat().st_size / (1024 * 1024),
            "modified_at": datetime.fromtimestamp(video_path.stat().st_mtime).isoformat(),
            "ffprobe_available": "format" in video_metadata
        }
        # 被测位置与声明的交付目标分列（2026-12-07 A1）：读报告的人据此知道这份结论
        # 量的是哪一份实物、它将发布到哪里。二者同名不同目录是候选态的正常形态。
        if delivery_target:
            report["data_sources"]["video_file"]["declared_delivery_target"] = str(delivery_target)
        video_identity = _file_identity(video_path)
        if video_identity is None:
            report["data_sources"]["video_file"]["sha256"] = None
            report["issues"].append(f"Video identity unreadable: {video_file}")
            all_valid = False
        else:
            report["data_sources"]["video_file"]["sha256"] = video_identity["sha256"]
        
        # 验证：有效的 ffprobe 输出
        if "format" in video_metadata:
            fmt = video_metadata.get("format", {})
            duration = float(fmt.get("duration", -1))
            report["validation"]["video_duration"] = duration
            
            if duration <= 0:
                report["issues"].append(f"Invalid video duration: {duration}")
                all_valid = False
        
        # 验证：音频流存在
        streams = video_metadata.get("streams", [])
        audio_streams = [s for s in streams if s.get("codec_type") == "audio"]
        video_streams = [s for s in streams if s.get("codec_type") == "video"]
        
        # 实测媒体事实（fps/分辨率/编码）：供交付说明直接引用，避免手工填写漂移；
        # 与 config 声明值的一致性拦截由 media_qa_gate 的 declared_matches_measured 负责，报告只如实记录。
        if video_streams:
            vs = video_streams[0]
            fps = None
            m = re.match(r'^(\d+)/(\d+)$', vs.get("r_frame_rate", ""))
            if m and int(m.group(2)) > 0:
                fps = int(m.group(1)) / int(m.group(2))
            report["data_sources"]["video_file"]["measured_fps"] = fps
            report["data_sources"]["video_file"]["measured_resolution"] = (
                f"{vs.get('width')}x{vs.get('height')}"
                if vs.get('width') and vs.get('height') else None)
            report["data_sources"]["video_file"]["video_codec"] = vs.get("codec_name")
        if audio_streams:
            aus = audio_streams[0]
            report["data_sources"]["video_file"]["audio_codec"] = aus.get("codec_name")
            report["data_sources"]["video_file"]["audio_sample_rate"] = aus.get("sample_rate")
        
        report["validation"]["has_video_stream"] = len(video_streams) > 0
        report["validation"]["has_audio_stream"] = len(audio_streams) > 0
        
        if not report["validation"]["has_video_stream"]:
            report["issues"].append("No video stream found in output")
            all_valid = False
        
        if not report["validation"]["has_audio_stream"]:
            report["issues"].append("No audio stream found in output")
            all_valid = False

        # 画面占用（描述面，2026-10-13 复盘评估批）：只出数、不裁定、不进任何退出码。
        # 存在理由不是"补一条门禁"，而是把只能靠肉眼发现的形态写成纸上的数——同日实测
        # 6 块内容永久不可见而终检/审计/回归全绿，三轮观感问题也全部由用户肉眼抓出。
        # 为何不定阈值：跨 9 支已交付成片实测，同一绝对口径横竖屏差 3.8 倍且方向与
        # "健康/病灶"相反，纵向几何下限会错杀 6/9 既有交付（含用户点名验收通过件）。
        # 完整论证与翻转前置住 frame_occupancy 模块 docstring，本处不复制第二份判据。
        # 取数断链按点名处理（不得由"没有这一节"反推"没跑成"还是"跑过且干净"）。
        report["data_sources"]["frame_occupancy"] = _frame_occupancy_face(video_path)
        print("  " + _fo_format(report["data_sources"]["frame_occupancy"]))

    # 动画编排（描述面，2026-11-05 第二支外部参考片实测批）：只出数、不裁定、不进 issues、不进退出码。
    # 与上一面的分工写进 choreography_profile 模块 docstring，本处不复制第二份判据；
    # 刻意放在"成片不在位"分支**之外**——本面只依赖 HTML，无视频产物那一轮照样该有数
    # （放里面＝把只依赖 HTML 的面挂到视频在位性上，属取数断链）。
    report["data_sources"]["choreography"] = _choreography_face(project_name)
    print("  " + _ch_format(report["data_sources"]["choreography"]))

    # 转场重叠（描述面，2026-11-06 转场双曝线）：只出数、不裁定、不进 issues、不进退出码。
    # 与上一面同判据放在"成片不在位"分支之外——本面只依赖 HTML。判据真身与文案单源
    # 住 transition_overlap_census.py，本处只接线；取数断链按点名处理。
    report["data_sources"]["transition_overlap"] = _transition_face(project_name)
    print("  " + _tr_format(report["data_sources"]["transition_overlap"]))

    # 数据源2：字幕文件
    if subtitle_file:
        subtitle_path = Path(subtitle_file)
        if not subtitle_path.exists():
            report["issues"].append(f"Subtitle file not found: {subtitle_file}")
            all_valid = False
        else:
            srt_stats = parse_srt_basic(str(subtitle_path))
            report["data_sources"]["subtitle_file"] = {
                "path": str(subtitle_path),
                "size_bytes": subtitle_path.stat().st_size,
                "size_kb": subtitle_path.stat().st_size / 1024,
                "modified_at": datetime.fromtimestamp(subtitle_path.stat().st_mtime).isoformat(),
                **srt_stats
            }
            
            # 验证：字幕格式有效
            report["validation"]["srt_format_valid"] = srt_stats.get("format_valid", False)
            if not srt_stats.get("format_valid", False):
                report["issues"].append("Subtitle file format invalid or empty")
                all_valid = False
            
            # 验证：字幕不越过视频时长
            if (report["validation"].get("video_duration", -1) > 0 and
                srt_stats.get("last_end_time_s", 0) > 0):
                duration = report["validation"]["video_duration"]
                srt_end = srt_stats.get("last_end_time_s", 0)
                overflow = srt_end - duration
                report["validation"]["srt_time_valid"] = overflow <= 0.5
                
                if overflow > 0.5:
                    report["issues"].append(
                        f"Subtitle overflow: ends at {srt_end:.1f}s, "
                        f"video is {duration:.1f}s (+{overflow:.1f}s)"
                    )
                    all_valid = False
    
    # 数据源3：Pipeline 状态
    if state_file:
        state_path = Path(state_file)
        if state_path.exists():
            try:
                with open(state_path, 'r', encoding='utf-8') as f:
                    pipeline_state = json.load(f)
                
                report["data_sources"]["pipeline_state"] = state_path.name
                
                # 验证：所有必要步骤是否通过
                required_steps = ["preflight", "tts", "timeline", "render", "verify", "postprocess"]
                pipeline_steps = pipeline_state.get("steps", {})
                
                for step in required_steps:
                    if step in pipeline_steps:
                        step_record = pipeline_steps[step]
                        # Support both fingerprint-style "passed" boolean and
                        # pipeline_runner-style "status": "passed" records.
                        is_passed = bool(
                            step_record.get("passed", False)
                            or step_record.get("status", "").lower() == "passed"
                        )
                        # P0（2026-07-29）：类型化跳过（tts_enabled=false 声明的
                        # 纯BGM路径，reason 以 "tts_disabled" 开头）视为满足——
                        # 这是 config 显式声明的合法路径，记入 typed_skips 可审计；
                        # quick-fix 跳过（reason='quick-fix mode'）仍按未通过处理。
                        if (not is_passed and step in ("tts", "timeline")
                                and str(step_record.get("status", "")).lower() == "skipped"
                                and str(step_record.get("reason", "")).startswith("tts_disabled")):
                            is_passed = True
                            report["data_sources"].setdefault("typed_skips", {})[step] = \
                                step_record.get("reason", "")
                        report["validation"][f"step_{step}_passed"] = is_passed
                        
                        if not is_passed:
                            # 透传结构化错误码（有则显示；旧 state 无此字段时不显示）
                            ecode = step_record.get("error_code")
                            suffix = f" [{ecode}]" if ecode else ""
                            report["issues"].append(f"Pipeline step '{step}' did not pass{suffix}")
                            # P0 整改（2026-08-04 prefab 复盘）：失败步骤的子进程日志
                            # 路径透传到报告——用户不再面对"黑盒失败"，可直接打开日志排障
                            log_path = step_record.get("log_path")
                            if log_path:
                                report["issues"].append(f"  ↳ step log: {log_path}")
                            all_valid = False
                    else:
                        report["issues"].append(f"Pipeline step '{step}' not recorded")
                        all_valid = False

                # P0（2026-07-29）：产物-状态一致性检查——存在理由不变：某逃逸脚本
                # 直接覆写过成片的教训。判据形态 2026-10-02 拆为三腿（见
                # evaluate_product_state_consistency docstring）：旧式 abs(mtime −
                # postprocess 完成时刻) 把"落槽后父进程还要跑终检"这段与成片新旧无关的
                # 耗时算进偏差，本仓实测最大 -20.0s、最险一次只剩 0.6s 余量。
                # 无落槽登记时逐字退回旧判据（手工/历史/旧流程交付），并点名回退原因。
                _pp_rec = pipeline_steps.get("postprocess", {}) or {}
                _video_dur_for_tol = float(report["validation"].get("video_duration", 0) or 0)
                _tolerance_s = round(_adaptive_mtime_tolerance(_video_dur_for_tol), 1)
                _marker = None
                _marker_path = (Path(state_file).parent / DELIVERY_COMMIT_MARKER
                                if state_file else None)
                if _marker_path is not None and _marker_path.exists():
                    try:
                        _marker = json.loads(_marker_path.read_text(encoding="utf-8"))
                    except (OSError, ValueError) as _me:
                        _marker = {"_unreadable": str(_me)[:120]}
                _consistent, _psc = evaluate_product_state_consistency(
                    video_path=video_path,
                    pp_started=_pp_rec.get("started"),
                    pp_completed=_pp_rec.get("completed"),
                    commit_marker=_marker,
                    tolerance_s=_tolerance_s)
                _psc["tolerance_basis_duration_s"] = _video_dur_for_tol
                report["data_sources"]["state_product_check"] = _psc
                report["validation"]["product_state_consistent"] = _consistent
                if not _consistent:
                    _failed = [k for k, v in _psc["legs"].items() if v.get("passed") is not True]
                    report["issues"].append(
                        f"Product-state consistency rejected (basis="
                        f"{_psc.get('check_basis')}, failed legs={_failed}): "
                        f"{'; '.join(str(_psc['legs'][k].get('reason')) for k in _failed)}"
                        f" — delivery rejected")
                    all_valid = False

                # 数据源b：验证/质检结果追溯（verifications 节，由 pipeline_runner 合并写入）
                # 向后兼容：旧 state 无此节 → 标注不可追溯（既不崩溃也不误判为失败）。
                verifications = pipeline_state.get("verifications", {})
                if verifications:
                    report["data_sources"]["verifications"] = {
                        k: {"passed": v.get("passed"),
                            "untested": len(v.get("untested") or []),
                            "not_applicable": len(v.get("not_applicable") or [])}
                        for k, v in verifications.items()
                    }
                    # 字幕时间戳来源分布透传到报告：交付说明 md 的实测值以本报告为
                    # 抄写面（temp 下的终检 JSON 不入 git，2026-09-19 普查裁定）。
                    for vres in verifications.values():
                        _src = (vres.get("media_facts") or {}).get(
                            "subtitle_timestamp_source")
                        if _src:
                            report["data_sources"]["subtitle_timestamp_source"] = _src
                            break
                    for vkey, vres in verifications.items():
                        v_passed = bool(vres.get("passed", False))
                        report["validation"][f"verification_{vkey}_passed"] = v_passed
                        # 未测计数与 passed 并列透出：报告不得把"没跑完的检查"记成"通过"，
                        # 也不得与"合法不适用"混算（后者是声明过的豁免）。
                        v_untested = list(vres.get("untested") or [])
                        report["validation"][f"verification_{vkey}_untested"] = len(v_untested)
                        if v_untested:
                            report["issues"].append(
                                f"Verification '{vkey}' incomplete: {len(v_untested)} "
                                f"check(s) UNTESTED — {v_untested[0]}"
                            )
                        if not v_passed:
                            errs = vres.get("errors", [])
                            report["issues"].append(
                                f"Verification '{vkey}' failed: "
                                f"{errs[0] if errs else 'see result details'}"
                            )
                            all_valid = False
                else:
                    report["data_sources"]["verifications"] = "not_recorded (legacy state, not traceable)"

                # 终检身份绑定（2026-10-24）：结论必须与交付实物同字节。旧记录
                # 无此字段时不做追溯裁定（历史结论不回改），但报告须点名。
                _qa_artifact = None
                if isinstance(verifications, dict):
                    _qa_artifact = (verifications.get("media_qa_final") or {}).get(
                        "measured_artifact")
                _artifact_view = adjudicate_media_qa_artifact(_qa_artifact, video_path)
                if _artifact_view is not None:
                    report["data_sources"]["media_qa_artifact"] = _artifact_view
                    report["validation"]["media_qa_artifact_matches_delivered"] = \
                        _artifact_view["match"]
                    if not _artifact_view["match"]:
                        _delivered_id = _artifact_view.get("delivered") or {}
                        report["issues"].append(
                            "Final media QA artifact mismatch: recorded "
                            f"{_qa_artifact.get('path')} "
                            f"({str(_qa_artifact.get('sha256'))[:12]}) != delivered "
                            f"{video_path} "
                            f"({str(_delivered_id.get('sha256'))[:12]})")
                        all_valid = False
                else:
                    report["data_sources"]["media_qa_artifact"] = (
                        "not_recorded (legacy QA result; identity not adjudicated)")

                # 执行位点记了"应做"、verifications 里却没有＝证据缺失。此处只透传不裁定
                # （同 render_cost 口径），裁定在 --audit 第 2 维。
                _expected = pipeline_state.get("verifications_expected")
                if isinstance(_expected, list) and _expected:
                    _absent = sorted(set(_expected) - set(verifications))
                    if _absent:
                        report["data_sources"]["verifications_missing"] = _absent

                # 数据源c：渲染成本度量（render_metrics 节，pipeline_runner 写入，2026-08-19）
                # 只透传不裁定——成本不作质量门禁（预算门禁在渲染时点判定并留痕）；
                # 旧 state 无此节 → 不输出（向后兼容）。
                render_metrics = pipeline_state.get("render_metrics")
                if isinstance(render_metrics, dict):
                    cost = {
                        "full_render_attempts": render_metrics.get("full_render_attempts", 0),
                        "full_render_total_minutes": round(
                            float(render_metrics.get("full_render_total_seconds", 0)) / 60.0, 1),
                        "scene_patch_attempts": render_metrics.get("scene_patch_attempts", 0),
                        "scene_patch_hits": render_metrics.get("scene_patch_hits", 0),
                        "watchdog_kills": render_metrics.get("watchdog_kills", 0),
                        # 与 watchdog_kills 分列：后者＝capture 未完成即空转（产物不可信），
                        # 本项＝capture 已完成后的收尾不退出（产物可能完整），混记会让
                        # "误杀已完成渲染"的信号失真。
                        "watchdog_deadline_kills":
                            render_metrics.get("watchdog_deadline_kills", 0),
                    }
                    decision = pipeline_state.get("render_budget_decision")
                    if isinstance(decision, dict):
                        cost["budget_decision"] = decision
                    # A4 自动执行区间分账（住既有 render_metrics，仅透传不裁定）
                    for _phase_key in ("phase_totals_seconds",
                                       "last_render_phases_seconds",
                                       "last_pre_measurement"):
                        if isinstance(render_metrics.get(_phase_key), dict):
                            cost[_phase_key] = render_metrics[_phase_key]
                    report["data_sources"]["render_cost"] = cost

                # 数据源d：放行决策键与时间轴历史透出（2026-09-21 Lint② 附带建议1/2）。
                # 放行留痕不得只活在 state（temp 不入 git，交付后无从追溯）——参照
                # render_budget_decision 先例统一入 data_sources。键名取
                # duration_budget_decision，与 render_cost.budget_decision（源自
                # render_budget_decision）区分，消除同名两源的误认面。
                # timeline_runs 透出使 _record_timeline_run docstring"完工报告可追溯"
                # 成立（该注释此前比代码承诺得多，与 Lint② 同型第二例）。
                for _skey, _dkey in (("budget_decision", "duration_budget_decision"),
                                     ("media_qa_untested_decision",
                                      "media_qa_untested_decision"),
                                     # 收尾超时后保留产物＝"子进程非零退出被接受"的放行面，
                                     # 不得只活在 state（temp/日志均不入 git），同 render_budget_decision
                                     # 先例只透传不裁定，裁定归内容门禁与 step_verify。
                                     ("render_deadline_salvage",
                                      "render_deadline_salvage"),
                                     # 渲染副本实测门禁的结论与放行面（2026-10-09）：state/temp 均不入
                                     # git，"这轮渲染前问过副本可不可用、谁放的行"须进 git 可追溯面。
                                     # 同 render_budget_decision 口径——只透传不裁定。
                                     ("render_env_check", "render_env_check"),
                                     # 技能版本身份（2026-10-10 根因批）：交付时"这份技能是哪一版、
                                     # 当时是否落后"须与成片同批入 git——消费者侧的版本读数此前
                                     # 无处可查，开发仓侧也无从复核对方报来的问题出在哪一版。
                                     # 同 render_env_check 口径——只透传不裁定。
                                     ("skill_version", "skill_version"),
                                     # 句内停顿审计（2026-10-28 复盘批）：temp/日志均不入 git，
                                     # "这轮渲染前量过多少标点处该停未停"须进 git 可追溯面，
                                     # 否则下一轮又只能靠人耳重新发现。同 frame_occupancy 口径
                                     # ——描述面，只透传不裁定。
                                     ("pause_audit", "pause_audit"),
                                     # 句内停顿**裁定**（2026-11-06 机制批）：上面那条 pause_audit
                                     # 是描述面读数，本键是四态结论与放行归因。裁定面不得只活在
                                     # state（temp/日志均不入 git）——"这轮放行过没有、谁放的"
                                     # 与 duration_budget_decision 同判据进 git 可追溯面。
                                     # 同 render_env_check 口径——只透传不裁定。
                                     ("pause_gate", "pause_gate")):
                    _val = pipeline_state.get(_skey)
                    if isinstance(_val, dict):
                        report["data_sources"][_dkey] = _val
                _render_retry = pipeline_state.get("render_retry")
                if isinstance(_render_retry, dict):
                    report["data_sources"]["render_retry"] = _render_retry
                _runs = pipeline_state.get("timeline_runs")
                if isinstance(_runs, list) and _runs:
                    report["data_sources"]["timeline_runs"] = _runs
            except Exception as e:
                report["issues"].append(f"Failed to read pipeline state: {e}")
                all_valid = False
        else:
            # P0（2026-07-29）：state 文件缺失曾被完全静默旁路（某项目
            # 交付时无任何状态记录却生成了报告）——缺失即无法证明流水线执行过，
            # 显式拒收。
            report["issues"].append(
                f"Pipeline state file missing: {state_file} — cannot verify "
                f"pipeline execution; delivery rejected")
            all_valid = False
    else:
        # P0（2026-07-29）：未提供 state 同样无法核验流水线执行，不再只软提示。
        report["issues"].append(
            "Pipeline state file not provided — cannot verify pipeline execution; "
            "delivery rejected")
        all_valid = False
    
    # 台账对账（2026-10-24）：台账是交付态的权威登记，必须与实物对撞。
    # 历史条目缺失只列出、不翻转本次结论（可能是用户主动清理）；当前交付条目
    # 已登记而字节不符＝台账与实物分叉，判红。
    # 2026-12-07 A1：台账住在交付目标的父目录（`parent.parent`），被测件在候选位时
    # 该路径会指到 temp 下不存在的台账——对账对象是"交付登记 ↔ 这一版实物"，与暂存
    # 落点无关，故按声明的交付目标取；字节比对仍拿实际被测文件（不放宽身份）。
    _registry_path = Path(delivery_target or video_file).parent.parent / "交付登记.json"
    _recon = reconcile_delivery_registry(_registry_path, video_file)
    report["data_sources"]["registry_reconciliation"] = _recon
    _cur = _recon.get("current") or {}
    if _cur.get("registered") and _cur.get("bytes_match") is False:
        report["issues"].append(
            "Delivery registry bytes mismatch for this artifact: recorded "
            f"{_cur.get('entry_bytes')} != actual {_cur.get('actual_bytes')}")
        all_valid = False

    # 总体判定（状态必须来自真实验证结果，禁止硬编码 COMPLETED/PASS/成功）
    if all_valid and not report["issues"]:
        report["status"] = "VALIDATED"
    elif all_valid and report["issues"]:
        report["status"] = "VALIDATED_WITH_ISSUES"
    else:
        report["status"] = "FAILED"
    
    # 验证摘要：只统计布尔型检查项。validation 里的非布尔项（如 video_duration 实测值）
    # 是测量数据而非检查结论，计入总数会产生“10/11通过但0失败”的幽灵项。
    bool_checks = {k: v for k, v in report["validation"].items() if isinstance(v, bool)}
    report["validation_summary"] = {
        "total_checks": len(bool_checks),
        "passed_checks": sum(1 for v in bool_checks.values() if v is True),
        "failed_checks": sum(1 for v in bool_checks.values() if v is False),
        "issues_count": len(report["issues"])
    }

    # 交付审计（--audit）：6 维度治具裁定，替代 SKILL.md 旧版自评量表。
    # 必须在 status/validation_summary 定型之后执行（维度5 消费它们）。
    if audit:
        if not config_file:
            raise ValueError("audit=True requires config_file (delivery audit needs pipeline config)")
        report["audit"] = run_delivery_audit(
            report, video_file, subtitle_file, state_file, config_file,
            delivery_target=delivery_target)

    return report

def main():
    import argparse
    
    parser = argparse.ArgumentParser(description='Generate data-driven project completion report')
    parser.add_argument('--project-name', required=True, help='Project name')
    parser.add_argument('--video-file', required=True, help='Path to output video file')
    parser.add_argument('--subtitle-file', help='Path to output subtitle file')
    parser.add_argument('--state-file', help='Path to pipeline_state.json')
    parser.add_argument('--config-file', help='Pipeline config JSON path (required with --audit)')
    parser.add_argument('--audit', action='store_true',
                        help='Run delivery audit (fixture-verdict dimensions, replaces self-scoring)')
    parser.add_argument('--output-file', help='Output report file path')
    parser.add_argument('--delivery-target',
                        help='config 声明的交付路径：命名/台账类判据按它推导，测量仍按 '
                             '--video-file（2026-12-07 A1 交付恢复整改；缺省＝沿用 --video-file）')
    
    args = parser.parse_args()

    if args.audit and not args.config_file:
        print("ERROR: --audit requires --config-file", file=sys.stderr)
        sys.exit(EXIT_CODE.CONFIG_ERROR)

    report = generate_report(
        project_name=args.project_name,
        video_file=args.video_file,
        subtitle_file=args.subtitle_file,
        state_file=args.state_file,
        audit=args.audit,
        config_file=args.config_file,
        delivery_target=args.delivery_target
    )
    
    # 输出报告
    print("[COMPLETION REPORT]")
    print(f"  Project: {report['project_name']}")
    print(f"  Status: {report['status']}")
    print(f"  Generated: {report['generated_at']}")
    print(f"  Validation: {report['validation_summary']['passed_checks']}/{report['validation_summary']['total_checks']} checks passed")
    
    if report['issues']:
        print(f"\n[ISSUES] ({len(report['issues'])} found)")
        for issue in report['issues']:
            print(f"  - {issue}")
    else:
        print(f"\n[OK] No issues found")

    # 审计段输出与裁定（治具裁定优先于报告状态：审计不过即交付拒收）
    audit = report.get("audit")
    audit_status, audit_reasons = audit_contract.adjudicate_audit(audit)
    print(f"\n[DELIVERY AUDIT] {audit_status}")
    if audit_status == gs.PASS:
        for dim in audit_contract.AUDIT_DIMENSIONS:
            res = audit["dimensions"][dim]
            mark = "N/A" if res.get("applicable", True) is False else "PASS"
            print(f"  [{mark}] {dim}: {res.get('evidence', '')}")
    else:
        for reason in audit_reasons:
            print(f"  - {reason}")
    
    # 保存报告文件
    if args.output_file:
        with open(args.output_file, 'w', encoding='utf-8') as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"\n[OK] Report saved: {args.output_file}")
    
    # 以状态码退出（更新为 Result Object）
    # 审计具有最终裁定权：即使报告 VALIDATED，审计任一维度失败即交付拒收。
    if audit_status != gs.PASS:
        result = Result.failure(
            code=EXIT_CODE.GATE_FAILURE,
            message=f"Delivery audit {audit_status}: {'; '.join(audit_reasons)}",
            data={"audit": audit, "audit_reasons": audit_reasons, "issues": report['issues']}
        )
        result.print_to_stdout()
        sys.exit(result.code)
    if report['status'] in audit_contract.REPORT_PASS_STATES:
        result = Result.success(
            data={
                "report_file": args.output_file,
                "status": report['status'],
                "passed_checks": report['validation_summary']['passed_checks']
            },
            message="Completion report generated successfully"
        )
        result.print_to_stdout()
        sys.exit(result.code)
    else:
        result = Result.failure(
            code=EXIT_CODE.GATE_FAILURE,
            message="Completion report failed validation",
            data={"issues": report['issues']}
        )
        result.print_to_stdout()
        sys.exit(result.code)

if __name__ == '__main__':
    main()
