import { describe, expect, it } from 'vitest'
import { parseKnowledgeLine } from './knowledgeLine'

// The texts exactly as agenthub/knowledge_notes.py writes them (test_knowledge_changes.py checks the server side).
describe('parseKnowledgeLine', () => {
  it('links the file of a "Saved to" line', () => {
    expect(parseKnowledgeLine('Saved to knowledge base: engineer/learned_reports.md: Reports are written in HTML.')).toEqual({
      head: 'Saved to knowledge base: ',
      file: { base: 'engineer', name: 'learned_reports.md' },
      tail: ': Reports are written in HTML.',
    })
  })

  it('keeps the note about a contradicted file in the tail', () => {
    const line =
      'Saved to knowledge base: shared/learned_language.md: Answer in Spanish. It contradicts `shared/style.md`, which the flush does not change.'
    expect(parseKnowledgeLine(line)).toEqual({
      head: 'Saved to knowledge base: ',
      file: { base: 'shared', name: 'learned_language.md' },
      tail: ': Answer in Spanish. It contradicts `shared/style.md`, which the flush does not change.',
    })
  })

  it('links no file in a "Removed from" line', () => {
    const line = 'Removed from knowledge base: engineer/learned_reports.md: Reports are written in markdown again.'
    expect(parseKnowledgeLine(line)).toEqual({ head: line, tail: '' })
  })

  it('links the task of a "Handed to" line', () => {
    expect(parseKnowledgeLine('Handed to DevOps (task 57): DevOps never restarts nginx without asking.')).toEqual({
      head: 'Handed to DevOps (',
      taskId: 57,
      tail: '): DevOps never restarts nginx without asking.',
    })
    expect(parseKnowledgeLine('Handed to Data Scientist (task 3): Plots use a log scale.')?.taskId).toBe(3)
  })

  it('links nothing in a "Not saved" line', () => {
    const line = 'Not saved, concerns DevOps, and no task was created for it: DevOps never restarts nginx without asking.'
    expect(parseKnowledgeLine(line)).toEqual({ head: line, tail: '' })
  })

  it('links the file of an "updated" line unless it was deleted', () => {
    expect(parseKnowledgeLine('Knowledge base updated by Engineer: engineer/notes.md (created)')).toEqual({
      head: 'Knowledge base updated by Engineer: ',
      file: { base: 'engineer', name: 'notes.md' },
      tail: ' (created)',
    })
    expect(parseKnowledgeLine('Knowledge base updated by Engineer: shared/all.md (changed)')?.file).toEqual({
      base: 'shared',
      name: 'all.md',
    })
    const deleted = 'Knowledge base updated by Engineer: engineer/notes.md (deleted)'
    expect(parseKnowledgeLine(deleted)).toEqual({ head: deleted, tail: '' })
  })

  it('reads a file name with spaces and brackets, and a name of two words', () => {
    expect(parseKnowledgeLine('Knowledge base updated by Data Scientist: data_scientist/my notes (v2).md (changed)')).toEqual({
      head: 'Knowledge base updated by Data Scientist: ',
      file: { base: 'data_scientist', name: 'my notes (v2).md' },
      tail: ' (changed)',
    })
  })

  it('answers null for any other text', () => {
    for (const other of [
      '',
      'Memory flush failed: usage limit reached',
      'Saved to knowledge base: no-folder.md: x',
      'Knowledge base updated by Engineer: engineer/notes.md (renamed)',
      'Handed to DevOps (task x): y',
    ]) {
      expect(parseKnowledgeLine(other)).toBeNull()
    }
  })
})
