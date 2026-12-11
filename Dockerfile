FROM node:22-alpine AS web-build

WORKDIR /web
COPY web/package.json ./package.json
RUN npm install
COPY web ./
RUN npm run build

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app

COPY requirements.txt ./requirements.txt
RUN pip install --no-cache-dir -r requirements.txt

COPY receipt_bot ./receipt_bot
COPY --from=web-build /web/dist ./web/dist

CMD ["python", "-m", "receipt_bot"]
