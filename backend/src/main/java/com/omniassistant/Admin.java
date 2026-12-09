package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.security.Principal;
import java.util.Map;
import org.springframework.web.bind.annotation.*;

@RestController
@RequestMapping("/api/v1")
class Admin {

    final Db db;
    final Runs runs;
    final Realtime realtime;

    Admin(Realtime realtime, Db db, Runs runs) {
        this.realtime = realtime;
        this.db = db;
        this.runs = runs;
    }

    @GetMapping("/usage/summary")
    Object usage(Principal p) {
        return db.rows(
            """
            select (finished_at at time zone 'UTC')::date as day,count(*) as runs,sum(input_tokens) as input_tokens,
            sum(output_tokens) as output_tokens,sum(cache_hit_tokens) as cache_hit_tokens,
            sum(cache_hit_tokens)::numeric/nullif(sum(input_tokens) filter(where cache_hit_tokens is not null),0) as cache_hit_rate,
            count(*) filter(where input_tokens is null or output_tokens is null) as unknown_runs,
            sum((input_tokens*(config_snapshot->>'input_price_per_m')::numeric+output_tokens*(config_snapshot->>'output_price_per_m')::numeric)/1000000) as estimated_cost
            from runs where user_id=? and finished_at is not null group by 1 order by 1 desc
            """,
            p.getName()
        );
    }

    @GetMapping("/admin/overview")
    Object overview() {
        var data = db.one(
            """
            select (select count(*) from users) users,(select count(*) from sessions) sessions,count(*) runs,
            count(*) filter(where finished_at is null) active_runs, avg(steps) filter(where finished_at is not null) average_steps,
            avg((status='completed')::int) filter(where finished_at is not null) success_rate from runs
            """
        );
        data.put("online_workers", realtime.online());
        return data;
    }

    @GetMapping("/admin/users")
    Object users(@RequestParam(defaultValue = "0") int offset) {
        return db.rows(
            "select id,username,role,status,daily_token_limit from users order by created_at limit 100 offset ?",
            Math.max(0, offset)
        );
    }

    @PatchMapping("/admin/users/{id}")
    void user(@PathVariable String id, @RequestBody JsonNode b) {
        String status = b.path("status").asText(null),
            role = b.path("role").asText(null);
        if (
            (status != null && !java.util.Set.of("ACTIVE", "DISABLED").contains(status)) ||
            (role != null && !java.util.Set.of("USER", "ADMIN").contains(role))
        ) throw Db.bad("Invalid account settings");
        if (
            b.hasNonNull("daily_token_limit") &&
            (!b.get("daily_token_limit").isIntegralNumber() || b.get("daily_token_limit").asLong() < 0)
        ) throw Db.bad("Invalid quota");
        if (
            db.sql.update(
                "update users set token_version=token_version+case when (?='DISABLED' or (coalesce(?,role)<>role)) then 1 else 0 end,role=coalesce(?,role),status=coalesce(?,status),daily_token_limit=case when ? then ?::bigint else daily_token_limit end where id=?",
                status,
                role,
                role,
                status,
                b.has("daily_token_limit"),
                b.path("daily_token_limit").asText(null),
                id
            ) ==
            0
        ) throw Db.missing();
    }

    @GetMapping("/admin/runs")
    Object runs(@RequestParam(defaultValue = "0") int offset) {
        return db.rows(
            "select id,user_id,session_id,status,stop_reason,created_at from runs order by created_at desc limit 100 offset ?",
            Math.max(0, offset)
        );
    }

    @GetMapping("/admin/runs/{id}")
    Object audit(@PathVariable String id, @RequestParam(defaultValue = "0") int offset) {
        var summary = db.one(
            "select id,user_id,session_id,status,created_at,finished_at,stop_reason from runs where id=?",
            id
        );
        return Map.of(
            "run",
            summary,
            "approvals",
            db.rows(
                "select id,tool_name,preview,status,decided_by,decided_at from tool_approvals where run_id=? order by created_at",
                id
            ),
            "events",
            db.rows(
                "select seq,kind,payload from run_events where run_id=? order by seq limit 250 offset ?",
                id,
                Math.max(0, offset)
            )
        );
    }

    @PostMapping("/admin/runs/{id}/cancel")
    void cancel(@PathVariable String id, Principal p) {
        runs.cancel(id, p.getName(), true);
    }

    @GetMapping("/admin/models")
    Object models() {
        return db.rows("select * from model_configs order by model_id");
    }

    @PutMapping("/admin/models/{id}")
    void model(@PathVariable String id, @RequestBody JsonNode b) {
        int limit = b.path("default_limit").asInt();
        var in = b.path("input_price_per_m");
        var out = b.path("output_price_per_m");
        if (
            limit <= 0 ||
            !in.isNumber() ||
            !out.isNumber() ||
            in.decimalValue().signum() < 0 ||
            out.decimalValue().signum() < 0 ||
            !b.path("enabled").isBoolean()
        ) throw Db.bad("Invalid model settings");
        if (
            db.sql.update(
                "update model_configs set default_limit=?,input_price_per_m=?,output_price_per_m=?,enabled=? where model_id=?",
                limit,
                in.decimalValue(),
                out.decimalValue(),
                b.path("enabled").asBoolean(),
                id
            ) ==
            0
        ) throw Db.missing();
    }
}
