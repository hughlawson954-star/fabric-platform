"""Test centre, standalone (until it joins the platform's main API).

Run from the repo root:
    ~/fabapi/bin/uvicorn api.tests_main:app --host 0.0.0.0 --port 8001
Then open http://<automation1>:8001/tests.html
"""
from pathlib import Path

from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastapi.staticfiles import StaticFiles

from api.tests_api import router

REPO = Path(__file__).resolve().parent.parent

app = FastAPI(title="Test centre")
app.include_router(router)


@app.get("/")
def home():
    return RedirectResponse("/tests.html")


app.mount("/", StaticFiles(directory=REPO / "web", html=True), name="web")
