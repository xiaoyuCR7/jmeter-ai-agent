// @vitest-environment node
import { describe, expect, it } from 'vitest'
import { readEvents } from '../sse'

function makeStreamResponse(chunks: string[]): Response {
  const encoder = new TextEncoder()
  const stream = new ReadableStream<Uint8Array>({
    start(controller) {
      for (const chunk of chunks) {
        controller.enqueue(encoder.encode(chunk))
      }
      controller.close()
    },
  })
  return new Response(stream)
}

describe('readEvents', () => {
  it('skips malformed JSON lines and delivers valid events in order', async () => {
    const received: unknown[] = []
    const res = makeStreamResponse([
      'data: {"step":1}\n',
      'data: {broken json\n',
      'data: {"step":2}\n',
    ])
    await readEvents(res, (ev) => received.push(ev))
    expect(received).toEqual([{ step: 1 }, { step: 2 }])
  })

  it('propagates errors thrown by onEvent instead of swallowing them as JSON parse errors', async () => {
    const res = makeStreamResponse(['data: {"step":1}\n'])
    await expect(
      readEvents(res, () => {
        throw new Error('handler failure')
      })
    ).rejects.toThrow('handler failure')
  })
})
