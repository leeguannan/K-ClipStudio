/**
 * 字幕导入：把外部翻译软件 / Agent 产出的纯中文 `.srt`、或本工具导出的对照 `.txt`
 * 解析回 `SubtitleItem[]`，用于覆盖校对台当前草稿。
 *
 * 纯函数区：不碰 DOM、不碰 fetch、不读全局状态。
 *
 * 两条链路：
 * - `srt`：外部翻译后的纯中文外挂字幕。时间以 `.srt` 为准、毫秒精度；
 *   若 `existing` 里有时间轴吻合的原条目（含非空 `ko`），按时间保留左侧原文对照，
 *   供用户核对；匹配不到就 `ko=""`，绝不拿旧原文错配到新译文上。
 * - `debug_txt`：本工具「导出对照 .txt」的导回。`[id] + 0.1s 时间 + SRC/ZH` 结构；
 *   `[id]` 命中原条目且时间仅差 0.1s 舍入时恢复原毫秒时间；省略 `SRC:` 回填原 `ko`。
 *
 * 所有异常都用中文 Error 说明原因：调用方直接把 `message` 展示在红框里。
 */

import type { SubtitleItem } from "../types/api";

export type ImportFormat = "srt" | "debug_txt";

export interface SubtitleImportOptions {
  /** `.srt` 导入时按时间轴保留左侧原片原文对照；默认 true。 */
  preserveSourceByTime?: boolean;
}

export interface SubtitleImportResult {
  format: ImportFormat;
  /** 按 (start, end) 排序并重排 id = 0..n-1。 */
  items: SubtitleItem[];
  /** 跳过的异常块 / 时间非法等提示。 */
  warnings: string[];
  /** SRT 导入时按时间轴保留原片原文对照的条数。 */
  matchedSourceCount: number;
}

/* -------------------------------------------------------------------------- */
/* 预处理与时间码                                                              */
/* -------------------------------------------------------------------------- */

/**
 * 预处理：剥 UTF-8 BOM、统一换行为 `\n`、剥掉 Agent 输出常见的外层 Markdown 代码块围栏
 * （开头 ```` ```srt ```` / ```` ```txt ```` / ```` ``` ```` 与结尾 ```` ``` ````）。
 */
function preprocessImportText(rawText: string): string {
  let text = (rawText ?? "").replace(/^\ufeff/, "").replace(/\r\n?/g, "\n");
  text = text.trim();
  // 去掉外层围栏：只认整段开头/结尾的那一对，正文里的 ``` 不动。
  const fence = /^```[^\n]*\n([\s\S]*?)\n?```\s*$/;
  if (fence.test(text)) {
    text = text.replace(fence, "$1").trim();
  }
  return text;
}

/**
 * 时间码 → 秒（秒级浮点，round 到 3 位小数）。
 *
 * 支持 `HH:MM:SS,mmm` / `HH:MM:SS.mmm` / `MM:SS,mmm` / `MM:SS.mmm` / `MM:SS`。
 * 分钟与秒位必须 < 60（`HH:MM:SS` 与 `MM:SS` 同口径）。
 */
function timecodeToSeconds(raw: string): number | null {
  const text = raw.trim();
  const match = /^(?:(\d+):)?(\d+):(\d{1,2})(?:[.,](\d+))?$/.exec(text);
  if (!match) return null;
  const [, maybeHour, minuteRaw, secondRaw, fracRaw] = match;
  const minute = Number(minuteRaw);
  const second = Number(secondRaw);
  if (minute >= 60 || second >= 60) return null;
  const hours = maybeHour === undefined ? 0 : Number(maybeHour);
  const frac = fracRaw ? Number(`0.${fracRaw}`) : 0;
  const total = hours * 3600 + minute * 60 + second + frac;
  return Number.isFinite(total) ? Math.round(total * 1000) / 1000 : null;
}

/* -------------------------------------------------------------------------- */
/* 文本清理                                                                    */
/* -------------------------------------------------------------------------- */

/** 去掉常见 ASS / HTML 样式标签后合并空白。 */
function cleanSubtitleText(lines: string[]): string {
  return lines
    .map((line) =>
      line
        .replace(/\{\\[^}]*\}/g, "")
        .replace(/<\/?(?:i|b|font)\b[^>]*>/gi, ""),
    )
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
}

/* -------------------------------------------------------------------------- */
/* SRT 解析                                                                    */
/* -------------------------------------------------------------------------- */

const SRT_TIME_ARROW =
  /^\s*(-?\d{1,3}(?::\d{1,2}){1,2}(?:[.,]\d{1,3})?)\s*-->\s*(-?\d{1,3}(?::\d{1,2}){1,2}(?:[.,]\d{1,3})?)(?:\s+.*)?$/;

interface ParsedCue {
  start: number;
  end: number;
  text: string;
}

/**
 * 解析翻译后的 `.srt`：按空行切块，每块找时间轴行，其后所有行合并为单行文本。
 *
 * @param text 已预处理的文本。
 */
function parseSrtImport(
  text: string,
  existing: readonly SubtitleItem[] | undefined,
  options: SubtitleImportOptions | undefined,
): SubtitleImportResult {
  const warnings: string[] = [];
  const blocks = text.split(/\n\s*\n+/);
  const cues: ParsedCue[] = [];
  let blockNo = 0;
  for (const rawBlock of blocks) {
    const block = rawBlock.replace(/^\n+|\n+$/g, "");
    if (!block.trim()) continue;
    blockNo += 1;
    const lines = block.split("\n");
    const timeIndex = lines.findIndex((line) => line.includes("-->"));
    if (timeIndex < 0) {
      // 既没有时间轴行、内容也非空：可能是注释/说明，跳过并提示。
      warnings.push(`第 ${blockNo} 块缺少时间轴行，已跳过`);
      continue;
    }
    const match = SRT_TIME_ARROW.exec(lines[timeIndex].trim());
    if (!match) {
      warnings.push(`第 ${blockNo} 块时间轴格式非法（${lines[timeIndex].trim()}），已跳过`);
      continue;
    }
    const rawStart = timecodeToSeconds(match[1]);
    const rawEnd = timecodeToSeconds(match[2]);
    if (rawStart === null || rawEnd === null) {
      warnings.push(`第 ${blockNo} 块时间非法（${match[1]} --> ${match[2]}），已跳过`);
      continue;
    }
    const body = lines.slice(timeIndex + 1);
    const spoken = cleanSubtitleText(body);
    if (!spoken) {
      warnings.push(`第 ${blockNo} 块文本为空，已跳过`);
      continue;
    }
    // 保留毫秒精度（round 到 3 位小数）；负起点钳到 0。
    const start = Math.max(0, Math.round(rawStart * 1000) / 1000);
    let end = Math.round(rawEnd * 1000) / 1000;
    if (end < 0) {
      warnings.push(`第 ${blockNo} 块结束时间为负（${match[2]}），已钳到 0`);
      end = 0;
    }
    if (end < start) {
      end = Math.round((start + 0.1) * 1000) / 1000;
      warnings.push(
        `第 ${blockNo} 块结束时间早于开始时间（${match[1]} --> ${match[2]}），已钳为 ${(start + 0.1).toFixed(3)}s`,
      );
    }
    cues.push({ start, end, text: spoken });
  }

  if (!cues.length) {
    throw new Error("未能从 .srt 内容中解析出任何有效字幕（请确认包含标准时间轴行与字幕文本）");
  }

  const preserve = options?.preserveSourceByTime !== false;
  const sources = (existing ?? []).filter((item) => (item.ko ?? "").trim().length > 0);
  const used = new Set<number>();

  /**
   * 找时间区间最吻合的未占用原条目：
   * 1) 精确匹配：|start 差| <= 0.25 且 |end 差| <= 0.25；
   * 2) 否则时间重叠度 >= 60%（交集 / 并集，IoU）。
   * 都不满足返回 -1。
   */
  const findSource = (cue: ParsedCue): number => {
    let best = -1;
    let bestScore = -1;
    for (let i = 0; i < sources.length; i++) {
      if (used.has(i)) continue;
      const orig = sources[i];
      const exact =
        Math.abs(cue.start - orig.start) <= 0.25 + 1e-9 &&
        Math.abs(cue.end - orig.end) <= 0.25 + 1e-9;
      const overlap = Math.max(
        0,
        Math.min(cue.end, orig.end) - Math.max(cue.start, orig.start),
      );
      const cueLen = Math.max(0.001, cue.end - cue.start);
      const origLen = Math.max(0.001, orig.end - orig.start);
      // IoU：交集 / 并集。两条时间轴高度重合才算同一个 cue，避免短句误挂长句原文。
      const ratio = overlap / Math.max(0.001, cueLen + origLen - overlap);
      const ok = exact || ratio >= 0.6 - 1e-9;
      if (!ok) continue;
      // 越接近 1 越优先；精确匹配用 2 的加成确保压过纯重叠项。
      const score = ratio + (exact ? 2 : 0);
      if (score > bestScore) {
        bestScore = score;
        best = i;
      }
    }
    return best;
  };

  let matchedSourceCount = 0;
  const items: SubtitleItem[] = cues.map((cue, index) => {
    let ko = "";
    if (preserve && sources.length) {
      const hit = findSource(cue);
      if (hit >= 0) {
        used.add(hit);
        ko = sources[hit].ko;
        matchedSourceCount += 1;
      }
    }
    return { id: index, start: cue.start, end: cue.end, ko, zh: cue.text };
  });

  return finalize("srt", items, warnings, matchedSourceCount);
}

/* -------------------------------------------------------------------------- */
/* 对照 .txt 解析                                                              */
/* -------------------------------------------------------------------------- */

const TXT_HEADER =
  /^\s*[\[【]\s*(\d+)\s*[\]】]\s*(\d{1,3}(?::\d{1,2}){1,2}(?:[.,]\d{1,2})?)\s*(?:->|-->|→|~|～)\s*(\d{1,3}(?::\d{1,2}){1,2}(?:[.,]\d{1,2})?)\s*$/;
const TXT_FIELD = /^\s*(SRC|ZH)\s*[:：]\s?(.*)$/i;

/** `MM:SS.d` / `HH:MM:SS.d` → 秒（debug_txt 的 0.1 秒时钟）。 */
function debugClockToSeconds(raw: string): number | null {
  const match = /^(?:(\d+):)?(\d+):(\d{1,2})(?:[.,](\d{1,3}))?$/.exec(raw.trim());
  if (!match) return null;
  const [, h, m, s, frac] = match;
  if (Number(s) >= 60) return null;
  return (
    (h ? Number(h) * 3600 : 0) +
    Number(m) * 60 +
    Number(s) +
    (frac ? Number(`0.${frac}`) : 0)
  );
}

/**
 * 解析对照 `.txt` 导回：
 * - 忽略 `#` 注释头；
 * - 宽松兼容 `[0]`/`【0】`、`->`/`-->`/`→`/`~`、`SRC:`/`ZH:`（不区分大小写与全半角冒号）；
 * - `[id]` 命中原条目且两端时间差都 <= 0.11s 时，恢复原条目的毫秒时间；
 * - 省略 `SRC:` 时回填原 `ko`。
 */
function parseDebugTxtImport(
  text: string,
  existing: readonly SubtitleItem[] | undefined,
): SubtitleImportResult {
  const warnings: string[] = [];
  const lines = text.split("\n");
  const byId = new Map<number, SubtitleItem>();
  for (const item of existing ?? []) byId.set(item.id, item);

  interface RawTxt {
    id: number;
    start: number;
    end: number;
    source: string | null;
    zh: string;
  }
  const raws: RawTxt[] = [];
  let current: RawTxt | null = null;
  let headerCount = 0;

  const flush = () => {
    if (!current) return;
    if (current.zh.trim() || (current.source ?? "").trim()) raws.push(current);
    else warnings.push(`[${current.id}] 条目没有任何 SRC / ZH 文本，已跳过`);
    current = null;
  };

  for (const line of lines) {
    const trimmed = line.trim();
    if (!trimmed) {
      flush();
      continue;
    }
    if (trimmed.startsWith("#")) continue;
    const header = TXT_HEADER.exec(trimmed);
    if (header) {
      flush();
      headerCount += 1;
      const id = Number(header[1]);
      const start = debugClockToSeconds(header[2]);
      const end = debugClockToSeconds(header[3]);
      if (start === null || end === null || end < start) {
        warnings.push(`第 ${headerCount} 个时间轴非法（${trimmed}），已跳过`);
        current = null;
        continue;
      }
      current = { id, start, end, source: null, zh: "" };
      continue;
    }
    const field = TXT_FIELD.exec(trimmed);
    if (field && current) {
      const key = field[1].toUpperCase();
      const value = field[2];
      if (key === "SRC") current.source = value;
      else current.zh = value;
      continue;
    }
    if (current) {
      // 看起来像坏掉的时间轴 / 字段头（以 `[`、`【` 开头或带冒号前缀）的行不往中文里吞。
      const looksBrokenHeader =
        /^[\[【]/.test(trimmed) || /^(?:SRC|ZH)\b/i.test(trimmed);
      if (!looksBrokenHeader) {
        // 时间轴之后的普通续行视为上一条的中文文本（宽容被编辑器折行或手写换行的长句）。
        current.zh = `${current.zh} ${trimmed}`.trim();
        continue;
      }
      warnings.push(`已忽略无法识别的行：${trimmed.slice(0, 60)}`);
      continue;
    }
    // 非注释、非时间轴、无当前条目的孤立行
    warnings.push(`已忽略无法识别的行：${trimmed.slice(0, 60)}`);
  }
  flush();

  if (!raws.length) {
    throw new Error("未能从对照文本中解析出任何有效字幕（请确认包含「[序号] 时间 -> 时间」与 SRC:/ZH: 行）");
  }

  const items: SubtitleItem[] = raws.map((raw) => {
    const orig = byId.get(raw.id);
    let start = raw.start;
    let end = raw.end;
    // 省略 SRC 一律回填原原文；有 SRC 则用导入值。
    let ko = raw.source === null ? (orig?.ko ?? "") : raw.source;
    if (orig) {
      // 导出把时间舍入到 0.1s：哪一端在 0.11s 内就说明哪一端没被改过，恢复原毫秒。
      if (Math.abs(start - orig.start) <= 0.11 + 1e-9) start = orig.start;
      if (Math.abs(end - orig.end) <= 0.11 + 1e-9) end = orig.end;
    }
    const safeStart = Math.max(0, Math.round(start * 1000) / 1000);
    let safeEnd = Math.round(Math.max(end, 0) * 1000) / 1000;
    if (safeEnd < safeStart) safeEnd = Math.round((safeStart + 0.1) * 1000) / 1000;
    return {
      id: 0,
      start: safeStart,
      end: safeEnd,
      ko,
      zh: raw.zh.replace(/\s+/g, " ").trim(),
    };
  });
  return finalize("debug_txt", items, warnings, 0);
}

/* -------------------------------------------------------------------------- */
/* 统一入口                                                                    */
/* -------------------------------------------------------------------------- */

/** 排序、重排 id、保证 end >= start。 */
function finalize(
  format: ImportFormat,
  items: SubtitleItem[],
  warnings: string[],
  matchedSourceCount: number,
): SubtitleImportResult {
  const sorted = [...items].sort((a, b) => a.start - b.start || a.end - b.end);
  const out = sorted.map((item, index) => ({
    ...item,
    id: index,
    start: item.start,
    end: item.end < item.start ? Math.round((item.start + 0.1) * 1000) / 1000 : item.end,
  }));
  return { format, items: out, warnings, matchedSourceCount };
}

/** SRT 检测：任何一行含 `-->` 且能解析为时间码就认作 SRT。 */
const SRT_DETECT = /^\s*\d{1,3}(?::\d{1,2}){1,2}[.,]\d{1,3}\s*-->\s*\d{1,3}(?::\d{1,2}){1,2}[.,]\d{1,3}\b/m;
const SRT_LOOSE_ARROW = /\d{1,2}:\d{1,2}(?:[.,]\d{1,3})?\s*-->\s*\d{1,2}:\d{1,2}(?:[.,]\d{1,3})?/;

/**
 * 统一入口：自动识别格式并解析。
 *
 * @throws Error 中文说明（空内容 / 格式不对 / 0 条有效字幕）。
 */
export function parseSubtitleImport(
  rawText: string,
  existing?: readonly SubtitleItem[],
  options?: SubtitleImportOptions,
): SubtitleImportResult {
  const text = preprocessImportText(rawText ?? "");
  if (!text) {
    throw new Error("导入内容为空，请粘贴字幕文本或选择 .srt / .txt 文件");
  }
  // 对照 txt 的 `[id] 时间 -> 时间` 头比 SRT 更具体：先认它，避免带 `-->` 的
  // 对照 txt 被误当 SRT（此时 SRC:/ZH: 行会被吞进字幕正文）。
  const looksLikeDebugTxt =
    /^\s*[\[【]\s*\d+\s*[\]】]\s*\d+[:：]\d+(?:[.,]\d+)?\s*(?:->|-->|→|~|～)/m.test(text);
  if (looksLikeDebugTxt) {
    return parseDebugTxtImport(text, existing);
  }
  // 带毫秒的标准 SRT；再去掉毫秒看宽松形式（`00:01 --> 00:03`），最后才回退对照 txt。
  const looksLikeSrt = SRT_DETECT.test(text) || SRT_LOOSE_ARROW.test(text);
  if (looksLikeSrt) {
    return parseSrtImport(text, existing, options);
  }
  try {
    return parseDebugTxtImport(text, existing);
  } catch (error) {
    // 对照 txt 也解析不出时，抛出明确中文错误，并附上第一条原因。
    const reason = error instanceof Error ? error.message : String(error);
    throw new Error(`无法识别导入格式：${reason}`);
  }
}
