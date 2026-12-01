/**
 * 工单台 — page + rail entry (same contribution shape as Baymax / AutoCode).
 */

import { TicketView } from '@/app/ticket'
import {
  type RouteContribution,
  ROUTES_AREA,
  SIDEBAR_NAV_AREA,
  type SidebarNavContribution
} from '@/app/routes'
import { registry } from '@/contrib/registry'

import { TICKET_ROUTE } from './shared'

let registered = false

export function registerTicketPage(): void {
  if (registered) {
    return
  }

  registered = true

  registry.registerMany([
    {
      id: 'ticket.page',
      area: ROUTES_AREA,
      data: { path: TICKET_ROUTE } satisfies RouteContribution,
      render: () => <TicketView />
    },
    {
      id: 'ticket.nav',
      area: SIDEBAR_NAV_AREA,
      order: 43,
      data: { codicon: 'ticket', label: '工单台', path: TICKET_ROUTE } satisfies SidebarNavContribution
    }
  ])
}
