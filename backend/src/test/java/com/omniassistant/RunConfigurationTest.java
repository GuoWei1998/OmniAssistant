package com.omniassistant;

import static org.junit.jupiter.api.Assertions.*;

import com.fasterxml.jackson.databind.ObjectMapper;
import java.nio.file.*;
import java.util.*;
import org.junit.jupiter.api.Test;
import org.springframework.mock.env.MockEnvironment;

class RunConfigurationTest {
    static Map<String, Object> model() {
        return new LinkedHashMap<>(Map.of(
            "model_id", "deepseek-flash", "context_window", 900000, "default_limit", 120000,
            "input_price_per_m", 1, "output_price_per_m", 2
        ));
    }

    @Test
    @SuppressWarnings("unchecked")
    void submittedSnapshotDoesNotChangeWhenModelOrEnvironmentChanges() {
        var environment = new MockEnvironment().withProperty("OMNIASSISTANT_MAX_STEPS", "7");
        var service = new RunConfiguration(environment);
        var model = model();
        var saved = service.capture(model);
        model.put("default_limit", 300000);
        environment.setProperty("OMNIASSISTANT_MAX_STEPS", "99");
        var runtime = (Map<String, Object>) saved.get("runtime_config");
        var values = (Map<String, Object>) runtime.get("values");
        assertEquals(7, values.get("max_steps"));
        assertEquals(120000, values.get("context_limit"));
        assertEquals(120000, saved.get("default_limit"));
        assertEquals("environment", ((Map<?, ?>) runtime.get("sources")).get("max_steps"));
        assertEquals("model_config", ((Map<?, ?>) runtime.get("sources")).get("context_limit"));
        assertThrows(UnsupportedOperationException.class, () -> values.put("max_steps", 9));
        assertEquals(300000, ((Map<?, ?>) ((Map<?, ?>) service.capture(model)
            .get("runtime_config")).get("values")).get("context_limit"));
    }

    @Test
    void validatesHostConfigurationBeforeServingTasks() {
        for (var entry : Map.of(
            "OMNIASSISTANT_MAX_STEPS", "0", "OMNIASSISTANT_THINKING", "yes",
            "OMNIASSISTANT_MODEL_TIMEOUT", "NaN", "OMNIASSISTANT_RETAIN_RATIO", "0.9"
        ).entrySet()) {
            assertThrows(IllegalArgumentException.class, () -> new RunConfiguration(
                new MockEnvironment().withProperty(entry.getKey(), entry.getValue())
            ));
        }
    }

    @Test
    void producesVersionedSnapshotForPythonInteroperability() throws Exception {
        var captured = new RunConfiguration(new MockEnvironment()).capture(model());
        var destination = Path.of("target/runtime-config-fixture.json");
        Files.createDirectories(destination.getParent());
        Files.writeString(destination, new ObjectMapper().writeValueAsString(captured));
        assertEquals(1, ((Map<?, ?>) captured.get("runtime_config")).get("schema_version"));
    }
}
