import { useEffect, useState, type ReactNode } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { api, send, tokens, persist, useAuth, queries } from "./api";
import type { Entry, Act, View } from "./types";
import Brand from "./Brand";
import Login from "./Login";
import Workspace from "./Workspace";
import WorkspaceChat from "./WorkspaceChat";
import Reports from "./Reports";
import "./style.css";

function App() {
  const [view, nav] = useState<View>("对话"),
    [user, setUser] = useState({ username: "", role: "" }),
    [err, error] = useState("");
  const [spaces, setSpaces] = useState<Entry[]>([]),
    [sessions, setSessions] = useState<Entry[]>([]),
    [id, select] = useState(""),
    [creating, create] = useState(false);
  const [models, setModels] = useState<{ model_id: string; display_name: string }[]>([]);
  const act: Act = (fn) => {
    error("");
    fn().catch((e) => error(String(e)));
  };
  async function refresh() {
    const [w, s, m] = await Promise.all([
      api<Entry[]>("/workspaces"),
      api<Entry[]>("/sessions"),
      api<typeof models>("/models"),
    ]);
    setSpaces(w);
    setSessions(s);
    setModels(m);
    return s;
  }
  useEffect(() => {
    act(async () => {
      const route = location.pathname;
      const u = await api<typeof user>("/auth/me");
      const s = await refresh();
      const requested = route.split("/")[2];
      select(s.find((row) => row.id === requested)?.id || s[0]?.id || "");
      nav(
        route === "/workspaces"
          ? "工作区"
          : route === "/usage"
            ? "用量"
            : route.startsWith("/admin/") && u.role === "ADMIN"
              ? "管理"
              : "对话",
      );
      setUser(u);
    });
  }, []);
  useEffect(() => {
    if (!user.username) return;
    const root: Record<View, string> = {
      工作区: "/workspaces",
      用量: "/usage",
      管理: "/admin/overview",
      对话: "/chat",
    };
    const target = root[view] + (view === "对话" && id && !creating ? "/" + id : "");
    if (location.pathname !== target) history.replaceState(null, "", target);
  }, [view, id, creating, user]);

  if (!user.username)
    return (
      <main aria-busy={!err}>
        <Brand />
        {err ? (
          <>
            <p role="alert">{err}</p>
            <button onClick={() => location.reload()}>重新加载</button>
          </>
        ) : (
          <p>正在加载工作区…</p>
        )}
      </main>
    );
  const current = sessions.find((s) => s.id === id);
  const button = (name: View) => (
    <button key={name} className={view === name ? "selected" : "plain"} onClick={() => nav(name)}>
      {name}
    </button>
  );
  let content: ReactNode;
  if (view === "工作区")
    content = (
      <Workspace
        spaces={spaces}
        refresh={async () => {
          await refresh();
        }}
        act={act}
      />
    );
  else if (view !== "对话") content = <Reports key={view} admin={view === "管理"} act={act} />;
  else if (creating || !current)
    content = (
      <section>
        <h1>新建会话</h1>
        {spaces.length ? (
          <form
            className="panel"
            onSubmit={(e) => {
              e.preventDefault();
              const b = Object.fromEntries(new FormData(e.currentTarget));
              act(async () => {
                const s = await api<Entry>("/sessions", send("POST", b));
                await refresh();
                select(s.id);
                create(false);
              });
            }}
          >
            <label>
              会话名称
              <input name="title" required maxLength={200} defaultValue="新会话" />
            </label>
            <label>
              工作区
              <select name="workspace_id">
                {spaces.map((w) => (
                  <option key={w.id} value={w.id}>
                    {w.name}
                  </option>
                ))}
              </select>
            </label>
            <label>
              模型
              <select name="model_id">
                {models.map((m) => (
                  <option key={m.model_id} value={m.model_id}>
                    {m.display_name}
                  </option>
                ))}
              </select>
            </label>
            <button>创建会话</button>
          </form>
        ) : (
          <button onClick={() => nav("工作区")}>创建第一个工作区</button>
        )}
      </section>
    );
  else content = <WorkspaceChat key={id} session={current} act={act} />;
  return (
    <div className="shell">
      <aside>
        <Brand />
        <nav>
          {(["对话", "工作区", "用量"] as View[]).map(button)}
          {user.role === "ADMIN" && button("管理")}
        </nav>
        <div className="sidehead">
          <small>会话历史</small>
          <button
            className="plain"
            aria-label="新建会话"
            onClick={() => {
              create(true);
              nav("对话");
            }}
          >
            ＋
          </button>
        </div>
        <div className="sessions">
          {sessions.map((s) => (
            <button
              className={id === s.id && !creating ? "selected" : "plain"}
              key={s.id}
              onClick={() => {
                select(s.id);
                create(false);
                nav("对话");
              }}
            >
              {s.title}
            </button>
          ))}
        </div>
        <footer>
          {user.username}
          <button
            className="plain"
            onClick={() =>
              act(async () => {
                await api("/auth/logout", send("POST", { refresh_token: tokens()?.refresh_token }));
                persist(null);

                create(false);
                nav("对话");
              })
            }
          >
            退出
          </button>
        </footer>
      </aside>
      <main>
        {err && <p role="alert">{err}</p>}
        {content}
      </main>
    </div>
  );
}
function Workbench() {
  const signed = useAuth((s) => Boolean(s.value));
  return signed ? <App /> : <Login />;
}
createRoot(document.getElementById("root")!).render(
  <QueryClientProvider client={queries}>
    <Workbench />
  </QueryClientProvider>,
);
