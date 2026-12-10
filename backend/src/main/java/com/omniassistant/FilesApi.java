package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.io.IOException;
import java.nio.file.*;
import java.security.*;
import java.util.*;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.core.io.FileSystemResource;
import org.springframework.http.*;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.multipart.MultipartFile;

@RestController
@RequestMapping("/api/v1")
class FilesApi {

    final Db db;
    final Path snapshots, artifacts;
    final FileVersions versions;

    FilesApi(
        Db db, FileVersions versions,
        @Value("${omni.snapshots}") Path snapshots,
        @Value("${omni.artifacts}") Path artifacts
    ) {
        this.db = db;
        this.versions = versions;
        this.snapshots = snapshots;
        this.artifacts = artifacts;
    }

    @GetMapping("/workspaces")
    Object list(Principal p) {
        return db.rows(
            "select * from workspaces where user_id=? and not archived order by created_at desc",
            p.getName()
        );
    }

    @PostMapping("/workspaces")
    Object create(Principal p, @RequestBody JsonNode b) {
        String id = Db.id();
        db.sql.update(
            "insert into workspaces(id,user_id,name) values(?,?,?)",
            id,
            p.getName(),
            Db.text(b, "name", 128)
        );
        return Map.of("id", id);
    }

    @PostMapping("/workspaces/default")
    Object personal(Principal p) {
        return db.one("""
            insert into workspaces(id,user_id,name,is_personal) values(?,?,'个人工作区',true)
            on conflict(user_id) where is_personal and not archived do update set is_personal=true
            returning id,name
            """, Db.id(), p.getName());
    }

    @DeleteMapping("/workspaces/{id}")
    @org.springframework.transaction.annotation.Transactional
    public void archive(Principal p, @PathVariable String id) {
        db.one("select id from workspaces where user_id=? and id=? for update", p.getName(), id);
        if (
            !db
                .rows("select id from sessions where workspace_id=? and status='ACTIVE' limit 1", id)
                .isEmpty()
        ) throw Db.conflict("Archive active sessions first");
        db.sql.update("update workspaces set archived=true where id=?", id);
    }

    static String path(String name) {
        if (
            name == null ||
            name.length() > 512 ||
            name.contains("\\") ||
            name.chars().anyMatch(Character::isISOControl)
        ) throw Db.bad("Invalid file path");
        for (String part : name.split("/", -1))
            if (
                part.isBlank() ||
                Set.of(".", "..", ".git", ".omniassistant", ".venv", "__pycache__", ".env").contains(
                    part
                ) ||
                part.startsWith(".env.")
            ) throw Db.bad("Invalid file path");
        return name;
    }

    static void paths(List<String> names) {
        Set<String> seen = new HashSet<>();
        if (names.size() > 64) throw Db.bad("At most 64 files");
        for (String name : names) if (!seen.add(path(name))) throw Db.bad("Duplicate file");
        for (String name : seen)
            for (Path parent = Path.of(name).getParent(); parent != null; parent = parent.getParent()) if (
                seen.contains(parent.toString())
            ) throw Db.bad("File and directory collision");
    }

    @PostMapping("/workspaces/{id}/snapshots")
    Object upload(
        Principal p,
        @PathVariable String id,
        @RequestParam("files") List<MultipartFile> files,
        @RequestParam("paths") String rawPaths
    ) throws Exception {
        db.one("select id from workspaces where id=? and user_id=? and not archived", id, p.getName());
        List<String> names = List.of(db.json.readValue(rawPaths, String[].class));
        paths(names);
        if (
            files.size() != names.size() ||
            files.stream().anyMatch(f -> f.getSize() > 16L << 20) ||
            files.stream().mapToLong(MultipartFile::getSize).sum() > 64L << 20
        ) throw Db.bad("Invalid snapshot size");
        String sid = Db.id();
        Path dir = Files.createDirectories(snapshots.resolve(sid));
        var manifest = new ArrayList<Map<String, Object>>();
        try {
            for (int i = 0; i < files.size(); i++) {
                String name = names.get(i);
                byte[] data = files.get(i).getBytes();
                Path file = dir.resolve(name);
                Files.createDirectories(file.getParent());
                Files.write(file, data, StandardOpenOption.CREATE_NEW);
                manifest.add(
                    Map.of(
                        "path",
                        name,
                        "size",
                        data.length,
                        "sha256",
                        HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(data))
                    )
                );
            }
            db.sql.update(
                "insert into workspace_snapshots(id,workspace_id,manifest) values(?,?,?::jsonb)",
                sid,
                id,
                db.encode(manifest)
            );
        } catch (Exception e) {
            try (var tree = Files.walk(dir)) {
                for (Path f : tree.sorted(Comparator.reverseOrder()).toList()) Files.deleteIfExists(f);
            }
            throw e;
        }
        return Map.of("id", sid, "manifest", manifest);
    }

    @PostMapping("/workspaces/{id}/snapshots/merge")
    @org.springframework.transaction.annotation.Transactional
    public Object merge(Principal p, @PathVariable String id, @RequestBody List<String> sources) {
        db.one("select id from workspaces where id=? and user_id=? and not archived", id, p.getName());
        return versions.merge(id, sources);
    }

    @GetMapping("/workspaces/{id}/snapshots")
    Object snapshots(Principal p, @PathVariable String id) {
        db.one("select id from workspaces where id=? and user_id=? and not archived", id, p.getName());
        return db.rows(
            "select id,manifest from workspace_snapshots where workspace_id=? order by created_at desc",
            id
        );
    }

    @GetMapping("/runs/{run}/artifacts/{artifact}")
    ResponseEntity<FileSystemResource> download(
        Principal p,
        @PathVariable String run,
        @PathVariable String artifact
    ) throws IOException {
        var r = db.one("select artifact_manifest from runs where id=? and user_id=?", run, p.getName());
        if (r.get("artifact_manifest") instanceof JsonNode manifest) for (JsonNode f : manifest) {
            if (artifact.equals(f.path("id").asText())) {
                Path file = artifacts.resolve(run).resolve(path(f.path("path").asText()));
                return ResponseEntity.ok()
                    .contentType(MediaType.APPLICATION_OCTET_STREAM)
                    .header(
                        "Content-Disposition",
                        ContentDisposition.attachment()
                            .filename(
                                file.getFileName().toString(),
                                java.nio.charset.StandardCharsets.UTF_8
                            )
                            .build()
                            .toString()
                    )
                    .body(new FileSystemResource(file));
            }
        }
        throw Db.missing();
    }
}
