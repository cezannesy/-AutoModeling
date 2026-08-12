/**
 * MAS 截图/矢量导出核心（Electron 内嵌 Chromium）
 *
 * 由主进程以截图模式调用： AModeling.exe --mas-capture <config.json>
 * 只做渲染，不启动正常应用（不碰 license / 后端 / 单实例锁 / 托盘）。
 *
 * config.json:
 * {
 *   "viewport": { "width": 1280, "height": 800 },   // 可选，默认 1280x800
 *   "resultPath": "C:/.../result.json",              // 可选，逐张结果写这里供后端读
 *   "targets": [
 *     {
 *       "file": "D:/.../fig.html",                   // 本地 HTML 文件（或 "url")
 *       "out": "D:/.../figures/fig.pdf",             // 输出绝对路径 (.pdf 矢量 / .png 位图)
 *       "format": "pdf",                             // 可选，缺省按 out 后缀推断
 *       "waitMs": 1200,                              // 可选，加载后额外等待（默认 1000）
 *       "waitForSelector": ".ready",                 // 可选，等元素出现（优先于 waitMs 下限）
 *       "fullPage": false                            // 可选（仅 png）
 *     }
 *   ]
 * }
 *
 * format=pdf：用 Electron printToPDF 出「矢量 PDF」——量内容真实像素 → 页面尺寸=内容
 *   (px/96=inch) → margins=0 → 单页无白边、文字真矢量，等效 drawio --crop，供论文
 *   \includegraphics 直接引用。字体走系统字体（Windows 自带雅黑）。
 *
 * 退出码：0=全部成功；1=有失败（stderr 明细 + resultPath JSON）；3=配置/致命错误。
 */
'use strict'

import { app, BrowserWindow } from 'electron'
import { readFileSync, writeFileSync, mkdirSync } from 'node:fs'
import { dirname, extname } from 'node:path'
import { pathToFileURL } from 'node:url'

// 无头/无 GPU 更稳（服务器、后台、部分国产机型）。
app.disableHardwareAcceleration()
app.commandLine.appendSwitch('no-sandbox')
app.commandLine.appendSwitch('disable-gpu')
app.commandLine.appendSwitch('disable-software-rasterizer')

interface CaptureTarget {
  file?: string
  url?: string
  out: string
  format?: 'pdf' | 'png'
  waitMs?: number
  waitForSelector?: string
  fullPage?: boolean
}

interface CaptureConfig {
  viewport?: { width?: number; height?: number }
  resultPath?: string
  targets: CaptureTarget[]
}

interface TargetResult {
  out: string
  ok: boolean
  format: string
  widthPx?: number
  heightPx?: number
  error?: string
}

function fail(message: string): never {
  process.stderr.write(message + '\n')
  app.exit(3)
  throw new Error(message)
}

async function renderTarget(target: CaptureTarget, viewport: { width: number; height: number }): Promise<TargetResult> {
  const format = (target.format || (extname(target.out).toLowerCase() === '.png' ? 'png' : 'pdf')) as 'pdf' | 'png'
  const win = new BrowserWindow({
    show: false,
    width: viewport.width,
    height: viewport.height,
    webPreferences: {
      offscreen: true,
      // Figures are trusted local HTML the workflow itself wrote; no remote content.
      javascript: true,
      images: true,
      sandbox: false,
    },
  })
  try {
    const location = target.url ? target.url : pathToFileURL(target.file || '').toString()
    await win.loadURL(location)
    // KaTeX/formula rendering changes content size — wait for it BEFORE measuring.
    if (target.waitForSelector) {
      await win.webContents.executeJavaScript(
        `new Promise((resolve) => {
           const found = () => document.querySelector(${JSON.stringify(target.waitForSelector)});
           if (found()) return resolve(true);
           const obs = new MutationObserver(() => { if (found()) { obs.disconnect(); resolve(true); } });
           obs.observe(document.documentElement, { childList: true, subtree: true });
           setTimeout(() => { obs.disconnect(); resolve(false); }, 8000);
         })`,
      ).catch(() => undefined)
    }
    await new Promise((resolve) => setTimeout(resolve, Math.max(0, target.waitMs ?? 1000)))

    mkdirSync(dirname(target.out), { recursive: true })

    if (format === 'png') {
      const image = await win.webContents.capturePage()
      writeFileSync(target.out, image.toPNG())
      const size = image.getSize()
      return { out: target.out, ok: true, format, widthPx: size.width, heightPx: size.height }
    }

    // Measure the true content pixel box so the PDF page is exactly the content:
    // one figure = one page, zero margins, pure vector (px/96 = inch).
    const box = (await win.webContents.executeJavaScript(
      `(() => {
         const d = document.documentElement, b = document.body;
         const w = Math.ceil(Math.max(d.scrollWidth, b ? b.scrollWidth : 0, d.offsetWidth));
         const h = Math.ceil(Math.max(d.scrollHeight, b ? b.scrollHeight : 0, d.offsetHeight));
         return { w, h };
       })()`,
    )) as { w: number; h: number }
    const widthPx = Math.max(1, box.w || viewport.width)
    const heightPx = Math.max(1, box.h || viewport.height)
    const data = await win.webContents.printToPDF({
      printBackground: true,
      margins: { top: 0, bottom: 0, left: 0, right: 0 },
      pageSize: { width: widthPx / 96, height: heightPx / 96 },
      preferCSSPageSize: false,
    })
    writeFileSync(target.out, data)
    return { out: target.out, ok: true, format, widthPx, heightPx }
  } catch (error) {
    return { out: target.out, ok: false, format, error: error instanceof Error ? error.message : String(error) }
  } finally {
    win.destroy()
  }
}

export async function runCaptureMode(configPath: string): Promise<void> {
  await app.whenReady()
  let config: CaptureConfig
  try {
    config = JSON.parse(readFileSync(configPath, 'utf8')) as CaptureConfig
  } catch (error) {
    fail(`Invalid capture config: ${error instanceof Error ? error.message : String(error)}`)
  }
  if (!Array.isArray(config.targets) || config.targets.length === 0) fail('Capture config has no targets')
  const viewport = {
    width: Math.max(1, config.viewport?.width || 1280),
    height: Math.max(1, config.viewport?.height || 800),
  }
  const results: TargetResult[] = []
  for (const target of config.targets) {
    if (!target || !target.out || !(target.file || target.url)) {
      results.push({ out: (target && target.out) || '', ok: false, format: 'pdf', error: 'target requires out and file/url' })
      continue
    }
    results.push(await renderTarget(target, viewport))
  }
  if (config.resultPath) {
    try {
      mkdirSync(dirname(config.resultPath), { recursive: true })
      writeFileSync(config.resultPath, JSON.stringify({ results }, null, 2), 'utf8')
    } catch {
      /* result file is best-effort */
    }
  }
  const failures = results.filter((r) => !r.ok)
  for (const f of failures) process.stderr.write(`capture failed: ${f.out} — ${f.error}\n`)
  app.exit(failures.length ? 1 : 0)
}

