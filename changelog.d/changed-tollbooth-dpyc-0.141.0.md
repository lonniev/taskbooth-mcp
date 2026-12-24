- tollbooth-dpyc 0.140.0 → 0.141.0, with the `telemetry` extra. `service_status`
  now publishes `telemetry_version` 1 and a compact in-process OpenTelemetry
  snapshot (paid-tool calls, duration, sats, denials, demand, LLM usage,
  upstream HTTP, Neon, and process stats). Hooks stay request-driven; an OTLP
  push runs only when `OTEL_EXPORTER_OTLP_ENDPOINT` is set.
