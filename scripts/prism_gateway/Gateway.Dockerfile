FROM mitmproxy/mitmproxy@sha256:e0deb0df7edf9f909053f274a067cd1cacb90f5c17d74459e1693179c0b98d8f
RUN python3 -m pip install --disable-pip-version-check --no-cache-dir PyYAML==6.0.3
WORKDIR /app
COPY common.py outbound.py telemetry_audit.py policy_guard.py prism_wire.py audit.py profile.yaml /app/
RUN chmod 755 /app && chmod 444 /app/*.py /app/profile.yaml
ENV FCLAUDE_PROFILE_PATH=/app/profile.yaml FCLAUDE_AUDIT_LOG=/state/audit.jsonl HOME=/state
USER 1101:1101
ENTRYPOINT ["python3","-B","/app/audit.py"]
