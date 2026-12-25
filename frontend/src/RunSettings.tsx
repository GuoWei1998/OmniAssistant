import type { Configuration } from "./types";

const fields: Record<string, string> = {
  model: "模型", thinking: "思考模式", max_steps: "最大步数", context_window: "模型窗口",
  context_limit: "上下文上限", model_timeout_s: "模型超时（秒）", tool_timeout_s: "工具超时（秒）",
  max_output_tokens: "最大输出 tokens", max_retries: "模型重试次数", max_file_bytes: "文件大小上限（字节）",
  max_result_bytes: "工具输出上限（字节）", compact_threshold: "压缩触发比例",
  retain_ratio: "近期保留比例", auto_compact: "自动压缩",
};
const origins: Record<string, string> = {
  default: "默认值", host: "宿主设置", dotenv: "配置文件", environment: "服务环境",
  model_config: "模型设置", session: "会话", cli: "命令行", caller: "调用方",
  request: "本次请求", user: "用户设置", legacy_worker: "旧任务兼容",
};
export default function RunSettings({ configuration, mode }: { configuration?: Configuration; mode?: string }) {
  if (!configuration?.values) return null;
  return <details className="run-settings">
    <summary>本次生效配置 · {mode === "plan" ? "规划（只读）" : "执行"}</summary>
    <p>以下设置在任务提交时固定，修改模型设置不会改变已提交的任务。</p>
    <dl>{Object.entries(configuration.values).map(([key, value]) => <div key={key}>
      <dt>{fields[key] || key}</dt>
      <dd>{typeof value === "boolean" ? value ? "开启" : "关闭" : String(value)}
        <small>{origins[configuration.sources?.[key]] || "调用方"}</small>
      </dd>
    </div>)}</dl>
  </details>;
}
