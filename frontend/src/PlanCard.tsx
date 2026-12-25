import Markdown from "react-markdown";
import type { Plan } from "./types";
import { Button } from "./components/ui/button";

const states: Record<string, string> = {
  pending: "待确认", approved: "已确认", rejected: "已拒绝", invalidated: "已失效",
};
const reasons: Record<string,string> = {
  input_snapshot_changed: "会话文件版本已变化", input_file_changed: "计划依赖的文件已变化",
  input_listing_changed: "目录中的文件已变化", configuration_changed: "运行设置已变化",
  permissions_changed: "权限设置已变化", instructions_changed: "项目指令已变化",
  context_changed: "对话上下文已变化", superseded: "已有更新的计划",
  no_input_evidence: "未读取项目输入，无法核验此计划", input_unavailable: "无法核验输入文件",
  input_listing_incomplete: "文件枚举不完整，请缩小规划范围", execution_cancelled: "执行已取消",
  execution_interrupted: "执行中断，需要重新规划", execution_failed: "执行失败，需要重新规划",
  input_check_timeout: "输入核验超时", user_rejected: "你已拒绝此计划",
};
export default function PlanCard({ plan, disabled, confirm, reject, replan }: {
  plan: Plan; disabled: boolean; confirm: () => void; reject: () => void; replan: () => void;
}) {
  return <article className="plan-card" aria-label="计划确认">
    <div className="plan-heading"><strong>计划 v{plan.version}</strong><span role="status">{states[plan.status] || plan.status}</span></div>
    <details><summary>查看此版本的计划</summary>
      <Markdown skipHtml components={{img: () => null}}>{plan.text}</Markdown>
    </details>
    {plan.reason && <p>{reasons[plan.reason] || "该计划已不可执行，请重新规划。"}</p>}
    {plan.execution_run_id && <small>已绑定独立的执行任务，此版本不可重复执行。</small>}
    {plan.status === "pending" && <>
      <p>确认后沿用规划时的输入文件创建执行任务；工具权限与审批仍然生效。</p>
      <div className="row">
        <Button disabled={disabled} onClick={confirm}>确认 v{plan.version} 并执行</Button>
        <Button disabled={disabled} variant="secondary" onClick={reject}>拒绝此计划</Button>
      </div>
    </>}
    {plan.status !== "approved" && <Button disabled={disabled} variant="secondary" onClick={replan}>补充要求，重新规划</Button>}
  </article>;
}
