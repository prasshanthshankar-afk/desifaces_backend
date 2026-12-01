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
COPY services/shared/df_contracts /repo/services/shared/df_contracts
COPY services/shared/df_core /repo/services/shared/df_core
# DEV's legacy PYTHONPATH may override image ENV. Deployment must explicitly
# append both shared roots to the inherited runtime path.
ENV PYTHONPATH=/app:/repo:/repo/services/shared:/repo/services/shared/python
# Existing Pricing app imports request_context from desifaces_shared.
RUN python - <<'PY'
from desifaces_shared.pricing.request_context import PricingCountryContextMiddleware
from desifaces_shared.pricing.request_context import get_pricing_country_code
import df_contracts, df_core
assert PricingCountryContextMiddleware and get_pricing_country_code and df_contracts and df_core
print("PRICING_SHARED_PACKAGE_IMPORT=PASS")
PY
ENV PORT=8009
EXPOSE 8009
CMD ["bash", "-lc", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8009}"]
