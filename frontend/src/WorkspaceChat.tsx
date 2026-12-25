import { createPortal } from "react-dom";
import ContextMeter from "./ContextMeter";
import PlanCard from "./PlanCard";
import RunSettings from "./RunSettings";
import { createUuid } from "./uuid";
import { Button } from "./components/ui/button";
import { useState, useEffect, useRef, useLayoutEffect, type ReactNode } from "react";
import { useAttachments } from "./useAttachments";
import { ArtifactCard, ApprovalPreview } from "./RunFiles";
import Markdown from "react-markdown";
import { api, send, follow, type PublicEvent } from "./api";
import { active, label, type Row, type Run, type Act, type Entry, type Plan } from "./types";
type RunSummary = Pick<Run, "id" | "artifact_manifest">;

export default function WorkspaceChat({ session, act, username, model, settings, contextHost, onStarted }: {
  session: Entry; act: Act; username: string; model: string; settings: ReactNode;
  contextHost: HTMLElement | null;
  onStarted: (id: string) => Promise<void>;
}) {
  const draftKey = JSON.stringify(["omni.draft", username, session.id || session.workspace_id]);
  const attachments = useAttachments(session.workspace_id, draftKey);
  const sending = useRef(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);

  const [task, input] = useState(() => sessionStorage.getItem(draftKey) || "");
  const [events, setEvents] = useState<PublicEvent[]>([]),
    [run, setRun] = useState<Run | null>(null),
    [info, setInfo] = useState(session);
  const [revision, bump] = useState(0),
    [busy, setBusy] = useState(false),
    [err, error] = useState("");
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [plan, setPlan] = useState<Plan | null>(null);
  const [mode, setMode] = useState<"execute" | "plan">(() => sessionStorage.getItem(draftKey + ".mode") === "plan" ? "plan" : "execute");
  const [connection, setConnection] = useState("connecting");
  function chooseMode(value: "execute" | "plan") {
    setMode(value); sessionStorage.setItem(draftKey + ".mode",value);
  }
  useEffect(() => {
    const refresh = () => bump(value => value + 1);
    window.addEventListener("online",refresh); window.addEventListener("focus",refresh);
    return () => { window.removeEventListener("online",refresh); window.removeEventListener("focus",refresh); };
  }, []);

  useLayoutEffect(() => {
    if (editor.current) { editor.current.style.height = "auto"; editor.current.style.height = Math.min(editor.current.scrollHeight, 200) + "px"; }
  }, [task]);
  useEffect(() => {
    if (!session.id) return;
    setConnection("connecting");
    const controller = new AbortController(),
      signal = controller.signal;
    async function load() {
      const history: PublicEvent[] = [];
      let offset = 0;
      while (true) {
        const page = await api<{ session: Entry; messages: Row[]; plan?: Plan | null }>(
          `/sessions/${session.id}?offset=${offset}`,
          { signal },
        );
        setInfo(page.session);
        setPlan(page.plan || null);
        if (page.plan?.status === "pending" && !sessionStorage.getItem(draftKey + ".mode")) chooseMode("plan");
        history.push(
          ...page.messages.map((r) => ({ run_id: r.run_id, seq: r.seq, type: r.kind, data: r.payload })),
        );
        if (page.messages.length < 250) break;
        offset += page.messages.length;
      }
      setEvents(history);
      const list = await api<RunSummary[]>(`/sessions/${session.id}/runs`, { signal });
      setRuns(list);
      if (!list.length) {
        setRun(null);
        setConnection("connected");
        return;
      }
      const id = list[0].id;
      let seq = Math.max(0, ...history.filter((e) => e.run_id === id).map((e) => e.seq));
      while (!signal.aborted) {
        const detail = await api<Run>(`/runs/${id}`, { signal });
        setRun(detail);
        setConnection("connected");
        if (!active(detail.status) && history.some((e) => e.run_id === id && e.type === "run.finished"))
          return;
        let finished = false;
        await follow(id, seq, signal, (e) => {
          setConnection("connected");
          seq = e.seq;
          setEvents((old) => old.some(item => item.run_id === e.run_id && item.seq === e.seq) ? old : [...old, e]);
          finished ||= e.type === "run.finished";
          if (e.type.startsWith("approval.") || e.type === "run.started")
            api<Run>(`/runs/${id}`, { signal })
              .then(setRun)
              .catch(() => {});
        }).catch((e) => {
          if (signal.aborted) throw e;
          setConnection("reconnecting");
        });
        if (finished) {
          bump((v) => v + 1);
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
    }
    async function recover() {
      while (!signal.aborted) {
        try { await load(); return; }
        catch { if (signal.aborted) return; setConnection("reconnecting"); }
        await new Promise(resolve => setTimeout(resolve,1000));
      }
    }
    void recover();
    return () => controller.abort();
  }, [session.id, revision]);
  async function submit(compact: boolean) {
    if (sending.current || attachments.items.some(a => !a.snapshot)) return;
    sending.current = true;
    setBusy(true);
    try {
      const sources = attachments.items.map(a => a.snapshot!);
      let inputId = sources[0] || "";
      if (sources.length > 1 && !compact) {
        const signature = JSON.stringify(sources);
        let merged = JSON.parse(sessionStorage.getItem(draftKey + ".merged") || "null");
        if (merged?.sources !== signature) {
          const combined = await api<{ id: string }>(`/workspaces/${session.workspace_id}/snapshots/merge`, send("POST", sources));
          merged = { sources: signature, id: combined.id };
          sessionStorage.setItem(draftKey + ".merged", JSON.stringify(merged));
        }
        inputId = merged.id;
      }
      const data = compact
        ? { focus: task, snapshot_id: "" }
        : {
            task,
            mode,
            snapshot_id: inputId,
            ...(!session.id && {workspace_id: session.workspace_id, model_id: model}),
            export_paths: [],
          };
      const body = JSON.stringify(data);
      let pending = JSON.parse(sessionStorage.getItem(draftKey + ".pending") || "null");
      if (pending?.body !== body) {
        pending = { body, key: createUuid() };
        sessionStorage.setItem(draftKey + ".pending", JSON.stringify(pending));
      }
      const result = await api<{session_id?: string; run_id?: string}>(
        !session.id ? "/sessions/start" : `/sessions/${session.id}/${compact ? "compact" : "runs"}`,
        send("POST", data, { "Idempotency-Key": pending.key }),
      );
      if (result.session_id) {
        sessionStorage.setItem(JSON.stringify(["omni.draft",username,result.session_id]) + ".mode",mode);
        await onStarted(result.session_id);
      }
      else if (result.run_id) setRun({
        id: result.run_id, status: "queued", final_text: "", error_message: "", approvals: [],
      });
      sessionStorage.removeItem(draftKey);

      if (!compact) attachments.clear();
      sessionStorage.removeItem(draftKey + ".pending");
      sessionStorage.removeItem(draftKey + ".merged");
      sessionStorage.removeItem(draftKey + ".exports");
      sessionStorage.removeItem(draftKey + ".snapshot");
      input("");
      bump((v) => v + 1);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }
  const working = !!run && active(run.status);
  const needsConfirmation = !!plan && (!plan.execution_run_id || plan.status === "invalidated");
  async function decidePlan(action: "confirm" | "reject") {
    if (!plan || sending.current || working) return;
    const selected = plan;
    const storage = draftKey + ".plan-decision";
    const signature = JSON.stringify([selected.plan_id,selected.version,action]);
    let pending = JSON.parse(sessionStorage.getItem(storage) || "null");
    if (pending?.signature !== signature) {
      pending = {signature,key:createUuid()}; sessionStorage.setItem(storage,JSON.stringify(pending));
    }
    sending.current = true; setBusy(true);
    try {
      const result = await api<{run_id?:string}>(`/sessions/${session.id}/plans/${selected.plan_id}/${selected.version}/${action}`,
        send("POST",{}, {"Idempotency-Key":pending.key}));
      if (result.run_id) setRun({id:result.run_id,status:"queued",mode:"execute",final_text:"",error_message:"",approvals:[]});
      sessionStorage.removeItem(storage);
    } finally { sending.current=false; setBusy(false); bump(value => value+1); }
  }
  const conversations = new Map<string, PublicEvent[]>();
  for (const event of events) {
    const group = conversations.get(event.run_id);
    if (group) group.push(event);
    else conversations.set(event.run_id, [event]);
  }
  const artifactsByRun = new Map(runs.map((r) => [r.id, r.artifact_manifest]));
  const existingPaths = new Set(info.current_files?.map(f => f.path));
  const blocked = busy || working || !task.trim() || attachments.items.some(a => !a.snapshot) || (!session.id && !model) || (needsConfirmation && mode === "execute") || (!!session.id && connection !== "connected");
  function addFiles(files: File[]) {
    try { error(""); attachments.add(files); } catch (e) { error(String(e)); }
  }
  return (
    <section className={session.id ? "chat" : "chat fresh"}>
      <header>
        <div>

          <h1>{session.title}</h1>
        </div>
        {settings}
        {run && <span className="mode-badge">本次：{run.mode === "plan" ? "规划（只读）" : "执行"}</span>}
        {run && <span className="status">{label[run.status]}</span>}
      </header>
      {session.id && <small className="connection-state" role="status">{connection === "connected" ? "状态已同步" : connection === "reconnecting" ? "连接已中断，正在重连…" : "正在同步状态…"}</small>}
      {run && <RunSettings configuration={run.configuration} mode={run.mode} />}
      {contextHost && createPortal(
        <ContextMeter snapshot={info.context_snapshot} disabled={working || busy || !events.length}
          compact={() => act(() => submit(true))} />, contextHost
      )}
      <div className="timeline">
        {!events.length && <h2 className="empty">有什么可以帮你？</h2>}
        {Array.from(conversations, ([runId, group]) => {
          const activity = group.filter((e) => !["user.message", "run.finished"].includes(e.type) && !e.type.startsWith("step."));
          const decisions = new Map(group.filter(e => e.type === "approval.resolved")
            .map(e => [e.data.approval_id, e.data.automatic === true ? "自动批准" : String(e.data.status)]));
          const artifacts = artifactsByRun.get(runId) || [];
          return (
            <div key={runId}>
              {group.filter((e) => e.type === "user.message").map((e) => <Event key={e.seq} e={e} />)}
              {activity.length > 0 && (
                <details className="context">
                  <summary>执行记录 · {activity.length} 条</summary>
                  {activity.map((e) => <Event key={e.seq} e={e} />)}
                </details>
              )}
              {group.filter(e => e.type === "approval.requested" && decisions.has(e.data.approval_id)).map(e =>
                <details key={e.seq} className="approval">
                  <summary>{String(e.data.tool)} · {approvalLabels[decisions.get(e.data.approval_id)!] || decisions.get(e.data.approval_id)}</summary>
                  <ApprovalPreview tool={String(e.data.tool)} preview={String(e.data.preview)} />
                </details>)}
              {group.filter((e) => e.type === "run.finished").map((e) => <Event key={e.seq} e={e} />)}
              {artifacts.length > 0 && <div className="panel"><h2>本次生成的文件</h2>
                  {artifacts.map(a => <ArtifactCard key={a.id} runId={runId} file={a} act={act} />)}
              </div>}
            </div>
          );
        })}
      </div>
      {plan && <PlanCard plan={plan} disabled={busy || working || connection !== "connected"}
        confirm={() => act(() => decidePlan("confirm"))} reject={() => act(() => decidePlan("reject"))}
        replan={() => {chooseMode("plan"); editor.current?.focus();}} />}
      {run?.error_message && <p role="alert">{run.error_message}</p>}
      {run?.approvals
        .filter((a) => a.status === "pending")
        .map((a) => (
          <article className="approval" key={a.id}>
            <h3>工具审批 · {a.tool_name}</h3>
            <ApprovalPreview tool={a.tool_name} preview={a.preview} />
            <small>到期 {new Date(a.expires_at).toLocaleTimeString()}</small>
            <div className="row">
              {[true, false].map((approved) => (
                <Button
                  key={String(approved)}
                  onClick={() =>
                    act(async () => {
                      await api(`/runs/${run.id}/approvals/${a.id}`, send("POST", { approved }));
                      bump((v) => v + 1);
                    })
                  }
                >
                  {approved ? "批准一次" : "拒绝"}
                </Button>
              ))}
            </div>
          </article>
        ))}
      {err && <p role="alert">{err}</p>}
      <div className="composer" onDragOver={e => e.preventDefault()} onDrop={e => {
        e.preventDefault();
        if (!busy) addFiles(Array.from(e.dataTransfer.files));
      }}>
        <input ref={picker} hidden type="file" multiple aria-label="添加附件" onChange={e => {
          addFiles(Array.from(e.target.files || [])); e.target.value = "";
        }} />
        {attachments.items.map(a => <div className="attachment" key={a.key}>
          <span>{a.name}{existingPaths.has(a.name) && " · 将替换会话中的同名文件"}</span>
          <small role="status">{a.error ? "上传失败：" + a.error : a.snapshot ? "已上传" : "正在上传，完成后可发送"}</small>
          {a.error && <button onClick={() => void attachments.retry(a)}>重试</button>}
          <button disabled={busy} aria-label={"移除 " + a.name} onClick={() => attachments.remove(a.key)}>移除</button>
        </div>)}
        <textarea
          value={task}
          ref={editor}
          disabled={busy}
          onChange={(e) => { input(e.target.value); sessionStorage.setItem(draftKey, e.target.value); }}
          onKeyDown={e => {
            if (e.key !== "Enter" || e.shiftKey || e.nativeEvent.isComposing || e.nativeEvent.keyCode === 229) return;
            e.preventDefault();
            if (!blocked) act(() => submit(false));
          }}
          placeholder="输入问题，或拖入文件…"
          aria-label="任务"
        />
        <div className="row">
          <Button variant="secondary" disabled={busy} onClick={() => picker.current?.click()}>＋ 附件</Button>
          <label className="mode-picker">下一条模式
            <select aria-label="运行模式" disabled={busy || working} value={mode} onChange={e => chooseMode(e.target.value as "plan" | "execute")}>
              <option value="execute">执行</option><option value="plan">规划（只读）</option>
            </select>
          </label>
          {working ? (
            <Button
              disabled={!!run.cancel_requested_at || busy}
              onClick={() =>
                act(async () => {
                  await api(`/runs/${run.id}/cancel`, send("POST"));
                  bump((v) => v + 1);
                })
              }
            >
              {run.cancel_requested_at ? "正在停止…" : "停止任务"}
            </Button>
          ) : (
            <>
              <Button
                className="send" aria-label="发送" title="发送"
                disabled={blocked}
                onClick={() => act(() => submit(false))}
              >
                ↑
              </Button>

            </>
          )}
        </div>
        {mode === "plan" && <small>仅读取和搜索，输出计划；不会修改文件或运行命令。</small>}
        {needsConfirmation && mode === "execute" && <small>请先确认计划版本，或切换到规划模式补充要求。</small>}
      </div>
    </section>
  );
}
const approvalLabels: Record<string,string> = {approved:"已批准", denied:"已拒绝", timeout:"已过期", cancelled:"已取消"};
const eventTitles: Record<string, string> = {
  "run.started": "开始执行",
  "tool.called": "调用工具",
  "tool.finished": "工具返回",
  "approval.requested": "请求审批",
  "approval.resolved": "审批结果",
};

function Event({ e }: { e: PublicEvent }) {
  const d = e.data;
  if (e.type === "user.message" || e.type === "run.finished")
    return (
      <article className={e.type === "user.message" ? "message user-message" : "message assistant-message"}>
        <small>{e.type === "user.message" ? "你" : "OmniAssistant"}</small>
        <Markdown skipHtml components={{ img: () => null }}>
          {String(d.text || label[String(d.status)] || "")}
        </Markdown>
      </article>
    );
  if (e.type.startsWith("step.")) return null;
  return (
    <details className="event">
      <summary>
        {eventTitles[e.type] || e.type} {String(d.name || d.tool || d.status || "")}
      </summary>
      <pre>{JSON.stringify(d, null, 2)}</pre>
    </details>
  );
}
