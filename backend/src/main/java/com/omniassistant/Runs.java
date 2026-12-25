package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.sql.Timestamp;
import java.time.Instant;
import java.util.*;
import org.springframework.stereotype.Service;
import org.springframework.transaction.annotation.Transactional;

@Service
class Runs {

    final Db db;
    final FileVersions versions;
    final Realtime realtime;
    final RunConfiguration configuration;
    final Plans plans;

    @org.springframework.beans.factory.annotation.Value("${omni.lease-seconds:60}")
    int leaseSeconds;

    Runs(Db db, Realtime realtime, FileVersions versions, RunConfiguration configuration, Plans plans) {
        this.db = db;
        this.versions = versions;
        this.realtime = realtime;
        this.configuration = configuration;
        this.plans = plans;
    }

    static boolean active(Object status) {
        return Set.of("queued", "running", "waiting_approval").contains(status);
    }

    Map<String, Object> lock(String id) {
        return db.one("select * from runs where id=? for update", id);
    }

    void owner(Map<String, Object> r, String user) {
        if (!user.equals(r.get("user_id"))) throw Db.missing();
    }

    void event(String run, String source, String kind, Object payload) {
        var added = db.rows(
            """
            insert into run_events(run_id,seq,source_id,kind,payload)
            select ?,coalesce(max(seq),0)+1,?,?,?::jsonb from run_events where run_id=?
            on conflict(run_id,source_id) do nothing returning seq
            """,
            run,
            source,
            kind,
            db.encode(payload),
            run
        );
        if (!added.isEmpty()) realtime.committed(
            run,
            ((Number) added.getFirst().get("seq")).longValue(),
            kind,
            payload
        );
    }

    static String digest(String data) {
        try {
            return HexFormat.of().formatHex(
                java.security.MessageDigest.getInstance("SHA-256").digest(
                    data.getBytes(java.nio.charset.StandardCharsets.UTF_8)
                )
            );
        } catch (java.security.NoSuchAlgorithmException e) {
            throw new IllegalStateException(e);
        }
    }

    @Transactional
    public Object submit(String user, String session, String kind, String key, JsonNode body) {
        if (body.has("confirmed_plan")) throw Db.bad("Use the plan confirmation endpoint");
        return submit(user,session,kind,key,body,null);
    }

    private Object submit(String user, String session, String kind, String key, JsonNode body, JsonNode confirmed) {
        if (key.isBlank() || key.length() > 128) throw Db.bad("Invalid Idempotency-Key");
        var s = db.one("select * from sessions where id=? and user_id=? for update", session, user);
        String task = kind.equals("task") ? Db.text(body, "task", 64000) : body.path("focus").asText("");
        String snapshot = body.path("snapshot_id").asText("");
        String mode = kind.equals("compact") ? "execute" : body.path("mode").asText("execute");
        if (body.has("mode") && !body.get("mode").isTextual()) throw Db.bad("Invalid mode");
        if (!Set.of("execute","plan").contains(mode)) throw Db.bad("Invalid mode");
        List<String> paths = new ArrayList<>();
        var exports = body.get("export_paths");
        if (exports != null && !exports.isArray()) throw Db.bad("Invalid export_paths");
        if (exports != null) exports.forEach(n -> paths.add(n.asText()));
        FilesApi.paths(paths);
        var identity = new ArrayList<Object>(List.of(kind, task, snapshot, paths));
        if (!mode.equals("execute")) identity.add(mode);
        if (confirmed != null) identity.add(confirmed);
        String fingerprint = digest(db.encode(identity));
        var previous = db.rows(
            "select id,request_hash from runs where session_id=? and request_key=?",
            session,
            key
        );
        if (!previous.isEmpty()) {
            if (!fingerprint.equals(previous.getFirst().get("request_hash"))) throw Db.conflict(
                "Idempotency key already used"
            );
            return Map.of("run_id", previous.getFirst().get("id"));
        }
        if (
            !s.get("status").equals("ACTIVE") ||
            !db
                .rows(
                    "select id from runs where session_id=? and status in ('queued','running','waiting_approval')",
                    session
                )
                .isEmpty()
        ) throw Db.conflict("Session unavailable");
        var latest = plans.latest(session);
        if (confirmed == null && kind.equals("task") && mode.equals("execute") && latest != null &&
            (latest.get("execution_run_id")==null || "invalidated".equals(latest.get("status"))))
            throw Db.conflict("Confirm the exact plan version, generate a new plan, or start a new conversation");
        Object inherited=s.get("current_snapshot_id");
        if (mode.equals("plan") && latest!=null &&
            Objects.equals(latest.get("input_base_snapshot_id"),s.get("current_snapshot_id")))
            inherited=latest.get("snapshot_id");
        // Confirmation reuses the exact immutable planning input, not a newly merged copy.
        snapshot = versions.input((String)s.get("workspace_id"),
            confirmed == null ? Objects.toString(inherited, "") : "", snapshot);
        var config = configuration.capture(db.one(
            "select * from model_configs where model_id=? and enabled", s.get("model_id")
        ));
        var quota = db.one(
            """
            select daily_token_limit, (select coalesce(sum(coalesce(input_tokens,0)::bigint+coalesce(output_tokens,0)),0)
            from runs where user_id=? and finished_at>=date_trunc('day',now(),'UTC')) as used from users where id=?
            """,
            user,
            user
        );
        if (
            quota.get("daily_token_limit") instanceof Number limit &&
            ((Number) quota.get("used")).longValue() >= limit.longValue()
        ) throw new org.springframework.web.server.ResponseStatusException(
            org.springframework.http.HttpStatus.TOO_MANY_REQUESTS,
            "Quota exhausted"
        );
        String id = Db.id();
        db.sql.update(
            """
            insert into runs(id,user_id,session_id,kind,task,status,request_key,request_hash,model_id,config_snapshot,snapshot_id,export_paths,mode,confirmed_plan,input_base_snapshot_id)
            values(?,?,?,?,?,'queued',?,?,?,?::jsonb,nullif(?,''),?::jsonb,?,?::jsonb,?)
            """,
            id,
            user,
            session,
            kind,
            task,
            key,
            fingerprint,
            s.get("model_id"),
            db.encode(config),
            snapshot,
            db.encode(paths),mode, confirmed == null ? null : db.encode(confirmed),s.get("current_snapshot_id")
        );
        if (mode.equals("plan") || kind.equals("compact")) plans.invalidateUnused(session,"context_changed");
        db.sql.update(
            "insert into outbox(id,run_id,topic,payload) values(?,?,'agent.run.dispatch',?::jsonb)",
            Db.id(),
            id,
            db.encode(Map.of("version", 1, "run_id", id))
        );
        event(
            id,
            "submission",
            kind.equals("task") ? "user.message" : "compact.requested",
            Map.of("text", task,"mode",mode)
        );
        return Map.of("run_id", id);
    }

    @Transactional
    public Object confirmPlan(String user, String session, String planId, int version, String key) {
        var s = db.one("select * from sessions where id=? and user_id=? for update",session,user);
        var ref = db.parse(db.encode(Map.of("plan_id",planId,"version",version)));
        var repeated = db.rows("select id,confirmed_plan from runs where session_id=? and request_key=?",session,key);
        if (!repeated.isEmpty()) {
            if (!ref.equals(repeated.getFirst().get("confirmed_plan"))) throw Db.conflict("Idempotency key already used");
            return Map.of("run_id",repeated.getFirst().get("id"));
        }
        var plan = plans.latest(session);
        if (plan == null || !planId.equals(plan.get("plan_id")) || version!=((Number)plan.get("version")).intValue())
            throw Db.conflict("Review the latest plan version");
        var visible = plans.view(s);
        if ("pending".equals(plan.get("status")) && "invalidated".equals(visible.get("status")))
            return new Plans.Conflict("Plan inputs or configuration changed; generate a new plan");
        if (!"pending".equals(visible.get("status")) || plan.get("execution_run_id")!=null)
            throw Db.conflict("Plan is no longer pending; generate a new plan");
        var body = db.parse(db.encode(Map.of("task","确认计划 v" + version + " 并执行",
            "mode","execute","snapshot_id",Objects.toString(plan.get("snapshot_id"),""))));
        var result = (Map<?,?>)submit(user,session,"task",key,body,ref);
        db.sql.update("update session_plans set status='approved',execution_run_id=? where session_id=? and plan_id=? and version=?",
            result.get("run_id"),session,planId,version);
        return result;
    }

    @Transactional
    public Object rejectPlan(String user,String session,String planId,int version) {
        db.one("select id from sessions where id=? and user_id=? for update",session,user);
        var plan=plans.latest(session);
        if (plan==null || !planId.equals(plan.get("plan_id")) || version!=((Number)plan.get("version")).intValue())
            throw Db.conflict("Review the latest plan version");
        if ("rejected".equals(plan.get("status"))) return Map.of("status","rejected");
        if (!"pending".equals(plan.get("status")) || plan.get("execution_run_id")!=null)
            throw Db.conflict("Plan is no longer pending");
        db.sql.update("update session_plans set status='rejected',reason='user_rejected' where session_id=? and plan_id=? and version=?",
            session,planId,version);
        return Map.of("status","rejected");
    }

    @Transactional
    public Object claim(String id, String attempt, String worker) {
        var r = lock(id);
        if ("queued".equals(r.get("status"))) {
            db.sql.update(
                "update runs set status='running',attempt_id=?,worker_id=?,lease_until=now()+(? * interval '1 second'),started_at=now() where id=?",
                attempt,
                worker,
                leaseSeconds,
                id
            );
            event(id, "started", "run.started", Map.of());
        } else if (!authorized(r, attempt)) return Map.of("granted", false, "status", r.get("status"));
        var snap = r.get("snapshot_id") == null
            ? List.of()
            : db
                  .one("select manifest from workspace_snapshots where id=?", r.get("snapshot_id"))
                  .get("manifest");
        var claim = new LinkedHashMap<String,Object>(Map.of(
            "granted",
            true,
            "run_id",
            id,
            "session_id",
            r.get("session_id"),
            "kind",
            r.get("kind"),
            "task",
            r.get("task"),
            "snapshot_id",
            Objects.toString(r.get("snapshot_id"), ""),
            "manifest",
            snap,
            "config",
            r.get("config_snapshot"),
            "exports",
            r.get("export_paths")
        ));
        claim.put("user_id",r.get("user_id"));
        claim.put("mode",r.get("mode"));
        claim.put("confirmed_plan",r.get("confirmed_plan"));
        var latestPlan=plans.latest((String)r.get("session_id"));
        if (latestPlan!=null) {
            var decision=new LinkedHashMap<String,Object>();
            for (String field:List.of("plan_id","version","status","reason")) decision.put(field,latestPlan.get(field));
            claim.put("plan_decision",decision);
        }
        return claim;
    }

    boolean authorized(Map<String, Object> r, String attempt) {
        return (
            active(r.get("status")) &&
            attempt.equals(r.get("attempt_id")) &&
            r.get("cancel_requested_at") == null &&
            ((Timestamp) r.get("lease_until")).toInstant().isAfter(Instant.now())
        );
    }

    @Transactional
    public Object control(String id, String attempt, String sandbox) {
        var r = lock(id);
        boolean allowed = authorized(r, attempt);
        if (allowed) db.sql.update(
            "update runs set lease_until=now()+(? * interval '1 second'),sandbox_id=coalesce(?,sandbox_id) where id=?",
            leaseSeconds,
            sandbox,
            id
        );
        return Map.of("allowed", allowed, "cancelled", r.get("cancel_requested_at") != null);
    }

    @Transactional
    public void cancel(String id, String user, boolean admin) {
        var r = lock(id);
        if (!admin) owner(r, user);
        if (!active(r.get("status"))) return;
        db.sql.update(
            "update runs set cancel_requested_at=coalesce(cancel_requested_at,now()) where id=?",
            id
        );
        event(id, "cancel", "run.cancel_requested", Map.of("decided_by", user));
        closeApprovals(id);
        db.sql.update("update session_plans set status='invalidated',reason='execution_cancelled' where execution_run_id=?",id);
        if ("queued".equals(r.get("status"))) {
            db.sql.update("update runs set status='cancelled',finished_at=now() where id=?", id);
            event(id, "finish", "run.finished", Map.of("status", "cancelled"));
        }
    }

    void closeApprovals(String id) {
        var closed = db.rows(
            """
            update tool_approvals
            set status=case when expires_at<=now() then 'timeout' else 'cancelled' end,
                decided_at=now()
            where run_id=? and status='pending'
            returning id,status
            """, id
        );
        for (var row : closed) {
            event(id, "decision:" + row.get("id"), "approval.resolved", Map.of("approval_id", row.get("id"), "status", row.get("status")));
        }
    }

    @Transactional
    public void requested(JsonNode b) {
        String id = b.path("run_id").asText(),
            approval = b.path("approval_id").asText();
        var r = lock(id);
        if (!authorized(r, b.path("attempt_id").asText())) return;
        int added = db.sql.update(
            """
            insert into tool_approvals(id,run_id,step_no,call_id,tool_name,preview,expires_at)
            values(?,?,?,?,?,?,to_timestamp(?)) on conflict do nothing
            """,
            approval,
            id,
            b.path("step").asInt(),
            Db.text(b, "call_id", 512),
            Db.text(b, "tool", 64),
            b.path("preview").asText(),
            b.path("deadline").asLong()
        );
        if (added == 0) return;
        db.sql.update("update runs set status='waiting_approval' where id=?", id);
        event(
            id,
            "approval:" + approval,
            "approval.requested",
            Map.of(
                "approval_id",
                approval,
                "tool",
                b.path("tool").asText(),
                "preview",
                b.path("preview").asText()
            )
        );
        decision(id, approval, null, null);
    }

    @Transactional
    public String decision(String run, String approval, String user, String desired) {
        var r = lock(run);
        if (user != null) owner(r, user);
        var a = db.one("select * from tool_approvals where id=? and run_id=?", approval, run);
        String state = (String) a.get("status");
        if (state.equals("pending")) {
            if (!((Timestamp) a.get("expires_at")).toInstant().isAfter(Instant.now())) desired = "timeout";
            boolean automatic = false;
            if (desired == null && Boolean.TRUE.equals(db.one(
                "select auto_approve from users where id=?", r.get("user_id")
            ).get("auto_approve"))) {
                automatic = true;
                user = (String) r.get("user_id");
                desired = "approved";
            }
            if (desired != null) {
                state = desired;
                db.sql.update(
                    "update tool_approvals set status=?,decided_by=?,decided_at=now() where id=?",
                    state,
                    user,
                    approval
                );
                db.sql.update(
                    "update runs set status='running' where id=? and status='waiting_approval'",
                    run
                );
                event(
                    run,
                    "decision:" + approval,
                    "approval.resolved",
                    Map.of("approval_id", approval, "status", state, "automatic", automatic)
                );
            }
        } else if (desired != null && !desired.equals(state)) throw Db.conflict(
            "Approval already resolved"
        );
        return state;
    }

    @Transactional
    public void accept(JsonNode b, boolean result) {
        String run = Db.text(b, "run_id", 36);
        var r = lock(run);
        if (
            !active(r.get("status")) || !Objects.equals(r.get("attempt_id"), b.path("attempt_id").asText())
        ) return;
        if (result) db.sql.update("update runs set pending_result=?::jsonb where id=?", db.encode(b), run);
        else {
            long n = b.path("number").asLong();
            long count = workerCount(run);
            if (n > count + 1) throw new IllegalStateException("Await earlier event");
            if (n == count + 1) event(run, "worker:" + n, Db.text(b, "type", 64), b.path("data"));
        }
        JsonNode receipt = result ? b : (JsonNode) r.get("pending_result");
        if (receipt == null || workerCount(run) < receipt.path("last_number").asLong()) return;
        String status = receipt.path("status").asText();
        if (
            !Set.of("completed", "failed", "limited", "interrupted", "cancelled").contains(status)
        ) throw Db.bad("Unknown result");
        if (r.get("cancel_requested_at") != null && !status.equals("interrupted")) status = "cancelled";
        String errorMessage = receipt.path("error").asText("");
        if (status.equals("completed") && r.get("mode").equals("execute") && r.get("kind").equals("task") && db.rows(
            "select id from tool_approvals where run_id=? and status <> 'approved' limit 1", run).isEmpty()) {
            var session = db.one("select workspace_id from sessions where id=? for update", r.get("session_id"));
            try {
                String version = versions.result((String)session.get("workspace_id"), Objects.toString(r.get("snapshot_id"), ""), run, receipt);
                db.sql.update("update sessions set current_snapshot_id=nullif(?,'') where id=?", version, r.get("session_id"));
                db.sql.update("update runs set result_snapshot_id=nullif(?,'') where id=?", version, run);
            } catch (org.springframework.web.server.ResponseStatusException invalid) {
                status = "failed";
                errorMessage = invalid.getReason();
            }
        }
        var u = receipt.path("usage");
        db.sql.update(
            """
            update runs set status=?,stop_reason=?,steps=?,input_tokens=?,output_tokens=?,cache_hit_tokens=?,final_text=?,error_message=?,
            artifact_manifest=?::jsonb,pending_result=null,finished_at=now() where id=?
            """,
            status,
            receipt.path("stop_reason").asText(),
            receipt.path("steps").asInt(),
            counter(u, "input"),
            counter(u, "output"),
            counter(u, "cache_hit"),
            receipt.path("final_text").asText(""),
            errorMessage,
            db.encode(receipt.path("artifacts")),
            run
        );
        db.sql.update(
            "update sessions set context_snapshot=?::jsonb,updated_at=now() where id=?",
            db.encode(receipt.path("context_report")),
            r.get("session_id")
        );
        closeApprovals(run);
        plans.complete(r,receipt,status);
        event(
            run,
            "finish",
            "run.finished",
            Map.of("status", status, "text", receipt.path("final_text").asText(""))
        );
    }

    long workerCount(String run) {
        return db.sql.queryForObject(
            "select count(*) from run_events where run_id=? and source_id like 'worker:%'",
            Long.class,
            run
        );
    }

    Integer counter(JsonNode u, String key) {
        return u.path(key).isNumber() ? u.path(key).asInt() : null;
    }
}
