FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
COPY pyproject.toml ./
RUN pip install --no-cache-dir "fastapi>=0.115" "uvicorn[standard]>=0.30" "sqlalchemy>=2.0" "alembic>=1.13" \
    "pydantic>=2.7" "pydantic-settings>=2.3" "pyyaml>=6" "httpx>=0.27" "psycopg[binary]>=3.1" \
    "jinja2>=3.1" "python-multipart>=0.0.9" "itsdangerous>=2.1" "numpy>=1.26"
COPY . .
RUN useradd -m app && mkdir -p data && chown -R app data
USER app
EXPOSE 8000
CMD ["sh", "-c", "alembic upgrade head && uvicorn app.api.main:app --host 0.0.0.0 --port 8000"]
