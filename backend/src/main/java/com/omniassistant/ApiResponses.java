package com.omniassistant;

import org.springframework.core.MethodParameter;
import org.springframework.http.*;
import org.springframework.http.converter.*;
import org.springframework.http.server.*;
import org.springframework.web.bind.annotation.*;
import org.springframework.web.server.ResponseStatusException;
import org.springframework.web.servlet.mvc.method.annotation.ResponseBodyAdvice;

@RestControllerAdvice(assignableTypes = { Auth.class, FilesApi.class, WorkApi.class, Admin.class })
class ApiResponses implements ResponseBodyAdvice<Object> {

    record Body(String code, String message, Object data) {}

    @Override
    public boolean supports(MethodParameter type, Class<? extends HttpMessageConverter<?>> converter) {
        return org.springframework.http.converter.json
            .AbstractJackson2HttpMessageConverter.class.isAssignableFrom(converter);
    }

    @Override
    public Object beforeBodyWrite(
        Object value,
        MethodParameter method,
        MediaType media,
        Class<? extends HttpMessageConverter<?>> converter,
        ServerHttpRequest request,
        ServerHttpResponse response
    ) {
        return value instanceof Body ? value : new Body("OK", "", value);
    }

    @ExceptionHandler(ResponseStatusException.class)
    ResponseEntity<Body> rejected(ResponseStatusException error) {
        return ResponseEntity.status(error.getStatusCode()).body(
            new Body(error.getStatusCode().toString(), error.getReason(), null)
        );
    }
}
