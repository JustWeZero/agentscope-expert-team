export function questionKey({ root_id, task_id, attempt_no, revision_no, question_id, wait_version }) {
  return { root_id, task_id, attempt_no, revision_no, question_id, wait_version }
}

export function questionId(question) {
  return Object.values(questionKey(question)).join('-')
}

export function pendingFor(snapshot, principal) {
  if (!['active', 'waiting'].includes(snapshot?.state)) return []
  return snapshot.questions.filter(q => {
    if (q.recipient_id !== principal || q.root_id !== snapshot.root_id || q.revision_no !== snapshot.revision_no) return false
    if (q.task_id === snapshot.task.task_id) return q.attempt_no === snapshot.task.attempt_no
    return snapshot.team_budget?.attempts.findLast(a => a.task_id === q.task_id)?.attempt_no === q.attempt_no
  })
}
