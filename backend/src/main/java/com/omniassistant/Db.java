package com.omniassistant;

import com.fasterxml.jackson.databind.*;
import java.util.*;
import org.postgresql.util.PGobject;
import org.springframework.http.HttpStatus;
import org.springframework.jdbc.core.JdbcTemplate;
import org.springframework.stereotype.Component;
import org.springframework.web.server.ResponseStatusException;

@Component
class Db {

    final JdbcTemplate sql;
    final ObjectMapper json;

    Db(JdbcTemplate sql, ObjectMapper json) {
        this.sql = sql;
        this.json = json;
    }

    static String id() {
        return UUID.randomUUID().toString();
    }

    static ResponseStatusException bad(String why) {
        return new ResponseStatusException(HttpStatus.BAD_REQUEST, why);
    }

    static ResponseStatusException conflict(String why) {
        return new ResponseStatusException(HttpStatus.CONFLICT, why);
    }

    static ResponseStatusException missing() {
        return new ResponseStatusException(HttpStatus.NOT_FOUND);
    }

    List<Map<String, Object>> rows(String query, Object... args) {
        var rows = sql.queryForList(query, args);
        for (var row : rows) row.replaceAll((k, v) -> v instanceof PGobject pg ? parse(pg.getValue()) : v);
        return rows;
    }

    Map<String, Object> one(String query, Object... args) {
        return rows(query, args).stream().findFirst().orElseThrow(Db::missing);
    }

    JsonNode parse(String raw) {
        try {
            return json.readTree(raw);
        } catch (Exception e) {
            throw bad("Invalid JSON");
        }
    }

    String encode(Object value) {
        try {
            return json.writeValueAsString(value);
        } catch (Exception e) {
            throw new IllegalArgumentException(e);
        }
    }

    static String text(JsonNode body, String key, int max) {
        var node = body.path(key);
        if (!node.isTextual() || node.textValue().isBlank() || node.textValue().length() > max) throw bad(
            "Invalid " + key
        );
        return node.textValue();
    }
}
