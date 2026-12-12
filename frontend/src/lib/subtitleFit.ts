/**
 * 字幕折行与字号安全缩放：与后端 `ass_builder` 同口径的**轻量**版本。
 *
 * 为什么前后端要各写一份而不是共用：
 *   后端算的是 ASS 的 PlayRes 像素坐标（1080×1920 等比），前端算的是预览
 *   容器里的逻辑像素。两边的坐标系不同，但**折行规则必须逐条一致**，
 *   否则用户在预览里看到的断行位置与成片不一样，这个预览就失去了意义。
 *
 * 因此本文件里所有比例系数、标点表、ASCII token 规则都从
 * `backend/app/workers/ass_builder.py` 逐项抄来，改任何一侧都必须同步另一侧。
 * 为了不让预览比成片更严苛（宁可多折一行也不要溢出的报告），这里保留了
 * 相同的安全边距与兜底逻辑。
 */

/** 全角 / 中文 / 韩文 / 日文 / 全角标点：相对字号的宽度系数。 */
const CJK_WIDTH_RATIO = 1.05;
/** 半角窄标点 / 空格。 */
const NARROW_WIDTH_RATIO = 0.38;
/** 英文字母与数字。 */
const LATIN_WIDTH_RATIO = 0.62;

/**
 * 折行后期望的最大行数。
 *
 * 这不是硬上限：到字号下限（见 :data:`SHRINK_MIN_RATIO`）后如果还装不下，
 * 只能接受更多行——宽度约束永远优先于行数约束。
 */
const MAX_LINES = 2;
/** 字号自动下调的步长（px）与下限。 */
const SHRINK_STEP = 3;
const SHRINK_MIN_RATIO = 0.55;
const SHRINK_MIN_ABS = 28;

/** 不允许出现在行首的标点。 */
const NO_LINE_START = "，。！？、；：）》」,.!?;:)]}%";
/** 可作为断点的字符（断在其后）。 */
const BREAK_AFTER = "，。！？、；：）》」,.!?;: )]}%";

/** 连续 ASCII 字母数字（含紧跟的百分号）作为一个整体，不拆断。 */
const ASCII_TOKEN_RE = /[A-Za-z0-9]+%?/;

/** 判断字符是否按全角宽度估算。 */
function isWideChar(char: string): boolean {
  const code = char.codePointAt(0) ?? 0;
  // ASCII 与拉丁补充区之外的一律按全角算，对 CJK / 韩文 / 日文都成立。
  return code > 0x7f;
}

/** 估算单个字符的像素宽度。 */
function charWidth(char: string, fontSize: number): number {
  if (isWideChar(char)) return fontSize * CJK_WIDTH_RATIO;
  if (/[A-Za-z0-9]/.test(char)) return fontSize * LATIN_WIDTH_RATIO;
  return fontSize * NARROW_WIDTH_RATIO;
}

/** 估算一段文本的像素宽度。 */
export function textWidth(text: string, fontSize: number): number {
  let total = 0;
  for (const char of text) total += charWidth(char, fontSize);
  return total;
}

/**
 * 把文本切成不可再分的折行 token。
 *
 * 连续的 ASCII 字母数字整体保留（`MT`、`SNL`、`100%` 不能被劈成两半），
 * 其余字符逐个切（中文可以在任意字之间断行）。
 */
function splitTokens(text: string): string[] {
  const tokens: string[] = [];
  let index = 0;
  while (index < text.length) {
    const rest = text.slice(index);
    const ascii = ASCII_TOKEN_RE.exec(rest);
    if (ascii && ascii.index === 0) {
      tokens.push(ascii[0]);
      index += ascii[0].length;
      continue;
    }
    tokens.push(text[index]);
    index += 1;
  }
  return tokens;
}

/** 按标点把小句切开（标点留在小句末尾），这是「断在标点之后」的落地方式。 */
function splitClauses(text: string): string[] {
  const clauses: string[] = [];
  let current = "";
  for (const char of text) {
    current += char;
    if (BREAK_AFTER.includes(char)) {
      clauses.push(current);
      current = "";
    }
  }
  if (current) clauses.push(current);
  return clauses.length > 0 ? clauses : [text];
}

/** 逐 token 贪心装行。 */
function wrapByTokens(
  tokens: string[],
  fontSize: number,
  maxWidth: number,
): string[] {
  const lines: string[] = [];
  let current = "";
  let currentWidth = 0;

  for (const token of tokens) {
    const width = textWidth(token, fontSize);
    // 单个 token 就超宽（极端字号下的长英文单词）：硬塞进当前行，交给
    // CSS 的 break-words 兜底——预览里宁可它被浏览器断开，也不能死循环。
    if (currentWidth > 0 && currentWidth + width > maxWidth) {
      lines.push(current);
      current = token;
      currentWidth = width;
      continue;
    }
    current += token;
    currentWidth += width;
  }
  if (current) lines.push(current);
  return lines.length > 0 ? lines : [""];
}

/** 一段（已按 `\N` 拆好的）文本折行。 */
function wrapSegment(
  segment: string,
  fontSize: number,
  maxWidth: number,
): string[] {
  if (!segment) return [""];
  if (textWidth(segment, fontSize) <= maxWidth) return [segment];

  // 先按小句贪心装行，小句本身超宽才退化到逐 token。
  const lines: string[] = [];
  let current = "";
  for (const clause of splitClauses(segment)) {
    if (!current) {
      if (textWidth(clause, fontSize) <= maxWidth) {
        current = clause;
      } else {
        const parts = wrapByTokens(splitTokens(clause), fontSize, maxWidth);
        // 最后一个片段继续参与后续拼接，其余直接定稿。
        lines.push(...parts.slice(0, -1));
        current = parts[parts.length - 1] ?? "";
      }
      continue;
    }
    if (textWidth(current + clause, fontSize) <= maxWidth) {
      current += clause;
      continue;
    }
    lines.push(current);
    if (textWidth(clause, fontSize) <= maxWidth) {
      current = clause;
    } else {
      const parts = wrapByTokens(splitTokens(clause), fontSize, maxWidth);
      lines.push(...parts.slice(0, -1));
      current = parts[parts.length - 1] ?? "";
    }
  }
  if (current) lines.push(current);
  return lines.length > 0 ? lines : [segment];
}

/**
 * 修正孤行标点与末行单字。
 *
 * 两个具体问题，都按中文排版惯例修：
 *   1. 下一行以「，」「。」开头——封面级的排版事故。解法是**从上一行搬字
 *      下来**让标点跟着前一个字走；搬不动才退而把标点**上移**到上一行行尾；
 *   2. 最后一行只剩 1 个字——视觉上像被截断。解法是从上一行**借一个字**
 *      过来凑成 2 字（并整行通常会让上一行超宽，所以不这么做）。
 *
 * **每一次搬移都先确认接收行仍然不超宽**，否则修排版反而制造溢出。
 * 这个校验是与后端 `ass_builder._fix_orphan_punctuation` 共用的口径。
 */
function fixOrphanLines(
  lines: string[],
  fontSize: number,
  maxWidth: number,
): string[] {
  if (lines.length < 2) return lines;

  // ---- 1. 行首禁排标点 ----
  const fixed: string[] = [lines[0]];
  for (const rawLine of lines.slice(1)) {
    let current = rawLine;

    // 最多搬 3 个字，避免把上一行搬空。
    for (let attempt = 0; attempt < 3; attempt += 1) {
      if (!current || !NO_LINE_START.includes(current[0])) break;
      const previous = fixed[fixed.length - 1];
      if (previous.length < 2) break;
      const borrowed = previous[previous.length - 1];
      const candidate = borrowed + current;
      if (textWidth(candidate, fontSize) > maxWidth) break;
      fixed[fixed.length - 1] = previous.slice(0, -1);
      current = candidate;
    }

    // 搬字失败：退而把标点上移到上一行行尾。
    if (current && NO_LINE_START.includes(current[0])) {
      const merged = fixed[fixed.length - 1] + current[0];
      if (textWidth(merged, fontSize) <= maxWidth) {
        fixed[fixed.length - 1] = merged;
        current = current.slice(1);
      }
    }

    if (current) fixed.push(current);
  }

  // ---- 2. 末行孤字 ----
  if (fixed.length >= 2 && [...fixed[fixed.length - 1]].length === 1) {
    const lastIndex = fixed.length - 1;
    const previous = fixed[lastIndex - 1];
    if ([...previous].length >= 2) {
      const candidate = previous[previous.length - 1] + fixed[lastIndex];
      const chars = [...previous];
      if (textWidth(candidate, fontSize) <= maxWidth) {
        fixed[lastIndex - 1] = chars.slice(0, -1).join("");
        fixed[lastIndex] = candidate;
      }
    }
    if ([...fixed[fixed.length - 1]].length === 1) {
      const merged = fixed[fixed.length - 2] + fixed[fixed.length - 1];
      if (textWidth(merged, fontSize) <= maxWidth) {
        fixed[fixed.length - 2] = merged;
        fixed.pop();
      }
    }
  }

  return fixed.filter((line) => line.length > 0);
}

/** 一组行里是否还有任何一行超宽。 */
function anyLineOverflows(
  lines: string[],
  fontSize: number,
  maxWidth: number,
): boolean {
  return lines.some((line) => textWidth(line, fontSize) > maxWidth);
}

/** 折行结果：实际字号 + 行数组。 */
export interface FittedText {
  /** 实际使用的字号：可能因过长而下调。 */
  fontSize: number;
  /** 折出来的各行文本（不含换行符）。 */
  lines: string[];
  /** 是否发生了字号下调（调用方据此决定是否提示）。 */
  shrunk: boolean;
}

/** 安全左右边距占画幅宽度的比例下限（与后端 `_MARGIN_H_RATIO` 一致）。 */
const MARGIN_H_RATIO = 0.05;
/** 色块内边距：相对字号的比例（与后端 `_BOX_PAD_RATIO` 一致）。 */
const BOX_PAD_RATIO = 0.16;
const BOX_PAD_MIN = 8;
/** 描边模式下描边宽度相对字号的比例（与后端 `_OUTLINE_RATIO` 一致）。 */
const OUTLINE_RATIO = 0.06;
const OUTLINE_MIN = 3;
/** 折行时额外扣掉的余量（与后端 `_WRAP_SAFETY_PADDING` 一致）。 */
const WRAP_SAFETY_PADDING = 16;

/**
 * 计算某个字号下的可用文本宽度。
 *
 * 必须**按实际字号**算：色块内边距与描边宽度都是字号的等比函数，用 120 号
 * 算出的 19px 边距去排 66 号字，会白白少掉 16px 可用宽度——实测这会把
 * 「，」这类标点挤到下一行行首。
 */
export function subtitleSafeWidth(
  canvasWidth: number,
  fontSize: number,
  bgEnabled: boolean,
): number {
  const margin = Math.max(0, Math.round(canvasWidth * MARGIN_H_RATIO));
  const pad = bgEnabled
    ? Math.max(BOX_PAD_MIN, Math.round(fontSize * BOX_PAD_RATIO))
    : Math.max(OUTLINE_MIN, Math.round(fontSize * OUTLINE_RATIO));
  return Math.max(1, canvasWidth - 2 * margin - 2 * pad - WRAP_SAFETY_PADDING);
}

/**
 * 按可用宽度折行，必要时逐级下调字号，**保证不溢出**。
 *
 * 宽度约束始终优先于行数约束：多一行观众看不出来，溢出画面是硬性事故。
 * 因此到字号下限后若仍超过 :data:`MAX_LINES`，就接受更多行，但每行都严格
 * 不超宽。
 *
 * @param text 原始文本（可含已有换行）。
 * @param fontSize 目标字号。
 * @param widthFor 给定字号返回该字号下的可用宽度；逐级下调字号时要重算。
 */
export function fitSubtitleText(
  text: string,
  fontSize: number,
  widthFor: (fontSize: number) => number,
): FittedText {
  const segments = text.split(/\r?\n/);
  const targetSize = Math.max(1, Math.round(fontSize));
  const minFontSize = Math.max(
    SHRINK_MIN_ABS,
    Math.round(targetSize * SHRINK_MIN_RATIO),
  );

  let best: string[] = [];
  let bestSize = targetSize;

  for (
    let candidateSize = targetSize;
    candidateSize >= minFontSize;
    candidateSize -= SHRINK_STEP
  ) {
    const maxWidth = widthFor(candidateSize);
    const lines: string[] = [];
    for (const segment of segments) {
      lines.push(...wrapSegment(segment, candidateSize, maxWidth));
    }
    const fixed = fixOrphanLines(lines, candidateSize, maxWidth);
    best = fixed;
    bestSize = candidateSize;

    const clean = !anyLineOverflows(fixed, candidateSize, maxWidth);
    // 宽度守住了、行数也够用：立刻收工，不再继续缩字号。
    if (clean && fixed.length <= MAX_LINES) {
      return {
        fontSize: candidateSize,
        lines: fixed,
        shrunk: candidateSize < targetSize,
      };
    }
    // 宽度守住但行数超过 MAX_LINES：继续缩字号争取塞进两行。
  }

  // 已到字号下限：宽度必须守住，行数只能放宽。
  // 超过 MAX_LINES 的长句没有别的补救手段（字号已经最小），只能接受多行，
  // 但每一行都必须严格不超宽。
  const floorWidth = widthFor(bestSize);
  if (anyLineOverflows(best, bestSize, floorWidth)) {
    // 下限字号仍超宽（极端长句 / 极窄容器）：按行宽硬切，绝不溢出。
    const hard: string[] = [];
    for (const segment of segments) {
      hard.push(...wrapByTokens(splitTokens(segment), bestSize, floorWidth));
    }
    best = hard;
  }

  return {
    fontSize: bestSize,
    lines: best,
    shrunk: bestSize < targetSize,
  };
}
