# -*- coding: utf-8 -*-
"""content_vacuum 零渲染预判器：渲染前秒级裁定场景画面是否会被门禁判空窗。

判据与 visual_boundary_check 同源（行占用覆盖率，非动画节奏），采样时刻复用门禁的
early=start+min(7.5, dur*0.45) / late=start+dur*0.85 两点。instant_preview 每场只取
start+3.0 / end-2.0，覆盖不到这两个时刻，故不能替代本工具。

**空窗判据（本工具不重新定义，只复述）**：某场只有当
`late 覆盖率 ≥ VACUUM_MIN_LATE_COVERAGE` 且 `early/late < VACUUM_EARLY_RATIO` 时才判空窗，
即"画面后来铺满了、但内容晚到"的慢热形态；晚期本身就很低（极简设计）不判。
早期覆盖率单独与 0.35 比较**不是**本工具的规则，代码从未执行过它（2026-10-12 修掉的
一条文案与判据分叉，见 `操作日志.md` 同名条）。

用法：
    python content_vacuum_precheck.py <index.html> [sid:start:dur ...]
    # 省略场景清单时，自动从 HTML 的 `var T = {...}` 与场景 div 推导全部场景窗口
    # 窗口结束＝下一场起点；末场无下一场，取组合自身声明的 data-duration
    python content_vacuum_precheck.py <index.html> --boundaries
    # 场边界零渲染采样（观测面）：按 T 块每个场起点取窗，逐帧量覆盖，
    # 出现"占用恰为 0"的纯平帧即点名该边界。不设门禁、不新增阈值——
    # 占用量（行占比）没有跨项目一致语义，落到某个阈值就是拍脑袋。

退出码：0=全过，1=存在 VACUUM，2=环境/取数失败或**存在无从裁定的场景**（不得读成通过）。
  --boundaries 模式：0=观测完成（读数不改变退出码），2=无从观测。
"""
import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import _script_env  # noqa: F401  (GBK 控制台修复)
from _script_env import SCRIPT_DIR

sys.path.insert(0, str(SCRIPT_DIR))
import visual_boundary_check as vbc  # noqa: E402
import _gate_status as gs  # noqa: E402  四态词汇唯一源，禁止另立同义状态名

def _preview_scratch_dir() -> Path:
    """零渲染留白预判的工作目录：落【项目内受管临时区】（TEMP_BASE 下子目录）。

    2026-10-11 改，两条理由各独立：
    ① 旧实现返回盘根 `{drive}/vw_vacuum_precheck`，依据是同一条"Chrome 在中文路径上
      不可靠"的成文断言——本仓 A/B 实测已证伪（ASCII 组与中文组同为 rc=0、截图 17331
      字节逐位相同；读数与复现命令见 `操作日志.md` [2026-10-11] 预览落点 条）。
    ② 盘根落点不在任何扫描面内，也不在 `_工具/盘根基线.json` 里：中断残留会被盘根
      越界哨兵报成基线外新增，即"生产者与判据互不知情"。现落项目内，随
      `过程产物/临时产物/` 的龄期巡检可见（该面只报不删，属既有覆盖，不假装已自动清理），
      且永不在工作区外造条目。
    """
    return _script_env.TEMP_BASE / "vacuum_precheck"


BASE_DIR = _preview_scratch_dir()
CHROME_CANDIDATES = [
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
]


def find_chrome() -> Path:
    for p in CHROME_CANDIDATES:
        if Path(p).exists():
            return Path(p)
    raise RuntimeError("未找到 Chrome/Edge 可执行文件，无法截图预判")


def composition_duration(html: str):
    """组合总时长＝末场窗口结束的权威源（`#root` 的 data-duration）。

    取该属性而非"最后一场没有下一场就当作 0"：全仓 62 份 index.html 实测 62 份都在位
    （2026-10-12 普查），且它是 HyperFrames 渲染器本数读的那份声明，与画面实际长度同源。
    取不到返回 None，由调用方判 UNTESTED 并点名场景，不得静默少测。
    """
    m = re.search(r'data-duration="([0-9.]+)"', html)
    if not m:
        return None
    try:
        total = float(m.group(1))
    except ValueError:
        return None
    return total if total > 0 else None


# ── 画布尺寸＝零渲染探针的视口（2026-12-04 声学数据篇复盘 P2）────────────
# 存在理由（实测，非推演）：本工具此前固定 `--window-size=1920,1080`。空窗判据的取样带
# 高度由**截图实测帧高**推导（`y0 = h × 120/1080`、下界 `subtitle_safety_line(h)`），
# 于是竖屏件（92 份项目里 20 份声明 1080×1920）被压进横屏视口去量"纵向铺展度"——
# 量的是从未存在过的画面。声学数据篇 s12 的 A/B（同场、同采样时刻、零渲染）：
#   修正前视口 1920×1080 → early 0.2649 / late 0.5473 / ratio 0.484 → OK（漏判）
#   画布视口 1080×1920 → early 0.0167 / late 0.3564 / ratio 0.047 → VACUUM
# 后者与渲染后终检同向（`visual_boundary_check` 在同一片上判 14% vs 40% → FAIL）。
# 判据本身（35%/15%）无需改动：成因是视口而非阈值，调阈值反而把视口错配永久掩盖。
# 修后正向对照：成品帧 0.2439/0.3974 对同一片探针读数 0.2432/0.3944，逐场 Δ ≤ 0.003，
# 即"渲染前同口径"成立。
# 三条腿的次序与 `preview_capture.js:readCompositionSize` 逐字同形（属性 → body CSS →
# 回落），两份读法不一致即"同一事实两套真相"；用例锁定两侧在同批夹具上给同一尺寸。
FALLBACK_COMPOSITION_SIZE = (1920, 1080)
SRC_ATTR = "data-width/data-height"
SRC_BODY = "body CSS width/height 字面声明"
SRC_MISSING = "未声明（回落横屏基线）"
SRC_HALF = "半声明（仅一维，回落横屏基线）"
SRC_INVALID = "非法（非正数或非数字，回落横屏基线）"
SRC_READ_FAILED = "读失败（回落横屏基线）"
_CONFIRMED_SOURCES = (SRC_ATTR, SRC_BODY)

# ── 时间轴驱动状态（2026-12-18 A2 修复批）─────────────────────────────────
# 探针 seek 两腿（全局 tl 或 window.__timelines 唯一条目）取不到/seek 抛错时，两帧
# 都停在 t=0、early==late，旧实现照常出读数甚至 PASS（E4 真 Chrome 实测：无驱动
# 静态页与空初始帧均 rc=0 PASS、两帧 sha256 逐字节相同）。驱动状态由注入脚本写进
# DOM 属性，再用 --dump-dom 读回；非 ok 一律 UNTESTED(2)，不按未 seek 的帧裁定。
DRIVER_ATTR = "data-cvp-driver"
DRIVER_OK = "ok"
DRIVER_NO_DRIVER = "no_driver"
DRIVER_SEEK_ERROR = "seek_error"

_ATTR_W = re.compile(r'data-width\s*=\s*"([^"]*)"')
_ATTR_H = re.compile(r'data-height\s*=\s*"([^"]*)"')
_BODY_BLOCK = re.compile(r'body\s*\{([^}]*)\}')
_BODY_W = re.compile(r'(?:^|[;\s])width\s*:\s*([^;}\s]+)')
_BODY_H = re.compile(r'(?:^|[;\s])height\s*:\s*([^;}\s]+)')


def _parse_positive_int(raw, allow_px=False):
    s = str(raw).strip()
    if allow_px:
        if not s.endswith("px"):
            return None
        s = s[:-2].strip()
    if not re.fullmatch(r'[+-]?\d+', s):
        return None
    n = int(s)
    return n if n > 0 else None


def _fallback_size(source):
    return FALLBACK_COMPOSITION_SIZE[0], FALLBACK_COMPOSITION_SIZE[1], source


def viewport_confirmed(source) -> bool:
    """source 是否来自已确认的合法声明腿（仅属性/body CSS 两腿有效尺寸为真）。"""
    return source in _CONFIRMED_SOURCES


def composition_size(html: str):
    """画布尺寸（＝探针视口）→ (w, h, source)。

    归因六态（不可确认一律回落并各自点名）：属性腿 / body CSS 腿 / 未声明 /
    半声明（仅一维）/ 非法（0、负、非数字）/ 读失败。只有两条声明腿的合法正数
    算「已确认」；其余调用方须落 UNTESTED，不得按回落画布读出 PASS。
    """
    mw, mh = _ATTR_W.search(html), _ATTR_H.search(html)
    if mw or mh:
        if not (mw and mh):
            return _fallback_size(SRC_HALF)
        w = _parse_positive_int(mw.group(1))
        h = _parse_positive_int(mh.group(1))
        if w is None or h is None:
            return _fallback_size(SRC_INVALID)
        return w, h, SRC_ATTR
    m = _BODY_BLOCK.search(html)
    if m:
        bw = _BODY_W.search(m.group(1))
        bh = _BODY_H.search(m.group(1))
        if bw or bh:
            if not (bw and bh):
                return _fallback_size(SRC_HALF)
            w = _parse_positive_int(bw.group(1), allow_px=True)
            h = _parse_positive_int(bh.group(1), allow_px=True)
            if w is None or h is None:
                return _fallback_size(SRC_INVALID)
            return w, h, SRC_BODY
    return _fallback_size(SRC_MISSING)


def viewport_for(html_path: Path):
    """从 HTML 文件取画布尺寸（探针与源件同源，不另立声明）→ (w, h, source)。"""
    try:
        return composition_size(html_path.read_text(encoding="utf-8"))
    except OSError:
        return _fallback_size(SRC_READ_FAILED)


def format_viewport_note(w: int, h: int, source: str) -> str:
    """视口读数行的唯一生成点（各模式共用一份文案，禁止各写一句）。"""
    if viewport_confirmed(source):
        mark = ""
    else:
        mark = (f" ⚠ 画布尺寸未确认（来源：{source}），按 {w}x{h} 回落视口采样"
                "——竖屏件该读数不可信")
    return f"  探针视口 {w}x{h}（来源：{source}）{mark}"


def driver_status_reason(status: str) -> str:
    """驱动状态非 ok 时的人读归因（各出口共用一份文案）。"""
    if status == DRIVER_NO_DRIVER:
        return ("页面取不到时间轴驱动源（全局 tl 或 window.__timelines 单一条目且可 seek），"
                "探针无法 seek 到采样时刻")
    if status == DRIVER_SEEK_ERROR:
        return "时间轴驱动源存在但 pause/seek 失败，探针无法 seek 到采样时刻"
    return f"时间轴驱动状态未确认（status={status!r}）"


def read_driver_status(chrome: Path, probe: Path, work: Path, size) -> str:
    """用 headless Chrome --dump-dom 读回探针回传的时间轴驱动状态。

    `size` 必填且无默认值（与 shoot 同纪律：视口错配即非成片几何读数）。
    DOM 里找不到回传属性一律 raise，由调用方归入 UNTESTED 出口——不得静默当成 ok。
    """
    profile = work / "profile_driver"
    cmd = [
        str(chrome), "--headless=new", "--disable-gpu", "--no-sandbox",
        f"--user-data-dir={profile}",
        "--hide-scrollbars", f"--window-size={size[0]},{size[1]}",
        "--virtual-time-budget=8000", "--force-device-scale-factor=1",
        "--dump-dom", probe.as_uri(),
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"时间轴驱动状态取数超时（180s，视口 {size[0]}x{size[1]}）") from e
    m = re.search(r'data-cvp-driver="([^"]*)"', r.stdout or "")
    if not m:
        raise RuntimeError(
            "页面未回传时间轴驱动状态（Chrome 退出码 "
            f"{r.returncode}）：{(r.stderr or r.stdout or '')[-400:]}")
    return m.group(1)


def scene_starts(html: str):
    """T 块场起点的**唯一解析点** → (ordered_ids, {id: start})。

    两条腿共用：`parse_scenes`（两点采样空窗判据）与 `--boundaries`（场边界采样）。
    各写一份正则＝同一份 T 块有两套读法，改一处口径另一处静默不动。
    顺序：先按场景 div 的 data-scene-id 出现次序取 T 块里有的键，再把 T 块独有的键
    按起点秒数补进来（与旧实现逐字同序，供 parse_scenes 沿用）。
    """
    m = re.search(r"var\s+T\s*=\s*\{([^}]*)\}", html)
    if not m:
        raise RuntimeError("HTML 中未找到 `var T = {...}` 时间块，无法推导场景窗口")
    starts = {k: float(v) for k, v in re.findall(r"(\w+)\s*:\s*([0-9.]+)", m.group(1))}
    ids = re.findall(r'data-scene-id="([^"]+)"', html)
    ordered = [i for i in ids if i in starts]
    for extra in starts:
        if extra not in ordered:
            ordered.append(extra)
    ordered.sort(key=lambda k: starts[k])
    return ordered, starts


def parse_scenes(html: str):
    """从 HTML 推导场景窗口 → (measured, not_applicable, untested)。

    本场窗口结束＝下一场起点；**末场无下一场，取 data-duration**（2026-10-12 修：旧实现
    给末场算出 dur=0 并被下面的最短门槛一并丢弃，5 场项目实测只测 4 场且汇总行不点名
    缺测对象——属"覆盖面窄于措辞"，与 A04/A06 同族）。

    三向分态（不得把"没测"与"按规则不测"压成同一个 bool）：
      measured        [(sid, start, dur)]  进入两点采样
      not_applicable  [(sid, reason)]      短场景豁免，与 visual_boundary_check 同名判据同向
      untested        [(sid, reason)]      窗口无从推导（缺 data-duration／窗口非正）
    """
    ordered, starts = scene_starts(html)
    total = composition_duration(html)
    measured, not_applicable, untested = [], [], []
    for idx, sid in enumerate(ordered):
        nxt = starts[ordered[idx + 1]] if idx + 1 < len(ordered) else None
        if nxt is not None:
            end, source = nxt, "下一场起点"
        elif total is not None:
            end, source = total, "data-duration"
        else:
            untested.append((sid, "末场窗口结束无从推导：无下一场起点，且 HTML 未声明可用的 "
                                  "data-duration（不得按 0 时长把该场当成不存在）"))
            continue
        dur = end - starts[sid]
        if dur <= 0:
            untested.append((sid, f"窗口非正（起点 {starts[sid]:.1f}s ≥ 终点 {end:.1f}s，"
                                  f"终点来源 {source}）——声明自相矛盾，无从裁定"))
            continue
        if dur < vbc.VACUUM_MIN_SCENE_DUR:
            not_applicable.append((sid, f"dur {dur:.1f}s < {vbc.VACUUM_MIN_SCENE_DUR}s"))
            continue
        measured.append((sid, starts[sid], dur))
    return measured, not_applicable, untested


# HTML 里的相对资源引用（图片/脚本/样式）。协议头、data URI 与绝对路径（含 //host）
# 不取——它们不依赖工作目录，复制到探针工作区反而无意义。
_RELATIVE_REF_RE = re.compile(
    r'(?ix)'
    r'(?:'
    r'(?:src|href|poster)\s*=\s*["\']'
    r'(?!https?:|data:|file:|blob:|mailto:|tel:|javascript:|//|/)([^"\'#?]+)'
    r'|url\(\s*["\']?'
    r'(?!https?:|data:|file:|blob:|mailto:|tel:|javascript:|//|/)([^"\')\s#?]+)'
    r'|srcset\s*=\s*["\']([^"\']+)["\']'
    r')'
)
_ANCHOR_OPEN_RE = re.compile(r'<a\b[^>]*>', re.I | re.S)
_REF_SCHEME_RE = re.compile(r'(?i)(?:https?:|data:|file:|blob:|mailto:|tel:|javascript:|//|/)')


def _srcset_urls(srcset: str):
    """按 HTML srcset 候选切出 URL token：URL 是空白分隔的整段，data URI 内逗号不切。"""
    urls = []
    i, n = 0, len(srcset)
    while i < n:
        while i < n and (srcset[i].isspace() or srcset[i] == ','):
            i += 1
        if i >= n:
            break
        j = i
        while j < n and not srcset[j].isspace():
            j += 1
        url = srcset[i:j]
        i = j
        if url.endswith(','):
            url = url.rstrip(',')
            if url:
                urls.append(url)
            continue
        if url:
            urls.append(url)
        k = srcset.find(',', i)
        i = n if k == -1 else k + 1
    return urls


def relative_asset_refs(src: str):
    """被测 HTML 引用的相对路径资源（含 CSS url()/srcset/poster），去重保序。

    `<a href>` 是页面导航不是素材引用，先剥离其开标签；srcset 的 data URI 按
    单个 URL token 解析，内部逗号不得拆成伪引用。
    """
    from urllib.parse import unquote
    out = []
    for m in _RELATIVE_REF_RE.finditer(_ANCHOR_OPEN_RE.sub('', src)):
        raw_vals = []
        if m.group(3) is not None:
            raw_vals.extend(_srcset_urls(m.group(3)))
        else:
            raw_vals.append(m.group(1) if m.group(1) is not None else m.group(2))
        for raw in raw_vals:
            if not raw:
                continue
            if _REF_SCHEME_RE.match(raw.strip()):
                continue
            ref = unquote(raw).strip()
            while ref.startswith("./"):
                ref = ref[2:]
            if ref and ref not in out:
                out.append(ref)
    return out


def copy_referenced_assets(html_src: Path, work: Path, refs):
    """把 HTML 引用的相对资源按原层级复制进探针工作目录。

    存在理由：探针 HTML 落在别处的临时区，`./assets/x.png` 相对它解析不到 → 含图
    场次的覆盖率被**系统性低估**（实测同一场 0.223 → 素材在位后 0.489）。旧实现只
    硬编码复制 gsap.min.js，那是"已知资源名逐个补"，图片这类同案资源仍漏；现按
    HTML 实际引用取数（登记面＝真实读取路径）。

    返回缺失清单并点名：引用了但项目目录里没有＝被测件自身缺陷（该场仍会偏低），
    不得由探针静默兜掉，也不得因为"复制不到"就把整场判成空窗。
    """
    missing = []
    project = html_src.parent
    project_resolved = project.resolve()
    for ref in refs:
        src_path = (project / ref).resolve()
        # 只带项目目录内的引用：指向项目外的引用在探针里同样解析不到，点名而非跟随
        try:
            src_path.relative_to(project_resolved)
        except ValueError:
            missing.append(ref)
            continue
        if not src_path.is_file():
            missing.append(ref)
            continue
        dst = work / ref
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src_path, dst)
    return missing


def make_probe(html_src: Path, work: Path):
    """生成 seek 探针；返回 (probe 路径, 未能带入工作目录的资源引用)。"""
    src = html_src.read_text(encoding="utf-8")
    if "</body>" not in src:
        raise RuntimeError(f"{html_src} 缺少 </body>，无法注入 seek 探针")
    injected = src[: src.rindex("</body>")] + """
<script>
(function () {
  window.__ready = false;
  function detectDriver() {
    var m = location.search.match(/t=([0-9.]+)/);
    var t = m ? parseFloat(m[1]) : 0;
    // 驱动源两腿：全局 tl（本仓 69/69 项目都有），取不到则回退渲染器真正驱动的
    // window.__timelines 注册表（唯一条目）。旧实现只认 tl，注册表写法不同名时
    // 探针静默不 seek——两帧同为 t=0 会让比值恒 1、把空窗判成 OK（漏判而非误杀）。
    var driver = (typeof tl !== 'undefined' && tl && tl.pause && tl.seek) ? tl : null;
    if (!driver) {
      var reg = window.__timelines || {};
      var ks = Object.keys(reg).filter(function (k) { return reg[k] && reg[k].pause && reg[k].seek; });
      if (ks.length === 1) driver = reg[ks[0]];
    }
    var driverState = 'no_driver';
    if (driver) {
      try {
        driver.pause();
        driver.seek(t, false);
        if (typeof gsap !== 'undefined') gsap.ticker.tick();
        driverState = 'ok';
      } catch (e) {
        driverState = 'seek_error';
      }
    } else if (typeof tl !== 'undefined' && tl && tl.pause) {
      driverState = 'seek_error';
    }
    document.documentElement.setAttribute('data-cvp-driver', driverState);
    return driverState;
  }
  // 同步先写一次（--dump-dom 不保证跑到 rAF），再补两帧供后注册驱动的页面刷新读数
  detectDriver();
  requestAnimationFrame(function () {
    requestAnimationFrame(function () {
      detectDriver();
      window.__ready = true;
    });
  });
})();
</script>
</body>"""
    probe = work / "probe.html"
    probe.write_text(injected, encoding="utf-8")
    missing = copy_referenced_assets(html_src, work, relative_asset_refs(src))
    return probe, missing


def shoot(chrome: Path, probe: Path, t: float, out: Path, size):
    """单帧 seek 截图。`size` 必填且无默认值——给默认即等于把视口错配写回缺省形制。"""
    if out.exists():
        out.unlink()
    w, h = size
    cmd = [
        str(chrome), "--headless=new", "--disable-gpu", "--no-sandbox",
        f"--user-data-dir={out.parent / 'profile'}",
        "--hide-scrollbars", f"--window-size={w},{h}",
        "--virtual-time-budget=8000", "--force-device-scale-factor=1",
        f"--screenshot={out}",
        probe.as_uri() + f"?t={t}",
    ]
    try:
        r = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=180)
    except subprocess.TimeoutExpired as e:
        # 2026-12-04 复盘实测：竖屏视口第二轮 s9 截图挂满 180s，TimeoutExpired 既非
        # RuntimeError 亦非 OSError，逃过调用点的 (RuntimeError, OSError) 处理，工具以
        # traceback 退出码 1 收场——而 1 在本工具词汇里＝"有场景判为空窗"，等于把
        # "没测成"报成"测出问题"。归入既有 UNTESTED 出口（退出码 2）。
        tail = (e.stderr or e.output or b"")[-300:]
        if isinstance(tail, (bytes, bytearray)):
            tail = tail.decode("utf-8", "replace")
        raise RuntimeError(
            f"截图超时 t={t}（180s，视口 {w}x{h}）：Chrome 未按时刻出图 {tail}") from e
    if not out.exists():
        raise RuntimeError(
            f"截图失败 t={t}（退出码 {r.returncode}）：{(r.stderr or r.stdout)[-500:]}")


SESSION_CAPTURE_TIMEOUT = 900


def session_capture_timeout(n_jobs):
    """单会话取证超时预算：按时刻数线性给出，并以既有 900s 上限封顶（与 runner 外层单源）。"""
    return min(SESSION_CAPTURE_TIMEOUT, max(180, 60 + 10 * int(n_jobs)))


def capture_jobs(chrome: Path, probe: Path, jobs, size):
    """同一受控浏览器会话内完成多时刻截图（A4）。

    旧 `shoot()` 每个时刻起一次 Chrome 进程（场头 108 帧＝108 次启动）。本腿把
    [(t, out_path), ...] 交给 cvp_session_capture.js：一个浏览器会话内逐时刻
    **重新导航** probe.html?t=<t>（等价旧路径的每次新文档：状态复位、场景不串状态），
    等 `window.__ready`、字体与图片就绪后截图；视口/探针/采样点与旧路径同源。
    返回取数计数；puppeteer 不可用时回退旧逐帧路径并如实记 mode=legacy_fallback。
    """
    jobs = [(float(t), Path(out)) for t, out in jobs]
    if not jobs:
        return {"browser_launches": 0, "samples": 0, "session_mode": "empty"}
    node = shutil.which("node")
    if not node:
        for t, out in jobs:
            shoot(chrome, probe, t, out, size)
        return {"browser_launches": len(jobs), "samples": len(jobs),
                "session_mode": "legacy_fallback_no_node"}
    helper = Path(__file__).resolve().parent / "cvp_session_capture.js"
    if not helper.is_file():
        for t, out in jobs:
            shoot(chrome, probe, t, out, size)
        return {"browser_launches": len(jobs), "samples": len(jobs),
                "session_mode": "legacy_fallback_no_helper"}
    spec = {"chrome": str(chrome), "probe": str(probe),
            "size": [int(size[0]), int(size[1])],
            "jobs": [{"t": t, "out": str(out)} for t, out in jobs]}
    spec_path = Path(probe).parent / "_cvp_session_jobs.json"
    spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding="utf-8")
    timeout = session_capture_timeout(len(jobs))
    try:
        r = subprocess.run(
            [node, str(helper), str(spec_path)],
            capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=timeout)
    except subprocess.TimeoutExpired as e:
        raise RuntimeError(
            f"单会话截图超时（{timeout}s，{len(jobs)} 时刻，视口 {size[0]}x{size[1]}）") from e
    if r.returncode == 3:
        for t, out in jobs:
            shoot(chrome, probe, t, out, size)
        return {"browser_launches": len(jobs), "samples": len(jobs),
                "session_mode": "legacy_fallback_no_puppeteer"}
    if r.returncode != 0:
        tail = ((r.stderr or r.stdout or "").strip().splitlines() or [""])[-1][:300]
        raise RuntimeError(
            f"单会话截图失败（退出码 {r.returncode}）：{tail}")
    stats = {}
    for line in reversed((r.stdout or "").strip().splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                stats = json.loads(line)
                break
            except json.JSONDecodeError:
                continue
    missing = [str(out) for _t, out in jobs if not out.exists()]
    if missing or not isinstance(stats, dict):
        raise RuntimeError(
            f"单会话截图产物缺失 {len(missing)} 项（首项 {missing[0] if missing else 'n/a'}）")
    return {"browser_launches": int(stats.get("launches", 1)),
            "samples": int(stats.get("samples", len(jobs))),
            "session_mode": stats.get("mode", "session")}


def _frame_jobs_for_scene(sid, start, dur, work, size):
    early_t = start + min(7.5, dur * 0.45)
    late_t = start + dur * 0.85
    return [(early_t, work / f"{sid}_early.png"),
            (late_t, work / f"{sid}_late.png")]


def _frame_jobs_for_boundary(sid, start, work, total):
    return [(t, work / f"{sid}_b{int(round(t * 1000)):07d}.png")
            for t in boundary_window(start, total)]


def _frame_jobs_for_head(sid, start, work, total):
    return [(t, work / f"{sid}_h{int(round(t * 1000)):07d}.png")
            for t in head_window(start, total)]


# ── 观察证据身份（A4 重试复用）────────────────────────────────────────────
# 复用只在「同一输入身份」下成立：HTML 字节、实测时间、实际素材、画布、相关判据、
# 浏览器/驱动及必要环境条件任一项变化即令 digest 变化；取数失败/未测不得写入复用缓存。
_IDENTITY_CRITERIA = {
    "vacuum_precheck": ("content_vacuum_precheck.py", "visual_boundary_check.py",
                        "cvp_session_capture.js"),
    "vacuum_heads": ("content_vacuum_precheck.py", "visual_boundary_check.py",
                     "cvp_session_capture.js"),
    "presence": ("presence_check.py", "content_vacuum_precheck.py",
                 "_gsap_time_utils.py", "_gate_status.py",
                 "visual_boundary_check.py"),
}


def _file_sha256(path):
    try:
        p = Path(path)
        return {"sha256": hashlib.sha256(p.read_bytes()).hexdigest(),
                "bytes": p.stat().st_size}
    except OSError:
        return {"missing": True}


def _browser_identity(chrome=None):
    p = None
    if chrome:
        p = Path(chrome)
    else:
        for cand in CHROME_CANDIDATES:
            if Path(cand).exists():
                p = Path(cand)
                break
    if p is None or not p.exists():
        return {"path": str(p) if p is not None else None, "missing": True}
    try:
        st = p.stat()
        return {"path": str(p), "size": st.st_size, "mtime_ns": int(st.st_mtime_ns)}
    except OSError:
        return {"path": str(p), "missing": True}


def _driver_identity():
    node = shutil.which("node")
    node_sig = {"path": node}
    if node:
        try:
            st = Path(node).stat()
            node_sig.update({"size": st.st_size, "mtime_ns": int(st.st_mtime_ns)})
        except OSError:
            pass
    pkg_versions = {}
    candidates = []
    node_path = os.environ.get("NODE_PATH")
    if node_path:
        for entry in node_path.split(os.pathsep):
            if entry:
                candidates.append(Path(entry) / "puppeteer-core" / "package.json")
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates.append(Path(appdata) / "npm" / "node_modules" / "hyperframes" /
                          "node_modules" / "puppeteer-core" / "package.json")
    home = os.environ.get("USERPROFILE") or os.environ.get("HOME")
    if home:
        candidates.append(Path(home) / "node_modules" / "puppeteer-core" / "package.json")
    for cand in candidates:
        try:
            if cand.is_file():
                data = json.loads(cand.read_text(encoding="utf-8"))
                pkg_versions[str(cand)] = {
                    "version": data.get("version"),
                    "sha256": hashlib.sha256(cand.read_bytes()).hexdigest()}
        except (OSError, json.JSONDecodeError):
            continue
    return {"node": node_sig, "puppeteer_core": pkg_versions}


def observation_identity(kind, html_src, criteria_dir=None, chrome=None):
    """观察证据输入身份 → {digest, kind, html_sha256, timing, canvas, assets, criteria, browser, driver}。

    绝不抛异常：每腿取数失败各自记 missing/error，身份仍可比较（不匹配即不复用）。
    """
    html_src = Path(html_src)
    crit_dir = Path(criteria_dir) if criteria_dir is not None else Path(SCRIPT_DIR)
    html_bytes = b""
    try:
        html_bytes = html_src.read_bytes()
    except OSError:
        pass
    html_sha = hashlib.sha256(html_bytes).hexdigest() if html_bytes else "missing"
    html_text = html_bytes.decode("utf-8", errors="replace") if html_bytes else ""
    timing = {}
    try:
        ordered, starts = scene_starts(html_text)
        timing = {"order": ordered, "starts": starts,
                  "duration": composition_duration(html_text)}
    except Exception as e:  # noqa: BLE001
        timing = {"error": str(e)[:120]}
    try:
        w, h, vsrc = composition_size(html_text)
        canvas = {"w": w, "h": h, "source": vsrc}
    except Exception as e:  # noqa: BLE001
        canvas = {"error": str(e)[:120]}
    assets = []
    try:
        for ref in relative_asset_refs(html_text):
            project = html_src.parent.resolve()
            fp = (project / ref).resolve()
            try:
                fp.relative_to(project)
            except ValueError:
                assets.append({"ref": ref, "missing": True})
                continue
            if not fp.is_file():
                assets.append({"ref": ref, "missing": True})
            else:
                assets.append({"ref": ref,
                               "sha256": hashlib.sha256(fp.read_bytes()).hexdigest()})
    except Exception as e:  # noqa: BLE001
        assets = [{"error": str(e)[:120]}]
    criteria = {name: _file_sha256(crit_dir / name)
                for name in _IDENTITY_CRITERIA.get(kind, ())}
    payload = {
        "kind": kind,
        "html_sha256": html_sha,
        "timing": timing,
        "canvas": canvas,
        "assets": assets,
        "criteria": criteria,
        "browser": _browser_identity(chrome),
        "driver": _driver_identity(),
    }
    digest = hashlib.sha256(json.dumps(
        payload, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")).hexdigest()
    return {"digest": digest, **payload}


def lit_bands(image_path, h):
    """点亮行的纵向区段（调试用：判断内容铺在画布哪一段）。"""
    import numpy as np
    from PIL import Image
    arr = np.array(Image.open(image_path).convert("RGB"))
    y0 = round(h * vbc.VACUUM_CONTENT_TOP_RATIO)
    y1 = min(vbc.subtitle_safety_line(h), h - 1)
    band = arr[y0:y1, 20:arr.shape[1] - 20, :]
    bright = (band[:, :, 0].astype(int) > vbc.BRIGHTNESS_THRESHOLD) | \
             (band[:, :, 1].astype(int) > vbc.BRIGHTNESS_THRESHOLD) | \
             (band[:, :, 2].astype(int) > vbc.BLUE_THRESHOLD)
    rows = bright.sum(axis=1) > vbc.CONTENT_PIXEL_THRESHOLD
    out, s = [], None
    for i, v in enumerate(rows):
        if v and s is None:
            s = i
        if not v and s is not None:
            out.append((s + y0, i - 1 + y0))
            s = None
    if s is not None:
        out.append((s + y0, len(rows) - 1 + y0))
    return out


def probe_scene(chrome, probe, sid, start, dur, work, verbose, size, pre_captured=None):
    early_t = start + min(7.5, dur * 0.45)
    late_t = start + dur * 0.85
    cov = {}
    for label, t in (("early", early_t), ("late", late_t)):
        img = work / f"{sid}_{label}.png"
        if pre_captured is None or str(img) not in pre_captured:
            shoot(chrome, probe, t, img, size)
        cov[label] = vbc.measure_content_coverage(img)
        if verbose:
            print(f"    {label} @{t - start:.1f}s cov={cov[label]:.3f} "
                  f"bands={lit_bands(img, vbc.frame_height(img))}")
    ratio = cov["early"] / max(cov["late"], 1e-9)
    # 判据逐字与 visual_boundary_check 的真空窗第二遍同形（同一枚裁定不在两处各写一份）
    vacuum = (cov["late"] >= vbc.VACUUM_MIN_LATE_COVERAGE
              and ratio < vbc.VACUUM_EARLY_RATIO)
    print(f"  {sid:6s} {dur:5.1f}s  early={cov['early']:.3f} late={cov['late']:.3f} "
          f"ratio={ratio:.3f} -> {'VACUUM' if vacuum else 'OK'}")
    return {"sid": sid, "status": gs.FAIL if vacuum else gs.PASS,
            "early": cov["early"], "late": cov["late"], "ratio": ratio}


def format_criterion() -> str:
    """空窗判据的唯一复述处：数值由常量插值，文案里不写死阈值（改常量即改文案）。"""
    return (f"判据＝late ≥ {vbc.VACUUM_MIN_LATE_COVERAGE} 且 early/late < "
            f"{vbc.VACUUM_EARLY_RATIO}（慢热型空窗；早期覆盖率单独与阈值比较不是本工具的规则）")


def summarize(measured, not_applicable, untested, total_scenes):
    """汇总裁定 → (exit_code, lines)。

    三态各证一件事，任一 FAIL 即 1；有 UNTESTED 即 2（"没测成"不得读成通过）；
    实测面为空亦判 2——由"无违规"短路成 PASS 会把"无对象"读成"查过且干净"。
    行数对照（`实测 N/M 场`）写进结论行本身：覆盖面窄于措辞时差额当场可见。
    """
    lines = []
    failed = [r["sid"] for r in measured if r["status"] == gs.FAIL]
    if failed:
        lines.append(f"FAIL: {len(failed)} 个场景预判为空窗 -> {', '.join(failed)}")
        lines.append("修复方向见 新路径实施_踩坑清单与防范检查表.md §4.4（纵向铺展度，不是入场时间）")
        return 1, lines
    if untested:
        lines.append(f"UNTESTED: {len(untested)} 个场景窗口无从推导，未进入测量 -> "
                     + "; ".join(f"{sid}({reason})" for sid, reason in untested))
        lines.append(f"（实测 {len(measured)}/{total_scenes} 场，{format_criterion()}）")
        return 2, lines
    if not measured:
        lines.append(f"UNTESTED: T 块 {total_scenes} 场中无一进入测量（无从裁定，"
                     "不得由\u201c无违规\u201d短路成 PASS）"
                     + (f"；按规则不适用 {len(not_applicable)} 场 -> "
                        + "; ".join(f"{sid}({reason})" for sid, reason in not_applicable)
                        if not_applicable else ""))
        return 2, lines
    lines.append(f"PASS: 实测 {len(measured)}/{total_scenes} 场均不满足空窗判据"
                 f"——{format_criterion()}")
    if not_applicable:
        lines.append(f"NOT_APPLICABLE: 按短场景豁免不测 {len(not_applicable)} 场 -> "
                     + "; ".join(f"{sid}({reason})" for sid, reason in not_applicable))
    return 0, lines


# ── 场边界零渲染采样（--boundaries，观测面）───────────────────────────
# 窗宽取自 2026-10-26 那轮的实测有效窗口：封面→S1 的纯平空帧落在 t=5.4–5.8s
# （场起点 5.5s）——1fps 汇总看不见，10fps 才现形，故窗＝起点前 0.5s 到起点后 1.3s。
# 判据只有一条，且是"恰为 0"：出现占用（visual_boundary_check 的正文区行占比口径）
# 为 0 的纯平帧即点名该边界。不设门禁、不新增阈值——占用量没有跨项目一致语义，
# 阈值落到某处即拍脑袋；本模式因此只出读数，退出码不随读数变化。
BOUNDARY_PRE = 0.5
BOUNDARY_POST = 1.3
BOUNDARY_STEP = 0.1


def format_boundary_window() -> str:
    """取样窗与判据的唯一复述处：数值由常量插值，文案里不写死秒数。"""
    return (f"窗＝场起点−{BOUNDARY_PRE}s ~ 起点+{BOUNDARY_POST}s，"
            f"步长 {BOUNDARY_STEP}s（{round(1 / BOUNDARY_STEP)}fps）")


def boundary_window(start: float, total=None):
    """某场起点前后的采样时刻表（含两端；下界截到 0，上界不超过组合总时长）。"""
    lo = max(0.0, round(start - BOUNDARY_PRE, 3))
    hi = round(start + BOUNDARY_POST, 3)
    if total is not None:
        hi = min(hi, round(float(total), 3))
    out, i = [], 0
    while True:
        t = round(lo + i * BOUNDARY_STEP, 3)
        if t > hi + 1e-9:
            break
        out.append(t)
        i += 1
    return out


def probe_boundary(chrome, probe, sid, start, work, total, verbose, size, pre_captured=None):
    """一场起点的窗内逐帧占用读数 → 该边界行（纯平帧按**原始** cover 判 0，不取舍入值）。"""
    frames = []
    for t in boundary_window(start, total):
        img = work / f"{sid}_b{int(round(t * 1000)):07d}.png"
        if pre_captured is None or str(img) not in pre_captured:
            shoot(chrome, probe, t, img, size)
        raw = vbc.measure_content_coverage(img)
        frames.append((round(t, 2), raw))
        if verbose:
            print(f"    t={t:6.2f}s cov={raw:.4f}")
    blanks = [t for t, raw in frames if raw == 0.0]
    row = {"sid": sid, "start": start, "frames": frames, "blanks": blanks}
    if frames:
        t_min, cov_min = min(frames, key=lambda f: f[1])
        row["min_cov"], row["min_t"] = cov_min, t_min
        print(f"  {sid:6s} T={start:6.2f}s  帧 {len(frames):2d}  "
              f"min={cov_min:.4f}@{t_min:.2f}s  纯平帧 {len(blanks)}"
              + ("".join(f" @{t:.2f}s" for t in blanks[:6]) if blanks else ""))
    else:
        row["min_cov"], row["min_t"] = None, None
        print(f"  {sid:6s} T={start:6.2f}s  帧 0（窗长非正或已被总时长截空）")
    return row


def summarize_boundaries(rows):
    """边界观测汇总裁定 → (exit_code, lines)。

    观测面：退出码只回答"观测完成与否"（0/2），不回答"画面好不好"——有纯平帧与
    没有纯平帧同为 0，读数只进结论行与点名清单。无一行采到帧即判 2：
    "没有读数"不得读成"边界干净"。
    """
    if not rows or not any(r["frames"] for r in rows):
        return 2, ["UNTESTED: 没有任何场起点进入窗内采样（无从观测，"
                   "不得由「没有读数」读成「边界干净」）"]
    named = [r for r in rows if r["blanks"]]
    frames_n = sum(len(r["frames"]) for r in rows)
    lines = []
    if named:
        lines.append(f"OBSERVED: {len(rows)} 个场起点 / {frames_n} 帧——{len(named)} 个边界"
                     "出现占用恰为 0 的纯平帧 -> " + ", ".join(r["sid"] for r in named))
        for r in named:
            lines.append(f"  - {r['sid']} 起点 {r['start']:.2f}s：纯平 {len(r['blanks'])} 帧 @ "
                         + ", ".join(f"{t:.2f}s" for t in r["blanks"]))
    else:
        lines.append(f"OBSERVED: {len(rows)} 个场起点 / {frames_n} 帧——全部帧占用 > 0，"
                     "未观测到纯平帧")
    empty = [r["sid"] for r in rows if not r["frames"]]
    if empty:
        lines.append(f"UNTESTED: {len(empty)} 个起点无采样帧（窗长非正或总时长截空）-> "
                     + ", ".join(empty))
    lines.append(f"口径：{format_boundary_window()}；判据＝占用恰为 0 即点名该边界。"
                 "本模式是观测面、不设门禁——退出码不随读数变化（0=观测完成、2=无从观测）；"
                 "占用量无跨项目一致语义，故不给 PASS/FAIL，也不新增阈值。")
    return 0, lines


def run_boundaries(html_src: Path, verbose: bool):
    """--boundaries 入口：取 T 块场起点 → 逐边界采窗 → 观测结论。"""
    try:
        html_text = html_src.read_text(encoding="utf-8")
        ordered, starts = scene_starts(html_text)
    except RuntimeError as e:
        print(f"UNTESTED: {e}", file=sys.stderr)
        return 2
    if not ordered:
        print("UNTESTED: T 块未给出任何场起点，边界采样无对象", file=sys.stderr)
        return 2
    total = composition_duration(html_text)
    work = BASE_DIR / f"bnd_{html_src.parent.name}"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        chrome = find_chrome()
        probe, missing = make_probe(html_src, work)
        w, h, vsrc = composition_size(html_text)
        print(f"场边界零渲染采样（观测面，不设门禁）: {html_src.parent.name}")
        print(format_viewport_note(w, h, vsrc))
        print(f"  {format_boundary_window()}")
        if missing:
            print(f"  ⚠ HTML 引用了但未能带入工作目录的资源 {len(missing)} 项 -> "
                  + ", ".join(missing[:8])
                  + ("…" if len(missing) > 8 else "")
                  + "（该边界占用仍会偏低，属被测件引用问题）")
        driver_state = read_driver_status(chrome, probe, work, (w, h))
        if driver_state != DRIVER_OK:
            raise RuntimeError(
                f"时间轴不可驱动（状态={driver_state}）：{driver_status_reason(driver_state)}"
                "——边界帧未被 seek，无从观测")
        jobs = []
        for sid in ordered:
            jobs.extend(_frame_jobs_for_boundary(sid, starts[sid], work, total))
        cap = capture_jobs(chrome, probe, jobs, (w, h))
        pre_captured = {str(p) for _t, p in jobs}
        rows = [probe_boundary(chrome, probe, sid, starts[sid], work, total, verbose,
                               (w, h), pre_captured=pre_captured)
                for sid in ordered]
        _ = cap
    except (RuntimeError, OSError) as e:
        print(f"UNTESTED: {e}", file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(work, ignore_errors=True)
    code, lines = summarize_boundaries(rows)
    gate_reasons = []
    if not viewport_confirmed(vsrc):
        gate_reasons.append(f"画布尺寸未确认（来源：{vsrc}），按 {w}x{h} 回落视口采样")
    if missing:
        gate_reasons.append("引用素材无法定位 " + str(len(missing)) + " 项 -> "
                            + ", ".join(missing[:8]) + ("…" if len(missing) > 8 else ""))
    if gate_reasons:
        code = 2
        lines = [f"UNTESTED: {'；'.join(gate_reasons)}——边界读数不得读成已验证（观测未完成）"]
    for line in lines:
        print(line)
    return code


# ── 场头低占用描述面（--heads，2026-11-11 复盘批；**不是门禁**）──────────
# 存在理由（实测，非取舍声明）：某深色底候选片每个场起点后 0.5–3.2s 只有左上标题、
# 正文 stagger 尚未起，blackdetect 在**裸片**上量出 7 段暗场（最长 2.56s），其中一段
# 与字幕重叠 1.7s 超终检阈 1.0s ⇒ no_black_frame_with_subtitle FAIL，三轮全量渲染
# 各约 20 分钟才暴露。两条既有零渲染腿都看不见它：主模式取样在 +7.5s / +0.85×窗长，
# 覆盖不到场头；--boundaries 的判据是"占用恰为 0"，而那些帧占用 0.0149（标题还在）。
# 本面只把场头 0~4s 的像素占用摆到渲染之前：逐场最低值、最低三场、+1.0s 处占用
# （该时刻与终检黑场-字幕重叠阈同源，只作读数时刻、不作阈值）。不裁定、不设阈值、
# 退出码不随读数变化——与 frame_occupancy / choreography_profile 同档（2026-10-10 常设裁定）。
HEAD_POST = 4.0
HEAD_STEP = 0.5
HEAD_READ_T = 1.0
HEAD_RISE_FRAC = 0.5


def head_rise_offset(frames, start):
    """场头「正文起量时刻」＝自 +HEAD_READ_T 起首个占用 ≥ 窗末占用一半的采样偏移。

    为何需要它（实测，不是推演）：min 读数在修前修后都可能是同一个值——r03 修前
    13 场里 11 场 min 同为 0.0149（场头那一瞬只有标题），病灶场 s8 混在并列里，
    「最低三场」按序取前三个根本点不到它。改用窗末占用做**自参照**后，s8 由
    +3.50s 变 +1.50s（并发线把 st1 锚 3.2→1.40），而未被改的 s9 前后同为 +1.50s。
    两条口径陷阱都由实测排除：①参照取窗内 **max** 不行——+0.0s 那帧是上一场
    尚未退场的画面（实测 0.3662／0.4689），max 恒被它占据，"首个≥半 max" 恒为
    +0.00s＝零区分力；②搜索起点必须 ≥ +HEAD_READ_T，否则同样被那帧污染。
    窗末占用 ≤0 或窗内始终未达半值 → None（无从读数，不得写成 0）。
    本量是描述面口径常数，不是阈值：不裁定、不阻断、不进退出码。
    """
    if not frames:
        return None
    ref = frames[-1][1]
    if ref is None or ref <= 0:
        return None
    for t, cov in frames:
        if t - start >= HEAD_READ_T - 1e-9 and cov >= HEAD_RISE_FRAC * ref:
            return round(t - start, 2)
    return None


def format_head_window() -> str:
    """取样窗的唯一复述处：数值由常量插值，文案不写死秒数。"""
    return (f"窗＝场起点 ~ 起点+{HEAD_POST:g}s，步长 {HEAD_STEP:g}s；"
            f"另单列 +{HEAD_READ_T:g}s 处占用（读数时刻，非阈值）")


def head_window(start: float, total=None):
    """某场起点后的采样时刻表（含两端；上界不超过组合总时长）。"""
    lo = round(max(0.0, start), 3)
    hi = round(start + HEAD_POST, 3)
    if total is not None:
        hi = min(hi, round(float(total), 3))
    out, i = [], 0
    while True:
        t = round(lo + i * HEAD_STEP, 3)
        if t > hi + 1e-9:
            break
        out.append(t)
        i += 1
    return out


def probe_head(chrome, probe, sid, start, work, total, verbose, size, pre_captured=None):
    """一场起点的场头窗内逐帧占用读数 → 该场行（min 与 +1.0s 读数同源）。"""
    frames = []
    for t in head_window(start, total):
        img = work / f"{sid}_h{int(round(t * 1000)):07d}.png"
        if pre_captured is None or str(img) not in pre_captured:
            shoot(chrome, probe, t, img, size)
        raw = vbc.measure_content_coverage(img)
        frames.append((round(t, 2), raw))
        if verbose:
            print(f"    t={t:6.2f}s cov={raw:.4f}")
    row = {"sid": sid, "start": start, "frames": frames}
    if frames:
        t_min, cov_min = min(frames, key=lambda f: f[1])
        row["min_cov"], row["min_t"] = cov_min, t_min
        mark = round(start + HEAD_READ_T, 2)
        at = [v for t, v in frames if abs(t - mark) < 1e-6]
        row["cov_at_mark"] = at[0] if at else None
        row["rise_t"] = head_rise_offset(frames, start)
        shown = f"{row['cov_at_mark']:.4f}" if row["cov_at_mark"] is not None else "n/a"
        rise = f"+{row['rise_t']:.2f}s" if row["rise_t"] is not None else "未达"
        print(f"  {sid:6s} T={start:6.2f}s  帧 {len(frames):2d}  "
              f"min={cov_min:.4f}@{t_min:.2f}s  +{HEAD_READ_T:g}s={shown}  起量={rise}")
    else:
        row["min_cov"], row["min_t"], row["cov_at_mark"] = None, None, None
        row["rise_t"] = None
        print(f"  {sid:6s} T={start:6.2f}s  帧 0（窗长非正或已被总时长截空）")
    return row


def format_head_lines(data):
    """读数行的唯一生成点（CLI 与 pipeline_runner 共用，禁止各写一份文案）。"""
    if data.get("status") != "OBSERVED":
        return ["[VACUUM-HEAD] UNTESTED — " + str(data.get("reason") or "场头取数未成")
                + "（不阻断；不得读成已验证）"]
    low = "／".join(f"{r['sid']} {r['min_cov']:.4f}@{r['min_t']:.2f}s"
                   for r in data.get("lowest", []))
    late = "／".join(
        f"{r['sid']} " + (f"+{r['rise_t']:.2f}s" if r.get("rise_t") is not None else "未达")
        for r in data.get("latest_rise", []))
    lines = [
        f"[VACUUM-HEAD] 描述面不裁定：{data['scenes']} 个场起点 / {data['frames']} 帧，"
        f"场头 0~{HEAD_POST:g}s 最低占用中位 {data['min_cov_median']:.4f}；最低三场 {low}",
        f"[VACUUM-HEAD] 正文起量最晚三场 {late}"
        f"（起量＝自 +{HEAD_READ_T:g}s 起首个占用 ≥ 窗末占用 {HEAD_RISE_FRAC:g} 倍的采样偏移；"
        "未达＝窗内始终未到该值）",
        "    读法：" + format_head_window() + "。深色底上『场头只有标题』与终检"
        "黑场-字幕重叠是同一形态；**起量时刻比 min 更能指向病灶**——min 在多场并列时"
        "点不到被改的那一场（实测 r03 修前 11 场 min 同为 0.0149）。本读数供渲染前对照入场锚"
        "（首条正文 tween 锚 ≤ T.sN+1.0s，见 HyperFrames_HTML模板参考基准.md §2.2）。"
        "不设阈值、不阻断。",
    ]
    if data.get("untested"):
        lines.append("[VACUUM-HEAD] UNTESTED: " + str(len(data["untested"]))
                     + " 个起点无采样帧 -> " + ", ".join(data["untested"]))
    return lines


def summarize_heads(rows):
    """场头观测汇总 → (exit_code, lines, data)。退出码只答观测完成与否（0/2）。"""
    if not rows or not any(r["frames"] for r in rows):
        data = {"status": "UNTESTED", "scenes": len(rows), "frames": 0,
                "reason": "没有任何场起点进入场头窗采样（无从观测，"
                          "不得由「没有读数」读成「场头干净」）",
                "lowest": [], "latest_rise": [],
                "untested": [r["sid"] for r in rows]}
        return 2, format_head_lines(data), data
    ok = [r for r in rows if r.get("min_cov") is not None]
    vals = sorted(r["min_cov"] for r in ok)
    med = vals[len(vals) // 2]
    lowest = [{"sid": r["sid"], "min_cov": r["min_cov"], "min_t": r["min_t"],
               "cov_at_mark": r.get("cov_at_mark")}
              for r in sorted(ok, key=lambda r: r["min_cov"])[:3]]
    # 起量最晚＝正文来得最迟的场；None（窗内未达半值）比任何秒数都晚，排最前
    latest_rise = [{"sid": r["sid"], "rise_t": r.get("rise_t"),
                    "min_cov": r["min_cov"]}
                   for r in sorted(ok, key=lambda r: (r.get("rise_t") is not None,
                                                      -(r.get("rise_t") or 0.0),
                                                      r["sid"]))[:3]]
    data = {"status": "OBSERVED", "scenes": len(rows),
            "frames": sum(len(r["frames"]) for r in rows),
            "min_cov_median": med, "lowest": lowest, "latest_rise": latest_rise,
            "untested": [r["sid"] for r in rows if not r["frames"]]}
    return 0, format_head_lines(data), data


def head_untested(reason: str, as_json: bool, scenes: int = 0):
    """--heads 未测出口的单点：stderr 点名 ＋（--json 时）同因的机器可读对象。

    存在理由（实测）：消费侧 pipeline_runner 按 stdout 首个 '{' 解析，未测出口
    若只写 stderr，它报出的就是自己的解析异常 "substring not found" —— 真实断链
    原因被顶替，作者无从知道断在哪条腿（A06 同族：取数断链须点名）。
    """
    print(f"UNTESTED: {reason}", file=sys.stderr)
    if as_json:
        print(json.dumps({"status": "UNTESTED", "scenes": scenes, "frames": 0,
                          "reason": reason, "lowest": [], "untested": []},
                         ensure_ascii=False))
    return 2


def run_heads(html_src: Path, verbose: bool, as_json: bool = False):
    """--heads 入口：取 T 块场起点 → 逐场采场头窗 → 描述面读数。"""
    try:
        html_text = html_src.read_text(encoding="utf-8")
        ordered, starts = scene_starts(html_text)
    except RuntimeError as e:
        return head_untested(str(e), as_json)
    if not ordered:
        return head_untested("T 块未给出任何场起点，场头采样无对象", as_json)
    total = composition_duration(html_text)
    work = BASE_DIR / f"head_{html_src.parent.name}"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    stats = {"browser_launches": 0, "samples": 0, "session_mode": None}
    try:
        chrome = find_chrome()
        probe, missing = make_probe(html_src, work)
        w, h, vsrc = composition_size(html_text)
        print(f"场头低占用零渲染采样（描述面，不设门禁）: {html_src.parent.name}")
        print(format_viewport_note(w, h, vsrc))
        print(f"  {format_head_window()}")
        if missing:
            print(f"  ⚠ HTML 引用了但未能带入工作目录的资源 {len(missing)} 项 -> "
                  + ", ".join(missing[:8])
                  + ("…" if len(missing) > 8 else "")
                  + "（该场头占用仍会偏低，属被测件引用问题）")
        driver_state = read_driver_status(chrome, probe, work, (w, h))
        if driver_state != DRIVER_OK:
            raise RuntimeError(
                f"时间轴不可驱动（状态={driver_state}）：{driver_status_reason(driver_state)}"
                "——场头帧未被 seek，无从观测")
        stats["browser_launches"] += 1  # read_driver_status 的 --dump-dom 进程
        jobs = []
        for sid in ordered:
            jobs.extend(_frame_jobs_for_head(sid, starts[sid], work, total))
        cap = capture_jobs(chrome, probe, jobs, (w, h))
        stats["browser_launches"] += int(cap.get("browser_launches", 0))
        stats["samples"] += int(cap.get("samples", 0))
        stats["session_mode"] = cap.get("session_mode")
        pre_captured = {str(p) for _t, p in jobs}
        rows = [probe_head(chrome, probe, sid, starts[sid], work, total, verbose,
                           (w, h), pre_captured=pre_captured)
                for sid in ordered]
    except (RuntimeError, OSError) as e:
        return head_untested(str(e), as_json, len(ordered))
    finally:
        shutil.rmtree(work, ignore_errors=True)
    code, lines, data = summarize_heads(rows)
    data["viewport"] = [w, h]
    data["viewport_source"] = vsrc
    data["browser_launches"] = stats["browser_launches"]
    data["samples"] = stats["samples"]
    data["session_mode"] = stats["session_mode"]
    gate_reasons = []
    if not viewport_confirmed(vsrc):
        gate_reasons.append(f"画布尺寸未确认（来源：{vsrc}），按 {w}x{h} 回落视口采样")
    if missing:
        gate_reasons.append("引用素材无法定位 " + str(len(missing)) + " 项 -> "
                            + ", ".join(missing[:8]) + ("…" if len(missing) > 8 else ""))
    if gate_reasons:
        code = 2
        data["status"] = "UNTESTED"
        data["reason"] = "；".join(gate_reasons) + "，不得读成已验证"
        lines = [format_head_lines(data)[0],
                 f"[VACUUM-HEAD] ⚠ {'；'.join(gate_reasons)}——该读数不可信"]
    for line in lines:
        print(line)
    if as_json:
        print(json.dumps(data, ensure_ascii=False))
    return code


def _write_stats_json(path, stats):
    if not path:
        return
    try:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(stats, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def main():
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("html", help="项目 index.html 路径")
    ap.add_argument("scenes", nargs="*",
                    help="sid:start:dur，省略则自动从 HTML 的 T 块推导全部场景")
    ap.add_argument("--quiet", action="store_true", help="不打印点亮行区段")
    ap.add_argument("--boundaries", action="store_true",
                    help="场边界零渲染采样（观测面，不设门禁；忽略场景清单参数）")
    ap.add_argument("--heads", action="store_true",
                    help="场头低占用描述面（场起点后 0~4s；不设门禁；忽略场景清单参数）")
    ap.add_argument("--json", action="store_true",
                    help="--heads 末尾追加机器可读 JSON（供 pipeline_runner 消费）")
    ap.add_argument("--stats-json", default=None,
                    help="把本次取数计数（浏览器启动/采样/会话模式）写入指定 JSON")
    args = ap.parse_args()

    html_src = Path(args.html).resolve()
    if not html_src.is_file():
        if args.heads:
            return head_untested(f"找不到 {html_src}", args.json)
        print(f"UNTESTED: 找不到 {html_src}", file=sys.stderr)
        return 2

    if args.boundaries:
        return run_boundaries(html_src, not args.quiet)

    if args.heads:
        return run_heads(html_src, not args.quiet, args.json)

    if args.scenes:
        triples = []
        for spec in args.scenes:
            parts = spec.rsplit(":", 2)
            if len(parts) != 3:
                print(f"UNTESTED: 场景参数格式应为 sid:start:dur，收到 {spec}", file=sys.stderr)
                return 2
            triples.append((parts[0], float(parts[1]), float(parts[2])))
        not_applicable, untested = [], []
    else:
        html_text = html_src.read_text(encoding="utf-8")
        try:
            triples, not_applicable, untested = parse_scenes(html_text)
        except RuntimeError as e:
            print(f"UNTESTED: {e}", file=sys.stderr)
            return 2
        if not triples and not not_applicable and not untested:
            print("UNTESTED: T 块未给出任何场景窗口，无从裁定", file=sys.stderr)
            return 2
    total_scenes = len(triples) + len(not_applicable) + len(untested)
    w, h, vsrc = viewport_for(html_src)

    work = BASE_DIR / f"run_{html_src.parent.name}"
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    stats = {"browser_launches": 0, "samples": 0, "session_mode": None}
    try:
        chrome = find_chrome()
        probe, missing = make_probe(html_src, work)
        print(f"content_vacuum 预判（零渲染，判据与 visual_boundary_check 同源）: {html_src.parent.name}")
        print(format_viewport_note(w, h, vsrc))
        if missing:
            print(f"  ⚠ HTML 引用了但未能带入工作目录的资源 {len(missing)} 项 -> "
                  + ", ".join(missing[:8])
                  + ("…" if len(missing) > 8 else "")
                  + "（该场覆盖率仍会偏低，属被测件引用问题，不因此判空窗）")
        driver_state = read_driver_status(chrome, probe, work, (w, h))
        if driver_state != DRIVER_OK:
            raise RuntimeError(
                f"时间轴不可驱动（状态={driver_state}）：{driver_status_reason(driver_state)}"
                "——探针未真正 seek 到采样时刻，不得读成已验证")
        stats["browser_launches"] += 1  # read_driver_status 的 --dump-dom 进程
        for sid, reason in untested:
            print(f"  {sid:6s} 无从推导窗口 -> UNTESTED（{reason}）")
        jobs = []
        for sid, s, d in triples:
            jobs.extend(_frame_jobs_for_scene(sid, s, d, work, (w, h)))
        cap = capture_jobs(chrome, probe, jobs, (w, h))
        stats["browser_launches"] += int(cap.get("browser_launches", 0))
        stats["samples"] += int(cap.get("samples", 0))
        stats["session_mode"] = cap.get("session_mode")
        pre_captured = {str(p) for _t, p in jobs}
        results = [probe_scene(chrome, probe, sid, s, d, work, not args.quiet, (w, h),
                               pre_captured=pre_captured)
                   for sid, s, d in triples]
    except (RuntimeError, OSError) as e:
        _write_stats_json(args.stats_json, stats)
        print(f"UNTESTED: {e}", file=sys.stderr)
        return 2
    finally:
        shutil.rmtree(work, ignore_errors=True)
    _write_stats_json(args.stats_json, stats)

    code, lines = summarize(results, not_applicable, untested, total_scenes)
    if not viewport_confirmed(vsrc):
        if code == 1:
            lines.insert(0, f"视口来源：{vsrc}，按 {w}x{h} 回落视口采样——"
                            "已测 FAIL 优先保留，不因尺寸/素材未确认降级")
        else:
            code = 2
            lines = [f"UNTESTED: 画布尺寸未确认（来源：{vsrc}），按 {w}x{h} 回落视口采样；"
                     "不得按回落画布得出 PASS（竖屏件该读数不可信）"]
    else:
        lines.insert(0, f"视口来源：{vsrc}，按画布实测 {w}x{h} 采样")
    if missing:
        miss_note = ("引用素材无法定位 " + str(len(missing)) + " 项 -> "
                     + ", ".join(missing[:8]) + ("…" if len(missing) > 8 else ""))
        if code == 1:
            if viewport_confirmed(vsrc):
                lines.insert(1, f"⚠ {miss_note}——已测 FAIL 优先保留，"
                                "不因尺寸/素材未确认降级")
        else:
            code = 2
            if viewport_confirmed(vsrc):
                lines = [f"UNTESTED: {miss_note}；引用素材无法定位时覆盖率读数不得读成 PASS"]
            else:
                lines = [f"UNTESTED: 画布尺寸未确认（来源：{vsrc}），按 {w}x{h} 回落视口采样；"
                         f"{miss_note}；不得按未确认读数得出 PASS"]
    for line in lines:
        print(line)
    return code


if __name__ == "__main__":
    sys.exit(main())
