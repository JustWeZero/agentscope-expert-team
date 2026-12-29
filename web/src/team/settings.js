export const budgets = {
  per_expert: ['同专家委派次数', 8, 1000],
  retries: ['每任务重试次数', 3, 3],
  queue_seconds: ['单次排队（秒）', 900, 86400],
}

export function newTeam() {
  return {
    mode: 'autonomous',
    budget: {
      parallel: 4, depth: 1,
      ...Object.fromEntries(Object.entries(budgets).map(([key, [, value]]) => [key, value])),
    },
    common_conditions: [],
    steps: [],
  }
}

export function describeTeam(team, label) {
  if (!team || team.mode === 'summary_only') return '只读汇总'
  const limits = Object.entries(budgets).map(([key, [name]]) => name + ' ' + team.budget[key])
  const lines = ['自主调度 · 最多并行 4 个任务 · 仅主管可委派', limits.join(' · '), '共同条件 ' + (team.common_conditions.join('、') || '无')]
  for (const s of team.steps) {
    lines.push(s.key + ' · ' + label(s.candidate) + (s.required ? ' · 必需' : ' · 可选') + (s.read_only ? ' · 只读' : ''),
      '前置 ' + (s.depends_on.join('、') || '无'), '工具 ' + ((s.allowed_tools?.join('、') ?? '继承授权') || '全部禁用'),
      '输入 ' + (s.input_fields.join('、') || '无'), '输出 ' + (s.output_fields.join('、') || '无'))
    for (const file of s.required_files) lines.push('文件 ' + file.name + ' · ' + file.must_contain.join('、'))
  }
  return lines.join('\n')
}
