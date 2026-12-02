# Analyzer development

The analyzer reads current and historical runs and must preserve partial or unknown usage rather than inventing
counts. Use guarded run-local reads and retain isolated Python execution in installed projects. Cover host
correlation, log rotation and malformed artifacts when changing accounting or report generation.
