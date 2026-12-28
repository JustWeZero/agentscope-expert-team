// The same attempt may have several tool results. Never substitute its latest output.
const sameFile = (a, b) => a.file_id === b.file_id && a.version === b.version

export function matchesReference(item, ref) {
  return item.root_id === ref.root_id && item.artifact_id === ref.ref && item.version === ref.version
    && ['task_id', 'revision_no', 'attempt_no'].every(k => ref[k] == null || ref[k] === item[k])
    && (ref.files || []).every(pin => item.files.some(file => sameFile(file, pin)))
}

export function pinnedResult(item, ref) {
  if (!ref?.files) return item
  return { ...item, files: item.files.filter(file => ref.files.some(pin => sameFile(file, pin))) }
}

export function hasDelivery(turn) {
  return turn.state === 'partial' || !!turn.unmet_requirements?.length || !!turn.sources?.length
    || !!turn.final_result_ref
}

export function sourcesOf(turn) {
  const sources = turn.sources || []
  const final = turn.final_result_ref
  if (!final || sources.some(item => item.root_id === final.root_id && item.ref === final.ref
    && item.version === final.version)) return sources
  return [...sources, final]
}
