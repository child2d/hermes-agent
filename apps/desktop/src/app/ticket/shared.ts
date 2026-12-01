/**
 * 工单台（SHAOKE IT Support）— 宿主已部署好的网页，嵌进 Plankton 左侧栏。
 *
 * 与 AutoCode 的区别：AutoCode 需要在宿主里「托管服务」（spawn + 探活 + 更新 payload），
 * 这里没有任何本地进程 —— 目标站是一个已经在云上跑着的网页（uvicorn + Caddy），
 * 所以页面只做「iframe + 探活提示」，不拉起任何东西。
 *
 * 访问控制在服务端：`ticket.shaoke.com` 只允许办公室 IP（Caddy 白名单）。
 * 不在白名单内时拿到 403，iframe 会是 Caddy 的错误页 —— 页面必须把这一点说出来。
 */

export const TICKET_ROUTE = '/ticket'

/** 云部署地址。注意：仅办公室网络可达（Caddy IP 白名单）。 */
export const TICKET_DEFAULT_URL = 'https://ticket.shaoke.com'

/**
 * 探活端点用服务端自己的 `/api/health`（返回 `{"ok":true,"db":…}`），
 * 而不是首页 —— 首页是静态 HTML，200 只证明 Caddy 在，证明不了后端可用。
 */
export function ticketHealthUrl(base: string = TICKET_DEFAULT_URL): string {
  return `${base.replace(/\/$/, '')}/api/health`
}
