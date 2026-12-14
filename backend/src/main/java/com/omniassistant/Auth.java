package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.security.Principal;
import java.time.*;
import java.util.Map;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.dao.DuplicateKeyException;
import org.springframework.data.redis.core.StringRedisTemplate;
import org.springframework.http.HttpStatus;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.security.oauth2.jose.jws.MacAlgorithm;
import org.springframework.security.oauth2.jwt.*;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;

@RestController
@RequestMapping("/api/v1/auth")
class Auth {

    final Db db;
    final StringRedisTemplate redis;
    final JwtEncoder encoder;
    final BCryptPasswordEncoder passwords;

    @Value("${omni.registration:true}")
    boolean registration;

    Auth(Db db, StringRedisTemplate redis, JwtEncoder encoder, BCryptPasswordEncoder passwords) {
        this.db = db;
        this.redis = redis;
        this.encoder = encoder;
        this.passwords = passwords;
    }

    @PostMapping("/register")
    Map<String, String> register(@RequestBody JsonNode b) {
        if (!registration) throw new ResponseStatusException(HttpStatus.FORBIDDEN);
        String name = Db.text(b, "username", 64),
            pass = Db.text(b, "password", 72);
        if (
            pass.length() < 10 || pass.getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 72
        ) throw Db.bad("Password must be 10–72 bytes");
        String id = Db.id();
        try {
            db.sql.update(
                "insert into users(id,username,password_hash) values(?,?,?)",
                id,
                name,
                passwords.encode(pass)
            );
        } catch (DuplicateKeyException e) {
            throw Db.conflict("Username already registered");
        }
        return Map.of("id", id);
    }

    @PostMapping("/login")
    Map<String, String> login(@RequestBody JsonNode b) {
        String name = Db.text(b, "username", 64);
        String key = "auth:attempts:" + name;
        Long attempts = redis.opsForValue().increment(key);
        if (Long.valueOf(1).equals(attempts)) redis.expire(key, Duration.ofMinutes(1));
        if (attempts != null && attempts > 20) throw new ResponseStatusException(
            HttpStatus.TOO_MANY_REQUESTS
        );
        var users = db.rows(
            "select id,password_hash,token_version from users where username=? and status='ACTIVE'",
            name
        );
        if (
            users.isEmpty() ||
            !passwords.matches(Db.text(b, "password", 72), (String) users.getFirst().get("password_hash"))
        ) throw new ResponseStatusException(HttpStatus.UNAUTHORIZED, "用户名或密码不正确，或账号不可用");
        return tokens(
            (String) users.getFirst().get("id"),
            ((Number) users.getFirst().get("token_version")).longValue()
        );
    }

    static ResponseStatusException unauthorized() {
        return new ResponseStatusException(HttpStatus.UNAUTHORIZED);
    }

    private Map<String, String> tokens(String id, long version) {
        Instant now = Instant.now();
        var claims = JwtClaimsSet.builder()
            .subject(id)
            .claim("ver", version)
            .issuedAt(now)
            .expiresAt(now.plusSeconds(1800))
            .build();
        String access = encoder
            .encode(JwtEncoderParameters.from(JwsHeader.with(MacAlgorithm.HS256).build(), claims))
            .getTokenValue();
        String refresh = Db.id() + Db.id();
        redis.opsForValue().set("auth:refresh:" + refresh, id + ":" + version, Duration.ofDays(7));
        return Map.of("access_token", access, "refresh_token", refresh);
    }

    @PostMapping("/refresh")
    Map<String, String> refresh(@RequestBody JsonNode b) {
        String stored = redis
            .opsForValue()
            .getAndDelete("auth:refresh:" + Db.text(b, "refresh_token", 100));
        if (stored == null) throw unauthorized();
        String[] parts = stored.split(":", 2);
        if (parts.length != 2) throw unauthorized();
        long version = Long.parseLong(parts[1]);
        if (
            db
                .rows(
                    "select id from users where id=? and token_version=? and status='ACTIVE'",
                    parts[0],
                    version
                )
                .isEmpty()
        ) throw unauthorized();
        return tokens(parts[0], version);
    }

    @PostMapping("/logout")
    void logout(@RequestBody JsonNode b) {
        redis.delete("auth:refresh:" + Db.text(b, "refresh_token", 100));
    }

    @PutMapping("/me/auto-approve")
    Map<String, Object> autoApprove(Principal p, @RequestBody JsonNode body) {
        var enabled = body.path("enabled");
        if (!enabled.isBoolean()) throw Db.bad("enabled must be a boolean");
        return db.one("update users set auto_approve=? where id=? returning auto_approve",
            enabled.booleanValue(), p.getName());
    }

    @GetMapping("/me")
    Map<String, Object> me(Principal p) {
        return db.one("select id,username,role,daily_token_limit,auto_approve from users where id=?", p.getName());
    }
}
