FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1

WORKDIR /app

COPY packages/research_pipeline_ops /opt/research_pipeline_ops
COPY packages/research_analyst/pyproject.toml packages/research_analyst/README.md ./
COPY packages/research_analyst/agent_config.yaml ./
COPY packages/research_analyst/prompts ./prompts
COPY packages/research_analyst/src ./src
COPY packages/research_analyst/scripts ./scripts

RUN pip install --no-cache-dir /opt/research_pipeline_ops && pip install --no-cache-dir .

HEALTHCHECK --interval=60s --timeout=10s --start-period=60s --retries=3 \
    CMD python -m research_analysis_layer.healthcheck

ENTRYPOINT ["/app/scripts/hourly_runner.sh"]
