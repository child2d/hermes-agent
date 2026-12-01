/**
 * TicketView —— 工单台嵌入页。
 *
 * 这一页的约定是「永远渲染 iframe，探活只作提示」：跨域 no-cors 探活读不到状态码，
 * 拿它当健康检查会把「Caddy 回了 403（不在办公室网络）」也读成成功 —— 所以断言的重点
 * 是「失败时给出可行动的原因，而不是把页面挡成一个空白框」。
 */

import { render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, test, vi } from 'vitest'

import { TicketView } from './index'
import { TICKET_DEFAULT_URL } from './shared'

function stubFetch(impl: () => Promise<Response>): void {
  vi.stubGlobal('fetch', vi.fn(impl))
}

const okResponse = async () => ({ ok: true, status: 200, type: 'basic' }) as unknown as Response

afterEach(() => {
  delete (window as unknown as { hermesDesktop?: unknown }).hermesDesktop
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('TicketView', () => {
  test('renders the hosted ticket console in an iframe, sandbox keeps same-origin', async () => {
    stubFetch(okResponse)
    render(<TicketView />)

    const frame = document.querySelector('iframe') as HTMLIFrameElement

    expect(frame).not.toBeNull()
    // jsdom 会把 src 归一化（补尾斜杠），比 URL 去掉尾斜杠
    expect(frame.src.replace(/\/$/, '')).toBe(TICKET_DEFAULT_URL)
    expect(frame.getAttribute('sandbox')).toContain('allow-same-origin')
    expect(frame.getAttribute('sandbox')).toContain('allow-scripts')
  })

  test('an unreachable host explains the office-network / 403 cause instead of going blank', async () => {
    stubFetch(async () => {
      throw new Error('network unreachable')
    })
    render(<TicketView />)

    await waitFor(() => expect(screen.getByText(/只允许办公室网络访问/)).toBeTruthy())
    // 提示是提示：页面仍然渲染，不挡成一个空框
    expect(document.querySelector('iframe')).not.toBeNull()
  })

  test('a reachable host shows no warning strip', async () => {
    stubFetch(async () => ({ ok: true, status: 200, type: 'opaque' }) as unknown as Response)
    render(<TicketView />)

    await waitFor(() => expect(document.querySelector('iframe')).not.toBeNull())
    expect(screen.queryByText(/只允许办公室网络访问/)).toBeNull()
  })

  test('「浏览器打开」 hands the URL to the host shell', async () => {
    const openExternal = vi.fn()

    ;(window as unknown as { hermesDesktop: unknown }).hermesDesktop = { openExternal }
    stubFetch(okResponse)
    render(<TicketView />)

    screen.getByRole('button', { name: '浏览器打开' }).click()
    expect(openExternal).toHaveBeenCalledWith(TICKET_DEFAULT_URL)
  })

  test('「刷新」 reloads the frame by key instead of stacking a second one', async () => {
    stubFetch(okResponse)
    render(<TicketView />)

    const before = document.querySelector('iframe')

    screen.getByRole('button', { name: '刷新' }).click()
    await waitFor(() => expect(document.querySelector('iframe')).not.toBe(before))
    expect(document.querySelectorAll('iframe').length).toBe(1)
  })
})
