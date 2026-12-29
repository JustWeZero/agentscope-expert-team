const reference = /\b([\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12})\b(?:[（(]版本\s*(\d+)[）)])?/gi

export function answerParts(answer, jobs) {
  if (!jobs.length) return [{ text: answer }]
  const index = new Map(jobs.map(job => [job.job_id, job]))
  const parts = []
  let offset = 0
  for (const match of answer.matchAll(reference)) {
    const job = index.get(match[1].toLowerCase())
    if (!job || (match[2] && Number(match[2]) !== job.result_version)) continue
    if (match.index > offset) parts.push({ text: answer.slice(offset, match.index) })
    parts.push({ text: '操作 ' + job.operation_id, job })
    offset = match.index + match[0].length
  }
  if (offset < answer.length) parts.push({ text: answer.slice(offset) })
  return parts
}
