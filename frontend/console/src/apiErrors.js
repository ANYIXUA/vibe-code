export function canonicalErrorBody(body) {
  const code = body?.error?.code;
  const message = body?.error?.message;
  if (typeof code !== "string" || !/^[A-Z][A-Z0-9_]*$/.test(code)) {
    return null;
  }
  if (typeof message !== "string" || !message.trim()) {
    return null;
  }
  return body;
}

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
