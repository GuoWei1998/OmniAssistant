import { create } from "zustand";
import { QueryClient } from "@tanstack/react-query";
export const queries = new QueryClient({ defaultOptions: { queries: { retry: 1 } } });
type Tokens = { access_token: string; refresh_token: string };
const key = "omni.auth";
export const useAuth = create<{ value: Tokens | null }>(() => ({
  value: JSON.parse(sessionStorage.getItem(key) || "null"),
}));
let renewal: Promise<boolean> | undefined;
export function tokens(): Tokens | null {
  return useAuth.getState().value;
}
export function persist(value: Tokens | null) {
  if (!value) queries.clear();
  useAuth.setState({ value });
  if (value) sessionStorage.setItem(key, JSON.stringify(value));
  else sessionStorage.removeItem(key);
}
export async function request(path: string, init: RequestInit = {}, retry = true): Promise<Response> {
  const headers = new Headers(init.headers),
    auth = tokens();
  const publicAuth = path === "/auth/login" || path === "/auth/register" || path === "/auth/refresh";
  if (auth && !publicAuth) headers.set("Authorization", "Bearer " + auth.access_token);
  if (typeof init.body === "string") headers.set("Content-Type", "application/json");
  const response = await fetch("/api/v1" + path, { ...init, headers });
  if (response.status === 401 && retry && auth && !publicAuth) {
    renewal ??= fetch("/api/v1/auth/refresh", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ refresh_token: auth.refresh_token }),
    })
      .then(async (r) => {
        if (!r.ok) {
          persist(null);

          return false;
        }
        persist((await r.json()).data);
        return true;
      })
      .finally(() => {
        renewal = undefined;
      });
    if (await renewal) return request(path, init, false);
  }
  if (!response.ok) {
    const detail = await response.json().catch(() => ({}));
    if (path === "/auth/login" && response.status === 401)
      throw Error("用户名或密码不正确，或账号不可用。请核对用户名的大小写及首尾空格。");
    throw Error(detail.message || `请求失败 (${response.status})`);
  }
  return response;
}
export async function api<T>(path: string, init: RequestInit = {}): Promise<T> {
  const r = await request(path, init);
  const text = await r.text();
  return text ? JSON.parse(text).data : (undefined as T);
}
export const send = (method: string, b: unknown = {}, headers: Record<string, string> = {}) => ({
  method,
  body: JSON.stringify(b),
  headers,
});
export type PublicEvent = { run_id: string; seq: number; type: string; data: Record<string, unknown> };
export async function follow(
  id: string,
  seq: number,
  signal: AbortSignal,
  apply: (event: PublicEvent) => void,
) {
  const r = await request(`/runs/${id}/events`, { headers: { "Last-Event-ID": String(seq) }, signal });
  const reader = r.body!.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const part = await reader.read();
      if (part.done) break;
      buffer += part.value;
      let boundary;
      while ((boundary = /\r?\n\r?\n/.exec(buffer))) {
        const frame = buffer.slice(0, boundary.index);
        buffer = buffer.slice(boundary.index + boundary[0].length);
        const line = frame.split(/\r?\n/).find((l) => l.startsWith("data:"));
        if (!line) continue;
        const e: PublicEvent = JSON.parse(line.slice(5));
        if (e.seq <= seq) continue;
        if (e.seq !== seq + 1) throw Error("事件序号不连续");
        apply(e);
        seq = e.seq;
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
  }
}
