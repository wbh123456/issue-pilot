# Resolver report

Status: VERIFIED
Reason: VERIFIED

## Issue
GET /auth/me with an old token returns 500

## Evidence
source_sha256: 96faa0767bfda2a5869640ae79eb47ec638da4d5e6f5c797773d0b9bdd0410fb
target tests/_resolver/test_repro.py::test_expired_token_gets_unauthorized_not_server_error: app/main.py GET /auth/me authenticates callers through app/auth.py; an expired JWT must be rejected with HTTP 401 instead of crashing with HTTP 500.

## Patch
Changed paths: app/auth.py
Patch sha256: 9a78c2b772fb713b526c3711374c30b69a6e40bd536f18848fda441e56706650

## Verification
PASS / VERIFIED

## Replay
Run `python cli.py verify --repo <repo> --run <this directory>` without a model key.

## Limits
This run used the autonomous public view. It is not an independent RESOLVED score.
