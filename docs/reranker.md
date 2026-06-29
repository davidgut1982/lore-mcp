# Optional: Cross-Encoder Reranker

lore-mcp supports an optional cross-encoder reranker that re-scores `kb_search` results
for improved relevance. The reranker is **disabled by default**.

## Enabling the reranker

Set the following environment variables:

| Variable | Default | Description |
|----------|---------|-------------|
| `LORE_RERANKER_ENABLED` | `false` | Set to `true` to enable reranking |
| `LORE_RERANKER_URL` | `http://192.168.1.37:8109` | URL of the reranker service |

Example `.env`:

```env
LORE_RERANKER_ENABLED=true
LORE_RERANKER_URL=http://192.168.1.37:8109
```

## Reranker service

The reranker is a cross-encoder service (`cross-encoder/ms-marco-MiniLM-L-6-v2`) serving
a REST API:

- `GET /health` — health check
- `POST /rerank` — re-rank passages

  ```json
  {"query": "...", "passages": ["text1", "text2"], "top_k": 5}
  ```

The reranker service runs on CT 137 (latvian-audio, 192.168.1.37:8109).
Docker compose: `/srv/latvian_learning/tilts-system/docker/reranker/docker-compose.yml`

## Graceful fallback

If the reranker is unreachable or returns an error, `kb_search` falls back to the
original search order silently. The reranker never breaks search.

- Network errors (connection refused, timeout) — silent fallback, warning logged
- HTTP errors (5xx) — silent fallback, warning logged
- Malformed response — silent fallback, warning logged
