import { Button } from "./components/ui/button";
import { useState, type FormEvent } from "react";
import { api, send, persist } from "./api";
import Brand from "./Brand";
export default function Login() {
  const [register, setRegister] = useState(false),
    [err, error] = useState(""),
    [busy, setBusy] = useState(false);
  async function submit(e: FormEvent<HTMLFormElement>) {
    e.preventDefault();
    const b = Object.fromEntries(new FormData(e.currentTarget));
    error("");
    setBusy(true);
    try {
      if (register) {
        await api("/auth/register", send("POST", b));
        setRegister(false);
      }
      persist(await api("/auth/login", send("POST", b)));
    } catch (e) {
      error(e instanceof Error ? e.message : String(e));
    } finally {
      setBusy(false);
    }
  }
  return (
    <main className="login">
      <form onSubmit={submit}>
        <Brand />
        <h1>{register ? "创建账号" : "登录工作台"}</h1>
        <label>
          用户名
          <input name="username" required autoComplete="username" />
        </label>
        <label>
          密码
          <input
            type="password"
            name="password"
            autoComplete={register ? "new-password" : "current-password"}
            required
            minLength={register ? 10 : 1}
          />
        </label>
        {err && <p role="alert">{err}</p>}
        <Button disabled={busy}>{register ? "注册并登录" : "登录"}</Button>
        <Button type="button" variant="ghost" onClick={() => setRegister(!register)}>
          {register ? "已有账号，去登录" : "创建账号"}
        </Button>
      </form>
    </main>
  );
}
