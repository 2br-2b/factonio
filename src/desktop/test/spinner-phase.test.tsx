// The spinner phase lock (`components/Glyph.tsx`): spinners mounted in one render pass share one phase even when the
// clock advances between their mounts; a later pass samples again, so late mounts still join the shared rotation; and
// on mount or (re)start each Web Animation is pinned to its timeline's phase, whatever its render-to-start latency.
// No JSX: components load after ./harness mocks the jsx-runtime.
import { afterEach, describe, expect, spyOn, test } from 'bun:test'
import { Hooks, env, expand, findAll, byAttr, must, type HostNode } from './harness'

const { Glyph } = await import('../components/Glyph')

const spin = (key: string) => ({ type: Glyph, props: { kind: 'spin' }, key })
const delays = (tree: unknown) => findAll(tree, byAttr('data-glyph', 'spinner')).map(h => (h.node.props['style'] as { animationDelay: string }).animationDelay)

afterEach(() => { env.hooks = new Hooks() })

describe('spinner phase lock', () => {
  test('one render pass straddling a millisecond (and a period wrap) yields one phase; a later pass joins the rotation', async () => {
    let t = 1_198.6
    const now = spyOn(performance, 'now').mockImplementation(() => (t += 0.7))
    try {
      env.hooks = new Hooks()
      const first = expand([spin('a'), spin('b'), spin('c')], 'root')
      expect(delays(first)).toEqual(['-1199ms', '-1199ms', '-1199ms'])
      // A re-render keeps every mount phase even though the clock moved on.
      expect(delays(expand([spin('a'), spin('b'), spin('c')], 'root'))).toEqual(['-1199ms', '-1199ms', '-1199ms'])
      await Promise.resolve()
      t = 3_700
      // A late mount in a later pass samples the clock again: it lands on the same global rotation.
      expect(delays(expand([spin('a'), spin('b'), spin('c'), spin('d'), spin('e')], 'root')))
        .toEqual(['-1199ms', '-1199ms', '-1199ms', '-100ms', '-100ms'])
    } finally { now.mockRestore() }
  })

  test('late mounts and restarted animations show the timeline phase, whatever their render-to-start latency', async () => {
    const P = 1200
    const timeline = { currentTime: 0 }
    const now = spyOn(performance, 'now').mockImplementation(() => timeline.currentTime)
    // A browser starts each CSS animation `latency` ms after the render that set its delay, then React attaches the ref.
    const mount = (node: HostNode, latency: number) => {
      const delay = parseFloat((node.props['style'] as { animationDelay: string }).animationDelay)
      timeline.currentTime += latency
      const anim = { timeline, startTime: timeline.currentTime, effect: { getTiming: () => ({ delay }) } }
      const el = { getAnimations: () => [anim] }
      ;(node.props['ref'] as ((e: unknown) => void) | undefined)?.(el)
      return { node, anim, el }
    }
    const phase = (m: ReturnType<typeof mount>, at: number) => (((at - m.anim.startTime - m.anim.effect.getTiming().delay) % P) + P) % P
    try {
      env.hooks = new Hooks()
      timeline.currentTime = 1_000
      const render = (keys: string[]) => findAll(expand(keys.map(spin), 'root'), byAttr('data-glyph', 'spinner')).map(h => h.node)
      const [a, b] = render(['a', 'b'])
      const first = [mount(must(a), 12), mount(must(b), 0)]
      await Promise.resolve()
      timeline.currentTime = 3_700
      const late = mount(must(render(['a', 'b', 'c'])[2]), 45)
      const at = 5_000
      expect([...first, late].map(m => phase(m, at))).toEqual([at % P, at % P, at % P])
      // Reduced motion or the paused attribute lifted: the browser recreates the animation later; animationstart re-pins it.
      timeline.currentTime = 7_777
      late.anim.startTime = 7_777 + 31
      ;(late.node.props['onAnimationStart'] as (e: { currentTarget: unknown }) => void)({ currentTarget: late.el })
      expect(phase(late, 9_000)).toBe(9_000 % P)
      // A spinner mounted near phase 900 restarts near phase 200 (motion resumed): it rotates at once, in phase.
      await Promise.resolve()
      timeline.currentTime = 10_500
      const resumed = mount(must(render(['a', 'b', 'c', 'd'])[3]), 0)
      timeline.currentTime = 12_200
      resumed.anim.startTime = 12_200
      ;(resumed.node.props['onAnimationStart'] as (e: { currentTarget: unknown }) => void)({ currentTarget: resumed.el })
      expect(timeline.currentTime - resumed.anim.startTime).toBeGreaterThanOrEqual(0)
      expect([phase(resumed, 12_200), phase(first[0] as ReturnType<typeof mount>, 12_200)]).toEqual([200, 200])
      // No Web Animations (or unmount): nothing to pin, the render-time delay stays the lock.
      const ref = late.node.props['ref'] as (e: unknown) => void
      expect(() => { ref(null); ref({}); ref({ getAnimations: () => [{ timeline: { currentTime: null }, startTime: 1, effect: null }] }) }).not.toThrow()
    } finally { now.mockRestore() }
  })
})
