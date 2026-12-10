# Night Watch service
Run: `ANTHROPIC_API_KEY=... uvicorn main:app --port 8000 --workers 1`  (must be ONE worker)
Env: `ANTHROPIC_API_KEY` (required for rule compiling), `CLAUDE_MODEL` (default claude-sonnet-5-5).
Test engine without an API key: `python test_local.py` (compiler is mocked).
Deploy: Render/Railway/Fly using the Dockerfile; set the env var; check GET /health.
