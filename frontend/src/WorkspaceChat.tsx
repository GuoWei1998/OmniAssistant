import { createUuid } from "./uuid";
import { Button } from "./components/ui/button";
import { useState, useEffect, useRef, useLayoutEffect, type ReactNode } from "react";
import { useAttachments } from "./useAttachments";
import { ArtifactCard, ApprovalPreview } from "./RunFiles";
import Markdown from "react-markdown";
import { api, send, follow, type PublicEvent } from "./api";
import { active, label, type Row, type Run, type Act, type Entry } from "./types";
type Snapshot = { id: string; manifest: { path: string }[] };
type RunSummary = Pick<Run, "id" | "artifact_manifest">;

export default function WorkspaceChat({ session, act, username, model, settings, onStarted }: {
  session: Entry; act: Act; username: string; model: string; settings: ReactNode;
  onStarted: (id: string) => Promise<void>;
}) {
  const draftKey = JSON.stringify(["omni.draft", username, session.id || session.workspace_id]);
  const attachments = useAttachments(session.workspace_id, draftKey);
  const sending = useRef(false);
  const editor = useRef<HTMLTextAreaElement>(null);
  const picker = useRef<HTMLInputElement>(null);


  const [shots, setShots] = useState<Snapshot[]>([]),
    [snapshot, select] = useState(() => sessionStorage.getItem(draftKey + ".snapshot") || ""),
    [task, input] = useState(() => sessionStorage.getItem(draftKey) || ""),
    [exports, setExports] = useState(() => sessionStorage.getItem(draftKey + ".exports") || "");
  const [events, setEvents] = useState<PublicEvent[]>([]),
    [run, setRun] = useState<Run | null>(null),
    [info, setInfo] = useState(session);
  const [revision, bump] = useState(0),
    [busy, setBusy] = useState(false),
    [err, error] = useState("");
  const [runs, setRuns] = useState<RunSummary[]>([]);

  useEffect(() => {
    let current = true;
    api<Snapshot[]>(`/workspaces/${session.workspace_id}/snapshots`)
      .then((x) => {
        if (!current) return;
        setShots(x);

      })
      .catch((e) => error(String(e)));
    return () => { current = false; };
  }, [session.workspace_id, revision]);
  useEffect(() => {
    sessionStorage.setItem(draftKey + ".snapshot", snapshot);
    sessionStorage.setItem(draftKey + ".exports", exports);
  }, [draftKey, snapshot, exports]);
  useLayoutEffect(() => {
    if (editor.current) { editor.current.style.height = "auto"; editor.current.style.height = Math.min(editor.current.scrollHeight, 200) + "px"; }
  }, [task]);
  useEffect(() => {
    if (!session.id) return;
    const controller = new AbortController(),
      signal = controller.signal;
    async function load() {
      const history: PublicEvent[] = [];
      let offset = 0;
      while (true) {
        const page = await api<{ session: Entry; messages: Row[] }>(
          `/sessions/${session.id}?offset=${offset}`,
          { signal },
        );
        setInfo(page.session);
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
        return;
      }
      const id = list[0].id;
      let seq = Math.max(0, ...history.filter((e) => e.run_id === id).map((e) => e.seq));
      while (!signal.aborted) {
        const detail = await api<Run>(`/runs/${id}`, { signal });
        setRun(detail);
        if (!active(detail.status) && history.some((e) => e.run_id === id && e.type === "run.finished"))
          return;
        let finished = false;
        await follow(id, seq, signal, (e) => {
          seq = e.seq;
          setEvents((old) => [...old, e]);
          finished ||= e.type === "run.finished";
          if (e.type.startsWith("approval.") || e.type === "run.started")
            api<Run>(`/runs/${id}`, { signal })
              .then(setRun)
              .catch(() => {});
        }).catch((e) => {
          if (signal.aborted) throw e;
        });
        if (finished) {
          bump((v) => v + 1);
          return;
        }
        await new Promise((resolve) => setTimeout(resolve, 500));
      }
    }
    load().catch((e) => {
      if (!signal.aborted) error(String(e));
    });
    return () => controller.abort();
  }, [session.id, revision]);
  async function submit(compact: boolean) {
    if (sending.current || attachments.items.some(a => !a.snapshot)) return;
    sending.current = true;
    setBusy(true);
    try {
      const sources = [snapshot, ...attachments.items.map(a => a.snapshot!)].filter(Boolean);
      let inputId = sources[0] || "";
      if (sources.length > 1 && !compact) {
        const signature = JSON.stringify(sources);
        let merged = JSON.parse(sessionStorage.getItem(draftKey + ".merged") || "null");
        if (merged?.sources !== signature) {
          const combined = await api<Snapshot>(`/workspaces/${session.workspace_id}/snapshots/merge`, send("POST", sources));
          merged = { sources: signature, id: combined.id };
          sessionStorage.setItem(draftKey + ".merged", JSON.stringify(merged));
        }
        inputId = merged.id;
      }
      const data = compact
        ? { focus: task, snapshot_id: snapshot }
        : {
            task,
            snapshot_id: inputId,
            ...(!session.id && {workspace_id: session.workspace_id, model_id: model}),
            export_paths: exports
              .split("\n")
              .map((p) => p.trim())
              .filter(Boolean),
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
      if (result.session_id) await onStarted(result.session_id);
      else if (result.run_id) setRun({
        id: result.run_id, status: "queued", final_text: "", error_message: "", approvals: [],
      });
      sessionStorage.removeItem(draftKey);

      if (!compact) attachments.clear();
      sessionStorage.removeItem(draftKey + ".pending");
      sessionStorage.removeItem(draftKey + ".merged");
      sessionStorage.removeItem(draftKey + ".exports");
      sessionStorage.removeItem(draftKey + ".snapshot");
      setExports("");
      select("");
      input("");
      bump((v) => v + 1);
    } finally {
      sending.current = false;
      setBusy(false);
    }
  }
  const working = !!run && active(run.status);
  const conversations = new Map<string, PublicEvent[]>();
  for (const event of events) {
    const group = conversations.get(event.run_id);
    if (group) group.push(event);
    else conversations.set(event.run_id, [event]);
  }
  const artifactsByRun = new Map(runs.map((r) => [r.id, r.artifact_manifest]));
  const exportPaths = exports.split("\n").map((path) => path.trim()).filter(Boolean);
  const selectedFiles = shots.find((s) => s.id === snapshot)?.manifest || [];
  const existingPaths = new Set([...(info.current_files || []), ...selectedFiles].map(f => f.path));
  const files = Array.from(new Set([...existingPaths, ...attachments.items.map(a => a.name)]));
  const blocked = busy || working || !task.trim() || attachments.items.some(a => !a.snapshot) || (!session.id && !model);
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
        {run && <span className="status">{label[run.status]}</span>}
      </header>
      {info.context_snapshot && (
        <details className="context">
          <summary>
            上下文 {info.context_snapshot.total} / {info.context_snapshot.hard} tokens
          </summary>
          <progress value={info.context_snapshot.total} max={Math.max(1, info.context_snapshot.hard)} />
          <p>
            系统 {info.context_snapshot.system} · 项目指令 {info.context_snapshot.instructions} · 工具{" "}
            {info.context_snapshot.tools} · 摘要 {info.context_snapshot.summary} · 历史{" "}
            {info.context_snapshot.history}
          </p>
          <p>
            缓存命中率{" "}
            {info.context_snapshot.cache_hit_rate == null
              ? "暂无数据"
              : (100 * info.context_snapshot.cache_hit_rate).toFixed(1) + "%"}
          </p>
          <Button
            variant="secondary"
            disabled={working || busy || !events.length}
            onClick={() => act(() => submit(true))}
          >
            压缩上下文
          </Button>
        </details>
      )}
      <div className="timeline">
        {!events.length && <h2 className="empty">有什么可以帮你？</h2>}
        {Array.from(conversations, ([runId, group]) => {
          const activity = group.filter((e) => !["user.message", "run.finished"].includes(e.type) && !e.type.startsWith("step."));
          const decisions = new Map(group.filter(e => e.type === "approval.resolved")
            .map(e => [e.data.approval_id, String(e.data.status)]));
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
        <details className="file-options">
          <summary>文件选项</summary>
          <div className="file-popover">
          <p className="muted">{exportPaths.length ? `另有 ${exportPaths.length} 个指定导出路径` : "已修改的输入文件会自动导出；新文件可指定导出路径。"}</p>
        {!!info.current_files?.length && <details><summary>会话文件 · {info.current_files.length}</summary><ul>{info.current_files.map(f => <li key={f.path}>{f.path}</li>)}</ul></details>}

          <label>
            输入快照
            <select value={snapshot} onChange={(e) => select(e.target.value)}>
              <option value="">{info.current_files?.length ? "沿用会话文件" : "空工作目录"}</option>
              {shots.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.manifest.map((f) => f.path).slice(0, 2).join("、")} · {s.id.slice(0, 8)}
                </option>
              ))}
            </select>
          </label>
          {files.length > 0 && <fieldset className="export-files">
            <legend>即使内容未变也导出</legend>
            {files.map(path => <label key={path}>
              <input type="checkbox" checked={exportPaths.includes(path)}
                onChange={(e) => setExports((e.target.checked ? [...exportPaths, path] : exportPaths.filter((p) => p !== path)).join("\n"))} />
              {path}
            </label>)}
          </fieldset>}
          <label>
            导出相对路径，每行一个
            <textarea value={exports} onChange={(e) => setExports(e.target.value)} />
          </label>
          </div>
        </details>
          {working ? (
            <Button
              onClick={() =>
                act(async () => {
                  await api(`/runs/${run.id}/cancel`, send("POST"));
                  bump((v) => v + 1);
                })
              }
            >
              停止任务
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
