package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.nio.charset.StandardCharsets;
import java.security.MessageDigest;
import java.util.*;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.web.bind.annotation.*;

@io.swagger.v3.oas.annotations.Hidden
@RestController
@RequestMapping("/internal")
class WorkerApi {

    final Runs runs;
    final Db db;
    final byte[] token;
    final Realtime realtime;

    WorkerApi(Runs runs, Realtime realtime, Db db, @Value("${omni.worker-token}") String token) {
        if (token.length() < 32) throw new IllegalArgumentException("Worker token requires 32 characters");
        this.runs = runs;
        this.realtime = realtime;
        this.db = db;
        this.token = token.getBytes(StandardCharsets.UTF_8);
    }

    void verify(String auth) {
        if (!MessageDigest.isEqual(token, auth.getBytes(StandardCharsets.UTF_8))) throw Auth.unauthorized();
    }

    @PostMapping("/runs/{id}/claim")
    Object claim(
        @RequestHeader("X-Worker-Token") String auth,
        @PathVariable String id,
        @RequestBody JsonNode b
    ) {
        verify(auth);
        return runs.claim(id, Db.text(b, "attempt_id", 36), Db.text(b, "worker_id", 64));
    }

    @PostMapping("/runs/{id}/control")
    Object control(
        @RequestHeader("X-Worker-Token") String auth,
        @PathVariable String id,
        @RequestBody JsonNode b
    ) {
        verify(auth);
        return runs.control(id, Db.text(b, "attempt_id", 36), b.path("sandbox_id").asText(null));
    }

    @GetMapping("/runs/{id}/approvals/{a}")
    Object decision(
        @RequestHeader("X-Worker-Token") String auth,
        @PathVariable String id,
        @PathVariable String a,
        @RequestParam String attempt
    ) {
        verify(auth);
        var r = db.one("select * from runs where id=?", id);
        if (!runs.authorized(r, attempt)) return Map.of("status", "cancelled");
        if (
            db.rows("select id from tool_approvals where id=? and run_id=?", a, id).isEmpty()
        ) return Map.of("status", "pending");
        return Map.of("status", runs.decision(id, a, null, null));
    }

    @PostMapping("/heartbeat")
    void heartbeat(@RequestHeader("X-Worker-Token") String auth, @RequestBody JsonNode body) {
        verify(auth);
        realtime.heartbeat(Db.text(body, "worker", 64));
    }

    @GetMapping("/expired")
    Object expired(@RequestHeader("X-Worker-Token") String auth) {
        verify(auth);
        return db.rows(
            "select id,attempt_id,sandbox_id from runs where status in ('running','waiting_approval') and lease_until<now() order by lease_until limit 50"
        );
    }
}
