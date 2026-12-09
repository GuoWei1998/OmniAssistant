package com.omniassistant;

import java.time.Duration;
import java.util.*;
import org.slf4j.LoggerFactory;
import org.springframework.data.domain.Range;
import org.springframework.data.redis.connection.Limit;
import org.springframework.data.redis.connection.stream.*;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.TransactionSynchronization;
import org.springframework.transaction.support.TransactionSynchronizationManager;

/** Optimistic live cache. PG remains authoritative if a notification is missed. */
@Component
class Realtime {

    final StringRedisTemplate redis;
    final Db db;

    Realtime(StringRedisTemplate redis, Db db) {
        this.redis = redis;
        this.db = db;
    }

    void committed(String run, long seq, String type, Object data) {
        String payload = db.encode(data);
        TransactionSynchronizationManager.registerSynchronization(
            new TransactionSynchronization() {
                @Override
                public void afterCommit() {
                    try {
                        String key = "run:events:" + run;
                        redis
                            .opsForStream()
                            .add(
                                StreamRecords.mapBacked(Map.of("type", type, "data", payload))
                                    .withStreamKey(key)
                                    .withId(RecordId.of(seq + "-0"))
                            );
                        redis.expire(key, Duration.ofHours(24));
                        if (
                            type.startsWith("approval.") || type.equals("run.cancel_requested")
                        ) redis.convertAndSend("run:ctrl:" + run, type);
                    } catch (RuntimeException e) {
                        LoggerFactory.getLogger(Realtime.class).debug("Redis cache miss for {}", run);
                    }
                }
            }
        );
    }

    List<Map<String, Object>> after(String run, long cursor) {
        List<Map<String, Object>> cached = new ArrayList<>();
        try {
            var records = redis
                .opsForStream()
                .range(
                    "run:events:" + run,
                    Range.closed((cursor + 1) + "-0", "+"),
                    Limit.limit().count(128)
                );
            if (records != null) for (var record : records) {
                long seq = record.getId().getTimestamp();
                if (seq != cursor + cached.size() + 1) break;
                cached.add(
                    Map.of(
                        "seq",
                        seq,
                        "kind",
                        record.getValue().get("type"),
                        "payload",
                        db.parse((String) record.getValue().get("data"))
                    )
                );
            }
        } catch (RuntimeException e) {
            LoggerFactory.getLogger(Realtime.class).debug("Reading archived events");
        }
        if (!cached.isEmpty()) return cached;
        return db.rows(
            "select seq,kind,payload from run_events where run_id=? and seq>? order by seq limit 128",
            run,
            cursor
        );
    }

    void heartbeat(String worker) {
        long now = System.currentTimeMillis();
        redis.opsForZSet().add("workers:online", worker, now);
        redis.opsForZSet().removeRangeByScore("workers:online", 0, now - 30000);
    }

    long online() {
        Long n = redis
            .opsForZSet()
            .count("workers:online", System.currentTimeMillis() - 30000, Double.POSITIVE_INFINITY);
        return n == null ? 0 : n;
    }
}
