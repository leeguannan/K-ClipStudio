/**
 * 字幕导出：`.srt` 标准外挂字幕 + 对照 `.txt` 复盘稿。
 *
 * 这里是**纯函数区**：不碰 DOM、不碰 fetch、不读全局状态，输入字幕数组，
 * 输出字符串。触发下载的那一层单独放在文件末尾的 `downloadText`，
 * 用浏览器 `Blob` + `<a download>`，**不**走 `window.open`（会被弹窗拦截）
 * 也**不**走 `window.alert`（校对台里弹窗会盖住画面，破坏「所改即所见」）。
 *
 * 关键约定：导出的永远是**当前编辑器里的草稿**，而不是上次保存的版本。
 * 用户在右侧改一个字还没点保存就导出，拿到的必须是改过的内容——这是这个
 * 按钮存在的意义，否则他直接去下后端产出的字幕文件就行了。
 */

import type { SubtitleItem } from "../types/api";

/**
 * 导出 srt 的模式：
 * - `zh`：纯中文单语（成片导出页仍用这个）；
 * - `source`：原片原文单语（校对台「原字幕导出」，交给外部翻译）；
 * - `bilingual`：中韩对照双语。
 */
export type SrtMode = "zh" | "source" | "bilingual";

/** 对照 txt 的头部元信息（由 TaskDetail 从任务详情里可选透传）。 */
export interface DebugTxtMeta {
  title?: string;
  sourceUrl?: string;
  sourceLanguage?: string;
  demucsEnabled?: boolean;
}

/**
 * 秒 → `HH:MM:SS,mmm`（srt 的时间码格式，逗号分隔毫秒）。
 *
 * 与前端其它时间显示（`formatSeconds` 的 `mm:ss.d`）不同：srt 是给播放器与
 * 人眼同时读的交换格式，必须严格 `HH:MM:SS,mmm`、毫秒三位、逗号而非句点，
 * 播放器对这个格式是硬校验，`00:00:01.500` 会直接导致整条字幕被跳过。
 */
export function formatSrtTimecode(seconds: number): string {
  // 负数、NaN、Infinity 一律钳到 0：导出文件宁可多一条 0 起点，也不能吐 `-1:-1`。
  const safe = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  // 先落到毫秒整数再拆时分秒，避免 3599.9999 被拆成 59.9999 秒的浮点尾巴。
  const totalMs = Math.round(safe * 1000);
  const ms = totalMs % 1000;
  const totalSeconds = (totalMs - ms) / 1000;
  const s = totalSeconds % 60;
  const totalMinutes = (totalSeconds - s) / 60;
  const m = totalMinutes % 60;
  const h = (totalMinutes - m) / 60;
  const pad = (value: number, width: number) => String(value).padStart(width, "0");
  return `${pad(h, 2)}:${pad(m, 2)}:${pad(s, 2)},${pad(ms, 3)}`;
}

/**
 * 单条字幕的原文：去首尾空白，把行内换行压成空格。
 *
 * srt 的一条字幕可以是多行，但**我们的字幕条目不应该是多行**——后端按句切分，
 * 多行只可能来自用户粘贴，压平能避免 `\n` 混进时间码行造成解析错位。
 */
function normalizeLine(text: string): string {
  return text.replace(/\s+/g, " ").trim();
}

/**
 * 中文字幕的回退：`zh` 为空时用原文顶上。
 *
 * 中文缺失（模型漏译 / 用户刚新增还没填）时**不能**输出空字幕块——
 * 空块在播放器里是「黑屏两秒什么都没有」，比显示原文更糟。
 */
function zhOrSource(item: SubtitleItem): string {
  const zh = normalizeLine(item.zh ?? "");
  if (zh) return zh;
  return normalizeLine(item.ko ?? "");
}

/**
 * 生成标准 UTF-8 `.srt` 文本。
 *
 * - 序号从 1 递增（srt 规范，**不是**我们内部的 0 起 id）；
 * - 时间码 `HH:MM:SS,mmm --> HH:MM:SS,mmm`；
 * - `zh` 模式只出中文（空则回退原文）；`bilingual` 模式中文在上、原文在下，
 *   用 srt 原生的多行能力做双语，而不是拼成「中文 / 原文」一行。
 *
 * 空条目（原文与中文都空）整条跳过：输出一个只有序号与时间码的空字幕块，
 * 播放器会显示一个空白黑条，属于噪音。
 */
export function formatSrt(
  subtitles: readonly SubtitleItem[],
  mode: SrtMode = "zh",
): string {
  const blocks: string[] = [];
  let index = 0;
  for (const item of subtitles) {
    const source = normalizeLine(item.ko ?? "");
    const zh = zhOrSource(item);
    if (!source && !zh) continue;
    const end = Math.max(item.end, item.start);
    index += 1;
    const lines = [`${formatSrtTimecode(item.start)} --> ${formatSrtTimecode(end)}`];
    if (mode === "source") {
      // 只出原片原文；个别 `ko` 为空的纯中文花字条目回退中文，保证条目数不变、
      // 序号连续，不会让外部翻译拿到的序号与时间轴对不上。`source || zh`
      // 与 `formatSrt` 的 zh 回退同一口径：两列都空才跳过。
      lines.push(source || zh);
    } else if (mode === "bilingual") {
      // 中文在上：观众的视线先落在母语上，原文作为参照在下方。
      if (zh) lines.push(zh);
      if (source && source !== zh) lines.push(source);
    } else if (zh) {
      lines.push(zh);
    }
    blocks.push(`${index}\n${lines.join("\n")}`);
  }
  // srt 块之间用空行分隔；末尾留一个换行，避免部分编辑器把最后一行吞掉。
  return blocks.length ? `${blocks.join("\n\n")}\n` : "";
}

/** 秒 → `mm:ss.d`（与前端时间轴显示一致，便于对照播放器）。 */
function formatClock(seconds: number): string {
  const safe = Number.isFinite(seconds) && seconds > 0 ? seconds : 0;
  // 先按 0.1 秒刻度取整，再拆分钟：3599.96 直接 `toFixed(1)` 会得到 "60.0"，
  // 拼出来是 `59:60.0` 这种非法时间码（秒位必须 < 60）。
  const tenths = Math.round(safe * 10);
  const totalSeconds = Math.floor(tenths / 10);
  const m = Math.floor(totalSeconds / 60);
  const s = totalSeconds - m * 60;
  const frac = tenths - totalSeconds * 10;
  return `${String(m).padStart(2, "0")}:${String(s).padStart(2, "0")}.${frac}`;
}

/**
 * 生成带头部信息的干净对照文本，供复盘与分享。
 *
 * 结构：
 * ```
 * # 标题
 * # 源链接 / 源语种 / 人声分离
 * # 导出时间 / 条数
 *
 * [0] 00:01.2 -> 00:03.4
 * SRC: 원문
 * ZH:  译文
 * ```
 *
 * 用 `#` 做头注释、`SRC:` / `ZH:` 做定宽前缀：粘进聊天窗口、issue、
 * 文档里都不会被 markdown 吃掉结构，也不依赖等宽字体对齐。
 */
export function formatDebugTxt(
  subtitles: readonly SubtitleItem[],
  meta?: DebugTxtMeta,
): string {
  const lines: string[] = [];
  const title = (meta?.title ?? "").trim();
  lines.push(`# ${title || "K-ClipStudio 字幕对照"}`);
  if (meta?.sourceUrl?.trim()) lines.push(`# 源链接：${meta.sourceUrl.trim()}`);
  if (meta?.sourceLanguage?.trim()) lines.push(`# 源语种：${meta.sourceLanguage.trim()}`);
  if (typeof meta?.demucsEnabled === "boolean") {
    lines.push(`# 人声分离：${meta.demucsEnabled ? "已启用" : "未启用"}`);
  }
  lines.push(`# 导出时间：${new Date().toISOString()}`);

  // 先滤掉原文与中文都空的僵尸条目，条数与下面正文严格一致。
  const rows = subtitles.filter(
    (item) => (item.ko ?? "").trim() || (item.zh ?? "").trim(),
  );
  lines.push(`# 条数：${rows.length}`);
  lines.push("");

  for (const item of rows) {
    const source = (item.ko ?? "").trim();
    const zh = (item.zh ?? "").trim();
    lines.push(
      `[${item.id}] ${formatClock(item.start)} -> ${formatClock(item.end)}`,
    );
    lines.push(`SRC: ${source}`);
    lines.push(`ZH:  ${zh}`);
    lines.push("");
  }
  return `${lines.join("\n").trimEnd()}\n`;
}

/**
 * 把文本里的危险字符换成下划线，得到安全文件名。
 *
 * 保留中文与常见符号（用户看得懂导出的是什么），只清掉路径分隔符、
 * 控制字符与 Windows 保留字符——它们是跨平台双击打开失败的主要来源。
 */
export function safeFileName(name: string, fallback = "subtitles"): string {
  const cleaned = name
    .replace(/[\\/:*?"<>|\u0000-\u001f]/g, "_")
    .replace(/^\.+/, "")
    .trim();
  return cleaned || fallback;
}

/**
 * 用 `Blob` + `<a download>` 触发一次浏览器下载。
 *
 * 不用 `window.open(url)`：那会开新标签页、被弹窗拦截、且把内容留在
 * 历史记录里；也不用 `window.alert` 做任何提示——校对台的反馈在按钮上。
 *
 * `typeof document === "undefined"` 直接返回，保证这段代码在 SSR / 单测
 * 环境里 import 不炸。
 */
export function downloadText(
  content: string,
  fileName: string,
  mime = "text/plain;charset=utf-8",
): void {
  if (typeof document === "undefined") return;
  // 带 BOM：Windows 记事本与部分老播放器读无 BOM 的 UTF-8 会变乱码。
  const blob = new Blob(["\ufeff", content], { type: mime });
  const url = URL.createObjectURL(blob);
  const anchor = document.createElement("a");
  anchor.href = url;
  anchor.download = safeFileName(fileName);
  anchor.style.display = "none";
  document.body.appendChild(anchor);
  anchor.click();
  document.body.removeChild(anchor);
  // 立刻 revoke 会让部分浏览器（Safari）在下载开始前就失效，推迟一轮。
  setTimeout(() => URL.revokeObjectURL(url), 0);
}
