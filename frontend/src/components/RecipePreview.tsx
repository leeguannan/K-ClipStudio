/**
 * 所见即所得预览画布（RecipePreview）。
 *
 * 核心取舍：画布以「逻辑像素」建模（1080×1920 / 1920×1080），
 * 所有字号、描边宽度、边距、圆角都以逻辑像素书写，
 * 最后用一层 transform: scale(k) 整体缩放到容器实际宽度。
 * 好处是预览比例与后端 ffmpeg 渲染参数一一对应：
 * 改一个 font_size / margin_v，预览里看到的位移量就是成片里的真实像素。
 *
 * 组件完全受控：只读 props，不持有任何配方副本，recipe 变化即立刻重绘。
 */

import { useCallback, useEffect, useRef, useState } from "react";
import { AudioLines } from "lucide-react";
import type { RemixRecipe } from "../types/api";
import { presetCanvasSize } from "../lib/format";
import { hexToRgba } from "../lib/recipe";
import { fitSubtitleText, subtitleSafeWidth } from "../lib/subtitleFit";

export interface RecipePreviewProps {
  recipe: RemixRecipe;
  /** 0~100，画布底部进度条填充比例 */
  progress: number;
  /** 模拟字幕译文，默认示例文本 */
  subtitleZh?: string;
  /** 已选 BGM 曲名（只用于预览徽标展示） */
  bgmTitle?: string;
}

const DEFAULT_ZH = "今天就用这一条视频，把字幕也一并做完";

/** 品牌黄，与后端默认爆款标题色一致 */
const BRAND_YELLOW = "#FFD400";

/** 16:9 源视频在画布中的宽度：铺满宽，竖屏时上下留白由背景层填充 */
function videoFrameSize(canvasWidth: number) {
  const width = canvasWidth;
  return { width, height: (width * 9) / 16 };
}

/** 模拟视频画面（无真实视频流时的占位内容）。 */
function SimulatedScene() {
  return (
    <div
      className="absolute inset-0"
      style={{ background: "linear-gradient(150deg, #0f172a 0%, #312e81 46%, #be185d 100%)" }}
    >
      <div
        className="absolute rounded-full"
        style={{
          width: 330,
          height: 330,
          left: "50%",
          top: "10%",
          transform: "translateX(-50%)",
          background: "radial-gradient(circle at 38% 32%, #fcd34d 0%, #fb7185 46%, #7c3aed 100%)",
        }}
      />
      <div
        className="absolute"
        style={{
          width: 500,
          height: 300,
          left: "50%",
          top: "44%",
          transform: "translateX(-50%)",
          borderRadius: "250px 250px 0 0",
          background: "linear-gradient(180deg, rgba(15,23,42,0.22) 0%, rgba(2,6,23,0.94) 100%)",
        }}
      />
    </div>
  );
}

/** 文本描边：webkit-text-stroke 为主，叠一层柔和投影保证任何底色下都清晰。 */
function outlineStyle(color: string, width: number) {
  return {
    WebkitTextStroke: `${width}px ${color}`,
    textShadow: `0 ${Math.max(2, Math.round(width * 0.8))}px ${Math.round(width * 2)}px rgba(0,0,0,0.55)`,
  };
}

/**
 * 标题描边改用多重 text-shadow 而非 text-stroke：
 * text-stroke 会向字形内侧吞噬笔画，标题字号大、缩放后更明显，
 * 多重阴影形成的黑色光晕描边在视觉上等效，却不会吃掉字形。
 */
function titleShadow() {
  return {
    textShadow:
      "0 0 6px rgba(0,0,0,0.95), 0 0 6px rgba(0,0,0,0.95), 0 0 14px rgba(0,0,0,0.85), 0 6px 16px rgba(0,0,0,0.55)",
  };
}

export function RecipePreview({
  recipe,
  progress,
  subtitleZh,
  bgmTitle,
}: RecipePreviewProps) {
  const { width: canvasWidth, height: canvasHeight } = presetCanvasSize(
    recipe.output_preset,
  );
  const frame = recipe.frame;
  const effects = recipe.effects;
  const subtitle = recipe.subtitle_style;

  const containerRef = useRef<HTMLDivElement | null>(null);
  const observerRef = useRef<ResizeObserver | null>(null);
  const [scale, setScale] = useState(0);

  // 缩放比 = 容器宽 / 逻辑画布宽。
  // 用 callback ref 而不是 useEffect 取 ref：callback ref 在 DOM 挂载的 commit 阶段同步执行，
  // React 19 并发渲染时 passive effect 可能被推迟那时机未到，
  // 若那时才 return，scale 会永远停在 0 导致画布整体塌缩成不可见。
  const measure = useCallback(
    (element: HTMLDivElement) => {
      const apply = (width: number) => {
        setScale(width > 0 ? width / canvasWidth : 0);
      };
      apply(element.getBoundingClientRect().width);

      const observer = new ResizeObserver((entries) => {
        const entry = entries[0];
        if (entry) apply(entry.contentRect.width);
      });
      observer.observe(element);
      observerRef.current = observer;
    },
    [canvasWidth],
  );

  const setContainerRef = useCallback(
    (node: HTMLDivElement | null) => {
      observerRef.current?.disconnect();
      observerRef.current = null;
      containerRef.current = node;
      if (node) measure(node);
    },
    [measure],
  );

  useEffect(
    () => () => {
      observerRef.current?.disconnect();
      observerRef.current = null;
    },
    [],
  );

  const { width: videoWidth, height: videoHeight } = videoFrameSize(canvasWidth);
  const videoTop = (canvasHeight - videoHeight) / 2;

  const clampedProgress = Math.min(100, Math.max(0, Number.isFinite(progress) ? progress : 0));
  const progressRatio = clampedProgress / 100;
  const bgmPercent = Math.round(Math.min(1, Math.max(0, effects.bgm_volume)) * 100);

  const colorFilter =
    effects.color_preset === "vivid"
      ? "saturate(1.35) contrast(1.05)"
      : effects.color_preset === "warm"
        ? "sepia(0.18) saturate(1.15) hue-rotate(-8deg)"
        : undefined;

  // 描边宽度取字号的 7%：既能压住复杂背景，又不至于在缩放后吃掉字形
  const strokeWidth = Math.max(2, Math.round(subtitle.font_size * 0.07));
  const zhText = subtitleZh ?? DEFAULT_ZH;

  // ---- v3.4 字幕安全排版：与烘焙成片同一口径的折行 / 字号兜底 ----------
  //
  // 左右安全边距取画幅的 5%（1080 宽至少 54px），与后端
  // `ass_builder._effective_margin_h` 一致；可用宽度再按**每条字幕实际
  // 使用的字号**重算（色块内边距随字号缩放），因此这里逐条算、逐条 fit。
  const subtitleMarginH = Math.max(0, Math.round(canvasWidth * 0.05));
  const subtitleBgEnabled = subtitle.bg_enabled !== false;

  const gridBackground = {
    backgroundColor: "#18181b",
    backgroundImage:
      "linear-gradient(rgba(255,255,255,0.05) 1px, transparent 1px), linear-gradient(90deg, rgba(255,255,255,0.05) 1px, transparent 1px)",
    backgroundSize: "60px 60px",
  };

  return (
    <div className="w-full">
      <div
        ref={setContainerRef}
        className="relative w-full overflow-hidden rounded-xl bg-zinc-950 shadow-lg ring-1 ring-zinc-800"
        style={{ height: canvasHeight * scale }}
      >
        {/* 画幅标签浮在预览区右上角（不随画布缩放，保证文字始终可读） */}
        <div className="pointer-events-none absolute right-3 top-3 z-20 rounded-md bg-zinc-950/70 px-2 py-1 text-[11px] font-medium tracking-wide text-zinc-300 ring-1 ring-zinc-700">
          {canvasWidth}×{canvasHeight}{" "}
          {recipe.output_preset === "landscape_1080p" ? "横屏" : "竖屏"}
        </div>

        {/* 内层保持逻辑像素尺寸，靠 transform 缩放；transform 不影响布局，
            因此外层必须显式给出等比高度并 overflow-hidden 裁切。
            position:relative 不能省：内部所有图层用逻辑像素绝对定位，
            若缺少定位上下文，它们会错参照到外层（CSS 像素）容器而错位。 */}
        <div
          style={{
            position: "relative",
            width: canvasWidth,
            height: canvasHeight,
            transform: `scale(${scale})`,
            transformOrigin: "top left",
          }}
        >
          {/* 画面层：背景 + 视频区，镜像与调色都作用在这一层，字幕/标题不跟随镜像 */}
          <div
            className="absolute inset-0 overflow-hidden"
            style={{
              transform: effects.mirror ? "scaleX(-1)" : undefined,
              filter: colorFilter,
            }}
          >
            {frame.style === "blur_bg" && (
              <>
                <div className="absolute inset-0 overflow-hidden">
                  <div
                    className="absolute inset-0"
                    style={{ transform: "scale(1.25)", filter: "blur(28px)" }}
                  >
                    <SimulatedScene />
                  </div>
                </div>
                <div
                  className="absolute inset-0"
                  style={{ background: "rgba(0,0,0,0.45)" }}
                />
              </>
            )}
            {frame.style === "solid_bg" && (
              <div className="absolute inset-0" style={{ background: frame.bg_color }} />
            )}
            {frame.style === "none" && (
              <div className="absolute inset-0" style={gridBackground} />
            )}

            {/* 16:9 画面居中，竖屏时上下留白即背景层 */}
            <div
              className="absolute overflow-hidden"
              style={{
                left: 0,
                top: videoTop,
                width: videoWidth,
                height: videoHeight,
              }}
            >
              <SimulatedScene />
            </div>
          </div>

          {/* 顶部爆款标题 */}
          {frame.top_title_text.trim() !== "" && (
            <div
              className="absolute inset-x-0 flex justify-center px-[80px]"
              style={{ top: 120 }}
            >
              <p
                className="line-clamp-2 text-center font-black"
                style={{
                  fontSize: 76,
                  lineHeight: 1.18,
                  color: frame.top_title_color,
                  ...titleShadow(),
                }}
              >
                {frame.top_title_text}
              </p>
            </div>
          )}

          {/* 右上角水印 */}
          {frame.watermark_text.trim() !== "" && (
            <div
              className="absolute"
              style={{ top: 48, right: 48, fontSize: 28 }}
            >
              <span
                style={{
                  color: "rgba(255,255,255,0.72)",
                  textShadow: "0 2px 6px rgba(0,0,0,0.6)",
                }}
              >
                {frame.watermark_text}
              </span>
            </div>
          )}

          {/* BGM 音量徽标 */}
          {bgmPercent > 0 && (
            <div
              className="absolute flex items-center gap-[10px] rounded-full bg-black/45 px-[20px] py-[10px]"
              style={{ bottom: 48, left: 48 }}
            >
              <AudioLines
                size={30}
                strokeWidth={2}
                nonScalingStroke
                className="text-zinc-100"
              />
              <span style={{ fontSize: 26 }} className="font-medium text-zinc-100">
                {bgmTitle ? `${bgmTitle} · BGM ${bgmPercent}%` : `BGM ${bgmPercent}%`}
              </span>
            </div>
          )}

          {/* 字幕：底部偏移即 margin_v（逻辑像素），与真实渲染一致 */}
          <div
            className="absolute inset-x-0 flex flex-col items-center gap-[16px]"
            style={{
              bottom: subtitle.margin_v,
              paddingLeft: subtitleMarginH,
              paddingRight: subtitleMarginH,
            }}
          >
            {(() => {
              // 预览里的字号按画幅等比缩放后渲染，折行也按同一缩放后的量算，
              // 这样断行位置与成片一致（逻辑像素 vs PlayRes 像素不影响比例）。
              const fitted = fitSubtitleText(
                zhText,
                subtitle.font_size,
                (size) => subtitleSafeWidth(canvasWidth, size, subtitleBgEnabled),
              );
              return (
                <p
                  className={`text-center max-w-full whitespace-pre-wrap break-words [overflow-wrap:anywhere] ${
                    subtitle.bold ? "font-bold" : "font-normal"
                  }`}
                  style={{
                    fontSize: fitted.fontSize,
                    lineHeight: 1.32,
                    color: subtitle.primary_color,
                    // 色块模式：底色块 + 内边距 + 圆角；不用 WebkitTextStroke，
                    // 它会向内吞笔画，叠在色块上尤其脏。
                    ...(subtitleBgEnabled
                      ? {
                          backgroundColor: hexToRgba(
                            subtitle.bg_color,
                            subtitle.bg_opacity,
                          ),
                          padding: `${Math.max(8, Math.round(fitted.fontSize * 0.16))}px ${Math.max(12, Math.round(fitted.fontSize * 0.28))}px`,
                          borderRadius: Math.max(6, Math.round(fitted.fontSize * 0.14)),
                          textShadow: "0 2px 6px rgba(0,0,0,0.45)",
                        }
                      : outlineStyle(subtitle.outline_color, strokeWidth)),
                  }}
                >
                  {fitted.lines.join("\n")}
                </p>
              );
            })()}
          </div>

          {/* 底部进度条 */}
          {effects.progress_bar && (
            <div
              className="absolute inset-x-0 bottom-0"
              style={{ height: 8, background: "rgba(255,255,255,0.22)" }}
            >
              <div
                style={{
                  width: `${progressRatio * 100}%`,
                  height: "100%",
                  background: BRAND_YELLOW,
                }}
              />
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
