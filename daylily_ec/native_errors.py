"""Concrete native failure details with credential values removed."""
import re


def exception_detail(exc):
    message = str(exc)
    message = re.sub(r"(?i)(authorization\s*[:=]\s*)(?:Bearer|Basic)\s+[^\s,;]+", r"\1[REDACTED]", message)
    message = re.sub(r"(?i)((?:aws_secret_access_key|aws_access_key_id|aws_session_token|authorization|password|secret_access_key|session_token)\s*[:=]\s*)[^\s,;]+", r"\1[REDACTED]", message)
    message = re.sub(r"(?i)([?&](?:X-Amz-Signature|X-Amz-Credential|X-Amz-Security-Token|token|secret|password)=)[^&\s]+", r"\1[REDACTED]", message)
    message = re.sub(r"(https?://)[^\s/@:]+:[^\s/@]+@", r"\1[REDACTED]@", message)
    detail = {"type": type(exc).__name__, "message": message}
    response = getattr(exc, "response", None)
    if isinstance(response, dict):
        detail["provider_error_code"] = str((response.get("Error") or {}).get("Code") or "")
    return detail
