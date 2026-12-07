/** 桌面连接页与工作台共用的本机服务地址校验。 */

export function normalizeServiceOrigin(value) {
  let url;
  try {
    url = new URL(String(value).trim());
  } catch {
    throw new Error("请输入有效的本机服务地址，例如 http://127.0.0.1:8000。");
  }
  if (url.protocol !== "http:" || !["127.0.0.1", "localhost"].includes(url.hostname)) {
    throw new Error("服务地址必须使用 http://127.0.0.1 或 http://localhost。");
  }
  if (url.username || url.password || (url.pathname !== "/" && url.pathname !== "") || url.search || url.hash) {
    throw new Error("请只填写协议、主机和端口，不要添加路径、账号、参数或片段。");
  }
  return url.origin;
}
