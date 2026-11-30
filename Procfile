web: env EBAY_DRAFTS_ENABLED=false EBAY_MUTATIONS_ENABLED=false gunicorn --bind 0.0.0.0:$PORT --workers $GUNICORN_WORKERS --timeout $GUNICORN_TIMEOUT app:app
worker: python worker.py
