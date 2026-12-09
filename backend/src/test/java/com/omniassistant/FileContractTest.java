package com.omniassistant;

import static org.junit.jupiter.api.Assertions.*;

import java.util.List;
import org.junit.jupiter.api.Test;

class FileContractTest {

    @Test
    void acceptsNestedPathsAndSpaces() {
        assertDoesNotThrow(() -> FilesApi.paths(List.of("src/main.py", "tests/test main.py")));
    }

    @Test
    void rejectsAliasesAndSensitiveInputs() {
        for (String path : List.of(
            "../key",
            "a/../key",
            "/host",
            "a//key",
            ".env",
            ".git/config",
            "a/.env.dev"
        ))
            assertThrows(RuntimeException.class, () -> FilesApi.paths(List.of(path)));
        assertThrows(RuntimeException.class, () -> FilesApi.paths(List.of("src", "src/main.py")));
        assertThrows(RuntimeException.class, () -> FilesApi.paths(List.of("a", "a")));
    }
}
