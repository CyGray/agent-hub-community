# Local runtime dependencies

The Python WebSocket transport uses wsproto 1.2.0 and h11 0.16.0, both MIT licensed.
Their original license files and distribution metadata are included under `python/`.
The explicit static file allowlist does not serve Python source or metadata.

Reproduce this vendored Python runtime with:

```sh
python3 -m pip install --target vendor/python -r requirements.txt
```

No network access or package installation occurs when Agent Hub starts.
