package com.omniassistant;

import java.util.*;
import org.springframework.core.env.Environment;
import org.springframework.stereotype.Component;

/** Freeze non-secret execution parameters at submission, before a Worker claims the Run. */
@Component
class RunConfiguration {
    // Version 1 of the Python RunConfig contract. Cross-language tests verify the snapshot.
    static final Map<String, Object> DEFAULTS = Map.ofEntries(
        Map.entry("model", "deepseek-flash"),
        Map.entry("context_window", 1_000_000),
        Map.entry("thinking", false),
        Map.entry("max_steps", 80),
        Map.entry("model_timeout_s", 60.0),
        Map.entry("tool_timeout_s", 30.0),
        Map.entry("max_output_tokens", 8192),
        Map.entry("max_retries", 2),
        Map.entry("max_file_bytes", 1024 * 1024),
        Map.entry("max_result_bytes", 20 * 1024),
        Map.entry("context_limit", 200_000),
        Map.entry("compact_threshold", 0.8),
        Map.entry("retain_ratio", 0.2),
        Map.entry("auto_compact", true)
    );
    static final Map<String, String> ENV = Map.ofEntries(
        Map.entry("thinking", "OMNIASSISTANT_THINKING"),
        Map.entry("max_steps", "OMNIASSISTANT_MAX_STEPS"),
        Map.entry("model_timeout_s", "OMNIASSISTANT_MODEL_TIMEOUT"),
        Map.entry("tool_timeout_s", "OMNIASSISTANT_TOOL_TIMEOUT"),
        Map.entry("max_output_tokens", "OMNIASSISTANT_MAX_OUTPUT_TOKENS"),
        Map.entry("max_retries", "OMNIASSISTANT_MAX_RETRIES"),
        Map.entry("max_file_bytes", "OMNIASSISTANT_MAX_FILE_BYTES"),
        Map.entry("max_result_bytes", "OMNIASSISTANT_MAX_RESULT_BYTES"),
        Map.entry("compact_threshold", "OMNIASSISTANT_COMPACT_THRESHOLD"),
        Map.entry("retain_ratio", "OMNIASSISTANT_RETAIN_RATIO"),
        Map.entry("auto_compact", "OMNIASSISTANT_AUTO_COMPACT")
    );

    final Map<String, Object> host;
    final Map<String, String> origins;

    RunConfiguration(Environment environment) {
        var values = new LinkedHashMap<>(DEFAULTS);
        var sources = new LinkedHashMap<String, String>();
        values.keySet().forEach(name -> sources.put(name, "default"));
        ENV.forEach((name, key) -> {
            String raw = environment.getProperty(key);
            if (raw == null || raw.isBlank()) return;
            Object prototype = DEFAULTS.get(name);
            try {
                Object parsed;
                if (prototype instanceof Boolean) {
                    if (!raw.equalsIgnoreCase("true") && !raw.equalsIgnoreCase("false"))
                        throw new IllegalArgumentException();
                    parsed = Boolean.parseBoolean(raw);
                } else if (prototype instanceof Integer) parsed = Integer.parseInt(raw);
                else parsed = Double.parseDouble(raw);
                values.put(name, parsed);
                sources.put(name, "environment");
            } catch (IllegalArgumentException invalid) {
                throw new IllegalArgumentException("Invalid " + key + " configuration");
            }
        });
        validate(values);
        host = Map.copyOf(values);
        origins = Map.copyOf(sources);
    }

    Map<String, Object> capture(Map<String, Object> model) {
        var values = new LinkedHashMap<>(host);
        var sources = new LinkedHashMap<>(origins);
        values.put("model", model.get("model_id"));
        sources.put("model", "session");
        values.put("context_window", model.get("context_window"));
        sources.put("context_window", "model_config");
        values.put("context_limit", model.get("default_limit"));
        sources.put("context_limit", "model_config");
        validate(values);
        // Preserve model/pricing fields already consumed by claim and usage reports.
        var snapshot = new LinkedHashMap<>(model);
        snapshot.put("runtime_config", Map.of(
            "schema_version", 1, "values", Map.copyOf(values), "sources", Map.copyOf(sources)
        ));
        return snapshot;
    }

    static void validate(Map<String, Object> values) {
        if (!(values.get("model") instanceof String model) || model.isBlank())
            throw new IllegalArgumentException("Invalid model configuration");
        for (String name : List.of("max_steps", "context_window", "context_limit",
                                  "max_output_tokens", "max_file_bytes", "max_result_bytes", "max_retries")) {
            Object value = values.get(name);
            if (!(value instanceof Number n) || n.longValue() != n.doubleValue() ||
                n.longValue() < (name.equals("max_retries") ? 0 : 1))
                throw new IllegalArgumentException("Invalid " + name + " configuration");
        }
        for (String name : List.of("model_timeout_s", "tool_timeout_s")) {
            double value = ((Number) values.get(name)).doubleValue();
            if (!Double.isFinite(value) || value <= 0)
                throw new IllegalArgumentException("Invalid " + name + " configuration");
        }
        double retain = ((Number) values.get("retain_ratio")).doubleValue();
        double threshold = ((Number) values.get("compact_threshold")).doubleValue();
        if (!(0 < retain && retain < threshold && threshold < 1) ||
            ((Number) values.get("max_result_bytes")).longValue() < 1024)
            throw new IllegalArgumentException("Invalid context or output configuration");
    }
}
