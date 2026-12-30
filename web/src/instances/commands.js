export const operations = {
  guide: {
    label: '补充本次要求', path: 'guides', submit: '提交引导',
    description: '补充本次任务的要求。将在下次推理前处理，不会改动已经发出的请求。',
    placeholder: '例如，金额用万元展示',
  },
  follow_up: {
    label: '做完再问', path: 'follow-ups', submit: '排队追问',
    description: '本任务正常结束后会另建一个任务。追问不进入当前任务的输入，取消或修改目标会使它失效。',
    placeholder: '例如，做完再比较去年',
  },
  revise: {
    label: '修改目标', path: 'revise', submit: '确认修改',
    description: '增加目标修订并停止旧尝试。未答问题和排队输入将失效，已经发生的操作不会撤销。',
  },
  retry: {
    label: '安全重试', path: 'retry', submit: '确认重试',
    description: '保持原目标修订、发布版和绑定，消耗一次重试额度。不会重置原有预算。',
  },
}

export function matches(a, b) {
  return a.command === b.command && a.task_id === b.task_id && a.attempt_no === b.attempt_no
    && a.revision_no === b.revision_no && a.stop_epoch === b.stop_epoch
}
