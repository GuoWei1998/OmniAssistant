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
import "./chat.css";

function App() {
  const [view, nav] = useState<View>("对话"),
    [user, setUser] = useState({ username: "", role: "" }),
    [err, error] = useState("");
  const [spaces, setSpaces] = useState<Entry[]>([]),
    [sessions, setSessions] = useState<Entry[]>([]),
    [id, select] = useState(""),
    [creating, create] = useState(false);
  const [models, setModels] = useState<{ model_id: string; display_name: string }[]>([]);
  const [personal, setPersonal] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [model, setModel] = useState("");
  const [sidebar, setSidebar] = useState(false);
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
      const home = await api<Entry>("/workspaces/default", send("POST", {}));
      setPersonal(home.id);
      const s = await refresh();
      const requested = route.split("/")[2];
      select(s.find((row) => row.id === requested)?.id || "");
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
    <button key={name} className={view === name ? "selected" : "plain"} onClick={() => { nav(name); setSidebar(false); }}>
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
  else {
    const fresh = creating || !current;
    const room = fresh ? {
      id: "", title: "新对话", workspace_id: workspace || personal,
      name: "", status: "ACTIVE",
    } : current;
    content = <WorkspaceChat key={room.id || room.workspace_id} session={room} act={act}
      username={user.username} model={model || models[0]?.model_id || ""}
      onStarted={async (sid) => { await refresh(); select(sid); create(false); }}
      settings={fresh && <details className="context">
        <summary>工作区与模型</summary>
        <div className="room-options"><label>工作区<select value={room.workspace_id} onChange={e => setWorkspace(e.target.value)}>
          {spaces.map(w => <option key={w.id} value={w.id}>{w.name}</option>)}
        </select></label>
        <label>模型<select value={model || models[0]?.model_id} onChange={e => setModel(e.target.value)}>
          {models.map(m => <option key={m.model_id} value={m.model_id}>{m.display_name}</option>)}
        </select></label></div>
      </details>} />;
  }
  return (
    <div className="shell">
      <button className="mobile-nav" aria-expanded={sidebar} onClick={() => setSidebar(!sidebar)}>会话菜单</button>
      {sidebar && <button aria-label="关闭会话菜单" className="drawer-shade" onClick={() => setSidebar(false)} />}
      <aside className={sidebar ? "expanded" : ""}>
        <Brand />
          <button
            className="new-chat"
            aria-label="新建会话"
            onClick={() => {
              setSidebar(false);
              create(true);
              nav("对话");
            }}
          >
            ＋ 新对话
          </button>
        <nav>
          {(["对话", "工作区", "用量"] as View[]).map(button)}
          {user.role === "ADMIN" && button("管理")}
        </nav>
        <div className="sidehead">
          <small>会话历史</small>
        </div>
        <div className="sessions">
          {sessions.map((s) => (
            <button
              className={id === s.id && !creating ? "selected" : "plain"}
              key={s.id}
              onClick={() => {
                setSidebar(false);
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
          <span className="profile"><b aria-hidden="true">{user.username.slice(0, 1).toUpperCase()}</b><span title={user.username}>{user.username}</span></span>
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
