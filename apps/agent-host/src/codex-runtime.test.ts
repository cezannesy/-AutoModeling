import assert from 'node:assert/strict'
import path from 'node:path'
import test from 'node:test'

import {
  codexRunOptions,
  codexRuntimeConfig,
  codexThreadOptions,
  isolatedCodexHome,
} from './codex-runtime.js'

test('Codex runtime isolates user configuration inside the workflow workspace', () => {
  const workspace = path.resolve('C:/probe/workspace')
  assert.equal(isolatedCodexHome(workspace), path.join(workspace, '.mas', 'codex-home'))
})

test('workflow turns never request API structured outputs', () => {
  const signal = new AbortController().signal
  const options = codexRunOptions(signal)
  assert.equal(options.signal, signal)
  assert.equal(Object.hasOwn(options, 'outputSchema'), false)
})

test('new and resumed Codex threads always bypass the git repository check', () => {
  const options = codexThreadOptions({ model: 'gpt-test', workingDirectory: 'C:/isolated' })
  assert.equal(options.skipGitRepoCheck, true)
  assert.equal(options.sandboxMode, 'read-only')
})

test('Codex runtime pins Responses to HTTP for compatible gateways', () => {
  const config = codexRuntimeConfig('http://127.0.0.1:8660/v1')
  assert.equal(config.model_provider, 'mas_http')
  assert.deepEqual(config.model_providers, {
    mas_http: {
      name: 'MAS OpenAI-compatible HTTP',
      base_url: 'http://127.0.0.1:8660/v1',
      env_key: 'CODEX_API_KEY',
      wire_api: 'responses',
      requires_openai_auth: false,
      supports_websockets: false,
    },
  })
  assert.deepEqual(config.features, {
    plugins: false,
    apps: true,
    responses_websockets: false,
    responses_websockets_v2: false,
  })
})

test('Codex runtime relies on the policy-scoped server tool surface', () => {
  const config = codexRuntimeConfig(
    'http://127.0.0.1:8660/v1',
    { command: 'python', args: ['-m', 'mas'], env: { MAS_DATA_DIR: 'data' } },
    ['read_file', 'write_file'],
  )
  assert.deepEqual(config.mcp_servers, {
    mas: {
      command: 'python',
      args: ['-m', 'mas'],
      env: { MAS_DATA_DIR: 'data' },
      enabled: true,
      required: true,
      default_tools_approval_mode: 'approve',
    },
  })
})

test('custom model aliases use the MAS capability profile', () => {
  const config = codexRuntimeConfig(
    'http://127.0.0.1:8660/v1', undefined, [],
    { contextWindow: 270000, maxOutputTokens: 32768 },
  )
  assert.equal(config.model_context_window, 270000)
  assert.equal(config.model_auto_compact_token_limit, 202500)
  assert.equal(config.model_max_output_tokens, 32768)
})
