// The global Inbox read (`GET /v2/inbox?scope=global`) shared by the Inbox tab, its need-you badge and the
// Inspector's action bar: one query key, so every reader sees the same snapshot.
import type { PluginContext } from '@hermes/plugin-sdk'
import { useKept, useStatusQuery, useV2Query } from '../../api/live'
import { getInbox, hasCapability, v2Key } from '../../api/v2'
import type { InboxResponse } from '../../types/api.generated'

export const INBOX_KEY = v2Key('inbox', 'global')

/** `GET /status` plus the global inbox, fetched only when `v2_inbox` is advertised; a failed or loading refresh keeps
 * the last good list (with its error). */
export function useGlobalInbox(ctx: PluginContext) {
  const { status } = useStatusQuery(ctx)
  const enabled = hasCapability(status.data, 'v2_inbox')
  const { query, paused } = useV2Query<InboxResponse>(ctx, { queryKey: INBOX_KEY, queryFn: () => getInbox(ctx, { scope: 'global' }), enabled })
  return { status, inbox: useKept(query), paused, enabled }
}
