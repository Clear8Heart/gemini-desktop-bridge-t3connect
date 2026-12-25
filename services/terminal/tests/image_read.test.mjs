import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { mkdtemp, mkdir, readFile, rm } from 'node:fs/promises'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import test from 'node:test'
import { recordImageRead } from '../src/bridge.mjs'

test('only a returned image block receipts an exact per-turn Terminal read', async t => {
  const root = await mkdtemp(join(tmpdir(), 'image-receipt-'))
  t.after(() => rm(root, { recursive: true, force: true }))
  const folder = join(root, 'Library/Application Support/Gemini Desktop Bridge/image-inputs', 'a'.repeat(32))
  await mkdir(folder, { recursive: true })
  const path = join(folder, '01.png')
  const params = { name: 'read_file', arguments: { path } }
  const block = { type: 'image', mimeType: 'image/png', data: Buffer.from('test').toString('base64') }
  const response = { content: [{type: 'text', text: 'description'}, block] }
  await recordImageRead(params, {content: response.content.slice(0, 1)}, root)
  await recordImageRead(params, { ...response, isError: true }, root)
  await recordImageRead({ ...params, name: 'get_file_info' }, response, root)
  await recordImageRead({ ...params, arguments: { path, isUrl: true } }, response, root)
  await recordImageRead(params, response, join(root, 'wrong-home'))
  await assert.rejects(readFile(path + '.read'), { code: 'ENOENT' })
  await recordImageRead(params, response, root)
  assert.equal(await readFile(path + '.read','utf8'), createHash('sha256').update('test').digest('hex'))
})
