// 校验服务端错误对象是否符合统一的错误码和消息约定。
export function canonicalErrorBody(body) {
  const code = body?.error?.code;
  const message = body?.error?.message;
  if (typeof code !== "string" || !/^(?:[A-Z][A-Z0-9_]*|attachment_[a-z0-9_]+|unsupported_file_type)$/.test(code)) {
    return null;
  }
  if (typeof message !== "string" || !message.trim()) {
    return null;
  }
  return body;
}

// 将 HTTP 或 WebSocket 错误转换为携带错误码和追踪编号的异常。
export function responseError(body, status, fallbackMessage = "") {
  const errorBody = canonicalErrorBody(body);
  const code = errorBody?.error?.code || (status ? "HTTP_ERROR" : "WEBSOCKET_ERROR");
  const message =
    errorBody?.error?.message ||
    fallbackMessage ||
    (status ? `Request failed with status ${status}` : "Request failed.");
  const error = new Error(message);
  error.code = code;
  error.traceId = errorBody?.error?.trace_id || "";
  return error;
}
