import { Button } from "./components/ui/button";
import { useState, useEffect, useRef } from "react";
import Markdown from "react-markdown";
import { api, send, request, follow, type PublicEvent } from "./api";
import { active, label, type Row, type Run, type Act, type Entry } from "./types";
export default function WorkspaceChat({ session, act }: { session: Entry; act: Act }) {
  const [shots, setShots] = useState<Entry[]>([]),
    [snapshot, select] = useState(""),
    [task, input] = useState(""),
    [exports, setExports] = useState("");
  const [events, setEvents] = useState<PublicEvent[]>([]),
    [run, setRun] = useState<Run | null>(null),
    [info, setInfo] = useState(session);
  const [revision, bump] = useState(0),
    [busy, setBusy] = useState(false),
    [err, error] = useState("");
  const pending = useRef<{ body: string; key: string } | null>(null);
  useEffect(() => {
    api<Entry[]>(`/workspaces/${session.workspace_id}/snapshots`)
      .then((x) => {
        setShots(x);
        select(x[0]?.id || "");
      })
      .catch((e) => error(String(e)));
  }, [session]);
  useEffect(() => {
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
      const list = await api<Entry[]>(`/sessions/${session.id}/runs`, { signal });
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
    setBusy(true);
    try {
      const data = compact
        ? { focus: task, snapshot_id: snapshot }
        : {
            task,
            snapshot_id: snapshot,
            export_paths: exports
              .split("\n")
              .map((p) => p.trim())
              .filter(Boolean),
          };
      const body = JSON.stringify(data);
      if (pending.current?.body !== body) pending.current = { body, key: crypto.randomUUID() };
      await api(
        `/sessions/${session.id}/${compact ? "compact" : "runs"}`,
        send("POST", data, { "Idempotency-Key": pending.current.key }),
      );
      pending.current = null;
      input("");
      bump((v) => v + 1);
    } finally {
      setBusy(false);
    }
  }
  const working = !!run && active(run.status);
  return (
    <section className="chat">
      <header>
        <div>
          <small>会话</small>
          <h1>{session.title}</h1>
        </div>
        <span className="status">{run ? label[run.status] : "就绪"}</span>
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
        </details>
      )}
      <div className="timeline">
        {!events.length && <p className="empty">选择代码快照，输入本次任务。</p>}
        {events.map((e) => (
          <Event key={e.run_id + e.seq} e={e} />
        ))}
      </div>
      {run?.error_message && <p role="alert">{run.error_message}</p>}
      {run?.approvals
        .filter((a) => a.status === "pending")
        .map((a) => (
          <article className="approval" key={a.id}>
            <h3>工具审批 · {a.tool_name}</h3>
            <pre>{a.preview}</pre>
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
      {run?.artifact_manifest?.map((a) => (
        <Button
          variant="ghost"
          key={a.id}
          onClick={() =>
            act(async () => {
              const r = await request(`/runs/${run.id}/artifacts/${a.id}`);
              const url = URL.createObjectURL(await r.blob());
              const link = document.createElement("a");
              link.href = url;
              link.download = a.path.split("/").pop()!;
              link.click();
              setTimeout(() => URL.revokeObjectURL(url), 1000);
            })
          }
        >
          ↓ 下载 {a.path}
        </Button>
      ))}
      {err && <p role="alert">{err}</p>}
      <div className="composer">
        <textarea
          value={task}
          onChange={(e) => input(e.target.value)}
          placeholder="描述要完成的任务…"
          aria-label="任务"
        />
        <details>
          <summary>快照与导出文件</summary>
          <label>
            输入快照
            <select value={snapshot} onChange={(e) => select(e.target.value)}>
              {shots.map((s) => (
                <option key={s.id} value={s.id}>
                  {s.id}
                </option>
              ))}
            </select>
          </label>
          <label>
            导出相对路径，每行一个
            <textarea value={exports} onChange={(e) => setExports(e.target.value)} />
          </label>
        </details>
        <div className="row">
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
                disabled={!snapshot || !task.trim() || busy}
                onClick={() => act(() => submit(false))}
              >
                提交任务 ↑
              </Button>
              <Button
                variant="secondary"
                disabled={busy || !events.length}
                onClick={() => act(() => submit(true))}
              >
                压缩上下文
              </Button>
            </>
          )}
        </div>
      </div>
    </section>
  );
}
function Event({ e }: { e: PublicEvent }) {
  const d = e.data;
  if (e.type === "user.message" || e.type === "run.finished")
    return (
      <article className="message">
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
        {e.type} {String(d.name || d.tool || d.status || "")}
      </summary>
      <pre>{JSON.stringify(d, null, 2)}</pre>
    </details>
  );
}
