/**
 * content_vacuum_precheck 单会话多时刻取证腿。
 *
 * 存在理由（A4）：旧 `shoot()` 每个采样时刻起一次 Chrome 进程（场头 12 场×9 帧＝108 次
 * 启动）。本件在一个 puppeteer 会话内按时刻逐个**重新导航** probe.html?t=<t>（等价于旧
 * 每次新文档：状态复位、场景不串状态），等页内注入探针把 `window.__ready` 置真、字体与
 * 图片就绪后截图——采样点、视口、探针脚本与旧路径逐字同源，只把「每帧一个浏览器进程」
 * 收成「一次会话多时刻」。
 *
 * 用法：node cvp_session_capture.js <jobs.json>
 *   jobs.json = { chrome, probe, size: [w, h], jobs: [{ t, out }, ...] }
 * 退出码：0 成功（stdout 末行 JSON 统计）；3 puppeteer-core 不可用（调用方回退旧路径）；
 *        1 其他失败（调用方按 UNTESTED 处理，不得读成通过）。
 */
'use strict';

const fs = require('fs');
const path = require('path');
const { pathToFileURL } = require('url');

function resolvePuppeteer() {
    const candidates = [];
    if (process.env.NODE_PATH) {
        for (const p of String(process.env.NODE_PATH).split(path.delimiter)) {
            if (p) candidates.push(p);
        }
    }
    const appdata = process.env.APPDATA;
    if (appdata) {
        candidates.push(path.join(appdata, 'npm', 'node_modules', 'hyperframes', 'node_modules'));
    }
    const home = process.env.USERPROFILE || process.env.HOME;
    if (home) candidates.push(path.join(home, 'node_modules'));
    candidates.push(__dirname);
    try {
        return require(require.resolve('puppeteer-core', { paths: candidates }));
    } catch (e) {
        return null;
    }
}

async function settlePage(page) {
    await page.waitForFunction('window.__ready === true', { timeout: 15000 });
    await page.evaluate(async () => {
        if (document.fonts && document.fonts.ready) {
            try { await document.fonts.ready; } catch (e) {}
        }
        const imgs = Array.from(document.images || []);
        await Promise.all(imgs.map(img => img.complete ? null : new Promise(res => {
            img.addEventListener('load', res, { once: true });
            img.addEventListener('error', res, { once: true });
        })));
    });
    await page.evaluate(() => new Promise(res => {
        requestAnimationFrame(() => requestAnimationFrame(() => res(true)));
    }));
}

async function captureSession(spec) {
    const puppeteer = resolvePuppeteer();
    if (!puppeteer) {
        const err = new Error('puppeteer-core unavailable');
        err.code = 'PUPPETEER_UNAVAILABLE';
        throw err;
    }
    const width = Number(spec.size[0]);
    const height = Number(spec.size[1]);
    const browser = await puppeteer.launch({
        executablePath: spec.chrome,
        headless: true,
        args: ['--no-sandbox', '--disable-gpu', '--hide-scrollbars',
               '--force-device-scale-factor=1'],
        defaultViewport: { width, height, deviceScaleFactor: 1 },
    });
    const stats = { ok: true, mode: 'session', launches: 1, samples: 0, jobs: spec.jobs.length };
    try {
        const page = await browser.newPage();
        await page.setViewport({ width, height, deviceScaleFactor: 1 });
        await page.setDefaultNavigationTimeout(60000);
        const base = pathToFileURL(spec.probe).href;
        for (const job of spec.jobs) {
            const url = base + (base.includes('?') ? '&' : '?') + 't=' + job.t;
            // 逐时刻重新导航＝新文档状态复位（与旧进程每帧一份新文档等价）
            await page.goto(url, { waitUntil: 'domcontentloaded' });
            await settlePage(page);
            const drv = await page.evaluate(() =>
                document.documentElement.getAttribute('data-cvp-driver') || '');
            if (drv && drv !== 'ok') {
                throw new Error('timeline driver not ok at t=' + job.t + ' : ' + drv);
            }
            await page.screenshot({ path: job.out, type: 'png' });
            stats.samples += 1;
        }
    } finally {
        try { await browser.close(); } catch (e) {}
    }
    return stats;
}

if (require.main === module) {
    const jobsPath = process.argv[2];
    if (!jobsPath) {
        console.error('usage: node cvp_session_capture.js <jobs.json>');
        process.exit(1);
    }
    (async () => {
        const spec = JSON.parse(fs.readFileSync(jobsPath, 'utf-8'));
        const stats = await captureSession(spec);
        console.log(JSON.stringify(stats));
    })().catch(err => {
        console.error((err && err.stack) || String(err));
        process.exit(err && err.code === 'PUPPETEER_UNAVAILABLE' ? 3 : 1);
    });
}

module.exports = { captureSession, resolvePuppeteer };
