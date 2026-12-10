package com.omniassistant;

import com.fasterxml.jackson.databind.JsonNode;
import java.io.*;
import java.nio.file.*;
import java.security.*;
import java.util.*;
import org.springframework.beans.factory.annotation.Value;
import org.springframework.stereotype.Component;
import org.springframework.transaction.support.*;

@Component
class FileVersions {
    record Source(Path file, JsonNode metadata, boolean artifact) {}
    final Db db;
    final Path snapshots, artifacts;

    FileVersions(Db db, @Value("${omni.snapshots}") Path snapshots, @Value("${omni.artifacts}") Path artifacts) {
        this.db = db;
        this.snapshots = snapshots;
        this.artifacts = artifacts;
    }

    private Map<String,Source> files(String workspace, String id) {
        Map<String,Source> result = new LinkedHashMap<>();
        if (!id.isEmpty()) {
            var row = db.one("select manifest from workspace_snapshots where id=? and workspace_id=?", id, workspace);
            for (JsonNode entry : (JsonNode)row.get("manifest")) {
                String path = FilesApi.path(entry.path("path").asText());
                result.put(path, new Source(snapshots.resolve(id).resolve(path), entry, false));
            }
        }
        return result;
    }

    String input(String workspace, String current, String supplied) {
        if (supplied.isEmpty()) return current;
        var uploaded = files(workspace, supplied);
        if (current.isEmpty() || supplied.equals(current)) return supplied;
        var contents = files(workspace, current);
        contents.putAll(uploaded);
        return store(workspace, contents);
    }

    Map<String,Object> merge(String workspace, List<String> sources) {
        if (sources.isEmpty() || sources.size() > 65) throw Db.bad("Invalid attachment count");
        var contents = new LinkedHashMap<String,Source>();
        for (String source : sources) contents.putAll(files(workspace, source));
        String id = store(workspace, contents);
        return db.one("select id,manifest from workspace_snapshots where id=?", id);
    }

    String result(String workspace, String input, String run, JsonNode receipt) {
        if (receipt.path("artifacts").isEmpty() && receipt.path("removed_paths").isEmpty()) return input;
        var contents = files(workspace, input);
        for (JsonNode removed : receipt.path("removed_paths")) contents.remove(FilesApi.path(removed.asText()));
        for (JsonNode entry : receipt.path("artifacts")) {
            String name = FilesApi.path(entry.path("path").asText());
            Path source = artifacts.resolve(run).resolve(name);
            try {
                if (!Files.isRegularFile(source, LinkOption.NOFOLLOW_LINKS) || Files.size(source) > (16L << 20))
                    throw new IOException("Invalid exported file");
                byte[] data = Files.readAllBytes(source);
                String sha = HexFormat.of().formatHex(MessageDigest.getInstance("SHA-256").digest(data));
                var meta = db.json.createObjectNode().put("path",name).put("size",data.length).put("sha256",sha);
                contents.put(name, new Source(source, meta, true));
            } catch (IOException | NoSuchAlgorithmException ex) {
                throw new IllegalStateException("Cannot read exported file", ex);
            }
        }
        return store(workspace, contents);
    }

    private String store(String workspace, Map<String,Source> contents) {
        FilesApi.paths(List.copyOf(contents.keySet()));
        if (contents.values().stream().mapToLong(s -> s.metadata().path("size").asLong()).sum() > (64L << 20))
            throw Db.bad("Session files exceed 64 MiB");
        String id = Db.id();
        Path directory = snapshots.resolve(id);
        try {
            Files.createDirectories(directory);
            TransactionSynchronizationManager.registerSynchronization(new TransactionSynchronization() {
                public void afterCompletion(int status) {
                    if (status == STATUS_ROLLED_BACK) {
                        try (var paths = Files.walk(directory)) {
                            for (Path path : paths.sorted(Comparator.reverseOrder()).toList()) Files.deleteIfExists(path);
                        } catch (IOException ex) { throw new UncheckedIOException(ex); }
                    }
                }
            });
            var manifest = db.json.createArrayNode();
            for (var item : contents.entrySet()) {
                Path dest = directory.resolve(item.getKey());
                Files.createDirectories(dest.getParent());
                Source src = item.getValue();
                if (src.artifact()) Files.copy(src.file(), dest);
                else Files.createLink(dest, src.file());
                manifest.add(src.metadata());
            }
            db.sql.update("insert into workspace_snapshots(id,workspace_id,manifest) values(?,?,?::jsonb)",
                id, workspace, manifest.toString());
            return id;
        } catch (IOException ex) { throw new UncheckedIOException(ex); }
    }
}
