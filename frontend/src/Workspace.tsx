import { Button } from "./components/ui/button";
import { useState } from "react";
import { api, send } from "./api";
import type { Entry, Act } from "./types";
export default function Workspace({
  spaces,
  refresh,
  act,
}: {
  spaces: Entry[];
  refresh: () => Promise<void>;
  act: Act;
}) {
  const [id, select] = useState(""),
    [files, choose] = useState<File[]>([]),
    [paths, setPaths] = useState<string[]>([]),
    [msg, setMsg] = useState("");
  return (
    <section>
      <h1>工作区</h1>
      <form
        className="panel row"
        onSubmit={(e) => {
          e.preventDefault();
          const name = String(new FormData(e.currentTarget).get("name"));
          act(async () => {
            const w = await api<Entry>("/workspaces", send("POST", { name }));
            await refresh();
            select(w.id);
          });
        }}
      >
        <input name="name" placeholder="工作区名称" required />
        <Button>创建工作区</Button>
      </form>
      <form
        className="panel"
        onSubmit={(e) => {
          e.preventDefault();
          act(async () => {
            const form = new FormData();
            files.forEach((f) => form.append("files", f));
            form.append("paths", JSON.stringify(paths));
            const s = await api<Entry>(`/workspaces/${id}/snapshots`, { method: "POST", body: form });
            setMsg("已保存快照 " + s.id.slice(0, 8));
          });
        }}
      >
        <h2>上传代码快照</h2>
        <label>
          工作区
          <select value={id} required onChange={(e) => select(e.target.value)}>
            <option value="">选择工作区</option>
            {spaces.map((w) => (
              <option key={w.id} value={w.id}>
                {w.name}
              </option>
            ))}
          </select>
        </label>
        <label>
          代码文件
          <input
            type="file"
            multiple
            required
            onChange={(e) => {
              const fs = Array.from(e.target.files || []);
              choose(fs);
              setPaths(fs.map((f) => f.name));
              setMsg("");
            }}
          />
        </label>
        {files.map((f, i) => (
          <label key={i}>
            {f.name} 的仓库相对路径
            <input
              value={paths[i]}
              required
              onChange={(e) => setPaths(paths.map((p, j) => (i === j ? e.target.value : p)))}
            />
          </label>
        ))}
        <Button disabled={!files.length}>保存快照</Button>
        {msg && <p role="status">{msg}</p>}
      </form>
    </section>
  );
}
