// 在 frontend 下运行 node --test tests/chat-queue.test.js。只模拟 HTTP，不调用模型。
import assert from 'node:assert/strict'
import test from 'node:test'

async function setup(t, respond) {
  globalThis.localStorage = { getItem: () => null }
  t.mock.method(globalThis, 'fetch', async path => {
    const url = new URL(path, 'http://localhost')
    return Response.json(await respond(url.pathname, url.searchParams))
  })
  return import(`../src/stores/app.js?case=${encodeURIComponent(t.name)}`)
}

const question = { role: 'user', content: '开始' }
const answer = { role: 'assistant', content: '完整回复' }
const idle = { active: null, revision: 2, waiting: [] }
const running = { active: { id: 'one' }, revision: 1, waiting: [] }

const sleep = (ms) => new Promise(resolve => setTimeout(resolve, ms))
async function waitFor(predicate, timeout = 2000) {
  const until = Date.now() + timeout
  while (Date.now() < until) {
    if (predicate()) return true
    await sleep(15)
  }
  return false
}

test('首页发起的对话在完成后恢复完整回复，空闲轮询不重载历史', async t => {
  let finished = false
  let reads = 0
  const { store, refreshChatQueue } = await setup(t, (path, query) => {
    if (path === '/api/chat/turns') return finished ? idle : running
    if (path === '/api/chat/history' && !query.size) {
      reads++
      return finished ? [question, answer] : [question]
    }
    if (path === '/api/chat/turns/one') {
      const after = Number(query.get('after') || 0)
      const events = [{ event: 'token', data: { delta: '完整' } }]
      if (finished) events.push({ event: 'done', data: { reply: '完整回复', payloads: [] } })
      return { events: events.slice(after), next: events.length }
    }
    throw Error(path)
  })
  await refreshChatQueue()
  // 打字机按固定节奏揭示：刚收到 token 不整段灌入，等下一拍才逐字出现
  assert.equal(store.messages.at(-1).content, '')
  assert.equal(store.messages.at(-1).streaming, true)
  finished = true
  await refreshChatQueue()
  // 逐字收完后才由历史回填收口
  assert.ok(await waitFor(() => !store.messages.at(-1).streaming &&
    store.messages.at(-1).content === '完整回复'))
  await refreshChatQueue()
  assert.deepEqual(store.messages.map(m => m.content), ['开始', '完整回复'])
  assert.equal(store.streaming, false)
  assert.equal(reads, 2)
})

test('历史读取失败保留已有内容，同一版本在下次轮询重试', async t => {
  let offline = true
  const { store, refreshChatQueue } = await setup(t, path => {
    if (path === '/api/chat/turns') return idle
    if (offline) throw Error('offline')
    return [question, answer]
  })
  store.messages = [question]
  await refreshChatQueue()
  assert.equal(store.messages[0].content, question.content)
  offline = false
  await refreshChatQueue()
  assert.equal(store.messages.at(-1).content, answer.content)
})

test('切到作品会话时，迟到的全局历史不能覆盖新会话', async t => {
  let resolveHistory
  const { store, loadHistory } = await setup(t, (_, query) => {
    if (query.get('conversation_id') === 'new') return [answer]
    return new Promise(resolve => { resolveHistory = resolve })
  })
  const old = loadHistory()
  store.pid = 'project'
  store.convId = 'new'
  await loadHistory()
  resolveHistory([question])
  await old
  assert.equal(store.messages[0].content, answer.content)
})

test('轮询间隙建好作品后从归档会话恢复，避免读取已搬空的全局历史', async t => {
  let finished = false
  const { store, refreshChatQueue } = await setup(t, (path, query) => {
    if (path === '/api/chat/turns') return finished ? idle : running
    if (path === '/api/chat/turns/one') {
      const done = { event: 'done', data: { project_id: 'p', thread_id: 'c' } }
      return { events: finished ? [done] : [], next: finished ? 1 : 0 }
    }
    if (path === '/api/chat/history') {
      if (query.get('conversation_id') === 'c') return [question, answer]
      return finished ? [] : [question]
    }
    return []
  })
  await refreshChatQueue()
  finished = true
  await refreshChatQueue()
  // done 事件后先走打字机收尾，再回填归档会话的历史
  assert.ok(await waitFor(() => store.convId === 'c' &&
    store.messages.at(-1).content === answer.content && !store.streaming))
  await refreshChatQueue()
  assert.equal(store.convId, 'c')
  assert.equal(store.messages.at(-1).content, answer.content)
  assert.equal(store.streaming, false)
})
