export type Entry = {
  id: string;
  name: string;
  title: string;
  workspace_id: string;
  status: string;
  current_files?: { path: string }[];
  context_snapshot?: {
    total: number;
    hard: number;
    system: number;
    tools: number;
    history: number;
    summary: number;
    instructions: number;
    cache_hit_rate: number | null;
  };
};
export type Approval = {
  id: string;
  tool_name: string;
  preview: string;
  status: string;
  expires_at: string;
};
export type Run = {
  id: string;
  status: string;
  final_text: string;
  error_message: string;
  approvals: Approval[];
  mode?: "execute" | "plan";
  configuration?: Configuration;
  cancel_requested_at?: string | null;
  artifact_manifest?: { id: string; path: string }[];
};
export type Configuration = { schema_version: number; values: Record<string, string | number | boolean>; sources: Record<string,string> };
export type Plan = {
  plan_id: string; version: number; text: string;
  status: "pending" | "approved" | "rejected" | "invalidated";
  reason: string | null; source_run_id: string; execution_run_id: string | null;
  configuration?: Configuration;
};
export type Row = { run_id: string; seq: number; kind: string; payload: Record<string, unknown> };
export type View = "对话" | "项目" | "用量" | "管理";
export const active = (s: string) => ["running", "queued", "waiting_approval"].includes(s);
export const label: Record<string, string> = {
  running: "执行中",
  queued: "排队中",
  waiting_approval: "等待审批",
  completed: "已完成",
  interrupted: "已中断",
  failed: "失败",
  limited: "达到限制",
  cancelled: "已取消",
};
export type Act = (fn: () => Promise<void>) => void;
