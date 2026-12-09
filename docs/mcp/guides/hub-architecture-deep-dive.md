# Architecture

The web dashboard uses the Python HTTP service or the Go edge with a Python domain worker. The bundled harness owns task and worktree lifecycle. SQLite stores task events and conversation metadata; the Go backend also includes queue coordination, read models, streaming, metrics, and MCP support.
