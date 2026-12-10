"""Execution through the configured EvalScope sandbox."""
def execute_sandbox_with_retry(adapter, *, code, timeout, language):
    for attempt in range(2):
        try:
            return adapter.execute_code_in_sandbox(code=code, timeout=timeout, language=language)
        except ConnectionError:
            if attempt:
                raise


def sandbox_failure_metadata(error):
    return {"sandbox_error": str(error), "error_type": type(error).__name__}
