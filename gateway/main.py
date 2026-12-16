"""uvicorn entrypoint: `uvicorn gateway.main:app`. Config path from GW_CONFIG.

GW_ENV_FILE names an env file whose values win over the shell. uvicorn's own --env-file never
overrides a variable that already exists, so a blank exported key would shadow the real one.
"""
import os

from .api.app import create_app
from .verify import load_env_file

if os.environ.get("GW_ENV_FILE"):
    load_env_file(os.environ["GW_ENV_FILE"])

app = create_app()
