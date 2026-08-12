import { createInterface } from 'node:readline'
import { CodexRuntime } from './codex-runtime.js'
import { ClaudeRuntime } from './claude-runtime.js'
import type { AgentRuntime, HostRequest, RuntimeEvent } from './types.js'

// Python writes the host protocol as UTF-8 JSON.  Set the decoder explicitly
// so a packaged Windows process can never inherit CP936 and corrupt Skills,
// prompts, paths, or Chinese tool arguments before JSON.parse.
process.stdin.setEncoding('utf8')

const runtimes: Record<'openai' | 'claude', AgentRuntime> = {
  openai: new CodexRuntime(),
  claude: new ClaudeRuntime(),
}

function emit(event: RuntimeEvent) {
  process.stdout.write(`${JSON.stringify(event)}\n`)
}

const input = createInterface({ input: process.stdin, crlfDelay: Infinity })
input.on('line', (line) => {
  void (async () => {
    let request: HostRequest | undefined
    try {
      request = JSON.parse(line) as HostRequest
      if (request.action === 'capabilities') {
        emit({ requestId: request.requestId, type: 'capabilities', origin: 'mas_runtime', payload: {
          openai: runtimes.openai.capabilities(), claude: runtimes.claude.capabilities(),
        } })
        return
      }
      if (request.action === 'interrupt') {
        const sessionId = request.sessionId
        await Promise.all(Object.values(runtimes).map((runtime) => runtime.interrupt(sessionId)))
        emit({ requestId: request.requestId, type: 'session_interrupted', origin: 'mas_runtime', payload: {} })
        return
      }
      await runtimes[request.providerGroup].run(request, emit)
    } catch (error) {
      emit({
        requestId: request?.requestId ?? 'invalid',
        type: 'turn_failed', origin: 'mas_runtime',
        payload: { message: error instanceof Error ? error.message : String(error) },
      })
    }
  })()
})
