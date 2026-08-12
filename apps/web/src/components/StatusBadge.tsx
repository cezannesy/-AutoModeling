import type { StepStatus, WorkflowStatus } from '../types'

const labels: Record<WorkflowStatus | StepStatus, string> = {
  pending: '待执行',
  running: '运行中',
  paused: '已暂停',
  stalled: '等待处理',
  completed: '已完成',
  failed: '失败',
  waiting_checkpoint: '待确认',
  skipped: '已跳过',
}

export function StatusBadge({ status }: { status: WorkflowStatus | StepStatus }) {
  return <span className={`status status-${status}`}><span className="status-dot" />{labels[status]}</span>
}
