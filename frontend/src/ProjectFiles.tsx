import { Button } from "./components/ui/button";
import { useState } from "react";
import { api, send } from "./api";
import type { Entry, Act } from "./types";
export default function ProjectFiles({ id, act }: { id: string; act: Act }) {
  const [files, choose] = useState<File[]>([]),
    [paths, setPaths] = useState<string[]>([]),
    [msg, setMsg] = useState("");
  return (
    <details className="project-files"><summary>上传项目快照</summary>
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
    </details>
  );
}
