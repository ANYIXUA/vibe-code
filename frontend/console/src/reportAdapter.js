const FALLBACK_PROCESS_TEXT = "当前任务尚未形成可展示的处理过程。提交任务并等待事件流更新后，系统会整理为正式文本。";
const FALLBACK_RESULT_TEXT = "当前任务尚未生成最终结果。请在任务完成后查看结论、影响范围和建议动作。";

const INTERNAL_REPLACEMENTS = [
  [/```[\s\S]*?```/g, "已省略内部结构化片段。"],
  [/\bjson\b/gi, "结构化片段"],
  [/\bThought\b/gi, "处理判断"],
  [/\bAction\b/gi, "处理动作"],
  [/\bObservation\b/gi, "核查结果"],
  [/\btool_call(?:ed|s)?\b/gi, "内部工具调用"],
  [/\btool_result(?:s)?\b/gi, "内部工具结果"],
  [/\btrace_id\b/gi, "追踪编号"],
  [/\bevent_stream\b/gi, "事件流"],
  [/\bexecutor_event\b/gi, "执行事件"],
  [/\bplan_json\b/gi, "计划结构"],
  [/\bcodeagent_tasks_stream\b/gi, "任务事件流"],
  [/\bRedis\b/g, "运行缓存"],
  [/\bSSE\b/g, "实时事件"],
  [/\bR[eE]Act\b/g, "内部分析流程"],
  [/\bPlan-to-[A-Za-z]+\b/g, "任务执行流程"],
  [/\bpayload\b/gi, "内部数据"],
  [/\btoken\b/gi, "访问凭据"],
  [/\bexecutor_react\b/gi, "执行步骤"],
  [/[{}[\]`]/g, ""],
];

function firstText(...values) {
  return values.find((value) => typeof value === "string" && value.trim()) || "";
}

function toSentence(value) {
  let text = String(value || "").trim();
  for (const [pattern, replacement] of INTERNAL_REPLACEMENTS) {
    text = text.replace(pattern, replacement);
  }
  text = text
    .replace(/^#+\s*/gm, "")
    .replace(/^[-*]\s+/gm, "")
    .replace(/\s+/g, " ")
    .replace(/\s+([。；，、：])/g, "$1")
    .trim();

  if (!text) {
    return "";
  }
  return /[。！？]$/.test(text) ? text : `${text}。`;
}

function eventMessage(event) {
  return firstText(event?.customer_message, event?.public_message, event?.message, event?.summary);
}

function collectEventSentences(events) {
  return (Array.isArray(events) ? events : [])
    .map(eventMessage)
    .map(toSentence)
    .filter(Boolean)
    .slice(-4);
}

function buildProcessText({ events, contextEvent, finalResult }) {
  const sentences = collectEventSentences(events);
  if (sentences.length) {
    return [
      "系统先围绕用户问题确认排查目标，再结合检索证据和运行状态逐步校验判断。",
      ...sentences,
      "以上过程已整理为客户可读摘要，未展示内部工具参数、原始事件或调试结构。",
    ].join("\n");
  }

  const quality = contextEvent?.retrieval_quality?.status || finalResult?.retrieval_quality?.status;
  if (quality) {
    return toSentence(`系统已完成证据质量检查，当前证据状态为 ${quality}`) || FALLBACK_PROCESS_TEXT;
  }
  return FALLBACK_PROCESS_TEXT;
}

function buildResultText({ finalAnswer, finalResult, output }) {
  const result = firstText(
    finalAnswer,
    finalResult?.final_report,
    finalResult?.final_answer,
    finalResult?.message,
    output?.final_answer,
    output?.message,
  );
  const error = firstText(output?.error, finalResult?.error);
  if (error) {
    return toSentence(`处理失败：${error}`) || "处理失败，但未返回可展示的错误说明。";
  }
  return toSentence(result) || FALLBACK_RESULT_TEXT;
}

export function createCustomerReport({
  events = [],
  output = {},
  finalResult = {},
  finalAnswer = "",
  contextEvent = null,
} = {}) {
  const processText = buildProcessText({ events, contextEvent, finalResult });
  const resultText = buildResultText({ finalAnswer, finalResult, output });
  const process = {
    id: "process",
    title: "处理过程",
    kind: "formal-text",
    text: processText,
  };
  const result = {
    id: "result",
    title: "最终结果",
    kind: "formal-text",
    text: resultText,
  };

  return {
    internalArtifactsVisible: false,
    customerView: {
      process,
      result,
      sections: [process, result],
    },
  };
}
