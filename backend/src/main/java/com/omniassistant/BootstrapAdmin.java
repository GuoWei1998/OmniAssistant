package com.omniassistant;

import org.springframework.beans.factory.annotation.Value;
import org.springframework.boot.ApplicationArguments;
import org.springframework.boot.ApplicationRunner;
import org.springframework.security.crypto.bcrypt.BCryptPasswordEncoder;
import org.springframework.stereotype.Component;

@Component
class BootstrapAdmin implements ApplicationRunner {

    private final Db db;
    private final BCryptPasswordEncoder passwords;
    private final String username;
    private final String password;

    BootstrapAdmin(
        Db db,
        BCryptPasswordEncoder passwords,
        @Value("${ADMIN_USERNAME:}") String username,
        @Value("${ADMIN_PASSWORD:}") String password
    ) {
        this.db = db;
        this.passwords = passwords;
        this.username = username;
        this.password = password;
    }

    @Override
    public void run(ApplicationArguments args) {
        if (username.isBlank() && password.isEmpty()) return;
        if (
            username.isBlank() ||
            username.length() > 64 ||
            password.length() < 12 ||
            password.getBytes(java.nio.charset.StandardCharsets.UTF_8).length > 72
        ) throw new IllegalArgumentException("Configure ADMIN_USERNAME and a 12–72 byte ADMIN_PASSWORD");
        db.sql.update(
            "insert into users(id,username,password_hash,role) values(?,?,?,'ADMIN') on conflict(username) do nothing",
            Db.id(),
            username,
            passwords.encode(password)
        );
        if (
            !db.one("select role from users where username=?", username).get("role").equals("ADMIN")
        ) throw new IllegalStateException("Bootstrap username already belongs to a regular account");
    }
}
