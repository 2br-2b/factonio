// UI-v2 cutover guard: production `src/desktop/**` reads state only from `GET /status`, `/v2/*` and the
// `GET /workstreams/{ws}/report` document; the retired v1 read routes and `pure/` mirror modules stay gone.
import { describe, expect, test } from 'bun:test'

const SRC = `${import.meta.dir}/..`

const RETIRED_PURE = [
  'workstreams', 'trail', 'sidebar', 'checks', 'panels', 'ci', 'repos', 'summaries', 'framing', 'barrier', 'cardTimers',
  'checkTimers', 'labels', 'publish', 'countersign', 'countersignRequest', 'decisions', 'vendor', 'pipeline', 'audit',
  'sidebarTrail', 'repoCells', 'rebuildCmd',
]

/** Retired v1 reads (a path with `{}` for each interpolated segment, query string dropped). */
const RETIRED_READ_RES: readonly RegExp[] = [
  /^\/cards(?:\/|$)/, /^\/workstreams$/, /^\/trail(?:\/|$)/, /^\/metrics(?:\/|$)/, /^\/models(?:\/|$)/,
  /^\/repos$/, /^\/repos\/\{\}$/, /^\/doctor(?:\/|$)/,
]

/** Every route literal production code may name; `method` (named on the same line) pins a route whose GET is retired. */
const ALLOWED: readonly { re: RegExp; method?: string }[] = [
  { re: /^\/status$/ }, { re: /^\/v2(?:\/|$)/ }, { re: /^\/workstreams\/\{\}\/report$/ },
  { re: /^\/workstreams\/\{\}\/(?:archive|done|pause|resume)$/ }, { re: /^\/repos\/\{\}\/harness\/audit$/ },
  // GET /repos/{slug} is a retired read; only the owner PATCH may name it.
  { re: /^\/repos\/\{\}$/, method: 'PATCH' },
  // Host navigation targets, never requested from the Factonio backend.
  { re: /^\/factonio$/ }, { re: /^\/settings$/ },
]

/** `/a/${x}/b?q=1` -> `/a/{}/b`. */
function routeOf(literal: string): string {
  return literal.replace(/\$\{[^}]*\}/g, '{}').replace(/[?#].*$/, '')
}

const isRetiredRead = (path: string): boolean => RETIRED_READ_RES.some(re => re.test(path))

interface RouteRef { readonly file: string; readonly route: string; readonly method: string | null }

const LITERAL_RE = /(["'`])(\/[A-Za-z][^"'`\n]*)\1/g
const METHOD_RE = /^[^\n]*?method:\s*["'`]([A-Z]+)["'`]/

/** Route literals in comment-free (transpiled) source, each with the `method` named later on its line. */
function routeRefs(file: string, code: string): RouteRef[] {
  return [...code.matchAll(LITERAL_RE)].map(m => {
    const rest = code.slice((m.index ?? 0) + m[0].length)
    return { file, route: routeOf(m[2] ?? ''), method: METHOD_RE.exec(rest)?.[1] ?? null }
  })
}

const allowed = (r: RouteRef): boolean => ALLOWED.some(a => a.re.test(r.route) && (a.method === undefined || a.method === r.method))

const isProduction = (rel: string): boolean => !rel.startsWith('test/') && !/\.test\.tsx?$/.test(rel)

async function productionRefs(): Promise<RouteRef[]> {
  const transpiler = new Bun.Transpiler({ loader: 'tsx' })
  const refs: RouteRef[] = []
  for (const rel of new Bun.Glob('**/*.{ts,tsx}').scanSync({ cwd: SRC })) {
    if (!isProduction(rel) || rel.endsWith('.d.ts')) continue
    refs.push(...routeRefs(rel, transpiler.transformSync(await Bun.file(`${SRC}/${rel}`).text())))
  }
  return refs
}

describe('v1 read-route cutover', () => {
  test('every retired v1 read route is recognised; the /v2, status, report and owner write routes are not', () => {
    const retired = ['/cards', '/cards?workstream=x', '/workstreams', '/workstreams?limit=5', '/trail', '/trail/audit', '/trail/${id}', '/metrics', '/metrics/history', '/models', '/repos', '/repos/${seg(slug)}', '/doctor']
    expect(retired.filter(p => !isRetiredRead(routeOf(p)))).toEqual([])
    const kept = ['/status', '/v2/inbox', '/v2/workstreams', '/v2/trail', '/v2/trail/decisions', '/v2/refresh', '/v2/repos/${s}', '/workstreams/${ws}/report', '/workstreams/${ws}/archive', '/workstreams/${ws}/done', '/workstreams/${ws}/pause', '/workstreams/${ws}/resume', '/repos/${s}/harness/audit']
    expect(kept.filter(p => isRetiredRead(routeOf(p)))).toEqual([])
  })

  test('a GET of /repos/{slug} is caught while its PATCH passes', () => {
    const refs = routeRefs('x.ts', 'ctx.rest(`/repos/${s}`);\nctx.rest(`/repos/${s}`, { method: "PATCH" });\nctx.rest("/cards");\n')
    expect(refs.map(r => [r.route, r.method, allowed(r)])).toEqual([['/repos/{}', null, false], ['/repos/{}', 'PATCH', true], ['/cards', null, false]])
  })

  test('no production src/desktop file names a retired v1 read route or any unlisted route', async () => {
    const refs = await productionRefs()
    expect(refs.length).toBeGreaterThan(10)
    expect(refs.filter(r => isRetiredRead(r.route) && !allowed(r))).toEqual([])
    expect(refs.filter(r => !allowed(r))).toEqual([])
  })

  test('the specialist policy write is sent only from the Specialist reviewers drawer, behind the specialist_reviewers capability', async () => {
    const callers: string[] = []
    for (const rel of new Bun.Glob('**/*.{ts,tsx}').scanSync({ cwd: SRC })) {
      if (!isProduction(rel) || rel === 'api/repos.ts') continue
      if ((await Bun.file(`${SRC}/${rel}`).text()).includes('patchSpecialistReviewers')) callers.push(rel)
    }
    expect(callers).toEqual(['views/repos/ReviewersDrawer.tsx'])
    const drawer = await Bun.file(`${SRC}/views/repos/ReviewersDrawer.tsx`).text()
    expect([drawer.includes("export const CAPABILITY = 'specialist_reviewers'"), drawer.includes('requires={[CAPABILITY]}')]).toEqual([true, true])
    const api = await Bun.file(`${SRC}/api/repos.ts`).text()
    expect(api.match(/specialist_reviewers|expected_specialist_policy_digest/g)?.length).toBe(2)
  })

  test('the retired pure/ mirror modules are gone; the harness sensitivity-probe targets remain', async () => {
    const present = await Promise.all(RETIRED_PURE.map(async m => [m, await Bun.file(`${SRC}/pure/${m}.ts`).exists()] as const))
    expect(present.filter(([, exists]) => exists).map(([m]) => m)).toEqual([])
    expect(await Bun.file(`${SRC}/pure/cards.ts`).exists()).toBe(true)
    expect(await Bun.file(`${SRC}/components/Banner.tsx`).exists()).toBe(true)
  })
})
