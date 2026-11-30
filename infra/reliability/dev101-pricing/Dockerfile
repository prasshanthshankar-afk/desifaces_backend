# DEV101 reservation reliability candidate: repo-root build context.
# Intentionally isolated from the older Pricing Dockerfile; preserves
# Pricing runtime command, port, Google Play mount and environment injection.
FROM python:3.11-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends \
    bash ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY services/svc-pricing/app/requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir -r /app/requirements.txt
COPY services/svc-pricing/app/app /app/app
COPY services/shared/python /repo/services/shared/python
ENV PYTHONPATH=/app:/repo/services/shared/python
# Existing Pricing app imports request_context from desifaces_shared.
RUN python - <<'PY'
from desifaces_shared.pricing.request_context import PricingCountryContextMiddleware
from desifaces_shared.pricing.request_context import get_pricing_country_code
assert PricingCountryContextMiddleware and get_pricing_country_code
print("PRICING_SHARED_PACKAGE_IMPORT=PASS")
PY
ENV PORT=8009
EXPOSE 8009
CMD ["bash", "-lc", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8009}"]
