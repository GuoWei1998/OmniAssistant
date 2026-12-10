import { useState } from "react";
import { Button } from "./components/ui/button";
import { request } from "./api";
import type { Act } from "./types";

export function ApprovalPreview({ tool, preview }: { tool: string; preview: string }) {
  return <pre className="approval-preview">{preview.split("\n").map((line, i) => {
    const color = tool === "write_file" && (line.startsWith("+") ? "added" : line.startsWith("-") ? "removed" : "");
    const text = line.replace(/^Target: /, "文件：").replace(/^cwd: /, "工作目录：")
      .replace(/^argv: /, "命令参数：").replace(/^Environment: /, "执行环境：");
    return <span key={i} className={color || undefined}>{text}{"\n"}</span>;
  })}</pre>;
}

export function ArtifactCard({ runId, file, act }: {
  runId: string; file: {id:string; path:string}; act: Act;
}) {
  const [text, show] = useState<string | null>(null);
  const url = `/runs/${runId}/artifacts/${file.id}`;
  async function preview() {
    if (text !== null) { show(null); return; }
    const response = await request(url);
    const reader = response.body!.getReader();
    const limit = 65536;
    const bytes = new Uint8Array(limit);
    let size = 0, truncated = false;
    try {
      while (true) {
        const {value, done} = await reader.read();
        if (done) break;
        const part = value.subarray(0, limit - size);
        bytes.set(part, size);
        size += part.length;
        if (part.length < value.length) { truncated = true; break; }
      }
    } finally { await reader.cancel(); }
    try {
      const content = new TextDecoder("utf-8", {fatal:true}).decode(bytes.subarray(0, size), {stream:truncated});
      show(content.includes("\0") ? "二进制文件，请下载查看。" : content + (truncated ? "\n…仅预览前 64 KiB" : ""));
    } catch { show("无法按 UTF-8 文本预览，请下载查看。"); }
  }
  return <div>
    <Button variant="ghost" onClick={() => act(preview)}>{text === null ? "预览" : "收起预览"} {file.path}</Button>
    <Button variant="secondary" onClick={() => act(async () => {
      const response = await request(url);
      const href = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = href;
      link.download = file.path.split("/").pop()!;
      link.click();
      setTimeout(() => URL.revokeObjectURL(href), 1000);
    })}>下载 {file.path}</Button>
    {text !== null && <pre>{text || "空文件"}</pre>}
  </div>;
}
