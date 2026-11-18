import { memo, useEffect, useState } from "react";
import Markdown from "react-markdown";
import remarkGfm from "remark-gfm";

async function copyCode(text) {
  try {
    if (navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // 浏览器限制剪贴板 API 时，尝试从可选中文本复制。
  }

  const focused = document.activeElement;
  const field = document.createElement("textarea");
  field.className = "sr-only";
  field.readOnly = true;
  field.value = text;
  document.body.append(field);
  try {
    field.focus({ preventScroll: true });
    field.select();
    return document.execCommand("copy");
  } catch {
    return false;
  } finally {
    field.remove();
    focused?.focus?.({ preventScroll: true });
  }
}

function CodeBlock({ node, children }) {
  const code = node.children[0];
  const language = code.properties.className?.[0]?.slice("language-".length);
  const text = code.children[0]?.value ?? "";
  const [feedback, setFeedback] = useState(null);
  const status = feedback?.text === text ? feedback.status : "";

  useEffect(() => {
    if (!feedback) return;
    const timeout = setTimeout(() => setFeedback(null), 2000);
    return () => clearTimeout(timeout);
  }, [feedback]);

  async function handleCopy() {
    setFeedback({ text, status: await copyCode(text) ? "已复制" : "复制失败" });
  }

  return (
    <div className="answer-code-block">
      <div className="answer-code-header">
        <span className="answer-code-language">{language || "代码"}</span>
        <button type="button" className="answer-code-copy" onClick={handleCopy} aria-label="复制代码">
          {status || "复制"}
        </button>
        <span className="sr-only" role="status">{status}</span>
      </div>
      <pre tabIndex={0}>{children}</pre>
    </div>
  );
}

const markdownComponents = {
  pre: CodeBlock,
  table({ node, children, ...props }) {
    return <div className="answer-table-scroll" tabIndex={0}><table {...props}>{children}</table></div>;
  },
  img({ src, alt }) {
    const label = alt || "查看图片";
    return src ? <a href={src}>{label}</a> : label;
  },
};

const markdownPlugins = [remarkGfm];

export default memo(function MarkdownAnswer({ text }) {
  return (
    <div className="answer-markdown">
      <Markdown components={markdownComponents} remarkPlugins={markdownPlugins}>{text}</Markdown>
    </div>
  );
});
