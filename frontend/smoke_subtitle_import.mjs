/**
 * v3.7 纯函数自检：字幕导出（source 模式）＋ 翻译后导入（.srt / 对照 .txt）。
 *
 * 运行：node smoke_subtitle_import.mjs
 * 零依赖、零网络：直接 import 前端 TS 纯函数模块（Node 24 原生剥离类型）。
 */

import assert from "node:assert/strict";

import { formatSrt, formatDebugTxt } from "./src/lib/subtitleExport.ts";
import { parseSubtitleImport } from "./src/lib/subtitleImport.ts";

let passed = 0;
function check(name, fn) {
  try {
    fn();
    passed += 1;
    console.log(`  PASS  ${name}`);
  } catch (error) {
    console.error(`  FAIL  ${name}`);
    console.error(error);
    process.exitCode = 1;
  }
}

const existing = [
  { id: 0, start: 0.208, end: 2.451, ko: "안녕하세요", zh: "你好" },
  { id: 1, start: 2.46, end: 5.013, ko: "오늘은 날씨가 좋네요", zh: "今天天气真好" },
  { id: 2, start: 5.5, end: 7.0, ko: "", zh: "纯中文花字" },
];

console.log("== 一、原字幕导出 formatSrt(source) ==");

check("source 模式只输出原片 ko；ko 为空的纯中文条目回退 zh，序号连续", () => {
  const srt = formatSrt(existing, "source");
  assert.equal(
    srt,
    "1\n00:00:00,208 --> 00:00:02,451\n안녕하세요\n\n" +
      "2\n00:00:02,460 --> 00:00:05,013\n오늘은 날씨가 좋네요\n\n" +
      "3\n00:00:05,500 --> 00:00:07,000\n纯中文花字\n",
  );
});

check("zh 模式与 bilingual 模式不受 source 改动影响", () => {
  const zh = formatSrt(existing, "zh");
  assert.equal(
    zh,
    "1\n00:00:00,208 --> 00:00:02,451\n你好\n\n" +
      "2\n00:00:02,460 --> 00:00:05,013\n今天天气真好\n\n" +
      "3\n00:00:05,500 --> 00:00:07,000\n纯中文花字\n",
  );
  const bi = formatSrt(existing, "bilingual");
  assert.match(bi, /你好\n안녕하세요/);
  assert.match(bi, /纯中文花字\n/);
});

console.log("== 二、原字幕导出 → 替换为中文 → 导回 ==");

const translatedSrt = (() => {
  // 模拟外部翻译：保持时间轴/序号，只替换正文为中文。
  return formatSrt(existing, "source")
    .replace("안녕하세요", "你好呀")
    .replace("오늘은 날씨가 좋네요", "今天天气不错")
    .replace("纯中文花字", "纯中文花字（保留）");
})();

check("开启 preserveSourceByTime：条数、毫秒时间、译文准确，原 ko 100% 保留", () => {
  const res = parseSubtitleImport(translatedSrt, existing, {
    preserveSourceByTime: true,
  });
  assert.equal(res.format, "srt");
  assert.equal(res.items.length, 3);
  assert.deepEqual(res.warnings, []);
  assert.equal(res.matchedSourceCount, 2); // 第 3 条原 ko 为空，不计入
  assert.deepEqual(
    res.items.map((i) => [i.id, i.start, i.end, i.ko, i.zh]),
    [
      [0, 0.208, 2.451, "안녕하세요", "你好呀"],
      [1, 2.46, 5.013, "오늘은 날씨가 좋네요", "今天天气不错"],
      [2, 5.5, 7, "", "纯中文花字（保留）"],
    ],
  );
});

check("关闭 preserveSourceByTime：ko 全为 \"\"，译文与时间仍以 .srt 为准", () => {
  const res = parseSubtitleImport(translatedSrt, existing, {
    preserveSourceByTime: false,
  });
  assert.equal(res.items.length, 3);
  assert.equal(res.matchedSourceCount, 0);
  assert.ok(res.items.every((i) => i.ko === ""));
  assert.deepEqual(
    res.items.map((i) => [i.start, i.end, i.zh]),
    [
      [0.208, 2.451, "你好呀"],
      [2.46, 5.013, "今天天气不错"],
      [5.5, 7, "纯中文花字（保留）"],
    ],
  );
});

console.log("== 三、外部 Agent 的纯中文 .srt ==");

const agentSrt =
  "\ufeff```srt\r\n" +
  "1\r\n" +
  "00:00:00.208 --> 00:00:02.451\r\n" +
  "{\\an8}<i>你好</i>，\r\n" +
  "欢迎收看本期节目\r\n\r\n" +
  "2\r\n" +
  "00:02,460 --> 00:05,013\r\n" +
  "<font color=\"#ff0\">今天</font>天气<b>不错</b>\r\n\r\n" +
  "3\r\n" +
  "00:00:05,600 --> 00:00:07,000\r\n" +
  "   \r\n" +
  "```";

check("BOM + 代码围栏 + 逗号/句点毫秒 + 多行中文 + 标签 + 空文本块警告", () => {
  const res = parseSubtitleImport(agentSrt, existing);
  assert.equal(res.format, "srt");
  assert.equal(res.items.length, 2);
  assert.deepEqual(
    res.items.map((i) => [i.id, i.start, i.end, i.zh]),
    [
      [0, 0.208, 2.451, "你好， 欢迎收看本期节目"],
      [1, 2.46, 5.013, "今天天气不错"],
    ],
  );
  assert.equal(res.warnings.length, 1);
  assert.match(res.warnings[0], /文本为空/);
  assert.equal(res.matchedSourceCount, 2);
  assert.deepEqual(res.items.map((i) => i.ko), ["안녕하세요", "오늘은 날씨가 좋네요"]);
});

check("重排时间轴：按 (start, end) 排序并重排 id", () => {
  const srt =
    "10\n00:00:05,000 --> 00:00:06,000\n第二句\n\n" +
    "20\n00:00:01,000 --> 00:00:02,000\n第一句\n";
  const res = parseSubtitleImport(srt, existing);
  assert.deepEqual(
    res.items.map((i) => [i.id, i.start, i.end, i.zh]),
    [
      [0, 1, 2, "第一句"],
      [1, 5, 6, "第二句"],
    ],
  );
  // 第一句时间差过大不匹配（1 vs 0.208、2 vs 2.451 均 >0.25，且重叠不足）；
  // 第二句与第二条 5.013..? 仅端差 0.013/0.987 不达精确也不匹配。
  assert.equal(res.matchedSourceCount, 0);
  assert.ok(res.items.every((i) => i.ko === ""));
});

check("end < start 钳为 start + 0.1 并记 warning；start 负值钳 0", () => {
  const res = parseSubtitleImport(
    "1\n00:00:03,000 --> 00:00:02,000\n倒序时间\n",
    existing,
  );
  assert.equal(res.items.length, 1);
  assert.equal(res.items[0].start, 3);
  assert.equal(res.items[0].end, 3.1);
  assert.equal(res.warnings.length, 1);
  assert.match(res.warnings[0], /结束时间早于开始时间/);
});

check("全新时间轴的纯中文 .srt：匹配不到原文时 ko 为 \"\"", () => {
  const srt = "1\n00:01:00,000 --> 00:01:03,000\n全新的一句\n";
  const res = parseSubtitleImport(srt, existing);
  assert.equal(res.matchedSourceCount, 0);
  assert.equal(res.items[0].ko, "");
  assert.equal(res.items[0].zh, "全新的一句");
});

console.log("== 四、对照 .txt 导回 ==");

const exportedTxt = formatDebugTxt(
  [
    { id: 0, start: 0.208, end: 2.451, ko: "안녕하세요", zh: "你好呀" },
    { id: 1, start: 2.46, end: 5.013, ko: "오늘은 날씨가 좋네요", zh: "今天天气不错" },
  ],
  { title: "测试任务", sourceLanguage: "ko" },
);

check("本工具导出的对照 .txt 导回：[id] 命中且时间仅 0.1s 舍入 → 恢复原毫秒", () => {
  const res = parseSubtitleImport(exportedTxt, existing);
  assert.equal(res.format, "debug_txt");
  assert.equal(res.items.length, 2);
  assert.equal(res.matchedSourceCount, 0);
  assert.deepEqual(
    res.items.map((i) => [i.id, i.start, i.end, i.ko, i.zh]),
    [
      [0, 0.208, 2.451, "안녕하세요", "你好呀"],
      [1, 2.46, 5.013, "오늘은 날씨가 좋네요", "今天天气不错"],
    ],
  );
});

check("宽松兼容：【0】/--> / → / 全半角冒号 / 小写字段；省略 SRC 回填原 ko", () => {
  const txt = [
    "# 注释头应忽略",
    "【0】 00:00.2 --> 00:02.5",
    "zh：导入的新译文",
    "",
    "[1] 00:02.5 → 00:05.0",
    "ZH: 另一句新译文",
    "",
    "[2] 00:05.5 ~ 00:07.0",
    "src: 手写原文",
    "zh: 花字新译文",
  ].join("\n");
  const res = parseSubtitleImport(txt, existing);
  assert.equal(res.format, "debug_txt");
  assert.equal(res.items.length, 3);
  assert.deepEqual(
    res.items.map((i) => [i.id, i.start, i.end, i.ko, i.zh]),
    [
      [0, 0.208, 2.451, "안녕하세요", "导入的新译文"],
      [1, 2.46, 5.013, "오늘은 날씨가 좋네요", "另一句新译文"],
      [2, 5.5, 7, "手写原文", "花字新译文"],
    ],
  );
});

check("时间差超过 0.11s 的 [id] 不恢复原毫秒，以导入时间为准", () => {
  const txt = "[0] 00:00.5 -> 00:02.6\nSRC: 원문\nZH: 译文\n";
  const res = parseSubtitleImport(txt, existing);
  assert.equal(res.items[0].start, 0.5);
  assert.equal(res.items[0].end, 2.6);
});

console.log("== 五、异常输入 ==");

check("空内容 / 仅空白 / 仅围栏 → 中文 Error", () => {
  for (const raw of ["", "   \n\t ", "\ufeff\n", "```srt\n```"]) {
    assert.throws(
      () => parseSubtitleImport(raw, existing),
      (error) => {
        assert.ok(error instanceof Error);
        assert.match(error.message, /导入内容为空|无法识别导入格式/);
        return true;
      },
    );
  }
});

check("坏格式 → 明确中文 Error", () => {
  assert.throws(
    () => parseSubtitleImport("这是一段完全没有时间轴的文本", existing),
    /无法识别导入格式/,
  );
  assert.throws(
    () => parseSubtitleImport("1\n00:00:99,000 --> 00:00:01,000\n非法秒\n", existing),
    /未能从 .srt 内容中解析出任何有效字幕/,
  );
});

check("无 existing 也能解析 .srt（ko 全空）", () => {
  const res = parseSubtitleImport(
    "1\n00:00:01,000 --> 00:00:02,000\n独立导入\n",
  );
  assert.equal(res.items.length, 1);
  assert.equal(res.items[0].ko, "");
  assert.equal(res.matchedSourceCount, 0);
});

if (process.exitCode) {
  console.error(`\nFAILED（通过 ${passed} 项，见上方 FAIL）`);
} else {
  console.log(`\nSUBTITLE IMPORT SMOKE OK —— 全部通过（${passed} 项）`);
}
