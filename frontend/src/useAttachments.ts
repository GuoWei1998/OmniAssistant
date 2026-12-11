import { createUuid } from "./uuid";
import { useEffect, useRef, useState } from "react";
import { api } from "./api";

type Attachment = { key: string; name: string; file?: File; snapshot?: string; error?: string };

export function useAttachments(workspace: string, draftKey: string) {
  const storageKey = draftKey + ".attachments";
  const [items, render] = useState<Attachment[]>(() => JSON.parse(sessionStorage.getItem(storageKey) || "[]"));
  const current = useRef(items);
  const mounted = useRef(true);
  useEffect(() => {
    mounted.current = true;
    return () => { mounted.current = false; };
  }, []);
  function update(next: Attachment[]) {
    current.current = next;
    if (!mounted.current) return;
    render(next);
    const uploaded = next.filter(a => a.snapshot).map(({ key, name, snapshot }) => ({ key, name, snapshot }));
    if (uploaded.length) sessionStorage.setItem(storageKey, JSON.stringify(uploaded));
    else sessionStorage.removeItem(storageKey);
  }
  async function upload(item: Attachment) {
    if (!item.file) return;
    function patch(changes: Partial<Attachment>) {
      update(current.current.map(a => a.key === item.key ? { ...a, ...changes } : a));
    }
    patch({ error: undefined });
    try {
      const data = new FormData();
      data.append("paths", JSON.stringify([item.name]));
      data.append("files", item.file);
      const result = await api<{ id: string }>(`/workspaces/${workspace}/snapshots`, { method: "POST", body: data });
      patch({ snapshot: result.id });
    } catch (e) {
      patch({ error: String(e) });
    }
  }
  function add(files: File[]) {
    for (const file of files) {
      if (current.current.some(a => a.name === file.name)) throw Error("已有同名附件：" + file.name);
      if (current.current.length >= 64) throw Error("每次最多添加 64 个文件");
      const item = { key: createUuid(), name: file.name, file };
      update([...current.current, item]);
      void upload(item);
    }
  }
  return { items, add, retry: upload, remove: (key: string) => update(current.current.filter(a => a.key !== key)),
    clear: () => update([]) };
}
