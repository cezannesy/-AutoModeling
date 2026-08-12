import assert from 'node:assert/strict'
import test from 'node:test'

import { claudeClientTimeoutMs } from './claude-runtime.js'

test('Claude CLI request timeouts sit above the MAS watchdog window', () => {
  // 420s watchdog -> 540s CLI timeout, so the watchdog trips first and owns
  // stall detection + fresh-rebuild recovery instead of the CLI aborting early.
  assert.equal(claudeClientTimeoutMs(420_000), '540000')
  assert.equal(claudeClientTimeoutMs(600_000), '720000')
})

test('Claude CLI request timeout falls back to a safe window when unset', () => {
  assert.equal(claudeClientTimeoutMs(undefined), '720000')
  assert.equal(claudeClientTimeoutMs(0), '720000')
})
