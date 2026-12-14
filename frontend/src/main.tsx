import { useEffect, useState, type ReactNode } from "react";
import { QueryClientProvider } from "@tanstack/react-query";
import { createRoot } from "react-dom/client";
import { api, send, tokens, persist, useAuth, queries } from "./api";
import type { Entry, Act, View } from "./types";
import Brand from "./Brand";
import Login from "./Login";
import ProjectFiles from "./ProjectFiles";
import WorkspaceChat from "./WorkspaceChat";
import Reports from "./Reports";
import "./style.css";
import "./chat.css";

function App() {
  const [view, nav] = useState<View>("对话"),
    [user, setUser] = useState({ username: "", role: "", auto_approve: false }),
    [err, error] = useState("");
  const [spaces, setSpaces] = useState<Entry[]>([]),
    [sessions, setSessions] = useState<Entry[]>([]),
    [id, select] = useState(""),
    [creating, create] = useState(false);
  const [models, setModels] = useState<{ model_id: string; display_name: string }[]>([]);
  const [personal, setPersonal] = useState("");
  const [workspace, setWorkspace] = useState("");
  const [newProject, setNewProject] = useState(false);
  const [saving, setSaving] = useState(false);
  const [model, setModel] = useState("");
  const [sidebar, setSidebar] = useState(false);
  const [changingApproval, setChangingApproval] = useState(false);
  const [contextHost, setContextHost] = useState<HTMLDivElement | null>(null);
  const act: Act = (fn) => {
    error("");
    fn().catch((e) => error(String(e)));
  };
  async function loadSessions() {
    const list: Entry[] = [];
    for (;;) {
      const page = await api<Entry[]>(`/sessions?offset=${list.length}`);
      list.push(...page);
      if (page.length < 100) return list;
    }
  }
  async function refresh() {
    const [w, s, m] = await Promise.all([
      api<Entry[]>("/workspaces"),
      loadSessions(),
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
      const chat = route.startsWith("/chat/") && s.find(row => row.id === requested);
      select(chat ? chat.id : "");
      const projectRoute = route.startsWith("/projects/");
      setWorkspace(projectRoute ? requested : chat ? chat.workspace_id : "");
      create(projectRoute && route.endsWith("/new"));
      nav(projectRoute && !route.endsWith("/new") ? "项目" : route === "/usage" ? "用量"
        : route.startsWith("/admin/") && u.role === "ADMIN" ? "管理" : "对话");
      setUser(u);
    });
  }, []);
  useEffect(() => {
    if (!user.username) return;
    const root: Record<View, string> = {
      项目: "/projects/" + workspace,
      用量: "/usage",
      管理: "/admin/overview",
      对话: "/chat",
    };
    const target = view === "对话" && creating && workspace && workspace !== personal ? `/projects/${workspace}/new` : root[view] + (view === "对话" && id && !creating ? "/" + id : "");
    if (location.pathname !== target) history.replaceState(null, "", target);
  }, [view, id, creating, user, workspace, personal]);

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
          <p>正在加载对话…</p>
        )}
      </main>
    );
  const current = sessions.find((s) => s.id === id);
  const button = (name: View) => (
    <button key={name} className={view === name ? "selected" : "plain"} onClick={() => { nav(name); setSidebar(false); }}>
      {name}
    </button>
  );
  const project = spaces.find(w => w.id === workspace && w.id !== personal);
  function start(projectId = "") {
    select(""); setWorkspace(projectId); create(true); nav("对话"); setSidebar(false);
  }
  function openProject(projectId: string) {
    setWorkspace(projectId); select(""); create(false); nav("项目"); setSidebar(false);
  }
  function chatButton(chat: Entry) {
    return <button key={chat.id} title={chat.title} className={view === "对话" && id === chat.id ? "selected" : "plain"}
      onClick={() => { select(chat.id); setWorkspace(chat.workspace_id); create(false); nav("对话"); setSidebar(false); }}>
      {chat.title}
    </button>;
  }
  let content: ReactNode;
  if (view === "项目") content = project ? (
    <section className="project-home">
      <h1>{project.name}</h1>
      <button onClick={() => start(project.id)}>在项目中新建对话</button>
      <h2>项目对话</h2>
      <div className="sessions">{sessions.filter(s => s.workspace_id === project.id).map(chatButton)}</div>
      {!sessions.some(s => s.workspace_id === project.id) && <p className="muted">还没有对话。</p>}
      <ProjectFiles key={project.id} id={project.id} act={act} />
    </section>
  ) : <p role="alert">项目不存在或无法访问。</p>;
  else if (view === "对话" && creating && workspace && workspace !== personal && !project)
    content = <p role="alert">项目不存在或无法访问。</p>;
  else if (view !== "对话") content = <Reports key={view} admin={view === "管理"} act={act} />;
  else {
    const fresh = creating || !current;
    const room = fresh ? {
      id: "", title: project ? project.name + " / 新对话" : "新对话", workspace_id: project?.id || personal,
      name: "", status: "ACTIVE",
    } : current;
    content = <WorkspaceChat key={room.id || room.workspace_id} session={room} act={act} contextHost={contextHost}
      username={user.username} model={model || models[0]?.model_id || ""}
      onStarted={async (sid) => { await refresh(); select(sid); create(false); }}
      settings={fresh && <details className="context">
        <summary>选择模型</summary>
        <div className="room-options">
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
            onClick={() => start()}
          >
            ＋ 新对话
          </button>
        <div className="history-groups">
          <details className="history-section" open><summary>项目</summary>
          <button className="plain create-project" aria-expanded={newProject} onClick={() => setNewProject(!newProject)}>＋ 新建项目</button>
          {newProject && <form className="project-form" onSubmit={e => {
            e.preventDefault();
            if (saving) return;
            const name = String(new FormData(e.currentTarget).get("name")).trim();
            if (!name) return;
            setSaving(true);
            act(async () => {
              try {
                const created = await api<Entry>("/workspaces", send("POST", {name}));
                setSpaces(old => [...old, {...created, name}]);
                setNewProject(false); openProject(created.id);
              } finally { setSaving(false); }
            });
          }}>
            <input autoFocus required maxLength={128} name="name" aria-label="项目名称" placeholder="项目名称" />
            <button disabled={saving}>创建</button>
          </form>}
          {spaces.filter(w => w.id !== personal).map(w => (
            <div key={w.id}>
              <button className={"project-link " + (project?.id === w.id ? "selected" : "plain")} onClick={() => openProject(w.id)}>
                <span aria-hidden="true">▱</span> {w.name}
              </button>
              {project?.id === w.id && <div className="sessions project-threads">
                {sessions.filter(s => s.workspace_id === w.id).map(chatButton)}
              </div>}
            </div>
          ))}
          </details>
          <details className="history-section" open><summary>对话</summary>
          <div className="sessions">{sessions.filter(s => s.workspace_id === personal).map(chatButton)}</div>
          </details>
        </div>
        <nav className="account-nav">
          {button("用量")}
          {user.role === "ADMIN" && button("管理")}
        </nav>
        <div className="side-controls">
          <div ref={setContextHost} />
          <label className="auto-approve" title="为此账号的所有对话自动批准工具调用，包括正在等待的请求">
            <input type="checkbox" role="switch" checked={user.auto_approve} disabled={changingApproval}
              onChange={e => {
                const enabled = e.target.checked;
                setChangingApproval(true);
                act(async () => {
                  try {
                    const setting = await api<{auto_approve: boolean}>("/auth/me/auto-approve", send("PUT", {enabled}));
                    setUser(old => ({...old, ...setting}));
                  } finally { setChangingApproval(false); }
                });
              }} />
            自动审批
          </label>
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
