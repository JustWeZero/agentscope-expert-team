const names = {
  title: ['任务详情', 'Task details'], open: ['查看关系', 'Task graph'], cards: ['任务卡', 'Tasks'],
  tasks: ['依赖图', 'Dependencies'], instances: ['实例图', 'Instances'], list: ['键盘列表', 'List'],
  loading: ['正在读取任务…', 'Loading tasks…'], unavailable: ['暂时无法读取，请刷新后重试。', 'Unable to load this view. Refresh to try again.'],
  refresh: ['刷新任务', 'Refresh tasks'], close: ['关闭任务详情', 'Close task details'],
  full: ['全屏', 'Full screen'], restore: ['退出全屏', 'Exit full screen'], zoomIn: ['放大', 'Zoom in'], zoomOut: ['缩小', 'Zoom out'],
  roots: ['全部根任务', 'All roots'], roles: ['全部角色', 'All roles'], byRoot: ['筛选根任务', 'Filter by root'], byRole: ['筛选角色', 'Filter by role'],
  root: ['根任务', 'Root'], task: ['任务', 'Task'], role: ['角色', 'Role'], instance: ['实例', 'Instance'],
  attempt: ['尝试', 'Attempt'], revision: ['修订', 'Revision'], version: ['版本', 'Version'], select: ['选择尝试', 'Select attempt'],
  tools: ['工具调用', 'Tool calls'], step: ['步骤', 'Step'], startedAt: ['开始', 'Started'], finishedAt: ['结束', 'Finished'],
  artifacts: ['文件与成果', 'Files and results'], result: ['成果', 'Result'], file: ['文件', 'File'],
  download: ['下载', 'Download'], back: ['返回任务', 'Back to task'], truncated: ['只显示前段内容。', 'Only the first part is shown.'],
  previewError: ['无法预览，请重新检查文件类型与权限。', 'Preview unavailable. Check the file type and permissions.'],
  uncalled: ['未调用候选', 'Unused candidates'], recent: ['最近记录', 'Recent events'], directions: ['方向与次数', 'Direction and count'],
  empty: ['没有符合筛选条件的任务。', 'No matching tasks.'], noEdges: ['当前筛选下没有可见关系。', 'No visible links for these filters.'],
  delegate: ['委派', 'Delegation'], depends: ['依赖', 'Dependency'], message: ['投递', 'Delivery'],
  active: ['进行中', 'Active'], ready: ['排队中', 'Queued'], running: ['执行中', 'Running'], waiting: ['等待中', 'Waiting'],
  done: ['已完成', 'Done'], failed: ['失败', 'Failed'], cancelled: ['已取消', 'Cancelled'], superseded: ['已替换', 'Superseded'],
  failed_dependency: ['依赖失败', 'Dependency failed'], stopped: ['已停止', 'Stopped'], sent: ['已发送', 'Sent'],
  started: ['已开始', 'Started'], finished: ['已返回', 'Finished'], error: ['出错', 'Error'], ok: ['成功', 'Success'],
  stop_attempt: ['停止本次', 'Stop attempt'], stop_branch: ['取消分支', 'Cancel branch'], stop_all: ['停止全部', 'Stop all'],
  ask_attempt: ['仅停止所选尝试。', 'Stop only the selected attempt.'],
  ask_branch: ['取消所选任务和其下属任务。', 'Cancel this task and its descendants.'],
  ask_all: ['停止此根任务下的全部任务。', 'Stop all tasks under this root.'],
  confirm: ['确认停止', 'Confirm stop'], cancel: ['返回', 'Back'], stopping: ['正在停止…', 'Stopping…'],
  changed: ['任务状态已变化，请核对后再操作。', 'The task changed. Review it before continuing.'],
  uncertain: ['停止状态未知，请刷新核对。', 'Stop status unknown. Refresh to verify.'],
}

export function labels(english) {
  return Object.fromEntries(Object.entries(names).map(([key, values]) => [key, values[english ? 1 : 0]]))
}
