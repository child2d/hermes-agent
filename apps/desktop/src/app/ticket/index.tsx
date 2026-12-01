/**
 * 工单台页面 —— 左侧栏入口，点开即在 Plankton 内打开工单台。
 *
 * 不 spawn 任何进程：目标是一个已经在云上跑着的网页。页面只做两件事：
 *   ① 探一下可达性（no-cors，证明「有人应答」）—— 这只是提示，不挡渲染；
 *   ② 渲染 iframe。
 *
 * 为什么「永远渲染 iframe」而不是等探活成功再渲染：跨域 fetch 在渲染进程里拿不到
 * 状态码（no-cors 一律是 opaque），拿它当健康检查会把「Caddy 回了 403（不在办公室
 * 网络）」也读成成功。真出问题时 Caddy 自己的错误页 + 顶部的提示条比一个空白页更好懂。
 */

import { useCallback, useEffect, useState } from 'react'

import { Button } from '@/components/ui/button'
import { Codicon } from '@/components/ui/codicon'

import { TICKET_DEFAULT_URL, ticketHealthUrl } from './shared'

/** 探活：no-cors 只证明「有东西应答」，不读状态码。2.5s 内没答复即视为不可达。 */
async function probe(url: string): Promise<boolean> {
  try {
    const controller = new AbortController()
    const timer = window.setTimeout(() => controller.abort(), 2500)
    const res = await fetch(url, { method: 'GET', mode: 'no-cors', signal: controller.signal })
    window.clearTimeout(timer)

    return res.type === 'opaque' || res.ok || res.status === 0
  } catch {
    return false
  }
}

export function TicketView() {
  const url = TICKET_DEFAULT_URL
  // null = 还没探完（不显示提示）；true/false = 探活结果
  const [reachable, setReachable] = useState<boolean | null>(null)
  const [frameKey, setFrameKey] = useState(0)

  const check = useCallback(async () => {
    const ok = await probe(ticketHealthUrl(url))

    setReachable(ok)
  }, [url])

  useEffect(() => {
    void check()
  }, [check])

  const openExternal = () => {
    void window.hermesDesktop?.openExternal?.(url)
  }

  const reload = () => {
    setFrameKey(n => n + 1)
    void check()
  }

  return (
    <div className="flex h-full min-h-0 w-full flex-col bg-(--ui-bg-primary)">
      <div className="flex h-9 shrink-0 items-center gap-2 border-b border-(--ui-stroke-secondary) px-3">
        <Codicon className="text-(--ui-text-tertiary)" name="ticket" size="0.85rem" />
        <div className="min-w-0 flex-1 truncate text-xs font-medium text-(--ui-text-secondary)">工单台</div>
        <Button className="h-7 px-2 text-2xs" onClick={openExternal} size="sm" type="button" variant="ghost">
          浏览器打开
        </Button>
        <Button className="h-7 px-2 text-2xs" onClick={reload} size="sm" type="button" variant="ghost">
          刷新
        </Button>
      </div>

      {reachable === false ? (
        <div className="flex shrink-0 items-start gap-2 border-b border-(--ui-stroke-secondary) bg-(--ui-bg-secondary) px-3 py-2 text-2xs text-(--ui-text-tertiary)">
          <Codicon className="mt-0.5 shrink-0" name="warning" size="0.8rem" />
          <div className="min-w-0 flex-1">
            连不上 {url}。该站点只允许办公室网络访问（服务端 IP 白名单），
            不在白名单内时页面上会显示 403。若你已在办公室，点「重试」或「浏览器打开」。
          </div>
          <Button className="h-6 shrink-0 px-2 text-2xs" onClick={() => void check()} size="sm" type="button" variant="outline">
            重试
          </Button>
        </div>
      ) : null}

      <iframe
        allow="clipboard-read; clipboard-write"
        className="min-h-0 w-full flex-1 border-0 bg-white"
        key={frameKey}
        sandbox="allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads"
        src={url}
        title="工单台"
      />
    </div>
  )
}
