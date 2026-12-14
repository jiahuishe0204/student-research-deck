const REQUEST_HEADERS = ["content-type", "cookie", "x-csrf-token"];
const RESPONSE_HEADERS = ["content-type", "cache-control", "set-cookie"];

function json(payload, status, headers = {}) {
  return new Response(JSON.stringify(payload), {
    status,
    headers: { "Content-Type": "application/json; charset=utf-8", "Cache-Control": "no-store", ...headers }
  });
}

function runtime(context) {
  return context.env || process.env;
}

function upstreamUrl(context, baseVariable) {
  const env = runtime(context);
  const base = String(env[baseVariable] || "").replace(/\/$/, "");
  if (!base || !env.EDGEONE_GATEWAY_SECRET) throw new Error("GatewayNotConfigured");
  const parsed = new URL(base);
  if (parsed.protocol !== "https:") throw new Error("GatewayOriginNotHttps");
  const incoming = new URL(context.request.url);
  return `${base}${incoming.pathname}${incoming.search}`;
}

export async function proxyControlApi(context, baseVariable, timeoutMs = 15_000) {
  const method = context.request.method.toUpperCase();
  if (!new Set(["GET", "POST"]).has(method)) return json({ ok: false, message: "请求方法不允许" }, 405);
  const requestId = crypto.randomUUID();
  const bufferTaskRead = method === "GET" && baseVariable === "TASK_API_BASE_URL"
    && /^\/tasks\/[^/]+\/(?:delivery|progress)$/.test(new URL(context.request.url).pathname);
  try {
    const env = runtime(context);
    const headers = new Headers();
    for (const name of REQUEST_HEADERS) {
      const value = context.request.headers.get(name);
      if (value) headers.set(name, value);
    }
    headers.set("X-Gateway-Secret", String(env.EDGEONE_GATEWAY_SECRET));
    headers.set("X-EdgeOne-Client-IP", String(context.clientIp || ""));
    headers.set("X-Request-ID", requestId);
    const body = method === "GET" ? undefined : await context.request.arrayBuffer();
    const upstream = await fetch(upstreamUrl(context, baseVariable), {
      method,
      headers,
      body,
      redirect: "manual",
      signal: AbortSignal.timeout(bufferTaskRead ? 25_000 : timeoutMs)
    });
    const responseHeaders = new Headers({
      "Cache-Control": "no-store",
      "X-Content-Type-Options": "nosniff",
      "X-Frame-Options": "DENY",
      "Referrer-Policy": "no-referrer",
      "X-Request-ID": requestId
    });
    for (const name of RESPONSE_HEADERS) {
      const value = upstream.headers.get(name);
      if (value) responseHeaders.set(name, value);
    }
    // Finish the task response before committing headers so a stalled body returns the gateway error.
    const responseBody = bufferTaskRead && upstream.body !== null ? await upstream.arrayBuffer() : upstream.body;
    return new Response(responseBody, { status: upstream.status, headers: responseHeaders });
  } catch (error) {
    const unavailable = error?.message === "GatewayNotConfigured" || error?.message === "GatewayOriginNotHttps";
    return json({ ok: false, code: unavailable ? "gateway_not_configured" : "upstream_unavailable", request_id: requestId,
      message: unavailable ? "生产网关尚未配置" : "生产服务暂时不可用" }, 503, { "X-Request-ID": requestId });
  }
}

