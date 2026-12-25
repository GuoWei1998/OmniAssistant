package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.security.Principal;
import java.util.*;
import org.springframework.http.*;
import org.springframework.transaction.annotation.Transactional;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.servlet.mvc.method.annotation.SseEmitter;

@RestController
@RequestMapping("/api/v1")
class WorkApi {

    final Db db;
    final Runs runs;
    final Realtime realtime;
    final ModelCatalog catalog;
    final Plans plans;

    WorkApi(ModelCatalog catalog, Realtime realtime, Db db, Runs runs, Plans plans) {
        this.catalog = catalog;
        this.realtime = realtime;
        this.db = db;
        this.runs = runs;
        this.plans = plans;
    }

    @Transactional
    @PostMapping("/sessions")
    public Object create(Principal p, @RequestBody JsonNode b) {
        String workspace = Db.text(b, "workspace_id", 36),
            model = b.path("model_id").asText("deepseek-flash");
        db.one(
            "select id from workspaces where id=? and user_id=? and not archived for share",
            workspace,
            p.getName()
        );
        db.one("select model_id from model_configs where enabled and model_id=?", model);
        String id = Db.id();
        db.sql.update(
            "insert into sessions(id,user_id,workspace_id,title,model_id) values(?,?,?,?,?)",
            id,
            p.getName(),
            workspace,
            b.path("title").asText("新会话"),
            model
        );
        return Map.of("id", id);
    }

    @Transactional
    @PostMapping("/sessions/start")
    public Object start(Principal p, @RequestHeader("Idempotency-Key") String key, @RequestBody JsonNode b) {
        String workspace = Db.text(b, "workspace_id", 36);
        String task = Db.text(b, "task", 64000).strip();
        String model = Db.text(b, "model_id", 64);
        String id = UUID.nameUUIDFromBytes((p.getName() + "/" + key)
            .getBytes(java.nio.charset.StandardCharsets.UTF_8)).toString();
        db.one("select id from workspaces where id=? and user_id=? and not archived for share", workspace, p.getName());
        db.one("select model_id from model_configs where model_id=? and enabled", model);
        String title = task.substring(0, task.offsetByCodePoints(0, Math.min(40, task.codePointCount(0, task.length()))));
        db.sql.update("insert into sessions(id,user_id,workspace_id,title,model_id) values(?,?,?,?,?) on conflict(id) do nothing",
            id, p.getName(), workspace, title, model);
        db.one("select id from sessions where id=? and user_id=? and workspace_id=? and model_id=?", id, p.getName(), workspace, model);
        return Map.of("session_id", id, "run", runs.submit(p.getName(), id, "task", key, b));
    }

    @GetMapping("/models")
    Object models() {
        return catalog.selectList(
            new com.baomidou.mybatisplus.core.conditions.query.QueryWrapper<ModelCatalog.Model>()
                .eq("enabled", true)
                .orderByAsc("model_id")
        );
    }

    @GetMapping("/sessions")
    Object list(
        Principal p,
        @RequestParam(defaultValue = "0") int offset,
        @RequestParam(defaultValue = "") String q,
        @RequestParam(defaultValue = "") String workspace
    ) {
        return db.rows(
            "select * from sessions where user_id=? and status='ACTIVE' and lower(title) like lower(?) and (?='' or workspace_id=?) order by updated_at desc limit 100 offset ?",
            p.getName(),
            "%" + q + "%",
            workspace,
            workspace,
            Math.max(0, offset)
        );
    }

    @GetMapping("/sessions/{id}")
    Object details(Principal p, @PathVariable String id, @RequestParam(defaultValue = "0") int offset) {
        var s = db.one("""
            select s.*, ws.manifest as current_files from sessions s
            left join workspace_snapshots ws on ws.id=s.current_snapshot_id where s.id=? and s.user_id=?
            """, id, p.getName());
        var result = new LinkedHashMap<String,Object>(Map.of(
            "session",
            s,
            "messages",
            db.rows(
                """
                select e.* from run_events e join runs r on r.id=e.run_id where r.session_id=?
                order by r.created_at,r.id,e.seq limit 250 offset ?
                """,
                id,
                Math.max(0, offset)
            )
        ));
        result.put("plan",plans.view(s));
        return result;
    }

    @Transactional
    @DeleteMapping("/sessions/{id}")
    public void archive(Principal p, @PathVariable String id) {
        db.one("select id from sessions where id=? and user_id=? for update", id, p.getName());
        if (
            !db
                .rows(
                    "select id from runs where session_id=? and status in ('queued','running','waiting_approval')",
                    id
                )
                .isEmpty()
        ) throw Db.conflict("Active run");
        db.sql.update("update sessions set status='ARCHIVED' where id=?", id);
    }

    @PatchMapping("/sessions/{id}")
    void rename(Principal p, @PathVariable String id, @RequestBody JsonNode b) {
        if (
            db.sql.update(
                "update sessions set title=? where id=? and user_id=?",
                Db.text(b, "title", 200),
                id,
                p.getName()
            ) ==
            0
        ) throw Db.missing();
    }

    @PostMapping("/sessions/{id}/{action:runs|compact}")
    @ResponseStatus(HttpStatus.ACCEPTED)
    Object submit(
        Principal p,
        @PathVariable String id,
        @PathVariable String action,
        @RequestHeader("Idempotency-Key") String key,
        @RequestBody JsonNode b
    ) {
        return runs.submit(p.getName(), id, action.equals("runs") ? "task" : "compact", key, b);
    }

    @PostMapping("/sessions/{id}/plans/{plan}/{version}/confirm")
    @ResponseStatus(HttpStatus.ACCEPTED)
    Object confirmPlan(Principal p,@PathVariable String id,@PathVariable String plan,
                       @PathVariable int version,@RequestHeader("Idempotency-Key") String key) {
        var result = runs.confirmPlan(p.getName(),id,plan,version,key);
        if (result instanceof Plans.Conflict conflict)
            return ResponseEntity.status(409).body(new ApiResponses.Body("409",conflict.message(),null));
        return result;
    }

    @PostMapping("/sessions/{id}/plans/{plan}/{version}/reject")
    Object rejectPlan(Principal p,@PathVariable String id,@PathVariable String plan,@PathVariable int version) {
        return runs.rejectPlan(p.getName(),id,plan,version);
    }

    @GetMapping("/sessions/{id}/runs")
    Object history(Principal p, @PathVariable String id) {
        db.one("select id from sessions where id=? and user_id=?", id, p.getName());
        return db.rows(
            "select id,status,kind,mode,created_at,artifact_manifest from runs where session_id=? order by created_at desc",
            id
        );
    }

    @GetMapping("/runs/{id}")
    Object run(Principal p, @PathVariable String id) {
        var run = db.one(
            """
            select id,session_id,kind,mode,status,stop_reason,steps,input_tokens,output_tokens,cache_hit_tokens,final_text,error_message,artifact_manifest,confirmed_plan,cancel_requested_at,config_snapshot
            from runs where id=? and user_id=?
            """,
            id,
            p.getName()
        );
        run.put("configuration",((com.fasterxml.jackson.databind.JsonNode)run.remove("config_snapshot")).path("runtime_config"));
        run.put(
            "approvals",
            db.rows(
                "select id,tool_name,preview,status,expires_at from tool_approvals where run_id=? order by created_at",
                id
            )
        );
        return run;
    }

    @PostMapping("/runs/{id}/cancel")
    void cancel(Principal p, @PathVariable String id) {
        runs.cancel(id, p.getName(), false);
    }

    @PostMapping("/runs/{id}/approvals/{approval}")
    Object decide(
        Principal p,
        @PathVariable String id,
        @PathVariable String approval,
        @RequestBody JsonNode b
    ) {
        if (!b.path("approved").isBoolean()) throw Db.bad("Expected approved boolean");
        String desired = b.path("approved").asBoolean() ? "approved" : "denied";
        String actual = runs.decision(id, approval, p.getName(), desired);
        if (!desired.equals(actual)) throw Db.conflict("Decision expired");
        return Map.of("status", actual);
    }

    @GetMapping(path = "/runs/{id}/events", produces = MediaType.TEXT_EVENT_STREAM_VALUE)
    SseEmitter events(
        Principal p,
        @PathVariable String id,
        @RequestHeader(value = "Last-Event-ID", defaultValue = "0") long cursor
    ) {
        db.one("select id from runs where id=? and user_id=?", id, p.getName());
        SseEmitter stream = new SseEmitter(60000L);
        Thread.startVirtualThread(() -> {
            long seq = cursor;
            try {
                for (int poll = 0; poll < 110; poll++) {
                    var events = realtime.after(id, seq);
                    for (var e : events) {
                        seq = ((Number) e.get("seq")).longValue();
                        stream.send(
                            SseEmitter.event()
                                .id(Long.toString(seq))
                                .data(
                                    Map.of(
                                        "version",
                                        1,
                                        "run_id",
                                        id,
                                        "seq",
                                        seq,
                                        "type",
                                        e.get("kind"),
                                        "data",
                                        e.get("payload")
                                    )
                                )
                        );
                        if ("run.finished".equals(e.get("kind"))) {
                            stream.complete();
                            return;
                        }
                    }
                    if (
                        events.isEmpty() &&
                        !Runs.active(db.one("select status from runs where id=?", id).get("status")) &&
                        db
                            .rows("select seq from run_events where run_id=? and seq>? limit 1", id, seq)
                            .isEmpty()
                    ) {
                        stream.complete();
                        return;
                    }
                    if (events.isEmpty() && poll % 20 == 0) stream.send(
                        SseEmitter.event().comment("heartbeat")
                    );
                    if (events.size() < 128) Thread.sleep(500);
                }
                stream.complete();
            } catch (Exception e) {
                stream.completeWithError(e);
            }
        });
        return stream;
    }
}
