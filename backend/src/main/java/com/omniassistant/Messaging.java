package com.omniassistant;

import java.util.*;
import java.util.concurrent.TimeUnit;
import org.springframework.amqp.core.*;
import org.springframework.amqp.rabbit.annotation.RabbitListener;
import org.springframework.amqp.rabbit.connection.CorrelationData;
import org.springframework.amqp.rabbit.core.RabbitTemplate;
import org.springframework.context.annotation.*;
import org.springframework.scheduling.annotation.Scheduled;
import org.springframework.transaction.annotation.Transactional;

@Configuration
class Messaging {

    static final String PREFIX = "agent.run.";

    @Bean
    Declarables queues() {
        var parts = new ArrayList<Declarable>();
        parts.add(QueueBuilder.durable(PREFIX + "dlq").build());
        for (String q : List.of("dispatch", "event", "approval", "result"))
            parts.add(
                QueueBuilder.durable(PREFIX + q)
                    .deadLetterExchange("")
                    .deadLetterRoutingKey(PREFIX + "dlq")
                    .build()
            );
        return new Declarables(parts);
    }
}

@org.springframework.stereotype.Component
class Relay {

    final Runs runs;
    final Db db;
    final RabbitTemplate mq;

    Relay(Runs runs, Db db, RabbitTemplate mq) {
        this.runs = runs;
        this.db = db;
        this.mq = mq;
    }

    @Scheduled(fixedDelay = 500)
    @Transactional
    public void publish() throws Exception {
        for (var row : db.rows(
            "select * from outbox where sent_at is null limit 16 for update skip locked"
        )) {
            var correlation = new CorrelationData(Db.id());
            mq.convertAndSend("", (String) row.get("topic"), db.encode(row.get("payload")), correlation);
            if (
                !correlation.getFuture().get(5, TimeUnit.SECONDS).isAck() ||
                correlation.getReturned() != null
            ) throw new IllegalStateException("Dispatch unavailable");
            db.sql.update("update outbox set sent_at=now() where id=?", row.get("id"));
        }
    }

    @RabbitListener(queues = "agent.run.result")
    void result(String b) {
        runs.accept(db.parse(b), true);
    }

    @RabbitListener(queues = "agent.run.event")
    void event(String b) {
        runs.accept(db.parse(b), false);
    }

    @RabbitListener(queues = "agent.run.approval")
    void approval(String b) {
        runs.requested(db.parse(b));
    }

    @RabbitListener(queues = "agent.run.dlq")
    @Transactional
    public void deadLetter(org.springframework.amqp.core.Message message) {
        com.fasterxml.jackson.databind.JsonNode payload;
        try {
            payload = db.json.readTree(message.getBody());
        } catch (Exception malformed) {
            org.slf4j.LoggerFactory.getLogger(Relay.class).warn("Unparseable dead letter");
            return;
        }
        String id = payload.path("run_id").asText("");
        var matches = db.rows("select status,attempt_id from runs where id=? for update", id);
        if (matches.isEmpty() || !Runs.active(matches.getFirst().get("status"))) return;
        String queue = String.valueOf(
            message.getMessageProperties().getHeaders().get("x-first-death-queue")
        );
        if ("agent.run.dispatch".equals(queue) && "queued".equals(matches.getFirst().get("status"))) {
            db.sql.update(
                "update runs set status='failed',stop_reason='dispatch_error',finished_at=now() where id=?",
                id
            );
            runs.event(id, "finish", "run.finished", Map.of("status", "failed"));
        } else {
            // A side effect may already have happened. Leave closure to the lease/receipt reconciler.
            org.slf4j.LoggerFactory.getLogger(Relay.class).warn(
                "Dead letter for active run {} on {}",
                id,
                queue
            );
        }
    }

    @Scheduled(fixedDelay = 1000)
    public void expire() {
        for (var a : db.rows(
            "select id,run_id from tool_approvals where status='pending' and expires_at<=now() limit 100"
        ))
            runs.decision((String) a.get("run_id"), (String) a.get("id"), null, null);
    }
}
