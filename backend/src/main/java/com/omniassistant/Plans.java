package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.util.*;
import org.springframework.stereotype.Component;

/** Web owns authenticated decisions; Runtime retains private dependency validation. */
@Component
class Plans {
    record Conflict(String message) {}
    final Db db;
    final RunConfiguration configuration;

    Plans(Db db, RunConfiguration configuration) {
        this.db = db;
        this.configuration = configuration;
    }

    Map<String, Object> latest(String session) {
        var rows = db.rows("""
            select p.*, r.snapshot_id, r.input_base_snapshot_id, r.config_snapshot
            from session_plans p join runs r on r.id=p.source_run_id
            where p.session_id=? order by p.created_at desc,p.version desc limit 1
            """, session);
        return rows.isEmpty() ? null : rows.getFirst();
    }

    Map<String, Object> view(Map<String, Object> session) {
        var plan = latest((String)session.get("id"));
        if (plan == null) return null;
        if ("pending".equals(plan.get("status"))) {
            String reason = null;
            if (!Objects.equals(plan.get("input_base_snapshot_id"), session.get("current_snapshot_id")))
                reason = "input_snapshot_changed";
            else {
                var models = db.rows("select * from model_configs where model_id=? and enabled", session.get("model_id"));
                if (models.isEmpty()) reason = "model_unavailable";
                else {
                    var current = db.parse(db.encode(configuration.capture(models.getFirst())));
                    if (!current.path("runtime_config").path("values").equals(
                        ((JsonNode)plan.get("config_snapshot")).path("runtime_config").path("values")))
                        reason = "configuration_changed";
                }
            }
            if (reason != null) {
                db.sql.update("""
                    update session_plans set status='invalidated',reason=?
                    where session_id=? and plan_id=? and version=? and status='pending' and execution_run_id is null
                    """,reason,session.get("id"),plan.get("plan_id"),plan.get("version"));
                plan.put("status", "invalidated");
                plan.put("reason", reason);
            }
        }
        // Explicit allowlist: never expose Runtime dependency evidence or connection settings.
        var visible = new LinkedHashMap<String, Object>();
        for (String key : List.of("plan_id", "version", "text", "status", "reason", "source_run_id",
                                   "execution_run_id", "created_at")) visible.put(key, plan.get(key));
        visible.put("configuration", ((JsonNode)plan.get("config_snapshot")).path("runtime_config"));
        return visible;
    }

    void invalidateUnused(String session, String reason) {
        db.sql.update("""
            update session_plans set status='invalidated',reason=?
            where session_id=? and execution_run_id is null and status in ('pending','approved')
            """, reason, session);
    }

    void complete(Map<String, Object> run, JsonNode receipt, String status) {
        String session = (String)run.get("session_id");
        JsonNode reference = (JsonNode)run.get("confirmed_plan");
        if (reference != null && !reference.isNull()) {
            String state = "completed".equals(status) ? "approved" : "invalidated";
            String reason = "completed".equals(status) ? null : "execution_" + status;
            var projection = receipt.path("plan");
            if ("invalidated".equals(projection.path("status").asText())) {
                state = "invalidated";
                reason = projection.path("reason").asText("plan_stale");
            }
            db.sql.update("""
                update session_plans set status=?,reason=?
                where session_id=? and plan_id=? and version=? and execution_run_id=?
                """, state, reason, session, reference.path("plan_id").asText(),
                reference.path("version").asInt(), run.get("id"));
        }
        if (!"plan".equals(run.get("mode")) || !"completed".equals(status)) return;
        var plan = receipt.path("plan");
        if (!plan.isObject() || !Set.of("pending","invalidated").contains(plan.path("status").asText()) ||
            plan.path("version").asInt() <= 0) throw Db.bad("Invalid plan result");
        String id = Db.text(plan,"plan_id",128), text = Db.text(plan,"text",131072);
        var previous = latest(session);
        if (previous != null && id.equals(previous.get("plan_id")) &&
            plan.path("version").asInt() <= ((Number)previous.get("version")).intValue())
            throw Db.conflict("Plan version did not advance");
        invalidateUnused(session, "superseded");
        db.sql.update("""
            insert into session_plans(session_id,plan_id,version,source_run_id,text,status,reason)
            values(?,?,?,?,?,?,?)
            """, session,id,plan.path("version").asInt(),run.get("id"),text,
            plan.path("status").asText(),plan.path("reason").asText(null));
    }
}
