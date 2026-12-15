import type { PluginContext } from '@hermes/plugin-sdk'
import { focusedSessionAtom, markStepDone, revealItem } from '../../api/host'
import type { MarkStepDoneResult } from '../../api/host'
import { useStatusQuery } from '../../api/live'
import { inLane } from '../../api/lanes'
import { useState, useValue } from '../../api/runtime'
import { Badge } from '../../components/Badge'
import { CapabilityGate } from '../../components/Capability'
import { CopyCommand } from '../../components/CopyCommand'
import { Glyph } from '../../components/Glyph'
import { marked } from '../../components/Marked'
import { ScreenState } from '../../components/ScreenState'
import { useSessionInbox } from '../rail/railData'

/** `::your-turn{do="…" where="…" cmd="…"}` directive attributes, as parsed by the transcript. */
export type YourTurnAttrs = Readonly<Record<string, string | undefined>>

/** Props the host passes to a TRANSCRIPT_DIRECTIVE_AREA renderer. */
export interface YourTurnCardProps {
  attrs?: YourTurnAttrs | null
  sessionId?: string | null
}

function yourTurnFields(attrs: YourTurnAttrs | null | undefined) {
  return {
    step: attrs?.do || 'Complete manual step',
    where: attrs?.where || '',
    cmd: attrs?.cmd || ''
  }
}

type MarkState = 'pending' | Exclude<MarkStepDoneResult, 'failed'>

const MARK_DONE_LABEL: Readonly<Record<MarkState, string>> = { pending: 'Mark Done', composer: 'Prefilled', clipboard: 'Copied', submitted: 'Done' }

/** This session's needs-you items (`GET /v2/inbox?scope=session`, served lane), each revealed in the sidebar (`This
 *  chat` when the card's session is the focused one, else `All chats`); the rest wait in the sidebar and in Work. */
function SessionItems({ ctx, session, focused }: { ctx: PluginContext; session: string; focused: boolean }) {
  const { query, paused } = useSessionInbox(ctx, session)
  return <ScreenState query={query} paused={paused} isEmpty={d => inLane(d.items, 'needs_you').length === 0} empty="Nothing else needs you in this chat.">
    {data => <ul className="fc2-yt-items">
      {inLane(data.items, 'needs_you').map(i => <li key={i.id}>
        <button type="button" className="fc2-nav-row" data-action="reveal-item" data-id={i.id} onClick={() => { revealItem(ctx, i.id, focused ? 'session' : 'global') }}>
          <span key="g" className="fc2-tone" data-tone="warn"><Glyph kind="dia" label="Needs you" /></span>
          <span key="t" className="fc2-nav-title">{marked(i.title)}</span>
        </button>
      </li>)}
    </ul>}
  </ScreenState>
}

const INBOX_REQUIRES = ['v2_inbox'] as const

/** The session's items (the directive's own session, else the focused one); a loading or failed `/status` or a
 *  missing `v2_inbox` shows its own state. Only a card with no session at all has no list. */
function InboxSection({ ctx, sessionId }: { ctx: PluginContext; sessionId: string | null | undefined }) {
  const focused = useValue(focusedSessionAtom())
  const { status } = useStatusQuery(ctx)
  const session = [sessionId, focused].find((s): s is string => typeof s === 'string' && s.trim() !== '')
  if (session === undefined) return null
  return <CapabilityGate status={status} requires={INBOX_REQUIRES} surface="This session's Inbox list">
    {() => <SessionItems ctx={ctx} session={session} focused={session === focused} />}
  </CapabilityGate>
}

/** The in-chat manual step: step, where and command (copied through the host clipboard door), Mark Done, and
 *  this session's inbox items so the card stays in step with the Inbox. */
export function YourTurnCard({ ctx, attrs, sessionId }: YourTurnCardProps & { ctx: PluginContext }) {
  const [mark, setMark] = useState<MarkState | null>(null)
  const { step, where, cmd } = yourTurnFields(attrs)

  const markDone = async () => {
    setMark('pending')
    const result = await markStepDone(`Done: ${step}.`, sessionId)
    setMark(result === 'failed' ? null : result)
  }

  return <section className="fc2-root fc2-yt" aria-label="Your turn">
    <div key="h" className="fc2-yt-head">
      <h3 key="t" className="fc2-yt-h">{'Your turn'}</h3>
      <span key="s" className="fc2-help">{'kept in step with the Inbox'}</span>
    </div>
    <div key="step" className="fc2-yt-step">
      <strong key="s">{step}</strong>
      {where ? <Badge key="w" tone="muted">{where}</Badge> : null}
    </div>
    {cmd ? <CopyCommand key="cmd" ctx={ctx} command={cmd} /> : null}
    <div key="act" className="fc2-act-row">
      <button type="button" className="fc2-btn fc2-btn--sm" data-action="mark-done" data-state={mark || 'idle'} disabled={mark !== null} onClick={markDone}>{mark ? MARK_DONE_LABEL[mark] : 'Mark Done'}</button>
    </div>
    <InboxSection key="inbox" ctx={ctx} sessionId={sessionId} />
  </section>
}
