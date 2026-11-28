// ABOUTME: Tests for the project form's YAML builder and task routing labels.
import assert from 'node:assert/strict'
import { test } from 'node:test'
import { buildSpecYaml, formProblems, independentReview, isUnassigned, slugify, taskRouting } from '../src/lib/spec.mjs'

test('slugify makes a valid project name', () => {
  assert.equal(slugify('  My Todo App! '), 'my-todo-app')
  assert.equal(slugify('---'), '')
})

test('buildSpecYaml writes a team spec with tiers and counts', () => {
  const yaml = buildSpecYaml({
    name: 'Todo CLI',
    repo: '~/swarm-play/todo',
    goal: 'A "todo" app',
    chief: { harness: 'claude', model: 'sonnet', provider: null },
    team: [
      { harness: 'claude', model: 'haiku', provider: null, tier: 'standard', count: 1 },
      { harness: 'pi', model: '~z-ai/glm-flash-latest', provider: 'openrouter', tier: 'cheap', count: 2 },
    ],
    checks: ['pytest -q', ' '],
  })
  assert.match(yaml, /^project: todo-cli$/m)
  assert.match(yaml, /^goal: "A \\"todo\\" app"$/m)
  assert.match(yaml, /^chief: \{ harness: "claude", model: "sonnet" \}$/m)
  assert.match(yaml, /- \{ harness: "claude", model: "haiku", tier: "standard" \}/)
  assert.match(yaml, /provider: "openrouter", tier: "cheap", count: 2 \}/)
  assert.match(yaml, /checks: \["pytest -q"\]/)
})

test('formProblems lists what is missing', () => {
  assert.deepEqual(formProblems({ name: '', repo: '', goal: '', team: [] }).length, 4)
  assert.deepEqual(formProblems({ name: 'a', repo: '~/a', goal: 'g', team: [{}] }), [])
})

test('independentReview needs two providers', () => {
  assert.equal(independentReview([{ account: 'anthropic' }, { account: 'anthropic' }]), false)
  assert.equal(independentReview([{ account: 'anthropic' }, { account: 'openrouter' }]), true)
})

test('taskRouting explains who a task is waiting for', () => {
  assert.equal(taskRouting({ assignee: 'demo.claude-sonnet-1' }), 'claude-sonnet-1')
  assert.equal(taskRouting({ tier: 'cheap' }), 'any cheap')
  assert.equal(taskRouting({ review_of: 't1' }), 'auto reviewer')
  assert.equal(taskRouting({ role: 'builder' }), 'builder')
  assert.equal(isUnassigned({ status: 'ready' }), true)
  assert.equal(isUnassigned({ status: 'ready', tier: 'cheap' }), false)
})
