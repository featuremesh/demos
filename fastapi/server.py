#!/usr/bin/env python3
"""
Simple FastAPI server with ML prediction endpoints for FeatureMesh demos.
"""

import json
import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
import uvicorn

app = FastAPI(
    title="FeatureMesh Demo ML Service",
    description="Simple ML prediction endpoints for demonstration purposes",
    version="1.0.0"
)

@app.get("/hello", response_class=PlainTextResponse)
def hello(name: str = Query(..., description="Name to greet")):
    """Simple health check endpoint that greets by name."""
    return f"Hello {name}!"

@app.get("/churn-v3/predict", response_class=PlainTextResponse)
def predict_churn(
    has_recent_orders: str = Query(..., description="Whether customer has recent orders"),
    lifetime_value: str = Query(..., description="Customer lifetime value")
):
    """
    Predict customer churn probability.
    
    This is a simplified demo model that returns:
    - 0.25 (25% churn risk) if customer has recent orders
    - 0.50 (50% churn risk) if customer has no recent orders
    """
    # Simple rule-based "prediction"
    if has_recent_orders and has_recent_orders.lower() in ['true', '1', 'yes']:
        return "0.25"
    else:
        return "0.50"

# KServe v1 / TF Serving prediction protocol: several rows per call, matched by position.
#   POST /v1/models/<name>:predict  {"instances": [row, ...]}  ->  {"predictions": [result, ...]}
# A row is an object of named inputs (or a list in the model's input order).
# "hello" is built in; any other <name> is a LightGBM model file in MODELS_DIR (<name>.txt),
# reloaded when the file changes.

MODELS_DIR = Path(os.environ.get("MODELS_DIR", Path(__file__).parent / "models"))
_models: dict[str, tuple[float, object]] = {}


def _lightgbm_model(name: str):
    path = MODELS_DIR / f"{name}.txt"
    if not path.is_file():
        raise HTTPException(status_code=404, detail=f"No model {name!r}")
    mtime = path.stat().st_mtime
    cached = _models.get(name)
    if cached is None or cached[0] != mtime:
        import lightgbm  # only needed for LightGBM models

        _models[name] = (mtime, lightgbm.Booster(model_file=str(path)))
    return _models[name][1]


@app.post("/v1/models/{name}:predict")
async def predict(name: str, request: Request):
    try:
        payload = json.loads(await request.body())
    except ValueError as error:
        raise HTTPException(status_code=400, detail=f"Body is not JSON: {error}") from error
    instances = payload.get("instances") if isinstance(payload, dict) else None
    if not isinstance(instances, list):
        raise HTTPException(status_code=400, detail='Expected {"instances": [...]}')
    if name == "hello":
        return {"predictions": [f"Hello {row['name']}!" for row in instances]}
    if not instances:
        return {"predictions": []}
    import numpy as np

    model = _lightgbm_model(name)
    inputs = model.feature_name()
    try:
        matrix = np.array(
            [[row[i] if isinstance(row, list) else row.get(col) for i, col in enumerate(inputs)] for row in instances],
            dtype=float,
        )
    except (KeyError, IndexError, TypeError, ValueError) as error:
        raise HTTPException(status_code=400, detail=f"Rows must hold the inputs {inputs}: {error}") from error
    return {"predictions": [round(float(score), 6) for score in model.predict(matrix)]}


# A fraud-risk endpoint (the docs' EXTERNAL_HTTP examples): a JSON body with several fields, some
# nested; a JSON object back
def _risk(row):
    amount = float(row["order"]["amount"])
    reasons = []
    if amount > 500:
        reasons.append("large_amount")
    if row["order"]["country"] != row["customer"]["country"]:
        reasons.append("foreign_country")
    if row["customer"]["account_age_days"] < 30:
        reasons.append("new_account")
    return {"score": round(0.1 + 0.3 * len(reasons), 2), "reasons": reasons}


@app.post("/v1/risk")
async def risk_one(request: Request):
    body = json.loads(await request.body())
    if request.headers.get("x-api-version") != "2":
        return {"error": "x-api-version: 2 expected"}
    return {"model": body.get("model", "default"), **_risk(body)}


# The batch form: {"rows": [...]} in, {"data": {"scores": [...]}} out, by position
@app.post("/v1/risk:batch")
async def risk_batch(request: Request):
    rows = json.loads(await request.body())["rows"]
    return {"data": {"scores": [_risk(row) for row in rows]}}


# Answers after 300 ms: timeout examples
@app.get("/slow", response_class=PlainTextResponse)
async def slow():
    await asyncio.sleep(0.3)
    return "slow"


# Answers the request body as received: what a source sends
@app.post("/echo", response_class=PlainTextResponse)
async def echo(request: Request):
    return (await request.body()).decode()


# /fz/*: small deterministic endpoints for the serving HTTP fuzzer (featuremesh-registry
# tasks/fuzz_serving_http.py), which computes every answer itself. Pure functions of the request.

import asyncio

from fastapi.responses import Response

FZ_METHODS = ["GET", "POST", "PUT", "PATCH", "DELETE"]


def _fz_json(value, status: int = 200) -> Response:
    text = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
    return Response(text, status_code=status, media_type="application/json")


async def _fz_body(request: Request):
    """(parsed JSON or None, raw text)"""
    text = (await request.body()).decode("utf-8", errors="replace")
    try:
        return (json.loads(text) if text.strip() else None), text
    except ValueError:
        return None, text


def _fz_numbers(value) -> list:
    """Every number in a JSON value, booleans excluded"""
    if isinstance(value, bool) or value is None:
        return []
    if isinstance(value, (int, float)):
        return [value]
    if isinstance(value, list):
        return [n for item in value for n in _fz_numbers(item)]
    if isinstance(value, dict):
        return [n for item in value.values() for n in _fz_numbers(item)]
    return []


def _fz_float(text: str):
    try:
        return float(text)
    except ValueError:
        return None


@app.api_route("/fz/add", methods=FZ_METHODS)
async def fz_add(request: Request):
    """Sum of the query parameters named n* (as numbers) and of every number in the JSON body"""
    body, _ = await _fz_body(request)
    numbers = [_fz_float(v) for k, v in request.query_params.multi_items() if k.startswith("n")]
    numbers = [n for n in numbers if n is not None] + _fz_numbers(body)
    return _fz_json({"sum": float(sum(numbers)), "count": len(numbers)})


@app.api_route("/fz/cardinality", methods=FZ_METHODS)
async def fz_cardinality(request: Request):
    """Length of the body's array: the bare array, or its field xs"""
    body, _ = await _fz_body(request)
    items = body.get("xs") if isinstance(body, dict) else body
    return _fz_json({"n": len(items) if isinstance(items, list) else None})


@app.api_route("/fz/concat", methods=FZ_METHODS)
async def fz_concat(request: Request):
    """a + b from the query parameters (else the JSON body's fields), upper-cased and measured"""
    body, _ = await _fz_body(request)
    fields = body if isinstance(body, dict) else {}
    a = request.query_params.get("a", fields.get("a"))
    b = request.query_params.get("b", fields.get("b"))
    text = f"{a if a is not None else ''}{b if b is not None else ''}"
    return _fz_json({"s": text, "up": text.upper(), "len": len(text)})


@app.api_route("/fz/echo", methods=FZ_METHODS)
@app.api_route("/fz/echo/{rest:path}", methods=FZ_METHODS)
async def fz_echo(request: Request):
    """The request as received: method, path, query parameters, x-fz-* headers (as x_fz_*), body"""
    body, text = await _fz_body(request)
    headers = {}
    for name, value in request.headers.items():
        if name.lower().startswith("x-fz-"):
            try:  # a header's UTF-8 bytes arrive read as latin-1
                value = value.encode("latin-1").decode("utf-8")
            except UnicodeError:
                pass
            headers[name.lower().replace("-", "_")] = value
    return _fz_json(
        {
            "method": request.method,
            "path": request.url.path,
            "query": dict(request.query_params),
            "headers": headers,
            "body": body,
            "text": text,
            "keys": ",".join(sorted(body)) if isinstance(body, dict) else None,
        }
    )


@app.api_route("/fz/shape/{kind}", methods=FZ_METHODS)
async def fz_shape(kind: str, v: str = "x"):
    """An answer of the kind asked, from the query parameter v"""
    if kind == "text":
        return PlainTextResponse(v)
    answers = {
        "object": lambda: {"v": v, "inner": {"v": v.upper(), "n": len(v)}},
        "string": lambda: v,
        "number": lambda: len(v) + 0.5,
        "int": lambda: len(v),
        "bool": lambda: len(v) % 2 == 1,
        "null": lambda: None,
        "array": lambda: [v, v.upper(), str(len(v))],
    }
    if kind not in answers:
        raise HTTPException(status_code=400, detail=f"unknown kind {kind!r}")
    return _fz_json(answers[kind]())


@app.api_route("/fz/status", methods=FZ_METHODS)
@app.api_route("/fz/status/{code}", methods=FZ_METHODS)
async def fz_status(request: Request, code: int | None = None):
    """Answers with the status asked (path or query parameter code), the code as JSON"""
    if code is None:
        code = int(request.query_params.get("code", "200"))
    return _fz_json({"code": code}, status=code)


@app.api_route("/fz/slow", methods=FZ_METHODS)
async def fz_slow(ms: int = 0):
    await asyncio.sleep(ms / 1000)
    return _fz_json({"slept": ms})


def _fz_row_result(op: str, row, index: int, rows: int):
    row_id = row.get("id") if isinstance(row, dict) else None
    if op == "sum":
        return float(sum(_fz_numbers(row)))
    if op == "echo":
        return row
    if op == "str":
        return f"s:{row_id}"
    if op == "null":
        return None if isinstance(row_id, int) and row_id % 2 == 0 else f"s:{row_id}"
    if op == "size":
        return {"n": rows, "i": index}
    raise HTTPException(status_code=400, detail=f"unknown op {op!r}")


async def _fz_batch(request: Request, delta: int):
    params = request.query_params
    request_field, response_field = params.get("req", "instances"), params.get("resp", "predictions")
    body, _ = await _fz_body(request)
    rows = body if request_field == "" else (body.get(request_field) if isinstance(body, dict) else None)
    if not isinstance(rows, list):
        raise HTTPException(status_code=400, detail=f"no array at {request_field!r}")
    results = [_fz_row_result(params.get("op", "sum"), row, i, len(rows)) for i, row in enumerate(rows)]
    results = results[: len(results) + delta] if delta < 0 else results + [None] * delta
    answer = results
    for key in reversed([key for key in response_field.split(".") if key]):
        answer = {key: answer}
    return _fz_json(answer)


@app.post("/fz/batch")
async def fz_batch(request: Request):
    """Rows at ?req= (default instances, '' the bare array), one result per row at ?resp=
    (default predictions, a dotted path, '' the bare array), each computed by ?op="""
    return await _fz_batch(request, 0)


@app.post("/fz/batch_wrong")
async def fz_batch_wrong(request: Request):
    """The batch endpoint answering ?delta= results too many (too few when negative)"""
    return await _fz_batch(request, int(request.query_params.get("delta", "-1")))


@app.get("/health")
def health():
    """Health check endpoint."""
    return {"status": "healthy", "service": "featuremesh-ml-demo"}

if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=18010)

