/**
 * 剪贴板写入：优先异步 Clipboard API，失败时降级到 `execCommand`。
 *
 * 为什么不能只用 `navigator.clipboard`：
 *   1. 该 API **只在安全上下文**（HTTPS 或 `localhost`）可用。本项目是本地
 *      Studio，用户常常用局域网 IP（`http://192.168.x.x:5173`）访问，那里
 *      `navigator.clipboard` 直接是 `undefined`；
 *   2. 非用户手势触发的调用会抛 `NotAllowedError`。
 *
 * 降级路径用一次性的临时 `<textarea>` + `document.execCommand("copy")`。
 * 它已废弃，但仍是唯一在非安全上下文里能工作的方案——一键复制的按钮
 * 在主流程里，不值得为了「不用废弃 API」让用户在局域网里点不动。
 */

/**
 * 把文本写入剪贴板，返回是否成功。
 *
 * 调用方一律**以返回值判断**，不要假设成功：降级路径在部分浏览器里
 * 也会静默失败。
 */
export async function copyText(text: string): Promise<boolean> {
  if (!text) return false;

  if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch {
      // 落到降级路径（非安全上下文 / 权限被拒 / 非用户手势）。
    }
  }

  return execCommandCopy(text);
}

/** `execCommand` 降级实现；必须在 DOM 可用时调用（事件回调里总是可用的）。 */
function execCommandCopy(text: string): boolean {
  if (typeof document === "undefined") return false;

  const textarea = document.createElement("textarea");
  textarea.value = text;
  // 移出视口并折叠，避免插入时页面跳动；`readonly` 防止移动端弹键盘。
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  textarea.style.opacity = "0";

  const active = document.activeElement as HTMLElement | null;
  document.body.appendChild(textarea);

  try {
    textarea.select();
    // iOS 上 select() 不一定选中全部，补一次 setSelectionRange。
    textarea.setSelectionRange(0, text.length);
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    document.body.removeChild(textarea);
    // 归还焦点，否则键盘用户会掉出当前 tab 序列。
    active?.focus?.();
  }
}

/**
 * 把发布文案拼成一段可直接粘贴到平台的文本。
 *
 * 顺序即平台发布时的填写顺序：标题 → 空行 → 简介 → 空行 → 标签串。
 * 标签以 `#` 前缀空格分隔，这是抖音 / 小红书 / B站都能识别的写法。
 */
export function composePublishText(
  title: string,
  description: string,
  tags: string[],
): string {
  const blocks: string[] = [];
  const cleanTitle = title.trim();
  if (cleanTitle) blocks.push(cleanTitle);

  const cleanDescription = description.trim();
  if (cleanDescription) blocks.push(cleanDescription);

  const tagLine = formatTagLine(tags);
  if (tagLine) blocks.push(tagLine);

  return blocks.join("\n\n");
}

/** 把标签数组拼成 `#话题1 #话题2` 的话题串；空数组返回空串。 */
export function formatTagLine(tags: string[]): string {
  return tags
    .map((tag) => tag.trim())
    .filter(Boolean)
    .map((tag) => `#${tag}`)
    .join(" ");
}
