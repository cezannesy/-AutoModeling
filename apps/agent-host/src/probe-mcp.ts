import { createInterface } from 'node:readline'

const input = createInterface({ input: process.stdin, crlfDelay: Infinity })
input.on('line', (line) => {
  const request = JSON.parse(line) as { id?: unknown; method?: string; params?: { name?: string; arguments?: unknown } }
  if (request.id === undefined) return
  let result: Record<string, unknown>
  if (request.method === 'initialize') result = { protocolVersion: '2025-03-26', capabilities: { tools: {} }, serverInfo: { name: 'mas-sdk-probe', version: '1.0.0' } }
  else if (request.method === 'tools/list') result = { tools: [{ name: 'mas_probe_echo', description: 'Return the supplied sequence.', inputSchema: { type: 'object', properties: { sequence: { type: 'integer' } }, required: ['sequence'], additionalProperties: false }, annotations: { readOnlyHint: true, destructiveHint: false, idempotentHint: true, openWorldHint: false } }] }
  else if (request.method === 'tools/call' && request.params?.name === 'mas_probe_echo') result = { content: [{ type: 'text', text: JSON.stringify({ sequence: 1, echo: 'ok' }) }], structuredContent: { sequence: 1, echo: 'ok' }, isError: false }
  else {
    process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', id: request.id, error: { code: -32601, message: 'Method not found' } })}\n`)
    return
  }
  process.stdout.write(`${JSON.stringify({ jsonrpc: '2.0', id: request.id, result })}\n`)
})
