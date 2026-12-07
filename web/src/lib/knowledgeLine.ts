// The five texts AgentHub writes about a knowledge base change (agenthub/knowledge_notes.py), read
// back into their parts so the UI can link the file to Settings and the task to its dialog.

export interface KnowledgeLine {
  /** The text before the link; the whole text when the line has no link. */
  head: string
  /** The file a "Saved to…" or "Knowledge base updated…" line links to Settings (not a deleted one). */
  file?: { base: string; name: string }
  /** The task a "Handed to…" line links to. */
  taskId?: number
  /** The text after the link. */
  tail: string
}

// A base is an AI user's id or `shared`; a file is one path component ending in .md
const SAVED = /^(Saved to knowledge base: )([^/]+)\/(.+?\.md)(: [\s\S]*)$/
const REMOVED = /^Removed from knowledge base: [^/]+\/.+?\.md: [\s\S]*$/
const HANDED = /^(Handed to .+? \()task (\d+)(\): [\s\S]*)$/
const NOT_SAVED = /^Not saved, concerns .+?, and no task was created for it: [\s\S]*$/
const UPDATED = /^(Knowledge base updated by .+?: )([^/]+)\/(.+\.md)( \((created|changed|deleted)\))$/

/** The lines of AgentHub's comment about knowledge base changes: one per changed file. */
export function knowledgeLines(body: string): string[] {
  return body.split('\n').filter((line) => line.trim())
}

/** The parts of one line; null for a text that is none of the five. */
export function parseKnowledgeLine(text: string): KnowledgeLine | null {
  const saved = SAVED.exec(text)
  if (saved) return { head: saved[1], file: { base: saved[2], name: saved[3] }, tail: saved[4] }
  const handed = HANDED.exec(text)
  if (handed) return { head: handed[1], taskId: Number(handed[2]), tail: handed[3] }
  const updated = UPDATED.exec(text)
  if (updated) {
    if (updated[5] === 'deleted') return { head: text, tail: '' }
    return { head: updated[1], file: { base: updated[2], name: updated[3] }, tail: updated[4] }
  }
  if (REMOVED.test(text) || NOT_SAVED.test(text)) return { head: text, tail: '' }
  return null
}
