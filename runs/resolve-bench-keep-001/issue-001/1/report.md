# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
GET /auth/me with an old token returns 500

## Evidence
source_sha256: 371f0acb37fe57c2add369408bcc9544a02554c53eebda220104d1519fd77e25
target tests/_resolver/test_repro.py::test_expired_token_on_auth_me_is_rejected_not_500: Issue: GET /auth/me with an old token returns 500; app/auth.py decode_token only handles InvalidSignatureError, so jwt.ExpiredSignatureError escapes as an unhandled 500 on GET /auth/me (app/main.py:52-56).
target tests/_resolver/test_repro.py::test_old_token_on_orders_endpoint_is_rejected_not_500: app/main.py:73-87 POST /orders uses auth.get_current_user_id, which calls the same decode_token that lets ExpiredSignatureError escape as a 500 instead of a 401 auth error.

## Patch
Changed paths: app/auth.py
Patch sha256: 8f5ba8c430dfad6315c9a52d4639b72826f2650e248dc987553e5c37ed146f8b

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
