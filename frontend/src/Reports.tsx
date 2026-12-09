import { useState, useEffect, type FormEvent } from "react";
import { useQuery } from "@tanstack/react-query";
import { api, send } from "./api";
import { active, type Act } from "./types";
function Table({ rows }: { rows: Record<string, unknown>[] }) {
  return rows.length ? (
    <div className="table">
      <table>
        <thead>
          <tr>
            {Object.keys(rows[0]).map((k) => (
              <th key={k}>{k}</th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((r, i) => (
            <tr key={i}>
              {Object.entries(r).map(([k, v]) => (
                <td key={k}>{String(v ?? "—")}</td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <p className="empty">暂无记录</p>
  );
}
type RecordRow = Record<string, unknown>;
export default function Reports({ admin, act }: { admin: boolean; act: Act }) {
  const [tab, setTab] = useState("overview");
  const [editing, edit] = useState<RecordRow | null>(null),
    [audit, inspect] = useState<RecordRow | null>(null);
  const path = admin ? "/admin/" + tab : "/usage/summary";
  const report = useQuery({
    queryKey: [path],
    queryFn: ({ signal }) => api<RecordRow[] | RecordRow>(path, { signal }),
  });
  const rows = report.data ? (Array.isArray(report.data) ? report.data : [report.data]) : [];
  useEffect(() => {
    edit(null);
    inspect(null);
  }, [tab, admin]);
  function save(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    if (!editing) return;
    const f = new FormData(e.currentTarget),
      id = String(editing.id || editing.model_id);
    const updates =
      tab === "users"
        ? {
            role: f.get("role"),
            status: f.get("status"),
            daily_token_limit: f.get("quota") === "" ? null : Number(f.get("quota")),
          }
        : {
            default_limit: Number(f.get("limit")),
            input_price_per_m: Number(f.get("input")),
            output_price_per_m: Number(f.get("output")),
            enabled: f.has("enabled"),
          };
    act(async () => {
      await api(
        "/admin/" + tab + "/" + encodeURIComponent(id),
        send(tab === "users" ? "PATCH" : "PUT", updates),
      );
      await report.refetch();
      edit(null);
    });
  }
  return (
    <section>
      <h1>{admin ? "管理后台" : "个人用量"}</h1>
      {admin && (
        <div className="row">
          {["overview", "users", "runs", "models"].map((k, i) => (
            <button className={tab === k ? "" : "secondary"} key={k} onClick={() => setTab(k)}>
              {["概览", "用户", "任务", "模型"][i]}
            </button>
          ))}
        </div>
      )}
      {report.error && <p role="alert">{report.error.message}</p>}
      <Table rows={rows} />
      {admin && ["users", "models", "runs"].includes(tab) && rows.length > 0 && (
        <label>
          选择记录
          <select
            value={String(editing?.id || editing?.model_id || "")}
            onChange={(e) => {
              edit(rows.find((r) => String(r.id || r.model_id) === e.target.value) || null);
              inspect(null);
            }}
          >
            <option value="">请选择</option>
            {rows.map((r) => (
              <option key={String(r.id || r.model_id)} value={String(r.id || r.model_id)}>
                {String(r.username || r.display_name || r.id)}
              </option>
            ))}
          </select>
        </label>
      )}
      {editing && tab === "runs" && (
        <div className="row">
          <button onClick={() => act(async () => inspect(await api("/admin/runs/" + editing.id)))}>
            查看审计记录
          </button>
          {active(String(editing.status)) && (
            <button
              className="secondary"
              onClick={() =>
                act(async () => {
                  await api("/admin/runs/" + editing.id + "/cancel", send("POST"));
                  await report.refetch();
                  edit(null);
                })
              }
            >
              取消任务
            </button>
          )}
        </div>
      )}
      {audit && <pre className="panel">{JSON.stringify(audit, null, 2)}</pre>}
      {editing && tab !== "runs" && (
        <form key={String(editing.id || editing.model_id)} className="panel" onSubmit={save}>
          {tab === "users" ? (
            <>
              <label>
                角色
                <select name="role" defaultValue={String(editing.role)}>
                  <option>USER</option>
                  <option>ADMIN</option>
                </select>
              </label>
              <label>
                状态
                <select name="status" defaultValue={String(editing.status)}>
                  <option>ACTIVE</option>
                  <option>DISABLED</option>
                </select>
              </label>
              <label>
                每日 Token 配额（留空表示不限）
                <input
                  name="quota"
                  type="number"
                  min="0"
                  defaultValue={String(editing.daily_token_limit ?? "")}
                />
              </label>
            </>
          ) : (
            <>
              <label>
                上下文上限
                <input
                  name="limit"
                  type="number"
                  min="1"
                  required
                  defaultValue={Number(editing.default_limit)}
                />
              </label>
              <label>
                每百万输入 Token 价格
                <input
                  name="input"
                  type="number"
                  min="0"
                  step=".0001"
                  required
                  defaultValue={Number(editing.input_price_per_m)}
                />
              </label>
              <label>
                每百万输出 Token 价格
                <input
                  name="output"
                  type="number"
                  min="0"
                  step=".0001"
                  required
                  defaultValue={Number(editing.output_price_per_m)}
                />
              </label>
              <label>
                <input name="enabled" type="checkbox" defaultChecked={Boolean(editing.enabled)} />
                启用模型
              </label>
            </>
          )}
          <button>保存设置</button>
        </form>
      )}
    </section>
  );
}
