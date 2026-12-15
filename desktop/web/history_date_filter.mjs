/** P9：日期输入按客户端本地日历解释，再把 UTC Unix 秒传给服务端。 */

function localMidnight(value, nextDay = false) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) throw new RangeError("日期格式无效");
  const [year, month, day] = value.split("-").map(Number);
  const date = new Date(year, month - 1, day);
  if (date.getFullYear() !== year || date.getMonth() !== month - 1 || date.getDate() !== day) {
    throw new RangeError("日期无效");
  }
  if (nextDay) date.setDate(date.getDate() + 1);
  return date.getTime() / 1000;
}

export function historyDateRange(start = "", end = "") {
  const startedAfter = start ? localMidnight(start) : null;
  const startedBefore = end ? localMidnight(end, true) : null;
  if (startedAfter !== null && startedBefore !== null && startedAfter >= startedBefore) {
    throw new RangeError("开始日期不能晚于结束日期");
  }
  return { startedAfter, startedBefore };
}

export function historyPreferenceKey(workspace, scope) {
  return `axu-history-range:${encodeURIComponent(workspace || "")}:${scope === "legacy" ? "legacy" : "current"}`;
}

export function parseHistorySelection(raw) {
  if (!raw) return { start: "", end: "" };
  try {
    const value = JSON.parse(raw);
    if (!value || typeof value !== "object") throw new Error("旧配置格式无效");
    const start = typeof value.start === "string" ? value.start : "";
    const end = typeof value.end === "string" ? value.end : "";
    historyDateRange(start, end);
    return { start, end };
  } catch {
    return { start: "", end: "" };
  }
}

export function isHistoryRunRecord(value) {
  return Boolean(
    value && typeof value === "object"
    && typeof value.run_id === "string" && value.run_id.length > 0
    && typeof value.started_at === "string"
    && Number.isFinite(Date.parse(value.started_at)),
  );
}
