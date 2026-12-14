import { useState } from "react";
import type { Entry } from "./types";

export default function ContextMeter({ snapshot, disabled, compact }: {
  snapshot: Entry["context_snapshot"]; disabled: boolean; compact: () => void;
}) {
  const [open, setOpen] = useState(false);
  const available = snapshot && snapshot.hard > 0 && Number.isFinite(snapshot.total);
  const percent = available ? Math.round(100 * snapshot.total / snapshot.hard) : 0;
  const usage = available ? `已用 ${percent}%` : "暂无用量";
  return <div className="context-meter"
    onMouseEnter={() => setOpen(true)} onMouseLeave={e => {
      if (!e.currentTarget.contains(document.activeElement)) setOpen(false);
    }}
    onBlur={e => { if (!e.currentTarget.contains(e.relatedTarget)) setOpen(false); }}
    onKeyDown={e => { if (e.key === "Escape") {
      e.currentTarget.querySelector("button")?.focus(); setOpen(false);
    } }}>
    <button className="plain meter-trigger" aria-label={`上下文用量，${usage}`} aria-expanded={open}
      onFocus={() => setOpen(true)} onClick={() => setOpen(true)}>
      <span className="meter-ring" style={{backgroundImage: `conic-gradient(#475e89 ${Math.min(100, percent)}%, #d7dce3 0)`}} />
    </button>
    {open && <div className="meter-panel">
      <strong>上下文用量</strong>
      {available ? <>
        <p>最近一次任务结束时，预计{usage} · {snapshot.total.toLocaleString()} / {snapshot.hard.toLocaleString()} tokens</p>
        <p>系统 {snapshot.system} · 项目指令 {snapshot.instructions} · 工具 {snapshot.tools} · 摘要 {snapshot.summary} · 历史 {snapshot.history}</p>
        <p>缓存命中率 {snapshot.cache_hit_rate == null ? "暂无数据" : (100 * snapshot.cache_hit_rate).toFixed(1) + "%"}</p>
        <button disabled={disabled} onClick={compact}>压缩上下文</button>
      </> : <p>暂无用量，任务完成后更新。</p>}
    </div>}
  </div>;
}
