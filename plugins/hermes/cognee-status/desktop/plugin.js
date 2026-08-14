/**
 * Cognee Status — Hermes desktop plugin.
 *
 * A statusbar chip mirroring the TUI's Cognee memory badge: ● connected /
 * ◐ degraded / ✕ disconnected / ○ unknown, with a tooltip carrying the
 * provider's routing facts (mode, dataset, node sets, circuit breaker,
 * freshness). Data comes from this plugin's own backend namespace
 * (/api/plugins/cognee-status/status), which reads the Cognee memory
 * plugin's non-secret cognee-state.json from the active Hermes home —
 * so the chip is always scoped to the profile the app is viewing.
 *
 * No socket: the state file is only rewritten on provider activity, so a
 * slow REST poll (15s) is the right shape; React Query handles dedupe.
 */

import {
  cn,
  haptic,
  host,
  queryClient,
  relativeTime,
  StatusDot,
  Tip,
  useQuery,
  useValue
} from '@hermes/plugin-sdk'
import { jsx, jsxs } from 'react/jsx-runtime'

const ID = 'cognee-status'

/**
 * @typedef {Object} CogneeStatus
 * @property {boolean} configured
 * @property {'connected' | 'degraded' | 'disconnected' | 'unknown'} state
 * @property {string} provider
 * @property {string} [mode]
 * @property {string} [dataset_name]
 * @property {string} [dataset_id]
 * @property {string} [platform]
 * @property {boolean} [ontology_profile]
 * @property {string[]} [node_set]
 * @property {string} [circuit_breaker]
 * @property {string} [checked_at]
 * @property {number} [checked_at_epoch]
 * @property {number} [state_age_s]
 * @property {boolean} [stale]
 * @property {string} [detail]
 */

// Badge presentation per state — mirrors the TUI appChrome badge glyphs.
const STATE_GLYPH = {
  connected: '●',
  degraded: '◐',
  disconnected: '✕',
  unknown: '○'
}
const STATE_TONE = /** @type {const} */ ({
  connected: 'good',
  degraded: 'warn',
  disconnected: 'bad',
  unknown: 'muted'
})
const STATE_LABEL = {
  connected: 'connected',
  degraded: 'degraded',
  disconnected: 'disconnected',
  unknown: 'unknown'
}

function Row({ label, value, mono }) {
  return jsxs('div', {
    className: 'flex items-baseline justify-between gap-6',
    children: [
      jsx('span', { className: 'text-(--ui-text-quaternary)', children: label }),
      jsx('span', {
        className: mono
          ? 'font-mono text-[0.6875rem] text-(--ui-text-secondary)'
          : 'text-(--ui-text-secondary)',
        children: value
      })
    ]
  })
}

function TooltipBody({ data }) {
  const checkedAt = typeof data.checked_at_epoch === 'number' && data.checked_at_epoch > 0
    ? relativeTime(data.checked_at_epoch * 1000)
    : null

  return jsxs('div', {
    className: 'flex w-64 flex-col gap-1 text-xs',
    children: [
      jsxs('div', {
        className: 'mb-1 flex items-center gap-1.5 font-medium',
        children: [
          jsx(StatusDot, { tone: STATE_TONE[data.state] }),
          jsx('span', {
            children: `Cognee memory — ${
              data.configured === false
                ? 'not configured'
                : `${STATE_LABEL[data.state]}${data.stale ? ' (stale)' : ''}`
            }`
          })
        ]
      }),
      data.configured === false
        ? jsx('div', {
            className: 'text-(--ui-text-secondary)',
            children:
              'No cognee-state.json in this profile yet — the Cognee memory provider has not run here.'
          })
        : null,
      data.detail
        ? jsx('div', { className: 'text-(--ui-text-secondary)', children: data.detail })
        : null,
      data.mode ? jsx(Row, { label: 'mode', value: data.mode, mono: true }) : null,
      data.dataset_name ? jsx(Row, { label: 'dataset', value: data.dataset_name, mono: true }) : null,
      Array.isArray(data.node_set) && data.node_set.length
        ? jsx(Row, { label: 'node sets', value: data.node_set.join(', '), mono: true })
        : null,
      data.circuit_breaker
        ? jsx(Row, {
            label: 'circuit breaker',
            value: data.circuit_breaker,
            mono: true
          })
        : null,
      data.ontology_profile !== undefined
        ? jsx(Row, {
            label: 'ontology',
            value: data.ontology_profile ? 'loaded' : 'off',
            mono: false
          })
        : null,
      checkedAt ? jsx(Row, { label: 'verified', value: checkedAt, mono: false }) : null
    ]
  })
}

function CogneeStatusChip() {
  const gateway = useValue(host.state.gateway)

  // ConnectionState is 'idle' | 'connecting' | 'open' | 'closed' | 'error'.
  // Refetch when the gateway (re)opens — the backend child may have just
  // spun up with a fresh profile scope.
  const gatewayUp = gateway === 'open'

  const { data, isError } = useQuery({
    queryKey: [ID, 'status', gatewayUp],
    queryFn: fetchStatus,
    refetchInterval: 15000,
    refetchOnWindowFocus: true,
    retry: 1,
    staleTime: 8000
  })

  if (isError) {
    return jsx(Tip, {
      label: 'Cognee Status — backend unreachable',
      children: jsx('span', {
        className:
          'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] text-(--ui-text-quaternary)',
        children: '○ cognee'
      })
    })
  }

  if (!data) {
    // Loading or unconfigured: neutral chip, no color commitment.
    return jsx('span', {
      className:
        'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] text-(--ui-text-quaternary)',
      children: '○ cognee'
    })
  }

  const glyph = STATE_GLYPH[data.state] ?? STATE_GLYPH.unknown
  const tone = STATE_TONE[data.state] ?? 'muted'
  // Text tones mirror StatusDot's palette (text-* of the same Tailwind
  // colors StatusDot uses for bg-*) so chip and dot always agree.
  const toneText =
    tone === 'good'
      ? 'text-primary'
      : tone === 'warn'
        ? 'text-amber-500'
        : tone === 'bad'
          ? 'text-destructive'
          : 'text-muted-foreground'

  return jsx(Tip, {
    label: jsx(TooltipBody, { data }),
    children: jsxs('button', {
      type: 'button',
      className: cn(
        'inline-flex h-full items-center gap-1 px-1.5 text-[0.6875rem] transition-colors',
        'text-(--ui-text-tertiary) hover:bg-(--chrome-action-hover) hover:text-foreground'
      ),
      onClick: () => {
        haptic('tap')
        queryClient.invalidateQueries({ queryKey: [ID, 'status'] })
      },
      children: [
        jsx('span', { className: toneText, children: glyph }),
        jsx('span', { children: 'cognee' })
      ]
    })
  })
}

/** @type {<T>() => Promise<T>} */
let restRef = null

async function fetchStatus() {
  // ctx.rest is captured at register() time below.
  const rest = restRef
  if (!rest) throw new Error('plugin not registered')
  return rest('/status', { timeoutMs: 8000 })
}

export default {
  id: ID,
  name: 'Cognee Status',
  description:
    'Cognee memory provider status chip for the statusbar (● connected / ◐ degraded / ✕ disconnected / ○ unknown)',
  register(ctx) {
    restRef = ctx.rest

    ctx.register({
      id: 'chip',
      area: 'statusBar.right',
      order: 140,
      render: () => jsx(CogneeStatusChip, {})
    })
  }
}
